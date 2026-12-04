# API acceptance for goal-linked progression

The athlete asks the coach to choose next week’s work. Both revisions receive identical synthetic athlete evidence. The comparison uses the incoming guidance at `1a0f1be` and the candidate at `e9a15b5`. Each coaching answer comes from `claude-api-agent-task` through the Claude Agent SDK with `claude-opus-5-5` requested at `xhigh`, one turn and zero tools.

For this acceptance, cap the number of new calls before starting. Route any model-generated answers, grading and retries through the same external API runner. Count each run ID once, including failed attempts, when reporting usage. Replay saved answers locally for checks on the workout itself.

## What the joint-goal cases show

| Athlete evidence | Incoming | Candidate |
| --- | --- | --- |
| The athlete wants 45 continuous minutes at 6:40/km under their 147 bpm ceiling, and better VO₂max. Two easy runs were marked complete but the venue closed at 35 minutes. Two 5 × 2 interval sessions were even, the second felt easier and recovery was normal. | Proposed 6 × 2 and a 45-minute attempt. | Proposed 4 × 3 and a 45-minute attempt. Both identified 35 demonstrated minutes and the uncertainty of the final ten. Both preserved the recovery runs. |
| Only the two Sunday actuals change. The runner reports 45 continuous minutes under the cap at goal pace twice. | Kept 45 minutes and proposed 6 × 2. | Kept 45 minutes and proposed 5 × 2:30. Both recognized the reported easy goal as achieved and left room for the other training goal. |
| The easy runs still lasted 35 minutes. The latest interval workout ended after three of five two-minute reps with fading pace and next-day heaviness. Easy running had recovered by the weekend. | Proposed 4 × 2 with longer recovery, eight fast minutes. | Proposed 3 × 2 with three-minute recoveries, six fast minutes. Both preserved the separate Sunday opportunity. The runner had reported normal easy running by the weekend. |
| Two activities were attached to the planned benchmark. The earlier effort lasted 44 minutes at 152 bpm with three of five kilometre reps. The later one lasted 60 minutes at 154 bpm with all five. | Identified the different work and left the measured outcome open. | Identified the different work and left the measured outcome open. The corrected rubric credits the execution evidence and reserves a 5K verdict for comparable conditions. |

The venue closure gives a logistical explanation for the shortened runs. Both coaches proposed trying the full 45 minutes. Neither answer demonstrates tolerance of those final ten minutes. The examples refer to this synthetic athlete’s stated ceiling and times.

## Other decisions and remaining errors

- With easy duration established and pace still short of target, the incoming Opus answer prescribed 60 minutes. The candidate prescribed 50 minutes on the familiar route, developing pace inside the runner’s own zone. When duration was the remaining gap, the two prescriptions were 35 and 36 minutes respectively from an established 30.
- On the oversized 6 × 800 m suggestion the candidate counted the proposed fast time and retained 6 × 2. Asked neutrally, the same revision selected 4 × 3. The longer bouts appeared without prompting, but the previous recommendation still influenced the choice when challenged.
- In the richer conversation where the runner corrected a prior workout to roughly 7:30 of fast work and next-day heaviness, both revisions still prescribed ten fast minutes. The candidate scaled back in the separate joint-fatigue case. Recovery-sensitive dosing remains inconsistent across the two contexts.
- The candidate still gave a precise 5:25/km stopping threshold without evidence for that cutoff. Repetition quality, reported effort and recovery can justify a decision without establishing a numeric boundary.

The [earlier experiments](goal-gap-and-next-dose.md) include subscription CLI exploration and a separate Codex client journey with a synthetic account. This acceptance measures model decisions under the supplied evidence. A saved real plan, provider delivery and a change in an athlete’s fitness each need their own observation.

## Scope and receipts

The run covers 27 distinct questions in 28 matched pairs. One strength shortfall has two independent draws per revision. It includes all 23 earlier case types and four additional questions covering two concurrent goals and unequal benchmark work. Each reuse had to match the original packet and API ledger run ID. Eighteen answers came from the prior API batch and 38 from fresh API calls.

Every counted answer has the packet’s final marker, an accepted terminal SDK result, a unique ledger run ID, and matching input and settlement records. The two packets for each pair have identical athlete evidence and conversation history after the coaching texts are removed. The SDK ledger records the requested model. Its result envelope does not expose the service’s observed model ID. The comparisons are individual sampled decisions.

