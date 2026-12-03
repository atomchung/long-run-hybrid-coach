# API acceptance for goal-linked progression

The athlete asks the coach to choose next week’s work. Both revisions receive identical synthetic athlete evidence. The comparison uses the incoming guidance at `1a0f1be` and the candidate at `e9a15b5`. Each coaching answer comes from `claude-api-agent-task` through the Claude Agent SDK with `claude-opus-5-5` requested at `xhigh`, one turn and zero tools.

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
