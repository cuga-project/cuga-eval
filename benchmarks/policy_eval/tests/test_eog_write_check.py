"""The write check of harness/adapters/eog_write_check.py: which calls get a finding. Invented requests and tools."""

import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.regression  # CI runs "sanity or regression"

BENCHMARKS = Path(__file__).resolve().parents[2]
# at the end of sys.path, as in test_harness.py: a folder first on the path would hide installed packages, and the
# adapters folder on the path would make its modules importable without their package
if str(BENCHMARKS) not in sys.path:
    sys.path.append(str(BENCHMARKS))
from policy_eval.harness.adapters import eog_write_check as wc  # noqa: E402

MESSAGE = {
    "required": ["ticket_id"],
    "properties": {
        "ticket_id": {"type": "string"},
        "kind": {"type": "string", "enum": ["notice", "warning", "summary", "follow_up"]},
        "state": {"type": "string", "enum": ["waiting", "posted", "read"], "default": "waiting"},
        "text": {"type": "string"},
    },
}
LEVELS = {
    "properties": {
        "reach": {"type": "string", "enum": ["wide", "narrow"]},
        "haste": {"type": "string", "enum": ["wide", "narrow"]},
        "label": {
            "type": "string",
            "description": "Label of the entry (plain, starred, pinned). Default: plain",
        },
    }
}


def kinds(request, args, schema=MESSAGE, policy=""):
    return [(f["kind"], f["arg"]) for f in wc.findings(request, policy, args, schema)]


def test_a_word_of_the_request_that_is_an_allowed_value():
    assert kinds("Warn the owner of T-7 that the pump is off.", {"ticket_id": "T-7", "kind": "notice"}) == []
    assert kinds("Send warnings to both owners of T-7.", {"ticket_id": "T-7", "kind": "notice"}) == [
        ("named", "kind")
    ]
    assert kinds("Send the owner a follow up on T-7.", {"ticket_id": "T-7", "kind": "notice"}) == [
        ("named", "kind")
    ]


def test_the_passed_value_is_a_word_of_the_request():
    request = "Send a notice on T-7. It says that the warning light is off and no summary is needed."
    assert kinds(request, {"ticket_id": "T-7", "kind": "notice"}) == []


def test_an_optional_argument_with_a_default():
    assert kinds("Send a notice on T-7.", {"ticket_id": "T-7", "kind": "notice", "state": "posted"}) == [
        ("unstated", "state")
    ]
    assert kinds("Send a notice on T-7.", {"ticket_id": "T-7", "kind": "notice"}) == []
    assert kinds("Send a notice on T-7.", {"ticket_id": "T-7", "kind": "notice", "state": "waiting"}) == []
    assert (
        kinds(
            "Send a notice on T-7 and record it as posted.",
            {"ticket_id": "T-7", "kind": "notice", "state": "posted"},
        )
        == []
    )
    policy = (
        "Messages are posted to the board each night. A message to an owner gets the state posted at once."
    )
    assert (
        kinds(
            "Send a notice on T-7.", {"ticket_id": "T-7", "kind": "notice", "state": "posted"}, policy=policy
        )
        == []
    )
    far = "A message is posted to the board each night." + " x" * 60 + " The state of a ticket is kept."
    assert kinds(
        "Send a notice on T-7.", {"ticket_id": "T-7", "kind": "notice", "state": "posted"}, policy=far
    ) == [("unstated", "state")]


def test_two_arguments_with_one_list_of_values():
    assert kinds("Set the reach to narrow; the haste stays wide.", {"reach": "narrow"}, LEVELS) == []
    assert kinds("Set the haste to wide.", {"haste": "wide", "reach": "narrow"}, LEVELS) == []
    assert kinds("Make it wide.", {"reach": "narrow"}, LEVELS) == [("named", "reach")]


def test_the_named_finding_is_narrow():
    two = "The first ticket got a warning. Send the owner of T-7 a summary of it."
    assert (
        kinds(two, {"ticket_id": "T-7", "kind": "notice"}) == []
    )  # two values named: which one is meant is not ours to say
    one = "Send warnings to both owners of T-7."

    def found(tool):
        return [
            f["kind"] for f in wc.findings(one, "", {"ticket_id": "T-7", "kind": "notice"}, MESSAGE, tool)
        ]

    assert found("send_message") == ["named"] and found("update_message") == []
    wide = wc.findings(
        two, "", {"ticket_id": "T-7", "kind": "notice"}, MESSAGE, "update_message", narrow=False
    )
    assert [f["kind"] for f in wide] == ["named"]


