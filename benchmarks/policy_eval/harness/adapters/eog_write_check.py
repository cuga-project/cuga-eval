"""EOG_WRITE_CHECK=1 (experiment, off by default): a check of the argument values of a write call, before it runs.

Two findings, both decided by code from the request, the policy text and the tool's schema:

- ``named``: the request uses a word that is an allowed value of an argument, the call passes another value for that
  argument, and the value it passes is not a word of the request. ("Report to the customer ..." with ``type=update``.)
  A word that stands next to the name of another argument with the same list of values belongs to that argument.
  Narrowed after an offline replay on the policy and control sets (2026-12-13): only when the request names exactly
  one other value of the argument's list, and not on a call that changes an existing record (``CHANGES``).
- ``unstated``: the call sets an optional argument that has a default to another value, and that value is neither a
  word of the request nor written near the argument's name in the policy. (``status=sent`` where nothing states it.)

A call with a finding is stopped once, with a note that names the argument and both values. The agent decides: the
same call made again runs, and so does a changed one. A finding the agent kept is not raised again in the run.

The code does not decide meaning. It matches whole words against schema values, so it can raise a finding that is
wrong (a word of the request that is a value by accident); that is why it asks and never rewrites a call.

``confirm`` (EOG_WRITE_CHECK_CONFIRM=1): a model rules on each ``named`` finding before the call is stopped. In the
single trial of 2026-12-14 (launch_g10) the agent changed a correct value to a wrong one after three stops; in each
the word of the request belonged to another record ("the case is in progress", for a task that the call creates) or
was the verb of another step ("update the case", for the type of a notification). Whether a word is about the record
that the call writes is a question of meaning, so a model answers it: it copies the clause that holds the word and
says what the word describes there. Code checks only that the clause is copied from the request and holds the word.
The finding stands on the answer ``this_call``; on ``other``, ``unclear``, a clause that is not copied or a failed
model call, the call runs unstopped and the ruling is logged (outcome ``dismissed``).
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional

MIN_VALUE_LEN = 3  # shorter allowed values ("no", "uk") are too likely to be a word by accident
NEAR = 60  # characters around the argument's name in the policy in which a value counts as stated for it
# A call that changes an existing record gets no ``named`` finding: a request about a change often names the old state
# or the state of another record ("the case is new; move it to pending").
CHANGES = ("update_", "set_", "change_", "modify_", "edit_")

NAMED = (
    'the request uses the word "{word}", and "{value}" is an allowed value of `{arg}`; the call passes "{given}". '
    'If the request means `{arg}` = "{value}", make the call again with that value.'
)
UNSTATED = (
    '`{arg}` is optional (default "{default}"); the call sets it to "{given}", which neither the request nor the '
    "policy states for it. Leave `{arg}` out unless the request or the policy asks for a value."
)
HEAD = "This {tool} call has not run yet. Check its arguments against the request:"
TAIL = "If the call is right as it is, make the same call again and it will run."


def allowed_values(prop: Dict[str, Any]) -> List[str]:
    """The values a schema property lists: ``enum``, or a comma list in parentheses in its description."""
    if not isinstance(prop, dict):
        return []
    enum = prop.get("enum")
    if not enum:
        for alt in prop.get("anyOf") or []:
            if isinstance(alt, dict) and alt.get("enum"):
                enum = alt["enum"]
    if enum:
        return [v for v in enum if isinstance(v, str)]
    m = re.search(r"\(([a-z][a-z_-]*(?:, ?[a-z][a-z_-]*)+)\)", str(prop.get("description") or ""))
    return [v.strip() for v in m.group(1).split(",")] if m else []


def default_of(prop: Dict[str, Any]) -> Optional[str]:
    """The default of a schema property: ``default``, or "default: x" / "defaults to 'x'" in its description."""
    if not isinstance(prop, dict):
        return None
    if isinstance(prop.get("default"), str):
        return prop["default"]
    m = re.search(r"[Dd]efaults? ?(?:to|:)? ?'?([a-z][a-z_-]*)'?", str(prop.get("description") or ""))
    return m.group(1) if m else None


def word_pattern(value: str) -> "re.Pattern[str]":
    """The value as whole words of a text: ``next_steps`` is "next steps", "next-steps" or "next_steps"; a final
    s, ed or ing is allowed ("reports", "alerted")."""
    parts = [re.escape(p) for p in re.split(r"[ _-]+", value.strip()) if p]
    return re.compile(r"(?<![\w-])" + r"[ _-]+".join(parts) + r"(?:s|ed|ing)?(?![\w-])", re.IGNORECASE)


def uses(value: str, text: str) -> List[str]:
    """Each place where the text has the value as a word, as written there."""
    return [m.group(0) for m in word_pattern(value).finditer(text or "")] if value else []


def names_for(value: str, arg: str, request: str, props: Dict[str, Any]) -> List[str]:
    """The places where the request names the value for this argument. Where several arguments share a list of values
    ("impact" and "urgency": high, medium, low), a word next to another argument's name belongs to that argument."""
    out = []
    for m in word_pattern(value).finditer(request or ""):
        around = request[max(0, m.start() - NEAR) : m.end() + NEAR]
        here = [
            a for a, p in props.items() if value in allowed_values(p) and uses(a.replace("_", " "), around)
        ]
        if not here or arg in here:
            out.append(m.group(0))
    return out