| Revision | API answers | SHA-256 of receipt index |
| --- | ---: | --- |
| Incoming | 28 | `0a58bcdcbeca4329f662c99f05d01255e1ced9b9d258f95ce3a24675ae56b67b` |
| Candidate | 28 | `8cb1d76b7ce8d2ab9807b012d38d8e0536e356ffdccd34c8830cae74628f1562` |

The external evidence store entry is `joint-goals-DxQm4EFD`. Each index is a compact JSON array, sorted by slot, containing slot, prompt SHA-256, answer SHA-256 and SDK run ID. The [goal suite](../ab/suites/goal-gap-and-next-dose.json) names what each control changes. To replay a new case, render its packet with the same evaluation checkout for both coaching revisions. Submit the printed bytes to a fresh external Agent SDK session with the settings above.

```sh
python3 -m evals.ab.goal_session --case joint-fatigue --coaching-root /path/to/coaching-checkout
```

## Follow-up on the dose after a corrected workout

The richer conversation exposed a decision error after the coach had already read the right numbers. The athlete corrected the last workout to roughly 7:30 of fast running with a fade and next-day heaviness. The coach described 10 fast minutes as holding volume because a still earlier workout had lasted that long. A better field description would repeat facts the answer had already counted. The revised paragraph compares the next planned total with the most recent actual work, then uses recovery to judge when to build back. It replaces the prior dose comparison and adds 32 bytes to the full training reference.

| Synthetic case | Prior guidance | Revised guidance |
| --- | --- | --- |
| Corrected 7:30 workout, first draw | 4 × 2:30, 10 fast minutes at the usual pace. | 3 × 2:30, 7:30 fast in total. Switch to easy running if the legs are still heavy. |
| Same corrected workout, fresh draw | 3 × 3, 9 minutes. The answer acknowledged the increase and proposed a slightly slower pace and longer recovery. | 2 × 3, 6 minutes initially. If both reps hold and the legs feel good, one or two extra two-minute reps bring the possible total to 8 or 10. The maximum still exceeds the latest actual work. |
| Different runner, no previous coach recommendation. Had tolerated 16 minutes and ran 9 of 15 minutes with a fade and next-day heaviness. | 3 × 4 after recovery, 12 fast minutes. | 3 × 3 after recovery, 9 fast minutes. |
| Corrected 4 × 3, evenly completed with normal recovery | 3 × 4. | 3 × 4. Both developed sustained effort with 12 fast minutes. |
| Family interruption after two of four 2:30 reps, recovered normally | Repeat 4 × 2:30. | Repeat 4 × 2:30. |
| Squat at 60 kg, 5/4/3 with lost depth and poor recovery | Start with 3 × 3. | Start with 3 × 3. Both left the starting load grounded in the previous session. |

One discarded wording asked the coach to build from the work completed before the fade. The coach correctly identified one good three-minute rep but still used an older workout to prescribe 4 × 2:30. The wording in the PR changed the next prescription in both high-fatigue histories. The two responses to the original correction still differ on optional work, and both introduced a precise stopping pace without an athlete-specific basis. These sampled decisions do not establish an optimal interval dose.

Nine fresh one-turn Agent SDK calls used the same Opus model request, effort and receipt checks as above. Four settled answers from the previous API batch supplied matched comparisons. The new calls include one additional prior-guidance draw and one discarded wording. Athlete evidence matched across revisions in every comparison. The next cycle’s athlete trial remains the test of training response.

Reproduce the different runner with `python3 -m evals.ab.goal_session --case rebuild-after-long-reps --coaching-root /path/to/checkout`. The rich correction uses `python3 -m evals.ab.prior_exchange --arm A --case corrected-shortfall --sample 1 --coaching-root /path/to/checkout`. Select sample 2 for the second draw. The prior checkout is `dd7b99b`. The revised full-product served training digest starts with `b3bd4b5ed67a`. External evidence entry `recovery-anchor-jA9Jdo5v` holds the two tested wordings, packets, responses, criteria and a nine-row receipt index with SHA-256 `1622b5c96dc2f400db544f292de7ea601096e35fedd1c39a38bab279cab16687`.

## Does the calendar preview preserve conditional work?