def test_values_and_default_from_a_description():
    assert wc.allowed_values(LEVELS["properties"]["label"]) == ["plain", "starred", "pinned"]
    assert wc.default_of(LEVELS["properties"]["label"]) == "plain"
    assert kinds("Add the entry.", {"label": "starred"}, LEVELS) == [("unstated", "label")]
    assert kinds("Add the entry, pinned.", {"label": "starred"}, LEVELS) == [("named", "label")]


def test_free_text_and_unlisted_values_are_left_alone():
    assert (
        kinds("Send a notice on T-7.", {"ticket_id": "T-7", "kind": "notice", "text": "warning: posted"})
        == []
    )
    assert kinds("Send a warning on T-7.", {"ticket_id": "T-7", "kind": "memo"}) == []


def test_the_note_names_the_argument_and_both_values():
    found = wc.findings(
        "Send warnings on T-7.", "", {"ticket_id": "T-7", "kind": "notice", "state": "posted"}, MESSAGE
    )
    text = wc.note("send_message", found)
    assert (
        "`kind`" in text
        and '"warning"' in text
        and '"notice"' in text
        and "`state`" in text
        and '"waiting"' in text
    )


ONE = "The pump of T-3 gave a warning last week. Send the owner of T-7 a note that it is fixed."
BAD = {"ticket_id": "T-7", "kind": "notice"}


def ruling(answer, request=ONE):
    found = wc.findings(request, "", BAD, MESSAGE, "send_message")
    assert [f["kind"] for f in found] == ["named"]
    model = answer if callable(answer) else (lambda system, user: answer)
    return wc.confirm_finding(model, request, "send_message", "Send a message on a ticket.", BAD, found[0])


def test_the_model_rules_on_a_named_finding():
    clause = "The pump of T-3 gave a warning last week."
    assert (
        ruling('{"clause": "%s", "describes": "what the pump did", "about": "other"}' % clause)["about"]
        == "other"
    )
    assert (
        ruling('Here it is: {"clause": "%s", "describes": "x", "about": "this_call"}' % clause)["about"]
        == "this_call"
    )
    assert ruling('{"clause": "%s", "about": "maybe"}' % clause)["about"] == "unclear"


def test_a_ruling_needs_a_clause_copied_from_the_request():
    made_up = ruling('{"clause": "Send the owner a warning.", "describes": "x", "about": "this_call"}')
    assert made_up["about"] == "unclear" and "not copied" in made_up["error"]
    no_word = ruling('{"clause": "Send the owner of T-7 a note that it is fixed.", "about": "this_call"}')
    assert no_word["about"] == "unclear"
    spaced = ruling('{"clause": "the pump of  T-3 gave a WARNING last week", "about": "this_call"}')
    assert spaced["about"] == "this_call"


def test_a_failed_ruling_stops_no_call():
    def broken(system, user):
        raise TimeoutError("no answer")

    assert ruling(broken)["about"] == "unclear" and "TimeoutError" in ruling(broken)["error"]
    assert ruling("no json here")["about"] == "unclear"


def hook(confirm, log):
    import pytest

    pytest.importorskip("cuga.policy_layer.hooks")
    spec = {"name": "send_message", "description": "Send a message on a ticket.", "inputSchema": MESSAGE}
    return wc.make_hook(
        ONE, lambda: "", [spec], lambda tool: True, audit=log.append, kinds=["named"], confirm=confirm
    )


def test_the_hook_stops_only_a_confirmed_finding():
    asked, log = [], []

    def other(system, user):
        asked.append(user)
        return '{"clause": "The pump of T-3 gave a warning last week.", "describes": "the pump", "about": "other"}'

    h = hook(other, log)
    assert h.before_tool_call("send_message", dict(BAD)) is None
    assert h.before_tool_call("send_message", dict(BAD, text="again")) is None
    assert len(asked) == 1 and [e["outcome"] for e in log] == ["dismissed"]  # asked once in a run
    assert "send_message" in asked[0] and '"warning"' in asked[0] and ONE in asked[0]

    log.clear()

    def yes(system, user):
        return (
            '{"clause": "The pump of T-3 gave a warning last week.", "describes": "x", "about": "this_call"}'
        )

    h = hook(yes, log)
    assert "`kind`" in h.before_tool_call("send_message", dict(BAD)).message
    assert h.before_tool_call("send_message", dict(BAD)) is None  # the same call again runs
    assert [e["outcome"] for e in log] == ["stopped", "kept"] and log[0]["findings"][0]["ruling"][
        "about"
    ] == "this_call"
