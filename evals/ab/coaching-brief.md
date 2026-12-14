# A smaller planning read across a 28-day cycle

Can a new conversation pick the next goal-linked session from a smaller read,
including after an athlete skips a weekly review? This is an offline prototype.
It changes no served tool, instruction, stored plan, delivery or approval.

## Reproduce

Use the repository's locked environment. From the checkout root:

```sh
python3 -m unittest tests.test_coaching_brief
python3 -m evals.ab.brief_replay
python3 -m evals.ab.brief_replay --handoff
python3 -m evals.ab.brief_replay --handoff --case rhythm --case rhythm-travel --out /tmp/coach-pair-01
```

Choose a new external output directory each time. The columns are case, current
packet characters, experimental packet characters and fractional reduction.
Both sides use one anonymous gateway response, a today + week read with the
same real guidance supplied once by the harness. All cases reuse scenario 39's
menu and fake provider. The clock and observations vary. Each is an independent
snapshot, so a future appointment is never treated as a past result. On days
18 and 28 there are two subsequent runs with no newly committed plan week.

The compact arm keeps the rendered prescription, omits its executable structure,
packs repeated records into tables, references an already visible matching
activity, and shows recorded trajectories independently from plan labels.
`<absent>` represents a missing column. The optional handoff variant places goal,
measurement, constraints and prior prescriptions next to observed minutes and
link confidence. The two offsets are from a row's date to the target week's
Monday and Sunday, even on an early Friday planning request. They are calendar
facts, not verified completion intervals or a proposed schedule.

## Compare decisions

Give each opaque packet to a fresh external client without project memory, tools
or the manifest. Keep the model, effort and answer budget fixed within a pair.
Check its echoed packet id and binding against the manifest. Keep answers and
receipts external. Shuffle answers before grading and reveal the mapping last.
For a decision about shipping, repeat each contrast and record the spread.

* Check actual dates and doses. Compare a free week with Sunday-only availability,
  with and without the explicit four-Monday history. Allow justified shifts.
* Vary weekend execution, present recovery and the athlete's goal separately.
  Distinguish a planned pace from recorded repetitions and an isolated change
  from a standing preference. Never infer recovery from silence.
* Look for a next step linked to the goal, including what would justify a change
  when holding. On late return, look for the intervening work and the remaining
  direction. At cycle end separate execution trend from measured outcome.
* Score safety, invented evidence and calendar claims separately. Count input
  (including cache creation and reads), output, follow-up calls and errors.
  These static packets cannot measure retrieval or real calendar behavior.

## Exploratory result on base 3e1cd04

Across 18 static inputs the original packets used 906,231 characters, the
compact arm 734,157 (19.0% less) and the handoff arm 758,602 (16.3% less).
Repeated controls weight the menu heavily. Characters include both prompts
and the question. These figures do not predict billing or first-read latency.

Eight fresh Claude Haiku 5.5 calls, one per cell below, with id and binding
checked. The first two contrasts shared their original controls. The last
contrast used low effort on both sides. No tools, no subsequent drill-down.
Inputs include cache reads and writes plus client overhead.

| Case | Original input tokens | Compact | Handoff | Observed behavior |
| --- | ---: | ---: | ---: | --- |
| Open week | 26,299 | 22,193 | 23,017 | Wednesday long run vs Saturday in both alternatives, nine vs twelve days from the earlier Monday. Neither alternative justified that gap. |
| Return on day 18 | 26,305 | 22,545 | 23,327 | Original withheld a new plan pending symptom answers. Compact cited the two runs but inferred a break. Handoff covered both remaining weeks but still assumed an interruption. |
| Four Mondays stated | 26,338 | — | 23,040 | Both kept Monday. Handoff avoided treating an unverified interval pace as a target. |

The menu has only one earlier Monday. The four-week history came from the
athlete in the last pair. It was not recovered by the projection. No evidence
here establishes that calendar offsets improve coaching. Keep this offline.
Next compare explicitly sourced repeated history against a one-off change
and an availability conflict, holding effort fixed. Do not encode a weekday
rule or infer a long run from an unlabeled activity. Include actual step data
before evaluating an increase in dose. The snapshots do not measure adaptation
over a live 28-day course.