def stated_near(value: str, name: str, policy: str) -> bool:
    """The policy writes the value within NEAR characters of the argument's name."""
    for m in re.finditer(
        re.escape(name.replace("_", " ")).replace(r"\ ", r"[ _]"), policy or "", re.IGNORECASE
    ):
        if uses(value, policy[max(0, m.start() - NEAR) : m.end() + NEAR]):
            return True
    return False


def findings(
    request: str,
    policy: str,
    args: Dict[str, Any],
    schema: Dict[str, Any],
    tool: str = "",
    narrow: bool = True,
) -> List[Dict[str, Any]]:
    """The findings of one call. ``schema`` is the tool's input schema. ``narrow=False`` gives the first version of the
    ``named`` finding (any other named value, on any write call); it is kept for the offline replay only."""
    props = (schema or {}).get("properties") or {}
    required = set((schema or {}).get("required") or [])
    passed = {a: v for a, v in (args or {}).items() if isinstance(v, str) and v}
    out: List[Dict[str, Any]] = []
    for arg, given in passed.items():
        prop = props.get(arg) or {}
        values = [v for v in allowed_values(prop) if len(v) >= MIN_VALUE_LEN]
        if given not in values:
            continue  # a free text, or a value the schema does not list: not this check's business
        in_request = bool(uses(given, request))
        if not in_request and not (narrow and tool.startswith(CHANGES)):
            # a word of the request supports one argument: "urgency to high" does not also name the priority
            named = []
            for value in values:
                taken = sum(1 for a, v in passed.items() if a != arg and v == value)
                words = names_for(value, arg, request, props)
                if value != given and len(words) > taken:
                    named.append(
                        {"kind": "named", "arg": arg, "given": given, "value": value, "word": words[0]}
                    )
            if named and (len(named) == 1 or not narrow):
                out.append(named[0])
        default = default_of(prop)
        if (
            arg not in required
            and default is not None
            and given != default
            and not in_request
            and not stated_near(given, arg, policy)
            and not any(f["arg"] == arg for f in out)
        ):
            out.append({"kind": "unstated", "arg": arg, "given": given, "default": default})
    return out