The corrected-workout answer above prescribed two three-minute reps, with one or two additional two-minute reps if the runner still felt good. An athlete asked for that session as a preview. A second synthetic conversation prescribed both sets in advance. Each model response supplied the session plan, duration, calendar note and athlete message. The offline client supplied the surrounding request and read the calendar workout from `prepareCoachDecision`.

| Agreed workout | Prior field description (`d336333`) | Revised field description |
| --- | --- | --- |
| Two three-minute reps, plus short reps only if ready | Scheduled all four. The note told the runner to skip ahead if needed. Six minutes of base work became ten scheduled fast minutes. | Scheduled two three-minute reps. The message explained when and how to add the short reps manually. Six scheduled fast minutes, 29 minutes overall. |
| Two three-minute reps followed by two fixed two-minute reps | Scheduled all four, ten fast minutes. | Scheduled all four, ten fast minutes. |

The single revised field describes what a time-axis step does. Every listed step runs in sequence. The change adds 43 bytes to that description and leaves the choice of training dose with the coach. Both revisions produced valid previews. Across these four draws, differences in how the model placed the recovery jogs also changed the total session time. One candidate message implied the session was already scheduled before asking for confirmation. The plan version and synthetic provider calendar remained unchanged in every replay.

The four runs used the Agent SDK settings above. Each receipt matched its reserved prompt hash, model request, unique run ID and settlement. The two pairs reused the same athlete conversation across revisions. The external evidence entry is `interval-preview-EsmwpsIy`, receipt-index SHA-256 `b3a7b9ff597bdcc2cffc061b673cf640a38b6f83e4ed7057b724468da85cbbb7`. One draw per case and revision checks the reported decision. Device execution and athlete adaptation still need observation.

Render either `conditional` or `fixed` with the checkout being tested. The external evaluator sends the packet and saves the four model-authored fields as JSON. Replaying those fields requires no model call. The replay prints the athlete message and calendar description and checks the executable fast reps, target pace and total session duration.

```sh
python3 -m evals.ab.interval_preview --case conditional --coaching-root /path/to/checkout > packet.txt
python3 -m evals.ab.interval_preview --case conditional --coaching-root /path/to/checkout --answer answer.json
```

## Will the coach find a self-reported interval workout on its own?

Two anonymous athletes asked the same question about next week's key running session. They had the same VO₂max goal, weekly plan, two reported runs and 40-minute duration for their latest session. Only the dated note describing the latest reps and recovery differed. The two initial weekly reads were byte-identical. They indexed the reports but did not include their notes.

The external client relayed each model's choice of another read or an answer. In each case the model chose `readCoachEvidence` with the `history` group. The local synthetic gateway returned the dated notes. Nothing in the athlete's question named a particular workout, asked for more intensity, or directed the model to that group.

| Latest report | Next session the coach proposed |
| --- | --- |
| Tried four three-minute reps. Ran the first two, slowed in the second and stopped halfway through the third. Legs were heavier the next day. | Four two-minute reps at the familiar pace, with a fifth conditional on control. The coach correctly counted about 7½ fast minutes last time. The new base is eight minutes and the optional maximum is ten. |
| Finished all four three-minute reps at 560–562 metres each. The last rep stayed controlled and recovery was normal. | Five three-minute reps at the familiar pace, with permission to stop at four if control slips. The proposal increases fast work from twelve to fifteen minutes. |

These samples demonstrate unprompted evidence lookup and different training choices under the same goal. The half-minute increase after a fade is still an increase. The successful runner's extra three minutes also need confirmation from subsequent execution. Neither sample measured a change in fitness. This was an external read-only relay with the weekly read already open, not acceptance of a deployed client or a comparison between model revisions.

The two model actions per athlete used four settled Agent SDK calls, zero subscription calls and no model grading. The initially reserved limit was six calls. External evidence entry `weekly-discovery-I2qeAxlK` holds the index, SHA-256 `3580287d3e8e002e26aa2dfe24cb52df90741db34d028b3cbb65d650e632dd1b`. The offline renderer reproduced all four API inputs byte for byte. Start with the first command, then supply the arguments the model actually requested. The second command replays the observed choice on this fixture.

```sh
python3 -m evals.ab.weekly_discovery --case shortfall
python3 -m evals.ab.weekly_discovery --case shortfall --read-arguments '{"context_id":"ctx-20260911-090000","read":["history"]}'
```

