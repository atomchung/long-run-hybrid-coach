# OpenAI plugin directory

An MCP-only plugin, submitted through the plugin portal on the OpenAI Platform and listed in
the universal directory ChatGPT and Codex share. The shared facts — identity, URLs, OAuth,
scopes, data flow, the tool table, the logo, the reviewer path, the eight test cases — are
in [`README.md`](README.md); this file is the field-by-field mapping and the checklist.

Requirements below are from the official submission pages
(`developers.openai.com/plugins/deploy/submission`,
`developers.openai.com/plugins/deploy/submission-errors`,
`developers.openai.com/plugins/build/mcp-server`, `developers.openai.com/plugins/build/auth`),
read 2026-08-18, plus the eligibility research recorded on issue #97.

## The Plugin entry

Since 1.4.11 the OpenAI directory reviews the **Plugin entry**, not the full product
(issue #519): a second Railway service of the same code, `coach-plugin`, with its own
store and `GARMIN_COACH_LOOP_HEALTH_DATA=off`
([`../ops/independent-coach-products.md`](../ops/independent-coach-products.md)). The
full product keeps its own URL and its own entries in every other directory. Everything
below applies to the Plugin entry, with these differences:

| Item | Full product | Plugin entry |
| --- | --- | --- |
| MCP server URL | `https://mcp.paceandstaystrong.com/mcp` | `https://oai-plugin.paceandstaystrong.com/mcp`, a custom domain on `coach-plugin` (until it exists, `https://coach-plugin-production.up.railway.app/mcp`) |
| Submission packet | [`chatgpt-app-submission.json`](../../chatgpt-app-submission.json) | [`chatgpt-app-submission.training.json`](../../chatgpt-app-submission.training.json) |
| Long description | the one in [`README.md`](README.md) | `app_info.description` in the Plugin packet: describes only what the entry does, and names no category it does not collect |
| Catalogue Scan Tools should find | the table in [`README.md`](README.md) | that table without `recordBodyMeasurement`, with non-destructive `startCoachSession` and non-destructive, phone-code-only `connectWatch` |
| `/readyz` before scanning | `deployment_product: hybrid` | `deployment_product: training`, `health_data: off`, `status: ok` |
| Intervals permissions requested | activity, wellness, calendar and settings | activity, calendar and settings; no `WELLNESS:READ` |
| Domain verification | the production service's variables | `GARMIN_COACH_LOOP_OPENAI_APPS_CHALLENGE` on `coach-plugin`, read back from the Plugin URL |

The hostname says `oai-plugin` on purpose. A ChatGPT user can still add the full
product's URL as their own MCP connection, so the two addresses must not read as the same
thing, and a bare `plugin` could later belong to another directory's entry. Issue #519's
earlier candidate `openai-mcp` named the platform rather than the entry.

Display name, subtitle, category, logo, website, support, privacy and terms URLs, and the
starter prompts are the same. `tests/test_distribution_surface.py` holds the Plugin
packet to the catalogue a health-data-off deployment serves, and fails if its listing or
a positive reviewer case names a category the entry does not collect.

Two things are the Plugin entry's own before submitting:

- **The reviewer account starts empty on this entry.** Its store is independent, so the
  plan, delivered workouts and probable-match fixtures the test cases ask for have to be
  set up through the Plugin URL, not copied from the full product.
- **The privacy policy covers both entries.** Check that what it says the Plugin entry
  processes matches this listing, phrased as what the entry does.

See the [independent Plugin release candidates](../ops/product-profiles.md#independent-plugin-release-candidates) for the source, review and watch acceptance of each version.

## Shape

**MCP-only.** The skills half is not part of the first submission. What a client reads without
choosing to is the tool catalogue it requests to operate at all, and the training judgment
returned in every `startCoachSession` result; the orchestration prompt is served but
reaching the model is the host's decision, since prompts are user-controlled and
`instructions` is optional in the specification. A model coaches from the first two with no skill installed. Whether it also
sequences correctly depends on the host, which is why the confirmation before a plan change
or a calendar effect is refused by the gateway rather than requested in prose. Deleting a
whole account is the one place that reasoning ran out: a host can refuse the confirming
call at its own approval layer without the gateway hearing anything, so since 1.4.5 there
is no deletion tool to sequence — the coach hands over the support page and an operator
runs the erasure (issue #417). The canonical Skill remains available for the Claude
Code and agent-CLI paths, and can be added to a later plugin version as a bundled skill
without changing anything server-side.

The repo now carries the corresponding distributable package at
[`../../plugins/long-run-hybrid-coach/`](../../plugins/long-run-hybrid-coach/). It contains
the required `.codex-plugin/plugin.json` and a `.mcp.json` pointing at the universal
production endpoint. It deliberately has no bundled Skill and no account-specific
`.app.json`: the public portal reviews the MCP URL directly, while a local ChatGPT/Codex
connection ID is created only when the operator chooses to run developer-mode package
testing. A repo or personal marketplace is a separate local distribution step and is not
the public submission.

## Eligibility, established before any of this

- A verified **individual** developer identity on the OpenAI Platform is enough. A Business
  or Enterprise workspace is **not** a prerequisite for a public listing — that was the
  first thing issue #97 checked, because it was the thing most likely to stop the whole
  path.
- The submitter needs **Apps Management** write access (`api.apps.write`) in the
  organization that will publish, or organization ownership.
- A public MCP submission cannot come from an **EU data-residency** project. It has to be a
  global data-residency project. Check this before building a draft, not after.
- Review is gated: submitting starts a review, and publishing is a separate step the
  developer takes after approval.

## Field mapping

| Portal field | Value | Limit | Fits |
| --- | --- | --- | --- |
| Plugin name / display name | `Long Run Hybrid Coach` | 30 | yes, 21 |
| Short description (subtitle) | `Adaptive run and strength plan` | 30 | yes, 30 |
| Long description | the description in [`README.md`](README.md) | 4,000 | yes |
| Developer name | the verified individual identity — a personal project, never a company | 80 | operator |
| Category | `Productivity` | one category | current draft; see below |
| Capabilities | the five below | 20 entries, 120 characters each | yes |
| Starter prompts | the three below | 3 entries, 128 characters each | yes |
| Website | `https://paceandstaystrong.com/` | HTTPS, 1,024 | yes, live |
| Support | `https://paceandstaystrong.com/support.html` | HTTPS, 1,024 | yes, live |
| Privacy policy | `https://paceandstaystrong.com/privacy.html` | HTTPS, 1,024 | yes, live |
| Terms | `https://paceandstaystrong.com/terms.html` | HTTPS, 1,024 | yes, live |
| Logo / composer icon | the square PNG in [`README.md`](README.md) | square, 48–4096 px, ≤5 MiB | yes |
| MCP server URL | `https://mcp.paceandstaystrong.com/mcp`, **Universal** | — | yes |
| Availability | operator's choice of countries | — | operator |

**Every field above is settled.** The subtitle was the last one open — it sat at 45
characters against a 30-character cap until 2026-08-18, and it was resolved by shortening
`short_description` itself rather than coining a platform-only variant beside it.

**Category and review evidence (2026-09-07).** The submitted 1.3 form used `Other`;
the rejection cited unsupported healthcare/medical applications broadly. The portal
had no separate health-data checkbox. The current unsubmitted draft uses
`Productivity`, matching sports planning and the local 1.4 package. That classification
is not proof of acceptance and does not hide the wellness/body data the product uses.
The policy and description must disclose those data explicitly. The current portal
still says `Draft`; the appeal email is not an `In review` receipt. See the
[submission record](https://github.com/atomchung/long-run-hybrid-coach/issues/182#issuecomment-5510730465).

### Capabilities

1. Maintains one current 28-day running and strength direction from your Intervals.icu evidence
2. Reconciles what you actually trained against what was prescribed
3. Reviews a Monday-to-Sunday week without inventing a score
4. Previews every workout exactly before it reaches your calendar
5. Exports everything held about you, from inside the conversation; deleting it all is a written request the page it gives you explains

### Starter prompts

1. `Read my latest training evidence and reassess my 28-day direction and this week's plan.`
2. `Review last week: what did I actually train, and am I making progress?`
3. `What should I train today?`

The first is the `default_prompt` already declared in the packaging file.

## Auth, as the portal asks it

OAuth 2.1, authorization code, PKCE `S256`, dynamic client registration at
`/oauth/register`. Discovery is at `/.well-known/oauth-protected-resource` and
`/.well-known/oauth-authorization-server`, both also served under the path-aware spelling
with `/mcp` appended and under the joined spelling `/mcp/.well-known/...`, and the `401` on
`/mcp` carries the `WWW-Authenticate` challenge naming the path-aware protected-resource
document. Verified values are in [`README.md`](README.md).

Two things to say plainly on the form:

- **Client ID Metadata Documents are not implemented.** The docs name CIMD as the preferred
  method and dynamic client registration as supported; this gateway supports registration
  and refuses any client id it did not seal itself.
- **No UserInfo endpoint, no `openid`/`email` scope.** Workspace domain restrictions need an
  authorization server that returns an `email` claim with `email_verified: true`; this one
  authenticates against Intervals.icu, whose token response carries an athlete id and no
  address, and it stores no email address. A workspace that wants domain-restricted access
  to this plugin cannot have it. That is a consequence of not collecting the athlete's
  email, and it is the right trade.

  The precise boundary, since 2026-09-08: the gateway does read the athlete's own
  Intervals profile — one `GET /api/v1/athlete/0` under the Settings permission the
  connection already holds — when a tool result has to name which account is connected,
  and it uses the display name and address for that response only. Nothing is persisted:
  not in PlanState, not in a delivery receipt, not in the owner export, not in the usage
  counter, and not in any log line. That is a live read of the connected account, not an
  identity claim this authorization server issues, so it does not make a UserInfo endpoint
  or an `email` scope available to a workspace and the non-conformance above is unchanged.

## Domain verification

The portal generates a token and fetches it from the MCP host itself. Nothing but this
service answers on `mcp.paceandstaystrong.com`, so the gateway serves it:
`GET /.well-known/openai-apps-challenge` returns the value of
`GARMIN_COACH_LOOP_OPENAI_APPS_CHALLENGE` verbatim as `text/plain`, and `404`s while that
variable is unset. The response is the token alone — the portal rejects JSON, a list, or a
second token from the same URL.

---

## Operator checklist

This is a conditional submission procedure, not a step in every patch or production roll.
Before opening the portal, compare the candidate with the last reviewed commit (usually
`origin/production` for a pending release) by running
`python3 scripts/change_gates.py --base origin/production`. A
tool/schema/annotation or served-instructions change sets `scan_tools` and
`plugin_resubmission` to true; only then repeat **Scan Tools**, import a new version and
submit it. Internal code, tests, docs and CI-only changes do not trigger those steps. A
canonical Skill-only change needs acceptance for Skill-consuming entries, but not Scan
Tools while this submission remains MCP-only. `production` `/readyz` verification is still
required after every deployment.

Ordered. Each step says what to paste and how to tell it worked. Nothing here is
automatable from this repository: every one of them is a console, an account, or a human
review.

1. **Prove the domain answers.** Every listing URL is on it, and a reviewer who opens a dead
   privacy policy is the single most likely way this gets rejected. This is the first step
   because nothing below is worth doing until it passes:

   ```bash
   for page in "" privacy.html terms.html support.html; do
     printf '%-14s ' "/$page"
     curl -s -o /dev/null -w '%{http_code}\n' --max-time 15 "https://paceandstaystrong.com/$page"
   done
   ```

   Four `200`s and nothing else — the state since the domain went live on 2026-08-18. A
   `000` is the name not resolving; anything in the 300s means the redirect target is what
   a reviewer will actually read, so follow it and check that instead.
2. **Confirm the upstream authorization is open.** Already proven: a second Intervals
   account — the reviewer account — completed the consent screen and reached a coaching
   turn on 2026-08-18, so the application is grantable beyond the owner and there is
   nothing to ask the Intervals.icu maintainer for. Re-verify only if the application
   registration itself changed since.
3. **Verify the intended production release.** A draft is scanned against the live server.
   Compare main with the deployed source using the change gates; documentation-only commits
   do not require a redeploy. Roll only when the intended runtime or served surface differs. Follow
   [`../ops/roll-with-railway-cli.md`](../ops/roll-with-railway-cli.md). Build the release
   bundle for the exact merged commit and stage every changed release identity value
   before promoting the production ref. Then confirm `curl -s https://mcp.paceandstaystrong.com/readyz` reports
   `"status": "ok"` with a `source_git_commit` equal to the intended deployed release commit. If the roll crossed
   a scope change, reconnect the owner and reviewer grants before submitting — the cutover
   section in [`README.md`](README.md) says why, and
   [`../ops/scope-change-costs.md`](../ops/scope-change-costs.md) is the standing record.
4. **Verify the developer identity.** OpenAI Platform → organization settings → individual
   verification. Individual is the right one: this is a personal project, and business
   verification would claim a company that does not exist. Worked when the plugin form's
   **Developer Identity** field offers it.
5. **Grant Apps Management.** Platform → organization → people → roles → set **Apps
   Management** to **Write** for the submitting account. Worked when
   `platform.openai.com/plugins` loads and offers **Create plugin**.
6. **Confirm the project is global data residency**, not EU. A public MCP submission from an
   EU-residency project is refused.
7. **Update the existing draft.** Open `platform.openai.com/plugins`, select this
   plugin's Draft, and prepare the current `PLUGIN_VERSION` (the Plugin entry's own number, not
   `PRODUCT_VERSION`) with the matching submission packet. Reuse the
   existing plugin identity rather than creating a duplicate. A saved draft is not a
   submitted review.
8. **Upload the logo.** Download it with the `curl` in [`README.md`](README.md) and upload
   the same file for both the logo and the composer icon.
9. **Complete domain verification.** Copy the token the portal shows, set
    `GARMIN_COACH_LOOP_OPENAI_APPS_CHALLENGE` to it in the Railway service variables,
    redeploy, then confirm
    `curl -s https://mcp.paceandstaystrong.com/.well-known/openai-apps-challenge` prints
    that exact token and nothing else. Click **Verify Domain**. Worked when the portal stops
    showing **Domain not verified**.
10. **Scan tools.** Select **Scan Tools** and check the discovered catalogue against the
    table in [`README.md`](README.md): 24 tools, each with a title and the three hints that
    table carries — read-only, destructive and open-world, the three this portal asks a
    justification for. The catalogue also serves `idempotentHint`, which the table leaves
    out because nothing here is reviewed against it; `EXPECTED_HINTS` in
    `tests/test_mcp_gateway.py` is where all four are pinned. Any tool flagged for a missing
    annotation is a server fix, a redeploy and a re-scan — never a portal edit.

    Expect the record and confirm tools to scan as destructive, as that table says they
    are. It is deliberate and it matches behaviour — the criterion is the specification's
    "only additive updates", not "deletes something", and the paragraph above the table
    gives it along with the test that holds every row to it. Annotations are part of the
    reviewed snapshot, so this is settled before submission rather than after.

    Every tool also declares an `outputSchema`, which the scan imports into the snapshot
    alongside the input schemas. Results arrive as `structuredContent` plus the same JSON
    serialized in the text block, and both carry the model-facing projection: no receipt
    ids, content-hash record ids, response envelopes, or provider event ids on apply
    responses — the submission guideline's "no internal identifiers or debug payloads",
    held by `tests/test_mcp_output_contract.py` against every tool. The store and the
    owner export keep the full record; what was projected away is audit material, never
    coaching evidence or a value a later call needs.
11. **Prepare the reviewer account.** An Intervals.icu account meeting the four requirements
    in [`README.md`](README.md), with the disposable setup each 1.4 test case specifies. Confirm sign-in needs no
    MFA, SMS or email step; a reviewer who cannot get in is a rejection.
12. **Record the demo.** The portal requires a demo-recording URL showing the main use cases
    and tools. Record the changed 1.4 flows, including the first plan, combined plan/calendar
    confirmation and record lifecycle, on the supported real clients. The existing demo
    URL is historical evidence, not proof of the changed flows.
13. **Import the submission packet.** Use
    [`../../chatgpt-app-submission.json`](../../chatgpt-app-submission.json): exactly five
    positive and three negative cases, current listing copy and all tool-hint justifications.
    Confirm the imported fields match the freshly scanned production catalogue.
14. **Choose availability**, complete the attestations, write release notes naming this as
    the 1.4 resubmission, and **Submit for Review**. Record the resulting version and
    `In review` status; a saved Draft or an appeal email does not prove this step happened.
15. **After approval, publish.** Approval and publication are separate; the listing appears
    in the directory only after the second step.
