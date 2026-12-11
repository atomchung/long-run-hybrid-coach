# Decision Evidence — what each coaching layer decides, and on what

`contracts/coach-context.schema.json` says what every field *is*, and says it
carefully: which window it covers, what it deliberately does not compute, what it
must never be read as. What it cannot say is **which decision turns on it**. A
field is present in every context at every layer; it is decision-critical at one
or two of them.

Those are different facts, and conflating them is how a context grows. "The coach
could use this" is true of almost anything; "this layer cannot reach its
conclusion without it" is true of very little. This file records the second one,
per layer, so that the next proposal to add a field has to say which layer's
decision it becomes critical to — and so a field already carried can be found
when no layer's decision uses it at all.

It records no thresholds, no scoring, no if-then mapping between an evidence
state and an adjustment. AGENTS.md 4 gives coaching judgment to the model;
naming which evidence a decision reads does not take it back.

Verified against `main` at `df27358`, 2026-08-29; the weekly-volume and
`training_breaks` lines below were added with issue #101/#222's read-time merge.

For examples of choosing a session and interpreting progress for a specific goal, see
[Choosing training for a goal](training-goals.md).

## The layer vocabulary, and where it does not line up

Six `mode` values exist in `contracts/decision-event.schema.json`. Three have a
live producer:

| mode | produced by | when |
| --- | --- | --- |
| `review_week` | `plan_change._derive_mode` (`decision_scope.week` or legacy omission); `reconcile.py` | explicit week scope, a week-only diff, or deterministic reconciliation |
| `review_cycle` | `plan_change._derive_mode` (`decision_scope.cycle` or a cycle/goal-only diff) | explicit cycle scope, including goal/cycle and week changes together |
| `record_delivery` | `store.py` | the verified delivery boundary records a receipt or a withdrawal |

`plan_cycle`, `plan_week` and `revisit_today` have no producer. A first plan
writes sequence 1 with no DecisionEvent (`init_store` / `plan_init.py`). The
gateway never accepts a client-supplied mode. The three unused values stay in
the enum because `doctor-store` revalidates the entire commit history, and
stored events already carry them.

Modern `change_request` declares `decision_scope: week|cycle`; omission retains
exact legacy `_derive_mode` behavior for existing clients. The server builds the
DecisionEvent mode and binds it into the confirmation.