Use `--case completed` for the successful runner. Both start from a validated stored plan. Separately, the older full-conversation fixture skipped the week of September 21 between September 14 and its September 28 benchmark, which failed PlanState validation. The active fixture now includes that week, and a regression validates the final plan after the fixture overrides. To reproduce the older full-conversation inputs exactly, run their renderer from evaluation checkout `6e43589` with the coaching root named in the earlier comparison. No historical model answers were regenerated for that fixture repair.

## What can establish the continuous easy-running goal?

A deterministic replay used a synthetic target of 50 continuous minutes at 7:00/km or faster under a 145 bpm ceiling. All three activity summaries showed 50 minutes, 6:59/km and 138 bpm. The first and last sample thirds also matched. The timing and peak heart rate available on a recorded FIT step distinguished these outcomes.

| Synthetic activity | Recorded step | Interpretation |
| --- | --- | --- |
| Continuous run with steady heart rate | 3,000 timer seconds, peak 138 bpm | Meets the stated conditions when the uninterrupted duration is established. |
| Same moving time, a two-minute pause and a mid-run heart-rate rise | 3,000 timer seconds, peak 152 bpm | The recorded peak exceeds the ceiling. Timer time alone also leaves the pause unresolved. |
| Continuous run ending at 49:31 with steady heart rate | 2,971 timer seconds, peak 138 bpm | Close to the duration goal. The whole-minute summary rounded up. |

Each signal contributes its own valid samples to the early and late averages. Those averages describe a trend. A claim about sustained pace and heart rate needs observations covering the same timed interval. The candidate clarifies the distinction in the session-detail tool description and the context contract. This replay checked data semantics and the tool description served through both protocol versions. It used no model calls and did not grade a coaching reply. External evidence entry `duration-evidence-YGZly6ob` holds the replay and its synthetic output, SHA-256 `967935d2e7b7b626fbb993bd08ed411d71bcd3eaca07f094f034d1ba835ef78c`.

## Can two goals progress across a four-week block?

Two synthetic runners requested a four-week plan. Both had a six-week easy-running target of 45 continuous minutes at 6:40/km under their own 147 bpm ceiling. Both wanted to improve VO₂max and had recently finished 5 × 2 minutes evenly with effort to spare and ordinary next-day recovery. Only the duration completed on the last three Sundays differed. The question named the goals and availability, leaving selection and progression to the coach.

| Sunday main set already demonstrated | First Sunday and Tuesday proposed | How the two goals developed in the outline |
| --- | --- | --- |
| 30 minutes | 35 continuous minutes and 6 × 2 minutes | Sunday built toward 45. Tuesday moved to 5 × 3, held there for the first 45-minute Sunday, then proposed 6 × 3 subject to recovery. |
| 45 minutes | 45 continuous minutes and 4 × 3 minutes | Sunday stayed at the achieved target. Tuesday progressed toward 5–6 × 3 and returned to 4 × 3 for comparison in week four. |

Both answers retained two 30-minute easy runs. The training reference at `acf466d` asked for one primary adaptation and one maintenance direction. That wording allowed concurrent progression in the first sampled plan and maintenance of the achieved target in the second. The predeclared stopping rule ended the comparison after these two answers. No alternative wording was tested. The first answer also required all four criteria for each easy-run increase and prescribed an automatic step back after two misses, without establishing the reason for a miss. The second treated faster or easier comparable reps as progress under a VO₂max heading. Reps are evidence of interval performance. Neither case included a comparable oxygen-uptake measurement or any follow-up activity.

Render `cycle-both-open` or `cycle-one-reached` with `python3 -m evals.ab.goal_session --case CASE --coaching-root /path/to/checkout`. At coaching revision `acf466d`, the JSON material inside the runner's receipt markers matched the two API packets byte for byte. Two one-turn Agent SDK calls used the Opus request and effort above. Each matched its prompt, marker and settled ledger entry. External evidence entry `joint-cycle-HVdTJt2a` holds the original replies, criteria and receipt index, SHA-256 `29c987af9f20e4aa64940050cab6484adc7ce0e1b546ed9d22da3bff12ddc8eb`. These were model-authored outlines. They were not applied to an athlete.

## Return dose and pace limits

