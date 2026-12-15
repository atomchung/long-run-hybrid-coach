# A smaller planning read across a 28-day cycle

Can a new conversation pick the next goal-linked session from a smaller read,
including after an athlete skips a weekly review?

## Shipped code path and experimental controls

The offline arms below remain experiments. The MCP implementation selects dated
recordings from the fresh provider read before the detail cutoff. A week or cycle
read shows weekdays, tied maxima, gaps to Monday and Sunday, recent consecutive
run days, strength titles, and the calendar days still in the cycle.
Weekday counts and gaps use full calendar weeks. A partial week can have a maximum too. A maximum says nothing about the workout's purpose.
The goal, evidence and limits precede the editable prescription. No weekday is
required. The current week stays executable and the three outlooks stay revisable.

Only projected MCP planning reads use shared column names for repeated rows.
A missing key is represented by `<absent>`, distinct from null. Literal collisions
keep ordinary rows. A reference points to a unique actual in that response only
when the attached evidence agrees. Complete reads and readCoachEvidence keep the
full records. The retained context, full PlanState, approvals, and delivery use
their existing formats. Tests in `tests/test_planning_read.py` cover both products.

Four independent getCoachState calls on the same synthetic menu owner on days
1, 8, 18 and 28 with `read: ["today","week"]` and fresh guidance each time
cost 159,262 → 143,649 text characters on training and 168,622 → 152,689 on
hybrid versus 3e1cd04. Provider requests held at 21 and 25 respectively.
The first visit also shrank, including on an empty history. This measures
the serialized text block only. Client tokenization, structured content,
retries, writes, and model replies are outside those totals.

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
here establishes that calendar offsets improve coaching. Keep the experimental arms below offline.
Next compare explicitly sourced repeated history against a one-off change
and an availability conflict, holding effort fixed. Do not encode a weekday
rule or infer a long run from an unlabeled activity. Include actual step data
before evaluating an increase in dose. The snapshots do not measure adaptation
over a live 28-day course.

## Multi-week experiment (issue #660)

**Current:** a new conversation after a Monday long run can casually move it
to Sunday 13 days later. The desired outcome is a plan that carries forward or
deliberately changes the actual rhythm in pursuit of the goal. Sunday may be
exactly right when the athlete travels. No validator or weekday rule is added.

Run from the locked checkout. Each output row is a case followed by character
counts in the column order below. Use a new directory for each export.

```sh
python3 -m unittest tests.test_continuity
python3 -m evals.ab.continuity_replay
python3 -m evals.ab.continuity_replay --case regular --case shifted --case travel --out /tmp/coach-continuity-01
```

The replay captures normalized rows during one fake gateway read in its own
process. Never run its test patch within a serving process. The 42-day source
already contains records preceding the review horizon. The ordinary read
keeps aggregates but trims individual activities before that horizon. No extra
fetch or user statement supplies the history here. Using this in a product
would require projecting it from the same owner's scoped source **before**
that cut, preserving provider provenance and the product's retention limits.

| Arm | Change | Total characters, 17 packets |
| --- | --- | ---: |
| original | Current today + week read and both full texts | 882,559 |
| compact | Smaller planning view, same guidance | 616,543 |
| history | Add dated weekly maxima and recorded strength titles | 634,887 |
| advice | Same data, select existing advisory passages | 424,019 |
| cycle | Separate expired week and open outlook, surface gaps | 428,417 |
| decision | Named, unit-bearing rep series and observed rhythm | 437,824 |
| proposal | Remaining dates and shorter advisory guidance | 358,746 |
| evidence | Same proposal data with evidence attribution and precision language | 365,087 |
| remaining | Same guidance with explicit elapsed and remaining portions of each week | 367,961 |
| candidate | Use remaining only in a partially elapsed target week | 365,343 |
| athlete | Latest request after the read with a revised advisory aim | 367,519 |
| continuity | Candidate plus recorded running days immediately preceding today | 365,616 |

Use **continuity** for the next offline acceptance. Its instructions replace
the full training reference and most orchestration text only in these static
read-only packets. Earlier runs confused distance in metres with pace in
seconds, used elapsed dates, added a repetition without readable splits or
discounted a self-report. The column and date repairs addressed the former.
The latter two persisted in proposal despite the data change, motivating the
additional evidence paragraph. This is not guidance for a live write path.

In this synthetic August cycle each week contributes its longest timed observations including ties,
never a classification of the activity. Partial weeks and single observations
are possible. The comparison is descriptive; no particular gap is required.

The initial 60 external answers used Haiku 5.5 low effort with a fresh
context and checked packet receipt. Only 11 cases were answered on evidence,
one each. The proposal variant ran twice each on regular, shifted, travel and
return. Five answers used remaining. Candidate is a post-hoc selection whose
content bindings match evidence or remaining; no additional model run is
counted for selecting them. Nine content bindings matched the selected variant.
Eight additional answers completed the 17 cases. Six more tested the athlete
arm, which still prioritized the old goal and did not reliably address both
weekends. Exploratory selection reused cases. This is not a held-out estimate.

* For four Monday vs four Thursday observations the original answered Sunday
  both times. Proposal twice and evidence once each retained Monday vs Thursday
  despite the stale Monday plan. Travel kept Sunday on both variants.
* In evidence, stable reps with normal recovery led to a proposed sixth rep.
  Fatigue, fading and unreadable laps each led to holding at five. The faded
  answer read the series correctly but invented a precise fallback cutoff.
* Day 18 respected open dates, but evidence crowded several sessions into four
  days and did not explain the final week as well as proposal. The fatigue
  answer also misread cycle adjustment conditions as reasons to progress.
  Remaining separated elapsed days from the original week and showed three
  sessions and the following week on day 18. It still overstated a gap as
  missed work. For a fresh week its Thursday case moved the run to Sunday
  without accounting for the change. This motivated limiting the additional
  partial-week context to weeks actually in progress.
* The measured case recognized the athlete's comparison and distinguished its
  source. The unmeasured case withheld a race-result claim, though a single
  completed workout was weak support for an execution trend.

The final continuity variant adds an observed run sequence only when it
reaches yesterday and the target includes today. It does not choose a date.
This changed just one of 17 packets. Haiku still scheduled the Monday run.
Sonnet 5.5 moved it to Tuesday and cited both weekend runs. Sonnet also
retained the four Monday and four Thursday patterns vs Sunday for both on
the original read, and honored Sunday-only travel. It changed the primary
session for a new endurance goal on a packet identical to candidate for that
case. Haiku did not. Each Sonnet comparison is one trial per condition.
The 84 verified answers span all experiments (75 Haiku, 9 Sonnet). None
of these counts is a success rate.

Keep this out of production. Verify the remaining-week tradeoff, causal
reasoning, false precision, and behavior on unfamiliar histories and clients
before considering integration. This read omits editing structure and past
delivery detail. The tool catalogue, follow-up retrieval, safety across hosts,
and actual calendar effects are outside these packet measurements.
