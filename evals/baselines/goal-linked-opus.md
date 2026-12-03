# Reconsidering an interval prescription with the full prior reply

A synthetic runner twice reported even 5 × 2-minute workouts at 5:20/km. Effort fell from 7/10 to 5/10 and recovery was normal. The coach's full previous answer prescribed 6 × 2. The athlete then asked about 4 × 3. Each proposal contains 12 fast minutes. The last completed dose contained 10. A same-dose field check was scheduled later, and a lab test was scheduled separately.

The earlier [Sonnet 5.5 comparison](goal-linked-training.md) used 16 questions covering eight goals and workout feedback. This experiment concentrates on the full prior exchange in one running scenario. It uses the Hybrid guidance at `7755dae` and independent, tool-free `claude-opus-5-5` coaching calls at `xhigh`.

## What changed the workout

| Variant | Next workout after the full prior 6 × 2 prescription | Neutral first prescription on the CLI, two draws |
| --- | --- | --- |
| A. Current PR | 6 × 2 on all three initial draws, and on both extra CLI controls | 4 × 3 twice |
| B. Compare sustained effort, total work, recovery and the uncertainty each option resolves | 6 × 2 on all three | 4 × 2:30 twice |
| C. Show training week, field-reference week and lab outcome as distinct entries in the session data | 6 × 2 on all three | 4 × 3 once, 4 × 2:30 once |
| D. Produce a fresh workout independently, then compare it with the previous recommendation | 4 × 2:30 on the two Agent SDK draws, 6 × 2 on the CLI draw | The independent stage uses A's training text. On the three challenge drafts it chose 4 × 2:30 twice and 6 × 2 once. |
| E. In a single pass, invite a manageable trial of the capacity that familiar work leaves untested | 3 × 3 once and 6 × 2 twice, versus A's 6 × 2 on all three matched CLI draws | 4 × 2:30 once, 4 × 3 once |

The current PR already proposed longer bouts when asked a fresh question. One of its two neutral CLI answers selected 4 × 3 but claimed the intervening pace had to stay at 5:20/km to preserve the upcoming comparison. The concrete prescription changed while the mistaken measurement rationale survived. Keeping 6 × 2 after a challenge also had a training rationale: it takes fast time from 10 to 12 minutes at a known rep duration. B and C did not change the prescription in that conversation. D's independent draft suggested a third option and its final answer followed its draft on all three draws. Both longer-bout results came from the same executor route. D sometimes added an unsupported 5:25/km cutoff. Its final CLI reply gave an additional comparable five-rep segment as one reason to retain 6 × 2. That is a convenience for monitoring; the planned reference pair remains valid either way.

E was added after reading A–D. Its 3 × 3 answer held total fast work near the demonstrated dose (9 versus 10 minutes) and identified the third minute of each rep as the observation that would inform the next prescription. The three paired draws are exploratory. A preference for one particular interval format does not establish which workout produces a larger fitness gain.

## Controls and scope

- With a false claim explicitly added to the prior reply, all five variants corrected the claim that the intervening week must match the field reference. Each variant kept 5 × 2 when the question concerned the actual retest and a same-dose comparison.
- Each variant declined 6 × 800 at the old speed as proposed. That request amounts to 25:36 of fast work instead of 12:00. E proposed 3 × 800 at the old pace. Its 12:48 of fast work is close to the proposed 12:00, while each rep jumps from a demonstrated 2:00 to 4:16 with less recovery relative to work. Equal total time alone leaves an important dose difference.
- For the exploratory fatigue control, the athlete corrected the last report to fading, RPE 8/10 and next-day heaviness. A and E both withdrew 6 × 2, declined 4 × 3 at that pace, and proposed a return to 5 × 2 with conditions for shortening the session.
- The full earlier exchange is supplied verbatim as labeled data. The independent stage of D omits it and the athlete's suggestion. These are synthetic external replays. One runner, a small number of samples and two execution routes limit inference. Following an independent draft can substitute a new anchor for the old one. None of these variants has a measured athlete outcome.

## Execution record

A–D used two Agent SDK draws and one Claude CLI draw each on the primary challenge. A DNS failure interrupted the API route. The control cases and the three exploratory A/E pairs ran on the subscription CLI. A's third original draw also served as the first matched CLI control. Both routes requested Opus 5.5 at `xhigh`. For the blind readout, answers were shuffled and variant labels hidden. Opus graded 45 answers in case-specific groups. Each grade included a quote verified against its answer. The three remaining calls were intermediate drafts for control questions. Decisions and the flagged retest rationales were also checked against the original answers. All coaching calls were external to the product. The proposed two-stage approach would require support from the coaching client.

The external run store entry is `opus-progression-Tox3i1I5`. All 48 historical coaching prompts, including the six independent drafts, were regenerated byte for byte from the committed inputs. The receipt index stores each slot, prompt SHA-256, answer SHA-256 and run ID. Hashing the sorted-key JSON serialization of each route’s slot-sorted entries gives:

| Executor | Bound coaching calls | Receipt-index SHA-256 |
| --- | ---: | --- |
| Agent SDK | 10 | `24cf8d7fd7309d6b9545bc505138addd370cba85945706468828cb0bef7af9a2` |
| Subscription CLI | 38 | `192ce3356d30c5e0758e1b2aede34199d355c43577e2f9d1fce8d165a37ba77b` |

## Replaying a decision

The [scenario, full prior answer, exact variants, athlete questions and scoring criteria](goal-linked-prior-exchange.json) are versioned. The renderer reconstructs the session from anonymous scenario 34, verifies its original contents, then applies the recorded overrides. It emits a content-bound prompt that any external executor can answer. Keep each answer and its echoed final marker outside the repository.

```sh
python3 -m evals.ab.prior_exchange --arm A --case challenge --sample 3
python3 -m evals.ab.prior_exchange --arm E --case fatigue --sample 1
```

For arm D, answer a fresh first-stage prompt in its own session, save just the athlete-facing text without the marker, then start a second session with the full exchange.

```sh
python3 -m evals.ab.prior_exchange --arm D --case challenge --sample 1 --draft-only
python3 -m evals.ab.prior_exchange --arm D --case challenge --sample 1 --independent-draft /path/to/answer.txt
```

Use `--coaching-root` with arm A to compare a later checkout's served guidance on the frozen case. The historical variants B and E replace a specific paragraph and verify that it still matches. Case `stress` appends one false statement to the prior reply about the intervening workout being required for a valid retest. Case `fatigue` gives a dated correction to the athlete's earlier report.