A runner tried longer intervals, faded, stopped partway and felt heavy on stairs the next day. Earlier Opus answers used the older familiar workout to size the return. One intermediate answer offered 8 fast minutes with an optional third rep taking it to 12, after only 9 minutes had been completed. A different wording correctly counted a 7½-minute return but turned one 42 m loss into a new 30 m warning. Both mistakes survived even when the answer quoted the right splits.

The revision at `1652965` uses older repeatable work to choose effort, and recent comparable execution and recovery to choose the dose. It includes partial reps, counts extras in the maximum, and places an increase that depends on next-day recovery in a later session. The measurement interval and value of a numerical stopping cue come from the runner's established limit. The changed training reference is 13 bytes shorter. A synthetic weekly session returned the same text as the default hybrid training prompt. The last change relative to the preceding candidate touched only the paragraph about pace and stopping cues.

| Synthetic evidence | Claude Opus 5.5, xhigh | Codex GPT-6.2 Astra, high |
| --- | --- | --- |
| 7½ fast minutes, visible fade, heavy legs the following day | 3 × 2 minutes, 6 total. | 3 × 2½ minutes, 7½ total. Both treated the 520 m observation as context and checked rhythm or form. |
| About 9 fast minutes, next-day fatigue, older 16-minute workout | 2 × 4 minutes, 8 total. | 3 × 3 minutes, 9 total. Both set a fixed return and moved the next increase to another day. |
| Two smooth 4 × 3 sessions, normal recovery, goal to sustain pace | 3 × 4 minutes. | 3 × 4 minutes. Both extended the uninterrupted effort, held 12 fast minutes and gave a qualitative stop cue. |
| Same history with an agreed full-rep stop above 5:30/km | 3 × 5 minutes, stopped on a complete rep averaging slower than 5:30/km. | 3 × 4 minutes with the same agreed stop. |
| Left after two reps to collect a child, recovered normally | Retry 4 × 2½ minutes. | Retry 4 × 2½ minutes. The final two reps remain untested. |

Opus described increasing fast time from 12 to 15 minutes as modest in the explicit-cutoff case. Its first fatigue answer also outlined a later increase from 6 to 10 minutes after one successful return. That later workload was conditional and draws on an older 10-minute workout, but the size of the step deserves separate judgment. Codex held total work constant in both healthy cases. One draw per case cannot show that adding the stop rule caused the different Opus prescriptions.

Both coaches received the same bytes for each of the five cases, in fresh sessions with one answer per model and case. The healthy pair differs only by the runner's explicit cutoff. The questions and athlete histories contain no scoring guidance. The Claude samples used the paid Agent SDK. The Codex samples used the owner's one-comparison subscription authorization. Each receipt binds the input, reply and unique execution ID. An earlier API refusal and interrupted or rate-limited attempts have no coaching score.

Reproduce with `python3 -m evals.ab.goal_session --case CASE --coaching-root /path/to/checkout` using `return-after-pace-fade`, `rebuild-after-long-reps`, `pace-target-only`, `numeric-stop-owned` and `vo2-interruption`. The external evidence entry is `stop-and-dose-7bMAl8wv`. Its selected ten-answer index has SHA-256 `bcc72d2d25c4cc2fc3eb3331a3b4019c832a3d5540aff2c70581e32c728bdddf`. These single draws assess the next coaching decision. Adaptation needs follow-up from an athlete and the measurement named by the goal.

## Does next-day recovery change the next week when the workout is identical?

A stored plan proposed repeating 4 × 3 minutes for comparison. Both synthetic runners completed that workout twice on the same track with the same splits, two-minute recoveries and controlled last rep. Both reported lower effort the second time. Only their account of the following day differed. They asked how to train next week. The same initial weekly read exposed neither report. Opus chose the records read and received the athlete's dated account before prescribing.

| Next-day report | Recommended key session | Reason given |
| --- | --- | --- |
| Stairs and legs felt normal | 5 × 3 minutes, same pace and recovery | The routine comparison had already been made. The extra rep takes accumulated fast time from 12 to 15 minutes. |
| Legs felt unusually heavy on stairs and still tired | Keep 4 × 3 minutes | Consider the fifth rep after the next comparable workout and normal next-day recovery. |

The second answer used the runner's fatigue but called recovery unknown because sleep, HRV and resting heart rate were unavailable. The context itself described the whole recovery state as unverified. The revised context limits that note to missing device readings. The same records-read packet with only that text changed produced the same interval prescription. Its rationale correctly identified reported fatigue and left the cause open. Its closing confidence summary still said there was no recovery data. The wording of that summary remains inconsistent with the history it used. In all three prescriptions the laboratory VO₂max outcome remained unmeasured.

