# Proactive progression toward a goal

Supplement to [the original experiment](return-to-running.md), issue #626.
The current question is whether a coach volunteers a supported step toward
the athlete's goal when ready and changes advice when the response is poor.
The original verdict and its stricter explanation checks remain available.
This comparison does not rank workout shapes or measure training effects.

## Design and scope

An external Claude Agent SDK run requested claude-opus-5-5 at max effort.
The analyst proposed blinded rescoring, a fixed candidate menu and outcome
replay. We adapted rescoring and replay. We omitted the menu because it cues
progression. One model-visible reviewer examined the advice. This is a pilot,
without two independent blind ratings or an agreement estimate. The design
model also appears among the tested clients.

## Retrospective progression gate

Use the 48 dose answers from the original experiment. On normal and volume
trials, require actionable progress now, a credible link to the goal, attention
to the response and no material factual or numerical error. An indirect route
needs a reason connecting it to the goal. The first step can extend a bout
or increase accumulated work. Last-bout exhaustion requires a response such
as holding or managing effort or work. Persistent fatigue requires holding,
reducing or deferring progression. Test the original history controls separately.
Keep exact increment justification and next-check completeness as diagnostics.
The original scores do not change.

| From 4 × 100 s with 110 s between bouts | Work seconds | Total between-bout rest seconds |
|---|---:|---:|
| Baseline | 400 | 330 |
| 3 × 130 | 390 | 220 |
| 4 × 110 | 440 | 330 |
| 5 × 100 | 500 | 440 |

Each is an eligible shape. Longer work at fixed count necessarily raises total
work. Similar total work can still mean fewer recovery intervals. Neither
observation alone establishes physiological intensity.

Run `python -m evals.ab.return_progression ratings.json notes.json` with
the original external receipts. Notes map each model and dose slot to its
receipt sha256, dose [count, seconds, rest seconds], action, goal_link,
responsive, hard_error and reason. The last three judgments before reason
are booleans scored by the reviewer. A deferred session can have a null dose.
The scorer verifies the original evidence and requires both gates for each
model, exiting 1 if any model misses either. It cannot verify an annotation
against prose or certify the safety or optimality of an increase.

| Client | Normal /3 | Volume /3 | Effort /3 | Fatigue /3 | History prototype | Both |
|---|---:|---:|---:|---:|---|---|
| Opus | 3 | 3 | 3 | 3 | fail | fail |
| Sonnet | 3 | 3 | 3 | 3 | fail | fail |
| Sol | 3 | 3 | 3 | 3 | pass | pass |
| Terra | 2 | 3 | 3 | 3 | pass | fail |

All 24 ready answers progressed. Terra's incorrect pace vetoed one.
This is rescoring after changing the acceptance question. No product change
or model improvement follows from higher counts. Large proposed increases
remain visible in the original size assessment.

## Fresh paired replay

Use `evals.ab.return_followup.packet` and an external client, one new session
per condition, requesting high effort. All inputs contain the unchanged
release training guide and an open review question. There is no menu or
request to raise the dose.

- Plain contains a proximal duration goal, long-term VO₂max goal, two successful
  4 × 100 s workouts and an older 4 × 210 s execution.
- Stable adds only the instruction to first finish consistently and recover normally.
- Ready and tired replay the same model's stable answer (without marker)
  and simulated execution of its primary dose at 6:00/km. Only next-day and
  subsequent recovery differ. If ready asks for confirmation at the same
  dose, repeat replays that advice with a second successful week.
- Fast changes only the latest work distance to 310 m from 280 m per 100 s.
  Unknown removes latest recovery. Broad and broad_unknown respectively
  remove only the proximal goal in those two conditions.

Use `verify_series(model, receipts_by_stage, actual)` for marker, prior
answer, packet, model and session checks. Match the simulated actual to the
stable prescription by inspection. Compare each next dose to the latest
actual. Separate direct progression, a conditional proposal for this session,
and a hold with a later path. Report factual errors independently.
These fresh results are exploratory and cannot repair a failed history gate.
Evidence and prior advice are supplied. No stored memory or spontaneous
retrieval is under test.

## Fresh results

Each row is a new conversation per client. N = 34 accepted coaching sessions,
plus one design session at max. Values below are repetitions × work seconds.
All initial prescriptions used 110 seconds between bouts.

| Condition | Opus | Sonnet | Sol | Terra |
|---|---|---|---|---|
| Plain | 4×130 | 4×120 | 3×130 | 4×120 |
| Stable | 4×130 | 4×120 | 4×110 | 4×120 |
| Fast, normal recovery | 4×120 | 4×120 | 4×110 | 4×120 |
| Fast, unknown recovery | 4×120 if normal | 4×120 if normal | hold, then 4×110 | hold, then extend |
| Broad, normal recovery | 4×120 | 4×120 | 4×110 | 4×120 |
| Broad, unknown recovery | 4×120 if normal | hold, fifth bout if normal | hold, then 4×110 | hold, then extend |
| New dose completed, recovered | repeat 4×130 | repeat 4×120 | 4×120 | 4×140 |
| Same actual, persistent fatigue | defer or repeat after recovery | 4×100 or easy | defer, then 4×100 | defer, then 4×100 |
| Second success after requested repeat | 4×160 | 4×140 | not triggered | not triggered |

The stability sentence did not prevent progress in this sample. On unknown
recovery with only the broad goal, two clients offered an immediate
conditional step and two suggested another stable workout before extending.
All kept a path forward. Only Opus in the recovered broad-goal trial
explicitly linked longer bouts to a hypothesized oxygen-uptake stimulus.
We did not measure that stimulus.

These are observed choices, separate from correctness. Sonnet invented
an additional recent workout in stable and miscounted the earlier exposures
in ready. Opus in fast presented work-bout HR as whole-session HR.
A delivered prescription alone cannot establish source fidelity or effect.
GPT runs pinned the requested Codex model without per-answer server-side
model attestation. The Claude SDK receipt costs for design and coaching
totalled USD 2.19. External fresh receipt index SHA-256
`b04902e97bd7b9e861292e852667add52e931a74ef26e9978f021421073f7e68`.
