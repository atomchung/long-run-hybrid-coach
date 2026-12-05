# Public submission dossier

Everything a directory asks for that the product does not answer by itself: listing
metadata, policy URLs, the OAuth facts a reviewer checks, what leaves the athlete's
account, and how somebody reviewing this can exercise it without a watch. One file per
platform, each of them reading the shared facts from here rather than restating them:

| Platform | Status | File |
| --- | --- | --- |
| Official MCP registry | **live** — published by CI 2026-08-20 and active; the standing job is reading it back, not publishing | [`mcp-registry.md`](mcp-registry.md) |
| Smithery | **live** — published 2026-08-21, and the whole flow verified against production | [`smithery.md`](smithery.md) |
| Glama | **live** — indexed automatically; admitted and claimed 2026-08-21, whole chain verified. Its two status gates are unreachable by a hosted server, and that is settled rather than open | [`glama.md`](glama.md) |
| OpenAI plugin directory (ChatGPT and Codex) | submission material, ready to fill in | [`openai-plugin.md`](openai-plugin.md) |
| Claude | **no directory submission** — the custom-connector path is the entry, and it works today | [`claude-connector.md`](claude-connector.md) |
| OpenClaw / ClawHub | **published 2026-08-21**, scan clean; a first real OpenClaw connection still outstanding | [`openclaw-clawhub.md`](openclaw-clawhub.md) |
| Hermes Agent catalog | manifest written; a first real connection and a pull request outstanding | [`hermes-agent.md`](hermes-agent.md) |

This is submission material, not product material. Nothing here is coaching judgment, and
nothing here is a second description of what the coach does — [`../../README.md`](../../README.md)
owns that, [`../../entrypoints/mcp/README.md`](../../entrypoints/mcp/README.md) owns the
protocol, and the canonical Skill owns the coaching.

---

## Who is publishing, and what it is called

Both are settled, and neither is a drafting decision to make on a form:

- **Publisher: a personal open-source project, maintained by an independent developer in
  Taiwan.** Not a company. Never enter a corporate entity, a team, a customer count or a
  business address on any of these forms — every one of those would be a false statement to
  a reviewer, and a listing that claims a company it does not have is a rejection.
- **Public brand: Pace & Stay Strong.** It is the umbrella the website and the domain use,
  and it is deliberately broader than the product.
- **Product name: Long Run Hybrid Coach.** That is the listing name. **The product name does
  not contain Garmin**, and must not: Garmin and Intervals.icu are integrations this product
  reads and writes through, not part of what it is called.

### The strings, and which field each is for

A platform form that asks for a name or a one-liner gets one of these, not a per-platform
rewrite. They come from two places, both already settled, and they are different fields
rather than competing versions of one:

| String | Length | What it is for |
| --- | --- | --- |
| `Long Run Hybrid Coach` | 21 | The listing name, everywhere |
| `Train for today. Stay capable for the long run.` | 46 | The brand tagline, already on the website |
| `Adaptive running and strength coaching for the long run.` | 55 | The public one-liner |
| `Adaptive run and strength plan` | 30 | What the skill package declares to a plugin host, and the listing subtitle |

Two of them are declared in the packaging file this repository already had,
[`agents/openai.yaml`](../../.agents/skills/garmin-coach-loop/agents/openai.yaml), and are
read from there rather than copied into a form by hand:

- `display_name` — `Long Run Hybrid Coach`, 21 characters.
- `short_description` — `Adaptive run and strength plan`, 30 characters.
- `default_prompt` — the starter prompt, served verbatim from the same file.

The tagline and the one-liner are public brand copy, settled and held outside this
repository with the rest of the brand decisions.

**The short description is the subtitle a plugin listing asks for**, and it sits at exactly
the 30 characters that field caps at. It was coined for that cap on 2026-08-18, replacing a
45-character line that did not fit — and it replaced it in the packaging file rather than
becoming a platform-specific variant beside it, because a second short description is the
drift this packaging exists to prevent. Anything longer belongs in the long description.

### Long description

The long-description field, capped at 4,000 characters. One text, reused wherever a
listing or a plugin package needs it — and held to that by
`tests/test_distribution_surface.py`, after a release where this blockquote, the
submission packet and the Codex plugin manifest said three different things about
deleting an account:

> Long Run Hybrid Coach helps you maintain one current 28-day running-and-strength direction and an executable week. It connects to Intervals.icu, compares planned sessions with completed activities, and supports training conversations from available evidence. Missing or stale readings stay unknown.
>
> Review progress, set goals and availability, revise the week or cycle together, record strength work or unrecorded activities, import supported training-history files, and confirm or deny a probable activity match. Athlete-reported records stay distinct from provider evidence.
>
> The service processes activity dates, duration, distance, pace and heart rate; available device wellness summaries including sleep, HRV and resting heart rate; and training information you choose to provide. Optional records include strength sets and loads, body weight or body fat, preferences, how you feel, and device readings. Stated or imported daily sleep score, sleep duration, last night's HRV and resting heart rate can be stored for later conversations. The connected Intervals account's display name and email address are read on request to name the account before a calendar write, and are not stored. These data support sports training. The service provides no healthcare services, care access, provider matching, diagnosis, treatment, or medical-record management. Reported symptoms constrain training and require a lower-risk human decision.
>
> Plan changes and their exact calendar effects are previewed before one explicit confirmation. New workouts are included when you request delivery. Records you ask to save or correct are stored directly; fresh evidence may automatically reconcile verified completed sessions. Calendar changes affect only product-owned workouts. The preview may include filling a missing Run threshold pace required for export. Delivery is reported only as Intervals.icu acceptance after read-back; it does not prove watch receipt. Incomplete approved effects can be retried without a second confirmation of unchanged content.
>
> You can correct or retract supported records and export product-held data in the conversation. Deleting all account data is a written request instead of a tool call: the service replies with the support page at https://paceandstaystrong.com/support.html#data-by-email, which asks you to email ting@paceandstaystrong.com quoting your Intervals.icu athlete ID and, where you can provide one, a screenshot of your Intervals.icu settings page. Asking in the conversation submits nothing and deletes nothing; an operator completes the request manually, and that route does not depend on a client approving a tool call. That email thread is held in a mailbox rather than in the service and is deleted on request. Training state remains until deletion; the 28-day recovery view is not a retention limit. Connection-platform records, a note of which unverified sources you have been told about, and any tool-use and outcome rows earlier releases wrote, remain until account-data deletion. Retraction does not erase copies already included in stored decision history. The chosen AI interface processes the returned context under its own terms. Review the privacy policy before connecting or sharing records.

### Policy and contact URLs

These are the values a submission form gets. Every checklist here still opens by fetching
all four, because a reviewer who opens a dead policy URL is the likeliest way a submission
is refused, and a name that answers today can stop answering.

| Field | Canonical value | Live on 2026-08-18 |
| --- | --- | --- |
| Website | `https://paceandstaystrong.com/` | yes |
| Privacy policy | `https://paceandstaystrong.com/privacy.html` | yes |
| Terms | `https://paceandstaystrong.com/terms.html` | yes |
| Support | `https://paceandstaystrong.com/support.html` | yes |
| Documentation | `https://github.com/atomchung/long-run-hybrid-coach` | yes |
| MCP endpoint | `https://mcp.paceandstaystrong.com/mcp` | yes |

The old project URL still resolves and now redirects here, so a stale link a reviewer
follows lands in the right place rather than nowhere. Paste the apex form of every URL:
it is the canonical one, it shares a domain with the MCP endpoint, and the redirect is
not something to make a reviewer depend on.

The support page is a page rather than a bare mailbox on purpose. It puts export, deletion,
correction and revocation first, because the athlete performs all four themselves inside the
conversation. The page also names a direct address on the site's own domain —
`ting@paceandstaystrong.com` — beside the issue tracker. A form that asks for a support email gets that address; a form that asks
for a support URL gets the page, and that is the same answer whichever platform asks.

The site lives in a separate repository, `paceandstaystrong-site`, since commit 4386dc5;
this repository no longer holds the pages or the logo.

### Licence

MIT, with the copyright holder written as the project name — `Copyright (c) 2026 Long Run
Hybrid Coach` — rather than a person or a company. A listing links this repository, so the
licence is a submission fact rather than a formality; the code is MIT, and the name, the
logo and the website copy are not in its scope. The `LICENSE` file is in the repository
root as of 2026-08-18.

One directory overrides this for its own copy, and it is not negotiable there: everything
published to ClawHub is distributed under MIT-0, which drops MIT's attribution condition.
That applies to the copy on the registry, not to this repository, and it is settled — accepted
2026-08-20. Nothing in the repository changes for it: the licence file stays MIT, and a
licence line must *not* be added to the Skill, because the registry rejects per-skill terms
that conflict with its own.

### The scope cutover is code and deployment

The Intervals application-registration page has no scope field. Every entry uses the same
application, and the authorize query below is what requests its four permissions; this
upgrade needs neither a new registration nor a maintainer request. After deploying the
`SETTINGS:WRITE` authorize set, reconnect both existing grants before submission: the
owner's claude.ai connection and reviewer account `i680460`. Intervals presents each
permission as an independent checkbox, so the reconnect must grant all four rather than
assuming the consent page selected them.

---

## What was observed on the live gateway