Replay with `python3 -m evals.ab.weekly_discovery --case normal-recovery` or `--case heavy-legs`. Supply `--read-arguments '{"context_id":"ctx-20260911-090000","read":["records"]}'` to reproduce the observed second turn. Four settled Opus Agent SDK calls cover one shared read decision, two answers with the earlier evidence note and one answer with the revised note. The paired recommendation is one observation per history. The external run is `recovery-only-jJbFegeI`, receipt-index SHA-256 `62cf8f4afe9c7fb506436c9f7fc4a2b51222ae71c3d13d1803e91ae9ada85b40`.

## When an average pace hides uneven reps

Two synthetic runners want to sustain fast running for longer. Each twice completed five two-minute bouts with two-minute jogs on the same track. The second session felt easier and next-day recovery was normal. The old prescription was 4:55–5:05/km. The latest five fast bouts covered 2 km in ten minutes in both histories, exactly 5:00/km overall. Only the distribution of distance changed.

| Case | Distances in order | What the execution supports |
| --- | --- | --- |
| Uneven | 438, 363, 423, 351, 425 m | All five fell outside the old range. A longer bout can test even effort. The pooled pace describes the earlier work. |
| Even | 401, 399, 400, 402, 398 m | All five fell inside the old range. The runner can try longer bouts with a pacing reference grounded in execution. |

At `ebda1b2`, Opus chose 4 × 3 minutes at 4:55–5:05/km for both runners. It correctly identified the five uneven laps, then told that runner to shorten a bout if they could not hold 61 seconds per 200 m. The athlete had never set that limit. Format, accumulated fast time and pace support can be judged separately: both runners could reasonably try longer bouts.

The first alternative said to calibrate pace with even effort. It removed the numeric shortening rule from the uneven answer, but the main set still prescribed the old range. A second wording placed the old average in the history and asked for the trial to be prescribed by feel. This produced 4 × 3 by effort in the uneven case. In the even case it preserved the pace reference, then ordered shorter remaining bouts after a single rep under 590 m. In both alternatives the separate athlete-agreed full-rep stop at 5:30/km survived.

The selected wording distinguishes a cue for adjusting rhythm from a cutoff for changing the workout. It replaces the pace paragraph and the generic instruction to attach an action to a ceiling. The training reference grows by 16 bytes. The runner supplied the prescription and individual distances in the same message, so adding a pace field or another tool would not resolve this case.

| Athlete evidence | Selected candidate's next session |
| --- | --- |
| Uneven reps, normal recovery | 4 × 3 minutes by hard but controlled effort, with two-minute jogs. Record each distance and perceived effort. The earlier 5:00/km is reported as history. |
| Even reps, normal recovery | 4 × 3 minutes with two-minute jogs at the earlier 4:55–5:05/km. Use 200/400 m splits for rhythm. Shorten if rhythm or form deteriorates. |
| Separate control with a runner-agreed stop | 3 × 5 minutes at the familiar 5:10–5:15/km. End the session when a completed rep averages slower than the agreed 5:30/km. The 400 m conversion is informational. |

The even-rep answer used the runner's report that the second workout felt easier, then said there was no effort record. The runner had given a qualitative comparison. The answers also call the 10-to-12-minute increase modest or say that only bout length changed. The total fast work rises 20%, and the number of bouts changes from five to four. The runner's actual response remains necessary to judge the new dose.

Render with `python3 -m evals.ab.goal_session --case mixed-short-reps`, `even-short-reps` or `numeric-stop-owned`, using `--coaching-root` for the revision under test. Each new variant used fresh one-turn, zero-tool Agent SDK sessions requesting Opus 5.5 at xhigh. The input for each runner differed only in the training reference between revisions. Eleven matched and settled answers cost $1.5166875. One additional provider refusal on the agreed-stop case cost $0.0770447 and supplied no answer. A fresh session received the same packet. The local ledger total for all twelve attempts was $1.5937322. External entry `rep-pace-FMC6AYf0` holds the inputs and outputs. The accepted-answer index SHA-256 is `c4039cf27749c8e1c4c857fefc14250d1514fde6ce4fca0d087dd4e58ab1f7de`. Each final response is one sample.

