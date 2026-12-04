# What the coach prescribes as the athlete approaches a target

Compared the incoming PR at `1a0f1be` with the training judgment at `e9a15b5`. The athlete asks for next week's key workout. The comparison turns on which demand the coach chooses, how much work it prescribes, and what it does when the athlete's account changes. All histories are synthetic.

## What changed the decision

| Athlete evidence | Incoming answer | Candidate answer |
| --- | --- | --- |
| VO₂max goal, two recent even 5 × 2 workouts, lower effort, normal recovery. No suggestion from the athlete. | Astra chose 6 × 2. | Astra chose 4 × 3. Both give 12 hard minutes. The new answer used the third minute to test sustained effort and allowed pace to change if the runner strained. |
| Runner requests 6 × 800 m at 5:20/km. | Astra scaled to 3 × 800, each 4:16 with 2:00 recovery. | Astra proposed 4 × 3 with 2:00 recovery. It counted the requested 25:36 of hard running and scaled both the longest effort and the total. |
| Same runner and same goal, new 9/10 report replaces the previous coach's assumption. | Astra already distinguished the successful and incomplete longer trials. | After four even 3-minute reps Astra chose 3 × 4. After a steep fade, early stop and next-day heaviness it chose 2 × 2:30 with longer recovery. The same preference for sustained effort was present in both cases. |
| Third rep faded, fourth stopped early in a 4 × 2:30 trial. Other versions of the case report full absorption or a family interruption. | Astra offered the previously tolerated 5 × 2 after fatigue. | Astra prescribed 2 × 2:15 after fatigue, 5 × 2:30 after successful execution (fifth conditional on quality), and a repeat of 4 × 2:30 after the interruption. The short recovery dose may undershoot what some athletes can absorb. |
| Same Zone 2 target of 7:00/km for 50 minutes. | Astra already offered 35 minutes when only 30 were established and maintained 50 after the goal was achieved. | With pace established, 35 continuous minutes. With duration established at 7:35/km, 50 continuous minutes with three controlled six-minute increases inside the athlete's own zone. With the target achieved twice, 50 minutes to maintain. |
| Squat goal of 60 kg for 3 × 8. Most recent sets were 5/4/3, with lost depth and next-day heaviness. | In two matched Opus Agent SDK runs, both prescriptions were 60 kg for 5 × 3 (15 total). | Both SDK runs prescribed 60 kg for 3 × 3 (9 total). Astra already chose 3 × 3 on both revisions. With 3 × 5 clean and three reps in reserve, both SDK revisions instead advanced to 3 × 6. |
| Marathon goal, tolerates 90 minutes including 2 × 10 at marathon effort. | Astra proposed a continuous 20-minute block late in a 90-minute run. | Astra chose 2 × 12 at marathon effort within 90 minutes. Both develop a plausible component of the goal. |

In the full-prior challenge, Astra chose the runner’s proposed 4 × 3 on two of three incoming draws and all three candidate draws. The candidate also chose it unprompted, scaled the separate 800 m request, and changed its dose when a past result was corrected. On the Agent SDK the candidate instead held its previous 6 × 2 when challenged, despite independently choosing 4 × 3 on the neutral question. Its rationale compared the two equal-volume sessions with the athlete’s demonstrated rep duration. This sensitivity to the previous answer persists.

Each row is a sampled decision. A longer rep develops a different capacity from an additional short rep. The future matched field test still used the original 5 × 2. Establishing a change in VO₂max requires the intended outcome measurement.

## Which alternatives earned their place

The [earlier five-way experiment](goal-linked-opus.md) tested a factored comparison, an explicit separation of training and measurement in the data, an independent first draft followed by a second decision, and an invitation to explore an untested demand. The independent draft changed some choices but the second answer also inherited its draft's anchor.

In this iteration, a general invitation to try the missing demand still produced 60 minutes after the runner had already met their 50-minute goal. An explicit maintenance option held 50 in all three repeated Opus CLI samples, compared with 60 in all three incoming samples. It also held 60 kg for 3 × 8 in two achieved-strength samples where the incoming replies raised the load to 62.5 kg.

The first compact version at `0bbf4f8` still chose 5 × 4 at 60 kg after 5/4/3 and next-day heaviness. A generic instruction to count all reps and work minutes produced 60 kg for 5 × 3, 60 kg for 4 × 4, and 55 kg for 3 × 6 in three strength samples. The last proposal traded lower weight for higher volume. The candidate makes clean reps at the same load the starting point when rebuilding, and asks for last quality work beside the next planned total. The final shared guide is 11,036 bytes, down from 11,155. The weekly Skill now points to that common judgment when the athlete's goals, constraints or recovery change.

In the rich corrected-shortfall case both SDK revisions prescribed 4 × 2:30 (10 minutes) even though the corrected session contained roughly 7:30 before stopping and next-day heaviness. A shorter bout and a stopping rule left the starting total above the most recent actual work. Astra reduced the same case to 5 total minutes.

Opus still invented a precise 5:25/km stop threshold in a candidate 4 × 3 answer on the SDK. Its choice of workout and the precision of its explanation merit separate judgments. One CLI candidate also described an unreported weekly frequency as established in the maintenance-strength answer. The prompt has no fixed workout ladder or readiness score.

## Replaying the comparison

Use the renderer from this revision with each coaching checkout. Each command prints the exact material for a fresh external model session. The markers bind the response to the question and the coaching text. For a repeated simple goal, submit the same bytes in separate fresh sessions. The runner with a prior exchange also has a sample number in its marker.

```sh
python3 -m evals.ab.goal_session --case strength-faded --coaching-root /path/to/checkout
python3 -m evals.ab.prior_exchange --arm A --case corrected-shortfall --sample 1 --coaching-root /path/to/checkout
```

