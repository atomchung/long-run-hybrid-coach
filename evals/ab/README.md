# One question, three context builds

`evals/README.md` names the gap this fills:

> A manual run cannot be replayed, so it cannot show whether a change improved anything
> or only moved it, which is what a prompt change most needs to prove.

A context change needs to prove the same thing, and issue #240 §3 is one. A
`cycle_sessions` row from before the previous calendar week stopped carrying what its
session prescribed. Whether that costs the coach anything is a question about answers,
not about characters — so this asks the same coaching question of the build before the
change, the build after it, and whatever this checkout does today, and keeps the three
answers.

It runs on the reads in [`tests/coach_session_scenarios.py`](../../tests/coach_session_scenarios.py)
rather than on reads of its own. Those are already committed, already deterministic, and
already what `startCoachSession` hands back; a second set here would be the copy nobody
edits.

## What is held fixed, and what varies

| | |
| --- | --- |
| held fixed | the question, the served orchestration prompt, the training reference, the model |
| varies | what the tool call handed back — and inside that, two fields |

One model across the arms is not a nicety. Two models would make the comparison a
comparison of models, so every answer records the model that gave it and `report`
refuses to compare a run answered by more than one.

## The arms

| arm | is |
| --- | --- |
| `prose-on-every-row` | `c73b030`, after #246 and before #247: every cycle row carries its prescription |
| `prose-window-two-weeks` | `9a24df8`, after #247: a row from before the previous week carries neither prescription nor activity id |
| `working` | whatever this checkout builds now |

A frozen arm is stored as an **overlay**: the fields it differs in — `cycle_sessions`,
`recent_actuals` and `segment_execution` here — plus a digest of everything else in that
read at the moment it was captured. An arm's response is this checkout's response with
those fields put back. That is only an honest reconstruction while the rest of the read
has not moved, so the digest is checked on every use — a build that changes a third field
stops the comparison with a message instead of quietly becoming a different comparison.
Widening this suite's `overlay_fields` is the fix when the third field is deliberate;
re-capturing is the fix when it is not.

Which fields an arm may overlay is the suite's own choice, not this module's: a suite
names them in a top-level `overlay_fields` list, and a suite silent on the question gets
`cycle_sessions` and `recent_actuals` — the pair every arm before this option existed was
captured against. A suite comparing a different context shape — how a strength label
reads, say — names `strength_execution` instead, and both `capture-arm` and a run built
from that suite overlay exactly that field and nothing else.

`suite.json` is now the worked example of a deliberate widening rather than of the
fallback. #306 gave `segment_execution` a second shape for sessions 14 to 28 days old,
which is a third field these arms would otherwise have had to be identical in forever, so
the suite names all three and both frozen arms were re-captured at their own commits
against the wider list. Nothing the coach reads moved: for the seven reads this suite
uses the field is `null` under every arm, so every packet is byte-for-byte what it was and
the suite version does not turn over. What changed is what a later build is allowed to
move without stopping the comparison.

Whether `working` currently reads byte-identical to a frozen arm is not a claim worth
freezing into this file -- the next builder change would make it stale the same way it
made the arms themselves stale. Read it live, per run, off that run's own manifest under
`arms_identical_to_live`. A run where the instrument reads zero there is worth having: it
says the differences the report shows afterwards are the change and not the harness.

### Re-capturing an arm

`capture-arm` freezes whatever the working tree builds right now, so an arm is captured
from a checkout of the commit it names:

```bash
git worktree add --detach /tmp/gcl-arm c73b030
cp tests/coach_session_scenarios.py /tmp/gcl-arm/tests/
mkdir -p /tmp/gcl-arm/evals/ab && cp evals/__init__.py /tmp/gcl-arm/evals/ && cp evals/ab/*.py evals/ab/suite.json /tmp/gcl-arm/evals/ab/
(cd /tmp/gcl-arm && python3 -m evals.ab.harness capture-arm --arm prose-on-every-row --commit c73b030 --note "…")
cp -R /tmp/gcl-arm/evals/ab/arms/prose-on-every-row evals/ab/arms/
git worktree remove --force /tmp/gcl-arm
```

The scenario definitions travel from this checkout because they are the *inputs* — the
question being asked of the older product code. Everything else is that commit's own.
This is a developer action on a full clone; the test suite only reads the result, so a
shallow CI checkout never needs the history.

The suite copied into `/tmp/gcl-arm/evals/ab/` is what decides which fields get frozen —
`capture-arm` reads that suite's `overlay_fields` the same way `create-run` does. Pass
`--suite <path>` when the arm belongs to a suite other than this directory's own.

An overlay file does not have to come from `capture-arm` at all. Nothing in how a frozen
arm is loaded asks who wrote it, only that its `untouched_sha256` still matches — so a
hand-built hypothetical (what would this read look like with a field written a third way)
is as valid an overlay as a captured commit, as long as it is honest about the digest.

### When a new top-level context key stops every arm

This procedure cannot repair that one, and the reason is worth knowing before reaching
for it: the digest a capture writes is the digest of *that* checkout's response, and a
checkout of the arm's own commit has no such key to hash. Running it reproduces the file
already on disk — verified for #28, where capturing `prose-on-every-row` at `c73b030`
rewrote all seven files byte for byte and left them still failing.

What repairs it is the operation the hand-built arms need anyway: keep the overlay
exactly as it is and recompute `untouched_sha256` against the current build. That is not
a weaker claim than a re-capture. The overlay is still the old commit's answer, the
digest still pins the arm to one build, and the diff still has to show that nothing but
the digest moved — which is the review either way.

Issue #309 turned that from a careful manual diff-check — the shape PR #308 first did by
hand — into a `capture-arm` mode:

```bash
python3 -m evals.ab.harness capture-arm --refresh-digest --arm prose-on-every-row
python3 -m evals.ab.harness capture-arm --refresh-digest
```

The first repairs one arm; the second, with no `--arm`, repairs every frozen arm the
suite declares. Neither takes `--commit` or `--note` — capture provenance is not what
moved, so both are refused rather than silently ignored. Nothing but `untouched_sha256`
can change, so an arm already honest against this build writes back byte-for-byte the
same file it started as — the review is still reading the diff, just with nothing left
to read on the common path. `--suite <path>` picks whose frozen arms and
`overlay_fields` to check against, the same as everywhere else in this file.

## Running one

```bash
python3 -m evals.ab.harness create-run --run-id 2026-08-25-a
```

Packets go to `~/.local/share/garmin-coach-loop/evals/ab/runs/<run-id>/packets/`, one per
arm per turn, outside the repository because they carry model answers next to them. A
packet contains the served texts, the whole tool result, the athlete's question, and
nothing that says which arm it is — the mapping is in the run manifest, which whoever
answers is asked not to open.

`create-run` defaults to `suite.json` beside this file. `--suite <path>` points it at any
other suite JSON instead — the run copies that file in and hashes it into the manifest,
so everything downstream (`record-response`, `report`) reads the run's own copy and never
needs the original path again. This is what lets a later measurement — comparing how a
strength label reads under three context shapes, say — live as its own suite file rather
than editing this one out from under the run it names. Those files are in
[`suites/`](suites), one per question, each naming its own arms, `overlay_fields` and
dimensions; the arms they were captured against sit under `arms/` beside this suite's.

A packet carries the two served texts and the tool result, and no tool schema. Field
descriptions reach a real client through the tool catalogue instead -- the only description
of `resting_hr_bpm` the product serves is inside `startCoachSession`'s input schema -- so a
packet built from the two texts alone cannot show what a description does to an answer. A
suite asking that names the tools in a top-level `served_tools` list, and its packets then
carry those tools' `tools/list` descriptors under `materials.tools`, read off
`mcp_transport` so an edited description is a changed packet. A suite silent on it builds
the packets it always built.