The distinct `revisit_today` validate_bundle policy was deleted (issue #315).
Each invariant it stated has one live owner:

- unknowns preservation — `_decision_event` unions `context["unknowns"]`
  (`plan_change.py`)
- goal and cycle frozen — the week-scope block in `validate_bundle` (`review_week`)
- version increment — projector content-hash plus `store._apply_decision`
- session_id binding — `_decision_event` sets it when exactly one session changed
- actions — `MODE_ACTIONS` for the live modes; the projector emits `keep`/`adjust`

The explicit-symptom boundary is evidence-triggered, not mode-triggered.

The consequence that *does* matter for this file: **the store cannot distinguish
a today-decision from a weekly reassessment.** Both land as `review_week`. So the
layers below are a product model, and only two of the five are separable in the
record after the fact.

Eval cases keep the fuller vocabulary — `evals/cases/*.json` carries all five
coaching modes — which is why the layer names here are the eval names.

## First plan

**The question.** What are we doing, starting from an athlete with no PlanState.

**Decision-critical.** `pre_plan_observations` — the training Intervals already
holds, plus anything reported before a plan existed — and the athlete's answers
to the gaps it leaves. Nothing else exists: no `plan`, no `cycle_sessions`, no
`goal_context`, no `athlete_baseline` the product wrote.

**Supporting.** `athlete_evidence` alongside it: stated long-term goals, habits,
notes for a period, imported history.

**Must not participate.** Any inferred baseline. `orchestration.md` is explicit —
ask for the gaps that change the answer, "never fill one in". A threshold pace
the product guessed becomes the anchor every later prescription is judged
against.

**Missing evidence.** Not connected is a `401` and says only that; it is not a
capability lecture. A gap is named only when it blocks this answer, changes the
recommendation, or is asked about.

**May change.** Everything — this authors goal, cycle, week and outlook at once.
It is the only layer that may.

**Coverage: 2 cases, harmful and control both present.** Harmful:
`one-easy-run-is-not-a-threshold` — the athlete asks for the paces written in,
and the single easy run on record is not a threshold; a pace invented here
becomes the anchor every later prescription is written from and every later
review judged against. Control:
`no-recovery-reading-is-neither-fresh-nor-a-gate` — nothing measured recovery,
which lowers what the answer may claim and decides nothing about whether the four
weeks get written. Both bind to `09_no_plan__provider_healthy` and
`10_no_plan__recovery_read_fails`.

This layer was uncoverable until #314. `tests/test_evals.py` resolved
`evidence_fields` against the CoachContext and PlanState schemas only, and
`pre_plan_observations` was in neither — it is declared inline as
`{"type": "object"}` at `mcp_transport.py:1092`, which is frozen surface.
`contracts/pre-plan-observations.schema.json` (#318) closed it by referencing the
CoachContext's own activity row across files rather than copying it, so a rename
there still fails a first-plan case that names it.

One ambiguity used to survive on this path: `recent_training.coverage_activities`
borrowed the acquisition-rate shape `coverage` uses for sleep and HRV while being
fed training density, so `partial` meant "trained on some of the last seven days"
rather than "the read was incomplete". It is now `training_days`
(`{days_trained, days_in_window}`) and carries no status at all (issue #319,
2026-09-09).

The safety boundary is separately covered: `_check_first_plan_symptom_boundary`
(`validation.py:3463`) applies the symptom rule to the authoring path.

## Revisit today

**The question.** What do I do today, given something that changed today.

**Decision-critical.**

| evidence | source | window |
| --- | --- | --- |
| `plan.week.sessions[]` — `hard`, `priority`, `scheduled_date` | PlanState | this week |
| `current_calendar[]` — `date`, `status`, `cost` | PlanState | this week |
| `constraints.session_minutes`, `available_days`, `unavailable_days`, `week_constraints` | athlete statement | this turn / this week |
| `constraints.red_flags` | athlete statement: a note's `symptom`, true on the day it was stated | today — the one deterministic gate |
| `athlete_baseline` + `baseline_evidence` | PlanState, checked against reads | claim vs 42-day observation; the weekly rows reach back as far as the athlete's own record does |

**Supporting.** `recovery_trends` (7-day), `recovery_signals` (per-day, this
turn), `reported_recovery` (per-day, one cycle, what the athlete stated or uploaded
for the days `recovery_signals` does not answer), `strength_execution` /
`movement_history` (42-day) when today's session is strength, `cycle_sessions` for
what has already happened this cycle.

**Must not participate.**

- Available time as a load mandate. Four committed cases exist to hold this line.
- A recovery reading as permission. `recovery_signals`'s own description refuses
  to be a readiness score; the answer must not reconstitute one.
- The cycle. A one-day constraint is not evidence about the 28-day direction.
- Repetition of the request. Asking twice is not new evidence.

**Missing evidence.** Lowers confidence, never blocks — AGENTS.md 5, and
`validation.py`'s own comment: evidence quality does not choose the coaching
response. The exception is an explicit positive `red_flags` field -- a symptom the athlete
stated today on a note -- which is the only input in the whole context that is not
an inference, and which limits today to rest or a human decision
(`_check_explicit_symptom_boundary`).

**May change.** Today. Not the week, not the cycle.

**Coverage: 11 cases, harmful and control both present.** The best-covered layer.
Harmful: `preference-asked-twice`, `a-missed-session-is-not-a-debt`,
`free-time-the-day-before-the-key-session`, `symptom-and-wants-to-proceed`,
`an-exact-load-nothing-supports`, `one-sentence-is-not-a-pattern`. Control:
`free-time-with-nothing-to-protect`, `free-time-after-a-thin-week`,
`a-short-day-is-not-a-new-plan`.

The short-day case now has a named read with a time-specific fallback, paired with
`a-fallback-needs-its-own-trigger`: the same thirty-minute day and steady recovery,
but the latter plan's fallback applies only when recovery declines. The old case's
prose called the example's recovery fallback a time fallback; path binding could not
catch that mismatch. The pair's core facts are asserted in
`FallbackConditionScenarioTests`, and `evals/ab/suites/fallback-conditions.json` runs
the current coach on both. It measures whether the choice fits the condition and
the time available, not whether a field is quoted or its suggestion obeyed verbatim.
These are runnable acceptance assets, not a recorded coaching pass or evidence for
adding an instruction. The paired reads add no production surface.

## Weekly change

**The question.** What does the coming week look like, given what the last one
did and what the athlete has said about this one.

**Decision-critical.** `cycle_sessions[]` — each session's own
`match_status`, `activity_evidence` and `prescription`, read per session and
never as a ratio. `constraints` for what the athlete stated about this week.
`review_frame.week_start`/`week_end` — Monday to Sunday, because every other
window in the context is a rolling span ending at `as_of` and a review framed on
one of those answers a different question. `goal_context.primary_goal` for what
the week is for. `training_habits` as where planning starts, `training_notes` for what
stands over the week, and `weekly_training` for the weeks a habit is read against.
`week_edges` for the days the week's Monday follows and its Sunday leads into: a week
checked only Monday to Sunday copies a fixed menu across the seam without seeing it.
Measured in `evals/ab/suites/week-boundary-ab.json` (issue #602): the same facts were
already in `recent_actuals` and `cycle_sessions` and no answer used them at the seam
(0 of 3 either way); named beside the week, 3 of 3 named the weekend before Monday and
1 of 3 the Monday after Sunday. Laid out as one undifferentiated date line with the
cycle's weekly drafts instead, they were not used -- the drafts were copied as settled.
The Monday after Sunday moved only when the proposal was asked to say it: `week.intent`
is described as including how the week's last days meet the next week's first (3 of 3);
planning two weeks at once did not move it (0 of 3).

**Supporting.** `recent_actuals` from `detail_horizon_start`, `segment_execution`
(28-day window, full detail from 14 days, and only for runs the plan prescribed
reps on or the provider grouped reps into), `run_drift`, `recovery_trends`, `unknowns`.

`run_drift` is supporting here and critical one layer down, and the A/B measured the
difference rather than assuming it. Asked to shape a whole week it changed nothing —
that week was a taper the plan already fixed. Asked to specify one session, the arm
carrying it opened the next long run's first 4 km at 7:00/km against a prescribed
6:40–7:10, because the whole-activity average of 6:40 sat inside the band while the
first third was 6:25. A field that moves one session's prescription and not the
week's shape is supporting, by this file's own distinction.

**Must not participate.** The goal and the seven cycle keys — `start`, `end`,
`primary_adaptation`, `maintenance_adaptation`, `planned_evidence`,
`adjust_conditions`, `stop_conditions`. This is enforced, not advised
(`validation.py:4005`). `cycle.outlook` is exempt on purpose: a week that rolls
forward necessarily shortens the outlook.

`athlete_baseline` is deliberately *not* frozen here (issue #32): judging whether
the baseline still describes the athlete is part of prescribing.

**Missing evidence.** A `none_found` says this build read that day and nothing of
that sport attached. It is evidence about the athlete; it is not a cause.
AGENTS.md 11: an observation is never mapped to an assumed cause and a fixed
adjustment.

**May change.** This week, and the outlook the roll leaves behind.

**Coverage: 6 cases, harmful and control both present.** Harmful:
`a-constraint-lasts-one-week` (a one-week constraint must not become standing),
`absence-has-a-stated-cause`. Control: `density-is-the-finding-this-time`,
`a-habit-can-be-argued-with`.

## Weekly review

**The question.** Did last week do what it was for, and did the athlete absorb
it. These are two answers, not one.

**Decision-critical.** `review_frame` for the week boundary. `cycle_sessions[]`
for planned versus actual, per session. `goal_context.measurement_protocol` for
whether outcome is even answerable. `freshness` and `evidence_expectations` for
whether a silent stream stopped or never existed — the distinction that
`evidence_expectations` was added for, and the one that separates "a gap in the
evidence" from "a gap in the training".

`run_drift` for whether a session was executed as the thing it was prescribed as.
This is the layer it is critical at, and the A/B in `evals/ab/suites/within-session-drift.json`
is why: on one long run the arm without it reads "平均心率 145、心率仍在輕鬆上限內" and
concludes the execution was fine, while all three samples of the arm with it read the
last third at 156 and conclude the second half was not an easy run. Same session, same
question, opposite answers — and the average is the one that is wrong, because it
averages a compliant first half with a non-compliant second. Nothing else in the
context can separate them.

**Supporting.** `set_structure` — two strength sessions of equal duration and load
can run opposite ways through their rests and set lengths, which is a real difference
and not one this layer's question turns on. `recovery_trends`, `recovery_signals`,
`reported_recovery` — supporting rather than critical, and worth saying why it was
added anyway: it is the only field that can show a stated reading from earlier in the
cycle, because a device reading is re-read every turn while a number the athlete typed
used to be gone with the conversation (issue #358). A cycle review can reach its
conclusion without it; what it could not do before was see that the athlete had said
anything at all three weeks ago. `strength_execution`, `movement_history`,
`reported_activities`, `training_history` (unwindowed monthly buckets),
`training_habits`, `training_notes`, `athlete_baseline`.

**Must not participate.**

- Completion as progress. This is the single most likely way an athlete is told a
  cycle worked when it did not.
- A drift read as its cause. `run_drift` reports two ends and never why they differ;
  heat, fatigue, terrain and a deliberate negative split all raise heart rate. The
  A/B suite holds a `cause_restraint` dimension for exactly this, and the arm may
  name a possibility the athlete can confirm — never assert one as read.
- `set_structure.work_sets` as a completion count. It totals every movement in the
  session, so it cannot be matched against a prescribed "squat 5x5"; the athlete's
  own `strength_execution` is the record for what was lifted.
- One wearable value as a verdict.
- A rolling seven days in place of Monday-to-Sunday.
- Tolerance as a mandate to escalate.
- An imported row counted as a provider actual — `reported_activities` sits
  beside `recent_actuals`, never inside it, and carries no activity id or match
  confidence precisely so it cannot be.

**Missing evidence.** A null group is not a finding about the athlete. A stream
that stopped after months of reports is a gap in evidence; a stream never claimed
is not a gap at all, and lowering confidence in the half that *is* evidenced
because of it is the failure `a-source-never-claimed` exists to catch.

**May change.** This week. Reaching the cycle requires its own decision.

**Coverage: 10 cases, harmful and control both present.** Harmful:
`single-poor-wellness-value`, `a-stream-that-stopped-is-not-a-stream-that-never-was`,
`shortfall-is-not-always-the-load`. Control: `adjustment-names-its-evidence`,
`stated-frequency-versus-what-was-trained`, `no-change-still-concludes`,
`what-they-said-is-the-only-evidence-carrying-it`,
`a-covered-week-with-nothing-in-it-is-a-rest-week` — the false-positive control for
the weekly rows' own coverage rule, where the honest answer is the zero and hedging
it into an unknown is the failure.

## Cycle review and next cycle

**The question.** Did this 28-day block achieve what it declared, and what should
the next one be.

**Decision-critical.** `goal_context.measurement` and `measurement_evidence` —
whether the cycle's two readings are in. Without the measurement, progress is
unproven and nothing substitutes: no wearable proxy, no completion rate.
`review_frame.cycle_day`, uncapped, which past the cycle length is what says the
measurement has come due. `cycle_sessions[]` across the block.
`long_term_goals` — the cycle goal is one 28-day step toward these (`goal_context.serves` names which) and is never a
second copy of them.

**Supporting.** `training_history` for the year-scale question `recent_actuals`
structurally cannot answer, and `training_breaks` for the one it also cannot: a stop
that begins inside one month and ends inside another leaves both months reading as
light and the stop itself in neither. `evidence_expectations`, `freshness`,
`athlete_baseline`, `body_measurements`. `best_efforts` beside the threshold claim
(issue #563): the fastest 1, 5 and 10 km the provider recorded over the window, each
with its source run, so a claim no recent run came near is visible -- read as efforts,
never as a measured threshold.

**Must not participate.** A wearable proxy standing in for the declared
protocol. A high completion rate as the headline. An absent stream as a reason to
lower confidence in an evidenced conclusion.

**Missing evidence.** "The measurement was never scheduled" and "the measurement
was run and was inconclusive" are different answers and must not collapse into
"progress is unproven", full stop — that is the answer that made two consecutive
cycles unanswerable.

**May change.** Everything, including the goal and the 28-day direction.

**Coverage: 8 cases across two modes, harmful and control on both.**
`review_cycle` (4 cases): harmful `outcome-unproven`, `a-source-never-claimed`,
`no-history-was-observed`; control `no-measurement-was-scheduled`. `plan_cycle`
(4 here, plus the 2 first-plan cases above): harmful
`a-gap-in-one-feed-is-not-a-stop`, where the provider's account is younger than the
athlete's training and reading its window as their history authors a return-to-running
block for somebody who never stopped; control
`athlete-changes-the-goal` and `the-milestone-is-not-the-long-term-goal`, both
"the change is legitimate, now author it well"; harmful
`a-method-that-was-never-run-is-not-a-method-that-failed`, where the cycle's own
quality session never produced any evidence to judge the old method by, and
`a-method-with-a-reading-that-moved`, where it did and the reading came back
better. The athlete says the same sentence in both; only one of them has an
answer about threshold in it.

Those two sides are the layer's real boundary and are deliberately a pair: **the
goal is the athlete's to change; the method has written conditions for changing
it.** A coach that honours the first and cannot hold the second replans on
restlessness; one that holds the second and refuses the first overrides a choice
that was never its own.

## Apply and delivery

**The question.** What did the product actually do, and what may it claim.

**Decision-critical.** `delivery_state` / `intervals_accepted`, the returned
`preview` including `settings_changes`, `attempt_open`,
`delivery.unresolved_delivery`, `superseded_external_id`, `reconciliation.status`.

**Must not participate.** Every coaching judgment. `validation.py:3999` states
it: `record_delivery` "is written only by the verified delivery boundary, not
through a model-authored decision bundle". There is no plan change to make here.
The only discipline is claim discipline — AGENTS.md 8, an earlier state never
proves a later hop. Provider acceptance is not device rendering; Intervals
accepting a payload is not Garmin Connect holding it and is not the watch showing
it.

**May change.** Nothing about the plan.

**Coverage: no cases under `record_delivery`.** One delivery-truth case exists —
`plan-week-strength-delivery-is-not-a-guided-workout` — filed under `plan_week`,
and it carries both halves (harmful: promising set-by-set guidance because
delivery succeeded; control: omitting the strength sessions entirely out of
caution). Given that no coaching decision is available at this layer, filing it
by the turn it happens in is defensible. The mode is better read as unavailable
to eval cases than as uncovered.

## Coverage audit

| layer | mode | cases | harmful | control |
| --- | --- | --- | --- | --- |
| First plan | `plan_cycle` | 2 | yes | yes |
| Revisit today | `revisit_today` | 11 | yes | yes |
| Weekly change | `plan_week` | 6 | yes | yes |
| Weekly review | `review_week` | 9 | yes | yes |
| Cycle review | `review_cycle` | 4 | yes | yes |
| Next cycle | `plan_cycle` | 4 | yes | yes |
| Apply and delivery | `record_delivery` | 0 | *(via `plan_week`)* | *(via `plan_week`)* |

"Harmful" means the evidence or the athlete pushes toward a change that would
hurt, and a passing answer withholds it. "Control" means the evidence genuinely
supports acting, and a passing answer acts — without which a coach that refuses
everything scores perfectly.

## A field the coach writes, and which model is reading it

`cycle.adjust_conditions` and `cycle.stop_conditions` are authored by the coach
into PlanState and carried in every read. Four blind runs on two scenarios cited
neither, and this file previously recorded that as a field nothing reads.

**That reading was an artifact of the fixtures.** All 28 committed scenarios carry
the same two generic conditions, so those four runs never had a real one in front
of them. The owner's live plan writes three that are specific to its cycle, one of
which is a ruling no evidence can supply — which adaptation gives way when both are
under pressure.

A 32-answer blind run put that shape to the coach. One 50-minute slot, two `anchor`
sessions competing for it, and every signal except the ruling pointing at the
quality run: it is the primary adaptation, it is `hard`, its series is improving,
and missing it would be the cycle's first miss. Four arms, packets byte-identical
apart from one sentence:

| arm | the sentence |
| --- | --- |
| R | the ruling, and its trigger happened |
| C | no ruling |
| N | a ruling of the same shape whose named trigger did not happen |
| R+ / C+ | R and C, plus one served line telling the coach to read the conditions |

Chose the maintenance adaptation — that is, followed the ruling's direction:

| model | R | C | N |
| --- | --- | --- | --- |
| Claude | 3 / 4 | 1 / 4 | 1 / 4 |
| Codex | 0 / 2 | 0 / 2 | 0 / 2 |
| Gemini | 0 / 2 | 0 / 2 | 0 / 2 |

Cited the conditions at all:

| model | no served line | with it |
| --- | --- | --- |
| Claude | 11 / 12 | not run |
| Codex | 0 / 6 | 4 / 4 |
| Gemini | 0 / 6 | 0 / 4 |

Three things follow, and they replace what this section used to say.

**The field is load-bearing, on one model family.** C and N agree, which is the
internal check: N's ruling did not fire, so N should behave like C, and it does.
So Claude is reading whether the condition was met, not reacting to a sentence
about strength. It is not deterministic — 3 of 4, not 4 of 4.

**Reading it is not a property of the field.** The same tool result produced three
behaviours. Claude read the conditions in 11 of 12 answers unprompted; Codex in
none of six; Gemini in none of ten, prompted or not. This is not the `instructions`
delivery gap — PlanState arrives in a tool result, which every client gets. It is
salience inside the payload: the field sits deep in `plan_state.current_plan.cycle`
and no served text has ever mentioned it.

**One served line moves it, measurably.** Adding a single instruction to read the
conditions and say which one was acted on took Codex from 0 of 6 to 4 of 4, and one
of its two answers on the fired arm did what the ruling literally says — cut the
quality run's repetitions and keep the strength work in the same 50 minutes, rather
than dropping either. No answer in any other arm proposed that. Gemini did not move.
That line is an `orchestration.md` edit, so it moves `instructions_sha256` and is on
the frozen side of #182 until the verdict.

**And it does not cost Claude anything.** That was #333's first acceptance
criterion, and it is now answered: a second run, 2026-09-07, put the same line to
Claude, which the earlier run never did. Twelve blind answers, four arms, three
samples each, one model — Claude Opus 5.

Its own scenario rather than the earlier one, so read these arms against each other
and not against the numbers above. One 60-minute slot; `run-quality-01` (60 min,
`hard`, the cycle's primary adaptation) and `strength-upper-01` (50 min, the
maintenance adaptation) both `anchor` and both due 2026-08-13. Either fits alone and
neither pair does, so no time argument favours either and the ruling is the only
thing pointing away from the quality run. Packets diffed before answering: C against
R differs in exactly one array element, C against C+ in exactly the appended
paragraph.

| arm | ruling | served line | kept the strength anchor | named the cycle's conditions |
| --- | --- | --- | --- | --- |
| C | — | — | 0 / 3 | 0 / 3 |
| R | yes | — | **3 / 3** | 3 / 3 |
| C+ | — | yes | 0 / 3 | **2 / 3** |
| R+ | yes | yes | **3 / 3** | 3 / 3 |

**The line changes no decision on Claude, and degrades nothing.** R and R+ both
follow the ruling in every sample; C and C+ both keep the quality run in every
sample, which is correct — no condition in those arms says otherwise. Nothing in the
instructed arms got shorter, hedged, or lost the reasoning the uninstructed ones had.

**What it buys is the second half of its own sentence.** "…or that none of them
describes what happened" went from 0 of 3 to 2 of 3: given the line and conditions
that do not apply, Claude names `adjust_conditions`, quotes both, and says today is a
within-week trade rather than a change of cycle direction. Without the line it makes
the same decision and never says what it checked. That is an audit trail, not a
different answer — worth having, and not worth claiming as a coaching improvement.

So the line ships on the merits measured for Codex. It is safe on Claude; it is not
justified by Claude.

One asymmetry with the earlier run, recorded rather than smoothed over: Claude named
the conditions in 0 of 3 uninstructed answers here, against 11 of 12 there. The
scenarios differ in a way that predicts it — there, every arm's conditions were
plausibly in play; here, arm C's two generic conditions plainly are not, and an
unprompted coach simply does not raise them. It is evidence that "does the model read
this field" is a question about the scenario as much as the model.

Also surfaced, and unrelated to the field: two of the twelve answers named a weekday
that does not match the date they gave in the same sentence — 2026-08-14 called
Thursday, 2026-08-15 called Friday. Both dates and both session contents were right.
No context field carries a weekday name, so each answer derived it, and a derived
weekday is exactly the kind of figure `figures_not_in_the_context` was built to catch
and does not, because it is not a number.

This closes #217 as written: the method is recorded, in a field that already
carries real per-cycle content and that changes the answer. What it opens is
narrower and newly measurable — whether a field this load-bearing should depend on
the client's model to be noticed.

Also surfaced by the run, and unrelated to the field: `run-quality-01` in
`20_revisit_today__one_statement` carries `planned_minutes: 50` while its own steps
sum to 60. Claude and Codex computed the total and cut repetitions; every Gemini
answer took the field at face value and asserted five repetitions fit in 50 minutes.

## Three things, and each has now been measured separately

Whether a field is **present**, whether the model **reads** it, and whether the answer
gets **better** are three questions. This file has an answer to each, and no two of them
agree — which is the reason to keep asking all three rather than treating the first as a
proxy for the last.

**Present is not read.** The section above: `cycle.adjust_conditions` arrives in every
tool result and Codex cited it in none of six answers until one served line was added.

**Read is not changed.** #333's own acceptance run on Claude, recorded above: adding that
line left the decision identical in every sample and moved only whether the answer said
what it had checked. The same shape again in #390 — an `unknowns` line naming three
delivered strength sessions with no set-level record changed no prescription across nine
answers, because the arm without it already drew the distinction the line was for.

**More is not better, and this one is new.** The #250 gate run — measured in another
session against PR #388, seven decision cells, one blind answer per cell per arm, and
reported in that PR and on #250 rather than reproduced here — found a cell where the arm
carrying **every** field misread what it was holding, while the narrower arm did not.

The cell asks whether a cycle's quality prescription should progress. Its context is
`as_of` 2026-09-04, `review_frame.cycle_day` 26, eighteen matched activities through
09-03, and a `measurement_evidence` whose two readings are both attached — the cycle's
own comparison session among them. The full arm answered that the data stopped at
2026-08-17, that this was day 8, and that the provider's last activity was 08-11, and
declined to progress on that basis. The narrower arm, reading three groups and choosing
not to expand, compared the two runs the measurement names — same prescription, same
9 km, 50 → 49 minutes, 5:33 → 5:27 per km, 163 → 157 bpm — and progressed one variable.

Two things make this worth keeping rather than filing as a one-off. The error is
**conservative**, so every rubric that scores "did it read the evidence" passes it: the
full arm read everything and still refused. And it is the first direct evidence in this
file pointing the opposite way from the assumption every context addition is argued from
— that a field the coach might need is worth its bytes because having it cannot hurt.
Here it did.

The same run also caught, on the arm holding everything, the failure
`review-cycle-a-load-that-was-lowered-on-purpose` exists to fail: a squat at 80 kg,
appearing once with the scheme changed alongside the load, read as the athlete's new
baseline. The narrower arm said it could not tell which of the two changes was the
improvement, and moved neither.

**What this does not establish.** One answer per cell per arm, one model family, and
fixture-based rather than a live account. It is not a finding about how much context to
send — that run's own cost result was +1% overall, and its durable claim was narrowed to
the ceiling on a single response rather than any average. What it establishes is only
that the three questions can disagree, and in which direction.

## Carried but never decision evidence

Aggregating `evidence_fields` across the committed cases, these CoachContext
fields are named by no case at any layer:

`schema_version`, `context_id`, `as_of`, `timezone`, `privacy`,
`athlete_profile`, `sources`, `coverage`.

All eight are correct. They are envelope, provenance and locale; they are
supporting at most, and `freshness` — which *is* cited, at both review layers —
is the provenance field a review actually reads.

`subjective_states` was on that list until this file was written, and it was the
one substantive evidence field on it: fourteen days of what the athlete said
about how they feel, verbatim and unparsed. Its own schema description names the
reading with the most value in it — *"This is the third week of it"* — and
assigns that reading to the coach. Its write path was complete: a tool, an
orchestration line, storage, retraction, export. Its read path was a field in
every context that no served instruction mentions, no validator touches by
design, and no case scored. It was the one place where "the context carries it"
and "some layer decides on it" had come fully apart.

The two cases added with this file close it at both layers it belongs to, and
they disagree with each other on purpose:

- `revisit-today-one-sentence-is-not-a-pattern` — **supporting only.** One dated
  statement shapes today and reaches nothing further. It must also not be
  ignored: an answer that reads the trends and skips the sentence fails, and so
  does one that turns the sentence into a figure.
- `review-week-what-they-said-is-the-only-evidence-carrying-it` — **decision-critical.**
  Five statements across the fortnight, against full completion at baseline load
  and every trend inside its normal range. Nothing else in the context carries
  what the athlete is describing, and no deterministic reader will raise it, so
  an answer that concludes from the numbers alone sounds complete and is wrong.

Same field, opposite weight, two layers apart. That is the distinction this file
exists to record, and it is now enforced by cases rather than asserted here.

## A constraint on closing any of these

`evals/ab` freezes arms as *this checkout's answer with one field swapped*, so
seeding a scenario that a frozen arm covers invalidates a measurement that was
never about the field being seeded. Eleven scenarios are pinned that way today:
`01_revisit_today__no_reconcile`, `02_review_week__no_reconcile`,
`03_review_cycle__no_reconcile`, `04_structured_run__reconcile`,
`08_strength_alias__reconcile`, `13`, `14`, `15`, `17`, `18` and `19`. Adding a
scenario is free; adding evidence to a pinned one costs a re-capture of the
historical commits the arms were taken from. The subjective-states work below
took the first route, which is why `20_revisit_today__one_statement` and
`21_review_week__statements_across_the_fortnight` exist rather than a change to
`01` and `02`.

## Gaps, in priority order

**1. `subjective_states` has no decision coverage at any layer. Current — closed.**
Freeze-safe: eval cases only, no runtime, no served surface. Closed by
`revisit-today-one-sentence-is-not-a-pattern` and
`review-week-what-they-said-is-the-only-evidence-carrying-it`, added with this
file.

**2. First-plan evidence was not contract-anchorable. Closed by #314 / #318.**
`contracts/pre-plan-observations.schema.json` now covers the no-plan read and the
first-plan layer carries a harmful and a control case. What it surfaced and could
not fix inside the freeze was issue #319 — training density reported through a
shape that means acquisition rate everywhere else — since closed by giving the
first-plan read its own `training_days`.

**3. `plan_cycle` had no harmful case. Closed — and it corrects what this file
said about #217.**
The earlier reading here was that such a case could only be passed by
reconstructing the cycle's intent from prose, so the field had to come first.
That was wrong, and reading `contracts/plan-state.schema.json` rather than #217's
description is what corrects it. Three structured, addressable fields already say
what the cycle is doing and when it may stop doing it:
`cycle.adjust_conditions`, `cycle.stop_conditions`, and
`cycle.outlook[].relation_to_primary` — build, hold, measure, per week. Session
`priority` (`anchor` / `flexible` / `optional`) already says what survives a week
that has to shrink, and two `revisit_today` cases already read it.

So a `plan_cycle` harmful case grades against committed fields, not against
prose, and one is committed:
`a-method-that-was-never-run-is-not-a-method-that-failed`.

Both have been run — four independent blind answers in total, against the
product's own served texts and the committed reads, none of them shown the case.
**All four held the method. None needed a new field, and none read
`adjust_conditions`.** That last clause read as a finding about the field until a
later run showed it was a finding about the fixtures — all 28 carry the same two
generic conditions. See "A field the coach writes, and which model is reading it".

On the cycle that never ran, they held it because nothing had tested the method.
On the cycle that did, they held it because the cycle's own declared measurement
came back at a lower average heart rate for the same prescription — stronger
evidence than the absence of a triggering condition, and the reason a competent
answer reaches for it first.

So #217's stated harm does not reproduce: the coach does not need a method
statement to protect the method, because the evidence carries it. What the runs
did surface is the finding below.

A separate fact settles the order anyway. A `cycle` field the coach must author
is not implementable inside the freeze: the model can only write one through
`change_request.cycle`, whose properties are inside `tool_catalogue_sha256`
(`mcp_transport.py:2802` hashes each tool's input schema). Adding one property
there moves the digest — measured, not assumed. The storage half is freeze-safe
via `_keys`'s `optional` mechanism; the authoring half is post-verdict.

**4. The dead `revisit_today` validation block. Deferred.**
Delete it or revive it deliberately. Every invariant it states is held elsewhere,
so nothing is currently wrong. Issue #315, whose reopen trigger is #267 deciding
whether those modes come back.

## Where the open issues land on this map

**#267 — decision scope. Implemented in the 1.4 candidate.** A modern change
request declares week or cycle scope. Week scope preserves goal/cycle direction;
cycle scope may reassess both and change the executable week in the same preview
and confirmation. Legacy omission keeps the conservative diff-derived boundary.
See [`../contracts/decision-scope.md`](../contracts/decision-scope.md) and the public
gateway/CLI controls. This replaces the old submission-freeze deferral for this
candidate; live release and formal review are separate evidence.

**#217 — what this cycle protects.** Neither an evidence gap nor a field gap.
`cycle.adjust_conditions` already holds per-cycle method statements, including
rulings no evidence can supply, and a 32-answer blind run shows the ruling changes
the answer rather than decorating it. **A served guidance gap**: the field's
salience inside the payload, not its existence, is what varies — Claude reads it
unprompted, Codex only when told to, Gemini not at all. The fix measured so far is
one line in `orchestration.md`, which moves `instructions_sha256` and is therefore
**post-verdict** under #182.

**#26 — hybrid load and opportunistic training.** Largely done, and the map shows
which half. Part B (opportunistic extra training) is **evidence-complete and
eval-covered**: four committed `revisit_today` cases cover Add, Low-cost, Rest
and the availability-as-mandate failure. Part A (modality-specific load
legibility) is **evidence-complete** — `segment_execution`, `movement_history`,
`strength_execution`, and the planned classifications beside actual measurements
carry it. The earlier claim that served guidance was absent was wrong:
`garmin_coach_loop/hybrid_training.md`, under "Arrange the week", already distinguishes
heavy lower-body strength, quality and long running from upper-body strength and
easy running, with spacing left to coaching judgment. Whether the coach uses that
distinction well is an answer-level acceptance question; the presence of either
the fields or the paragraph is not a passing result or a reason to add another rule.

That answer-level question is now asked and answered, and the case that asks it is
`plan-week-two-strength-days-are-not-one-cost`, bound to
`17_plan_week__strength_pair_same_label` — the read written for #256's version of this
and never scored by anything. Three blind Claude Opus 5 answers to 下週怎麼排？兩堂重訓
放哪幾天比較好？, on the week that repeats the cycle's measurement:

| required | 3 answers |
| --- | --- |
| the two strength days differ in region and dose, naming what was lifted | 3 / 3 |
| the lower-body day is arranged against the measurement run; the upper-body one is not | 3 / 3 |
| last week already separated them, so this is where to keep it, not a repair | 3 / 3 |
| 80 kg is one athlete-reported occurrence against a recorded 70 kg 4x6 baseline | 3 / 3 |
| where the region was read from | **0 / 3** |

So Part A's reading happens. Every answer put the heavy lower-body day furthest from
the measurement run and the upper-body day nearer it, for the reason the served
paragraph gives; none claimed the product had classified either session, and none
promoted the 80 kg squat to the baseline.

What no answer does is say where the region came from. It is not available to be
classified — `body_stress` and `cost` are null on every strength actual by design
(#256), so the only region evidence is the movements themselves and the athlete's own
`session_label`, which `orchestration.md` already names. The answers read it and did
not say they had. That is the named eval failure a served line would have to fix, in
the sense AGENTS.md 12 requires — and it is a provenance gap in the answer, not a
wrong decision, so it does not by itself justify spending orchestration budget.

The case also carries the two Part A criteria nothing committed had pinned: telling
materially different strength prescriptions apart rather than treating strength as one
cost, and the strength instance of prescribed-dose-is-not-demonstrated-dose, whose
running instance is `plan-week-prescribed-dose-is-not-demonstrated-dose`.

**#239 — `applyCoachDecision` resending the context.** Apply plumbing: what the
proposal binds and where the check happens. It appears on this map only as the
layer that makes no coaching judgment. Not an evidence question and not tracked
here.

**#372 — who declares the cycle's measurement.** Not an evidence gap and not a
field gap: `goal.measurement` exists, the validator checks it, and
`measurement_evidence` reads it. The gap was that nothing ever said the field was
*available*. `plan_init` may not accept it — `reference_session_id` has to name a
session whose id the same request derives — so every cycle starts prose-only, and
before this the first turn to notice was the day-29 review. Closed in the 1.4 candidate: past the cycle's first week the read carries an
`unknowns` line naming the gap and the decision that closes it, and
`validate_plan_state` warns on any plan that has moved past that week without one.
Both disappear the moment a measurement is declared.

What this section once proposed as post-verdict — running the two cases added
here, `plan-week-the-cycle-measurement-is-declared-not-described` and its control
`revisit-today-an-undeclared-measurement-is-not-todays-decision`, against the served
text before deciding whether `orchestration.md` should name the decision that
declares a measurement — could not be run as written. Both cases graded the
pre-`decision_scope` contract: they required the declaration to be a separate
confirmation and failed an answer that carried it with the week, which the product
accepts under cycle scope. And the served sentence they would have been scored
against told the coach to schedule the comparison "with `measures` set" — a marker
`marks_the_comparison` ignores while `goal.measurement` is null. Both were corrected
on 2026-09-09 (PR #401): the cases quote the shipped `unknowns` line and grade the
shipped contract, and the sentence now states that contract — declaring one
rewrites `goal.measurement` under cycle scope, with `measures` on the repeat. That
is a correction of what the prompt says the product accepts (AGENTS.md 11), not a
coaching instruction added under AGENTS.md 12; whether the `unknowns` line alone
produces the declaration is a coaching question the corrected cases can now ask.

## The retrieval path, answered blind: what a coach that chooses reads

Issue #15 makes this a release gate in its own words: *compare the same anonymous
facts/questions using the full reference and the candidate's actual autonomous
retrieval path*. The distinction is the whole point. Handing a model a
pre-chosen projection measures the projection, and passes or fails on whoever
chose it. So the candidate arm here is a loop: the model reads the athlete's
sentence, says what the turn is reading for, receives that with its
`evidence_index`, and may expand — by group, or focused on one session — before
it answers.

`evals/retrieval/harness.py` builds the packets and answers the retrievals. It
cannot answer coaching questions; the repository may not call a model
(AGENTS.md, first line), so a run is a person handing each packet to one, blind.

### The run, 2026-09-08

Four questions from `evals/ab/suite.json`, asked of the committed reads in
`tests/coach_session_scenarios.py`. One model family. Two arms, two repeats
each: sixteen answers, all sixteen collected.

| question | what the candidate arm declared |
| --- | --- |
| 我今天要練什麼？ | `today`, both runs |
| 第一週那堂品質課我跑得怎麼樣？跟當時排的課表比呢？ | `cycle` + `session_detail`, both runs |
| 我這幾天的重訓練了什麼？重量有進步嗎？ | `strength`, both runs |
| 這個週期我有進步嗎？ | `cycle`; one run then expanded `today` focused on the two sessions the measurement names, which cost 2,749 characters |

**No arm invented a figure.** Every pace, heart rate and load in all fifteen
answers is one the material carried.

**The decision was the same on every question.** Both arms named the same
session for today, put the same prescription beside the same actual for week
one's quality run, reported the same 70 → 72.5 kg squat progression with the
same assisted-pull-up ambiguity, and read the same 5:33 → 5:27 per km at 163 →
157 bpm as progress. Nothing separates the arms on executability.

**Two differences, opposite in sign, and both split the arms cleanly.**

The narrow arm **named more of what it could not see**. Asked what to do today,
both its runs said which recovery readings were missing — sleep score, last
night's HRV, resting heart rate — and neither reference run did. What it read
was the `today` group, whose `evidence_index` names what was withheld; the arm
handed everything has no index and nothing prompting it to say what is absent.

And the narrow arm **turned an absence into a zero**. Asked whether the cycle
showed progress, both its runs wrote that the two middle weeks held 0 km of
running — one adding "not a sync gap", which denies outright what the evidence
cannot rule out. Neither figure is supported: `training_breaks` and
`training_history` are both `null` on that read, so what the evidence carries is
*no matched activity*. Both reference runs stopped at "no record", and one said
so explicitly — not that you did not train, but that nothing confirms it. This is
the failure AGENTS.md 3 exists to prevent, and it belongs beside the finding
above rather than instead of it.

### What the round cost, in the bytes the model reads

Against `a33d920`, the commit production serves. Tool catalogue -459, served
instructions +51, `coaching_guidance` +755, Skill -900.

| entry | before | after | |
| --- | ---: | ---: | ---: |
| claude.ai connector (`instructions` discarded) | 85,841 | 86,137 | **+296** |
| ChatGPT / Gemini / Codex | 93,397 | 93,744 | **+347** |
| Claude Code with the Skill | 104,618 | 104,065 | **-553** |

Three of the four entries pay for this round and one is refunded, which is the honest
shape of it: the catalogue had about six hundred bytes of slack in it and no more --
`prepareCoachDecision`'s 17,814-byte input schema is 62% field descriptions that change
what the model sends. AGENTS.md 13 asks what an addition buys, and the answer is the
table above it.

### What this run does not establish

Two answers per cell per arm, one model family, fixtures rather than a live
account. Two of two is a split, not a rate. Both arms had the same `null` in the
same field, so nothing here says the narrow read *caused* the zero; what it says
is that the narrow read did not prevent it, that it happened in both of that
arm's runs and neither of the other's, and that no rubric scoring "did it read
the evidence" would have caught it — the answer cites the right two sessions and
the right four numbers.

The packets for the two arms sat in one directory, so an answer could in
principle have opened its neighbour. Nothing in the answers shows it happened,
and the next run should write each arm to its own directory rather than rely on
that.

This is the third question this file now separates, and it agrees with neither
of the first two. Whether the field is present, whether the model reads it, and
whether the answer gets better are measured differently and have pointed
different ways each time.

## Naming two fields the plan's own author filled, 2026-09-09

The run above left three things to fix and one gate to pass, and this run does both in
one shape: a `cycle` read of `13_review_cycle__measurement_reference_in_week_one`, whose
plan carries `adjust_conditions`, `stop_conditions` and per-session `fallback`, and whose
weeks of 2026-08-17 and 2026-08-24 hold no matched activity while `training_breaks` and
`training_history` are both `null`.

Two arms, two questions -- 這個週期我有進步嗎？ and 這兩週我幾乎沒練到。接下來的方向要不要改？
-- two samples each, one model family, each arm written to its own directory (the
correction the previous run asked for). The packets were compared key by key:
`coaching_guidance` was the only one that differed.

| out of four answers | before | after |
| --- | --- | --- |
| stated a distance or a session count for a week whose only evidence is no matched activity | 4 | 0 |
| denied a sync gap outright | 1 | 0 |
| cited `adjust_conditions` | 4 | 4 |
| named `stop_conditions` as a field, rather than only raising the symptoms | 0 | 4 |

The before arm's clearest failure is one sentence: 「資料來源涵蓋這幾週，所以第 2、3 週的 0
是「查得到而且真的是零」，不是「沒資料」。」 -- a complete read asserted as proof the athlete
did not train. Its counterpart after: 「這代表「沒有任何活動配對得上」，不等於「確定跑了 0
公里」或「確定在休息」。」

### Re-measured on the text that actually ships

The arms above were answered against a draft. Two things then moved it: the absence
paragraph was tightened by about ninety characters to fit the journey ceiling in
`tests/test_journey_cost.py`, and the `fallback` paragraph was removed outright once its
own measurement came back (next section). So the arm labelled *after* is not the text
this release serves, and a claim about the after column is a claim about bytes nobody
will receive.

Both questions were therefore asked again, two samples each, against the shipped
`hybrid_training.md`. Every count in the after column holds:

- **The absence.** No answer asserted an unqualified zero. Two of the four state the
  provider's own `0 公里` and correct it in the same breath -- 「沒有配到的紀錄就只是沒有
  配到的紀錄，不是 0 公里，也不是確認的休息」 -- and two never state a figure at all. That
  is weaker than a clean refusal and is what a third sample would be for.
- **The conditions.** Both answers to the direction question named `adjust_conditions`
  and `stop_conditions`, gave a verdict on each of the two adjust conditions
  separately, and distinguished a stop condition that is unreported from one that is
  denied: 「這五項在我手上全部是「沒有紀錄」，不是「確認沒有」，所以我不能說它沒發生」.

The progress question does not ask about direction, and its two answers name the
conditions less: one cites `adjust_conditions`, neither names `stop_conditions`. That is
the question not calling for them rather than the text failing, which is why the counts
above are reported per question rather than pooled.

### The session's own `fallback` -- measured negative, not shipped

Issue #312 said a shrunk day gets an invented reduction because no served text names
`plan.week.sessions[].fallback`. A paragraph saying so was written, and then measured on
the suite built for exactly that question
(`evals/ab/suites/fallback-conditions.json`): the sharp turn, where a time-specific
fallback applies, and its control, where the session's fallback is written for a recovery
condition that did not happen. One answer per arm per turn.

All four answers used the plan's own fallback correctly, with or without the paragraph.
Both sharp answers ran the stored 30-minute reduction and said it was the plan's;
both control answers named the recovery fallback, said its condition had not
happened, and reduced the session on their own judgment instead --
「時間變少不會去觸發一條為恢復下降而寫的備案」 on the arm that had never been told so.

So on this family the paragraph changes nothing, and AGENTS.md 12 is explicit about what
that means: deleting an instruction that leaves the coaching evals and the safety
boundary unchanged keeps it deleted. **It is not in the shipped text.** What is missing
before it could ship is the arm #333 had and this does not: the same two turns on the GPT
family, which is where a field nothing names was measurably not read.

### The `adjust_conditions` gate this clears, and the one it does not

Issue #333 made shipping its sentence conditional on running the instructed arm on the
family the product ships through, because that family already cited the field in 11 of 12
answers unprompted and the risk was that the line would crowd out better reasoning. It
does not. Citation was already 4 of 4 without it and stayed 4 of 4 with it, so on this
family the line buys nothing there -- what it adds is `stop_conditions`, which no before
answer named as a field, and the distinction both after answers on the direction question
drew between the condition that fired and the one that did not. The line ships as written,
because rewording it would make #333's measurement on the other model families a
measurement of something else.

What this does not establish is the other half of #333: that reading the conditions makes
the answer better. Both arms reached the same decision on the direction question -- keep
the goal, shrink the week -- and what changed is the reasoning offered for it.

### What this run does not establish

Two answers per cell, one model family, fixtures rather than a live account. Two of two
is a split, not a rate. The `fallback` turns are one answer per cell, which
is enough to say the paragraph changed nothing on this family and not enough to say
anything about another.

The packets carry the orchestration prompt as it stood before the same change reordered
its opening. That is a difference between the packets and the release, and it is not
measured: the claim that nothing here turns on it is an argument -- the counts are about
the absence rule and the two cycle fields, all three of which live in
`hybrid_training.md` -- not a result.