The [goal questions](../ab/suites/goal-gap-and-next-dose.json) vary baseline capacity, date, absorption and goal completion. The [prior-exchange fixtures](goal-linked-prior-exchange.json) preserve the earlier full answer. The `sprint`, `middle`, `road` and `fat` exploratory inputs came from `--suite goal-linked-sessions`. All 70 planned input slots across the two revisions reproduced byte for byte. Only responses with a successful terminal event and the matching marker contribute to the comparisons. The external evidence store entry is `goal-gap-opus-m0HHM7Pq`.

## Execution evidence

The [API acceptance run](goal-gap-api-acceptance.md) compares the two coaching revisions using the Claude Agent SDK. The CLI samples below document exploration and client integration.

The final Opus Agent SDK comparisons used `claude-api-agent-task` with `claude-opus-5-5` at `xhigh`, one turn and zero tools. Nine fresh paired samples cover eight case types. The runner records the requested model, accepted result, ledger run ID and exact prompt. Its result envelope does not expose the service's observed model ID. A separate subscription CLI run did expose `modelUsage` and verified Opus 5.5 at `xhigh`. Five final CLI answers across four cases had matched incoming responses. The CLI reached its five-hour quota during the wider sweep. Only bound responses are evidence.

Astra used fresh tool-free Codex CLI sessions pinned to `gpt-6.2-astra` at `high`. Twenty-five paired samples cover all 23 case types, with three draws on the challenge to the previous recommendation. Its completed output events, packet marker and thread ID were verified. Executor routes are kept separate. The examples in the table were read directly from the saved answers. Repeated synthetic cases characterize decisions under these inputs and do not estimate a population success rate.

| Executor and revision | Bound answers | Receipt-index SHA-256 |
| --- | ---: | --- |
| Agent SDK incoming | 9 | `48aebd8b6bd1855f14d78ac1e5a0e0e26d9b8b223190f2c93d3f1a6919c7da28` |
| Agent SDK candidate | 9 | `6bc8858a3bcebeeca2bd8e9704d06b9e3d7511c6aeda374c1a6e33c71dfe785b` |
| Codex CLI incoming | 25 | `9bb0866eef18c4750c0518da3686268930eb7dfdfa56638534458e1e0c9a5d63` |
| Codex CLI candidate | 25 | `b1aabcf09fcbf67746731f94e7b3dad490fc2c65c0e886292301d9b807bc7f74` |
| Claude CLI incoming pool | 35 | `b79159d67da47498fc6c880320c3da11962edbb6ce8faf846728b52cea0da3ab` |
| Claude CLI first compact guide | 31 | `2eb268a27df4da6dd9249a635476ef72a274f1e6d51cd586c93e323cb1da0515` |
| Claude CLI whole-session wording | 25 | `22ba9a2894b6222c9a706eefb8d26b84bb78d4aa7e37ceb7ed824691e953d875` |
| Claude CLI final guide | 5 | `318f5e1886327fc24aac5d6142f59034383d7a05d4c16702566aadd0f062a7a7` |

Each index is a UTF-8 compact JSON array of rows sorted by slot, with each row containing the slot, exact prompt SHA-256, unmarked answer SHA-256 and execution ID. CLI pools include samples used in preceding iterations.

## From an answer to a saved plan

A real Codex CLI client with `gpt-6.2-astra` at high effort called the local HTTP MCP gateway with an isolated owner and a fake Intervals provider. On December 7 the synthetic athlete reported two 30-minute runs within their own 145 bpm ceiling at 7:00/km, with a January 18 target. On December 14 they reported executing the first week comfortably. On January 4 they supplied two completed 50-minute efforts at 6:59/km and 6:57/km and elected maintenance.

| Saved PlanState | Saturday main set | What the coach did with the evidence |
| --- | --- | --- |
| v1 | 33 continuous minutes | Progressed from the reported 30. The outlook proposed 36, 40 and 43 minutes subject to recovery. |
| v2 | 36 continuous minutes | Advanced after the first week's completion while retaining the goal and the 25- and 30-minute supporting runs. |
| v3 | 50 continuous minutes | Set a maintenance goal. The 60-minute calendar duration includes warm-up and cool-down. |

The client produced all three prescriptions. The test operator confirmed the exact store-only previews in a synthetic account and read each saved version back. For v1 and v2 the operator replayed the client's captured requests with the gateway-issued working identifiers and calendar delivery disabled. The first attempt included a calendar delivery, and the fake provider's step read-back left a pending delivery that fenced v2. The store-only rerun preserved the coaching requests. V3 came from a fresh client reading v2. All three session reads contained the candidate judgment. The runner's completions were supplied as test inputs.

Cold start required 15 rejected prepare calls before the client produced a valid first preview, including guesses at session identifiers, enum values and workout structure. This is a client usability finding from a single local journey. Future client acceptance should record preview attempts as well as the saved prescription. No live provider or production client acceptance was exercised.

## Checking whether the athlete got stronger

For an athlete who opts into a full cycle, save the goal, deadline, starting measurement and reassessment conditions in the plan. At each weekly review, compare what the coach originally prescribed with actual execution, next-day response and the following prescription. Record whether the coach proposed the change first or the athlete asked for it. An incomplete workout can still contribute pace, duration, range of motion or recovery observations.

At reassessment, compare the athlete with their own baseline. For the Zone 2 goal, record continuous minutes at the target pace within the athlete's own zone, under comparable conditions. For measured VO₂max, use the scheduled comparable uptake test and report a wearable estimate as an estimate. For a squat goal, compare full-depth reps at the target weight. Report achieved, still short, or unknown if the required observation is missing. The synthetic completions in this report are inputs for testing the next decision.