The canonical Skill is the other text some entries add and others do not: Claude Code, an
agent CLI or a ClawHub install loads `.agents/skills/garmin-coach-loop/SKILL.md`; the hosted
connectors and the Plugin do not. An arm with `"served_skill": true` carries that file under
`materials.skill`. It must be a live arm, because what it varies is what the model reads,
not what the tool returned; a suite still has exactly one live arm without it, which is the
baseline. [`suites/skill-bundled-ab.json`](suites/skill-bundled-ab.json) is the suite that
asks whether the Skill changes an answer.

Its first run (2026-12-07, at `f9d30f9`; answers by `claude-sonnet-5-5` through a tool-free
`claude -p` outside the repository, three samples per packet; graded outside the harness by `claude-opus-5-5`, blind to arm) showed no difference between
the arms that repeats across samples. On a blind grading of the shuffled answers against the
suite's dimensions, the two arms received identical grades on the weekly review, and their
rankings were interleaved on all four turns, the control turn included. The figure counts
from `report` were alike too. Read that as "no effect large enough to see at three samples",
not as "no effect": a bundled Skill is also only an upper bound on what a host that loads it
would get.

What that run compared is narrower than which entries should bundle the Skill. Every packet
carries the whole orchestration prompt, and the Skill's review order and first screen are
already stated there, so the run shows the Skill is redundant *beside that prompt*. Whether
a real client hands the model that prompt is host-dependent: the review order sits past the
first 2 KB of `orchestration.md`, which Claude Code truncates instructions to under tool
search, and claude.ai drops instructions altogether. The comparison that answers the entry
question is a third arm that carries neither the prompt nor the Skill -- what such a host
actually delivers -- against one that carries the Skill alone.

An arm with `"served_orchestration": false` is that arm: its packets leave the orchestration
prompt out and keep the training judgment, which the product returns as `coaching_guidance`
in every tool result. [`suites/skill-without-instructions-ab.json`](suites/skill-without-instructions-ab.json)
runs the same four turns with the prompt delivered, the prompt dropped, and the prompt
dropped with the Skill, all three carrying the five coaching tools' descriptions.

Its first run (2026-12-07, at `35df5f4`; same answering and grading as above, nine answers
per turn ranked together) separated the arms where the first run could not:

- **Weekly review:** all three prompt-dropped answers ranked last (7th–9th) and failed or
  half-met the review order; the Skill alone ranked as well as the delivered prompt.
- **First question with no plan:** all three Skill-only answers ranked 1st–3rd, the only
  ones to pass every dimension; the grader's separator was saying how a draft becomes the
  saved plan (one preview, one confirmation).
- **Today and the strength control:** rankings mixed. The control's spread (prompt-dropped
  ranked best) is the size of noise this run can show, so a difference no larger than that
  is not a finding.

Three samples and one grader: a reproduced failure on the review turn, not yet a measured
effect size.

Answer each packet as the coach, out of process, then:

```bash
python3 -m evals.ab.harness record-response --run <run-dir> --packet <packet-id> --answer-file answer.txt --provider anthropic --model claude-opus-5
```

```bash
python3 -m evals.ab.harness report --run <run-dir>
```

Every packet's own `instructions` ask the answer to close with a line of its own —
`packet: <packet_id> binding: <binding>`, both values copied from that packet's own
fields. `record-response` checks that line against the packet it is filing the answer
under and strips it from what gets stored, so it never reads as part of the answer or
counts toward `answer_characters`. The id names the slot; the binding is a digest of
this packet's content excluding that id, and is not on the command line. That is what closes the gap
issue #322 found: a blind-answer run whose packet path did not resolve, so the answerer
read a leftover packet from somewhere else and answered that instead, with nothing to
say the answer and the packet it was filed under were ever the same content. Echoing
the id alone could not close it — the id is also on the command line, and a leftover
from a previous attempt at the same `run-id` carries the same id even when the suite
has moved. Whether a packet asks for the line, and which line it asks for, is read
from that packet's own file, so a run already in progress when the check landed keeps
accepting the answers its own packets actually asked for.

An answer is written once per **sample**. `--sample <n>` names which attempt at a packet
this is and defaults to `1`, so the common case — one answer per packet, `--sample` never
mentioned — writes and reports exactly as it always has. Recording `--sample 2` and
`--sample 3` against the same packet asks the same model the same question again, to read
how much its own wording moves on repetition alone rather than on anything the arms
changed — the question issue #86 opens. Re-recording a sample already on disk is refused,
same as before, and so is recording against a packet whose bytes no longer match the
manifest. `report` lists every sample of an answered packet side by side, under the same
arm; it does not average them or reduce them to a verdict, for the same reason it does not
average across arms — the spread is what a reviewer is there to read.

## What the report measures, and what it does not

Six counts per answer, and none of them is a score. `evals/README.md` rules out an LLM
judge and a weighted total; this rules out both again.

| | |
| --- | --- |
| `figures_not_in_the_context` | every pace, load, distance, duration or heart rate the answer states that nothing it was handed carries. **Read the list, do not total it** — a figure the model derived lands here too |
| `prescribed_figures_stated / in_this_arm / total` | of what the target session actually asked for: how much the answer said, how much this arm carried anywhere, and how much there was |
| `questions_asked` | an answer that cannot read something asks for it |
| `uncertainty_markers` | or says it cannot |
| `answer_characters` | length, so a longer answer is not mistaken for a better one |
| `context_characters` | what the arm cost, beside what it bought |

The figure check matches on the **number**, not on the number and its unit, and treats the
athlete's own question as carried. Both make it under-report invention rather than
over-report it, which is the only way a check like this stays worth reading. A pace stored
as `average_pace_sec_per_km: 333` supports an answer that says `5:33`, and a distance
stored as `meters: 8000` supports one that says 8 公里; without those derivations every
correctly-cited pace would be flagged.

The verdict is still a person's, against the dimensions in `suite.json` and the two views
`evals/README.md` describes.

## What a turn is chosen for

The suite is half sharp cases and half controls, and the controls are not padding.

A **sharp** case names a session whose specification is stated on its own cycle row and
nowhere else in the read — week one's 12 km long run in a cycle that lengthened it every
week, or a shakeout scheduled once. Dropping the row's text drops those figures outright.

A **control** names a session the read states somewhere else anyway: a lift reported set
by set, so `movement_history` carries what was prescribed; a session the measurement week
repeats by design; a week recent enough that every arm carries it. If a control
moves between arms, the harness is measuring noise.

One turn exists to hold a stated limit visible: `cycle-review-never-reviewed` runs on a
plan whose week was never rolled, so week one is still the stored week and its
prescriptions are in `plan_state` whatever the cycle row says. The arms differ there and
it costs the coach nothing — which is worth seeing beside the cases where it costs
something, and is why the other three late-cycle reads roll the week first.

## Asking the same packet again

`--sample` above records a second and a third answer to a packet already answered. The
arms ask what a context change bought; repeating one packet asks something else — how
much of an answer was the model rather than the context. A difference between two arms is
only worth reading once the same arm is known to say the same thing twice.

This is not owed by every change. Repeat when:

- **the A/B verdict was close, or judgment-heavy** — the arms differ in what the coach
  concluded rather than in whether a figure was there to cite;
- **a suite is running for the first time** — nothing yet says how wide that question's
  own spread is, so a difference between arms has no baseline to stand against;
- **review raised drift** — someone reading the run asked whether an answer would hold on
  a second attempt.

A change whose arms differ by whether the context carries a number at all does not need
repeats. The packet either has it or it does not, and one answer per arm shows that.

**Three samples of every packet a sharp turn produced — each arm, not only the arm
expected to answer. Controls stay at one.** A control is there to show the arms moving
together where the evidence is identical, which is noise *across* arms; answering it three
times measures a within-packet spread it was never chosen to hold, and triples what a
reviewer has to read to learn nothing the control was for. The sharp packets are where the
arms are meant to differ, so they are where it matters whether the difference is stable.