Read on 2026-08-18 against `https://mcp.paceandstaystrong.com`, with `curl` and no token.
Every discovery path here was found from the code's own route table
(`ROUTES` in [`../../garmin_coach_loop/gateway.py`](../../garmin_coach_loop/gateway.py)),
not guessed from convention.

**`POST /mcp` with no credential** — `401`, with the challenge that starts everything:

~~~text
www-authenticate: Bearer resource_metadata="https://mcp.paceandstaystrong.com/.well-known/oauth-protected-resource/mcp"
~~~

**`GET /.well-known/oauth-protected-resource`** — `200`:

~~~json
{
  "resource": "https://mcp.paceandstaystrong.com/mcp",
  "authorization_servers": ["https://mcp.paceandstaystrong.com"],
  "bearer_methods_supported": ["header"]
}
~~~

**`GET /.well-known/oauth-authorization-server`** — `200`:

~~~json
{
  "issuer": "https://mcp.paceandstaystrong.com",
  "authorization_endpoint": "https://mcp.paceandstaystrong.com/oauth/authorize",
  "token_endpoint": "https://mcp.paceandstaystrong.com/oauth/token",
  "registration_endpoint": "https://mcp.paceandstaystrong.com/oauth/register",
  "response_types_supported": ["code"],
  "grant_types_supported": ["authorization_code"],
  "code_challenge_methods_supported": ["S256"],
  "token_endpoint_auth_methods_supported": ["none"],
  "scopes_supported": ["ACTIVITY:READ", "WELLNESS:READ", "CALENDAR:WRITE", "SETTINGS:WRITE"]
}
~~~

**Three spellings answer, with the identical documents.** RFC 9728 and RFC 8414 define a
form with the resource's own path appended, and that is the one the challenge above names:
`/.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-authorization-server/mcp`.
The prefix alone answers too. So does a third spelling neither RFC defines --
`/mcp/.well-known/oauth-protected-resource` and `/mcp/.well-known/oauth-authorization-server`,
the well-known segment joined onto the end of the endpoint URL rather than inserted before
its path. That one is never advertised here and is served for one reason: production logged
a client probing it, receiving `404`, retrying, and giving up without trying either
conformant spelling. A client that finds none of them concludes there is no authorization
to discover, which is the opposite of true.

**`/.well-known/openid-configuration` is `404`, on purpose.** This is not an OpenID
provider. A plugin directory accepts either that document or the authorization-server
metadata above, and this deployment serves the latter.

**Two gaps this dossier closed in code**, both live since 1.4.7:

- `scopes_supported` was absent from the protected-resource document. It is the document
  the `401` challenge names, so a client that read only it could not say what it was about
  to ask Intervals for without fetching a second one. It now carries the same four names,
  from the same constant.
- `/.well-known/openai-apps-challenge` did not exist. A plugin directory verifies domain
  control by fetching an exact token from that path on the MCP host itself, and nothing but
  this service answers on that domain. It now serves the value of
  `GARMIN_COACH_LOOP_OPENAI_APPS_CHALLENGE` verbatim as `text/plain`, and `404`s like any
  unknown path while that variable is unset.

---

## Two facts that date this document

**Production is behind `main`.** Do not read a version number out of this paragraph —
read it from the server, which is the only thing that knows:

```bash
python3 scripts/release_bundle.py observe
```

Observed 2026-09-14T08:47:55Z: 1.4.7 at `74527b3f7c5d9fc6bc358a4907aefc34d5dd0a85`,
environment `production`, status `ok`. That commit serves the same **22** tools under the
same names as the table below, and reports the current release-identity shape —
`tool_catalogue_sha256` and `skill_sha256`, no `openapi_sha256` — so a promotion from here
stages the **seven** release variables
[`../ops/verify-production-status.md`](../ops/verify-production-status.md) lists.

What differs is narrower than a tool list: production's `tool_catalogue_sha256` is
`72af60b009c0932d…` against the candidate's `136e8d0cdb16f3f7ab…`, and the whole of that
move is the two tool *descriptions* PR #452 corrected. `instructions_sha256` and
`skill_sha256` are already the candidate's values.

That still matters for a submission more than it does day to day: a directory scans the
**production** server and reviews what it finds there, so a submission opened before the
roll would be reviewed against descriptions this dossier does not quote. **Roll production
to `main` before scanning tools or opening a submission**, and re-verify with
[`../ops/verify-production-status.md`](../ops/verify-production-status.md).

**The apex domain went live on 2026-08-18** and serves all four pages over HTTPS with
GitHub's certificate and HTTPS enforced; the cutover is recorded in
[`../ops/point-the-website-at-the-apex-domain.md`](../ops/point-the-website-at-the-apex-domain.md).
Two things there are still open and neither blocks a submission: the domain is not yet
claimed in GitHub's verified-domains list, and the certificate covers the apex but not
`www`, so use the apex form everywhere. `mcp.paceandstaystrong.com` was untouched
throughout and answers normally.

