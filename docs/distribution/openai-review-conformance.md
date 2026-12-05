# OpenAI review conformance

What OpenAI's plugin platform requires of a submission, quoted from its own pages in one place, so a
review round checks a fixed list instead of a reviewer re-reading `developers.openai.com` from memory.
Not the operator checklist — the field values and the paste-this-here steps stay in
[`openai-plugin.md`](openai-plugin.md); this file states only the requirement and whether this
repository already holds it. Original read 2026-08-20; snapshot and annotation rules refreshed 2026-09-07; every path cited below is on `developers.openai.com`
unless another host is named.

## Tool responses and data minimization

"Remove unnecessary personal data, auth secrets, debug payloads, internal identifiers, and undisclosed
user-related fields from tool responses" (`/plugins/deploy/submission`). More specifically: "Do not
include diagnostic, telemetry, or internal identifiers—such as session IDs, trace IDs, request IDs,
timestamps, or logging metadata—unless they are strictly required to fulfill the user's query"
(`/apps-sdk/app-submission-guidelines`).

**Where this repo holds it:** `FORBIDDEN_KEYS` in `tests/test_mcp_output_contract.py` scans every
workflow tool result for the store's audit material (receipt ids, content-hash record ids, provider
event ids) and fails on a leak. `test_no_documented_step_takes_a_caller_supplied_owner_id` in
`tests/test_distribution_surface.py` checks every tool's input schema for an `owner` or `athlete_id` field.

## Tool annotations, as OpenAI defines them