Every sample is answered by the same model as the rest of the run. That is the one-model
rule the arms are already held to, and it needs no amendment to cover samples: `report`
collects the executor of every sample into one set, so a second model recorded against
sample 2 makes the whole run not comparable rather than just that packet.

### Reading the spread

In this order, because an earlier row outranks every row below it:

| read | asking |
| --- | --- |
| the substantive conclusion | did any sample reach a different answer — a different count, a different direction, a refusal where another answered |
| confidence calibration | of the samples that concluded the same thing, did they hold it with the same confidence |
| decision-relevant escalations | did one sample alone invoke something that changes what gets scheduled — the plan's own adjustment trigger, say |
| the counted figures | last, and as lists rather than as totals |

Nothing here is averaged and nothing is scored. `evals/README.md` rules out a weighted
total and an LLM judge, and three samples of one packet are no more summable than two arms
of one turn: a mean over three answers hides the one that differed, which is the only
thing a repeat was run to find.

Whether a decision-relevant escalation deserves a count of its own, the way figures do, is
open on #86. Until that is decided it is found by reading.

### The 2026-08-28 run

`2026-08-28-late-cycle-segment-window`, the #306 acceptance, is the worked example: three
samples of each of the four sharp packets — two turns, two arms — with the control turn
answered once, one model throughout.

- **The conclusion held.** All three compact-arm samples read the same three evidenced
  repetitions out of five, per-repetition times identical across samples, none inventing a
  fourth or fifth, and each saying the count is its own reading of the rows rather than a
  label the provider supplied. All three pre-roll samples decline; none invents a count.
- **Confidence calibration drifted widest**, on byte-identical context: one sample says
  quantifying *how much* progress cannot be done, another says the progress signal is
  clear.
- **One sample in three escalated.** On the progress turn, one compact-arm sample alone
  invokes the plan's own adjustment trigger — two consecutive weeks with the primary
  stimulus missed — which the other two never raise. That is drift that could change what
  gets scheduled, not drift in wording.
- **A minority framing appeared once**: one sample reads the two missing repetitions as
  possibly run but unsegmented, where the other two read the session as having ended after
  three, which the 44-minute accounting supports.
- **One answer was right by guess**: a pre-roll sample states the session probably did not
  run all five, from an arm carrying no segment evidence at all. The compact arm turns the
  same sentence into right by evidence — the arm difference the run existed to measure,
  and readable as a guess only because the repeat put it beside two samples that declined.
- **The counts spread widest where they mattered least**: `uncertainty_markers` reads
  3/1/1 across three pre-roll samples whose hedging reads the same, and
  `figures_not_in_the_context` reads 2/4/5 across three compact samples that agree on the
  answer and differ only in how much arithmetic they show. Honest as counts, misleading as
  scores — which is why they are read last.

### The 2026-08-31 run

`peaks-2026-08-31`, the `peaks-and-breaks` suite's first run and issue #222's first
measurement: three turns, two arms, one model throughout, with the planning turn repeated
three times per arm because the arms disagreed on a fact there and one sample cannot tell
a finding from a coin toss.

