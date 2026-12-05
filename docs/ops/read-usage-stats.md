# Reading how much the service is used

`verify-production-status.md` answers whether the service is healthy and
`security-events.md` answers what happened at its trust boundary. This one answers the
question that comes before either: **how many people use this, and how often.**

There is no analytics service behind it. Since 1.4.3 there is no counter written by any
tool; since issue #556 the full product keeps a 90-day tool-call record written by the
transport ([below](#the-tool-call-record)).

**The counters stopped on 1.4.3.** Every dispatched call used to write one row per account
per UTC day per tool, plus one per outcome. Those writes are why a plain read could not be
annotated `readOnlyHint: true`, and a client that cannot tell a read from a write asks the
athlete to approve both — so the owner dropped the report rather than the permission
(issue #408). Nothing replaced them inside a tool: no queue, no deferred flush. The
tool-call record below is the separate reconsideration #408 left open, for the full product
only.

What that leaves is this page, honestly narrower than it was:

- **`registered`, `created_at` and `entries` still answer who is here.** They are written
  once, at authorization, and are the numbers that actually told an operator something new.
- **`active_days`, `calls`, `tools`, `accepted` and `refused` are frozen history.** Rows
  written before 1.4.3 are still readable and still an athlete's own data — deleting an
  account still clears them — but nothing adds to them. An account that arrived after
  1.4.3 reads `active_days: 0` forever, and that is not a dormant athlete.
- **For anything about live traffic, read the security log** (`security-events.md`). It is
  the same stream `mcp_authentication` events go to, and its retention is Railway's.
- **How many accounts used the product in a given week is still answerable** -- from the
  access log rather than a counter. See [Weekly active accounts](#weekly-active-accounts).

## Weekly active accounts

Since issue #425, every authenticated request logs `owner=<handle>` -- the first 16
characters of the account's keyed `owner_reference` -- and a tool call adds `tool=<name>`.
A log line is not a write, so this costs no client approval and moves no annotation. The
weekly count is read from it, per deployment and per Monday-to-Sunday week:

| Number | What it counts | Source |
| --- | --- | --- |
| **active** | external accounts with at least one `tool=` line that week | access log |
| opened | external accounts that called `startCoachSession` | access log |
| wrote | external accounts with a commit in their owner store that week | commit receipts' `created_at` |
| attached | external accounts with any authenticated request, tool or not | access log |

`active` is the weekly-active number. `wrote` needs no log, so it can be recomputed for
any past week, and it is a floor: a conversation that changes nothing writes nothing.
`attached` includes a client initializing or refreshing its tool list, which shows a
connector is still installed, not that anybody used it.

The counter is operator tooling, kept beside the operator's own account list rather than
in this repository. Whatever runs it keeps these rules:

- **Counts outlive the log; handles and lines do not.** `railway logs --since` reaches
  back about seven days on this project's plan (as of 2026-11-13), while `--lines N`
  without `--since` returns only the newest N lines. The counter pulls each finished day
  inside that window, holds a week's handles only until the week ends, then keeps the
  numbers alone. It stores no log line, which keeps it inside the privacy policy's
  statement that request logs last only as long as the hosting platform keeps them.
- **A missed week is a floor, never a zero.** Days that fell out of the window before
  they were pulled leave that week reported as at least its `wrote` count.
- **The operator's accounts are excluded by provider athlete id, resolved on the volume.**
  An owner id changes when an account is reset; the athlete id does not.
- **Handles are per deployment and per key.** Each is derived with that deployment's
  `GARMIN_COACH_LOOP_TOKEN_HMAC_KEY`, so the full product and the Plugin entry are counted
  apart, and the operator's handles are computed in the container rather than copied out
  of a log. A rotated key makes every handle new; it shows up as accounts writing to their
  store with no tool call of theirs in the log, and is reported rather than counted as zero.

## The tool-call record

The access log answers "what did this account do" for about seven days, and only for the
current deployment unless the previous one's id is passed. Past that, the first use of an
account that joined three weeks ago could not be reconstructed. So the full product keeps
the same facts on its own volume, in `request-events.db` beside `identity.db`, for 90 days
(`request_events.RETENTION_DAYS`; issue #556):

| column | holds |
| --- | --- |
| `at` | when the call was answered, UTC, seconds |
| `account` | the same 16-character keyed handle the access line prints as `owner=` |
| `tool`, `outcome` | the tool name and the gateway's outcome vocabulary (`passed`, `no_plan_state`, `blocked:<code>`) |
| `field` | the field path a request or plan validation refusal (`invalid_request`, `validation_failed`) opens with, lowercase identifiers and indices only (`initialization_request.availability`), else null. Never set for a provider failure or any other code, and never the sentence around the path |
| `client` | one of two values: `unverified` when the bearer carries the callback origin of a client nobody has verified, otherwise null. The origin string itself, which an anonymous registrant chose, is never stored. Null is a verified platform (claude.ai, ChatGPT), a loopback client, or a token minted before the claim existed; the call does not say which, and the per-call path does not read the registry to find out. Which platform carried an account in is `entry_origins` in the identity registry, once per account |
| `protocol`, `intervals_calls`, `duration_ms` | the revision the request was served on, Intervals calls spent, time to answer |

Never an argument, a result, a detail sentence, a client-chosen origin, or anything an athlete
said.

Why this does not reopen #408: the transport writes the row after the response has gone
out; no tool writes it, nothing a tool reads reads it, and the registry and owner store stay
byte-identical across a read (the #408 tests). The Plugin entry keeps none
(`RETENTION_DAYS` names only `hybrid`) and never opens the file, so the entry held to a
reviewer's read-only reading of its tools records nothing. Deleting an account does not
remove its rows; they expire after 90 days, and once the registry rows are gone the handle
resolves to no one. The privacy page states the record and its 90 days.

Read it on the volume, read-only:

```bash
railway ssh --service long-run-hybrid-coach \
  "python3 -c \"from garmin_coach_loop import request_events as r; import json; print(json.dumps(r.read_rows('/data/request-events.db')))\""
```

A per-account report lives outside this repository. Inside it, the record is read with
`request_events.read_rows`, and `account` is the keyed handle only: turning a handle into an
account needs the deployment's key and the registry, and is that outside tooling's job.

## The report

With the Railway CLI linked to the production environment (`roll-with-railway-cli.md` for
the one-time `railway link`):

```bash
railway ssh "python3 -m garmin_coach_loop.cli usage-report --identity-db /data/identity.db"
```

```json
{
  "status": "passed",
  "registered": 2,
  "active": 2,
  "since": null,
  "owners": [
    {
      "owner_id": "…",
      "registered_at": "2026-08-15T14:03:25Z",
      "active_days": 4,
      "calls": 61,
      "first_active_day": "2026-08-15",
      "last_active_day": "2026-08-20",
      "tools": {"session": 38, "delivery_apply": 6},
      "accepted": 41,
      "refused": {"plan_state_exists": 3},
      "entries": ["https://claude.ai"]
    }
  ]
}
```

In a report read after 1.4.3, the counter fields above are pre-1.4.3 history and the
`entries`/`registered` fields are current. `registered` is every account that exists
**now** -- not every account that ever authorized. Deletion removes an owner's row along with their counters, so a deleted
account leaves no trace in this report at all, which is what erasure is supposed to mean.
Read the number as a current population, never as a lifetime signup total. `active` is how
many of them have any counted activity. An account that connected once and never came back appears with
`active_days: 0` and a null `last_active_day` — that row is the one worth looking for.

Bound the window with a UTC date to get a monthly or weekly active count. `registered`
deliberately ignores it, so the two numbers read as "how many exist" beside "how many were
active":

```bash
railway ssh "python3 -m garmin_coach_loop.cli usage-report --identity-db /data/identity.db --since 2026-08-01"
```

## Which number to trust

**`registered` and `entries`, which are the two still being written.** Of the frozen
fields, `active_days` was always the one to read rather than `calls`: a day counted once
however many times a client called, so a retry loop moved `calls` and could not move it.

A call was counted when it was dispatched, so a refused one counted too -- deliberately,
because an athlete whose every session is blocked is using the product. That question now
has one answer only: the security log, which records the refusal at the trust boundary.

## `accepted` / `refused`, and why zero calls is not zero information

`active_days` and `calls` say how often an account calls. They cannot say what happened
when it did, and without that an account with an empty store reads the same for three
opposite reasons: it authorized and never called anything, it spent its whole session on
read-only tools, or it called something and was turned away. Those are a distribution
question, a coaching-quality question and a bug (issue #275).

`accepted` counted calls this gateway answered. `refused` breaks the rest down by this
gateway's **own** refusal code -- `plan_state_exists`, `proposal_expired`,
`provider_error` and the rest. Never an exception message, never a provider body, never
anything the caller sent: a code the writer did not recognise was filed as `other`. The
bounded set the writer checked against went with the writer in 1.4.3, so `other` in a
pre-1.4.3 row means "a code nobody had added yet", and no new row can appear under any of
them.

Before 1.4.3, an account with `active_days: 0` and no refusals never dispatched a tool at
all, and one with refusals and nothing accepted was the bug case. After it, `active_days:
0` means only that the account arrived after the counters were removed. **The account
worth looking for is now the newest row in `registered` that you do not recognise**, and
the bug case is read out of the security log instead.

## `entries` -- which platform carried somebody in

Recorded once, at the provider callback, which is the only point in the flow holding
both an owner and an origin: a client registers before anybody has consented, and every
request afterwards carries a token rather than a redirect URI (issue #209). The value is
`local` for a loopback MCP client, a verified origin this gateway already accepts --
`https://claude.ai`, `https://chatgpt.com` -- or, since 1.4.1, the fixed word
`unverified` for anything else: an anonymous registration must not be able to choose
what a bounded column stores.

**Which platform, never which channel.** No referrer survives an OAuth callback, so this
cannot say whether somebody came from a forum post, a registry listing, or a link a friend
sent. Distinguishing those needs a distinct URL per channel, which is a product decision
and not a column.

It is deliberately **not** bounded by `--since`. Arrival happens once; a window asking who
was active last week would otherwise erase the answer for everybody who arrived before it.

## What it cannot tell you

By construction, not by omission. The table holds an owner id, a date, a tool name and a
count — so there is no way to ask it:

- **who anybody is.** No email address is ever stored: Intervals returns an athlete id and
  a token at exchange, there is no UserInfo endpoint, and no `openid`/`email` scope
  (`docs/distribution/openai-plugin.md`). A tool result that has to name the connected
  account reads the athlete's Intervals profile at that moment and keeps nothing, so it
  never reaches this table — these rows hold an owner id, a date, a tool name and a count,
  and there is no column an address could arrive in.
- **where they are.** No IP address, no user agent, no referrer is recorded anywhere.
- **which client they used.** claude.ai and ChatGPT are indistinguishable here. The
  security log's `client` handle separates *connections*, not people, and cannot be
  counted as either.
- **what they did.** No request body, no plan content, no argument value.
- **when within a day.** The finest timestamp is a date.
- **anything about an account that was deleted.** Its rows went with it.

For anything time-of-day or client-shaped, `security-events.md` is the stream to read, and
its retention is Railway's log retention — which is why this counter exists separately.

## Deletion

The counters are the athlete's rows, frozen or not. `delete_owner_identity` removes them
in the same transaction as the identity rows, so a deletion cannot leave them behind, and
there is no second sweep to remember. The deletion preview states that they go
(`usage_counters_removed`, `call_outcomes_removed`, `entry_origins_removed`), and a data
export states what is held: `identity.usage_days` counts the days on record,
`identity.call_outcomes_recorded` is read from the rows rather than asserted, and
`identity.entry_origins` names the platforms.

The preview states rather than counts them on purpose: a deletion proposal binds the hash
of its own preview, and a number that moved between the preview and the confirmation would
refuse the erasure. That was a live hazard while the counters were running; it is now a
property the preview keeps rather than one it needs.

## When to replace this

When there are enough accounts that "who is here" stops being enough. Whatever answers it
then has to be built without making a read look like a write to a client: the counters
were removed because a per-call write inside a tool is charged to the athlete as an
approval prompt. A log drain to a long-lived sink, chosen against real traffic, is the
move that does not have that cost -- not a per-call row in the identity registry, and not
a client-side analytics SDK, which this service has no browser to run in and no page view
to report.
