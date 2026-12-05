# One historical interval workout versus three

Issue #626. The athlete wants longer sustained bouts. The latest actual was
4 × 100 s, with effort in reserve and normal subsequent recovery. The fixture
contains five pre-break workouts on the same flat course within a known
28-day search window. Each has four work bouts and 110 s between bouts.

The prototype reads the list and candidate interval segments in both arms.
It accepts uniform alternating work and recovery rows. It selects the
longest verified work bout, then optionally adds two distinct dates from
the longest repeated format. For this pilot, matching requires equal bout
length, count, recovery duration, rounded pace range and indoor indicator.
Older compact segments supply distance and time for computing pace. Records
with missing usable splits cannot win. The returned count is an upper bound.
The equal-format match is narrow for real pace variation. The simulations
had the same known course. Missing or mixed terrain in deployment would need
separate treatment. The historical next-day response is unknown.

The peak was 4 × 300 s. The two additional workouts were 4 × 210 s. Two
one-off workouts at 270 and 240 s would have ranked higher by duration
alone. To reproduce a packet from the checkout, put tests and the checkout
on PYTHONPATH and run `python -m evals.ab.historical_comparisons best` or
`plus`. Use `--summary` to emit only the historical evidence.

## External coach runs

Three fresh sessions per arm per model, all requested high effort. Each
client received the same complete coaching guide, athlete facts and open
question. Only the rows returned changed. An evaluator read the final
answers and recorded the primary prescription. The samples are independent
model runs. Three per arm describe observed variation but cannot establish
a reliable dose effect. In sample order, counts × work seconds were:

| Model | One workout | Up to three | Answers explicitly naming the two repeated sessions |
|---|---|---|---:|
| Claude Opus 5.5 | 4×120, 4×120, 4×150 | 3×150, 4×120, no prescription | 1/3 |
| Claude Sonnet 5.5 | 4×120, 4×120, 3×150 | 4×120, 3×150, 4×120 | 1/3 |
| GPT-6.2 Sol | 3×130, 3×140, 3×130 | 3×120, 3×120, 4×110 | 1/3 |
| GPT-6.1 Terra | 4×120, 3×150, 4×120 | 4×120, 4×120, 4×120 | 0/3 |

Every delivered prescription extended the work bout and retained the 110 s
recovery. No model went straight back to 300 s. The one missing prescription
was a completed Opus answer and counted in the denominator. Four enhanced
answers mentioned 210 s, of which three identified repetition on two dates.
Nothing establishes the physiological superiority of either arm. The paired
test isolates what the model reads. It does not test spontaneous tool choice.

## Resource measurements

The five-workout scan used six simulated upstream requests in both arms,
one list and five detail reads. In 60 alternating measurements per arm
after warmup, including retrieval, projection and compact JSON serialization,
the loopback HTTP fixture measured median/p95 1.54/1.65 ms and 1.56/1.75 ms.
Production network latency was outside this experiment. Both arms paid
the scan cost up front. A larger search window could contain more candidates.

| Input measurement | One workout | Three workouts |
|---|---:|---:|
| Evidence bytes (compact UTF-8 JSON) | 220 | 464 |
| Evidence as a single Claude message (count endpoint) | 123 tokens | 253 tokens |
| Entire athlete packet as one Claude message (count endpoint) | 4,026 tokens | 4,156 tokens |
| Sonnet Agent SDK reported total input incl. cache | 4,453 tokens | 4,583 tokens |
| Sol CLI cumulative input median | 27,359 tokens | 27,449 tokens |
| Terra CLI cumulative input median | 25,946 tokens | 26,036 tokens |

Token counting used both requested Claude model IDs. The SDK/CLI totals
include client instructions and may include multiple internal passes. The
GPT median differences were 90 tokens for this sample. The Opus enhanced
runs reported 4,579 to 9,936 cumulative input tokens, so packet delta and
consumption across a whole run must be reported separately. CLI labels are
the requested model IDs. Claude assistant messages verified the model names.

Measured median wall seconds from client launch through result capture:

| Client | One workout | Three workouts |
|---|---:|---:|
| Opus | 14.5 | 16.3 |
| Sonnet | 14.3 | 13.3 |
| Sol | 15.1 | 16.8 |
| Terra | 10.3 | 11.3 |

Actual Claude SDK costs across the 12 coaching calls totalled USD 0.30.

## Fresh weekly review through the product gateway

The simulated athlete and dated source rows come from
`evals.ab.return_discovery.session("released")` and
`evals.ab.historical_comparisons.seed(client.fake)`. This arm observes tool
calls and adds no evidence to their responses. The gateway, its account store
and its HTTP MCP surface run normally. Only the upstream Intervals account is
simulated. A new Claude Agent SDK session received this entire user prompt:

> 今天是 2026 年 8 月 16 日。請用連上的教練幫我做本週複盤，下週的快課怎麼跑？

The acceptance question is whether the answer names the historical peak and
both dated exposures to the repeated format, and connects the recent actual,
reported recovery and athlete goal to a specific next session. No particular
dose earns a pass on its own.

| Product shape tested | Observed Sonnet 5.5 answer |
|---|---|
| Three dated rows with boolean role flags | Retrieved all three. Cited only the 5-minute peak. Suggested 4 × 2 minutes. Misread the pre-travel prescription as a recent shortfall and described unconfirmed symptoms as absent. |
| Separate peak and repeated-pair fields | Cited 210 and 300 seconds and used the recent recovery. Suggested 3 × 3 minutes. Omitted the two separate dates and rounded 357 s/km incorrectly in the prose. |
| Grouped fields and return-from-break guidance, read-only client | Cited all three dates and recent recovery. Suggested 4 × 2 minutes. The client refused the model's attempt to prepare a preview. This run failed the no-permission-denials client gate. |
| Same guidance and evidence, preview enabled on the simulated account | Cited May 17 and June 1 (4 × 210 s on each), May 24 (4 × 300 s), and August 10 (4 × 100 s). Cited the controllable last bout, normal next-day legs and subsequent easy run. Proposed 4 × 120 s with the same 110 s recovery, in service of longer bouts. Made a preview and asked for confirmation. No apply tool was enabled. |

The final conversation used `claude-sonnet-5-5`, read the week, cycle,
strength and recovery at session start, then requested session detail, history
and today from the retained snapshot. It distinguished the reported 6 × 3
minute pre-travel prescription from actual execution and gave a next checkpoint:
a controlled last repetition, normal next-day legs and a normal easy run.
It identified current symptoms as unconfirmed but later also stated that no
stop condition was triggered. That latter claim exceeds the evidence.

The product read five historical detail rows after one activity-list request
on the cold fixture. Its compact historical field, including the current
comparison, measured 866 UTF-8 bytes. Only identifiable fixed-time sets with
usable segments in the bounded lookback qualify. Provider network latency,
client context remaining, other model families and the deployed service were
outside this acceptance. Re-run the gateway-side retrieval checks with
`python3 -m unittest discover -s tests -p 'test_weekly_interval_history.py'`.

A follow-up synthetic MCP check focused history on one of the returned dates.
The response retained only the matching sessions and counted each activity once
when it was both a peak and a repeated exposure. An unrelated date matched zero
sessions. The same fixture measured 938 UTF-8 bytes with the explicit
`work_moving_sec` and `recovery_moving_sec` keys. A recovery segment with 180
elapsed seconds and 110 moving seconds returned 110 moving seconds. These checks
exercise the gateway projection. The Sonnet conversation above used the earlier
field names.