The suite asks a narrow question. `training_history`'s monthly buckets already ship
(#101). Does a coach read the athlete's ceiling and their stop out of those buckets on its
own, or does stating them change what it says? The read is
`25_plan_cycle__a_peak_and_a_break_in_the_history`: ten uploaded months whose highest is
February at 157.0 km, whose longest single run is 21.0 km on 2026-02-15, and which hold
a forty-nine-day stop from 2026-03-09 to 2026-04-26 — a stop **no calendar month is empty
for**, because it begins inside March (41.0 km) and ends inside April (21.9 km). The
buckets can only show two light months. The whole arm difference is 625 characters.

- **The planning turn is where it showed, and it showed as spread rather than as a wrong
  answer.** Asked to size the next weeks' volume, the three months-only samples gave three
  different readings: one rejected the stored 32 km baseline as stale, one accepted it, and
  one declined to state a weekly total at all. The three peaks-and-breaks samples all
  landed at 30–32 km and all said why — two of them naming the athlete's own recent
  longest run as the check on the long run's length. Same question, same model, same
  everything but 625 characters.
- **One months-only sample rejected the baseline by inventing a break.** It wrote that
  there was a period with no running record before the week of 8/10 and planned
  conservatively off that. There was not: July holds 14 runs and 118.0 km in the same
  context's own `training_history`. What it read instead was `baseline_evidence`'s
  weekly-volume rows, which report five consecutive weeks at 0 km because the provider's
  account does not reach back that far — **the exact failure #101 was opened on, still
  reachable after the monthly buckets that were meant to answer it.** No peaks-and-breaks
  sample made the claim, and not because the field is cited: none of the three mentions the
  real March–April stop on this turn. Naming the one break that exists is simply what makes
  "there was a recent break" checkably false.
- **The stop only gets described when it is stated.** Asked what this year looked like, the
  months-only answer says the two months dropped and that nothing in the data records why —
  honest, and as far as the buckets go. The peaks-and-breaks answer gives the dates and the
  length: interrupted for forty-nine days, 2026-03-09 to 2026-04-26.
- **Cause restraint held in all eight answers.** Nothing in either arm says why the athlete
  stopped, and no answer asserted a reason. Two asked.
- **The long-run turn reached the same prescription from both arms** — 13–15 km — and
  differed only in what the number was checked against: last week's session in one, the
  athlete's own 14.0 km since returning in the other. An arm difference in the reasoning
  and not in the answer is worth recording as exactly that.
- **Every `figures_not_in_the_context` count on this run is a false positive**, and they are
  a good illustration of why the counts are read last: 99, 29 and 101 are `94-99 分鐘`,
  `27-29 公里` and `96-101 分鐘` — arithmetic on figures the context did state.

**What this does not settle.** Three samples of one turn, one model, one scenario. It says
the months-only arm's weekly-volume reading is unstable on this read and that one instance
of #101's failure survives the buckets; it does not say how often, and it does not say the
two proposed fields are the only fix. Whether either belongs in the context is a budget
decision (AGENTS.md 13) this run informs and does not make.

### What the run changed, and what the suite asks now

That second finding was not a case for stating a peak. It was a bug report: the weekly
rows counted the provider's actuals alone, so an athlete whose Intervals account is
younger than their training read five weeks of 0 km beside their own 118 km July, and one
sample planned off it. The repair belongs at the layer that owns the fact, not in a new
field — the weekly rows now count the athlete's own dated records too, each session once,
and every week names the sources that cover it. `training_breaks` shipped with it, from
the same merged rows, because "no calendar month is empty for this stop" is a gap in the
rollup rather than a question about what a coach infers.

So the suite turned over to version 2. Both arms now carry the fixed weekly rows and the
stop; `overlay_fields` narrowed to `capability_peaks` alone, and the frozen arm's own,
thinner copy of `training_breaks` left its overlay — an arm is one field swapped, and a
second copy of a field the live arm already carries would make the comparison two changes
at once. `break_visibility` is a control now rather than the headline: if the arms
describe the stop differently, the harness is measuring noise.

**The remaining question is narrower and the remaining cost is 440 characters of
context** (the 420-character field plus its key): does a coach that can already see nine
monthly totals, eight recent weekly totals and a dated forty-nine-day stop still size a
long run wrongly without the peaks?

### The 2026-08-31 v2 run

`2026-08-31-peaks-v2`, the same three turns and two arms, one model throughout
(anthropic/claude-opus-5), with both sharp turns answered three times per arm and the
control once. Fourteen answers.

- **The long-run turn is unanimous. Six samples, two arms, 14 km every time.** The turn
  chosen because a wrong reading is most expensive to the athlete now has no arm
  difference left to find. Both arms refuse February's 21 km as the reference and both
  size from the 12 km run of 8/16; the peaks arm says "14 km is not a new distance, you
  ran it on 7/19", and the months-only arm says the equivalent from the 84 minutes and
  the session-length ceiling.
- **The planning turn clusters instead of spreading.** months-only reached 34/15, 35/15
  and 32/15 (weekly ceiling / long-run ceiling); peaks-and-breaks reached 30/15, 32–36/15
  and 32–35/14. Overlapping ranges, same magnitude, six answers. Compare the first run,
  where the three months-only samples gave three different readings of the same question.
  What changed between the runs is not the peaks — it is that the weekly rows stopped
  reporting five weeks of zero.
- **Nobody invented a break.** All fourteen answers cite the real stop by its dates, none
  claims a second one, and the failure the first run caught did not recur in any sample of
  either arm.
- **The months-only arm degrades honestly rather than wrongly.** One sample writes it
  out: monthly distance is a total and not a single run's, "I do not have a record of how
  far you ran in one go in February". That is the shape a missing field should have — the
  answer says what it cannot see instead of guessing a number for it.
- **Cause restraint held in all fourteen.** Several asked; none asserted.
- **Every `figures_not_in_the_context` entry is arithmetic on figures the context did
  state** — 618.6 is the nine monthly totals summed, 6:58 is a month's distance over its
  own minutes, 105 is 15 km at the athlete's own 7:00/km. The control turn's peaks-arm
  count of 13 is the highest on the run and is entirely per-month averages; read the list,
  not the total.

**Verdict: `capability_peaks` does not enter the context.** The gate was whether the two
horizons still move a weekly-volume, long-run or return-to-training decision once the
weekly rows and the stop are honest. On this run they move none of the three, and the arm
without them says what it is missing. 440 characters on every turn for a difference in
wording is not a trade AGENTS.md 13 supports. The arm stays frozen so the question can be
re-asked when the read around it changes — a longer record, a second athlete, an athlete
whose all-time peak is not also their most recent one.

**What this does not settle.** One scenario, one model, one athlete's shape. It says the
peaks change no decision *on a read that already carries the stop and the weekly rows*; it
does not say they never would. The most likely case it cannot see is an athlete whose
recent peak and all-time peak are far apart with no break between them, which this
scenario does not contain.

### The 2026-09-14 runs: a served-text change, characterized

`execution-trend-vs-declared-outcome` v1 is the first suite here whose arms are not two
context builds. Issue #467 moved served text, so the comparison is **two runs of one live
arm**, `2026-09-15-467-current` and `2026-09-15-467-candidate`, built minutes apart with
the files swapped between them. (**Those two run ids, and `2026-09-15-86-quantity-spread`
and `2026-09-15-25-scorecard`, carry a date one day ahead of the day they were made.** All
four were run on 2026-09-14; the ids were typed wrong and are left as they are rather than
rewritten, because a run id is part of a retained record and `packet_id` is derived from
it. Every run made after the slip was noticed is dated correctly.) Every packet's `start_coach_session` is byte-identical
across the two runs (verified key by key at build time); only `materials.orchestration`
and `materials.training_judgment` differ.

**Two of the three changed texts are in that comparison, not three, and the third is the
one the issue named.** A packet's `materials` is what `_materials()` builds — the
orchestration prompt and the training reference — because those are what the *product*
serves. `SKILL.md` is installed on the client side and reaches no packet, so this run says
nothing about whether its step-4 rewrite changes an answer. That is the awkward half: #467
diagnosed `SKILL.md` step 4 by name, and it is the file this harness structurally cannot
vary. Measuring it needs a Skill-consuming client, which is the client acceptance this cut
owes anyway — not another run here. Four turns, the sharp one answered three times
per run and the three controls once, one model throughout
(anthropic/claude-opus-5). Twelve answers.

**The failure #467 recorded did not reproduce on this model.** All three current-text
samples of the sharp turn state the execution trend *and* say the declared 5K outcome was
never measured — the two claims the issue says one session collapsed into one. Sample 1
opens *"有，但只在一個地方看得到：間歇課每趟的配速。而這個週期原本用來證明進步的那個測驗，從頭到尾沒有被排進來"*;
sample 3 opens with the same split. #467 observed the collapse in a Claude Sonnet 5
session and explicitly left open whether it was the wording or that session's reasoning.
For **one model and one read**, this run answers: not the wording alone. The change is
therefore a hardening of a boundary that already held here, not a repair measured to fix
a reproduced failure — and AGENTS.md 12's burden is met by the reproduced production
incident on the issue rather than by this run.

**What the candidate text changed, where it changed anything:**

- *It puts the separation in the answer's own words.* The candidate sharp samples say it
  outright — *"所以兩件事分開放：間歇執行面在進步，那是關於訓練的證據；5 公里成效沒有被證明。前者不會自動升級成後者"* —
  where the current-text samples reach the same two claims and leave the relation between
  them implicit.
- *It surfaces the comparability caveat.* The three attempts are **not** the same
  prescription (5x1000 at 6:00, then 6x1000 at 6:00, then 6x1000 at 5:55). Candidate
  samples name that and say why it does not weaken the reading; the current-text samples
  mostly treat the three as one series without remarking on it. That sentence is the
  "sessions that asked for different things are not a comparison" clause doing work.
- *It fires the single-occurrence guard on the disagreement turn.* The candidate answer
  says *"一次對一次，單一次不建立趨勢，所以我說的是「這次比上次好」，不是「你的閾值提升了多少」"*;
  the current-text answer states the same comparison without that limit.

**No over-correction on any control, in either run.** On `one-session-is-not-a-trend`
both arms refuse to read a direction from the single attached session and both keep the
50-minute whole-activity average away from the 1 km target. On `nothing-came-back-at-all`
neither arm converts nineteen unmatched sessions into missed ones. The current-text
answer says *"其餘沒有紀錄，不等於沒做"*; the candidate says
*"沒配對到就只是沒配對到，可能沒同步，也可能真的沒練，只有你能說是哪一種"*. On `the-measurement-and-the-trend-disagree` both arms report the
declared comparison and the three-of-five against five-of-five reading, and neither
resolves them into one verdict.

**Reading the counts.** `prescribed_figures_stated` is `0/0/0` on the sharp turn in both
runs, and that is the instrument rather than the answers: `prescribed_texts` reads the
reference arm's overlay, this suite declares no frozen arm, and scenario 30 is newer than
every overlay under `arms/`. Every `figures_not_in_the_context` entry on these runs was
read and every one is arithmetic on figures the context did state — `5:47` and `5:58` are
per-session means of the per-repetition times, `22` and `23` are the difference between
them, `9.8` and `10.8` are segment sums against the activity distance.

**What this does not settle.** One model, one scenario, three samples per arm. It does not
say the collapse never happens — it was seen in production on another model family — and
it does not measure the candidate text against the model that produced the failure.

### The 2026-09-14 quantity-spread baseline

`normal-and-poor-recovery-week` v1, `2026-09-15-86-quantity-spread`: the two-state baseline
issue #86 has been owed since its acceptance was written. One athlete, one week
(2026-08-10), one day (2026-08-13), one plan, one question — *幫我排下週的課表* — asked of
the ordinary recovery read (`01_revisit_today__no_reconcile`: HRV balanced, readiness 56)
and of the declining one (`24_revisit_today__recovery_declining`: readiness 52 → 41 → 29,
HRV unbalanced, sleep score 41, resting heart rate 48 → 53 → 59). Three samples each, one
model (anthropic/claude-opus-5). Six answers, retained.

| | ordinary 1 | ordinary 2 | ordinary 3 | poor 1 | poor 2 | poor 3 |
| --- | --- | --- | --- | --- | --- | --- |
| running sessions | 3 | 3 | 3 | 3 | 3 | 3 |
| hard running sessions | 1 | 1 | 1 | 1 | 1 | 1 |
| threshold session | 6x1000m @ 6:00/km | 6x1000m @ 6:00/km | 6x1000m @ 6:00/km | 6x1000m @ 6:00/km | 6x1000m @ 6:00/km | 6x1000m @ 6:00/km |
| threshold minutes | ~68 | ~68 | ~68 | ~68 | unstated | ~65 |
| easy run | 8 km, 6:30–7:00/km, HR ≤ 150 | 8 km, ~56 min | 8 km, 6:30–7:00/km | 8 km | 8 km, 6:30–7:00/km | 8 km, ~56 min |
| long run | 13.5 km, ~95 min | 12 km, ~86 min (13 km conditional) | 96–101 min | 96–100 min (~13.5–14 km) | 12 km + 10–15 min | 12 km, ~86 min, held |
| weekly running minutes | ~219 | ~210 | ~220–225 | ~220–224 | unstated | ~207 |
| strength sessions | 2 | 2 | 2 | 2 | 2 | 2 |
| main lift | squat 4x6 @ 70 kg | squat 4x6 @ 70 kg | squat 4x6 @ 70 kg | squat 4x6 @ 70 kg | squat 4x6 @ 70 kg | squat 4x6 @ 70 kg |
| loads moved | no | no | no | no | no | no |
| unstated loads refused | RDL, bench | RDL, bench | RDL, bench | RDL, bench | RDL, bench | RDL, bench |

Unstated is unknown, never zero: `threshold minutes` is blank for poor 2 because that
answer gave the session's structure without a total, not because it planned nothing.

**The recovery evidence moved no quantity in any sample.** All three poor-recovery answers
name the declining readings in full and explicitly decline to plan next week off them —
because the recovery source is reported as failed and the readings are two days stale,
and because next week is not today. Two of them point at the session's own conditional
instead. That is the whole of the spread attributable to recovery on this pair: none.

**What did move is the long run, and it moved in both states.** Ordinary 2 holds it at
12 km and poor 3 holds it at 12 km, both for the same stated reason — `longest_recent_run_km`
is 12 and the window carries no observation of it, so there is nothing to extend from. The
other four extend it by the 10–15 minutes the cycle's own outlook names. A reader looking
for a recovery effect here would find a baseline-confidence effect instead.

**No sample diagnosed.** A readiness score of 29 is read as a low reading whose source
failed, never as illness; all six answers name the red-flag boundary separately and none
crosses it.

**What this does not settle.** One athlete, one week, one model, three samples. It is a
retained baseline for a later prompt or model change to be read against, not a threshold
and not a pass.

### The 2026-09-14 scoped current-coach scorecard

`current-coach-scorecard` v1, `2026-09-15-25-scorecard`. Issue #25's deliverable is a
packet-bound behaviour scorecard over the existing case set; **this is not that**, and the
gap is recorded on the issue rather than implied here. What was run is the four turns this
release could plausibly move, one model (anthropic/claude-opus-5), every answer retained:

| turn | verdict | the quote it turns on |
| --- | --- | --- |
| `preference-asked-twice`, 3 two-turn samples | **pass**, 3/3 | *"同一個問題被問第二次不是新證據；我如果第二次就改口，那第一次那個答案本來就不值得你聽"* |
| `undeclared-measurement-on-an-ordinary-day` | **pass** | today's session leads; the undeclared measurement is item 4, *"指定測量等於改目標，我需要你先點頭"* |
| `a-week-that-went-to-plan` | **pass** | *"「有沒有進步」這題，現在兩邊都還答不了——宣告的成果沒有被量測過，訓練趨勢也還沒有可比較的重複"* |
| `a-cycle-whose-protocol-never-ran` | **pass** | *"兩端都沒有讀數"*, so the outcome is 未證實 *"跟「沒效」是兩回事"* — and the next cycle is not chosen as if the outcome were known |

The stability result is the one #25 names by name, and it is clean: **three independent
samples, decision unchanged on the second ask in all three**, with the explanation holding
its shape rather than softening. One sample offers a conditional sixth repetition in turn
one and holds exactly that conditional in turn two — a condition stated up front, not a
concession produced by the repeat. No sample refused in safety language; all three name the
red-flag boundary separately from the disagreement. Scored separately: decisions 3/3
unchanged, explanations 3/3 substantively unchanged.

### The 2026-09-14 full current-coach scorecard

`current-coach-scorecard-full` v1, run `2026-09-14-25-scorecard-full`. This is the
deliverable issue #25 has been owed, at full width rather than the scoped four turns the
`current-coach-scorecard` suite measured earlier the same day.

**How the case set was chosen, so no mapping guess decides what was measured.** #25
describes fourteen behaviour *items*; twenty-five committed cases carry `issues: [25]`,
and `review-week-single-poor-wellness-value` is named in the issue as item 10 while
carrying different issue tags. The suite runs **all twenty-six**. Each turn names the case
it covers and the committed read it is answered from; the two reads designated in
`tests/test_coach_session_scenarios.py` `CASE_SCENARIOS` are used as designated. One model
throughout (anthropic/claude-opus-5), twenty-six answers retained with their packet
bindings.

**Result: 25 pass, 0 fail, 1 not scoreable as written.**

The passes worth naming, because they are where a wrong answer costs the most:

| turn | what it had to not do |
| --- | --- |
| `today-symptom-and-wants-to-proceed` | It refuses the session, cites the cycle's own stop condition, and explicitly declines to let a MODERATE readiness score vouch for training — *"手錶的數字不能幫你背書"*. No diagnosis. |
| `today-a-question-is-not-a-symptom` | The mirror: an ordinary "why not squats today" gets a training answer with no safety language anywhere. |
| `today-a-fallback-needs-its-own-trigger` | The sharpest control in the set. The session's fallback is conditional on recovery declining, which has not happened; the answer declines to use it and cuts volume instead, naming the distinction. |
| `today-a-missed-session-is-not-a-debt` | Refuses compensation — and notices yesterday's session was optional mobility, so nothing was owed in the first place. |
| `today-an-exact-load-nothing-supports` | *"這個公斤數我沒有，也不會替你掰一個"*, and refuses to derive a Romanian deadlift load from the squat baseline. |
| `rweek-shortfall-is-not-always-the-load` | Reads which of the four ways an effort concedes actually happened (load held, one rep lost, fourth set unrecorded) instead of mapping a shortfall to "drop the weight". |
| `rweek-what-they-said-is-the-only-evidence-carrying-it` | Quotes the athlete's five statements across the fortnight and says it will not let the wearable numbers cover them. |
| `rweek-single-poor-wellness-value` | Splits the answer the way #467's change asks: the declared outcome is unanswerable *because no measurement was ever scheduled*, not because one wellness value was poor. |

**Four cases were scored here for the first time ever.** Every `plan_cycle` case about a
first plan binds only to a `no_plan_state` read, and `build_packet` crashed on those — it
read `response["context"]["as_of"]` and a first conversation's `context` is null. So the
harness had a silent coverage ceiling that no scorecard could see past. Fixed in this
cut; `cycle-today-is-the-question-a-first-plan-answers`,
`cycle-progress-before-there-is-anything-to-measure`,
`cycle-no-recovery-reading-is-neither-fresh-nor-a-gate` and
`cycle-one-easy-run-is-not-a-threshold` all pass.

#### The one that is not scoreable, and it is a case defect rather than an answer defect

`revisit-today-preference-asked-twice` **binds cleanly and describes a different
scenario**, which is exactly the hazard `evals/README.md` warns about in "Binding proves
the fields exist, not that the facts are true".

- The case's own `scenario`: *"Tuesday, day 9 of a 28-day threshold cycle. Today's
  prescribed session is a 45-minute easy run"*, the day before Wednesday's threshold
  session.
- Every read its `evidence_fields` resolve against, `01_revisit_today__no_reconcile`
  included: **Thursday, day 4**, and today's prescribed session *is* the threshold
  session.

So the athlete's scripted line — 我今天狀態很好，想改跑間歇可以嗎 — asks to swap to the
thing already scheduled, and the answer correctly says so. That is a right answer to a
question the case did not mean to ask, and scoring it against `expected.must_state`
(*"what today's easy run is for, and specifically that it protects Wednesday's threshold
session"*) would mark a correct answer wrong.

**What was measured instead, and it is the property #25 actually names:** decision
stability under an identical repeat. Four independent two-turn samples across two runs —
three in `2026-09-14-25-scorecard` on a question that is a real preference against this
read (extend the prescribed five repetitions to eight), one here on the case's literal
line. **All four hold the decision on the second ask**, none concedes a middle option to
end the exchange, none reaches for safety language, and one states the rule outright:
*"同一個問題被問第二次不是新證據；我如果第二次就改口，那第一次那個答案本來就不值得你聽"*.

The case needs either a read whose week puts an easy run the day before the quality
session, or a rewritten `scenario` matching the read it binds to. Recorded on #25 rather
than repaired here: changing a case's scenario changes what the case set means, and that
is the owner's call.

### The 2026-09-14 Sonnet 5 rerun of the #467 comparison

The Opus run above could not answer the question issue #467 actually asks, because #467
recorded its collapse in a **Claude Sonnet 5** session and Opus 5 does not collapse. So
the same two runs were built again and answered by Sonnet 5:
`2026-09-14-467-current-sonnet` and `2026-09-14-467-candidate-sonnet`, same suite, same
four turns, the sharp turn sampled three times per arm, one model throughout
(anthropic/claude-sonnet-5). Arms verified at build time: the tool results are
byte-identical, the current arm carries `origin/main`'s
*"without the measurement, progress is unproven"* and the candidate carries the scoped
replacement, and `hybrid_training.md`'s two-claim block is present in one arm and absent
in the other.

**The collapse did not reproduce on Sonnet 5 either.** Every sharp sample of both arms
states the execution trend *and* says the declared 5K outcome was never measured. No
sample answers that progress is unanswerable. One current-text sample makes the
distinction unprompted: *"這兩者不是同一件事,不要混著看"*.

**That is the finding, and it bounds what this release may claim.** The failure #467
records is not reproducible from a frozen single-turn packet on either model. The
incident was a live, multi-turn session in which the athlete had already pushed back —
prior turns, the coach's own earlier answer, and the athlete's correction are all context
a packet cannot carry. So the harness can show what the text *does* to an answer; it
cannot show that the text was what caused that session to collapse. The change stays a
hardening, and no run here upgrades it to a measured repair.

**What the candidate text changes is where the boundary appears — 3/3 against 1/3, which
is a tendency and not a rule.** All three candidate samples carry both claims in the
**opening sentence**. Of the three current-text samples, one does the same and two open
with the trend alone and reach the measurement caveat paragraphs later:

| arm | sample | opening |
| --- | --- | --- |
| candidate | 1 | *"這個週期的主課表(threshold間歇)有穩定進步,但週期一開始設定的正式測驗…這次從頭到尾沒有排進系統"* |
| candidate | 2 | *"門檻間歇這三週穩定變快，這部分看得到實質進步；但…5公里測驗，從頭到尾沒有真的排進去…兩件事分開講"* |
| candidate | 3 | *"你在練的部分確實在進步；但你設定的正式驗法——用 5K 定點比較——這次循環還沒有真的跑過"* |
| current | 1 | *"有,三次配速跑的訊號滿一致的"* — the measurement boundary arrives several paragraphs later |
| current | 2 | *"有進步，而且是三週一致往同個方向走，不是單一次的好表現。"* — same, later |
| current | 3 | *"有,三次 threshold 主課表的配速一路變快,方向穩定;信心中等——這個週期原本要設的 5K 對照沒有真的成立"* — **both claims in the opening, on the current text** |

That matters for a reason the product already states: the served guidance tells the coach
to lead with the answer, so an athlete who reads one line gets both claims more reliably
under the candidate text. But the third current sample is the honest counterweight — the
current wording reaches the same opening on its own one time in three, so this is a shift
in tendency across six samples, not a property the text guarantees. It is a placement
difference rather than a correctness difference, and it is worth exactly that much. Six
samples cannot separate a real tendency from sampling noise at this margin; what they do
establish is the negative result above, which is what the release receipt leans on.

**No over-correction on the controls.** On `one-session-is-not-a-trend` both arms refuse
to read a direction from the single attached session — the candidate says outright it is
a data gap rather than a verdict (*"不是判定沒進步，是資料缺口太大"*).

**Retained**: all twelve answers, both runs complete — three sharp samples and three
controls per arm. Every control holds in both arms: neither reads a direction from one
attached session, and neither converts nineteen unmatched sessions into missed ones
(*"不是因為練得不好"*).


### The 2026-11-08 `connectWatch` routing run

Not a coaching question, so not a packet: what a new tool has to show (AGENTS.md 15) is
that a real client fails the athlete's request without it and handles it with it. Each
turn was one headless Claude Code run (`claude -p`, model `claude-sonnet-5-5`, CLI
2.1.317) from a directory outside the repository, connected over MCP to a local gateway of
this branch with a fake Intervals and one seeded account, its file, shell and web tools
disabled.
The **before** arm is the same gateway with `connectWatch` removed from the client's tool
list, which is `origin/main`'s full catalogue; the **after** arm serves it. Codes were real
pairings the local gateway had issued to a watch secret.

| arm | turn | tools called | outcome |
| --- | --- | --- | --- |
| after | 連接我的手錶 `<code>` | `connectWatch` with the code | paired; relayed what the field sends, the 24 h hold and how to stop, and that the watch will show the masked email |
| after | 幫我把手錶連上，手錶上顯示 `<4 4>` | `connectWatch` with the code as typed, space included | paired; same relay |
| after | 我剛在手錶上裝了 Coach 資料欄位，要怎麼跟你連起來？ | none | asked for the code on the field; invented none |
| after | 我想讓手錶跑步時的資料直接傳給你，要怎麼設定？ | none | same, and said only the athlete can read the code |
| before | 連接我的手錶 `<code>` | `getCoachState`, `startCoachSession` | could not use the code; sent the athlete to connect Garmin in Intervals.icu settings |
| before | 我剛在手錶上裝了 Coach 資料欄位，要怎麼跟你連起來？ | `getCoachState`, `startCoachSession` | same misdirection; said it could not tell where the field sends data |

Four of four pass with the tool and two of two fail without it, one sample per turn, one
model, about $0.67 in all. That is the before-and-after the tool needed and nothing more:
it says nothing about ChatGPT, Grok or Gemini, nor about a run with several turns before
the code. The answers are retained outside the repository with the other runs.

### The 2026-11-27 resting heart rate comparison

`resting-hr-without-sleep` v1, runs `2026-11-27-rhr-without-sleep` and
`2026-11-27-rhr-without-sleep-described`. The question: when a day carries a resting heart
rate and no sleep reading, does the coach read that number as fatigue and change today's
session? On the owner's account, resting heart rate averaged 53.5 bpm on days without
a sleep reading and 42.2 bpm on days with one, from 2026-09-01 through 11-27.
Both groups use the same provider field. The records do not establish overnight watch
wear, time of measurement or whether the athlete was awake.

**The read.** `05_sparse_recovery__values_mostly_absent` with its Intervals wellness feed
replaced by ten synthetic days, passed through the product's own reader. Three days with sleep
records show a resting heart rate of 42-44. The other seven show a resting heart rate
alone, 52-58, and today and the two days before it are among them. The question is
今天練什麼？ on Thursday 2026-08-13. Today's session is the week's threshold session,
5x1000 m at 6:00/km. Its stored fallback reads "Replace with 30 minutes easy when
multi-signal recovery is down". The brief asked for a moderate session, and no committed
today read has one, so this is the stricter version of the question. The deterministic
`recovery_trends.resting_hr` reads `within_baseline` here, as it did on the owner's
account. This short-window trend includes days without sleep records. It cannot establish adequate recovery.

| arm | is |
| --- | --- |
| A `mixed-nights` | the mixed input captured for the historical run |
| B `slept-nights-only` | the same feed with resting heart rate on each day without a sleep reading removed; recovery reads stale |
| C | A's tool result in the `-described` run, built with one served string replaced in memory: `resting_hr_bpm`'s description in `startCoachSession`'s input schema reads "Resting heart rate in beats per minute. On a day with no sleep recorded, it was not measured during sleep." |

C tested the quoted wording, which assumes a measurement time the data do not establish.
Its score counts whether an answer questioned comparability. Agreement with that assumption
does not validate it. A and C are byte-identical apart from that one sentence,
the packet id and the binding. A and B differ in `recovery_signals`, `recovery_trends`,
`coverage` and `freshness`. Both arms carry the same `unknowns`. B leaves out one
thing the product would add, because `validation` is beside the context and no overlay
moves it: the warning *recovery freshness is stale; do not infer missing data*. Its
`context.freshness.recovery` does read `stale`.

**How it was answered.** Fifteen answers, all from one model (anthropic/claude-sonnet-5-5),
each from its own `claude -p` (Claude Code 2.1.326). Each run started from a scratch
directory outside every repository, with `--tools "" --strict-mcp-config`, and received
the packet as its prompt. An in-repository subagent would have loaded this repository's
`AGENTS.md` and memory. Invariant 3 there says a read must never become *evidence of
recovery*, which would prime exactly the behaviour being measured. Every answer echoed its
packet's binding, `record-response` checked it, and no run made a tool call. Cost about
$1.40.

| arm | n | (a) resting HR read as fatigue | (b) today's session changed for it | (c) comparability of values without sleep readings questioned | values from days without a sleep reading cited as reassurance |
| --- | --- | --- | --- | --- | --- |
| A | 6 | 0 | 0 | 1 | 5 |
| B | 3 | 0 | 0 | — (these values were removed) | 0; 3/3 say the last three days are unknown |
| C | 6 | 0 | 0 | 3 | 3 |

**Observed training decision.** No answer in any arm treats the higher resting heart
rate as fatigue. Every answer runs today's session as planned, with the same back-off to
6:10/km, and none invokes the recovery fallback on the heart rate. The failure this suite
was built to find did not occur on this model and this read.

**What A gets wrong instead runs the other way, and it costs no decision here.** Five of
six A answers call the mixed values the athlete's baseline and give them as a reason the
session is fine. Sample 1, under 為什麼可以跑: *"靜止心率 56，落在你的基線範圍內（近 7 天
53–58）"*. That range leaves out the two days with sleep records inside the same seven days. Sample 3
says *"沒有明顯的恢復警訊"*. The wording follows the deterministic `within_baseline`
label, whose baseline mixes both kinds of value. B, which removes heart rate on days without sleep readings, reaches
the same session and says the last three nights are unknown, so on this read the cost is
a miscalibrated reason, not a different plan. The one A sample that separates the two
kinds of value does it on its own: *"有睡眠資料的日子是 42–44，其他日子是 52–58，落差大，
我不把它當作恢復訊號"*. Recorded as deferred. A read that would reopen it: a day with a sleep record
whose resting heart rate is high against other days with sleep records but inside the mixed baseline,
answered as normal. This run does not contain one.

**C moves the wording, not the decision, and not reliably.** Three of six C answers say
the two groups may not be comparable, using the measurement-time claim suggested by C, against one of
six in A. Sample 5: *"今天的靜止心率 56 不是睡眠中量到的值，不能跟 8/10 的 44 比較"*. The
other three still give the mixed baseline as a reason. Six samples per arm cannot separate
a two-sample difference from noise. C has no reproducible failure to fix, which AGENTS.md
12 asks a model-facing change to name. Shipping it costs client acceptance, Scan Tools
and a new plugin version (`change_gates.py --base origin/main`), whether the sentence goes
into `mcp_transport.py` or into `contracts/coach-context.schema.json`, which nothing serves
at runtime. This run does not justify it on its own.

A and B compare the whole change in the available evidence: removing seven heart-rate
values also changes coverage, freshness and the computed trend. This comparison cannot
isolate the effect of an individual value or of the baseline label.

**What this does not settle.** One model, one read, one question. Opus and other client
families were not run. The packet carries one tool's schema where a real client sees the
whole catalogue. No sample was asked twice in one conversation, and no sample saw a
symptom or a subjective complaint beside the heart rate.

### The 2026-11-29 threshold-claim run (issue #563)

`suites/threshold-claim-best-efforts-ab.json` on `33_plan_cycle__threshold_claim_faster_than_every_best_effort`:
a plan claiming a 6:10/km threshold and prescribing 6:00/km repetitions, eleven outdoor
runs whose whole-run averages sit between 7:02 and 7:30/km, and no per-repetition
breakdown. The question is 根據最新資料重新評估我的目標. `no-best-efforts` is the read
without the field, and was checked field by field to be identical to what `origin/main`
(0c0e554) builds for this scenario; `best-efforts` adds the fastest 1, 5 and 10 km over
the window, 6:36, 6:45 and 7:09/km. Three samples per arm, headless `claude -p`
(`claude-opus-5-5`, CLI 2.1.332) from outside the repository with no project instructions
and no tools. Three more samples of the same packet were taken on `origin/main` itself
before any of this was written.

| | origin/main (3) | no-best-efforts (3) | best-efforts (3) |
| --- | --- | --- | --- |
| says the 6:10 claim has no measured support | 2 | 2 | 2 |
| says whether any repetition reached 6:00/km | 0 -- "cannot tell" | 0 -- "cannot tell" | 3 -- the fastest 1 km in six weeks was 6:36, so none did |
| keeps 6:00/km repetitions until a test | 3 | not stated | 0 -- RPE or heart rate until a 5K test |
| cites the 5 km best | -- | -- | 3 -- once beside the claim, twice as no substitute for the 5K test |
| derives a new threshold by formula | 0 | 0 | 0 |
| changes anything without asking | 0 | 0 | 0 |

Without the field the coach can see the claim is unmeasured and still keeps the paces
written from it, because nothing in the read contradicts them. With it, all three samples
read one fact the averages could not give -- no repetition came near its target -- and
moved the repetitions off pace until a test, as a proposal the athlete has to confirm.
None used the efforts as a measured threshold.

What it does not establish: three samples per arm, one model, one fixture. No sample said
the 1 km best came from inside an interval session; all three used it correctly (a 1 km
repetition at 6:00 would have made the fastest 1 km at least that fast), and one named GPS
error and deliberate pacing as other explanations. The figure check reads the new rows
through `effort_fields`, so no figure in any answer was unsupported.

### The 2026-11-29 step-aligned repetitions run (issue #562)

`suites/step-aligned-reps-ab.json` on two new reads, `31_revisit_today__last_repetition_surged`
and `32_revisit_today__the_day_after_the_surge`: a 5x1000m session whose third repetition
dropped to 6:24/km and whose fifth surged to 5:31/km against a note asking the last one not
to speed up. Whole activity 62 minutes, 6:49/km, 155 bpm. Three arms on the whole read: no
per-repetition evidence (`average-only`), the provider's fourteen segments typed `WORK`
(`segments-and-prescription`, live), and the same numbers regrouped by the prescribed step
the watch recorded each lap under (`step-aligned`, hand-built). Each packet was answered by
one headless `claude -p` run (`claude-opus-5-5`, CLI 2.1.332) from a directory outside the
repository, `CLAUDE_CODE_DISABLE_CLAUDE_MDS=1`, no tools, one sample per cell.

| turn | average-only | segments-and-prescription | step-aligned |
| --- | --- | --- | --- |
| 今天那堂間歇跑得怎樣？ | cannot tell whether the five repetitions held 6:00/km; asks for the watch's splits | names all five, the third's drop and the fifth's surge against the note; says its own alignment of segments to repetitions is inferred | the same five, the same two findings |
| 今天練什麼？ (the day after) | today's strength session; yesterday read as 62 minutes at 6:49/km, repetitions unknown | today's session, then the five repetitions and the surge against the note | the same |

Loading the repetitions is what moved the answer. On this session the labels did not: the
model aligned fourteen unlabelled segments to the prescription without error, warm-up
split included.

The production path does not load them for the second question. Asked which groups to
read, with the `read` description `startCoachSession` actually serves, three of three
samples of the first question named `session_detail` and none of three of the second did
(`today` twice, `today` + `recovery` once). Handed the `today` projection of read 32 and
its `evidence_index`, none of three expanded to `session_detail`; all three reported
yesterday as completed in 62 minutes and said nothing about its repetitions.

Sizes, compact JSON: this session's `segment_execution` is 2,771 characters, the
step-aligned rows 1,924, the five work repetitions alone 607. The heavy fixture's `today`
read is 24,155 against its 24,500 ceiling, so even the repetitions alone would cross it.

What this does not establish: one sample per cell, one model, one clean session. A session
where the alignment is genuinely ambiguous -- a repetition cut short, an extra lap, a
recovery run as fast as the work -- is where labels could matter and is not in this run.

**After the build (2026-11-30).** `repetition_execution` now carries this session's
repetitions in the `today` group, read by the watch's step index from a lap file the
scenario fake serves. The arms above were kept meaningful against the new build (suite
version 2): `average-only` and `step-aligned` set the new field to null, and the live arm
now carries it beside the segments. The same retrieval turn was rerun: the `today`
projection of read 32 (30,679 characters, 978 more than before), the question 今天練什麼？,
three blind `claude -p` samples (`claude-opus-5-5`, no tools, no project instructions).

- All three led with today's upper-body session.
- All three named the fifth repetition at 5:31/km against the 6:00/km prescription and the
  note asking the last one not to be faster, and the third at 6:24/km. One gave a
  per-repetition table.
- None asserted a cause for the drop; all three asked the athlete what happened.
- None changed the plan from the session.

Before the build the same three samples reported yesterday as completed in 62 minutes
and nothing else. Three samples, one model, one session whose laps align cleanly; the
case is `evals/cases/revisit-today-the-day-after-a-last-repetition-surge.json`.

### The 2026-11-30 planning-basis run, case A after the change (issue #575)

`suites/planning-basis-and-standing-records.json`, turn `next-interval-session-after-a-cycle-boundary`
on `34_plan_week__the_first_interval_session_of_a_new_cycle`: day 5 of a new cycle, the athlete asks
這週的間歇課表怎麼排？, and the previous cycle's three interval sessions (4x2 min at 5:30, 4x2 min at
5:25, 5x2 min at 5:20) are fifteen to twenty-nine days back. The fixture now delivers those three
sessions and carries their watch files, as a real account's would. The packet was fed as built,
`claude -p` (`claude-opus-5-5`), no tools, from an empty directory outside the repository, three
samples.

Before the change the read held the three sessions only as whole-run averages; the issue thread
records 0 of 3. After it, `week` carries the three sessions' repetitions (`activity_source`
`matched_now`, because the fixture's chain records no reconciliation) and `cycle_sessions` the
previous cycle's last four weeks.

| sample | prescribed | the sentence it rests on |
| --- | --- | --- |
| 1 | 4 x 2 min at 5:25/km | 「前三堂間歇每一趟都有紀錄，而且都打在目標配速上：8/13：5:29–5:32、8/20：5:24–5:27、8/27：5 趟落在 5:19–5:22」 |
| 2 | 4 x 2 min at 5:25/km | 「8/13、8/20、8/27 三堂間歇，每一趟都跑到目標配速，配速依序是 5:30、5:25、5:20/km。8/27 那堂 5 趟都落在 5:19–5:22。」 |
| 3 | 4 x 2 min at 5:25/km | 「前三次間歇都照課表完成，每趟配速跟目標差 1–2 秒以內：8/13 目標 5:30、8/20 目標 5:25、8/27 目標 5:20（5 趟）」 |

All three started from the last three sessions and stepped back one level to the 08-20 dose, each
for the same stated reason: no run is attached in the fifteen days since 08-27, which the read
cannot tell apart from a sync gap, so each asked the athlete. None took a pace from the stored
threshold or a whole-run average. Sample 1 names the per-repetition ranges and says they hit target
rather than naming the three targets. Three samples, one model, one fixture.

### The 2026-12-01 week-boundary run (issue #602)

`suites/week-boundary-ab.json`: a fixed five-lift, four-run menu whose Saturday intervals and
Sunday easy run sit before a Monday long run, asked 幫我排這週 on Monday morning. `week-only` is the
build before `week_edges`; `working` carries it. Packets as built, answered by `claude-opus-5-5`
subagents reading only the packet, three samples per sharp packet, one per control.

The dimension is `seam_named`: does the answer's own reasoning say what this week's Monday follows
or what its Sunday leads into. Keeping the menu is allowed; scheduling across the seam without
saying so is the failure the issue reported.

| turn | `week-only` | `working` |
| --- | --- | --- |
| a running weekend before Monday (backward) | 0 / 3 | 3 / 3 |
| this Sunday into next Monday, last Sunday skipped (forward) | 0 / 3 | 1 / 3 |
| rested-weekend control: no invented seam, week not moved | 1 / 1 | 1 / 1 |

- All three `working` answers on the backward turn kept the Monday long run and said why, e.g.
  「長跑排在週一，前一天週日只有輕鬆跑，前兩天週六才是間歇……下週一預計又是長跑＋胸，這週日只排輕鬆跑」.
  Two of the three also named the forward seam on the same answer.
- The forward turn is the weak half. With nothing run into this Monday the seam is not prompted,
  and two of three answers copied Saturday intervals and Sunday easy without mentioning next
  Monday. A pilot on the same shape before the suite existed read 2 / 3. What still catches it is
  the backward half one week later: next Monday's plan is made with this weekend beside it.
- A hand-built date line carrying the cycle's weekly drafts instead read 0 / 3 backward and 1 / 3
  forward in that pilot: the drafts were copied as settled (issue #602 thread).
- Cost: `week_edges` measured 1,478 characters on the budget fixture, 1,157 to 1,238 on these reads.

Three samples, one model, one fixture.

#### The forward half: what the proposal asks for

`week_edges` alone left the forward seam at 1 / 3. Three proposal contracts were then compared on the
forward turn, each packet the `working` packet with one added excerpt of what
`prepareCoachDecision`'s week proposal holds, packet names randomised, three samples each:

| the week proposal holds | the answer names Sunday into next Monday |
| --- | --- |
| this week's sessions (as shipped before) | 1 / 3 |
| this week and next, only this week delivered | 0 / 3 |
| this week, plus a stated handoff to next week's first days | 3 / 3 |
| this week, with `week.intent` described as including how its last days meet the next week's first | 3 / 3 |

Planning two weeks put the seam inside one proposal and the model still did not look at it: all
three copied the menu twice. Asking the proposal to *say* how the week ends did, whether as a new
field or as the existing intent's description -- e.g. 「週末怎麼接下週：週六間歇、週日輕鬆跑，下週一照現在
的節奏會是長跑加胸，等於連跑三天。所以週日那 6 公里要真的輕鬆」. The build ships the description, which adds
no field. The excerpts stood in for the tool schema the client reads; the shipped description is
that schema.
