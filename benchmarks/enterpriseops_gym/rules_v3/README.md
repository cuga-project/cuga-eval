# Rule files for the most-used policy of each EnterpriseOps-Gym domain

Each file holds one policy text as a list of atomic rules, in rule format v3.1 of polisys (`docs/rule-format.md`), the
format that the given-rules hooks read (`experimental/guidance/given_rules/rules_file.py`). Made on 2026-12-01 to
test later whether given rules help on EnterpriseOps-Gym. No adapter reads this folder yet.

| File | Domain | Policy versions with this text | Tasks in the policy and control sets | Rules | Duties |
|---|---|---|---|---|---|
| `hr_23ad539356.json` | HR | `23ad539356`, `95de4c1d52` | 16 of 49 | 66 | 10 |
| `itsm_e2891a7b98.json` | ITSM | `e2891a7b98`, `933219af01`, `7bb25d850c`, `2e555b5177` | 42 of 55 | 69 | 18 |
| `csm_ff0e8fa373.json` | CSM | `ff0e8fa373` | 21 of 53 | 89 | 19 |

Versions are grouped by policy text with whitespace collapsed; the file is made from the first version named.

## How the files were made

- Source: the policy text only (the system prompt of a task of that version). No task request, verifier or run result
  was read.
- Each rule has an id, a title, the rule in plain words, a kind (duty, prohibition, constraint, permission, fact,
  definition) and quotes copied word for word from the policy, with the section they come from. `scope`, `requires`
  and `links` are filled only where the policy states them.
- No `effect`, `check` or `provenance` blocks: the rules can be shown to an agent, and nothing is enforced by code.
- Where the policy contradicts itself, the two rules are listed in `open_conflicts`; unclear wording is kept as
  written and named in `notes`.
- The files were drafted by a coding agent (Claude) and checked with `validate_rules.py`.

## Check a file

```bash
python benchmarks/enterpriseops_gym/rules_v3/validate_rules.py benchmarks/enterpriseops_gym/rules_v3/hr_23ad539356.json hr 23ad539356
```

It checks the shape, that every quote is in the policy text word for word, and lists policy lines with a rule word
that no quote covers. With `POLISYS_SRC` set to a folder that holds the polisys package it also loads and renders the
file in the runtime (the rendered list must stay under 14,000 characters).

## Defects of the policy texts found on the way

- HR: the short-description template has lost its placeholders ("Service: , Subject: , Detail: ."); "All new cases
  default to `status = draft` or `ready`" gives two defaults; a transition ends in `closed`, which is not an allowed
  status value.
- ITSM: "Must log `on_hold_reason` before transition" sits on the line for leaving on-hold; the SLA pause rule speaks
  of an incident "stage" where the field is `status`.
- CSM: the escalation reason has a fixed value list while another section gives a free-text reason; the
  knowledge-article title and body templates have lost their placeholders.