CONFIRM_SYSTEM = """You check one point for an agent that carries out a request by calling tools. The agent is about \
to make one tool call that writes a record. A code check found that the request uses a word which is also an allowed \
value of one argument of this call, while the call passes another value. Such a word is often about something else. \
Decide what the word is about in the request.

Answer with JSON only:
{"clause": "<the sentence or clause of the request that holds the word, copied exactly>",
 "describes": "<what the word describes or does in that clause, in a few words>",
 "about": "this_call | other | unclear"}

- this_call: in its clause the word states the kind, state, level or other property that the record written by THIS \
call should have. This includes the verb of the step that this call carries out, when the verb says what kind of \
record to make (for a call that sends a message: "remind the tenant" names the kind of the message). The word \
may stand in another form than the value, as a plural or a verb form: for a call that files one document, "file the \
complaints" still names the kind of that document.
- other: the word describes another record (for example the present state of a record that the call only refers to), \
it is the verb or the name of a different step, which another call carries out, it describes how things were or \
will be, or it is an ordinary word used in another sense.
- unclear: you cannot tell from the request.

Judge only from the request and the call. Do not judge whether the passed value is right."""

CONFIRM_USER = """REQUEST:
{request}

THE CALL (not run yet):
tool: {tool}{about}
arguments: {args}

THE FINDING:
argument `{arg}` is passed as "{given}"; the request uses the word "{word}", and "{value}" is another allowed value \
of `{arg}`."""


def confirm_finding(
    model: Callable[[str, str], str],
    request: str,
    tool: str,
    description: str,
    args: Dict[str, Any],
    f: Dict[str, Any],
) -> Dict[str, Any]:
    """The model's ruling on one ``named`` finding: ``{"about", "clause", "describes"}``. ``about`` is ``this_call``
    only when the model says so and the clause it gives is copied from the request and holds the word; anything else
    (also a failed call or an answer that is no JSON) is ``other`` or ``unclear`` and the finding is dropped."""
    user = CONFIRM_USER.format(
        request=request,
        tool=tool,
        about=f"\ndescription: {description.strip()}" if description and description.strip() else "",
        args=json.dumps(args or {}, ensure_ascii=False, default=str),
        **{k: f[k] for k in ("arg", "given", "word", "value")},
    )
    try:
        text = model(CONFIRM_SYSTEM, user) or ""
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if not m:
            return {
                "about": "unclear",
                "clause": "",
                "describes": "",
                "error": "no JSON in the answer: " + text[:120],
            }
        data = json.loads(m.group(0))
    except Exception as e:  # noqa: BLE001 - a failed ruling stops no call; it is logged
        return {"about": "unclear", "clause": "", "describes": "", "error": f"{type(e).__name__}: {e}"[:200]}
    if not isinstance(data, dict):
        data = {}
    about = data.get("about") if data.get("about") in ("this_call", "other", "unclear") else "unclear"
    clause, describes = str(data.get("clause") or ""), str(data.get("describes") or "")
    out = {"about": about, "clause": clause, "describes": describes}

    def squeeze(s: str) -> str:
        return " ".join(s.split()).lower()

    if about == "this_call" and not (
        clause and squeeze(clause) in squeeze(request) and squeeze(f["word"]) in squeeze(clause)
    ):
        out.update(
            about="unclear", error="the clause is not copied from the request or does not hold the word"
        )
    return out


def note(tool: str, found: List[Dict[str, Any]]) -> str:
    lines = [HEAD.format(tool=tool)]
    for f in found:
        lines.append("- " + (NAMED if f["kind"] == "named" else UNSTATED).format(**f))
    lines.append(TAIL)
    return "\n".join(lines)


def call_key(tool: str, args: Dict[str, Any]) -> str:
    return tool + json.dumps(args or {}, sort_keys=True, ensure_ascii=False, default=str)


