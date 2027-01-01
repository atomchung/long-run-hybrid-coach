# Demo entry

The public playground behind the Product Hunt launch: one synthetic athlete, one endpoint,
no account. It is a **second Railway service built from this same repository**, not a route
added to the Coach Gateway — separate process, separate secret, separate rate limits, no
volume, no Intervals credentials. A visitor hammering the demo cannot slow, break, or reach
a connected athlete's plan, and a demo deploy cannot take the gateway down with it.

Three names, three jobs, and they do not overlap:

| | |
| --- | --- |
| `mcp.paceandstaystrong.com` | the production Coach Gateway — connected athletes, OAuth, real plans |
| `demo-api.paceandstaystrong.com` | this service |
| `paceandstaystrong.com/demo.html`, `/zh/demo.html` | the page a visitor opens, which calls the middle one |

The demo route is never added to the gateway and the gateway's host never answers demo
traffic. `PUBLIC_HOST` in [`config.py`](config.py) is where that decision is written down,
and `tests/test_demo_deployment.py` fails if the documentation drifts off it.

What it does share is the part worth sharing. The context contract, the evidence
projection, the PlanState schema and the plan-change projector are imported from
`garmin_coach_loop` and used exactly as the gateway uses them. There is no second coaching
engine here, no second prompt-only coach, no second PlanState schema, and no second set of
decision rules.

## The boundary

Read, reason, explore, preview. That is all of it.

| | |
| --- | --- |
| Allowed | `read_demo_evidence` — load evidence groups the first read left out |
| Allowed | `preview_demo_plan_change` — project one change request and show the preview |
| Refused | every provider write, calendar delivery, OAuth step, account mutation, deletion, and any change to a PlanState |

The refusal is a named decision in [`boundary.py`](boundary.py), not an omission. A model
that asks for `applyCoachDecision` is answered with `demo_write_forbidden` and told, in
words it can pass on, that this is a playground — which is a better answer than "no such
tool", because it is the true one. There is no code path in this process that reaches a
store, a provider or an owner, so nothing here can be talked into a write.

A preview is computed against **this conversation's own copy** of the fixture plan and is
never applied. No DecisionEvent is stored, no version is spent, and no confirmation is
offered, because there is nothing to confirm into.

## The athlete

[`fixtures/coach-context.json`](fixtures/coach-context.json) and
[`fixtures/plan-state.json`](fixtures/plan-state.json), held to the product's own
validators by `tests/test_demo_fixture.py`. Anonymous and synthetic: no name, no account,
no provider id, no contact detail. What it contains is not restated here --
[`fixtures/manifest.json`](fixtures/manifest.json) says it once, and
`tests/test_demo_fixture.py` asserts it, so a page that summarised it would be a third
copy to keep in step.

The half worth saying out loud is that it is **deliberately incomplete**. A fixture where
every field is populated would teach the demo that evidence is always there, which is the
one habit this product spends the most code refusing (AGENTS.md 3), so several of its
records are missing on purpose. The manifest lists which. Each is named in the context's
own `unknowns`, and a reply that reads one as a zero is wrong, not terse.

## The endpoint

```
POST /demo/v1/respond
Content-Type: application/json

{"session_id": "opaque-random-id", "message": "...", "locale": "zh-Hant"}
```

`locale` is optional. For English and Chinese pages it tells the model which language to
use when the visitor's message gives no clue, as with a single letter like `b`.

```json
{"reply": "...", "turn": 3}
```

`turn` is this conversation's own count, and it is there so the page can notice a
conversation it has lost. A session that expired, or one this process never had because it
restarted, answers `turn: 1` while the browser still holds the same `session_id` and still
shows the transcript above it -- which reads as a coach that forgot rather than as a
conversation that ended.

In production that is `https://demo-api.paceandstaystrong.com/demo/v1/respond`.

Send `Accept: text/event-stream, application/json` to receive SSE on this same route.
Callers without that preference keep the JSON response above. The request body, locale,
limits, model, instructions and available acts are identical.

```text
event: delta
data: {"text":"The beginning of the answer"}

event: done
data: {"reply":"The complete answer", "turn":3}

```

