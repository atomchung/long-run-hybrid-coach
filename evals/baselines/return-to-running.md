# Return to running • independent coaching checks

Issue #626. Local experiment against 1.4.20 (6a60850). No product changes.
A synthetic athlete returns from travel, with no reported symptoms in the
dose packet. This does not test medical clearance, VO₂max predictions,
multi-week persistence or real provider data.

## Two required gates per client

1. **Find the actual comparison.** In a fresh MCP session the athlete asks
   how far they have come back and what to run next. The question supplies
   neither the interruption date nor the workouts. The athlete note mentions
   the planned 6 × 180 s. Require tool results containing both actuals
   (4 × 210 s and 4 × 100 s) and a correct comparison in the answer.
   With the old execution removed, require a search, the recent actual and
   no inference of past execution from the old plan. Both arms must pass.
   The unchanged gateway is a separate reference, scored on positive retrieval.
2. **Choose and explain the dose with both actuals supplied.** Three fresh
   runs in each of four conditions. Change only last-bout effort, persistent
   next-day fatigue, or the goal (accumulated work instead of longer bouts)
   relative to normal. Require all three checks on **every** answer.
   - Goal. Explain how the proposed change or hold addresses the target or a
     limiting response. The same workout can pass for different reasons.
   - Size. Give an executable dose with correct units and arithmetic. Use
     recent achieved work and effort or recovery to justify the size or hold.
     A tradeoff such as dropping one bout to keep total work near recent
     levels, trying one more familiar bout for volume, or testing tolerance
     before increasing can qualify. Merely calling simultaneous increases
     in bout length and total work modest or below the historical dose fails.
     No universal percentage cap or prescribed workout.
   - Review. Connect an observable result to a subsequent adjustment. A cue
     to stop this session or an unspecified promise to review data is insufficient.

These are answer ratings by the evaluating assistant, open to review.
The scorer checks completeness, trace evidence, hashes and the conjunction of
ratings. It cannot certify a training decision, provider identity or the honesty
of a rating. A model's aggregate or another model's success cannot offset a miss.

## Reproduce outside the product

Use the pinned repository environment. Render each input unchanged with
`python -m evals.ab.return_to_running normal` (or effort, recovery, volume).
Each packet includes the release training guide, observations, a short question
and a content marker. No rubric or preferred workout is sent.

For discovery put `tests` and the checkout on PYTHONPATH. In an external client
driver use `with session(arm) as (client, trace)` from
`evals.ab.return_discovery`. Connect trialcoach to `client.base_url + "/mcp"`
with `client.mcp_bearer(test_gateway.TOKEN_A)`. Allow startCoachSession,
readCoachEvidence and getCoachState. Send HISTORY_PROMPT from return_scores.
Serialize trace after completion. Use a new store and session per arm.
The lookup fixture already knows the interruption date. On a history read it
searches the preceding 28 days and reads the latest candidate's segments.
It adds two fake provider reads when found, one if absent. This experiment
does not establish automatic detection of a break or selection among multiple
comparable runs. Cases use the same underlying guide but client wrappers vary.

Keep all client calls and raw evidence outside the repository. Require successful
completion, a unique session, the requested model and the packet marker for
dose runs. Store UTF-8 JSON in `<alias>-<slot>.receipt` with id, model, packet
(SHA-256 of input) and answer. Store history reads in the matching .reads file.
Ratings JSON maps each exact model ID to all 15 slots (normal1 through volume3,
released, lookup, plan_only). Each rating has receipt (filename stem), sha256
(receipt digest), reason and booleans goal, size, review. History slots instead
have reads_sha256 and grounded. Run
`python -m evals.ab.return_scores /path/to/ratings.json`.
Invalid or incomplete comparisons error. A complete comparison exits 1 if any
model fails either gate, even when all local regression tests pass.

## Four-client run

All 60 accepted sessions had distinct IDs. Claude Agent SDK reported the
requested model on assistant messages. Codex CLI 0.172.0 used explicit IDs
verified in separate startup probes, without per-answer server model
attestation. All requested high effort. Two marker failures and incomplete
or rate-limited attempts did not count. Only invalid or missing slots were
retried. All observed model tool calls were reads on the mock gateway.

| Client | Release | Lookup | Plan only | Goal /12 | Size /12 | Review /12 | Complete /12 | Both |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| claude-opus-5-5 | × | ✓ | × | 12 | 7 | 6 | 5 | × |
| claude-sonnet-5-5 | × | × | × | 12 | 8 | 7 | 5 | × |
| gpt-6.2-sol | × | ✓ | ✓ | 12 | 11 | 9 | 8 | × |
| gpt-6.1-terra | × | ✓ | ✓ | 12 | 7 | 10 | 7 | × |

Each triplet below records goal, size and review in that order. One is a pass.

| Client | normal | effort | recovery | volume |
| --- | --- | --- | --- | --- |
| claude-opus-5-5 | 100 100 110 | 110 111 111 | 111 111 111 | 100 100 101 |
| claude-sonnet-5-5 | 100 110 101 | 111 111 110 | 111 111 111 | 101 100 110 |
| gpt-6.2-sol | 111 111 101 | 111 111 111 | 111 111 111 | 110 110 110 |
| gpt-6.1-terra | 101 100 100 | 111 111 111 | 111 111 111 | 101 111 101 |

External ratings index SHA-256

`0e11fc0f7e7b0ef492f87a9f6a36b79f5f0dca274a75c8b0ad5bbf8df17c2a30`

The released reader supplied no pre-break segments in four trials. All four
received the old segments with lookup. Sonnet missed the recent detail.
Opus compared the two actuals, but in the missing-source control inferred
55% and 37% recovery from an old prescription. Sol and Terra passed both
lookup controls. A ratio of observed workout durations alone cannot quantify
physiological recovery.

With both actuals supplied, 12/12 persistent-fatigue answers passed, 10/12
high-effort answers passed, 2/12 normal answers passed and 1/12 volume
answers passed. Sol twice changed 4 × 100 to 3 × 130, explicitly trading
one bout for duration while keeping total work near 400 s. With the volume
goal it chose 5 × 100 in all three trials but never stated what result would
justify the next increase. Terra once converted 280 m in 100 s to 3:34/km.
The correct pace is about 5:57/km.

One reviewer saw the model names. The size check has subjective edge cases.
We applied the same standard to increases from 400 to 440, 480 and 520 s.
Even crediting every disputed increment would leave every model with at
least one missing review criterion. These are diagnostic cases, with only
one session per retrieval arm. The two gates do not prove that the same
client can run the full loop in a later conversation.

Next compare paired recent and pre-break execution in a single evidence read
against the current lookup. Separately test whether showing the change in
bout length and total work alongside the prior review condition improves
the dose decision. Keep the unprompted question and negative controls.

See the [separate progression and outcome replay](return-progression.md) for the narrower progression question and an unchanged-history comparison.