def make_hook(
    request: str,
    policy_fn: Callable[[], str],
    tool_specs: List[Dict[str, Any]],
    is_write: Callable[[str], bool],
    audit: Optional[Callable[[Dict[str, Any]], None]] = None,
    max_blocks: int = 6,
    max_findings: int = 3,
    kinds: Optional[List[str]] = None,
    confirm: Optional[Callable[[str, str], str]] = None,
) -> Any:
    """The hook object. A call is stopped once; made again unchanged it runs, and its findings are then kept for the
    rest of the run. At most ``max_blocks`` calls are stopped in a run, for at most ``max_findings`` different
    (tool, argument, value): several calls of one turn with the same mistake are all stopped, a run with many
    different findings is not held up. ``kinds`` limits the check to the named kinds of finding ("named",
    "unstated"); None is both. ``confirm`` is a model ``call(system, user) -> str``: with it a ``named`` finding stops
    a call only after the model ruled that the word is about the record this call writes (``confirm_finding``). A
    finding it dismissed is not asked about again in the run."""
    from cuga.policy_layer.hooks import AgentHooks, HookResult

    specs = {s["name"]: s for s in tool_specs or [] if isinstance(s, dict) and s.get("name")}
    schemas = {name: s.get("inputSchema") or {} for name, s in specs.items()}

    class WriteCheckHooks(AgentHooks):
        def __init__(self) -> None:
            self.request = request or ""
            self.seen: List[str] = []  # calls that were stopped
            self.kept: List[tuple] = []  # findings the agent kept by making the same call again
            self.raised: List[tuple] = []  # distinct (tool, argument, value) raised so far
            self.dismissed: List[tuple] = []  # ``named`` findings the model ruled out
            self.records: List[Dict[str, Any]] = []

        def session_start(self, thread_id: Optional[str]) -> None:
            self.seen, self.kept, self.raised, self.dismissed = [], [], [], []

        def on_user_message(self, message: str, thread_id: Optional[str]) -> None:
            if message and not self.request:
                self.request = message

        def before_tool_call(self, tool: str, args: Dict[str, Any]) -> Any:
            if not is_write(tool) or tool not in schemas:
                return None
            found = findings(self.request, policy_fn() or "", args, schemas[tool], tool)
            if kinds:
                found = [f for f in found if f["kind"] in kinds]
            marks = [(tool, f["arg"], f["given"]) for f in found]
            key = call_key(tool, args)
            if key in self.seen:
                self.kept += [m for m in marks if m not in self.kept]
                self._log("kept", tool, found)
                return None
            found = [f for f, m in zip(found, marks) if m not in self.kept and m not in self.dismissed]
            new = [
                (tool, f["arg"], f["given"]) for f in found if (tool, f["arg"], f["given"]) not in self.raised
            ]
            if not found or len(self.seen) >= max_blocks or len(self.raised) + len(new) > max_findings:
                return None
            if confirm is not None:
                found = self._confirmed(tool, args, found)
                new = [m for m in new if any(m == (tool, f["arg"], f["given"]) for f in found)]
                if not found:
                    return None
            self.raised += new
            self.seen.append(key)
            self._log("stopped", tool, found)
            return HookResult(message=note(tool, found))

        def _confirmed(
            self, tool: str, args: Dict[str, Any], found: List[Dict[str, Any]]
        ) -> List[Dict[str, Any]]:
            """The findings that stand after the model's ruling; the others are logged and not raised again."""
            stand, out = [], []
            for f in found:
                if f["kind"] != "named":
                    stand.append(f)
                    continue
                f["ruling"] = confirm_finding(
                    confirm, self.request, tool, str(specs[tool].get("description") or ""), args, f
                )
                if f["ruling"]["about"] == "this_call":
                    stand.append(f)
                else:
                    out.append(f)
                    self.dismissed.append((tool, f["arg"], f["given"]))
            if out:
                self._log("dismissed", tool, out)
            return stand

        def _log(self, outcome: str, tool: str, found: List[Dict[str, Any]]) -> None:
            event = {"component": "write_check", "outcome": outcome, "tool": tool, "findings": found}
            self.records.append(event)
            if audit is not None and found:
                audit(event)

    return WriteCheckHooks()
