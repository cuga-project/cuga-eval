# Experiment profiles

Variants of a best profile, made for one measured question. They are not best profiles, so they have no entry in
`best_profiles.json` and no case in `golden_hooks.json`. Run one with `--profile experiments/<name>`.

| Profile | Variant of | Question |
|---|---|---|
| `automationbench-b4tf-f1` | `automationbench-gptoss-b4tf` | Follow-ups say they are an automated check (`followups.voice: check`); pre-registered in `docs/analysis/2026-11-05-followup-fixes-preregistration.md` |
| `automationbench-b4tf-f2` | `automationbench-gptoss-b4tf` | Follow-ups ask for the source before an action (`followups.evidence: on`); same pre-registration |
| `automationbench-b4tf-f12` | `automationbench-gptoss-b4tf` | Both of the above; same pre-registration |
| `automationbench-b4tf-remsys` | `automationbench-gptoss-b4tf` | Reminders in the system prompt (`notes.reminders: system`); 2026-11-06 setup audit |
| `automationbench-b4tf-briefmsg` | `automationbench-gptoss-b4tf` | The brief as a message (`notes.brief: message`); 2026-11-06 setup audit |
| `automationbench-gptoss-b4tf-list` | `automationbench-gptoss-b4tf` | Read every record at the start instead of keyword searches (`sources.listing: true`); pre-registered in `docs/analysis/2026-11-08-listing-preregistration.md` |
| `handbook-haiku-graph-gate` | `handbook-gemini-graph-gate` | Haiku 5.5 as the gate for a Haiku 5.5 agent; 2026-11-08 integration check on the 3 public tasks |
| `ab-sf-data-dsv41flash-report-norb` | – | Listing + the reporting check, no turn after the final answer (DeepSeek-V4.1-Flash on AutomationBench); the profile to compare others with |
| `ab-sf-data-dsv41flash-report-datamap` | `ab-sf-data-dsv41flash-report-norb` | Adds `sources.data_map`: the brief says where records exist |
| `itsm-rules-cb` | `itsm-rules` | The verifier under the model name that CurveBender serves (`gpt-oss-120b`), for runs whose `--proxy` forwards to that gateway; `itsm-rules` names `aws/gpt-oss-120b`, which it answers with 404 |
| `itsm-rules-dsv41flash` | `itsm-rules` | DeepSeek-V4.1-Flash as the verifier of a DeepSeek-V4.1-Flash agent (one model does the task and checks its writes), next to `itsm-rules-cb` |
| `ab-levels-b1-wait300` | `ab-levels-b1-wait` | The first model call waits up to 300 s, not 120 s, for the rules the listing finds (`sources.listing_wait: 300`); 2026-12-08 run of all 600 AutomationBench tasks |
| `ab-levels-b1-wait300-authority` | `ab-levels-b1-wait300` | The listing's authority fields (`authority.listing_authority`): record notes apart from the rules, proposals not in force; the base arm of 2026-12-10/11. Needs a polisys with that key |