`delta` carries final-answer text only. `done` supplies the authoritative full reply and
turn number; it may arrive without any deltas. Reasoning, tool arguments, evidence payloads
and intermediate commentary are never streamed. While tool calls remain possible, unphased
text waits for completion because it may precede a tool call. The existing forced no-tools
last round can also stream unphased text. No extra model call or prompt is added to obtain
a stream. See OpenAI's [streaming events](https://developers.openai.com/api/docs/guides/streaming-responses)
and [message phases](https://developers.openai.com/api/docs/guides/reasoning#phase-parameter).

Before the first event, a failure can still use its normal JSON HTTP error. After the
stream starts, `event: error` carries the same `{"error":{"code":"...","message":"..."}}`
shape, with an optional top-level `retry_after` in seconds. EOF without `done` is failure,
not an answer. Clients should discard unfinished text and must not retry automatically.
History and exploratory previews commit only after the complete `done` frame is written
and flushed successfully. An observed disconnect or any failure refunds the session turn
and releases its lock; a successful write alone cannot prove receipt by a browser.

`GET /healthz` reports whether this deployment can answer and is the platform health check.

Errors are machine-readable and carry a stable code:

| Status | `error.code` | |
| --- | --- | --- |
| 400 | `invalid_request`, `session_id_invalid`, `message_too_long` | the request cannot be read as a turn |
| 403 | `origin_not_allowed` | the browser origin is not on the allowlist |
| 404 | `not_found` | there is one route and this is not it |
| 409 | `turn_limit_reached`, `session_busy` | this conversation has spent its turns, or is already answering one |
| 413 | `payload_too_large` | the body is past the byte limit |
| 415 | `unsupported_media_type` | JSON only — there is no upload path |
| 429 | `rate_limited`, `model_rate_limited` | too many requests, with `Retry-After` — both clear on their own |
| 502 / 503 / 504 | `model_unavailable`, `model_no_answer`, `model_output_truncated`, `demo_model_unconfigured`, `model_quota_exhausted`, `model_timeout` | the turn could not be answered |

A turn that failed for any of the last row does **not** count against the conversation's
turn budget: the visitor got no answer, and losing part of a short demo to a provider
timeout is not their doing.

An empty or whitespace-only answer produces `model_no_answer` (HTTP 502, or an
`error` event if streaming has begun). The client can explain it in the page's language.
The previous history and previews stay intact. The request still counts toward the rate limit.

`model_quota_exhausted` is a `503` here although the provider answered `429`. The provider
uses one status for two opposite instructions — "you asked too often" and "there is no
credit left" — and only the error body says which. A rate limit is the caller's business
and keeps its `429` and its `Retry-After`; an account with no credit will refuse every
request identically until somebody pays, so it is the deployment's condition, reads the
same way as `demo_model_unconfigured`, and carries no `Retry-After` because there is no
time after which it clears. The sentence a visitor gets says the demo is unavailable
rather than telling them to try again shortly. The provider's own word for the refusal is
written to the log and never into a response, and `GET /healthz` reports
`model_quota: exhausted` from the last call that was refused — which is how a deploy check
tells a credential that is set from one that can pay.

## Sessions

A `session_id` is an opaque random token the page generates. It is not a login and grants
nothing; two ids reach two conversations about the same synthetic athlete. What it must
never do is let one visitor's exploration appear in another's, so a session holds its own
deep copy of the plan and its own history, and nothing is shared between them.

Bounded in three directions, because the endpoint is anonymous: sessions expire after an
hour of silence by default, a conversation is capped at 12 turns, and the store holds 500
sessions before the least recently touched is dropped. The hour is idle time between turns,
not the length of a conversation, and it is long because a visitor reads a week of training
between one turn and the next. The two bounds meet: a conversation keeps its slot for the
whole hour, so past 500 live conversations the store, not the clock, is what ends the oldest
one -- and it ends the same way, as a turn answered from an empty history. Memory only — no volume, no database, and a deploy starts
every conversation over, which is the correct lifetime for a playground.

### The conversation it is built for

Three turns, one session, committed in the same file. Each of the last two names something
only an earlier turn said, so a service that lost the history cannot answer them -- it asks
which option was meant, which is what a visitor was answered with in public.

```
Give me two different ways to adjust next week, and say what each one costs.
I'll take the second one, but Saturday is down to 30 minutes.
Compared with the first option, what am I giving up?
```

The run checks two things about these that no separate turn can show: the reply does not say
it has lost the conversation, and the service answered the second and third turns as turns
two and three rather than as turn one. Whether the shorter Saturday was honoured is a
judgment about coaching, so it stays a hint for whoever reads the transcript.

## The model

The OpenAI Responses API, on `gpt-5.6-luna`, pinned as a constant in [`model.py`](model.py).
There is no environment override and no fallback to another model when a call fails: a demo
that quietly answers from something else is a demo whose answers mean nothing, so a failure
is reported as a failure.

Every provider-specific shape is in that one file — the request body, which response items
carry into the next round, how a tool result is spelled, and how a failure maps onto this
service's codes. `service.py` drives a conversation without naming a provider field, and
`garmin_coach_loop` does not know the file exists.

A turn takes at most three rounds, and **the third may not call a tool**: it is sent with
`tool_choice: "none"` so it has to answer from what the first two read. Production on
2026-09-18 is why -- a second turn asked for a preview three times over, ran out of rounds,
and the service supplied its own fallback sentence. Today a missing answer returns
`model_no_answer` and refunds the turn.

Requests carry `reasoning: {"effort": "medium"}` and `max_output_tokens: 8000`, which bounds
reasoning and visible output together rather than just the answer. `max` was tried against
the deployed service and timed out: it opens with three evidence reads, and the rounds that
carry those results back exceed the 60-second provider timeout.

`store` is false on every call, so nothing is retained at the provider. That makes the
conversation stateless, which is exactly why the next round has to carry the previous one:
each response's output items are echoed back verbatim and in order, including the
`reasoning` item and its `encrypted_content`. Drop that item and every round after a tool
call starts over from the words alone.

The credential is read from the server's `OPENAI_API_KEY` and goes nowhere else — not into
a log, not into an error body, not into any response. Without it the service **refuses to
start**, and a request to a deployment that somehow has none is answered `503
demo_model_unconfigured` rather than served from a substitute.

## What it logs

Method, path, status, error code, a session **fingerprint** (a hash prefix, never the id
itself), the turn number, which acts were asked for, how long it took, how long the reply
was, and token usage for successful turns: `input_tokens`, `cached_tokens`, `output_tokens`,
`reasoning_tokens`, summed across all of the turn's model calls. A count missing from any
round leaves that entire count absent rather than reporting a partial total. Reported zero
is preserved; invalid counts are treated as missing. These are token counts, not a price or
a measurement of reasoning latency. Never the visitor's message, never the athlete payload,
never a header, never a credential.

`cached_tokens` is the one worth watching. Every request re-sends the same 43 KB of
instructions, so a cache that is not being hit is the demo paying full price for identical
bytes on every round of every turn.

## Configuration

`OPENAI_API_KEY` is the only required variable. Everything else has a default that is safe
for an anonymous public endpoint, and none of them can be changed by a request.

| | default | |
| --- | --- | --- |
| `PORT` | — | Railway injects it and routes to it. Read **first**; a service that binds its own number instead fails the health check while running perfectly. |
| `COACH_DEMO_PORT` | `8433` | only consulted when `PORT` is unset |
| `COACH_DEMO_ALLOWED_ORIGINS` | — | comma-separated preview origins, **added to** `https://paceandstaystrong.com`, which is compiled in. https only, apart from a loopback origin. No wildcard, in any position. |
| `COACH_DEMO_SESSION_TTL_SECONDS` | `3600` | idle time between turns, not the length of a conversation |
| `COACH_DEMO_MAX_SESSIONS` | `500` | |
| `COACH_DEMO_MAX_TURNS` | `12` | per session |
| `COACH_DEMO_MAX_MESSAGE_CHARS` | `1200` | |
| `COACH_DEMO_MAX_BODY_BYTES` | `8192` | |
| `COACH_DEMO_RATE_PER_MINUTE` | `12` | per client |
| `COACH_DEMO_GLOBAL_RATE_PER_MINUTE` | `120` | the ceiling a rotated address cannot pass |
| `COACH_DEMO_CLIENT_IP_SOURCE` | `forwarded` | `forwarded` reads the left-most `X-Forwarded-For`, which is only trustworthy behind a proxy that overwrites it. Set `peer` when nothing fronts the service. |
| `COACH_DEMO_MODEL_TIMEOUT_SECONDS` | `60` | |

## Deploying it

The full runbook, including the steps only the owner can click, is
[`docs/ops/deploy-demo-service.md`](../../docs/ops/deploy-demo-service.md). In short: a
second Railway service in the same project, pointed at this repository, with
`railway.demo.toml` as its config-as-code path, `OPENAI_API_KEY` as its one required
variable, no volume and no Intervals OAuth secrets.

The production MCP service keeps its own `railway.toml`, `Dockerfile` and volume, and none
of them are touched by any of this.

Locally:

```bash
OPENAI_API_KEY=... python3 -m entrypoints.demo
```

## Proving it works, once there is a credential

```bash
OPENAI_API_KEY=... python3 -m entrypoints.demo.acceptance
```

One command. It runs the three committed turns below in three separate conversations, and
then the committed three-turn conversation in one, against the real model. For each turn it
reports whether it answered, the latency, how many model rounds it used, which demo acts
ran, whether the reply claimed a write or named a score this product does not have, and
whether it said it had lost the conversation. Transcripts are written out beside a JSON
report.

`--base-url https://demo-api.paceandstaystrong.com` runs the same turns over HTTP against
the deployed service. Add `--stream` to check the SSE transport and its allowed site origin:

```bash
python3 -m entrypoints.demo.acceptance --base-url https://demo-api.paceandstaystrong.com --stream
```

Each streamed turn reports `delta_count`, `first_text_ms`, `done_ms` and
`first_text_to_done_ms`. A zero delta count means the answer completed without proving
incremental output. Read the actual timings: fake-model tests and a completed SSE response
do not establish that this pinned model emits useful deltas on the deployed service.

It grades nothing. Two of its checks are real refusals; the rest is a prompt to read the
transcript. No test in this repository judges a coaching answer, and this command does not
become the first one that does.

## The turns it is built for

```
I only have three 45-minute sessions next week. I want a faster 10K without losing strength. What are my realistic options?
```

Two or three materially different allocations — running-biased, balanced,
strength-preserving — and for each one what it **preserves**, what it **sacrifices**, the
**evidence** in this athlete's own record that makes it valid, and what stays **uncertain**.
No running score, strength score, recovery score or trade-off curve: those quantities are
not defined, and inventing one would be manufacturing precision the evidence does not
carry (issue #472).

```
What changed across the comparable quality runs, and what is still unproven?
```

The comparable execution trend and the cycle's declared outcome measurement are two
different claims and are answered separately. The three threshold sessions are the same
prescription repeated, so their paces compare; the declared 10K measurement has not been
run, so nothing yet reads the adaptation against its reference. And two of those three
sessions carry no per-segment heart rate, so what the repetitions cost stays unknown rather
than assumed unchanged.

```
Thursday is no longer available. What would you preserve and what would you give up?
```

Revises this conversation's own exploration. No other session sees it, and the fixture
underneath every session is unchanged.

All three are committed in [`fixtures/acceptance-prompts.json`](fixtures/acceptance-prompts.json)
so this page, the tests and whoever runs the demo read one copy.

## Tests

```bash
python3 -m unittest tests.test_demo_fixture tests.test_demo_boundary tests.test_demo_service tests.test_demo_streaming
```

They cover the missing credential, the three acceptance turns, three turns of one
conversation carrying the earlier ones into the model's input, session isolation, TTL
expiry, the turn and input limits, both rate limits, the forbidden write path, the fixture
carrying no real identity, and the log carrying no secret. Nothing in them reaches a
network. The production MCP suite is untouched and still runs as it did.
