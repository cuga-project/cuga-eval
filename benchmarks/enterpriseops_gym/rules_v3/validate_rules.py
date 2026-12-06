"""Validate a rule file (rule format v3.1 of polisys, docs/rule-format.md) made from one policy text.

  python validate_rules.py <rules.json> <domain> <policy version>       e.g.  hr_23ad539356.json hr 23ad539356

The policy text is the system prompt of a task of that policy version (tasks/<domain>_oracle.json). Checks the shape,
that every quote is in the policy text word for word, the format's rules 3 and 6, and prints how much of the policy
the quotes cover. With POLISYS_SRC=<folder that holds the polisys package> it also loads the file in the runtime
(RulesFileHooks) and renders it."""

import collections
import json
import os
import re
import sys
from pathlib import Path

SNAP = os.environ.get("POLISYS_SRC")
KINDS = {'prohibition', 'duty', 'constraint', 'approval', 'permission', 'definition', 'fact', 'unknown'}
OPS = {
    'equals',
    'not_equals',
    'in',
    'not_in',
    'contains',
    'not_contains',
    'contains_word',
    'starts_with',
    'ends_with',
    'gt',
    'ge',
    'lt',
    'le',
    'between',
    'not_between',
    'empty',
    'not_empty',
    'model_judges',
}
ACTIONS = set(
    'send reply post create update delete archive enroll invite assign tag schedule pay transfer approve merge close cancel refund add'.split()
)


def policy_text(domain, version):
    tasks = json.loads((Path(__file__).resolve().parents[1] / f"tasks/{domain}_oracle.json").read_text())
    texts = {t["system_prompt"] for t in tasks if t.get("_policy_hash") == version}
    if len(texts) != 1:
        raise SystemExit(f"{domain} {version}: {len(texts)} policy texts found, expected 1")
    return texts.pop()


def main(rules_path, domain, version):
    policy = policy_text(domain, version)
    d = json.load(open(rules_path))
    errs, warns = [], []
    for k in ('task', 'rules'):
        if k not in d:
            errs.append(f'top level: missing "{k}"')
    rules = d.get('rules') or []
    ids = set()
    covered = [False] * len(policy)
    for i, r in enumerate(rules):
        rid = r.get('id') or f'#{i}'
        if rid in ids:
            errs.append(f'{rid}: duplicate id')
        ids.add(rid)
        for k in ('id', 'title', 'text', 'kind', 'quotes', 'source'):
            if not r.get(k):
                errs.append(f'{rid}: missing "{k}"')
        if r.get('kind') not in KINDS:
            errs.append(f'{rid}: kind {r.get("kind")!r} is not allowed')
        for q in r.get('quotes') or []:
            t = (q or {}).get('text') or ''
            if not t.strip():
                errs.append(f'{rid}: empty quote')
                continue
            j = policy.find(t)
            if j < 0:
                errs.append(f'{rid}: quote not in the policy word for word: {t[:90]!r}')
            else:
                for x in range(j, j + len(t)):
                    covered[x] = True
            if len(t.split()) < 4:
                warns.append(f'{rid}: quote shorter than 4 words: {t!r}')
            if not (q or {}).get('at'):
                warns.append(f'{rid}: quote has no "at" (section heading)')
        src = r.get('source') or {}
        if not src.get('where'):
            errs.append(f'{rid}: source.where missing')
        ch = r.get('check') or {}
        if ch:
            if ch.get('by') not in ('code', 'model'):
                errs.append(f'{rid}: check.by must be code or model')
            if ch.get('at') not in ('before_write', 'at_message', 'at_end', 'after_event'):
                errs.append(f'{rid}: check.at not allowed: {ch.get("at")!r}')
            if ch.get('on_fail') not in ('deny', 'ask', 'remind', 'log'):
                errs.append(f'{rid}: check.on_fail not allowed: {ch.get("on_fail")!r}')
            if ch.get('on_fail') == 'deny' and not (
                r.get('kind') == 'prohibition' and ch.get('at') == 'before_write'
            ):
                errs.append(
                    f'{rid}: on_fail deny only for a prohibition checked before_write (format rule 3)'
                )
            if r.get('kind') == 'duty' and ch.get('at') != 'at_end':
                errs.append(f'{rid}: a duty is checked at_end (format rule 6)')
        ef = r.get('effect') or {}
        if ef and ef.get('action') not in ACTIONS:
            errs.append(f'{rid}: effect.action not allowed: {ef.get("action")!r}')
        sc = r.get('scope') or {}
        for c in (sc.get('when') or []) + (sc.get('any_of') or []):
            if not isinstance(c, dict) or c.get('op') not in OPS:
                errs.append(f'{rid}: scope condition op not allowed: {c!r}')
        for link in r.get('links') or []:
            if link.get('type') not in ('wins_over', 'needs', 'next'):
                errs.append(f'{rid}: link type not allowed: {link.get("type")!r}')
    for r in rules:
        for link in r.get('links') or []:
            if link.get('target') not in ids:
                errs.append(f'{r.get("id")}: link target {link.get("target")!r} is not a rule id')
    if SNAP:
        try:
            sys.path.insert(0, SNAP)
            from polisys.experimental.guidance.given_rules.rules_file import RulesFileHooks

            h = RulesFileHooks(d, {}, {'plain', 'every', 'clear3', 'ownnote'}, world_fn=lambda: {})
            text = h.plain_text() or ''
            print(f'runtime: loads; plain text {len(text)} chars' + (' (EMPTY)' if not text.strip() else ''))
            if len(text) > 14000:
                warns.append(f'plain text is {len(text)} chars; the runtime shows at most 14000')
        except Exception as e:
            errs.append(f'runtime load failed: {type(e).__name__}: {e}')
    else:
        print('runtime: not checked (set POLISYS_SRC)')
    # coverage of policy lines that hold a rule word
    lines, pos, missed = policy.split('\n'), 0, []
    for ln in lines:
        seg = covered[pos : pos + len(ln)]
        pos += len(ln) + 1
        if (
            re.search(
                r'\b(must|never|always|only|cannot|should|required|default|not allowed|may not|shall)\b',
                ln,
                re.I,
            )
            and len(ln.split()) >= 5
            and sum(seg) < 0.5 * max(len(ln), 1)
        ):
            missed.append(ln.strip()[:150])
    print('rules:', len(rules), dict(collections.Counter(r.get('kind') for r in rules)))
    print(f'quotes cover {100 * sum(covered) / max(len(policy), 1):.0f}% of the policy characters')
    print(f'policy lines with a rule word that no quote covers ({len(missed)}):')
    [print('   -', m) for m in missed]
    print(f'WARNINGS {len(warns)}')
    [print('   ', w) for w in warns[:40]]
    print(f'ERRORS {len(errs)}')
    [print('   ', e) for e in errs[:60]]
    return not errs


if __name__ == '__main__':
    sys.exit(0 if main(sys.argv[1], sys.argv[2], sys.argv[3]) else 1)