The current [review requirements](https://developers.openai.com/plugins/deploy/app-review)
explicitly count logging as a state change. `readOnlyHint` is true only for an operation
with no state changes; `destructiveHint` is "`true` when a
tool can cause irreversible or difficult to reverse outcomes"; `openWorldHint` is "`true` when a tool
can affect public or external systems" (`/plugins/build/mcp-server`).

That last one is not the MCP specification's own definition. MCP 2025-06-18's schema, of
`openWorldHint`: If true, this tool may interact with an "open world" of external entities. If false,
the tool's domain of interaction is closed. For example, the world of a web search tool is open,
whereas that of a memory tool is not (`modelcontextprotocol.io/specification/2025-06-18/schema`). Read
literally, that would flag a plain read against an external system as open-world too; OpenAI's
definition above is write-scoped — it asks only whether a call can leave the provider account changed.

**Where this repo holds it:** the comment above `EXPECTED_HINTS` in `tests/test_mcp_gateway.py`, and
the `_hints()` docstring in `garmin_coach_loop/mcp_transport.py`, quote both definitions and say which
one wins — every provider-read tool uses `openWorldHint: false`; calendar-writing apply tools use `true`. `McpToolAnnotationTests`, same file, calls every tool for real and checks the claim
against behavior. `docs/distribution/README.md`, "The tool catalogue and its annotations," is the
human-readable table, asserted row-for-row by `tests/test_distribution_surface.py`.

**What "no state changes" was taken to mean, and what it cost to mean it.** 1.4.2 declared every tool
of the day `readOnlyHint: false`, because every dispatched call incremented an operator's per-account
usage and outcome counters and the rule above counts a log write as a state change. The result was a
catalogue with no read-only group at all: on a live Claude connector every tool, a preview included,
sat under "Write/delete tools — needs approval", and the measured start → preview → apply cycle went
from two approvals to three. 1.4.3 removed the counters instead of arguing for an exception
(issue #408). The six reads and previews of the current 22 now claim `readOnlyHint: true`, and the claim is held to
byte equality: `McpToolAnnotationTests` calls each one and compares the owner directory and the
identity registry before and after, on the answered call, the refused one, and a retry loop.

Two things those calls still do, stated rather than hidden behind the hint:

- **A process log line, and on the full product a 90-day record kept by the transport.** Every
  authenticated MCP request emits one `mcp_authentication` security event to the same stream the rest
  of the process logs to. It carries no owner-scoped row, no athlete data and no request content —
  `security_log.py` fixes its six fields in advance — and it is not stored in any database this
  product owns. The full product's transport additionally keeps one operational row per tool call for
  90 days in `request-events.db` (`request_events.py`, issue #556): time, the account's keyed log
  handle, tool, outcome code, the field path a request or plan validation refusal named, a client class
  (`unverified` or null), protocol revision, Intervals call count and duration. It holds no argument,
  result, conversation, plan or health content, and it is written by the transport after the response
  has gone out, not by a tool: no tool writes it, nothing a tool reads reads it, and the identity
  registry and the owner store stay byte-identical across a read (`McpToolAnnotationTests`). The
  Plugin entry (`chatgpt-app-submission.training.json`) keeps none and never opens the file. A server
  that could not write a log line could not be operated; that is the reading this repository works to,
  and it is the one place where its answer is a judgment rather than a measurement.
- **A provider read.** `inspectIntervalsPermissions`, `prepareCoachDecision` and
  `prepareWorkoutDelivery` issue GET requests to intervals.icu, which leave the athlete's account
  unchanged but do cost a round trip against their provider rate limit.
- **A preview held in memory.** The two prepare tools keep what they just built in the process, per
  owner and per kind — the context or delivery set for an hour — so the confirmation that follows
  can be matched to exactly what was shown. Four per kind per owner: a fifth preview inside that
  window displaces the first, and confirming the displaced one is refused as `proposal_expired`
  rather than applied. It reaches no disk, no export and no log, and a restart forgets it. A
  deletion preview was a third such hold until 1.4.5 and is gone with the tools that produced it.

None of those is an owner-scoped write, and no queue, deferred flush or replacement telemetry was added
anywhere: `tests/test_identity.py::UsageHistoryTests` fails if the string `INSERT INTO activity_days`
or `INSERT INTO call_outcomes` reappears anywhere in the package.

## Schemas and the Scan Tools snapshot

Every tool needs "an explicit input schema" and "an output schema when the tool returns structured
data" (`/plugins/build/mcp-server`). A scan is a snapshot, not a live link: "Skills imported from MCP
are submission-time snapshots... After changing a skill, run **Scan Tools** again... and submit a new
plugin version" (same page); a stale scan blocks submission outright — `scan_required`: "MCP tools
must have a successful, current scan of the production MCP server" (`/plugins/deploy/submission-errors`).

**Where this repo holds it:** `input_schema` and `output_schema` are non-optional fields of the `Tool`
dataclass (`garmin_coach_loop/mcp_transport.py`); `tests/test_mcp_output_contract.py` asserts every
result's `structuredContent` conforms to the declared `outputSchema`. The skill-scan snapshot rule is
**not held anywhere** — skills are out of scope for the first submission (`openai-plugin.md`, "Shape").
Scan-matches-production is held: `tool_catalogue_sha256()` is bound into `release_id`
(`garmin_coach_loop/release_identity.py`, `gateway.py`) and rechecked at every `/readyz`.

## Server instructions

"Keep the most important details in the first 512 characters" of the server's `instructions` field
(`/plugins/build/mcp-server`) — a host may truncate or summarize the rest.

**Where this repo holds it:** the served instructions are `garmin_coach_loop/orchestration.md`
(~7.6 KB); `tests/test_mcp_gateway.py` pins content equality and that coaching prose stays out, and
`tests/test_orchestration_prompt.py` now asserts that the opening 512 characters carry the write
boundary -- that a change to the plan or the calendar takes a preview and one explicit confirmation,
and that nothing is saved or delivered until the apply succeeds. That is the sentence whose loss to
truncation costs the athlete something; losing which call to read with only costs answer quality.

**The 512 characters hold one thing, and this is what they hold instead of.** The symptom line --
pain, illness, chest pain, dizziness, or unusual symptoms need a lower-risk human decision -- sits at
byte 992 and does not fit beside the write boundary. It was ranked below it deliberately: a model
that skips the confirmation writes to somebody's calendar without asking, while medical caution is
behaviour a competent model already has, is separately enforced by the deterministic `red_flags`
path, and is carried in every athlete's own `cycle.stop_conditions`. It is a ranking, not a
redundancy -- worth re-reading if a reviewer's feedback turns on where the safety language sits.

## Listing URLs and the privacy policy

"Plugin submissions must include a clear, published privacy policy explaining, at minimum, the
categories of personal data collected, the purposes of use, the categories of recipients, data
retention timelines, and any controls offered to your users" (`/apps-sdk/app-submission-guidelines`).
The four listing URLs "must use HTTPS and be at most 1,024 characters" (`/plugins/deploy/submission-errors`).

**Where this repo holds it:** `docs/distribution/README.md`, "Policy and contact URLs" — the four URLs
with a live-as-of date. Liveness is a manual step, not a test: `openai-plugin.md` operator checklist
step 1 is a `curl` probe run by hand; no CI job re-checks that these URLs still answer `200`.

## Auth requirements

The MCP authorization spec, as the auth page lists it: "Host protected resource metadata on your MCP
server," "Publish OAuth metadata from your authorization server," "Echo the `resource` parameter
throughout the OAuth flow," "Choose how the OpenAI host identifies or registers its OAuth client:
CIMD, DCR, or a predefined OAuth client," and "Publish the token endpoint authentication methods your
authorization server accepts" (`/plugins/build/auth`). For workspace domain restrictions specifically,
the same page adds:
"Advertise and enable the `openid` and `email` scopes" and "Advertise a UserInfo Endpoint that returns
the user's `email` claim and `email_verified: true`."

**Where this repo holds it:** `docs/distribution/README.md`, "Authorization" — OAuth 2.1, PKCE `S256`,
DCR at `/oauth/register`, no CIMD, no refresh tokens, verified live against production.
`McpDiscoveryTests` in `tests/test_mcp_gateway.py` asserts both discovery documents field by field.
Workspace-domain restriction is a **declared non-conformance**: `openai-plugin.md`, "Auth, as the
portal asks it," states there is no UserInfo endpoint and no `openid`/`email` scope, because this
authorization server issues no identity claims of its own. It reads the connected athlete's
Intervals profile on demand, to name the account a tool result is about, and stores no address —
which is a provider read, not a claim a workspace could restrict a domain against.

## Demo, test cases, and the reviewer account

A directory submission needs "exactly five positive test cases, three negative test cases, and
release notes," "a demo-recording URL that shows the main use cases and tools across supported
platforms," and "reviewer-ready demo credentials when the server uses OAuth"
(`/plugins/deploy/submission-errors`). Credentials must "complete each test without MFA, SMS, email
confirmation, or private-network access" (`/plugins/deploy/submission`).

**Where this repo holds it:** `docs/distribution/README.md`, "The reviewer's path" and "What a
reviewer test account requires" — no MFA/SMS/email step, populated history, threshold heart rate set,
disposable state prepared for each test. `chatgpt-app-submission.json` carries the current
five positive and three negative cases, including separate confirmation turns and expected
read-back; the older README sequence remains a standalone-delivery smoke test. The existing draft demo is `https://youtu.be/_OJKGEQnGoA` (portal verified
2026-09-07). It is historical evidence, not proof of 1.4 client behavior; rerun the
changed flows on the actual supported clients before submission.

## Re-scan and resubmission

`scan_required`: "MCP tools must have a successful, current scan of the production MCP server"
(`/plugins/deploy/submission-errors`). "Plugins with MCP publish reviewed metadata and skill
snapshots. To change a snapshot, scan the MCP server, submit a new version for review, and publish the
approved version" (`/plugins/deploy/submission`).

**Where this repo holds it:** `tool_catalogue_sha256`, `skill_sha256`, and `instructions_sha256` are
bound into `release_id` (`garmin_coach_loop/release_identity.py`, `gateway.py`) and recomputed at
every `/readyz` — a changed tool title or a flipped hint moves `release_id`, and a stale deployment
reports `blocked`. Operator steps 3 (roll production to `main` before scanning) and 10 (re-scan, never
a portal-only edit) in `openai-plugin.md` are the procedural half.

## Which changes move the snapshot, and which do not

The rule above — re-scan, resubmit, republish — is expensive enough that the useful question
is not "what does it say" but "does this particular change trigger it". Answering that from
memory each time is how a listing quietly stops describing the server, so it is answered here
once, derived from what the identity hashes actually bind rather than from judgement.

`release_id` binds `git_commit`, `instructions_sha256`, `tool_catalogue_sha256`,
`skill_sha256`, `gateway_artifact_sha256` and the gateway domain. `configuration_binding`
binds the resolved state root, the Intervals client id, the environment, the instance id and
the token key. Anything not in one of those two lists moves neither, and `/readyz` reports
both — so the check is mechanical.

The repository exposes that decision mechanically with:

```bash
python3 scripts/change_gates.py --base origin/main
```

For the tool catalogue that derivation is literal: the tool builds `tool_catalogue_sha256()`
at the base ref and at this checkout, prints both as `tool_catalogue_sha256_base` and
`tool_catalogue_sha256_head`, and calls the surface changed when they differ — reading the
changed lines of `mcp_transport.py` only as a fallback for a base it cannot build.

Do not turn a changed `release_id` alone into a Scan Tools run. The repository identity is
more sensitive than the current MCP-only OpenAI snapshot: a changed Skill or internal
gateway artifact moves it without moving the reviewed tool catalogue. Scan Tools and a new
plugin version remain conditional on `scan_tools: true` in the output.

| Change | Moves the tool catalogue | Moves `release_id` | Needs re-scan and a new plugin version | Needs every grant to reconnect |
| --- | --- | --- | --- | --- |
| A trusted client origin added or removed | no | no | no | no |
| Documentation, README, this dossier | no | no | no | no |
| The canonical Skill | no | yes | no, while the submission is MCP-only | no |
| Gateway code that touches no tool | no | yes | no | no |
| A tool's name, title, description, schema or annotation | **yes** | yes | **yes** | no |
| A tool added or removed | **yes** | yes | **yes** | no |
| MCP server `instructions` | no | yes | **yes**, explicitly imported by Scan Tools and part of reviewed metadata | no |
| The scopes requested upstream | no | yes | no | **yes** — [`../ops/scope-change-costs.md`](../ops/scope-change-costs.md) |
| The gateway domain | no | yes | **yes**, and domain verification again | yes |
| Listing metadata: name, description, URLs, logo | no | no | a new version, but no re-scan | no |

Three of these are worth stating in words rather than leaving in a cell:

- **Server instructions are reviewed metadata.** The current app-review page
  explicitly includes them in the scan. A changed tool contract or instructions requires
  deploy, scan and submission. An initialized client receiving live bytes is not proof
  that its reviewed snapshot or model-visible instructions were refreshed.

- **A moved `release_id` is not by itself a resubmission.** It is this repository's own
  detector, and it is deliberately more sensitive than the platform's: it moves for a
  changed Skill or a rebuilt artifact, neither of which the platform snapshotted. Reading a
  moved `release_id` as "we must resubmit" would resubmit for nothing, and often.
- **Annotations follow the writes, and 1.4.3 removed the writes.** 1.4.2's
  all-`false` catalogue followed from per-account usage and outcome counters on every
  authenticated call; nothing has written those since 1.4.3 (issue #408), and the seven
  reads and previews claim `readOnlyHint: true` on that basis. The old
  athlete-state-only reading of read-only is still superseded by the explicit current
  review wording — what changed is the behaviour, not the interpretation. Business-state
  purity tests remain separate from annotation truth; a preview still commits no plan and
  writes no workout.
- **What is left is this repository's reading, not a granted exemption.** The process log
  line, the full product's 90-day transport record and the in-memory preview retention described above are stated so a reviewer can
  weigh them. No platform has been asked about them and none has answered: nothing here
  records an exemption from the hint rules, and a rejection citing either would be a new
  fact, not a contradiction of a receipt.
- **The row that actually costs money is the tool row.** Everything a directory listing
  promises about behaviour is in the tool catalogue, so any change there makes the published
  snapshot wrong until a new version is approved. A change made for one directory's sake --
  an extra tool, a reworded description -- pays that cost on every directory at once.

## When this file goes stale

One read-date covers every quote above; they were all read in a single pass. The trigger to redo that
pass is a submission rejection citing a requirement not listed here, or a platform-doc change noticed
in passing — re-read the five pages, not memory, and update the quotes and the date together. The
how-to steps stay in [`openai-plugin.md`](openai-plugin.md); this file never grows a step, only a requirement.
