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