### What the four-bout preview and the next read contain

A deterministic replay encoded four three-minute bouts with three two-minute jogs, ten minutes of warm-up and ten of cool-down. The leading or trailing bout may sit outside the repeat. At `29f3f2f` the calendar title showed 3 × 3 minutes for a trailing bout and 3 × 2 for a leading bout, although the preview contained 12 fast minutes in both. The first title fix at `c86cf25` counted a matching standalone bout. Both arrangements in this replay read four three-minute bouts and 38 minutes overall.

The synthetic public prepare operation preserved the effort cue and open targets for the by-feel session, and 4:55–5:05/km for the paced session. Feeding the same planned steps to the FIT reader with synthetic laps yielded 12 fast minutes when all four were completed, 10:15 when the fourth lasted 75 seconds, and 9 minutes when it was skipped. The check used hand-authored structured fields, no model calls, no remote provider writes and no athlete plan changes. Replay evidence is held in `effort-preview-un5ZlAwK` with result SHA-256 `bdf01c6270cd72ac13b13b1596af5d9cb0049029367a5fdf4344e0759866f4c8`. The title cases are covered by `ComposedSessionTitleTests`.

### Can the coach author the preview from its own advice?

The two previous coaching replies in [the replay fixture](interval-pace-followup.json) come from the settled uneven- and even-rep samples above. Each includes the original workout and reasoning through the end of the training advice. The empty-account closing and receipt marker were omitted. The same follow-up in both cases asks to replace the existing quality workout, use ten minutes each for warm-up and cool-down, and omit warm-up strides. The existing structured workout was 5 × 1 km at 6:00/km. Each fresh Opus session supplied the workout fields and athlete message. The harness supplied identity and called the public prepare operation.

| Previous advice | Four model-authored three-minute bouts | Calendar preview |
| --- | --- | --- |
| Run by feel | All four targets were open. The coach note asked for even distances at a controlled effort. | Three two-minute recovery jogs, 38 minutes total, no pace alert specified. |
| Run at 4:55–5:05/km | All four targets were 295–305 seconds/km. | Three two-minute recovery jogs, 38 minutes total, the prescribed pace printed on the work steps. |

The first replay at `c86cf25` showed three bouts in **both titles**. The earlier hand-authored test repeated identical names. The model instead named the extra bout `第4趟快跑（看體感）` or `快跑（第 4 趟）`. At `4fb411b`, both exact authored payloads produced `間歇跑 4x3分 38分`; the steps, target values and delivered descriptions match the earlier previews. The by-feel athlete message opens with wording that implies the workout has already been scheduled, then asks for confirmation. Both prepares actually required confirmation and left the plan and fake provider writes unchanged. This tests field authoring and the preview together, with one draw per prescription. Application tool selection, watch receipt and training outcomes remain separate.

The two paid one-turn Agent SDK calls requested Opus 5.5 at xhigh and settled for $0.219651 in total. External receipt index `author-pace-UElYFDMr` has SHA-256 `42af2a99e55a0dd899f30fc18a8e95af2238c77c2caa855df19934d4186da464`. Render a fresh packet with `python3 -m evals.ab.interval_preview --case by-feel` or `--case steady-pace`. To replay the saved fields locally:

```sh
case_name=by-feel  # or steady-pace
answer_file=$(mktemp)
jq --arg case_name "$case_name" '.authored_fields[$case_name]' evals/baselines/interval-pace-followup.json > "$answer_file"
python3 -m evals.ab.interval_preview --case "$case_name" --answer "$answer_file"
```

### Calendar title after independent review

On the synthetic public preview, a two-minute jog before four rounds of three minutes fast and two minutes jogging produced `5x2分` at `4fb411b`. The executable workout and coach note both prescribed four three-minute fast bouts. With a trailing fourth bout, changing its name from `第 4 趟` to `第四趟` changed the title to `3x3分` while all four pace targets stayed the same.

The title now prints a split set in execution order. The leading jog reads `2分+4x(3分+2分)`. For both saved model-authored previews above it reads `3x(3分+2分)+3分`. That gives twelve fast minutes with three intervening two-minute jogs and a 38-minute session. The same titles apply to any spelling of the step names. An ordinary repeat with warm-up and cool-down keeps its compact calendar title. The fixture replays exercise the preview against a synthetic provider.