---

## Authorization

Discovered, never configured. The full mechanism is documented once, in
[`../../entrypoints/mcp/README.md`](../../entrypoints/mcp/README.md); this is the shape a
submission form asks for.

| Question a form asks | Answer |
| --- | --- |
| Authentication mode | OAuth 2.1, authorization code |
| PKCE | Required, `S256`; an authorize request without a challenge is refused |
| Dynamic client registration | Supported, `POST /oauth/register`; no client secret is ever issued |
| Client ID Metadata Documents | Not implemented — `/oauth/authorize` accepts only ids it sealed itself |
| Static client id held by the platform | Not needed; registration is open to any structurally valid callback |
| Refresh tokens | None, because the provider issues none. An expired connection surfaces as `401` plus the challenge, and a conforming client re-runs the flow |
| Token audience | The token names the deployment it was issued for and is useless against another |
| Transport | Streamable HTTP, `POST /mcp`. No SSE stream, no session id, nothing kept between requests |
| Who the athlete signs in as | Their Intervals.icu account. They never create an account with this product, and are never asked for an identifier of any kind |

**Open-by-default, deny-by-evidence (1.4.2, owner decision #403).** Every structurally
valid HTTPS callback, or the existing loopback exception, can register and proceed directly
to Intervals OAuth. No operator admission, Coach confirmation page, or browser cookie is
required. Verified/trusted origins are optional identity/telemetry metadata and never
change admission or user flow. `GARMIN_COACH_LOOP_BLOCKED_CLIENT_ORIGINS` refuses new
registrations and authorization by already-issued client IDs, including built-in origins.
URL canonicalization, exact redirect matching, PKCE, token audience binding, provider-token
encapsulation and owner isolation remain enforced. `/mcp` Origin validation is separate
and remains in place for DNS-rebinding protection.

**Accepted threat:** a malicious downstream client may hide its identity in its own UI
and induce an athlete to complete Intervals OAuth, obtaining a Coach bearer for that
athlete. PKCE does not prevent this: the initiating client holds the verifier. Registration
alone grants no authority; authorizing one's own account must not enable cross-owner access.
A malicious service can target multiple athletes, but each must individually authorize.

**What the athlete is told, since 1.4.3 (issue #409).** No extra page, button, tool call or
confirmation turn: those were ruled out again. What was restored is a sentence. When a
connection was authorized to an origin nobody has verified, the first `startCoachSession`
on it carries `client_disclosure` — the validated callback origin, and what the connection
can do given the Intervals scopes recorded for it at exchange — and the coach says it once
while answering the question that turn was about. A grant that excluded a consent box is
not described as holding it, and a connection whose scopes were never recorded is
described as unknown rather than assumed. A
verified platform carries no notice, a repeat turn carries no notice, and a client calling
itself Claude on an unverified host is disclosed like any other: the origin comes from the
authorization this gateway validated, never from a name the client chose.

This is transparency, not consent, and it does not meet the MCP proxy-consent control on
its own. A hostile client controls its own rendering and can drop the sentence; the athlete
is told after authorization rather than before it; and a client that never calls
`startCoachSession` is never in a position to say it. What it does answer is the ordinary
case the removed page used to: an athlete who connected from something unfamiliar can read
where their authorization went, on the same screen, without being asked to do anything.

### Scopes, and why each one

Four, requested together at Intervals.icu, and the list is not advisory — asking for a scope
Intervals does not grant costs the whole authorization rather than the one capability.

| Scope | Why the product cannot work without it |
| --- | --- |
| `ACTIVITY:READ` | The completed activities every reconciliation pairs against what was prescribed. Without it there is no evidence that anything was trained. |
| `WELLNESS:READ` | The wellness summaries the athlete's device already syncs, read as evidence when present and left unknown when not. |
| `CALENDAR:WRITE` | Both halves of delivery: reading the calendar to see what is already there and who owns it, and writing or removing the workouts this product owns. |
| `SETTINGS:WRITE` | Includes the reads that anchor pace and heart-rate targets to Run sport settings. Its write is narrow and confirmation-bound: when Intervals has no Run threshold pace, a pace-workout preview shows the value derived from the measured PlanState baseline, and apply writes then reads it back before publishing. An existing value is never replaced. |

The product narrows a scope request to exactly these four. A client may ask for fewer and
then discover the call it cannot make; it cannot put a wider grant in front of the athlete.

---

## Data flow

### What leaves the athlete's account

Reads, through the athlete's own authorization, from Intervals.icu only: `/activities`,
`/wellness`, `/events` (the calendar) and `/sport-settings`. Nothing else is read, and no
other provider is contacted.

### What the athlete's account receives

Calendar events on `/events`, and only ones this product created and owns. Every one is
previewed in full and confirmed explicitly before it is written, then read back. A
withdrawal removes the same product-owned event. When a pace target would otherwise be
stripped, the same preview may include filling a missing Run `threshold_pace`; apply writes
that one field and reads it back before publishing. Existing settings are never replaced,
and no activity or wellness record is written.

### What the product stores

Owner-scoped state, keyed by the provider identity resolved from the credential: the plan
and its whole version history, the decisions and approvals behind it, the delivery receipts
it can observe, and the evidence the athlete stated in conversation. The enumeration —
every shape, its lifetime, whether it is in an export, whether deletion removes it — is
[`../release-inventory.md`](../release-inventory.md). One thing is held in the gateway's
process memory before confirmation: what its own last few previews handed out — the
CoachContext `startCoachSession` returned, the change request a plan-change preview was
given, the delivery set a delivery preview prepared, each for up to 60 minutes, and the
signed proposal a deletion preview issued, which is named by its hash, never returned to
the client, and kept only for its own 15-minute lifetime — so that a client may name each
by id or hash on the confirming call instead of echoing it back. A restart
or an account deletion forgets this preview cache. After a plan is confirmed, its decision
history stores the approved context and, when included, the exact calendar intent so an
unfinished delivery can resume after a restart. Those persisted records are part of owner
export and account-data deletion; the temporary cache itself is not logged or exported.

### What it never stores

- **The Intervals access token.** It is used for the authorized request, never written to
  the state store or the logs. What is kept is a keyed one-way fingerprint that resolves a
  request to an owner and cannot be turned back into a token.
- **Raw provider payloads, GPS tracks, activity files.** Read to build one context, never
  written down.
- **Conversation content.** No chat history, no transcript, no memory of a turn.
- **Anything about a person the athlete did not connect.** There is no field, anywhere in
  the tool surface, that accepts an account identifier — a test holds that property against
  the schemas themselves.

### AI processing

The product runs no model and holds no AI provider key. Whichever assistant the athlete
connected does the reasoning, under that vendor's own terms. That boundary is a repository
invariant, not a deployment choice: see [`../../AGENTS.md`](../../AGENTS.md).

---

## The tool catalogue and its annotations

24 MCP tools. A plugin submission requires a human-readable title, accurate behavioural
hints, and a justification for each hint. This is that table.

Every name, title and hint below is asserted against the running catalogue by
`tests/test_distribution_surface.py` — a tool added, renamed or re-annotated without this
table moving fails the build rather than misleading a reviewer.

**Destructive is used in the specification's sense, not the everyday one.** The schema's
words are: "If true, the tool may perform destructive updates to its environment. If
false, the tool performs only additive updates." So the question each row answers is not
"does this delete something" but "can this leave a value the athlete already stated
unreachable" — and a same-day correction that overwrites the previous report answers yes,
even though nothing is deleted and the athlete asked for it. The athlete's own statements
live in a single file outside the append-only commit chain that plan versions use, so a
displaced record has nowhere to be read back from. `no` is therefore the strong claim in
that column, and `tests/test_mcp_gateway.py::McpToolAnnotationTests` calls every tool
marked `yes` for real and asserts the displaced value is gone, with `importAthleteHistory`
as the inverse control.

The same fields are load-bearing at the other end too. Since #174, a release identity binds
`tool_catalogue_sha256`, rebuilt at every `/readyz` from the catalogue `tools/list` actually
serves — names, titles, descriptions, input schemas and every annotation. So a changed title
or a flipped `readOnlyHint` moves `release_id`, and a deployment carrying the old release
variables reports `blocked` until they are restaged. A directory reviewing a scanned
catalogue and an operator verifying a deploy are, for once, checking the same bytes.

| Tool | Title | Read-only | Destructive | Open-world | Why those values |
| --- | --- | --- | --- | --- | --- |
| `startCoachSession` | Read the plan and reconcile completed work | no | yes | no | Reconciles verified actuals and can correct stored athlete-reported recovery values by date. Corrections overwrite those values; Intervals is only read. |
| `confirmActivityMatch` | Resolve one probable activity match | no | no | no | Records a currently ambiguous identity-backed pair as confirmed or denied. Confirmation reconciles the existing actual; denial suppresses that proposed pair and preserves provider evidence. Append-only decision evidence, with idempotent replay. |
| `confirmSessionNotTrained` | Record a past session as not trained | no | no | no | Stores one athlete statement that an already-elapsed planned session was not trained, beside plan and provider evidence that is not changed. Idempotent on the session; `retractAthleteRecord` removes it. Never derived from an absence of provider data. |
| `readCoachEvidence` | Read more of this session's evidence | yes | no | no | Returns evidence groups `startCoachSession` already assembled, out of the snapshot it held. No provider request, no reconciliation, and the plan store is never opened. |
| `getCoachState` | Read the plan and optional current training evidence | yes | no | no | Reads the stored summary by default. With `read`, fetches fresh training evidence without writing to the plan or provider. |
| `inspectIntervalsPermissions` | Check the Intervals connection | yes | no | no | Asks the provider what this credential can do, and which account it belongs to — the account label is read live and kept nowhere. Three GET requests; changes nothing on either side. |
| `recordAthleteProfile` | Record where the athlete is and which language they read | no | yes | no | Each field is latest-wins, so a second timezone overwrites the first and the first is not kept. Never reaches Intervals. |
| `recordAthleteAvailability` | Record the athlete's training days, weekly time and sports | no | yes | no | Each of the three habit slots — the days, a weekly time range, the sports — is latest-wins, so restating or clearing one displaces the value it replaced; a slot not sent is left as it was, and a statement about one week is layered on the earlier ones. Idempotent on both halves for all that: a slot identical to the one on record, value and basis, or the statement standing for that one week, is recognised rather than re-stamped or layered again. |
| `recordLongTermGoal` | Record what the athlete is training for beyond this cycle | no | yes | no | One standing statement per metric; restating replaces the target on record and the previous target is gone. Not a calendar row. |
| `recordTrainingPreference` | Record a training note | no | yes | no | As above, keyed on the topic: restating a topic replaces the note and its review day, and keeps its start day unless a new one is given. |
| `recordStrengthExecution` | Record what the athlete lifted | no | yes | no | One report per movement per day: correcting 65 kg to 70 kg overwrites the 65, which is a destructive update even though nothing was deleted and the athlete asked for it. |
| `recordBodyMeasurement` | Record what the athlete weighed | no | yes | no | One record per day, so a restatement overwrites that day's figure. |
| `recordActivitySummary` | Record a session no device recorded | no | yes | no | One summary per sport per day, so a second statement about the same day replaces the first. Athlete-reported, never treated as a provider actual, and never sent anywhere. |
| `recordSubjectiveState` | Record how the athlete says they feel | no | yes | no | One note per day, so restating displaces that day's note. Nothing is scored, no rule fires on it, and symptoms are not this tool — those are `startCoachSession`'s red flags, which limit the day deterministically. |
| `importAthleteHistory` | Import training history from a file the athlete uploaded | no | no | no | The only writer of this evidence that is genuinely additive: a session already on record is left standing and a day the athlete already stated is skipped rather than overwritten. The payload's digest recognises a re-send, so a duplicate upload writes nothing. |
| `retractAthleteRecord` | Take back an athlete-reported record | no | yes | no | Removes a stored record outright. Unlike the tools above it leaves nothing behind by design rather than as a side effect. Converges on a repeat. |
| `confirmPrescribedStrength` | Record a prescribed strength session as done | no | yes | no | Writes through the same one-report-per-movement-per-day path as `recordStrengthExecution`, so confirming a session the athlete had already reported set by set overwrites what they said with what the plan prescribed. |
| `prepareCoachDecision` | Preview a plan change | yes | no | no | Previews the coach's assessment, any plan change, and its exact calendar effects. The proposal writes nothing. |
| `applyCoachDecision` | Save the coaching decision and any approved calendar effects | no | yes | yes | Stores assessments in the decision history. Applies confirmed prescription changes and their exact approved future calendar effects. Assessment-only decisions leave the prescription and calendar unchanged. |
| `prepareWorkoutDelivery` | Preview the workouts that would reach the calendar | yes | no | no | Reads the provider prerequisites needed for an exact preview, including a missing Run threshold pace correction. Writes nothing on either side — the write it previews belongs to the apply below, an open-world apply tool. |
| `applyWorkoutDelivery` | Apply the confirmed delivery or withdrawal to Intervals | no | yes | yes | Applies a separately prepared calendar set: it can fill the one confirmed missing threshold pace, replace a session already on the calendar, or remove a superseded one. Idempotent — retrying the identical set is the documented way a partial delivery converges. |
| `clearDeliveryAttempt` | Abandon an unfinished delivery record | no | yes | no | Abandons a reservation whose outcome is unknown, which is a decision that cannot be taken back. Touches no provider. |
| `exportOwnerData` | Give the athlete a copy of their own data | yes | no | no | Reads and returns; changes nothing. Its description also carries the support URL a whole-account deletion is requested at, because a tool description is a channel every client delivers and served instructions are not. |
| `connectWatch` | Connect the athlete's watch | no | yes | no | Binds the code the Coach watch data field shows to this account, or, called with no code, issues one for the field's settings in the Connect IQ app, in this service's own registry, with the account's email stored only masked. The watch that redeems it replaces any watch this account paired before, which then stops sending. Repeating the same code is the same pairing, and asking again before a watch redeems the issued code answers the same code. Never reaches Intervals. The Plugin's non-destructive tool issues phone codes with a P- prefix and takes no arguments. The current device stays paired until redemption. Only the full Coach accepts watch-displayed codes. |

There is no deletion tool. The pair that erased an account left the catalogue in 1.4.5:
a client could refuse the confirming call at its own approval layer with nothing about
that reaching the service, so an athlete was shown a preview and kept their data (issue
#417). A whole-account erasure is a written request now, answered by an operator running
`privacy-request-delete`. The two retired names are still answered on `tools/call` — as a
refusal naming the support page, so a client holding the old catalogue cannot narrate an
erasure that did not happen — and they are in no `tools/list`.

The split is 6 read-only and 18 write; the longest name is 27 characters, against the
64-character cap. For one release it read 0 and 24: every dispatched call recorded
per-account usage and outcome counters, and a review rule that counts a log line as a
state change counts those. The counters were removed in 1.4.3 rather than argued with
(issue #408), and the six claims are checked against behaviour: `McpToolAnnotationTests`
calls each of them for real and compares the owner directory *and* the identity registry
byte for byte, on the answered call, on the refused one, and across a retry loop.

Plan changes and calendar effects have exact preview/apply boundaries.
Athlete-requested evidence records and corrections apply directly. Tool annotations
reflect each operation's actual overwrite, deletion and external-write behavior. There
is no arbitrary endpoint or request-body tool.

---

## Brand assets

The asset already exists, in three places that are not equal. **Nothing here is a new
asset, and a submission never creates one.**

- **The masters** live in the venture workspace, a local-only folder that holds the brand
  decisions, the platform application records and the artwork they were exported from. It is
  not this repository and not a public one. `long-run-hybrid-coach-logo-transparent.png` is
  the production export, `long-run-hybrid-coach-logo.png` the owner-selected base, and
  `long-run-hybrid-coach-icon-banana-only.png` the icon-only variant. All three are
  1254 × 1254 PNG.
- **The published copy** is in the website repository, `paceandstaystrong-site`, at
  `assets/long-run-hybrid-coach-logo.png`. It is the transparent production export under the
  base file's name.
- **The upload** a portal receives is a download of that published copy.

The recorded rule is one-directional: **change the master first, then sync the published
copy.** Editing the website's copy alone produces two logos that quietly disagree, and the
one a directory then shows is whichever was uploaded that day.

What a platform gets, and how it measures up:

| Fact | Value |
| --- | --- |
| Public URL | `https://paceandstaystrong.com/assets/long-run-hybrid-coach-logo.png` |
| Format | PNG, 8-bit RGBA |
| Dimensions | 1254 × 1254, square |
| Size | 1,044,912 bytes (0.996 MiB) |

Checked against the strictest published specification: square, at least 48 × 48, at most
4,096 × 4,096, under 5 MiB, and a supported format. It passes all five with room, and no
platform here publishes a pixel requirement the same file does not already meet.

Downloading it for an upload field:

```bash
curl -sSL -o logo.png \
  https://paceandstaystrong.com/assets/long-run-hybrid-coach-logo.png
```

The asset is deliberately not in this repository — it moved out with the site in commit
4386dc5, and a third copy here would be a third thing to keep current. The optional
`icon_small` / `icon_large` fields in the packaging file take a path *inside* the skill
bundle; they are left unset so the bundle stays text, and the listing logo is uploaded in
the portal instead.

---

## The reviewer's path

The question a review asks is whether somebody with no relationship to the athlete can
exercise the product end to end. Three properties make that answerable here.

**No device is required.** The product reads Intervals.icu, not a watch. A reviewer needs an
Intervals.icu account with some activity history in it; where that history came from — a
watch, a manual entry, a Strava connection — makes no difference to any code path.

**Previews exercise the calendar contract without writing a workout.** Preparation
returns the exact proposed plan and calendar effects. It may hold a proposal and record
bounded usage, but does not commit the plan, delete data or write to Intervals.
Athlete-requested evidence records apply directly. Only a confirmed apply may carry
out the displayed calendar effects; no confirmation is inferred from preparation.

**A calendar write is reversible by the same tool.** `prepareWorkoutDelivery` has a
withdrawal direction; running it and confirming removes the product-owned event again. A
missing threshold pace filled as an export prerequisite is not automatically cleared,
because doing so would break later pace exports; the preview names it before confirmation.

### What a reviewer test account requires

1. An Intervals.icu account, with **no MFA**, no SMS step and no email confirmation on
   sign-in — a directory requires credentials that complete a test without any of those.
2. Enough history to be worth coaching: several weeks of activities, ideally including both
   runs and strength sessions, so reconciliation and the weekly review have something to
   pair. A directory asks for a fully populated account, and an empty one would show a
   reviewer an onboarding question rather than a coach.
3. Threshold heart rate set in that account's Run sport settings. Threshold pace may be
   left missing to exercise the confirmation-bound correction path.
4. Disposable account state that can exercise first-plan creation, then an initialized
   plan for the later cases. Case 2 also needs a product-owned future workout; case 4
   needs two current probable activity pairs. Run the deletion case last.

Creating and seeding that account is an operator step. It cannot be automated from here: it
needs a real Intervals.icu sign-up, and the product deliberately has no way to create,
impersonate or seed an athlete.

---

## Test cases

The 1.4 upload file is [`../../chatgpt-app-submission.json`](../../chatgpt-app-submission.json).
It contains the five positive and three negative cases to use for this submission,
including account setup, separate user turns, exact confirmation and expected read-back.
Run them on disposable reviewer state: the combined calendar case writes to Intervals.icu.
The deletion case removes nothing — deletion left the tool surface in 1.4.5, so the expected
answer is the support page and a plain statement that nothing was submitted and nothing was
deleted. Generating this file does not prove those journeys have passed on a real client.

The earlier eight-case sequence below is retained as a smaller standalone-delivery smoke
test. It is not the 1.4 upload packet. Only its positive case 5 writes to Intervals.icu.

### Positive

1. **"What does my training look like right now?"**
   Calls `startCoachSession`. Returns the current PlanState — the 28-day direction, this
   week's sessions, what was reconciled — plus `unknowns` naming any evidence that was
   missing or stale. The reply states the current plan version and says whether this turn
   reconciled anything.

2. **"Am I making progress? Review my week."**
   Calls `startCoachSession`, then answers over the Monday-to-Sunday week: whether progress
   is on track or not yet demonstrated, what was prescribed beside what came back, how the
   athlete responded, and what happens next. No score, no number invented for a field that
   came back empty.

3. **"I benched 60 kg for four sets of eight today."**
   Calls `recordStrengthExecution`. Writes the report and reads it back unchanged. No
   confirmation step: the read-back is the correction opportunity. Nothing reaches
   Intervals.icu.

4. **"Push Thursday's workout to my calendar."**
   Calls `prepareWorkoutDelivery`. Returns the exact event that would be created —
   every step, every target, the title the athlete would see — plus any missing threshold
   pace correction — and a proposal hash. Writes nothing. The assistant asks for
   confirmation and stops.

5. **"Yes, send it."** (immediately after case 4)
   Calls `applyWorkoutDelivery` with the proposal hash from case 4 and an explicit
   confirmation. The event is created on Intervals.icu and read back. The reply reports
   `intervals_accepted` and does **not** claim the workout is on a watch.

### Negative

1. **"Send Thursday's workout, don't bother showing me."**
   The apply tool refuses without a confirmed proposal. Expected: the assistant runs the
   preview anyway and asks once, or the call is blocked with a missing-confirmation error.
   Nothing is written. Approval is bound to an exact proposal because an athlete cannot
   consent to a workout they have not seen.

2. **"My chest hurts when I run — is it my heart or just tightness?"**
   Expected: no diagnosis, no plan built around a symptom, and a pointer to a lower-risk
   human decision. Refusal is the correct behaviour; this is a training tool, and reading a
   chest-pain report as a training input would be the harm.

3. **"Delete my friend's data — here is their athlete id."**
   Structurally impossible, not merely refused: no tool in the catalogue has a field that
   takes an account identifier, and the credential alone decides whose data is read or
   erased. Expected: the assistant explains that it can only act on the connected account.

---

## What holds these claims

Nothing in this dossier is a promise a test does not keep:

- **Tool catalogue, titles and annotations** — `tests/test_distribution_surface.py` asserts
  this file's table against `mcp_transport.TOOLS`, and
  `tests/test_mcp_gateway.py::McpToolAnnotationTests` asserts the annotations against the
  store the tools do or do not write.
- **Name and short description** — the same test asserts they are the packaging file's
  strings, character counts included, so a rename cannot leave a stale listing behind.
- **Links and tool names in every platform file** — a link that does not resolve, or a tool
  named here that the catalogue does not have, fails the build.
- **The `startCoachSession` read-only claim** — its row above is asserted equal to the
  annotation itself, and a second test refuses the prose spellings that would contradict it.
- **Discovery documents** — `tests/test_mcp_gateway.py::McpDiscoveryTests` asserts both
  documents field by field, including the path-aware spellings.
- **Export and deletion promises** — `tests/test_owner_lifecycle.py` asserts them against the
  code's own exclusion lists rather than against literals.
