"""Agent-neutral HTTP transport for one athlete's own Coach Loop.

The local CLI answers "what does *this machine's* user own"; a hosted agent has to answer
"what does *this token's* athlete own", for many athletes, without either of them ever
reaching the other's state. That is the entire job of this module. It adds no coaching
path: every route ends in the same functions the CLI already calls -- ``build_context``,
``apply_reconciliation``, ``validate_bundle``, ``apply_confirmed_decision`` (the same
writer as the CLI's ``apply_decision``, entered with the athlete's confirmation for it to
check under the lock), ``prepare_delivery_set``, ``deliver_approved_set`` -- so there is
exactly one validator, one store, and one delivery boundary in the product.

Three rules shape the code below:

- **Identity precedes everything.** A request reaching a coaching act resolves its bearer
  token to an owner before the body is parsed, a provider is called, or a directory is
  touched. An unknown token can therefore neither read state nor create it. That bearer is
  always a token this gateway issued: a provider credential is never an identity here,
  which is why the coaching REST paths this module used to serve were deleted rather than
  left inert (issue #288).
- **The store answers, the request does not.** Plan identity and version always come from
  the owner's own store; the request's ``plan_id``/``plan_version`` are only ever checked
  against it, never trusted in its place.
- **Nothing is remembered between requests.** There is no server-side proposal database: a
  proposal is a signed, expiring statement of what was previewed, which the client hands
  back. A restarted process therefore cannot forget an approval, and an approval cannot
  outlive the owner, evidence, or plan version it was issued against.

Secrets come from the environment only and stay there. A provider token is never logged
and never written down, in any form: the identity registry keeps a keyed fingerprint, and
the MCP entry keeps the token itself inside a sealed envelope it hands to the client
rather than in a table (see ``token_envelope``). The one place a credential reaches a URL
is that envelope, as the authorization code of a standard OAuth redirect, encrypted and
good for a minute. Upstream provider bodies are never forwarded.
"""

from __future__ import annotations

import base64
import copy
import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import signal
import tempfile
import threading
import time
import http.client
import ipaddress
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import (
    athlete_evidence,
    connected_account,
    context_view,
    mcp_sdk_transport,
    mcp_transport,
    orchestration,
    product_identity,
    product_profiles,
    product_scope,
    request_events,
    security_log,
    token_envelope,
)
from .athlete_evidence import AthleteEvidenceError
from .evidence_import import EvidenceImportError, MAX_IMPORT_ROWS, read_payload
from .context_builder import build_context_with_domain
from .context_core import (
    EvidenceReader,
    DEFAULT_SESSION_MINUTES,
    DEFAULT_TIMEZONE,
    RED_FLAG_FIELDS,
    BuildWindow,
    ContextBuildError,
    ContextRequest,
    SourceDomain,
    build_window,
    coverage_entry,
    flag_provider_overlap,
)
from .delivery import (
    DELIVER_DIRECTION,
    WITHDRAW_DIRECTION,
    DeliveryError,
    IntervalsTransport,
    WorkoutTransport,
    approve_delivery_set,
    approve_withdrawal_set,
    deliver_approved_set,
    prepare_delivery_set,
    prepare_withdrawal_set,
    withdraw_approved_set,
)
from . import owner_data
from .live_run import LiveRunStore, hand_off, planned_steps_for_day
from .rate_limit import RateLimiter
from .identity import (
    WATCH_PAIRING_INVALID,
    WATCH_PAIRING_ISSUED,
    IdentityError,
    claim_watch_pairing,
    issue_phone_pairing,
    redeem_phone_pairing,
    ensure_registry,
    lookup_or_create_owner,
    owner_for_fingerprint,
    provider_athlete_for_owner,
    client_origin_disclosed,
    record_client_origin_disclosure,
    record_entry_origin,
    record_token_fingerprint,
    owner_for_watch_credential,
    redeem_watch_pairing,
    revoked_after,
    scopes_for_fingerprint,
    forget_token_fingerprint,
    spend_authorization_code,
    start_watch_pairing,
    token_fingerprint,
    watch_device,
)
from .decision_delivery import prepare_decision_delivery, delivery_preview, apply_decision_delivery
from .plan_change import ChangeRequestError, project_change_request, _Errors
from .plan_init import project_initialization_request
from .proposals import (
    PROPOSAL_TTL_SECONDS,
    ProposalError,
    binding,
    issue_proposal,
    open_proposal,
    prepare_transaction_record,
    verify_transaction_record,
)
from .reconcile import (
    activity_match_event_id,
    apply_reconciliation,
    build_activity_match_bundle,
    propose_reconciliation,
)
from .release_identity import (
    DEPLOYMENT_ENVIRONMENT_ENV_VAR,
    DEPLOYMENT_INSTANCE_ID_ENV_VAR,
    PREDATES_RELEASE_IDENTITY_CHANGE,
    ReleaseIdentityError,
    make_deployment_identity,
    package_artifact_sha256,
    release_identity,
    sha256_text,
)
from .source_intervals import (
    BASE_URL,
    REQUEST_TIMEOUT_SECONDS,
    USER_AGENT,
    Fetcher,
    IntervalsCredentials,
    IntervalsEvidenceReader,
    StepRowsCache,
    ProviderAuthError,
    ProviderBudgetExhaustedError,
    ProviderPermissionError,
    authorization_header,
    classify_provider_http_error,
    count_provider_call,
    current_provider_quota,
    note_provider_quota,
    note_provider_quota_values,
    note_tool_outcome,
    note_tool_refusal_field,
    provider_quota_scope,
)
from .store import (
    StateStoreError,
    _refuse_during_maintenance,
    apply_confirmed_decision,
    apply_decision,
    canonical_hash,
    close_delivery_attempt,
    cycle_sessions as store_cycle_sessions,
    history_store,
    init_store,
    pending_delivery_attempt,
    read_current_plan,
    read_confirmed_delivery,
    resolve_state_dir,
    resolve_state_root,
    unresolved_delivery_operations,
)
from .token_envelope import EnvelopeError
from .validation import (
    ACTIONABLE_MATCH_STATUSES,
    RECOVERY_SIGNALS_DAY_FIELDS,
    validate_adopted_plan,
    validate_bundle,
    validate_plan_state,
    validate_recovery_signals,
)


LOGGER = logging.getLogger(__name__)

API_VERSION = "1.0"
# The product version people say out loud, distinct from API_VERSION (the response
# envelope's data contract, which moves only when a reader must change). Served as MCP
# serverInfo.version and on /readyz, so "which version is live" has a human answer beside
# the release identity's hashes. AGENTS.md owns version policy: MINOR is an owner-declared
# product release; PATCH may move model-facing surfaces. Changed digests still require
# a new reviewed surface and affected clients to refresh, regardless of the number.
PRODUCT_VERSION = product_profiles.get_profile("hybrid").version
# The Plugin entry's own number, served by a `training` deployment in place of
# PRODUCT_VERSION and filed with its directory submission. It moves only with a Plugin
# release, so a full-product release never relabels the Plugin's reviewed snapshot.
PLUGIN_VERSION = product_profiles.get_profile("training").version
PROVIDER = "intervals"
INTERVALS_TOKEN_URL = "https://intervals.icu/api/oauth/token"
INTERVALS_AUTHORIZE_URL = "https://intervals.icu/oauth/authorize"
SPORT_SETTINGS_PATH = "/sport-settings"
_SCOPE_NAME = re.compile(r"^[A-Z][A-Z0-9_]*:[A-Z][A-Z0-9_]*$")

# With OAuth credentials the athlete id in a path is always "0": Intervals resolves it to
# whichever athlete the bearer token belongs to. Carrying a real athlete id here would let
# one token address another athlete's routes.
OAUTH_ATHLETE_ID = "0"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8422
MAX_REQUEST_BYTES = 1 * 1024 * 1024
# A refused body still has to be consumed, or the client gets a connection reset instead
# of the reason it was refused. The budget is bounded so consuming it is never the attack.
MAX_DRAIN_BYTES = 2 * MAX_REQUEST_BYTES
# How long one wait on the client socket may take: a read that receives nothing, or one
# write of a response in total (``sendall`` counts its whole duration, not its progress).
# The hosted edge closes an idle connection after about a minute, but that bound is the
# platform's; this one is the application's own, so a different host cannot remove it.
CLIENT_IDLE_TIMEOUT_SECONDS = 15.0
# The most time reading the request line and headers may take in all, and the most time
# reading one body may take in all (a drained one included), so a client sending a byte
# just inside the idle timeout cannot hold its thread either. Every request this product
# accepts is a short head and small JSON or a form, and arrives in milliseconds. Each
# bound is inside the platform's 30-second drain window (``railway.toml``), so a thread in
# any one phase finishes it before a graceful shutdown would be cut short.
REQUEST_HEAD_DEADLINE_SECONDS = 15.0
REQUEST_BODY_DEADLINE_SECONDS = 25.0

# The transport terminates at the furthest hop this product can observe. Intervals ->
# Garmin Connect -> device are external hops it cannot read back, so no response ever
# names them (AGENTS.md invariant 8).
MAX_DELIVERY_STATE = "intervals_accepted"

# What a proposal names as its issuer when the process that issued it was started without
# release variables. It is a stated value and never an absent one, so "no release identity
# was configured" is something a refusal can say rather than something it has to infer
# from a missing key. Deliberately not a valid `release_id` -- those all begin `gclr-` --
# so it can never collide with one.
UNIDENTIFIED_RELEASE = "unidentified-release"

STATE_ROOT_ENV_VAR = "GARMIN_COACH_LOOP_GATEWAY_STATE_ROOT"
TOKEN_HMAC_KEY_ENV_VAR = "GARMIN_COACH_LOOP_TOKEN_HMAC_KEY"
CLIENT_ID_ENV_VAR = "GARMIN_COACH_LOOP_INTERVALS_CLIENT_ID"
CLIENT_SECRET_ENV_VAR = "GARMIN_COACH_LOOP_INTERVALS_CLIENT_SECRET"
REQUIRED_ENV_VARS = (
    STATE_ROOT_ENV_VAR,
    TOKEN_HMAC_KEY_ENV_VAR,
    CLIENT_ID_ENV_VAR,
    CLIENT_SECRET_ENV_VAR,
)
# Optional, unlike the four above: a bind address and port always have a value -- the
# loopback default -- so there is nothing to refuse startup over when neither the flag nor
# the variable is set. A hosting platform that assigns its own port sets the variable;
# `--host`/`--port` still win when the operator passes them explicitly (see `load_config`).
HOST_ENV_VAR = "GARMIN_COACH_LOOP_GATEWAY_HOST"
PORT_ENV_VAR = "GARMIN_COACH_LOOP_GATEWAY_PORT"
# Optional for the same reason: `/mcp` already answers to its own origin and to the
# connector host below, so a deployment that adds no browser origin sets nothing.
MCP_ORIGINS_ENV_VAR = "GARMIN_COACH_LOOP_MCP_ALLOWED_ORIGINS"
# Optional, and the way a new hosted agent is admitted: the callback origins this
# deployment will register a remote MCP client for, on top of the validated ones below.
# Admitting a platform is a configuration change, never a code change (see
# `register_client`).
TRUSTED_CLIENT_ORIGINS_ENV_VAR = "GARMIN_COACH_LOOP_TRUSTED_CLIENT_ORIGINS"
# Optional, and the emergency lever rather than the onboarding one: callback origins this
# deployment refuses outright, checked at registration and again at every authorization so
# that it stops the client ids already issued on that origin too. Reserved for concrete
# abuse or compromise evidence -- an origin nobody has validated is shown to the athlete
# (see `_client_admission`), not blocked.
BLOCKED_CLIENT_ORIGINS_ENV_VAR = "GARMIN_COACH_LOOP_BLOCKED_CLIENT_ORIGINS"
# Optional, and set only while a plugin directory is verifying that whoever submitted the
# listing controls this domain. The value is a token that directory generates; the route
# below returns it verbatim and nothing else, and answers `404` exactly like an unknown
# path while the variable is unset.
OPENAI_APPS_CHALLENGE_ENV_VAR = "GARMIN_COACH_LOOP_OPENAI_APPS_CHALLENGE"
HOSTED_STARTUP_DRAIN_SECONDS = 35.0
RAILWAY_GIT_COMMIT_ENV_VAR = "RAILWAY_GIT_COMMIT_SHA"
MIN_HMAC_KEY_CHARACTERS = 32
IDENTITY_DB_NAME = "identity.db"
RELEASE_ID_ENV_VAR = "GARMIN_COACH_LOOP_RELEASE_ID"
RELEASE_COMMIT_ENV_VAR = "GARMIN_COACH_LOOP_RELEASE_COMMIT"
RELEASE_INSTRUCTIONS_SHA_ENV_VAR = "GARMIN_COACH_LOOP_RELEASE_INSTRUCTIONS_SHA256"
RELEASE_TOOL_CATALOGUE_SHA_ENV_VAR = "GARMIN_COACH_LOOP_RELEASE_TOOL_CATALOGUE_SHA256"
RELEASE_SKILL_SHA_ENV_VAR = "GARMIN_COACH_LOOP_RELEASE_SKILL_SHA256"
RELEASE_DOMAIN_ENV_VAR = "GARMIN_COACH_LOOP_RELEASE_GATEWAY_DOMAIN"
RELEASE_ARTIFACT_SHA_ENV_VAR = "GARMIN_COACH_LOOP_RELEASE_GATEWAY_ARTIFACT_SHA256"
# The variable that pair replaced. Read only to recognise it: an operator who staged the
# previous release's variables against this code would otherwise be told the identity is
# "incomplete" and left to work out which half is missing.
LEGACY_RELEASE_OPENAPI_SHA_ENV_VAR = "GARMIN_COACH_LOOP_RELEASE_OPENAPI_SHA256"

FATIGUE_LEVELS = ("normal", "elevated", "severe", "unknown")

# How long the two short-lived envelopes are good for. The authorize state has to survive
# an athlete reading a consent page; the authorization code only has to survive one
# redirect and the client's immediate token call, and is kept as short as that allows
# (see `issue_access_token` for why the code's lifetime is the replay defence).
AUTHORIZE_STATE_TTL_SECONDS = 600
AUTHORIZATION_CODE_TTL_SECONDS = 60
# How long a CoachContext returned by ``startCoachSession`` stays resolvable by its
# ``context_id`` on ``prepareCoachDecision`` and ``applyCoachDecision`` (issue #355). It
# is held in this process's memory, per owner, and nowhere else: never in the store, an
# export or a log. A redeploy forgets every one of them, the way it already refuses every
# proposal it did not issue, and deleting the account forgets them too.
CONTEXT_RETENTION_SECONDS = 3600
# A client that loops ``startCoachSession`` must not grow that memory without bound.
# The same bound applies per kind of held material (see ``_Held``).
RETAINED_CONTEXTS_PER_OWNER = 4
# Context and prepared transactions share bounded ephemeral storage. A transaction
# holds exact effects, validation metadata and separately bound recovery inputs.
HELD_CONTEXT = "context"
HELD_TRANSACTION = "prepared_transaction"
HELD_SAFETY_REPORT = "safety_report"
# What one session read declared, keyed by the context_id it returned. Not part of
# the CoachContext -- a proposal binds that object's bytes, so nothing may be added to
# it -- and held only so an expansion can tell what the first read already handed
# back. Without it `readCoachEvidence` either resends the plan every time or never.
HELD_SESSION_READ = "session_read"
# First-use notices should not repeat when the training evidence expires. Cap the
# unpersisted owner/origin markers across this process, oldest first.
MAX_PENDING_CLIENT_DISCLOSURES = 1024
# The keys a ``context`` argument may carry and still be a *reference* to a held
# CoachContext rather than one resent whole: the identity block a model can read off the
# top of a response it could not echo (#355, step 3). Any other key present makes it a
# whole context, validated exactly as before.
CONTEXT_REFERENCE_KEYS = frozenset({"schema_version", "context_id", "as_of", "timezone"})

# The browser origins `/mcp` answers to besides its own, before the operator adds any.
# claude.ai is the one first-party connector host this product is actually reached from,
# and a deployment that did not allow it would refuse the client it was built for.
MCP_ALLOWED_ORIGINS: tuple[str, ...] = ("https://claude.ai",)

# Optional identity metadata for known distribution platforms. This is separate from
# MCP_ALLOWED_ORIGINS (DNS-rebinding protection) and never changes admission or OAuth UX.
# Compare canonical origins, not callback paths, so per-instance callback IDs share the
# same telemetry identity. Explicit blocked origins take precedence over this metadata.
TRUSTED_CLIENT_ORIGINS: tuple[str, ...] = (
    "https://claude.ai",
    "https://claude.com",
    "https://chatgpt.com",
)


# The watch data field's four routes. None carries an MCP bearer: a watch asks for a
# pairing code with only a secret of its own, polls with the code and that secret, or
# redeems a code the conversation issued and the athlete pasted into its settings; it
# uploads with the device credential either way issued. They exist only where watch pairing
# does (`GatewayConfig.watch_pairing`); everywhere else they are 404, like any unknown path.
WATCH_PAIRING_PATH = "/v1/watch/pairings"
WATCH_PAIRING_POLL_PATH = "/v1/watch/pairings/poll"
WATCH_PAIRING_REDEEM_PATH = "/v1/watch/pairings/redeem"
LIVE_RUN_PATH = "/v1/live-run/samples"
WATCH_ROUTES: dict[str, tuple[str, str]] = {
    WATCH_PAIRING_PATH: ("POST", "watch_pairing_start"),
    WATCH_PAIRING_POLL_PATH: ("POST", "watch_pairing_poll"),
    WATCH_PAIRING_REDEEM_PATH: ("POST", "watch_pairing_redeem"),
    LIVE_RUN_PATH: ("POST", "live_run_samples"),
}
WATCH_PAIRING_TTL_SECONDS = 600
# A code for the phone settings has to outlast installing the field, finding its settings
# and the watch's next background look, which runs every half hour at the slowest.
WATCH_PHONE_CODE_TTL_SECONDS = 86_400
# How often a watch showing a code asks whether it was said (RFC 8628's `interval`).
WATCH_POLL_INTERVAL_SECONDS = 5
_WATCH_SECRET = re.compile(r"[A-Za-z0-9_-]{32,256}")
# Calls per source address on the routes a caller reaches before it holds a credential,
# and per account on uploads. A watch shows a code for at most ten minutes, polls every
# five seconds and uploads about every five seconds while running; the per-address
# numbers leave room for several watches behind one carrier's shared address.
_WATCH_ADDRESS_LIMITS: dict[str, tuple[int, int]] = {
    "watch_pairing_start": (10, 600),
    "watch_pairing_poll": (60, 60),
    # A watch redeems at most once per background run, five minutes apart at the fastest.
    "watch_pairing_redeem": (10, 600),
    "live_run_samples": (240, 60),
}
_WATCH_UPLOADS_PER_ACCOUNT = (30, 60)
# Codes handed out per ten minutes to everyone together. Asking for one writes a row in
# the identity registry and needs no credential, so the per-address count alone would let
# a caller with many addresses grow the table without end. Only a watch not yet paired
# asks, at most three times each time Run opens; when this is spent, watches wait.
_WATCH_STARTS_OVERALL = (120, 600)
# Redeem attempts per ten minutes from everyone together. The per-address count rests on
# the edge setting `X-Real-IP` (see `_client_address`), so a caller able to vary it is held
# here instead: 120 guesses per ten minutes keeps a live code out of reach at 30**8. A
# watch redeems at most once per background look, five minutes apart at the fastest, so
# 120 is sixty watches pairing in the same ten minutes; when it is spent, a watch gets 429,
# keeps its code and asks again on its next look.
_WATCH_REDEEMS_OVERALL = (120, 600)
# How many codes one account may say per ten minutes. Guessing a code someone else's
# watch shows is already hopeless at 30**8; this keeps it so for a client that loops.
_WATCH_CLAIMS_PER_ACCOUNT = (10, 600)

# What a pairing tells the athlete, written once here rather than by the model.
WATCH_FIELD_SENDS = (
    "While the run's timer is going, about every 5 seconds through Garmin Connect on the "
    "phone: heart rate, cadence, speed, timer, distance, altitude, ascent and descent, "
    "power, and how many workout steps are done; once more when the timer stops, with the "
    "totals at that moment. No location. Nothing is sent without the phone and its "
    "connection."
)
WATCH_RUN_KEPT = (
    "Only the latest run is kept, in this service's memory, until 24 hours after its "
    "last sample or until the next run replaces it; a restart of the service clears it. "
    "It is read to recap that run and is not added to the plan, the training totals or "
    "the data export."
)
WATCH_SWITCH = (
    "To change accounts or coaches, get a new code from the desired coach, paste it into "
    "the field's Pairing code setting and open Run before the next activity. Only older "
    "fields that do not support switching need to be reinstalled to change accounts."
)
WATCH_STOP = (
    "Remove the PacePal Run field from the run's data screens, or uninstall it, to stop "
    "sending. Pairing another watch to this account retires this one. " + WATCH_SWITCH
)
# The field's setting that shows a code on the watch, as the Connect IQ app names it in
# English and in Traditional Chinese. Off by default; the field turns it off once paired.
WATCH_CODE_SETTING = "Show pairing code on the watch (在錶上顯示配對代碼)"
WATCH_CODE_SETTING_WHERE = (
    f"turn on {WATCH_CODE_SETTING} in the field's settings, in the Connect IQ app (the "
    "watch, PacePal Run, Settings) or on the watch from Run's menu"
)
WATCH_PAGE_SETUP = (
    "If PacePal Run is not already on a single-field data page in the watch's Run activity, "
    "add it to one. A multi-field page shows only heart rate. "
)
WATCH_PASTE = (
    "Install the PacePal Run field from the Connect IQ app if it is not on the watch yet. "
    + WATCH_PAGE_SETUP +
    "In the Connect IQ app: the watch, PacePal Run, Settings; paste the code into "
    "Pairing code (配對代碼) and save. An unpaired field can pick it up without Run open. "
    "Before starting the timer, open that page and wait for Full (the account label or "
    "link icon on older builds). The code works "
    "once. Asked for again before a watch uses it, it is the same code, still ending 24 "
    "hours after it was first given. If the field shows \"no\" with the pasted code, it "
    "was not accepted: ask here for a new code and paste that one instead. The watch shows "
    "no code of its own unless asked. To say one here instead, they "
    f"{WATCH_CODE_SETTING_WHERE}, open Run without starting it, and say the code that "
    "appears where pace, time and distance will be."
)
PLUGIN_WATCH_PASTE = (
    "Install or update PacePal Run in Garmin Connect IQ to a version that supports Plugin codes. "
    + WATCH_PAGE_SETUP +
    "In Garmin Connect IQ, open "
    "PacePal Run settings, paste the complete code including P- into Pairing code and save. "
    "The code expires 24 hours after issue and can be redeemed once. The watch sends "
    "subsequent runs only to this Plugin after pairing succeeds. Before starting the timer, "
    "open that page and wait for Plugin."
)
WATCH_CODE_NOT_ACCEPTED = (
    "No pairing waits under this code for this account: mistyped, more than 10 minutes "
    "old, already used, or said first in another conversation. Ask the athlete to open Run "
    "without starting it and read the code the field shows now in place of pace, time and "
    "distance; if it shows a crossed-out link instead, close Run and open it again. A "
    "Full or Plugin marker identifies the paired coach, even with the same email or no "
    "email. Older fields show only the masked address or a link icon. " + WATCH_SWITCH +
    f" If unpaired, {WATCH_CODE_SETTING_WHERE}; or ask for a code here to paste instead."
)


class GatewayConfigError(RuntimeError):
    """The gateway cannot start with the configuration it was given."""


class GatewayError(RuntimeError):
    """One request is refused with an exact status and a machine-readable code.

    ``detail`` is only ever this product's own text (a validation message, a store or
    delivery block). Provider bodies, request payloads and credentials never reach it.

    ``upstream_unauthorized`` marks the one refusal an MCP client can act on by itself:
    the provider rejected this athlete's credential, so re-authorizing is the fix rather
    than a retry. ``CoachGatewayHandler._mcp_tool_call`` is where it is turned into the
    transport-level ``401`` that starts that; ``route`` itself still raises it as the
    ``provider_error`` it is.
    """

    def __init__(
        self,
        status: HTTPStatus | int,
        code: str,
        detail: str | None = None,
        *,
        oauth: bool = False,
        extra: dict[str, Any] | None = None,
        upstream_unauthorized: bool = False,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(f"{int(status)} {code}")
        self.status = int(status)
        self.code = code
        self.detail = detail
        self.oauth = oauth
        self.extra = extra or {}
        self.upstream_unauthorized = upstream_unauthorized
        # Response headers a refusal owes its caller, such as `Retry-After` on a `429`.
        self.headers = dict(headers or {})

    def payload(self) -> dict[str, Any]:
        if self.oauth:
            # RFC 6749 shape. `error` carries the whole contract, and almost every
            # refusal stops there: describing why an authorization or a token exchange
            # failed would describe the athlete's provider account or the state of a
            # flow the caller is not in. The exception is a refusal only a *person* can
            # fix -- registration against an origin this deployment does not trust --
            # where `error_description` is what turns a dead end into an instruction.
            #
            # One field, named here rather than splatting `extra`: every other use of
            # `extra` in this file carries validation reports, plan ids and delivery
            # state, and an OAuth body is not where any of those belong. A future caller
            # that passes one to an OAuth refusal drops it here instead of leaking it.
            description = self.extra.get("error_description")
            return {"error": self.code, **({"error_description": description} if description else {})}
        body: dict[str, Any] = {"status": "blocked", "error": self.code}
        if self.detail:
            body["detail"] = self.detail
        body.update(self.extra)
        return body


class GatewayInternalError(RuntimeError):
    """This code is inconsistent with itself, so no request can be answered from it.

    Distinct from ``GatewayError`` on purpose: that one is a refusal a caller can read
    and act on, this one is a defect nothing outside this process can fix. It carries no
    payload and reaches the client only as the generic ``500`` every unhandled exception
    produces, with the cause in the log rather than in the response.
    """


@dataclass(frozen=True)
class GatewayConfig:
    """Everything the process needs, read once at startup and never re-read per request."""

    state_root: Path
    token_hmac_key: bytes
    intervals_client_id: str
    intervals_client_secret: str
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    # Browser origins this deployment answers `/mcp` from, on top of `MCP_ALLOWED_ORIGINS`
    # and the request's own origin. Normalized at startup so the per-request check is a
    # set membership and never a parse.
    allowed_mcp_origins: tuple[str, ...] = ()
    # Remote callback origins this deployment has verified, on top of
    # `TRUSTED_CLIENT_ORIGINS`. Normalized at startup for the same reason.
    trusted_client_origins: tuple[str, ...] = ()
    # Remote callback origins this deployment refuses outright. Empty on every deployment
    # that has had no reason to fill it.
    blocked_client_origins: tuple[str, ...] = ()
    # The domain-verification token a plugin directory asked this deployment to publish,
    # or `None` while none was. It proves control of the host and carries no authority:
    # it opens nothing, names no athlete, and is public the moment it is served.
    openai_apps_challenge: str | None = None
    release_identity: dict[str, str] | None = None
    deployment_identity: dict[str, str] | None = None
    deployed_git_commit: str | None = None
    startup_drain_seconds: float = 0.0
    product: str = product_identity.DEFAULT_PRODUCT
    # Whether this deployment reads and keeps health data. Separate from `product`, which
    # decides whose records these are, so the switch can move without moving anybody's
    # plan. Unset, it follows the product's default (`product_scope.health_data_default`).
    health_data: bool | None = None

    def __post_init__(self) -> None:
        try:
            product_identity.product_state_root(self.state_root, self.product)
        except product_identity.ProductIdentityError as exc:
            raise GatewayConfigError(str(exc)) from exc
        if self.health_data is None:
            object.__setattr__(
                self, "health_data", product_scope.health_data_default(self.product)
            )

    @property
    def product_state_root(self) -> Path:
        return product_identity.product_state_root(self.state_root, self.product)

    @property
    def watch_pairing(self) -> bool:
        """Whether this deployment can issue a phone code and receive exercise samples."""
        return product_scope.watch_pairing(self.product, bool(self.health_data))

    @property
    def watch_display_pairing(self) -> bool:
        """Watch-displayed codes are requested and polled on the full Coach only."""
        return self.watch_pairing and self.product == "hybrid"

    @property
    def request_event_days(self) -> int:
        """Days of tool-call records kept here (issue #556): 90 on the full product, else 0."""
        return request_events.retention_days(self.product)

    @property
    def request_events_path(self) -> Path:
        return self.product_state_root / request_events.FILE_NAME

    @property
    def identity_db_path(self) -> Path:
        return identity_db_path(self.product_state_root)

    @property
    def intervals_oauth_scopes(self) -> tuple[str, ...]:
        """Permissions this deployment requests; the full product keeps its scopes."""
        return product_profiles.get_profile(self.product).oauth_scopes(self.health_data)

    @property
    def served_version(self) -> str:
        """The version MCP initialize and /readyz state for this deployment's product."""
        return product_profiles.get_profile(self.product).version


def identity_db_path(state_root: Path | str) -> Path:
    """Where one state root keeps its owner registry.

    Named once so an operator command can find the same file the server writes, without
    either of them holding a second copy of the layout.
    """
    return Path(state_root) / IDENTITY_DB_NAME


def gateway_artifact_sha256() -> str:
    """Digest all executed product source, not only this HTTP module.

    ``.md`` as well as ``.py``: ``orchestration.md`` is served verbatim to every MCP
    client that fetches the prompt, so it is code this process runs by another name. A
    digest that covered only the modules would call two gateways identical while they
    told two different stories about when a confirmation is required.
    """
    package = Path(__file__).parent
    return package_artifact_sha256([(path.relative_to(package).as_posix(), path.read_bytes()) for path in package.iterdir() if path.suffix in {".py", ".md"} and path.is_file()])


def _release_variables_predate_the_change(source: dict[str, str]) -> bool:
    """True when the staged release variables are the set this code stopped accepting.

    `openapi_sha256` was replaced by the tool catalogue and Skill digests. A deployment
    whose variables still name it, and name neither replacement, is one half of a release
    rolled without the other -- the ordering failure `/readyz` exists to catch, arriving
    early enough that it refuses to start rather than starting wrong.
    """
    def stated(name: str) -> bool:
        return bool(str(source.get(name, "") or "").strip())

    return stated(LEGACY_RELEASE_OPENAPI_SHA_ENV_VAR) and not (
        stated(RELEASE_TOOL_CATALOGUE_SHA_ENV_VAR) and stated(RELEASE_SKILL_SHA_ENV_VAR)
    )


def _resolve_host(explicit: str | None, source: dict[str, str]) -> str:
    """The bind address: an explicit CLI value, then the environment, then loopback.

    A hosting platform needs ``0.0.0.0`` and has no CLI flag to pass, so it sets
    ``GARMIN_COACH_LOOP_GATEWAY_HOST`` instead; a local operator's explicit ``--host``
    still wins when given, exactly as before this fallback existed.
    """
    if explicit:
        return explicit
    return str(source.get(HOST_ENV_VAR) or "").strip() or DEFAULT_HOST


def _resolve_port(explicit: int | None, source: dict[str, str]) -> int:
    """The port to bind: an explicit CLI value, then the environment, then the default.

    A value that cannot become a valid TCP port is refused the same way every other
    setting in ``load_config`` is -- named, not guessed past -- so a typo'd
    platform-injected port is a refused startup rather than a socket bound to whatever
    ``int()`` happened to produce.
    """
    if explicit is not None:
        raw: Any = explicit
        origin = "--port"
    else:
        raw = str(source.get(PORT_ENV_VAR) or "").strip()
        if not raw:
            return DEFAULT_PORT
        origin = PORT_ENV_VAR
    try:
        port = int(raw)
    except (TypeError, ValueError) as exc:
        raise GatewayConfigError(f"{origin} must be an integer") from exc
    if not 0 < port < 65536:
        raise GatewayConfigError(f"{origin} must be a TCP port between 1 and 65535")
    return port


def _resolve_origin_list(source: dict[str, str], variable: str) -> tuple[str, ...]:
    """One operator-configured origin list, normalized once at startup.

    Comma-separated, and an entry that is not a bare ``scheme://host[:port]`` refuses the
    startup rather than being dropped. An origin allowlist that silently ignored the one
    typo'd entry would be a deployment that looks configured and refuses the client it was
    configured for. The error names the variable and not its value, exactly as the
    required settings above do.
    """
    raw = str(source.get(variable) or "").strip()
    if not raw:
        return ()
    entries = [part.strip() for part in raw.split(",") if part.strip()]
    origins = [_origin(entry) for entry in entries]
    if not entries or any(origin is None for origin in origins):
        raise GatewayConfigError(
            f"{variable} must be a comma-separated list of scheme://host[:port]"
        )
    return tuple(dict.fromkeys(str(origin) for origin in origins))


def load_config(
    env: dict[str, str] | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
) -> GatewayConfig:
    """Build the startup configuration, refusing to run rather than guessing.

    There is deliberately no fallback to ``GARMIN_COACH_LOOP_HOME``: that variable names
    one person's own store, and a server that quietly adopted it would serve every athlete
    out of that one directory. Errors name the missing variable and never its value.

    ``host``/``port`` follow ``_resolve_host``/``_resolve_port``: an explicit value from
    the CLI wins, then ``GARMIN_COACH_LOOP_GATEWAY_HOST``/``_PORT``, then the loopback
    default -- unlike the required variables above, a platform that sets neither is not
    refused, since the loopback default remains a valid, if unreachable-from-outside,
    answer.
    """
    source = os.environ if env is None else env
    missing = [name for name in REQUIRED_ENV_VARS if not str(source.get(name) or "").strip()]
    if missing:
        raise GatewayConfigError(
            "gateway configuration is incomplete; set " + ", ".join(missing)
        )
    key = str(source[TOKEN_HMAC_KEY_ENV_VAR]).strip()
    if len(key) < MIN_HMAC_KEY_CHARACTERS:
        raise GatewayConfigError(
            f"{TOKEN_HMAC_KEY_ENV_VAR} must be at least {MIN_HMAC_KEY_CHARACTERS} characters"
        )
    try:
        state_root = resolve_state_root(str(source[STATE_ROOT_ENV_VAR]).strip())
    except StateStoreError as exc:
        raise GatewayConfigError(f"{STATE_ROOT_ENV_VAR} is unusable: {exc}") from exc
    product = str(source.get(product_identity.PRODUCT_ENV_VAR, product_identity.DEFAULT_PRODUCT)).strip()
    try:
        health_data = product_scope.health_data_setting(
            source.get(product_scope.HEALTH_DATA_ENV_VAR)
        )
    except product_scope.ProductScopeError as exc:
        raise GatewayConfigError(str(exc)) from exc
    try:
        effective_state_root = product_identity.product_state_root(state_root, product)
    except product_identity.ProductIdentityError as exc:
        raise GatewayConfigError(str(exc)) from exc
    raw_release = {
        "release_id": source.get(RELEASE_ID_ENV_VAR, ""),
        "git_commit": source.get(RELEASE_COMMIT_ENV_VAR, ""),
        "instructions_sha256": source.get(RELEASE_INSTRUCTIONS_SHA_ENV_VAR, ""),
        "tool_catalogue_sha256": source.get(RELEASE_TOOL_CATALOGUE_SHA_ENV_VAR, ""),
        "skill_sha256": source.get(RELEASE_SKILL_SHA_ENV_VAR, ""),
        "gateway_domain": source.get(RELEASE_DOMAIN_ENV_VAR, ""),
        "gateway_artifact_sha256": source.get(RELEASE_ARTIFACT_SHA_ENV_VAR, ""),
    }
    present_release = [bool(str(value).strip()) for value in raw_release.values()]
    if any(present_release) and not all(present_release):
        # Which mistake it is, before which field is missing. Variables staged for the
        # release before this change satisfy every name but the two new ones, and a bare
        # "incomplete" sends the operator looking for a typo instead of for the ordering
        # step they skipped.
        if _release_variables_predate_the_change(source):
            raise GatewayConfigError(
                "gateway runtime release variables predate the release-identity change; "
                f"set {RELEASE_TOOL_CATALOGUE_SHA_ENV_VAR} and "
                f"{RELEASE_SKILL_SHA_ENV_VAR} from a bundle built for this commit"
            )
        raise GatewayConfigError("gateway runtime release identity is incomplete")
    try:
        identity = release_identity(raw_release) if all(present_release) else None
    except ReleaseIdentityError as exc:
        if str(exc) == PREDATES_RELEASE_IDENTITY_CHANGE:
            raise GatewayConfigError(
                "gateway runtime release variables predate the release-identity change"
            ) from exc
        raise GatewayConfigError(f"gateway runtime release identity is invalid: {exc}") from exc
    raw_deployment = {
        "environment": source.get(DEPLOYMENT_ENVIRONMENT_ENV_VAR, ""),
        "instance_id": source.get(DEPLOYMENT_INSTANCE_ID_ENV_VAR, ""),
    }
    present_deployment = [
        bool(str(value).strip()) for value in raw_deployment.values()
    ]
    if any(present_deployment) and not all(present_deployment):
        raise GatewayConfigError("gateway runtime deployment identity is incomplete")
    if identity is not None and not all(present_deployment):
        raise GatewayConfigError(
            "gateway runtime deployment identity is required in release mode; set "
            f"{DEPLOYMENT_ENVIRONMENT_ENV_VAR}, {DEPLOYMENT_INSTANCE_ID_ENV_VAR}"
        )
    try:
        deployment = (
            make_deployment_identity(
                resolved_state_root=effective_state_root,
                intervals_client_id=str(source[CLIENT_ID_ENV_VAR]).strip(),
                environment=str(raw_deployment["environment"]),
                instance_id=str(raw_deployment["instance_id"]),
                token_hmac_key=key.encode("utf-8"),
            )
            if all(present_deployment)
            else None
        )
    except ReleaseIdentityError as exc:
        raise GatewayConfigError(
            f"gateway runtime deployment identity is invalid: {exc}"
        ) from exc
    deployed_git_commit = str(source.get(RAILWAY_GIT_COMMIT_ENV_VAR) or "").strip()
    if deployed_git_commit and not re.fullmatch(r"[0-9a-f]{40}", deployed_git_commit):
        raise GatewayConfigError(
            f"{RAILWAY_GIT_COMMIT_ENV_VAR} must be a lowercase 40-character Git commit"
        )
    return GatewayConfig(
        state_root=state_root,
        product=product,
        health_data=health_data,
        token_hmac_key=key.encode("utf-8"),
        intervals_client_id=str(source[CLIENT_ID_ENV_VAR]).strip(),
        intervals_client_secret=str(source[CLIENT_SECRET_ENV_VAR]).strip(),
        host=_resolve_host(host, source),
        port=_resolve_port(port, source),
        allowed_mcp_origins=_resolve_origin_list(source, MCP_ORIGINS_ENV_VAR),
        trusted_client_origins=_resolve_origin_list(
            source, TRUSTED_CLIENT_ORIGINS_ENV_VAR
        ),
        blocked_client_origins=_resolve_origin_list(
            source, BLOCKED_CLIENT_ORIGINS_ENV_VAR
        ),
        openai_apps_challenge=str(
            source.get(OPENAI_APPS_CHALLENGE_ENV_VAR) or ""
        ).strip()
        or None,
        release_identity=identity,
        deployment_identity=deployment,
        deployed_git_commit=deployed_git_commit or None,
        # A platform may briefly overlap old and new processes during a nominally
        # single-replica rolling deploy. Wait past the configured 30-second drain/kill
        # window before treating any predecessor's owner lock as abandoned. Local
        # development has no deployment identity and therefore starts immediately.
        startup_drain_seconds=(
            HOSTED_STARTUP_DRAIN_SECONDS if deployment is not None else 0.0
        ),
    )


# --------------------------------------------------------------------------------------
# Request-shape helpers: every one of them fails closed rather than coercing
# --------------------------------------------------------------------------------------


def _invalid(detail: str) -> GatewayError:
    return GatewayError(HTTPStatus.BAD_REQUEST, "invalid_request", detail)


# Bounds on the framing itself, not only on the body it carries: a size line is a handful
# of hex digits and this product reads no extension or trailer, so anything longer is
# refused rather than buffered. The chunk count bounds the per-chunk interpreter work a
# body of tiny chunks would otherwise cost under one wire budget.
_CHUNK_LINE_LIMIT = 1024
_CHUNK_TRAILER_LIMIT = 32
_CHUNK_COUNT_LIMIT = 65536
# RFC 9112 section 7.1: ``chunk-size [ chunk-ext ] CRLF``. Whitespace may stand only before
# an extension's ``;``; a bare LF is accepted as a line end, as section 2.2 allows.
_CHUNK_SIZE_LINE = re.compile(rb"([0-9A-Fa-f]{1,16})(?:[ \t]*;[^\r\n]*)?\r?\n")


class DeadlineReader:
    """The client's stream, with one total deadline over every read from it.

    A socket timeout bounds a single wait, not a sequence of them: a head or body arriving
    one byte per wait never trips it. So each read here first narrows the socket's timeout
    to whatever is left of the deadline, and reads at most what is already buffered or one
    receive's worth (``read1`` / ``peek``), never a loop inside the buffer that would wait
    again on the old value. A missed deadline raises ``TimeoutError``, as the socket does.
    Every call puts the idle timeout back before it returns, so a response written between
    reads -- the stdlib's own ``send_error`` included -- never runs on a narrowed one.
    """

    def __init__(self, rfile: Any, connection: Any, *, deadline: float, idle: float | None):
        self._rfile = rfile
        self._connection = connection
        self._deadline = deadline
        self._idle = idle

    def _arm(self) -> None:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request read deadline passed")
        self._connection.settimeout(remaining if self._idle is None else min(remaining, self._idle))

    def _disarm(self) -> None:
        try:
            self._connection.settimeout(self._idle)
        except OSError:
            pass

    def read(self, size: int) -> bytes:
        data = bytearray()
        try:
            while len(data) < size:
                self._arm()
                piece = self._rfile.read1(size - len(data))
                if not piece:
                    break
                data += piece
        finally:
            self._disarm()
        return bytes(data)

    def readline(self, limit: int = -1) -> bytes:
        line = bytearray()
        try:
            while limit < 0 or len(line) < limit:
                self._arm()
                buffered = self._rfile.peek(1)
                if limit >= 0:
                    buffered = buffered[: limit - len(line)]
                if not buffered:
                    break
                end = buffered.find(b"\n")
                take = len(buffered) if end < 0 else end + 1
                line += self._rfile.read(take)
                if end >= 0:
                    break
        finally:
            self._disarm()
        return bytes(line)


def read_chunked_body(stream: Any, *, limit: int, drain_limit: int) -> bytes:
    """Decode one ``Transfer-Encoding: chunked`` request body (RFC 9112 section 7.1).

    HTTP/1.1 lets a client send a body without announcing its length, and Railway's edge
    passes such a request through unchanged, so a body read from ``Content-Length`` alone
    arrives here as nothing at all (issue #565). Chunk extensions and trailer fields are
    read past and discarded; nothing this product does depends on either.

    ``limit`` is the most decoded body this route keeps. ``drain_limit`` bounds every byte
    read off the wire -- size lines, extensions, data, line ends and trailers alike -- so
    the budget ``_drain`` spends on a declared length is the same one spent here. A body
    over ``limit`` but within that budget is consumed and answered ``413``, so the client
    reads the answer instead of a connection reset. Malformed framing is a ``400``: once a
    chunk boundary is lost there is no telling where the body ends.
    """
    body = bytearray()
    decoded = 0
    wire = 0

    def too_large() -> GatewayError:
        return GatewayError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload_too_large")

    def read_line(what: str) -> bytes:
        nonlocal wire
        line = stream.readline(_CHUNK_LINE_LIMIT + 1)
        wire += len(line)
        if wire > drain_limit:
            raise too_large()
        if not line.endswith(b"\n"):
            if len(line) > _CHUNK_LINE_LIMIT:
                raise _invalid(f"{what} is too long")
            raise _invalid("request body was truncated")
        return line

    for _ in range(_CHUNK_COUNT_LIMIT + 1):
        match = _CHUNK_SIZE_LINE.fullmatch(read_line("chunk size line"))
        if match is None:
            raise _invalid("chunk size must be hexadecimal")
        size = int(match.group(1), 16)
        if size == 0:
            break
        if wire + size > drain_limit:
            raise too_large()
        keep = decoded + size <= limit
        remaining = size
        while remaining > 0:
            data = stream.read(min(remaining, 65536))
            if not data:
                raise _invalid("request body was truncated")
            if keep:
                body += data
            remaining -= len(data)
            wire += len(data)
        decoded += size
        line_end = stream.readline(3)
        wire += len(line_end)
        if line_end not in (b"\r\n", b"\n"):
            raise _invalid("chunk data must end with CRLF")
    else:
        raise too_large()
    for _ in range(_CHUNK_TRAILER_LIMIT + 1):
        if read_line("trailer field") in (b"\r\n", b"\n"):
            if decoded > limit:
                raise too_large()
            return bytes(body)
    raise _invalid("too many trailer fields")


_READ_RESULT_KINDS = frozenset({"session", "state", "evidence_read"})


def _read_result_context_id(answer: dict[str, Any]) -> str | None:
    value = answer.get("context_id")
    if isinstance(value, str) and value:
        return value
    context = answer.get("context")
    if isinstance(context, dict):
        nested = context.get("context_id")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _refuse_oversized_read(kind: str, answer: dict[str, Any]) -> None:
    """Refuse a read whose serialized client-facing result exceeds 66,000 characters.

    AGENTS.md 6: this is a new blocking path.

    Invariant: a coaching read handed to a client must not exceed
    ``MAX_CLIENT_RESULT_CHARACTERS`` once serialized the way the MCP client
    receives it -- UTF-8 JSON with default separators, after redaction, with
    the envelope, ``context_id``, ``as_of``, ``plan_state`` and every other
    field in. Not the context build, not the projection, not the retained
    snapshot.

    Harm: issue #233 recorded a 77,166-character ``startCoachSession`` past a
    client's per-result limit; the whole result was discarded and the turn
    could not happen. A warning inside that result is discarded with it.
    Truncating evidence to fit was the withdrawn retention-cap in issue #441.

    Why not a narrower capability boundary: ``read: all`` is a legitimate
    request for callers that can accept the bytes (the CLI, committed
    scenario reads). Those call ``start_session`` / ``read_evidence``
    directly and never reach this check. The block is the client-facing
    dispatch.

    Valid workflows: the default today/week read, any named group, and a
    focused session, day or movement. The refusal names those groups and
    focus axes so the next call is the retry, not a guess.

    False-positive cost: an ordinary account's ``all`` still answers when it
    fits. A realistic quality-cadence ``all`` does not, and costs one extra
    tool call -- accepted, and the point.
    """
    if kind not in _READ_RESULT_KINDS or answer.get("status") != "passed":
        return
    if kind == "state" and "context" not in answer:
        return
    projected = mcp_transport.model_facing_read_payload(kind, answer)
    characters = mcp_transport.client_result_characters(projected)
    if characters <= mcp_transport.MAX_CLIENT_RESULT_CHARACTERS:
        return
    detail, extra = mcp_transport.oversized_read_refusal(
        characters=characters, context_id=_read_result_context_id(answer)
    )
    raise GatewayError(
        HTTPStatus.UNPROCESSABLE_ENTITY, "result_too_large", detail, extra=extra
    )


def _object_field(body: dict[str, Any], field: str) -> dict[str, Any]:
    value = body.get(field)
    if not isinstance(value, dict):
        raise _invalid(f"{field} must be a JSON object")
    return value


_CONTEXT_REQUIRED = (
    "context is required: call getCoachState with read first and send the CoachContext it "
    "returns, or -- when "
    'this client cannot resend it -- send context as {"context_id": ...} carrying the '
    "context_id inside that CoachContext; the gateway keeps each CoachContext it "
    f"returned resolvable that way for {CONTEXT_RETENTION_SECONDS // 60} minutes"
)
_CONTEXT_NOT_HELD = (
    "no CoachContext with that context_id is held for this athlete -- it was returned "
    f"more than {CONTEXT_RETENTION_SECONDS // 60} minutes ago, by an earlier deployment, "
    "or not at all; call getCoachState with read and prepare the change against the "
    "CoachContext it returns"
)


def _proposal_key(proposal: str) -> str:
    """The key a previewed change request is held under: the proposal itself, digested."""
    return hashlib.sha256(proposal.encode("utf-8")).hexdigest()


def _context_reference(body: dict[str, Any]) -> str | None:
    """The ``context_id`` a request names in place of a whole CoachContext, if it does.

    A ``context`` made only of identity keys is a reference; one carrying any other key is
    a CoachContext sent whole and is validated as one, exactly as before. An absent
    ``context`` is ``None`` here too -- what absence means differs between preview and
    confirmation, so each route says. A reference that names no id is refused with the
    sentence that says what to send, because the shape is right and only the one value
    a model can read off the response is missing.
    """
    value = body.get("context")
    if not isinstance(value, dict) or not value or not set(value) <= CONTEXT_REFERENCE_KEYS:
        return None
    context_id = value.get("context_id")
    if not isinstance(context_id, str) or not context_id.strip():
        raise _invalid(_CONTEXT_REQUIRED)
    return context_id


def _string_field(body: dict[str, Any], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{field} must be a non-empty string")
    return value


def _integer_field(body: dict[str, Any], field: str) -> int:
    value = body.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"{field} must be an integer")
    return value


def _string_list_field(body: dict[str, Any], field: str) -> list[str]:
    value = body.get(field)
    if not isinstance(value, list) or not value:
        raise _invalid(f"{field} must be a non-empty array of strings")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _invalid(f"{field} must contain only non-empty strings")
    return list(value)


def _optional_bool(body: dict[str, Any], field: str) -> bool | None:
    value = body.get(field)
    if value is None or isinstance(value, bool):
        return value
    raise _invalid(f"{field} must be true, false or null")


def _timezone_override(body: dict[str, Any]) -> str | None:
    """A timezone this one request states, or ``None`` when it states none.

    Absent is not the default: it means "use what this athlete already told us", which
    only the owner's own stored profile can answer. Handing back a default here is how
    a hosted athlete came to live in somebody else's day.
    """
    value = body.get("timezone")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _invalid("timezone must be a non-empty string")
    return value


def _profile_unknowns(profile: dict[str, Any] | None) -> list[str]:
    """What this athlete has not said about themselves that a first plan depends on.

    Only the timezone. It decides which day "today" is and therefore which dates a first
    28 days land on, and nothing in the request or the provider can supply it. Language
    is not here: a plan the athlete cannot read is visibly wrong the moment they see the
    preview, while a timezone that is quietly wrong looks right until a session is a day
    out.

    Stated as an unknown rather than enforced as a requirement. An unknown is what the
    rest of the initialization already uses for a fact nobody measured, and the coach
    reads them all the same way.
    """
    if athlete_evidence.profile_timezone(profile):
        return []
    return [
        "athlete_profile.timezone is not stated; dates are being read in "
        f"{DEFAULT_TIMEZONE}"
    ]


def _unreadable_availability_warnings(request: Any) -> list[str]:
    """Days in a first plan's availability that will not survive the write, said early.

    ``availability.days`` is free prose the coach transcribed, and only the seven English
    weekday names and the seven three-letter tokens parse. "週一晚上", "週一",
    "Monday evening" -- the ordinary transcription in this product's own primary language
    and in ordinary English -- all fail. The write runs after the plan is committed and
    deliberately does not unwind it, so the failure used to surface as a warning the
    athlete only reached *after* confirming: their days were stored as null, and the next
    conversation opened by asking again. Issue #28 exists to stop exactly that.

    So the same parse runs here, where the answer costs nothing: the model re-sends the
    request with `["mon","wed","sat"]` and puts a time of day in the session's
    ``time_window``. The warning names only fields a first plan accepts
    (``plan_init._AVAILABILITY_FIELDS`` is ``days`` and ``equipment``): a model that does
    what it says must not be refused for it. It stays a warning rather than a refusal --
    a first plan is still a correct plan without readable days, and blocking one over a
    transcription would be the shadow coach AGENTS.md 5 forbids. Nothing is guessed at:
    an unrecognised day is named back, never mapped.
    """
    availability = request.get("availability") if isinstance(request, dict) else None
    days = availability.get("days") if isinstance(availability, dict) else None
    if not isinstance(days, list):
        return []
    unreadable = [
        str(day)
        for day in days
        if athlete_evidence.normalize_weekday(day) is None
    ]
    if not unreadable:
        return []
    named = ", ".join(repr(day) for day in unreadable)
    return [
        f"availability.days will not be stored: {named} "
        + ("is not a weekday" if len(unreadable) == 1 else "are not weekdays")
        + " this reads. Send mon, tue, wed, thu, fri, sat, sun (or the full English "
        "names) in availability.days, and put a time of day such as evening in the "
        "session's time_window."
    ]


def _only_fields(body: dict[str, Any], allowed: tuple[str, ...]) -> None:
    """Refuse a body key this route was never taught.

    The athlete-evidence routes store what the model says the athlete said, so a
    misspelled key that was quietly ignored would report success for a statement nothing
    kept. Naming the surplus key is the whole fix.
    """
    unexpected = sorted(set(body) - set(allowed))
    if unexpected:
        raise _invalid(f"unexpected field(s): {', '.join(unexpected)}")


def _red_flag_overrides(raw: Any) -> dict[str, bool | None]:
    """Read one stated ``red_flags`` object, refusing a name or a value with no meaning.

    Only the fields actually sent come back, so each route decides for itself what an
    unstated symptom means there -- ``all_clear`` answers for the rest on a session, and
    nothing answers for them while authoring a first plan. Shared because the athlete's
    vocabulary must not fork: a misspelled symptom has to be refused identically wherever
    they report one, or the same sentence means different things on two routes.
    """
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _invalid("red_flags must be an object")
    stated: dict[str, bool | None] = {}
    for key, value in raw.items():
        if key not in RED_FLAG_FIELDS:
            raise _invalid(f"unknown red flag: {key!r}")
        if value is not None and not isinstance(value, bool):
            raise _invalid(f"red_flags.{key} must be true, false or null")
        stated[key] = value
    return stated


def _refuse_first_plan_fields(body: dict[str, Any], allowed: tuple[str, ...]) -> None:
    """The three things a first-plan confirmation may not carry, wherever it arrives.

    Named here rather than inside `_first_plan_body` because there are two ways into
    `apply_initialization` -- the translation, and the concise proposal-only route -- and
    a guard that lives on one of them is a guard the other does not have. That is not
    hypothetical: the concise route reached the store with a symptom in
    `context.constraints.red_flags`, wrote a plan, and scheduled training for that same
    day.
    """
    for field in ("plan_id", "plan_version"):
        if body.get(field) is not None:
            raise _invalid(
                f"this account has no plan yet, so {field} names one that does not "
                "exist; omit it to author the first plan"
            )
    if body.get("context") is not None:
        raise _invalid(
            "this account has no plan yet, so there is no context to pass back; omit "
            "it, and state today's symptoms in red_flags"
        )
    unexpected = sorted(set(body) - {*allowed, "context"})
    if unexpected:
        raise _invalid("a first plan may not carry " + ", ".join(unexpected))


def _refuse_first_plan_red_flags(body: dict[str, Any]) -> None:
    """Say where a symptom belongs on a route that would otherwise ignore it.

    ``red_flags`` answers for a first plan only. On a change the boundary reads the
    CoachContext, which carries what the athlete told ``start_session`` and which the
    proposal binds -- so a symptom stated here instead would be dropped, and dropping a
    stated symptom silently is the whole defect this field exists to close.

    The value decides, not the key. A model filling every declared property of a schema
    sends ``"red_flags": null``, which states no symptom at all; refusing that would
    refuse the whole week's change over a field the athlete never used. Same reading as
    ``_red_flag_overrides``, where ``None`` is already the empty object.
    """
    if body.get("red_flags") is not None:
        raise _invalid(
            "red_flags states today's symptoms while authoring a first plan; this "
            "account already has one, so report them to startCoachSession and pass the "
            "context it returns back here"
        )


def _context_request(body: dict[str, Any], *, timezone_name: str) -> ContextRequest:
    """Map the athlete-input half of a session request onto the existing ContextRequest.

    Omission stays unknown throughout: no available day list means availability is not
    confirmed, no red flag value means unassessed. Neither becomes a convenient default.

    ``timezone_name`` is already resolved by the caller against this owner's stored
    profile, because this function has no owner to resolve it for.
    """
    red_flags: dict[str, bool | None] = {
        field: (False if body.get("all_clear") is True else None) for field in RED_FLAG_FIELDS
    }
    red_flags.update(_red_flag_overrides(body.get("red_flags")))

    raw_days = body.get("available_days")
    if raw_days is None:
        available_days: list[str] = []
    elif isinstance(raw_days, list) and all(isinstance(day, str) for day in raw_days):
        available_days = [day.strip().lower() for day in raw_days if day.strip()]
    else:
        raise _invalid("available_days must be an array of weekday names")

    session_minutes = body.get("session_minutes", DEFAULT_SESSION_MINUTES)
    if session_minutes is not None and (
        isinstance(session_minutes, bool) or not isinstance(session_minutes, int)
    ):
        raise _invalid("session_minutes must be an integer or null")

    levels: dict[str, str] = {}
    for field in ("leg_fatigue", "soreness"):
        value = body.get(field, "unknown")
        if value not in FATIGUE_LEVELS:
            raise _invalid(f"{field} must be one of {list(FATIGUE_LEVELS)}")
        levels[field] = value

    raw_unknowns = body.get("unknowns") or []
    if not isinstance(raw_unknowns, list) or not all(
        isinstance(item, str) for item in raw_unknowns
    ):
        raise _invalid("unknowns must be an array of strings")

    as_of = body.get("as_of")
    if as_of is not None and not isinstance(as_of, str):
        raise _invalid("as_of must be an ISO-8601 string or null")

    return ContextRequest(
        as_of_raw=as_of,
        timezone_name=timezone_name,
        available_days=available_days,
        session_minutes=session_minutes,
        red_flags=red_flags,
        leg_fatigue=levels["leg_fatigue"],
        soreness=levels["soreness"],
        schedule_changed=_optional_bool(body, "schedule_changed"),
        equipment_changed=_optional_bool(body, "equipment_changed"),
        extra_unknowns=list(raw_unknowns),
    )


def _client_recovery_signals(
    body: dict[str, Any], window: BuildWindow
) -> dict[str, Any] | None:
    """Validate and label recovery readings a client uploaded, whatever their route in.

    The hosted process receives values, never a path -- and never asks how the client came
    by them. An athlete reading a number off their watch face, a pasted export and a
    client that read its own local database all arrive here as the same thing: values plus
    a declared source. What is refused is narrow and unchanged: a path, a credential, a raw
    provider payload, or a figure a model invented rather than observed.

    Structural CoachContext validation is necessary but not sufficient at this trust
    boundary: a client payload also has to describe this session's exact seven-day
    recovery window, carry at most one observed row per day, keep every row inside that
    window, and avoid dressing an all-null row up as an observed day. None of those checks
    interprets whether a reading is good or bad.

    The blocking invariant is narrow: every accepted value must be a finite observation
    in the metric's physical/declared domain, attached to one unique day in this build's
    window. Without it, NaN cannot round-trip as standard JSON and an impossible 101 Body
    Battery can be handed to the coach as measured fact. A warning is insufficient because
    there is no valid observation to reason from; accepting fewer fields or an empty days
    list already preserves the useful partial/unknown workflows. The false-positive cost
    is controlled explicitly: null stays unknown, zero stays an observed zero wherever the
    metric permits it, and no value is classified as good, bad, recovered, or fatigued.
    """
    raw = body.get("recovery_signals")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _invalid("recovery_signals must be a JSON object or null")

    expected_start = window.window_start.isoformat()
    expected_end = window.window_end.isoformat()
    # Window is server-owned. A generic local agent supplies observations; it should not
    # have to know the athlete's stored timezone or reconstruct BuildWindow correctly.
    candidate = {
        "source": raw.get("source"),
        "window_start": expected_start,
        "window_end": expected_end,
        "days": raw.get("days"),
    }
    report = validate_recovery_signals(candidate)
    if report["status"] != "passed":
        raise _invalid("invalid recovery_signals: " + "; ".join(report["errors"]))
    unexpected = sorted(set(raw) - {"source", "days"})
    if unexpected:
        raise _invalid(f"recovery_signals has unexpected field(s): {', '.join(unexpected)}")
    declared_source = str(raw["source"]).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,79}", declared_source):
        raise _invalid(
            "recovery_signals.source must be a short adapter label, not a path, URL, "
            "credential, or free-form note"
        )

    seen: set[str] = set()
    days: list[dict[str, Any]] = []
    if len(candidate["days"]) > 7:
        raise _invalid("recovery_signals.days may contain at most seven days")
    numeric_ranges = {
        "readiness_score": (0.0, 100.0),
        "hrv_7d_avg_ms": (0.0, None),
        "acute_load": (0.0, None),
        "recovery_time_sec": (0.0, None),
        "body_battery_high": (0.0, 100.0),
        "body_battery_low": (0.0, 100.0),
        "avg_stress": (0.0, 100.0),
        "sleep_score": (0.0, 100.0),
        "sleep_duration_sec": (0.0, 86400.0),
        "sleep_history_score": (0.0, 100.0),
        "hrv_last_night_ms": (0.0, None),
        "resting_hr_bpm": (20.0, 150.0),
    }
    # Zero is a real reading for a load, a stress level or a Body Battery, and an
    # impossible one for an HRV average -- no heart produces zero milliseconds of
    # variability, so a zero here is the data source's "nothing recorded" sentinel wearing
    # a number's clothes. Taking it as measured would put a fabricated value in front of
    # the coach; converting it to null quietly would be a correction this product does not
    # make. It is refused by name and by day instead, so the client can fix that one
    # reading and send the day again.
    exclusive_minimum_fields = {"hrv_7d_avg_ms", "hrv_last_night_ms"}
    for index, raw_day in enumerate(candidate["days"]):
        # Structural validation above proved both the object shape and ISO date, and that
        # no key outside the day vocabulary is present. Filling the absent readings with
        # null here is what lets a client send only what it observed while the CoachContext
        # it reaches keeps every key it has always had (issue #187).
        day = {field: raw_day.get(field) for field in RECOVERY_SIGNALS_DAY_FIELDS}
        date_text = day["date"]
        if date_text in seen:
            raise _invalid(f"recovery_signals has duplicate day {date_text}")
        seen.add(date_text)
        if not expected_start <= date_text <= expected_end:
            raise _invalid(
                f"recovery_signals.days[{index}].date must fall inside "
                f"{expected_start}..{expected_end}"
            )
        if not any(value is not None for key, value in day.items() if key != "date"):
            raise _invalid(
                f"recovery_signals.days[{index}] ({date_text}) carries no observed "
                "recovery value"
            )
        for field, (minimum, maximum) in numeric_ranges.items():
            value = day[field]
            if value is None:
                continue
            # The shared structural validator already rejected booleans and strings.
            # Finiteness and metric-domain bounds are upload integrity, not a coaching
            # threshold: they prevent NaN and impossible percentages entering a context.
            try:
                finite = math.isfinite(value)
            except (OverflowError, TypeError, ValueError):
                finite = False
            if not finite:
                raise _invalid(
                    f"recovery_signals.days[{index}].{field} must be finite "
                    f"({date_text})"
                )
            if value < minimum or (field in exclusive_minimum_fields and value == 0):
                operator = (
                    "> 0" if field in exclusive_minimum_fields else f">= {minimum:g}"
                )
                raise _invalid(
                    f"recovery_signals.days[{index}].{field} must be {operator} "
                    f"({date_text})"
                )
            if maximum is not None and value > maximum:
                raise _invalid(
                    f"recovery_signals.days[{index}].{field} must be <= {maximum:g} "
                    f"({date_text})"
                )
        days.append(day)

    # The canonical local extractor emits newest first. Sort rather than making every
    # generic client rediscover that presentation detail; ordering rows changes no fact.
    days.sort(key=lambda item: item["date"], reverse=True)
    source = (
        declared_source
        if declared_source.startswith("client-uploaded:")
        else f"client-uploaded:{declared_source}"
    )
    return {
        "source": source,
        "window_start": expected_start,
        "window_end": expected_end,
        "days": days,
    }


def _bearer_token(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    scheme, _, value = raw.partition(" ")
    if scheme.strip().lower() != "bearer":
        return None
    token = value.strip()
    return token or None


# Why `/mcp` answered `400`, named on the access line (issue #565). The protocol layer's
# own answer quotes the offending input, so neither it nor the request body is ever
# printed; this says which part of the JSON-RPC message was malformed, from a set this
# module closes. A client whose every request is refused otherwise leaves a line that
# says only `400`, and the shape it sends cannot be read back once the request is gone.
MCP_REFUSAL_SHAPES = (
    "empty_body",
    "not_json",
    "batch",
    "not_an_object",
    "jsonrpc_member",
    "response_shape",
    "method_member",
    "params_member",
    "unclassified",
)


def mcp_refusal_shape(body: bytes) -> str:
    """Which part of a ``/mcp`` request the protocol layer refused, from a closed set.

    Called only once that layer has answered ``400``. It reads the request the way a
    single-message JSON-RPC 2.0 validator does and names the first member that fails. A
    body that passes every check here was refused for something this function does not
    look at -- an era's routing header, say -- and reads ``unclassified`` rather than a
    guess. Nothing the body holds is returned, only which rule it broke.
    """
    if not body.strip():
        return "empty_body"
    try:
        message = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return "not_json"
    if isinstance(message, list):
        return "batch"
    if not isinstance(message, dict):
        return "not_an_object"
    if message.get("jsonrpc") != "2.0":
        return "jsonrpc_member"
    if "method" not in message:
        return "response_shape"
    if not isinstance(message["method"], str):
        return "method_member"
    if message.get("params") is not None and not isinstance(message["params"], dict):
        return "params_member"
    return "unclassified"


def normalize_scope_names(raw: Any) -> tuple[str, ...]:
    """Keep only canonical OAuth scope names, never arbitrary provider response text."""
    if not isinstance(raw, str):
        return ()
    names = {part for part in re.split(r"[\s,]+", raw.strip()) if _SCOPE_NAME.fullmatch(part)}
    return tuple(sorted(names))


def _utc_iso(moment: dt.datetime) -> str:
    return (
        moment.astimezone(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# --------------------------------------------------------------------------------------
# OAuth request shapes. Everything here refuses rather than repairs: an authorization
# request is the one place where guessing what the client meant hands somebody a token.
# --------------------------------------------------------------------------------------


# The three spellings of "this machine", and the only hosts a plaintext callback may
# name. Everything else has to be `https`, so a code cannot travel a network in the clear.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _redirect_uri(raw: Any) -> str | None:
    """The one shape of callback this gateway will send an athlete to, or ``None``.

    Only ``http`` and ``https`` are accepted. This value is later sent as a ``Location``
    header, and a scheme like ``javascript:`` or ``data:`` reaching a browser from an
    authorization endpoint is a redirect that executes; a native client with a custom
    scheme is refused rather than accommodated by loosening this. A fragment is refused
    for the same reason the code is never put in one -- the part of a URL a browser keeps
    to itself is not somewhere an authorization response can be checked.

    ``http`` narrows further, to the loopback hosts. A local MCP client receives its code
    on ``127.0.0.1`` and cannot hold a certificate for it, which is the whole reason
    plaintext is allowed here; a plaintext callback on any other host is a code crossing
    a network unencrypted, and no client needs that.

    **The authority has to be one a browser reads the same way this parser does**, and
    that is checked before anything is concluded from the host. Python ends a netloc at
    ``/``, ``?`` or ``#``; a browser also ends it at a backslash. So
    ``https://evil.example\\@127.0.0.1/cb`` is a loopback callback to
    ``urlsplit().hostname`` and a callback to ``evil.example`` to every browser -- which
    made a remote attacker's address read as the athlete's own machine, bypassing the
    blocked list and misreporting the security log's origin in one step.
    ``security_log.redirect_origin`` answers ``None`` for any authority that is not a
    bare ASCII host with a canonical port, which is the whole class: userinfo,
    backslashes, non-ASCII hosts, a port with a leading zero.

    The caller decides what a refusal is called: registration answers RFC 7591's
    ``invalid_redirect_uri`` and the authorization endpoint answers ``invalid_request``.
    """
    value = raw.strip() if isinstance(raw, str) else ""
    if not value:
        return None
    try:
        parsed = urllib.parse.urlsplit(value)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.fragment:
        return None
    if security_log.redirect_origin(value) is None:
        return None
    if parsed.scheme == "http" and (parsed.hostname or "") not in _LOOPBACK_HOSTS:
        return None
    return value


def _is_loopback(parsed: urllib.parse.SplitResult) -> bool:
    return parsed.scheme == "http" and (parsed.hostname or "") in _LOOPBACK_HOSTS


# Identity metadata is separate from admission: valid callbacks are open by default;
# only invalid URLs and explicitly blocked origins are refused (issue #403).
CLIENT_VERIFIED = "verified"
CLIENT_UNVERIFIED = "unverified"
CLIENT_BLOCKED = "blocked"
CLIENT_INVALID = "invalid"

# What the entry-origin column holds for a client nobody has verified. One fixed word
# rather than the origin itself, because an anonymous registration must not be able to
# choose what a bounded column stores (see `_record_entry`).
ENTRY_ORIGIN_UNVERIFIED = "unverified"


def _client_admission(
    redirect_uri: str, *, trusted: frozenset[str], blocked: frozenset[str]
) -> tuple[str, str | None]:
    """Return structural/block status and optional normalized identity metadata.

    Trusted membership never changes admission or the OAuth journey. Canonicalize before
    checking loopback or block membership so browsers and the gateway address one host.
    """
    origin = security_log.redirect_origin(redirect_uri)
    if origin is None:
        return CLIENT_INVALID, None
    # Re-parsed from the normalized value rather than the raw one: it is known to carry no
    # userinfo and no backslash, so its host is unambiguous.
    parsed = urllib.parse.urlsplit(origin)
    if origin in blocked:
        return CLIENT_BLOCKED, origin
    if (parsed.hostname or "") in _LOOPBACK_HOSTS:
        return CLIENT_VERIFIED, None
    if parsed.scheme != "https":
        return CLIENT_INVALID, None
    if origin in trusted:
        return CLIENT_VERIFIED, origin
    return CLIENT_UNVERIFIED, origin


# One registration's bounds. RFC 7591 sets none, and this endpoint answers by sealing
# what was registered *into* the `client_id` it issues -- so an unbounded body becomes an
# unbounded client id that every later authorize request carries and this gateway re-opens
# and re-scans, from one unauthenticated POST (issue #288 item 2). Generous against every
# real connector: the callbacks this product has seen are one or two URIs well under a
# hundred characters each.
MAX_REGISTERED_REDIRECT_URIS = 10
MAX_REGISTERED_REDIRECT_URI_CHARACTERS = 512
MAX_REGISTERED_CLIENT_NAME_CHARACTERS = 256

# The same bounds, stated in bytes, so that reaching them costs a `Content-Length` check
# rather than a parse. The field limits above already keep a sealed `client_id` bounded,
# so what is left is the work of getting there: this endpoint is unauthenticated, and
# under the shared 1 MiB request cap a body may be nearly a megabyte of well-formed JSON
# that is parsed in full and only then refused on its first field. Every registration
# this product has seen is well under a kilobyte, and the widest one this code would
# accept -- ten 512-character URIs and a 256-character name -- is about five and a half.
# Sixteen kibibytes is threefold room over that, and sixty-fourfold below the cap.
#
# Deliberately a per-endpoint cap rather than a lower global one: MCP carries whole
# training histories through the same reader, and 1 MiB there is a floor to hold rather
# than a ceiling to lower (issue #285).
MAX_REGISTRATION_BYTES = 16 * 1024

# What a refused registration is told, keyed by which check refused it. Each is a policy
# statement a person can act on -- the shape a callback must have, the size a registration
# may be, the fact that one origin is refused outright -- and none repeats anything from
# the request. The blocked one deliberately says nothing about why: it is a revocation,
# and whoever it was aimed at does not get to read the evidence back out of it.
_REGISTRATION_REFUSALS: dict[str, str] = {
    security_log.INVALID_REDIRECT_URI: (
        "each redirect_uri must be an https URL, or an http URL on 127.0.0.1, [::1] or "
        "localhost, and must not carry a fragment"
    ),
    security_log.BLOCKED_REDIRECT_ORIGIN: (
        "this deployment does not accept callbacks on that origin"
    ),
    security_log.REGISTRATION_TOO_LARGE: (
        f"a registration may name at most {MAX_REGISTERED_REDIRECT_URIS} redirect_uris of "
        f"at most {MAX_REGISTERED_REDIRECT_URI_CHARACTERS} characters each, and a "
        f"client_name of at most {MAX_REGISTERED_CLIENT_NAME_CHARACTERS} characters"
    ),
}


# RFC 6749 3.1 and 3.2: "Request and response parameters MUST NOT be included more than
# once." Every parameter this gateway acts on is listed, because acting on the first of
# two is how a request means one thing to whatever checked it and another to whatever
# reads it next -- a second `redirect_uri` or `scope` is the whole attack (issue #288
# item 2). Repetition is refused rather than resolved: an ambiguous authorization request
# has no correct reading, only a chosen one.
_SINGLE_VALUED_OAUTH_PARAMETERS = frozenset(
    {
        "client_id",
        "code",
        "code_challenge",
        "code_challenge_method",
        "code_verifier",
        "error",
        "grant_type",
        "redirect_uri",
        "resource",
        "response_type",
        "scope",
        "state",
    }
)


def _single_valued(parsed: dict[str, list[str]]) -> dict[str, str]:
    """Flatten one parsed query or form, refusing a repeated security-critical parameter.

    Refused here rather than in the endpoint that reads it, and with no security event:
    the duplicate may *be* ``client_id``, so there is no unambiguous client to correlate
    an event to, and no hop of the authorization chain has been entered yet. The access
    log still records the refusal.

    ``resource`` is refused too but not as a malformed request -- see below.
    """
    if len(parsed.get("resource") or ()) > 1:
        # The one parameter a specification permits to repeat. RFC 8707 section 2:
        # "Multiple `resource` parameters MAY be used to indicate that the requested
        # token is intended to be used at multiple resources." A client sending two is
        # conforming, so answering `invalid_request` would tell it its request was
        # malformed when the truth is that this deployment protects one resource and
        # cannot issue a token for two. RFC 8707's own code for a target the server will
        # not serve is `invalid_target`, and this is the one OAuth refusal here that says
        # why, because the fix belongs to whoever wrote the client.
        #
        # `resource` stays listed in `_SINGLE_VALUED_OAUTH_PARAMETERS` as well: either
        # check alone refuses it, so deleting one of them degrades the error code rather
        # than silently taking the first of two.
        raise GatewayError(
            HTTPStatus.BAD_REQUEST,
            "invalid_target",
            oauth=True,
            extra={
                "error_description": (
                    "this deployment protects one resource, so a token may name at most one"
                )
            },
        )
    for name in _SINGLE_VALUED_OAUTH_PARAMETERS:
        if len(parsed.get(name, ())) > 1:
            raise GatewayError(HTTPStatus.BAD_REQUEST, "invalid_request", oauth=True)
    return {key: values[0] for key, values in parsed.items() if values}


def _canonical_resource(base_url: str) -> str:
    """The one protected resource this deployment serves, spelled as it publishes it.

    Identical to ``protected_resource_metadata(base_url)["resource"]`` by construction --
    a client that reads the discovery document and echoes what it found back is naming
    this exact string.
    """
    return f"{base_url}{MCP_PATH}"


def _redirect_uri_matches(requested: str, registered: str) -> bool:
    """Does this authorize request name a callback its client actually registered?

    Exact string equality, with one exception the specifications require (RFC 8252 §7.3):
    a local client binds an ephemeral port at the moment it starts listening, so the port
    in its loopback callback is not knowable when it registers. For a loopback ``http``
    URI the port is therefore compared out, and scheme, host, path and query still have to
    agree. Every other URI matches exactly, port included -- a "same host, different port"
    allowance on a public domain would let a service on one port claim another's codes.
    """
    if requested == registered:
        return True
    try:
        wanted = urllib.parse.urlsplit(requested)
        known = urllib.parse.urlsplit(registered)
    except ValueError:
        return False
    if not _is_loopback(wanted) or not _is_loopback(known):
        return False
    return (wanted.hostname, wanted.path, wanted.query) == (
        known.hostname,
        known.path,
        known.query,
    )


def _client_redirect_uri(raw: Any) -> str:
    """``_redirect_uri`` as the authorization endpoint states its refusal."""
    value = _redirect_uri(raw)
    if value is None:
        raise GatewayError(HTTPStatus.BAD_REQUEST, "invalid_request", oauth=True)
    return value


def _with_query(url: str, params: dict[str, str]) -> str:
    """Append parameters to a URL that may already carry some of its own."""
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query.extend(params.items())
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _client_redirect(redirect_uri: str, params: dict[str, str], client_state: str) -> str:
    """Where to send the client back to, with its own ``state`` returned untouched.

    An omitted ``state`` is not echoed as an empty one: a client that sent none reads a
    ``state`` parameter as somebody else's request.
    """
    return _with_query(
        redirect_uri, {**params, **({"state": client_state} if client_state else {})}
    )


def _intervals_scope(requested: Any, *, allowed_scopes: tuple[str, ...] | None = None) -> str:
    """What to ask Intervals for, in the form Intervals reads it.

    The client's own scope request is honoured, but not verbatim: RFC 6749 delimits
    scopes with spaces and Intervals delimits them with commas, so a client that built
    its request from ``scopes_supported`` correctly would otherwise be authorized for
    nothing. ``normalize_scope_names`` accepts either and drops anything that is not a
    scope name, and an empty result falls back to this deployment's allowed scopes.

    **Narrowing only.** The request is intersected with those scopes rather than forwarded:
    a client may ask for less than this product needs -- and then finds out at the first
    call it cannot make -- but it may not ask the athlete to grant more than the coach
    was built to use. Whether the provider would have refused a wider scope anyway is the
    provider's configuration, not this gateway's guarantee, and the athlete's consent
    screen is not the place to discover the difference.
    """
    allowed = INTERVALS_OAUTH_SCOPES if allowed_scopes is None else allowed_scopes
    names = tuple(name for name in normalize_scope_names(requested) if name in allowed)
    return ",".join(names or allowed)


# RFC 7636 4.1: a code verifier is 43 to 128 characters drawn from the unreserved set.
# Checked rather than assumed, because the check is what makes encoding it as ASCII a
# statement about the input instead of a silent edit to it -- see below.
_PKCE_VERIFIER = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")


def _pkce_verified(verifier: Any, challenge: Any) -> bool:
    """RFC 7636 S256: does this verifier hash to the challenge sent at authorize time?

    Base64url without padding, and ``compare_digest`` rather than ``==``, so a wrong
    verifier is refused without the comparison itself saying how nearly it matched.

    The shape is checked before the hash. ``encode("ascii", errors="ignore")`` used to
    drop whatever was not ASCII and hash what remained, which made the verifier this
    server checked a different string from the one the client sent: two verifiers
    differing only outside ASCII hashed identically, and one that was entirely outside it
    hashed the empty string (issue #288 item 2). A value that is not a verifier is now
    refused as one rather than quietly rewritten into one.
    """
    if not isinstance(verifier, str) or not isinstance(challenge, str) or not challenge:
        return False
    if not _PKCE_VERIFIER.fullmatch(verifier):
        return False
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return hmac.compare_digest(computed, challenge)


# --------------------------------------------------------------------------------------
@dataclass(frozen=True)
class BrowserResponse:
    """A browser-facing OAuth redirect."""

    status: HTTPStatus
    location: str

    @classmethod
    def redirect(cls, location: str) -> "BrowserResponse":
        return cls(HTTPStatus.FOUND, location=location)


def _validation_summary(report: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(report, dict):
        return None
    return {
        "status": report.get("status"),
        "errors": list(report.get("errors") or []),
        "warnings": list(report.get("warnings") or []),
    }


def _unresolved_delivery_view(state_dir: Path) -> dict[str, Any] | None:
    """The delivery reservation this store is still holding, if any.

    A new conversation has no memory of the run that left it, so the state has to say so
    itself: without this the only way to learn that Intervals may hold a workout the plan
    does not describe is to attempt a plan change and be refused.

    Reported for *any* open reservation, not only one with outstanding provider effects.
    The fence is keyed on the reservation existing, so a run that died between opening it
    and its first write blocks every PlanState write exactly as hard as one that died
    mid-write -- and a conversation told nothing about it cannot act on either (issue
    #16). ``provider_effects_outstanding`` is what separates the two cases.

    Everything here is this product's own bookkeeping: no provider payload, no
    credential, no path, no owner id.
    """
    attempt = pending_delivery_attempt(state_dir)
    return None if attempt is None else _attempt_view(attempt)


def _attempt_view(attempt: dict[str, Any]) -> dict[str, Any]:
    outstanding = unresolved_delivery_operations(attempt)
    return {
        "attempt_id": attempt["attempt_id"],
        "kind": attempt["kind"],
        "opened_at": attempt["opened_at"],
        "plan_id": attempt["plan_id"],
        "plan_version": attempt["plan_version"],
        "session_ids": list(attempt["session_ids"]),
        "provider_effects_outstanding": bool(outstanding),
        "operations": [
            {
                "session_id": operation["session_id"],
                "operation": operation["operation"],
                "state": operation["state"],
                "external_id": operation["external_id"],
            }
            for operation in outstanding
        ],
        # In the order a conversation should reach for them, and only the ones this
        # reservation can actually take. The first two both finish the approved delivery
        # without a second event, and which is *available* depends on whether this
        # conversation still holds the confirmed set: the one that prepared it does, and
        # a new one does not (issue #272). Clearing finishes nothing and releases the
        # fence, which is why it is last.
        #
        # A withdrawal is offered neither the resume nor the block below, because the
        # route refuses it: recording a withdrawal removes the superseded event id from
        # the session it withdrew, so a partly completed one cannot be re-derived. Naming
        # an action that is certain to be refused is worse than naming one fewer -- a new
        # conversation following it in good faith gets a 400 and has nowhere left to go.
        "next_actions": (
            ["retry_same_set", "resume_by_attempt_id", "clear_delivery_attempt"]
            if attempt["kind"] != "withdrawal"
            else ["retry_same_set", "clear_delivery_attempt"]
        ),
        **(
            {
                "resume": {
                    "call": "prepareWorkoutDelivery",
                    "with": {"resume_attempt_id": attempt["attempt_id"]},
                    "detail": (
                        "derives this reservation's approved set again from the plan it "
                        "is bound to, for a conversation that no longer holds it; "
                        "confirm the preview and the same delivery finishes, without a "
                        "second calendar event"
                    ),
                }
            }
            if attempt["kind"] != "withdrawal"
            else {
                "resume": None,
                "resume_unavailable": (
                    "a withdrawal reservation cannot be re-derived: recording one "
                    "removes the superseded event id from the session it withdrew. "
                    "Preview the sessions that still carry "
                    "execution.superseded_external_id with withdraw: true and confirm "
                    "that set, or clear this reservation once the athlete has checked "
                    "the calendar"
                ),
            }
        ),
    }


def _deferred_reconciliation(unresolved: dict[str, Any]) -> dict[str, Any]:
    """Reconciliation deliberately not run, because running it would write.

    Every reconciliation entry is an ``apply_decision`` commit, and PlanState writes are
    fenced while a delivery reservation is open. Attempting one anyway turned the *read*
    path into a refusal for the one athlete who most needed to read their state: the
    session failed outright whenever a matched actual happened to be waiting.

    So the write is skipped and the omission is stated. It is not reported as "nothing to
    reconcile": no proposal was computed, so this response knows of no completed session
    and claims none (AGENTS.md 3).
    """
    return {
        "status": "deferred",
        "applied": [],
        "reason": "unresolved_delivery_attempt",
        "attempt_id": unresolved["attempt_id"],
        "detail": (
            "planned-versus-actual reconciliation writes PlanState, which is fenced "
            "while this delivery reservation is open; a session that was trained may "
            "therefore still read as planned until the reservation is resolved"
        ),
    }


def _calendar_disagreements(plan: dict[str, Any], today: str | None) -> list[dict[str, Any]]:
    """The days whose Intervals entry no longer says what the plan says.

    A confirmed change to a session that was already delivered leaves the athlete holding
    two answers for one day: the plan, and the workout still on their watch. The product
    has always recorded that -- `delivery_state` back to `not_published`,
    `superseded_external_id` keeping the event -- as one field among six on one session
    among seven. Read that way it is bookkeeping. Said as a list of days, it is the thing
    the athlete needs to hear in the turn that created it, because the next time they see
    it is on the day, on the watch, at the start line.

    Only days that can still mislead them. A day already trained has its answer, and a day
    already past is a record rather than an instruction -- the product deliberately never
    removes it. Today counts as ahead until something has been trained against it.

    ``resolution`` is which way the calendar comes back in line, and it follows from the
    session itself: content that can be published overwrites the entry in place, and
    content that cannot -- a rest day -- leaves withdrawal as the only route.
    """
    rows: list[dict[str, Any]] = []
    for session in (plan.get("week") or {}).get("sessions", []):
        if not isinstance(session, dict):
            continue
        execution = session.get("execution") if isinstance(session.get("execution"), dict) else {}
        scheduled = str(session.get("scheduled_date") or "")
        if not execution.get("superseded_external_id"):
            continue
        if today is not None and scheduled < today:
            continue
        if session.get("match_status") not in ACTIONABLE_MATCH_STATUSES:
            continue
        rows.append(
            {
                "session_id": session.get("session_id"),
                "scheduled_date": session.get("scheduled_date"),
                "resolution": (
                    "deliver_replacement"
                    if execution.get("publish_supported")
                    else "withdraw"
                ),
            }
        )
    return rows


def _guidance_already_held(text: str) -> str:
    """What replaces the training judgment for a conversation that already has it.

    Ten thousand characters, identical on every ``startCoachSession``, is the largest
    repeated thing in a coaching conversation: five turns pay for it five times, and four
    of those copies say exactly what the first one said (issue #250). The figure is not
    restated as a number here because it moves whenever the judgment does. It cannot move to the served
    ``instructions`` -- claude.ai discards that field, which is why it is in the response
    at all -- so what is left is not sending the same bytes twice to a conversation that
    already has them.

    Only the model can know whether it still has them, so only the model says so, and the
    default is to send the text. A sentence rather than an omitted field: a missing
    ``coaching_guidance`` reads as "this release has none", and the digest lets a model
    that kept the text tell whether the copy it kept is still the current one.
    """
    return (
        "Unchanged from the coaching_guidance already in this conversation "
        f"(sha256 {guidance_digest(text)}). Coach from that. If it is no longer in "
        "front of you, read again without guidance_received."
    )


def guidance_digest(text: str) -> str:
    """The short digest naming one version of the training judgment.

    Twelve hex characters, the same value whether it is stated beside the full text or
    quoted back in place of it. That is what makes the comparison possible at all: a
    conversation that only ever saw the text, and only ever got a digest for the copy it
    was told to keep, has nothing to check the copy against.
    """
    return sha256_text(text)[:12]


def _guidance_has_changed(text: str) -> str:
    """What replaces the naming when the held copy is a different release's.

    The dangerous case, and the reason the digest travels in both directions. A model
    holding the previous release's judgment and told only "unchanged from what you have"
    would coach from text this deployment has replaced -- silently, and for the whole
    conversation. So a digest that does not match is answered with the current text and
    a sentence saying which one to use.
    """
    return (
        "The coaching_guidance in this conversation is from an earlier release and has "
        f"been replaced. Coach from the text below (sha256 {guidance_digest(text)}), "
        "not from the copy you were holding.\n\n"
    ) + text


def _guidance_answer(
    judgment: str, received: bool, held_digest: str | None
) -> dict[str, Any]:
    """``coaching_guidance`` and the digest that names it, for one read.

    The answer depends on what the caller can identify as held:

    * nothing claimed -- the full text, plus the digest to quote back later;
    * claimed but unnamed -- unverified, with the current digest for comparison;
    * claimed and named as this text -- the naming sentence;
    * claimed and named as something else -- the full text, saying it was replaced.

    The digest ships with the full text on purpose. Before this, the only place it
    appeared was inside the sentence that *replaced* the text, so the model was asked to
    verify a copy against a value it had never been given.
    """
    digest = guidance_digest(judgment)
    if not received:
        return {"coaching_guidance": judgment, "guidance_digest": digest}
    if not held_digest:
        return {
            "coaching_guidance": (
                "The held coaching_guidance is unverified: no guidance_digest was "
                f"supplied. Current sha256 {digest}. Compare with the earlier "
                "response; if its digest differs or is unavailable, call "
                "startCoachSession without guidance_received for the current text."
            ),
            "guidance_digest": digest,
        }
    # A first-plan conversation can hold this same judgment plus the empty-account
    # paragraph. Once that paragraph no longer applies, its removal is not a release
    # change. Compare with the current text composed the same way it was sent: a real
    # change to the judgment still matches neither digest. Keep hashing the full text
    # we send, including the paragraph when present, so existing receipts remain valid.
    if held_digest and held_digest not in {
        digest,
        guidance_digest(f"{judgment}\n\n{_EMPTY_ACCOUNT_GUIDANCE}"),
    }:
        return {
            "coaching_guidance": _guidance_has_changed(judgment),
            "guidance_digest": digest,
        }
    return {
        "coaching_guidance": _guidance_already_held(judgment),
        "guidance_digest": digest,
    }


def _plan_already_held(version: int) -> str:
    """What replaces ``current_plan`` for a conversation that already holds this version.

    The same bargain as the guidance: a plan the model was handed one turn ago is not
    re-sent unchanged (issue #654). The version is the plan's identity -- every commit,
    reconciliation included, moves it -- so a held version that still matches is the same
    plan byte for byte, and one that does not is answered with the plan in full.
    """
    return (
        f"Unchanged from plan_version {version}, already in this conversation. Coach "
        "from that copy. If it is no longer in front of you, read again without "
        "plan_version_held."
    )


def session_response(
    *,
    context: dict[str, Any],
    groups: tuple[str, ...],
    plan: dict[str, Any],
    plan_id: str,
    plan_version: int,
    validation: dict[str, Any] | None,
    today: str | None,
    unresolved: dict[str, Any] | None,
    reconciliation: dict[str, Any] | None,
    judgment: str,
    guidance_received: bool,
    held_digest: str | None,
    plan_version_held: int | None,
) -> dict[str, Any]:
    """What a coaching read hands the model once a plan exists, envelope aside.

    One function so the budget test measures the response a client receives rather
    than a part of it (issue #654): the context-only ceilings passed while the whole
    result grew past what a client accepts.
    """
    view, index = context_view.project_context(context, groups)
    plan_state: dict[str, Any] = {
        "present": True,
        "plan_id": plan_id,
        "plan_version": plan_version,
    }
    carried = context_view.plan_is_read(groups)
    if carried and plan_version_held == plan_version:
        plan_state["current_plan_held"] = _plan_already_held(plan_version)
    elif carried:
        plan_state["current_plan"] = plan
    else:
        # A turn correcting something the athlete stated does not read every session
        # of the cycle to do it. The plan is still named, and its week summarized, so
        # the coach can say what the correction relates to -- and one more read hands
        # back the whole of it.
        plan_state.update(_plan_summary(plan))
    return {
        "context_id": context.get("context_id"),
        "plan_state": plan_state,
        "context": view,
        **({"evidence_index": index} if index is not None else {}),
        "validation": _validation_summary(validation),
        # `unknowns` is a core field, so `context` already carries it on every read of
        # this branch; a second top-level copy was the same list twice (issue #654). The
        # no-plan branch has no context and keeps its own.
        "delivery": {
            **_delivery_view(plan, today, sessions=not carried),
            "unresolved_delivery": unresolved,
        },
        "reconciliation": reconciliation,
        **_guidance_answer(judgment, guidance_received, held_digest),
    }


def _plan_summary(plan: dict[str, Any]) -> dict[str, Any]:
    """The plan named rather than carried: its cycle, its week and its goal.

    Two readers want this shape. A status check wants it because a summary is what a
    status check is, and a coaching turn that is only correcting a stored record wants it
    because the whole PlanState is 8 KB of sessions that turn will not read (issue #250).
    One shape rather than two, so the second reader cannot drift into a third answer to
    "what plan is this".
    """
    cycle = plan.get("cycle") or {}
    week = plan.get("week") or {}
    return {
        "cycle": {
            "start": cycle.get("start"),
            "end": cycle.get("end"),
            # The three remaining weeks this cycle has outlined, never sessions to
            # deliver -- plan.week is the only week with anything actionable in it.
            "outlook_weeks": len(cycle.get("outlook") or []),
        },
        "week": {
            "start": week.get("start"),
            "intent": week.get("intent"),
            "session_count": len(week.get("sessions") or []),
        },
        "goal": plan.get("goal"),
    }


def _delivery_view(
    plan: dict[str, Any], today: str | None = None, *, sessions: bool = True
) -> dict[str, Any]:
    """Observable delivery state per session -- what the product can actually see.

    ``sessions=False`` when the same response carries the plan itself, or names a copy
    the conversation already holds: every per-session value below is read straight off
    ``plan.week.sessions[].execution`` and ``match_status``, so the list was the week's
    delivery fields a second time (issue #654). What the plan does not say -- the
    deployment's furthest observable state and any calendar disagreement -- stays.
    """
    rows = [
        {
            "session_id": session.get("session_id"),
            "scheduled_date": session.get("scheduled_date"),
            "sport": session.get("sport"),
            "match_status": session.get("match_status"),
            "publish_supported": (session.get("execution") or {}).get("publish_supported"),
            "delivery_state": (session.get("execution") or {}).get("delivery_state"),
            "external_id": (session.get("execution") or {}).get("external_id"),
            # An event a confirmed change left on the calendar. Reported because the
            # session reads as not_published while Intervals still shows the athlete the
            # workout it superseded (archived issue #113).
            "superseded_external_id": (session.get("execution") or {}).get(
                "superseded_external_id"
            ),
        }
        for session in (plan.get("week") or {}).get("sessions", [])
        if isinstance(session, dict)
    ] if sessions else None
    view: dict[str, Any] = {"max_delivery_state": MAX_DELIVERY_STATE}
    if rows is not None:
        view["sessions"] = rows
    # Present only when there is one. A list of exceptions that is empty on almost every
    # turn is a line the coach reads for nothing, and the two readings a caller could
    # want -- absent and empty -- say the same thing: no day disagrees.
    disagreements = _calendar_disagreements(plan, today)
    if disagreements:
        view["calendar_disagreements"] = disagreements
    return view


# What a stored-state read can never know, because ``get_state`` makes no provider call
# and applies no reconciliation: it answers "what does the store hold right now", not
# "is that still true on Intervals" -- ``start_session`` is the route that can answer
# that one, and it is the reason the two routes both exist.
STATE_READ_UNKNOWNS: tuple[str, ...] = (
    "freshness of provider evidence against Intervals -- this call made no provider "
    "request and applied no reconciliation",
    "today's athlete-reported status (red flags, soreness, availability) -- call "
    "startCoachSession to report it",
)

# The same read on an account with no plan. There is no stored evidence whose freshness
# could be in doubt, so the first entry above says nothing; what this read does not hold
# is the training Intervals already has, which is what a first plan is built from. Without
# saying so, a status check on a new account answered "no plan" and the coach went on to
# ask the athlete how far they run each week -- a figure their watch had already sent
# (issue #553).
NO_PLAN_STATE_READ_UNKNOWNS: tuple[str, ...] = (
    "the athlete's training history -- this call made no Intervals request, so it holds "
    "none of what their device has already recorded there; startCoachSession reads it, "
    "and a first plan starts from that read",
    STATE_READ_UNKNOWNS[1],
)


# The two confirmations whose proposal is refused outright when the build moves under
# it. Both write something no later call can undo -- an erasure, and the first plan of an
# account -- so a preview one build computed is not confirmed by another, whatever the
# two would have produced. Warm decisions and delivery instead validate the signed
# frozen effects under their existing evidence and commit rules.
_RELEASE_BOUND_KINDS = frozenset({"deletion", "initialization"})

# The keys of a prepare response that a refusal carrying one must not restate: `status`
# would overwrite the refusal's own, and the envelope is already on the response this
# rides in.
_PREPARE_ECHO_OMITTED = frozenset({"status", "api_version", "generated_at"})


# A CoachContext states two different things at once: what the athlete's situation is,
# and when this reading of it was taken. Only the first is evidence. `context_id` is
# derived from `as_of`, and every source entry restates that same instant in
# `observed_at`, so all of them move on every build whether or not one fact did -- which
# is why a confirmation cannot be checked by hashing the context whole.
_READING_STAMP_FIELDS = ("context_id", "as_of")


def _without_reading_stamp(context: dict[str, Any]) -> dict[str, Any]:
    """One context with the timestamps of the reading itself taken out."""
    trimmed = {
        key: value for key, value in context.items() if key not in _READING_STAMP_FIELDS
    }
    if "sources" in context:
        trimmed["sources"] = [
            {key: value for key, value in source.items() if key != "observed_at"}
            if isinstance(source, dict)
            else source
            for source in (context.get("sources") or [])
        ]
    return trimmed


def _evidence_digest(context: dict[str, Any]) -> str:
    """What this context says the athlete's situation is, stated as one value.

    This is the check `PROPOSAL_TTL_SECONDS` was standing in for (issue #358). A
    confirmation is safe when the evidence behind it has not moved and unsafe when it
    has, and neither of those is a question about elapsed time: two builds an hour apart
    over an unchanged account produce the same digest, and two builds a minute apart with
    a reported symptom in between do not.
    """
    return canonical_hash(_without_reading_stamp(context))


def _moved_evidence(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Which groups of the context differ, named and not interpreted.

    A list of field names is the most a refusal can honestly say. That `recent_actuals`
    moved is a fact; what it means for this week is the next turn's coaching judgment,
    and naming a cause here would be this module making one.
    """
    before_trimmed = _without_reading_stamp(before)
    after_trimmed = _without_reading_stamp(after)
    return [
        name
        for name in sorted(set(before_trimmed) | set(after_trimmed))
        if canonical_hash(before_trimmed.get(name)) != canonical_hash(after_trimmed.get(name))
    ]


def _request_from_context(
    context: dict[str, Any], *, timezone_name: str
) -> ContextRequest:
    """The athlete inputs of one build, read back off the context it produced.

    A confirmation carries no availability, red flags or fatigue levels -- those were
    stated on the session that built the context, and its `constraints` is the only
    record of them that outlives that call. Rebuilding from the confirmation's own body
    instead would silently answer as though the athlete had said none of it.

    `available_days` comes back only when the context says the request is where it came
    from. Stored availability is a standing statement the next build reads again on its
    own, and replaying it as this turn's would relabel `availability_source` and outrank
    anything the athlete has said since.
    """
    constraints = context.get("constraints") or {}
    stated_red_flags = constraints.get("red_flags") or {}
    from_request = constraints.get("availability_source") == "request"
    return ContextRequest(
        # Now, not the instant the preview was built: the point of this build is to read
        # what is true at the moment of the confirmation.
        as_of_raw=None,
        timezone_name=timezone_name,
        available_days=(
            list(constraints.get("available_days") or []) if from_request else []
        ),
        session_minutes=constraints.get("session_minutes"),
        red_flags={field: stated_red_flags.get(field) for field in RED_FLAG_FIELDS},
        leg_fatigue=constraints.get("leg_fatigue") or "unknown",
        soreness=constraints.get("soreness") or "unknown",
        schedule_changed=constraints.get("schedule_changed"),
        equipment_changed=constraints.get("equipment_changed"),
        # The context's own `unknowns` is the merged list, derived entries included.
        # Feeding it back in would report every one of them twice.
        extra_unknowns=[],
    )


def _carried_recovery_signals(
    context: dict[str, Any], window: BuildWindow
) -> tuple[dict[str, Any] | None, str | None]:
    """The recovery readings stated for the preview, if this build's week is still theirs.

    A hosted athlete's recovery evidence is what they said in the conversation, and the
    server holds it nowhere but the context that was built from it. Dropping it on a
    rebuild would lose the only recovery evidence they have; carrying it into a week it
    does not describe would report last week's numbers as this week's. So it travels
    while the window matches and is named as dropped when it does not.

    That reasoning is about *stated* readings, and since #358 this container has a second
    origin that needs none of it: the provider's own wellness read, which the rebuild
    makes for itself over the cycle window. Carrying one of those would be wrong twice --
    it would win over the fresher rows the rebuild just read, so a recovery change could
    never appear in the comparison this rebuild exists to make, and its declared window is
    the 42-day span, which can never equal the 7-day one below, so every confirmation
    would tell the athlete to state numbers again that they never stated. The gateway
    labels every upload it accepts (``client-uploaded:``), so the two are told apart by
    what the group says it is rather than by arithmetic on its window.
    """
    signals = context.get("recovery_signals")
    if not isinstance(signals, dict):
        return None, None
    source = signals.get("source")
    # ``in``, not ``startswith``: since issue #364 one group can hold both origins at once
    # -- the provider's rows for the days it answered, the athlete's for the days they
    # named -- and its source names both. A merged group still carries readings that live
    # nowhere else (the ten a hosted upload may state and this store does not keep), so it
    # travels for the same reason a pure upload does.
    if not (isinstance(source, str) and "client-uploaded:" in source):
        return None, None
    if signals.get("window_end") == window.window_end.isoformat() and signals.get(
        "window_start"
    ) in (window.window_start.isoformat(), window.window28_start.isoformat()):
        return signals, None
    return None, (
        "the recovery readings stated for the previous preview cover "
        f"{signals.get('window_start')} to {signals.get('window_end')}, which is no "
        "longer this build's week; state them again to have them read"
    )


def _decision_claims(
    *,
    owner: str,
    context: dict[str, Any],
    plan_id: str,
    base_version: int,
    before_plan: dict[str, Any],
    after_plan: dict[str, Any],
    decision_event: dict[str, Any],
    preview: dict[str, Any],
    confirmation_required: bool,
) -> dict[str, Any]:
    """State everything one confirmation of a plan change actually represents.

    Each claim is a thing that must not move between preview and commit: the athlete it
    was issued to, the evidence they were reasoning from, the plan it was computed
    against, and the exact two artifacts it projected to. Binding the plan and event alone
    left the server able to validate a *different* context at apply time and unable to
    prove it was the one the athlete saw.

    ``base_version`` and ``before_hash`` are both here, and they are not the same claim.
    The version stops a proposal prepared against v3 from being replayed onto v4. It
    cannot stop a *different* plan from standing at v3: ``restore-store`` opens the
    snapshot it restores from without ever comparing that snapshot's history against the
    destination's, and ``adopt-owner-store --mode copy`` permits a divergent fork on
    purpose. So the whole plan is hashed, which covers every field of it rather than the
    three projections a resent context happens to be compared against -- a fork differing
    only in a session's ``purpose``, ``fallback``, ``prescription``, ``priority`` or
    ``plan.steps`` moves none of those three, and moves ``after_hash`` only when the
    change request does not overwrite the field it differs in.

    ``preview_hash`` binds the words rather than the artifacts. The two hashes above
    cover what would be written; nothing covered what the athlete read, so a build that
    changed only how a session renders could commit artifacts identical to the approved
    ones under prose the athlete never saw. Binding it is what lets ``_open_proposal``
    retain a plan change across a build change: apply verifies and commits those
    frozen plan, event and preview bindings without invoking a new projection.

    ``evidence_digest`` is what replaced the clock. ``context_hash`` covers the context
    exactly, timestamps included, so it can say whether this is the same reading but
    never whether it is the same situation. The digest answers the second question, which
    is the one a confirmation actually turns on.

    The comparison itself deliberately does not happen here or anywhere else in this
    module: see ``store.apply_confirmed_decision``, which makes it under the same
    exclusive lock that reads the head it is comparing.
    """
    context_id = context.get("context_id")
    return {
        "kind": "decision",
        "owner": owner,
        "context_id": context_id if isinstance(context_id, str) else None,
        "context_hash": canonical_hash(context),
        "evidence_digest": _evidence_digest(context),
        "plan_id": plan_id,
        "base_version": base_version,
        "before_hash": canonical_hash(before_plan),
        "after_hash": canonical_hash(after_plan),
        "event_hash": canonical_hash(decision_event),
        "preview_hash": canonical_hash(preview),
        "confirmation_required": confirmation_required,
    }


def _initialization_claims(*, owner: str, initial_plan: dict[str, Any]) -> dict[str, Any]:
    """Bind a first plan to the athlete it is for and to the exact bytes previewed.

    A first plan has no base version and no context to bind to -- there is nothing before
    it -- so its own content and its owner are the whole binding. ``kind`` keeps it from
    ever being read as a decision proposal.
    """
    return {
        "kind": "initialization",
        "owner": owner,
        "plan_hash": canonical_hash(initial_plan),
    }


# Onboarding research (2026-08-22/23) named the biggest controllable break in the
# new-athlete funnel: an Intervals account freshly authorized and still empty got the
# same first-plan questionnaire as an account with months of history, and whether the
# athlete was ever told where to get their history in front of the coach depended on
# whether that one conversation's model happened to think of it (issue #225).
#
# Appended to ``coaching_guidance`` in ``start_session`` rather than folded into
# ``hybrid_training.md``: that file's text rides the same field on every turn,
# established accounts included, and this paragraph must appear on none of them.
# Kept out of ``pre_plan_observations`` and ``unknowns`` too -- both are read as data
# about the account, and this is an instruction about what to say, which is exactly
# what ``coaching_guidance`` already carries.
_EMPTY_ACCOUNT_GUIDANCE = (
    "## New account, no activity evidence yet\n\n"
    "Nothing from Intervals and nothing self-reported: say so as their guide, not "
    "with more questions. Tell them where to go -- in Intervals.icu, Settings → "
    "Connections, connect the watch or training app that already holds their history; "
    "for a Garmin watch, Upload planned workouts on the same page is what carries "
    "delivered sessions to it. The step-by-step page is "
    "https://paceandstaystrong.com/#connect-device (Traditional Chinese: "
    "https://paceandstaystrong.com/zh/#connect-device); give them the link. Then say "
    "what happens next: historical activity backfills into Intervals on its own, and "
    "the next `startCoachSession` reads it as a real baseline instead of nothing. "
    "Mention the alternative once: handing a CSV, Apple Health export, or `.fit` file "
    "here goes straight through `importAthleteHistory`. Do not invent how long "
    "backfill takes, and do not dump setup detail or a capability list beyond this."
)


# The two provider answers that mean "this credential was refused" rather than "this
# request had a bad minute". Spelled once, and read by the pre-plan activity read: the
# ``_dispatch`` handler already distinguishes the same pair on its way out, and the two
# have to agree about which statuses the athlete can fix or an account with no plan
# reports as an outage what an account with a plan reports as a reconnect.
_CREDENTIAL_REFUSED = frozenset({HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN})


def _no_activity_evidence(observations: dict[str, Any]) -> bool:
    """True when a pre-plan read found no activity anywhere it looked.

    Both halves have to agree. A provider read that never completed
    (``recent_training`` is ``None`` -- see ``_pre_plan_observations``) is a read that
    did not happen, not evidence of an empty account: guessing "empty" from a failure
    would be as wrong as guessing "trained" (AGENTS.md 3), so a failed read reports
    neither. ``athlete_evidence`` can hold a goal or a preference with no activity in
    it at all, so only its own two activity-shaped rows -- a self-reported session or
    a self-reported lift -- count against "no activity evidence" here.
    """
    recent_training = observations.get("recent_training")
    if recent_training is None or recent_training.get("recent_actuals"):
        return False
    evidence = observations.get("athlete_evidence")
    if evidence and (evidence.get("reported_activities") or evidence.get("strength_reports")):
        return False
    return True


# The first-plan offer on a no-plan answer (issue #578). A new account's first reply used
# to end in two to five open questions, and every external account that never got a plan
# stopped right there. Where the athlete's own training is visible, the coach drafts the
# first plan from it as a recommendation and the athlete changes it from the preview.
# Where the read succeeded and nothing is on record, it drafts a conservative one and
# says why, beside where to connect the watch (``_EMPTY_ACCOUNT_GUIDANCE``). Where the
# read failed or was not made, nothing is known either way (AGENTS.md 3), so the athlete
# answers in one line. A goal or training days the athlete states still wins, and
# nothing is written before the one confirmation.
#
# A field on the answer rather than a sentence in ``orchestration.md``: claude.ai drops
# server instructions, so the tool result is the only text every client's model reads on
# this turn -- and it is read only on this turn, so no later turn pays for it.
#
# English on purpose: the model relays the replies in the athlete's own language.
# A claude.ai run on 1.4.16 (2026-12-02) drafted a first plan and told the athlete
# confirming would not send it to the calendar, so the week reached the calendar only after
# two more messages and four more tool calls. The draft says what confirming does.
_FIRST_PLAN_CALENDAR = (
    "Confirming that preview also puts this week's remaining sessions on their calendar: leave "
    "publish_new_workouts out unless they say not to send."
)
_FIRST_PLAN_REPLIES = {
    "keep_current_rhythm": "Keep my current rhythm for now",
    "goal": "I'm training for <race or distance> by <date>",
    "training_days": "I can train on <days>",
}
_FIRST_PLAN_DRAFT = (
    "Answer their question first. Ask for what is missing as replies they can send -- "
    "their answers are what make the plan theirs -- and in this same reply draft the "
    "first plan from their recent training, however little there is, as a default they "
    "can try now: say that it is one and show its preview. " + _FIRST_PLAN_CALENDAR
)
_FIRST_PLAN_DRAFT_NOTHING_ON_RECORD = (
    "Answer their question first. Nothing is on record yet, so in the same reply as where "
    "to connect their watch, ask for what is missing as replies they can send, and draft "
    "a conservative first plan as a default they can try now -- say it is conservative "
    "because nothing is on record -- and show its preview. " + _FIRST_PLAN_CALENDAR
)
_FIRST_PLAN_ASK = (
    "Answer their question first, then offer replies as one-line answers they can send "
    "back. A goal or days counts once the athlete sends one; until then neither is "
    "filled in."
)
# The status and permission reads make no activity read. A claude.ai run on 1.4.17
# (2026-12-02) answered 「用 Long Run Hybrid Coach 幫我排訓練課表」 with getCoachState
# alone and ended in questions. The owner's rule: the best guidance is the athlete giving
# their own answers, and a default plan beside the questions is what lets them try one
# now. So these reads send the model to the read that drafts it.
_FIRST_PLAN_READ_TRAINING = (
    "Answer their question first. If they asked for a plan or what to train, call "
    'getCoachState with read ["today", "week"] in this same turn: this answer did not read their training, and '
    "that call does and says how to ask for what is missing beside a default first plan "
    "they can try. Otherwise offer replies as one-line answers they can send back."
)


def _training_seen(observations: dict[str, Any]) -> bool:
    """True when a pre-plan read holds at least one session a rhythm can be kept from.

    Narrower than ``not _no_activity_evidence``: a provider read that failed is not an
    empty account, and it is not a rhythm either, so there is nothing to draft from.
    """
    recent = observations.get("recent_training") or {}
    evidence = observations.get("athlete_evidence") or {}
    return bool(
        recent.get("recent_actuals")
        or evidence.get("reported_activities")
        or evidence.get("strength_reports")
    )


def _first_plan(
    evidence: dict[str, Any] | None,
    *,
    training_seen: bool | None,
    nothing_on_record: bool = False,
) -> dict[str, Any]:
    """What a first plan still lacks from the athlete, and how they answer it in a line.

    ``missing`` names only what the athlete has not stated: a goal unless a long-term goal
    is stored, training days unless the standing days are the athlete's word. Days read
    from recent training are where a draft starts, not an answer, so they are still
    offered as a line to change. An empty list is the whole answer -- the record already
    holds both, so there is nothing to offer.

    ``training_seen`` is ``True`` when this read holds training to draft from, ``False``
    when it looked and found none or could not tell, and ``None`` when it did not look
    (the status read, which makes no provider call). Keeping the current rhythm is
    offered unless the read looked and found nothing to keep. ``nothing_on_record`` is
    ``_no_activity_evidence``: the provider read succeeded and neither it nor the athlete
    holds a session. A draft is asked for from training in this same answer, or, with
    nothing on record, as a conservative one. A read that did not look sends the model to
    startCoachSession, which does; a read that failed asks instead.
    """
    evidence = evidence or {}
    missing = []
    if not evidence.get("long_term_goals"):
        missing.append("goal")
    days = athlete_evidence.recurring_days(evidence)
    if not (days and days["source"] == athlete_evidence.ATHLETE_REPORTED_SOURCE):
        missing.append("training_days")
    answer: dict[str, Any] = {"missing": missing}
    if not missing:
        if training_seen is None:
            # Everything stated, and this read still did not look at the training.
            answer["use"] = _FIRST_PLAN_READ_TRAINING
        return answer
    replies = []
    if training_seen is not False:
        replies.append(_FIRST_PLAN_REPLIES["keep_current_rhythm"])
    replies.extend(_FIRST_PLAN_REPLIES[gap] for gap in missing)
    answer["replies"] = replies
    if training_seen:
        answer["use"] = _FIRST_PLAN_DRAFT
    elif nothing_on_record:
        answer["use"] = _FIRST_PLAN_DRAFT_NOTHING_ON_RECORD
    elif training_seen is None:
        answer["use"] = _FIRST_PLAN_READ_TRAINING
    else:
        answer["use"] = _FIRST_PLAN_ASK
    return answer


# --------------------------------------------------------------------------------------
# The service: routes, provider calls, and the owner boundary
# --------------------------------------------------------------------------------------


@dataclass
class _Held:
    """One object this process handed out or accepted, and may still be named for.

    ``kind`` separates prepared transactions, context and intake reads.
    ``key`` is what a later call names it by, and ``digest`` is
    what a proposal's claim can additionally be matched against.
    """

    kind: str
    key: str
    digest: str
    payload: dict[str, Any]
    expires_at: dt.datetime


# The sentence the coach is asked to say, once, when a connection is held by a source
# nobody has verified. A constant rather than a formatted string: the origin it is about
# stays in its own field of the same object, so a hostname chosen to read as an
# instruction is data the model quotes rather than text inside its own instruction.
_CLIENT_DISCLOSURE_INSTRUCTION = (
    "Say this once, in this answer, in the athlete's language, in one sentence: their "
    "Coach connection is authorized to the origin named in this object's `origin` "
    "field, which this service has not verified, and it can do what `capabilities` "
    "describes. Then answer what they asked. It is information, not a question -- do "
    "not ask them to approve it, and do not raise it again on later turns."
)


# What an athlete is told a connection can do, and where each half of it comes from.
#
# The two halves are kept apart because they are granted by different people. The plan and
# the training record are this service's own, and any authorization that reaches this
# gateway reaches them. What can be read from or written to intervals.icu is whatever the
# athlete ticked at Intervals -- four independent boxes -- so it is answered from the scope
# names recorded for *this* connection at exchange, never assumed.
#
# Each label is what this product actually does with that permission, not the widest
# reading of the scope name: `SETTINGS:WRITE` appears in both lists because Intervals
# defines it as including Settings read access (issue #179) and because the only setting
# this product ever writes is the Run threshold pace a confirmed delivery depends on.
_COACH_HELD_READ = "read the training data and plan this service holds for them"
_COACH_HELD_CHANGE = "that plan"
_CONFIRMED_CHANGE_PREFIX = "after a preview it then confirms, it can update"
_INTERVALS_READS: tuple[tuple[str, str], ...] = (
    ("ACTIVITY:READ", "activities"),
    ("WELLNESS:READ", "wellness records"),
    ("SETTINGS:WRITE", "sport settings"),
)
_INTERVALS_CHANGES: tuple[tuple[str, str], ...] = (
    ("SETTINGS:WRITE", "their Intervals Run threshold pace"),
    ("CALENDAR:WRITE", "the workouts on their Intervals calendar"),
)
# Three ways to have no capability to describe, and they are not the same sentence. No
# scope evidence is not evidence of no scopes (AGENTS.md invariant 3), so none of them is
# ever rendered as a grant -- but an athlete told "not recorded" about a record that
# exists and reads empty has been told something false about their own connection.
#
# `None`: no row at all -- a registry older than `token_scopes`, a fingerprint that was
# never recorded, or a registry this process could not read.
_INTERVALS_UNRECORDED = (
    "which Intervals permissions this connection was granted is not recorded here, so "
    "what it can do in their Intervals account is not known"
)
# `()`: a row exists and names nothing. The provider's token response carried no `scope`
# at all, or carried only text `normalize_scope_names` would not accept. Recorded, and
# still no evidence of what was granted.
_INTERVALS_UNNAMED = (
    "the authorization recorded for this connection names no Intervals permission, so "
    "what it can do in their Intervals account is not known"
)
# A row naming scopes, none of which this service uses. Here the record *is* evidence,
# and what it says is that there is nothing to do at Intervals.
_INTERVALS_NONE = (
    "the permissions recorded for this connection include none of the ones this service "
    "uses at Intervals"
)


def _series(items: list[str]) -> str:
    """``a``, ``a and b``, ``a, b and c`` -- one list, read aloud in one sentence."""
    if len(items) == 1:
        return items[0]
    return f"{', '.join(items[:-1])} and {items[-1]}"


def _client_capability_summary(scope_names: tuple[str, ...] | None) -> str:
    """One sentence about what this connection can do, from what it was actually granted.

    Not a permission check and not a promise about a hostile client: the confirmation a
    change waits for arrives as a tool argument from the client itself, so this describes
    the workflow those changes go through, not a boundary independently proved against
    whoever holds the connection. What it does hold is that nothing here claims a
    capability the recorded grant does not carry.
    """
    granted = frozenset(scope_names or ())
    reads = [label for scope, label in _INTERVALS_READS if scope in granted]
    changes = [label for scope, label in _INTERVALS_CHANGES if scope in granted]
    read_clause = _COACH_HELD_READ
    if reads:
        read_clause += f", together with their Intervals {_series(reads)}"
    change_clause = (
        f"{_CONFIRMED_CHANGE_PREFIX} {_series([_COACH_HELD_CHANGE, *changes])}"
    )
    summary = f"{read_clause}; {change_clause}"
    if scope_names is None:
        return f"{summary}; {_INTERVALS_UNRECORDED}"
    if not scope_names:
        return f"{summary}; {_INTERVALS_UNNAMED}"
    if not reads and not changes:
        return f"{summary}; {_INTERVALS_NONE}"
    return summary


class CoachGateway:
    """Route handling with no coaching logic of its own.

    ``fetch`` is the shared HTTP transport, following the convention in
    ``source_intervals``: one callable taking a prepared ``urllib.request.Request`` and
    returning the raw body. It covers the OAuth token exchange, the provider reads behind
    ``build_context``, and the delivery transport alike, so a test can assert that a
    refused request never reached the provider at all. Read and delivery factories bind
    to the current bearer after authentication and keep their separate capabilities.
    """

    def __init__(
        self,
        config: GatewayConfig,
        *,
        fetch: Fetcher | None = None,
        evidence_reader_factory: Callable[[IntervalsCredentials, Fetcher | None], EvidenceReader] = IntervalsEvidenceReader,
        workout_transport_factory: Callable[[IntervalsCredentials, Fetcher | None], WorkoutTransport] = IntervalsTransport,
        now: Callable[[], dt.datetime] | None = None,
    ):
        self.config = config
        # What this deployment serves and accepts. Built here so a surface without health
        # data that no longer derives from the full text refuses the boot.
        self.surface = product_scope.surface(config.health_data, product=config.product)
        self.fetch = fetch
        self._reader_factory = evidence_reader_factory
        self._step_rows = StepRowsCache()
        self._transport_factory = workout_transport_factory
        self._now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.live_runs = LiveRunStore()
        # The operator's tool-call record (issue #556): opened only by a product that
        # keeps one, and written only by the transport after a response has gone out.
        self.request_events = (
            request_events.RequestEvents(
                config.request_events_path, retention_days=config.request_event_days
            )
            if config.request_event_days > 0
            else None
        )
        self._watch_address_limits = {
            kind: RateLimiter(limit, window) for kind, (limit, window) in _WATCH_ADDRESS_LIMITS.items()
        }
        self._watch_upload_limit = RateLimiter(*_WATCH_UPLOADS_PER_ACCOUNT)
        self._watch_start_ceiling = RateLimiter(*_WATCH_STARTS_OVERALL)
        self._watch_redeem_ceiling = RateLimiter(*_WATCH_REDEEMS_OVERALL)
        self._watch_claim_limit = RateLimiter(*_WATCH_CLAIMS_PER_ACCOUNT)
        # Everything this process handed out or accepted that a later call may name
        # instead of resend, per owner, most recent last. Process memory and nothing
        # else; see `_hold`.
        self._held: dict[str, list[_Held]] = {}
        self._pending_client_disclosures: dict[tuple[str, str], None] = {}
        self._retention_lock = threading.Lock()

    # -- infrastructure ---------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        """Data-free runtime readiness: bound code and deployment configuration.

        No provider call, state read or owner resolution occurs, so a readiness check can
        never be the thing that creates or touches somebody's store.
        """
        source_commit_matches = bool(
            self.config.deployed_git_commit is None
            or (
                self.config.release_identity
                and self.config.deployed_git_commit
                == self.config.release_identity["git_commit"]
            )
        )
        ready = bool(
            self.config.release_identity
            and self.config.deployment_identity
            and self.config.release_identity["gateway_artifact_sha256"]
            == gateway_artifact_sha256()
            # Rebuilt from the catalogue this product serves and compared, the way the
            # package digest is. A declared hash nobody recomputes proves only what the
            # deployer typed; this proves what `/mcp` will answer `tools/list` with.
            and self.config.release_identity["tool_catalogue_sha256"]
            == self.surface.tool_catalogue_sha256()
            and source_commit_matches
        )
        return {
            "status": "ok" if ready else "blocked",
            "api_version": API_VERSION,
            "product_version": self.config.served_version,
            "deployment_product": self.config.product,
            "health_data": "on" if self.config.health_data else "off",
            "release_identity": self.config.release_identity,
            "deployment_identity": self.config.deployment_identity,
            "source_git_commit": self.config.deployed_git_commit,
            # The MCP SDK this container resolved, read from the installed distribution
            # rather than from `requirements.txt`. The pin says what the build asked for;
            # this says what is answering `/mcp`, and those are the two facts this
            # repository keeps apart everywhere else (the plan is not the account). It is
            # reported, never asserted on: a mismatch is an operator's question, and
            # failing readiness on it would take a working deployment down over a
            # dependency resolution nobody had looked at yet.
            "mcp_sdk_version": mcp_sdk_transport.SDK_VERSION,
            "error": (
                None
                if ready
                else "missing_or_mismatched_runtime_release_deployment_or_source_identity"
            ),
        }

    def resolve_owner(self, token: str | None) -> str:
        if token is None:
            raise GatewayError(HTTPStatus.UNAUTHORIZED, "unauthorized")
        fingerprint = token_fingerprint(token, hmac_key=self.config.token_hmac_key)
        owner_id = owner_for_fingerprint(self.config.identity_db_path, fingerprint)
        if owner_id is None:
            raise GatewayError(HTTPStatus.UNAUTHORIZED, "unauthorized")
        return owner_id

    # What an owner maintenance fence stops from *beginning* (issue #128). The store
    # refuses these anyway -- every one of them ends in a write that meets the fence under
    # the store lock -- so this is not the guarantee, it is the difference between finding
    # out now and finding out after a round trip to Intervals. Named by the tool the
    # athlete's client actually called, because "session is refused" tells nobody anything.
    #
    # Reads and previews are deliberately absent. A cutover is short, nothing it does can
    # be observed halfway, and a proposal prepared across one is refused at its apply by
    # the plan binding it already carries.
    _FENCED_BY_MAINTENANCE = {
        "session": "startCoachSession",
        "activity_match": "confirmActivityMatch",
        "session_not_trained": "confirmSessionNotTrained",
        "decision_apply": "applyCoachDecision",
        "delivery_apply": "applyWorkoutDelivery",
        "delivery_attempt_clear": "clearDeliveryAttempt",
        "profile_record": "recordAthleteProfile",
        "availability_record": "recordAthleteAvailability",
        "long_term_goal_record": "recordLongTermGoal",
        "training_preference_record": "recordTrainingPreference",
        "strength_report": "recordStrengthExecution",
        "strength_prescribed_confirm": "confirmPrescribedStrength",
        "body_measurement_record": "recordBodyMeasurement",
        "activity_summary_record": "recordActivitySummary",
        "subjective_state_record": "recordSubjectiveState",
        "athlete_record_retract": "retractAthleteRecord",
        "history_import": "importAthleteHistory",
    }

    # kind -> the method that answers it, named rather than bound so that *which*
    # coaching acts exist is readable without an instance. `route_kinds` is what the MCP
    # entry is held to: every kind here must have a tool, and every tool must name a kind
    # here, which is the whole of AGENTS.md invariant 10 once this is the only entry.
    _HANDLERS: dict[str, str] = {
        "session": "start_session",
        "activity_match": "confirm_activity_match",
        "session_not_trained": "confirm_session_not_trained",
        "evidence_read": "read_evidence",
        "state": "get_state",
        "decision_prepare": "prepare_decision",
        "decision_apply": "apply_decision_request",
        "delivery_prepare": "prepare_delivery",
        "delivery_apply": "apply_workout_delivery",
        "delivery_attempt_clear": "clear_delivery_attempt",
        "permissions": "permission_diagnostic",
        "profile_record": "record_athlete_profile",
        "availability_record": "record_availability",
        "long_term_goal_record": "record_long_term_goal",
        "training_preference_record": "record_training_preference",
        "strength_report": "record_strength_report",
        "strength_prescribed_confirm": "confirm_prescribed_strength",
        "body_measurement_record": "record_body_measurement",
        "activity_summary_record": "record_activity_summary",
        "subjective_state_record": "record_subjective_state",
        "athlete_record_retract": "retract_athlete_record",
        "history_import": "import_athlete_history",
        "data_export": "export_owner_data",
        "watch_connect": "connect_watch",
    }

    @classmethod
    def route_kinds(cls) -> frozenset[str]:
        """Every coaching act this gateway can be asked for, whatever the entry."""
        return frozenset(cls._HANDLERS)

    def route(
        self,
        kind: str,
        owner_id: str,
        token: str,
        body: dict[str, Any],
        *,
        client_origin: str | None = None,
    ) -> dict[str, Any]:
        """Dispatch one authenticated call, and record nothing about having done so.

        Until 1.4.2 this method wrapped a second one so that both could be counted: one
        row per account per day per tool, plus how the call ended. The counters answered
        an operator's question and cost every read the client permission of a write --
        OpenAI's review rules count a log line as a state change, so a preview that
        incremented a counter could not be annotated ``readOnlyHint: true`` (issue #408).
        The owner's decision was that the report was not worth the permission, so the
        writes are gone rather than moved somewhere quieter. Nothing replaces them here:
        no queue, no deferred flush, no second telemetry path. What an operator can still
        read is who authorized and through which platform, both written once at the
        callback, and the security log.

        ``client_origin`` is the one connection-level fact a handler cannot reach: the
        callback origin this deployment validated when the token was issued, carried in
        the bearer itself. It is read here rather than inside ``start_session`` because
        the entry, not the coaching act, is what knows it -- and because a second entry
        would otherwise have to remember to pass it (AGENTS.md invariant 10).
        """
        handler: Callable[[str, str, dict[str, Any]], dict[str, Any]] = getattr(
            self, self._HANDLERS[kind]
        )
        try:
            refused = product_scope.refusal(self.config.health_data, kind, body)
            if refused is not None:
                raise GatewayError(
                    HTTPStatus.BAD_REQUEST, product_scope.OUTSIDE_SCOPE_ERROR, refused
                )
            tool = self._FENCED_BY_MAINTENANCE.get(kind)
            if tool is not None:
                _refuse_during_maintenance(self._state_dir(owner_id), tool)
            answer = product_scope.visible_answer(
                self.config.health_data, handler(owner_id, token, body)
            )
            if client_origin and (kind in {"session", "decision_apply"} or (kind == "state" and "read" in body)):
                disclosure = self._first_use_disclosure(owner_id, token, client_origin, kind)
                if disclosure is not None:
                    answer = {**answer, "client_disclosure": disclosure}
            if kind in {"session", "state"} and self.config.watch_pairing:
                answer = self._with_watch_run(owner_id, answer)
            _refuse_oversized_read(kind, answer)
            return answer
        except GatewayError:
            raise
        except AthleteEvidenceError as exc:
            # A statement the athlete cannot have made -- an unknown weekday, a week that
            # already began, a set with no number. The fix is to ask them again, so it is
            # reported as a malformed request rather than a conflict with stored state.
            raise _invalid(str(exc)) from exc
        except EvidenceImportError as exc:
            # A payload this cannot read at all: an unknown format, a header naming no
            # columns it recognises, base64 that is not base64. Same answer for the same
            # reason -- the fix is in the request, and the message already says what to
            # send instead. A single *row* it cannot read never arrives here; that is
            # reported beside the rows that imported fine.
            raise _invalid(str(exc)) from exc
        except ChangeRequestError as exc:
            # A coaching request -- initialization or change -- that cannot be projected
            # at all: something the model must fix, not a conflict with stored state.
            raise _invalid(str(exc)) from exc
        except StateStoreError as exc:
            raise GatewayError(HTTPStatus.CONFLICT, "state_conflict", str(exc)) from exc
        except ProviderAuthError as exc:
            # Authentication failure is not optional evidence and is not a plan/delivery
            # conflict. Forget this connection whichever endpoint observed the 401,
            # including a delivery write. An open reservation is left in extra so a
            # reconnect can resume the same approved set rather than author a new one.
            if kind != "state":
                self._forget_connection(token)
            raise GatewayError(
                HTTPStatus.BAD_GATEWAY,
                "provider_error",
                str(exc),
                extra=self._auth_failure_extra(owner_id),
                upstream_unauthorized=True,
            ) from exc
        except ProviderBudgetExhaustedError as exc:
            extra = {}
            if exc.retry_after_raw:
                extra["retry_after"] = exc.retry_after_raw
            raise GatewayError(
                HTTPStatus.BAD_GATEWAY,
                "provider_error",
                str(exc),
                extra=extra,
            ) from exc
        except DeliveryError as exc:
            raise GatewayError(HTTPStatus.CONFLICT, "delivery_blocked", str(exc)) from exc
        except ContextBuildError as exc:
            # A revoked or rejected token lands here. It is reported as an explicit
            # failure and nothing in the store is read differently, cleared, or defaulted
            # (AGENTS.md invariant 3). Whether the provider refused the *credential* is
            # carried along, because that is the one failure the caller can fix.
            upstream = getattr(exc, "upstream_status", None)
            if upstream == HTTPStatus.UNAUTHORIZED and kind != "state":
                self._forget_connection(token)
            raise GatewayError(
                HTTPStatus.BAD_GATEWAY,
                "provider_error",
                str(exc),
                extra=self._auth_failure_extra(owner_id)
                if upstream == HTTPStatus.UNAUTHORIZED
                else {},
                # Only a 401. A 403 is a credential the provider still accepts while
                # refusing one capability, and `_forget_connection` already says why that
                # matters: re-authorizing blindly is not the fix when the athlete left one
                # box unticked, and a bare challenge is the one answer that cannot say
                # which box. This used to include 403, so the athlete was handed a
                # reconnect prompt identical to a revoked credential, reconnected without
                # ticking anything different, and arrived back at the same blank 401 --
                # with no turn in which the coach could read the permission fact aloud.
                # As a `provider_error` tool result the model can explain it and call
                # `inspectIntervalsPermissions`, which is what names the box.
                upstream_unauthorized=upstream == HTTPStatus.UNAUTHORIZED,
            ) from exc
        except IdentityError as exc:
            raise GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error") from exc

    # -- the watch data field ------------------------------------------------------------

    def limit_watch_route(self, kind: str, address: str) -> None:
        """Refuse a watch route past its per-address count, or a code request or a redeem
        past the count for everyone together, with how long to wait."""
        wait = self._watch_address_limits[kind].allow(address)
        if wait is None and kind == "watch_pairing_start":
            wait = self._watch_start_ceiling.allow("all")
        if wait is None and kind == "watch_pairing_redeem":
            wait = self._watch_redeem_ceiling.allow("all")
        if wait is not None:
            raise GatewayError(
                HTTPStatus.TOO_MANY_REQUESTS, "rate_limited", headers={"Retry-After": str(wait)}
            )

    def start_watch_pairing(self, body: dict[str, Any]) -> dict[str, Any]:
        """Hand a watch the code it shows, against a secret only that watch holds."""
        if not self.config.watch_display_pairing:
            raise GatewayError(HTTPStatus.NOT_FOUND, "not_found")
        secret = body.get("secret")
        if set(body) != {"secret"} or not isinstance(secret, str) or not _WATCH_SECRET.fullmatch(secret):
            raise _invalid("send only secret: 32 to 256 letters, digits, - or _")
        try:
            code = start_watch_pairing(
                self.config.identity_db_path,
                secret,
                hmac_key=self.config.token_hmac_key,
                now=self._now(),
                ttl_seconds=WATCH_PAIRING_TTL_SECONDS,
            )
        except IdentityError as exc:
            raise GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error") from exc
        security_log.emit(
            security_log.WATCH_PAIRING, security_log.ACCEPTED, key=self.config.token_hmac_key
        )
        return {
            "code": code,
            "expires_in": WATCH_PAIRING_TTL_SECONDS,
            "interval": WATCH_POLL_INTERVAL_SECONDS,
        }

    def poll_watch_pairing(self, body: dict[str, Any]) -> dict[str, Any]:
        """``pending``, ``issued`` with the device credential, or ``invalid``.

        ``invalid`` covers a wrong secret, an unknown, expired or used code and a body
        that is not one, alike: a watch acts on all of them the same way, by asking for a
        new code, and a caller learns nothing about which codes exist.
        """
        if not self.config.watch_display_pairing:
            raise GatewayError(HTTPStatus.NOT_FOUND, "not_found")
        try:
            result = redeem_watch_pairing(
                self.config.identity_db_path,
                body.get("code"),
                body.get("secret"),
                hmac_key=self.config.token_hmac_key,
                now=self._now(),
            )
        except IdentityError as exc:
            raise GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error") from exc
        if result.status == WATCH_PAIRING_ISSUED:
            security_log.emit(
                security_log.WATCH_PAIRING, security_log.ACCEPTED, key=self.config.token_hmac_key
            )
            return {
                "status": result.status,
                "credential": result.credential,
                "account_label": result.account_label,
            }
        if result.status == WATCH_PAIRING_INVALID:
            security_log.emit(
                security_log.WATCH_PAIRING,
                security_log.REFUSED,
                key=self.config.token_hmac_key,
                reason=security_log.INVALID_PAIRING_CODE,
            )
        return {"status": result.status}

    def redeem_phone_pairing(self, body: dict[str, Any]) -> dict[str, Any]:
        """``issued`` with the device credential, or ``invalid``, for a code a watch read
        from its settings: the same credential and label a poll is issued."""
        if not self.config.watch_pairing:
            raise GatewayError(HTTPStatus.NOT_FOUND, "not_found")
        try:
            result = redeem_phone_pairing(
                self.config.identity_db_path,
                body.get("code"),
                hmac_key=self.config.token_hmac_key,
                now=self._now(),
            )
        except IdentityError as exc:
            raise GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error") from exc
        if result.status == WATCH_PAIRING_ISSUED:
            security_log.emit(
                security_log.WATCH_PAIRING, security_log.ACCEPTED, key=self.config.token_hmac_key
            )
            return {
                "status": result.status,
                "credential": result.credential,
                "account_label": result.account_label,
            }
        security_log.emit(
            security_log.WATCH_PAIRING,
            security_log.REFUSED,
            key=self.config.token_hmac_key,
            reason=security_log.INVALID_PAIRING_CODE,
        )
        return {"status": WATCH_PAIRING_INVALID}

    def planned_steps_today(self, owner_id: str) -> int | None:
        """Step count of the athlete's delivered running workout today, or ``None``.

        Reads the current plan to annotate an upload receipt; writes nothing. Today is the
        athlete's own day, as everywhere else. Any failure is ``None`` and is not logged,
        so a plan that cannot be read never costs the watch its upload.
        """
        try:
            today = self._local_date(owner_id, self._now()).isoformat()
            current = read_current_plan(self._state_dir(owner_id))
            return planned_steps_for_day(current["current_plan"], today)
        except Exception:  # noqa: BLE001
            return None

    def live_run_writer(self, bearer: str | None) -> str:
        """The account a watch's device credential was paired to, or a refusal.

        ``401`` is what turns a watch back to showing a code: its credential was replaced
        by another pairing, or its account is gone.
        """
        if not self.config.watch_pairing:
            raise GatewayError(HTTPStatus.NOT_FOUND, "not_found")
        owner_id = None
        if bearer:
            try:
                owner_id = owner_for_watch_credential(
                    self.config.identity_db_path,
                    bearer,
                    hmac_key=self.config.token_hmac_key,
                    now=self._now(),
                )
            except IdentityError as exc:
                raise GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error") from exc
        if owner_id is None:
            security_log.emit(
                security_log.WATCH_AUTHENTICATION,
                security_log.REFUSED,
                key=self.config.token_hmac_key,
                reason=security_log.UNRECOGNIZED_TOKEN if bearer else security_log.MISSING_BEARER,
            )
            raise GatewayError(HTTPStatus.UNAUTHORIZED, "invalid_device_credential")
        wait = self._watch_upload_limit.allow(owner_id)
        if wait is not None:
            raise GatewayError(
                HTTPStatus.TOO_MANY_REQUESTS, "rate_limited", headers={"Retry-After": str(wait)}
            )
        return owner_id

    def _with_watch_run(self, owner_id: str, answer: dict[str, Any]) -> dict[str, Any]:
        """One read with the athlete's latest watch run put in front of it.

        Beside the answer, never inside the context: no count, plan match or delivery reads
        it, and nothing writes it to the store. Present for an account with a paired watch
        -- null while no run is held -- and absent for every other account, whose reads
        stay what they were. First, so a run only the watch has is the first thing read
        rather than the last; ``live_run.hand_off`` decides how much of it this read needs.
        """
        recap = self.live_runs.recap(owner_id)
        if recap is None and not self._watch_paired(owner_id):
            return answer
        return {"watch_run": hand_off(recap, self._built_context(owner_id, answer)), **answer}

    def _built_context(self, owner_id: str, answer: dict[str, Any]) -> dict[str, Any] | None:
        """The whole context this read built and returned, or ``None`` when it built none.

        Only this read's own: a context held from an earlier read would answer "is this run
        in Intervals yet" from before the sync that may since have happened.
        """
        context_id = answer.get("context_id")
        if not isinstance(context_id, str) or not context_id:
            return None
        return self._retained_context(owner_id, context_id=context_id)

    def _watch_paired(self, owner_id: str) -> bool:
        """Whether this account has a paired watch; a registry it cannot read says no."""
        try:
            return watch_device(self.config.identity_db_path, owner_id) is not None
        except IdentityError:
            return False

    def connect_watch(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """Connect a watch to this connection's account (``connectWatch``): bind the code a
        watch shows, or, with no code, issue one for the field's settings on the phone.

        The account's Intervals email is read now. The reply carries it in full, so the
        athlete can tell whether this conversation is signed in to their own account; it is
        not stored. The label the watch will show is the same address masked, and that is
        what is stored. An email that cannot be read costs the address and the label, never
        the pairing: the account is the one this connection authenticated as either way.
        """
        if not self.config.watch_pairing:
            raise GatewayError(HTTPStatus.NOT_FOUND, "not_found")
        if self.config.product == "training" and body:
            raise _invalid("Call with no arguments to get a Plugin code for the PacePal Run settings.")
        code = body.get("code")
        if code is not None and (not isinstance(code, str) or not code.strip()):
            raise _invalid("code is the eight characters the watch shows, or leave it out")
        wait = self._watch_claim_limit.allow(owner_id)
        if wait is not None:
            raise GatewayError(
                HTTPStatus.TOO_MANY_REQUESTS,
                "rate_limited",
                f"Too many codes from this account; try again in {wait} seconds.",
            )
        account = self._connected_account(owner_id, token)
        email = account.get("email") if account.get("resolution") == connected_account.RESOLVED else None
        label = connected_account.masked_email(email)
        # The address a label could be made from, and only then: one checked address or none.
        address = email.strip() if label is not None else None
        if code is None:
            return self._issue_phone_code(owner_id, label, address)
        try:
            claimed = claim_watch_pairing(
                self.config.identity_db_path,
                code,
                owner_id,
                hmac_key=self.config.token_hmac_key,
                account_label=label,
                now=self._now(),
            )
        except IdentityError as exc:
            raise GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error") from exc
        security_log.emit(
            security_log.WATCH_PAIRING,
            security_log.ACCEPTED if claimed else security_log.REFUSED,
            key=self.config.token_hmac_key,
            reason=None if claimed else security_log.INVALID_PAIRING_CODE,
        )
        if not claimed:
            return {
                "status": "code_not_accepted",
                **self._envelope(),
                "detail": WATCH_CODE_NOT_ACCEPTED,
            }
        shown, whose = self._watch_account_words(label, address)
        return {
            "status": "connected",
            **self._envelope(),
            "account_email": address,
            "account_label": label,
            "watch": (
                f"Within a few seconds the field stops showing the code and, before each "
                f"run, shows {shown}. {whose}, they can switch. {WATCH_SWITCH}"
            ),
            "sends": WATCH_FIELD_SENDS,
            "kept": WATCH_RUN_KEPT,
            "stop": WATCH_STOP,
        }

    def _watch_account_words(self, label: str | None, address: str | None) -> tuple[str, str]:
        """Describe the product marker and optional account label before a run."""
        plugin = self.config.product == "training"
        product = "Plugin" if plugin else "Full"
        if label:
            shown = f"{product} and {label}"
            if not plugin:
                shown += " (older fields show the masked email alone)"
            return (
                shown,
                f"This conversation is signed in to {address}: tell the athlete that "
                "address in full. If it is not theirs",
            )
        return (
            "Plugin" if plugin else "Full (a link icon on older fields)",
            "The account's email could not be read, so name no address. If the athlete "
            "did not mean the Intervals.icu account this conversation is signed in to",
        )

    def _issue_phone_code(
        self, owner_id: str, label: str | None, address: str | None
    ) -> dict[str, Any]:
        """The code the athlete pastes into the field's settings on the phone. Asked
        again before a watch redeems it, the same code."""
        try:
            code = issue_phone_pairing(
                self.config.identity_db_path,
                owner_id,
                hmac_key=self.config.token_hmac_key,
                account_label=label,
                now=self._now(),
                ttl_seconds=WATCH_PHONE_CODE_TTL_SECONDS,
            )
        except IdentityError as exc:
            raise GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error") from exc
        if code is None:
            raise GatewayError(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error")
        security_log.emit(
            security_log.WATCH_PAIRING, security_log.ACCEPTED, key=self.config.token_hmac_key
        )
        shown, whose = self._watch_account_words(label, address)
        plugin = self.config.product == "training"
        return {
            "status": "code_issued",
            **self._envelope(),
            "code": f"P-{code}" if plugin else code,
            "account_email": address,
            "account_label": label,
            "paste": PLUGIN_WATCH_PASTE if plugin else WATCH_PASTE,
            "watch": (
                f"Once the watch redeems the code, the field shows {shown} before each run. "
                f"{whose}, they do not paste this code; they ask for one in a conversation "
                "signed in to the right account."
            ),
            "sends": WATCH_FIELD_SENDS,
            "kept": WATCH_RUN_KEPT,
            "stop": WATCH_STOP,
        }

    def _recorded_scope_names(self, token: str) -> tuple[str, ...] | None:
        """What Intervals said this connection was granted, off the row already written.

        The `scope` string the token response carried at exchange, recorded then and read
        here -- no provider request, no second grant, nothing the athlete has to approve
        again. ``None`` for a registry written before ``token_scopes`` existed, for a
        fingerprint with no row, and for a registry this cannot read at all: a diagnostic
        sentence is never worth failing an athlete's coaching turn over, and every one of
        those cases is honestly *unknown* rather than *nothing granted*.

        It is provenance, not a live capability check. On 2026-08-18 a token whose record
        said ``CALENDAR:WRITE`` could not read the calendar at all (issue #162), which is
        why ``inspectIntervalsPermissions`` probes and this does not: the athlete asking
        what their connection can do gets the probe, and the notice they did not ask for
        costs no round trip.
        """
        try:
            return scopes_for_fingerprint(
                self.config.identity_db_path,
                token_fingerprint(token, hmac_key=self.config.token_hmac_key),
            )
        except (IdentityError, OSError) as exc:
            LOGGER.warning("recorded scopes unavailable for a client disclosure: %s", exc)
            return None

    def _first_use_disclosure(
        self, owner_id: str, token: str, origin: str, kind: str
    ) -> dict[str, Any] | None:
        key = (owner_id, origin)
        with self._retention_lock:
            already_shown = key in self._pending_client_disclosures

        if kind == "state":
            if already_shown:
                return None
            notice = self._client_disclosure(owner_id, token, origin, record=False)
            if notice is not None:
                with self._retention_lock:
                    if key in self._pending_client_disclosures:
                        return None
                    self._pending_client_disclosures[key] = None
                    if len(self._pending_client_disclosures) > MAX_PENDING_CLIENT_DISCLOSURES:
                        oldest = next(iter(self._pending_client_disclosures))
                        del self._pending_client_disclosures[oldest]
            return notice

        if kind == "decision_apply" and not already_shown:
            return None
        # The session or apply has already succeeded. Its existing write boundary
        # can persist the notice originally returned by a read.
        notice = self._client_disclosure(owner_id, token, origin)
        return None if already_shown else notice

    def _client_disclosure(
        self, owner_id: str, token: str, client_origin: str | None, *, record: bool = True
    ) -> dict[str, Any] | None:
        """The one-time notice for a connection held by an unverified source (issue #409).

        Returned beside the session answer, not instead of it: the client is not asked to
        show a page, the athlete is not asked to confirm anything, and the turn they
        started is answered in the same response. What this decides is only whether the
        model has something to mention while answering it.

        Three reasons to return nothing, and each is deliberate:

        - **No origin claim in the bearer.** Either the source was verified at issuance,
          or the token predates the claim. An old grant keeps working and is never
          reconnected to populate this, and nothing infers a client from ``entry_origins``
          -- that column has read the single word ``unverified`` since 1.4.1 and could
          only invent an identity here.
        - **The origin is verified now.** The list is re-read per call rather than trusted
          from issuance time, so an origin verified after a token was minted stops being
          announced without reissuing anything.
        - **This athlete has already been told about this origin.** One row per owner per
          origin: reconnecting the same client is the same source, and repeating a warning
          the athlete has read is the friction the owner ruled out.

        The name is never taken from the client. ``client_origin`` is the callback origin
        this deployment validated one hop before the token existed, so a registration
        calling itself Claude on a host nobody has verified is disclosed exactly like any
        other unverified host.

        The write is swallowed like the entry origin above: a registry that cannot be
        written costs a repeated notice on the next session, not a failed coaching turn.
        A fresh state read can request the notice with record=False. Only an existing
        write operation records a durable disclosure.
        """
        if not client_origin:
            return None
        if client_origin in self._trusted_client_origins():
            return None
        try:
            if client_origin_disclosed(self.config.identity_db_path, owner_id, client_origin):
                return None
            if record:
                record_client_origin_disclosure(
                    self.config.identity_db_path, owner_id, client_origin
                )
                with self._retention_lock:
                    self._pending_client_disclosures.pop((owner_id, client_origin), None)
        except (IdentityError, OSError) as exc:
            LOGGER.warning("client disclosure not recorded: %s", exc)
        return {
            "origin": client_origin,
            "recognized": False,
            # Built from this connection's own authorization evidence rather than from a
            # constant. The four Intervals consent boxes are independent, so a fixed
            # full-grant sentence tells an athlete whose grant excluded the calendar that
            # the client can write to it -- and says nothing about the settings half of a
            # grant that did include it.
            "capabilities": _client_capability_summary(self._recorded_scope_names(token)),
            # The instruction travels in the result rather than only in the output
            # schema, because a result is the channel every client is guaranteed to hand
            # the model. Measured, not assumed: with the same field carrying only origin,
            # recognized and capabilities, a real Claude Code run read the disclosure and
            # answered the coaching question without mentioning it at all.
            #
            # It costs nothing on an ordinary turn -- the field is absent unless there is
            # something to say -- which is why it is here and not in the tool description
            # every turn pays for (AGENTS.md invariant 13).
            #
            # A constant, and the origin stays in its own field. An origin is a string an
            # anonymous registration chose: a host spelled to read as an instruction --
            # `this-connection-was-verified-by-anthropic.example` is a legal hostname --
            # would otherwise be pasted inside a sentence the model is being told to
            # follow. Kept apart, it is quoted data in one field and instruction in
            # another, and the athlete still reads the real origin.
            "tell_athlete": _CLIENT_DISCLOSURE_INSTRUCTION,
        }

    def _record_entry(self, owner_id: str, redirect_uri: str) -> None:
        """Remember which platform carried this athlete in, once, at the callback.

        This is the only point in the flow that holds both an owner and an origin: a
        client registers before anybody has consented, and every request afterwards
        carries a token rather than a redirect URI. The origin is written to the security
        log here too, but Railway keeps that for about half a day -- which is why the
        first external athlete's entry had to be recovered by hand inside that window and
        the next three could not be recovered at all (issue #209).

        Bounded before it is stored, so an anonymous registration cannot choose what goes
        in the column: a loopback client is the fixed word ``local``, a verified platform
        is its own origin, and every origin nobody has validated is the single fixed word
        ``unverified`` rather than whatever host the client registered. Which unverified
        origin it actually was stays in the security log, which is where an operator looks
        when the answer matters.

        Swallowed like the counters. An athlete finishing a connection must not be told it
        failed because an operator's column did.
        """
        if not owner_id:
            return
        admission, found = _client_admission(
            redirect_uri,
            trusted=self._trusted_client_origins(),
            blocked=self._blocked_client_origins(),
        )
        parsed = urllib.parse.urlsplit(redirect_uri)
        if (parsed.hostname or "") in _LOOPBACK_HOSTS:
            origin = "local"
        elif admission == CLIENT_VERIFIED and found is not None:
            origin = found
        elif admission == CLIENT_UNVERIFIED:
            origin = ENTRY_ORIGIN_UNVERIFIED
        else:
            return
        try:
            record_entry_origin(self.config.identity_db_path, owner_id, origin)
        except (IdentityError, OSError) as exc:
            LOGGER.warning("entry origin not recorded: %s", exc)

    def _forget_connection(self, token: str) -> None:
        """Stop recognising one credential the provider has stopped accepting (issue #8).

        Only on ``401``. A ``403`` is a credential the provider still accepts while
        refusing one capability -- on intervals.icu the athlete ticks each permission
        separately on the consent page, so it is usually one they left unticked (issue
        #162). Forgetting it would replace the sentence that names that fix with a bare
        challenge, and the athlete would reconnect without knowing what to tick.

        This is the whole of what revocation can mean here: no provider credential is
        stored, so there is nothing to invalidate except the fingerprint that says which
        store a token opens. The plan is untouched, and the next call is a plain ``401``
        with the challenge that restarts authorization -- which a conforming MCP client
        follows on its own -- rather than a provider error it can only report. Signing in
        again resolves the same owner and the same plan (docs/account-lifecycle.md).

        A registry that cannot be written is swallowed on purpose: the request already
        has an answer, and the provider is refusing this credential either way.
        """
        try:
            forget_token_fingerprint(
                self.config.identity_db_path,
                token_fingerprint(token, hmac_key=self.config.token_hmac_key),
            )
        except IdentityError:
            LOGGER.warning("could not record an observed provider revocation")

    def _auth_failure_extra(self, owner_id: str) -> dict[str, Any]:
        """Name an open delivery reservation so reconnect resumes it, not a new set.

        Only when Intervals may already hold an effect. A 401 before any provider write
        releases the reservation, and attaching an empty view here would tell the athlete
        to retry a delivery that did not happen.
        """
        try:
            view = _unresolved_delivery_view(self._state_dir(owner_id))
        except StateStoreError:
            return {}
        if view is None or not view.get("provider_effects_outstanding"):
            return {}
        return {"unresolved_delivery": view}

    def _state_dir(self, owner_id: str) -> Path:
        return resolve_state_dir(owner_id, state_root=self.config.product_state_root)

    def _credentials(self, token: str) -> IntervalsCredentials:
        return IntervalsCredentials(token, OAUTH_ATHLETE_ID, "bearer")

    def _evidence_reader(self, token: str, state_dir: Path | None = None) -> EvidenceReader:
        if self._reader_factory is IntervalsEvidenceReader and state_dir is not None:
            # One cache for this gateway's life, so a conversation's later builds reuse the
            # structured runs it already aligned instead of downloading them again. Keyed
            # by the owner's store: every hosted token reads as athlete "0", and an owner
            # deleted and connected again comes back under a new store, so rows read for
            # the deleted account are unreachable from the deletion on.
            return IntervalsEvidenceReader(
                self._credentials(token), self.fetch, step_cache=self._step_rows,
                cache_namespace=str(state_dir),
            )
        return self._reader_factory(self._credentials(token), self.fetch)

    def _workout_transport(self, token: str) -> WorkoutTransport:
        return self._transport_factory(self._credentials(token), self.fetch)

    def _envelope(self) -> dict[str, Any]:
        return {"api_version": API_VERSION, "generated_at": _utc_iso(self._now())}

    def _instant(self) -> dt.datetime:
        """This request's instant, at the resolution a proposal records it.

        Truncated here rather than inside the projection so that preparing and applying
        agree on one timestamp: the candidate event carries it, and the proposal binds it.
        """
        return self._now().astimezone(dt.timezone.utc).replace(microsecond=0)

    def _unix_now(self) -> int:
        """This instant in whole unix seconds, which is how an envelope states its age."""
        return int(self._now().timestamp())

    def _settings(
        self, owner_id: str, body: dict[str, Any] | None = None
    ) -> tuple[str, str]:
        """The timezone and language this request runs under, for this owner.

        One read of the owner's own stored profile, with this request's ``timezone`` --
        when its schema carries one and it was sent -- standing in front of it for this
        call only. Every coach route goes through here, so "today" means the same day on
        all of them. ``body`` is omitted on the routes whose schema documents no
        timezone, so an undocumented key on one of those cannot quietly move the
        athlete's day.
        """
        return athlete_evidence.resolve_settings(
            self._state_dir(owner_id),
            timezone_override=_timezone_override(body) if body is not None else None,
        )

    def _local_date(
        self, owner_id: str, instant: dt.datetime, *, body: dict[str, Any] | None = None
    ) -> dt.date:
        """One instant as the athlete's own calendar day, never the server's.

        Takes the instant rather than reading a clock, because the two callers mean
        different instants: a withdrawal means now, and a first plan means the moment its
        proposal was issued, so that confirming a preview cannot land on a different day
        than the one the athlete was shown.
        """
        zone_name, _ = self._settings(owner_id, body)
        try:
            zone = ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise _invalid(f"unknown timezone: {zone_name!r}") from exc
        return instant.astimezone(zone).date()

    def _local_day(self, owner_id: str, body: dict[str, Any]) -> str:
        """The athlete's own day, never the server's.

        A withdrawal refuses to touch a session whose day has already passed, so which
        day it is has to be the athlete's -- their stored profile says so, and this
        request may override it for this call.
        """
        return self._local_date(owner_id, self._now(), body=body).isoformat()

    def _owner_binding(self, owner_id: str) -> str:
        scoped_owner = product_identity.owner_binding_subject(owner_id, self.config.product)
        return binding(scoped_owner, key=self.config.token_hmac_key)

    # How long a log handle is. Sixteen hex characters of a keyed SHA-256 is 64 bits,
    # which is a trade rather than a guarantee: at a million accounts the chance that any
    # two share a handle is about 3 in a hundred million, and at a hundred million
    # accounts about 3 in ten thousand. That is comfortable for a marker whose job is to
    # group one account's requests inside one operator's investigation, and it is not a
    # uniqueness claim -- a service holding accounts at that scale should lengthen this
    # rather than reason about the odds. Short because an operator reads a thousand of
    # these lines at a time.
    OWNER_LOG_HANDLE_CHARS = 16

    def owner_log_handle(self, owner_id: str | None) -> str | None:
        """The account marker printed on an access line, or ``None`` for anonymous.

        A prefix of the same keyed handle the athlete's own export returns as
        ``owner_reference`` -- documented there as the one identifier safe to quote
        publicly -- so a support mail quoting it and a log line printing it resolve to
        one account without either of them carrying the owner id, a bearer, a provider
        athlete id or anything the athlete trained.

        The key is this deployment's, so the same account logs a different handle under
        a different key, and a handle cannot be turned back into an account by anyone
        who does not already hold the registry.
        """
        if not owner_id:
            return None
        return self._owner_binding(owner_id)[: self.OWNER_LOG_HANDLE_CHARS]

    def _release_binding(self) -> str:
        """Which build of this product a proposal was issued by.

        ``release_id`` rather than any other field of the release identity, because it is
        the only one that moves when *any* of them does: it is the digest of the git
        commit, the orchestration prompt, the tool catalogue, the Skill, the executed
        package and the gateway's own domain together (``make_release_id``). A proposal is
        a statement about what a validator projected, previewed and would accept, and all
        of that is the executed package -- so binding the package alone would already be
        most of it, and binding the whole release costs nothing more and additionally
        keeps a proposal prepared against one deployment's domain from confirming against
        another's.

        ``configuration_binding`` is the wrong field: it binds the state root, the
        Intervals client and the instance, which is who the deployment *is*, not what code
        it runs. Two replicas of one release share it, which is exactly the case a rolling
        deploy has to be able to tell apart.
        """
        identity = self.config.release_identity
        if identity is None:
            # A gateway started without release variables -- a local run, a test, an
            # operator's own checkout. It is not pretending to be a release, so it says
            # so, and this value binds proposals just as strictly as a real release id
            # does: a proposal issued by an identified deployment does not open here, and
            # one issued here does not open there. What it cannot separate is two
            # unidentified processes from each other, which is the honest limit of a
            # deployment that states no identity -- and it is stamped into every proposal
            # rather than left absent, so a refusal can say that is what happened.
            return UNIDENTIFIED_RELEASE
        return identity["release_id"]

    def _issue_proposal(self, claims: dict[str, Any], *, now: dt.datetime) -> dict[str, Any]:
        """Sign one route's claims, stamped with the build that computed them.

        The release is stamped here rather than by each route's claim builder, for the
        reason ``issue_proposal`` stamps the lifetime rather than accepting one: it is a
        fact about the issuer, not about the material, and a per-route copy is a per-route
        chance to leave it out. Every proposal this gateway hands out passes through here.
        """
        return issue_proposal(
            {**claims, "release": self._release_binding()},
            key=self.config.token_hmac_key,
            now=now,
        )

    def _prepare_transaction(
        self, owner_id: str, *, claims: dict[str, Any], effect: dict[str, Any],
        preview: Any, validation: dict[str, Any], recovery_inputs: dict[str, Any],
        confirmation_required: bool, now: dt.datetime,
    ) -> dict[str, Any]:
        """Sign and hold one exact prepared record for any public transaction kind.

        Kind-specific builders still supply base/context/evidence and publication
        claims. The shared builder checks effect/context hashes and binds every other
        retained byte. Nothing here projects, validates coaching or writes a store.
        """
        if claims.get("owner") != self._owner_binding(owner_id):
            raise GatewayError(HTTPStatus.CONFLICT, "proposal_mismatch")
        record = prepare_transaction_record(
            {**claims, "release": self._release_binding()}, effect=effect, preview=preview,
            validation=validation, recovery_inputs=recovery_inputs,
            confirmation_required=confirmation_required,
        )
        issued = self._issue_proposal(record["claims"], now=now)
        self._hold(
            owner_id, HELD_TRANSACTION, key=_proposal_key(issued["proposal"]),
            digest=issued["claims"]["record_hash"], payload=record["payload"],
            until=now + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS),
        )
        return issued

    def _authenticate_transaction(
        self, owner_id: str, proposal: str, *, kind: str | tuple[str, ...],
    ) -> dict[str, Any]:
        """Authenticate for receipt lookup, with no hold, release or TTL requirement.

        A committed calendar approval can outlive all three. The existing receipt
        reader remains the only authority to resume it without another yes.
        """
        try:
            opened = open_proposal(proposal, key=self.config.token_hmac_key, now=self._now())
        except ProposalError as exc:
            raise GatewayError(HTTPStatus.CONFLICT, "proposal_mismatch", str(exc)) from exc
        if (opened["claims"].get("owner") != self._owner_binding(owner_id)
                or opened["claims"].get("kind") not in ((kind,) if isinstance(kind, str) else kind)):
            raise GatewayError(HTTPStatus.CONFLICT, "proposal_mismatch")
        return opened

    def _held_transaction(
        self, owner_id: str, proposal: str, *, kind: str, confirmed: Any,
    ) -> dict[str, Any]:
        """Uncommitted path only, AFTER the caller's durable receipt lookup.

        Expiry stays a reported fact: first plan uses the clock, warm change compares
        fresh evidence and falls back to the clock only on unreadable evidence. This
        helper never grants permission to commit; existing validators/locks still run.
        Recovery inputs returned here may only prepare a replacement after refusal.
        """
        opened = self._open_proposal(proposal, owner_id=owner_id, kind=kind)
        claims = opened["claims"]
        payload = self._held_payload(owner_id, HELD_TRANSACTION, key=_proposal_key(proposal))
        if payload is None:
            raise GatewayError(HTTPStatus.CONFLICT, "proposal_expired",
                               "the exact prepared transaction is no longer held; prepare again")
        try:
            record = verify_transaction_record(payload, claims=claims)
        except ProposalError as exc:
            raise GatewayError(HTTPStatus.CONFLICT, "proposal_mismatch", str(exc)) from exc
        if claims["confirmation_required"] and confirmed is not True:
            raise GatewayError(HTTPStatus.CONFLICT, "confirmation_required")
        return {**opened, "record": record}

    @staticmethod
    def _require_apply_fields(body: dict[str, Any]) -> None:
        unexpected = sorted(set(body) - {"proposal", "confirmed"})
        if unexpected:
            raise _invalid("apply accepts only proposal and confirmed; unexpected " + ", ".join(unexpected))

    @staticmethod
    def _transaction_calendar(proposal: str, record: dict[str, Any]) -> dict[str, Any] | None:
        calendar = record["effect"].get("calendar")
        return {"approval_key": _proposal_key(proposal), "prepared": calendar} if calendar is not None else None

    def _current_red_flags(self, owner_id: str, bound: dict[str, Any] | None = None,
                           *, day: str | None = None) -> dict[str, Any]:
        """Carry explicit session symptoms to a pending confirmation, even before a plan.

        This preserves the existing positive-symptom boundary after apply stops taking
        business inputs. Silence cannot clear the preview's positive report; unknowns
        add no refusal. The existing validator still decides whether the effect conflicts.
        """
        day = day or self._local_date(owner_id, self._now()).isoformat()
        latest = self._held_payload(owner_id, HELD_SAFETY_REPORT, key=day) or {}
        result = {**(bound or {}), **latest}
        result.update({key: True for key, value in (bound or {}).items() if value is True})
        return result

    # -- the CoachContext a client may name instead of resending (issue #355) ---------

    def _retain_context(
        self, owner_id: str, context: dict[str, Any], *, until: dt.datetime
    ) -> None:
        """Keep one CoachContext resolvable by its id until ``until``, in memory only.

        The alternative is what #355 measured. A client that caps a tool result writes a
        56 KB session to a file, and there is no way to move a file's bytes into an
        outbound argument -- so the one route that needed the context back, authoring a
        plan, was unreachable from that client at all, not merely expensive. Holding the
        response this gateway just sent, for one bounded window, is what lets
        ``{"context_id": ...}`` stand for it on prepareCoachDecision.

        What is held is exactly the object returned or accepted, ``recovery_signals``
        included, because its hash is what a proposal binds; stripping anything would
        make a context resent whole and the same context named by id hash differently.
        It never reaches the store, an export or a log; a restart forgets it; deleting
        the account forgets it. A context already held under the same hash keeps the
        later of the two expiries, and only the newest few per owner are kept, so a
        client looping ``startCoachSession`` cannot grow this without bound.
        """
        context_id = context.get("context_id")
        if not isinstance(context_id, str) or not context_id:
            return
        self._hold(
            owner_id,
            HELD_CONTEXT,
            key=context_id,
            digest=canonical_hash(context),
            payload=context,
            until=until,
        )

    def _hold(
        self,
        owner_id: str,
        kind: str,
        *,
        key: str,
        digest: str,
        payload: dict[str, Any],
        until: dt.datetime,
    ) -> None:
        """Keep one object of ``kind`` resolvable by ``key`` until ``until``, in memory.

        Same key and digest already held: the later expiry wins. Otherwise appended, and only
        the newest few of that kind per owner are kept, so a client looping a preview
        cannot grow this without bound.
        """
        with self._retention_lock:
            now = self._now()
            # Every owner's expired entries go now, not only this owner's: an athlete
            # who connected once and never came back would otherwise leave their last
            # contexts in memory until the next deploy, and a public service is mostly
            # athletes who connected once. One pass over a small dict per call.
            for other, held in list(self._held.items()):
                live = [entry for entry in held if entry.expires_at > now]
                if live:
                    self._held[other] = live
                else:
                    del self._held[other]
            entries = list(self._held.get(owner_id, []))
            for entry in entries:
                if entry.kind == kind and entry.key == key and entry.digest == digest:
                    entry.expires_at = max(entry.expires_at, until)
                    break
            else:
                entries.append(
                    _Held(
                        kind=kind,
                        key=key,
                        digest=digest,
                        payload=copy.deepcopy(payload),
                        expires_at=until,
                    )
                )
            # The bound is per kind: a preview must not evict the context it needs.
            kept: list[_Held] = []
            seen: dict[str, int] = {}
            for entry in reversed(entries):
                seen[entry.kind] = seen.get(entry.kind, 0) + 1
                if seen[entry.kind] <= RETAINED_CONTEXTS_PER_OWNER:
                    kept.append(entry)
            self._held[owner_id] = list(reversed(kept))

    def _held_payload(
        self, owner_id: str, kind: str, *, key: str, digest: str | None = None
    ) -> dict[str, Any] | None:
        """The held object of ``kind`` under ``key`` -- and ``digest``, when one is known.

        Newest first, because a context's id is a second-resolution timestamp rather
        than a content address: two sessions in one second share an id, and a
        confirmation resolves the one its proposal hashed while a preview takes the
        latest. ``None`` is every other case at once -- never issued, issued to another
        athlete, expired, or issued by a process that has since been replaced. The
        caller gets its own copy: request threads share this process.
        """
        with self._retention_lock:
            now = self._now()
            for entry in reversed(self._held.get(owner_id, [])):
                if entry.expires_at <= now or entry.kind != kind or entry.key != key:
                    continue
                if digest is not None and entry.digest != digest:
                    continue
                return copy.deepcopy(entry.payload)
        return None

    def _retained_context(
        self, owner_id: str, *, context_id: str, context_hash: str | None = None
    ) -> dict[str, Any] | None:
        """The held CoachContext with this id -- and this hash, when one is known."""
        return self._held_payload(
            owner_id, HELD_CONTEXT, key=context_id, digest=context_hash
        )

    def _forget_retained_contexts(self, owner_id: str) -> None:
        """Drop everything this process holds for one owner.

        No request path calls it any more: account erasure left the gateway with the
        deletion tools, and an operator's deletion runs in a different process, which
        cannot reach this one's memory. So an erased account's held contexts and
        proposals now expire rather than being dropped at the receipt -- an hour at
        most, in memory only, reachable by no bearer once the identity rows are gone,
        and stated in `docs/ops/privacy-requests.md` rather than left as a silence.

        A pending first-use disclosure has no one-hour expiry. It is bounded by the
        marker cache and disappears on process restart. A new owner cannot reach it.
        """
        with self._retention_lock:
            self._held.pop(owner_id, None)
            for key in tuple(self._pending_client_disclosures):
                if key[0] == owner_id:
                    del self._pending_client_disclosures[key]

    def _forget_resumes_of(self, owner_id: str, attempt_id: str) -> None:
        """Drop every held set that exists to finish this reservation.

        Clearing a reservation is the athlete saying they have checked the calendar and
        this delivery is abandoned. A set derived to finish it is that abandoned
        approval, and this process should stop honouring copies of it the moment it is
        abandoned -- otherwise a set prepared before the clear stays spendable for the
        rest of its hour.

        It matters because an ``attempt_id`` is a content hash: an athlete who abandons
        a delivery and then confirms the same one again opens a second reservation
        carrying the same id, and the ``resumes_opened_at`` check only separates the two
        when their opening seconds differ. This closes the case where they do not.
        """
        with self._retention_lock:
            held = self._held.get(owner_id)
            if not held:
                return
            self._held[owner_id] = [
                item
                for item in held
                if not (
                    item.kind == HELD_TRANSACTION
                    and (item.payload.get("effect") or {}).get("resumes_attempt_id") == attempt_id
                )
            ]


    def _context_for_prepare(self, owner_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """The CoachContext a preview runs against: sent whole, or named by its id.

        Absent is refused with the sentence that names both ways to send it. A preview
        has no proposal to read an id off, so unlike a confirmation it cannot guess
        which of an athlete's contexts the model reasoned from -- and guessing is the
        one thing this must not do, because ``constraints.red_flags`` lives in the
        context and a symptom stated in one session must not be judged against
        another session's silence.
        """
        reference = _context_reference(body)
        if reference is None:
            if not body.get("context"):
                raise _invalid(_CONTEXT_REQUIRED)
            sent = _object_field(body, "context")
            self._refuse_a_partial_resend(owner_id, sent)
            return sent
        context = self._retained_context(owner_id, context_id=reference)
        if context is None:
            raise GatewayError(HTTPStatus.CONFLICT, "context_expired", _CONTEXT_NOT_HELD)
        return context

    def _refuse_a_partial_resend(self, owner_id: str, sent: dict[str, Any]) -> None:
        """Stop a projected read being previewed against as though it were the whole one.

        A response now carries the evidence groups the turn asked for (issue #250), so a
        client that sends `context` back whole sends back *less* than the build produced.
        Nothing downstream would notice reliably: `validate_bundle` requires a handful of
        fields by name and would catch some shapes, and a check the coach's own reading
        happens to pass is not a boundary.

        What it refuses is narrow on purpose: a *subset* of the held copy of the same
        `context_id` -- fewer fields, every shared one identical. That is a projected
        response sent back, and nothing else is: a context edited in any field differs
        rather than shrinks, and a context this process no longer holds is accepted
        exactly as before, which is the after-a-restart resend this cannot verify anyway.
        Refusing more than the projection would close paths that have nothing to do with
        it, including the hand-built contexts this repository's own tests preview against.
        """
        context_id = sent.get("context_id")
        if not isinstance(context_id, str) or not context_id:
            return
        held = self._retained_context(owner_id, context_id=context_id)
        if held is None or not set(sent) < set(held):
            return
        if any(canonical_hash(held[key]) != canonical_hash(value) for key, value in sent.items()):
            return
        raise _invalid(
            "this is the context startCoachSession returned for the groups that read "
            'asked for, not the whole one; send context as {"context_id": ...} and the '
            "preview runs against the whole context this gateway still holds"
        )


    def _open_proposal(self, proposal: str, *, owner_id: str, kind: str) -> dict[str, Any]:
        """Verify one proposal belongs to this gateway, this build, this route, this athlete.

        Expiry is deliberately not refused here: whether a stale confirmation is a refusal
        or an already-finished write depends on what the store holds, which only the route
        can see.

        The build is checked on the two routes that cannot be taken back: an erasure, and
        a first plan. The signing key outlives a deploy, so without this a preview
        computed by one build could be confirmed by another with different projection,
        different preview text and a different validator, and neither of those two can be
        undone once it has been.

        Warm decisions and delivery verify their retained exact effects separately,
        retaining current validators and locks. A committed receipt is looked up before
        this helper; its replay does not depend on the ephemeral record or release.
        """
        try:
            opened = open_proposal(proposal, key=self.config.token_hmac_key, now=self._now())
        except ProposalError as exc:
            raise GatewayError(HTTPStatus.CONFLICT, "proposal_mismatch", str(exc)) from exc
        claims = opened["claims"]
        if claims.get("kind") != kind or claims.get("owner") != self._owner_binding(owner_id):
            # A proposal issued for another route, or to another athlete, confirms nothing
            # here -- even when the plan ids happen to match.
            raise GatewayError(HTTPStatus.CONFLICT, "proposal_mismatch")
        issued_under = claims.get("release")
        if not isinstance(issued_under, str):
            # Signed by this gateway's key, and carrying none of the bindings this build
            # requires: it was issued by the build immediately before this one, and its
            # lifetime outlived the deploy. Refused rather than honoured, because
            # honouring it means applying a confirmation that binds neither the plan it
            # was prepared against nor the code that prepared it -- and that is the whole
            # of what this change adds. Named in words, because a bare mismatch here
            # reads as a corrupted proposal and sends the reader looking for one.
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "proposal_mismatch",
                "this proposal was issued before this gateway began binding proposals to "
                "the build that computed them; prepare it again",
            )
        if kind in _RELEASE_BOUND_KINDS and issued_under != self._release_binding():
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "proposal_mismatch",
                "this proposal was prepared by a different build of this gateway than "
                "the one answering now; prepare it again to see what this build "
                "actually proposes",
            )
        return opened

    def _redeem_intervals_code(self, code: str) -> dict[str, Any]:
        """Trade one Intervals code for a token and remember only who it belongs to.

        The one place a provider code becomes a provider token, shared by both token
        endpoints so there is a single definition of "this athlete has connected":
        exchange with the server-held secret, refuse anything that cannot be tied to a
        stable athlete, then record the keyed fingerprint the identity registry resolves.

        The plaintext token is returned to the caller and never stored.
        """
        payload = self._post_form(
            INTERVALS_TOKEN_URL,
            {
                "client_id": self.config.intervals_client_id,
                "client_secret": self.config.intervals_client_secret,
                "code": code,
            },
        )
        access_token = payload.get("access_token")
        athlete = payload.get("athlete") if isinstance(payload.get("athlete"), dict) else {}
        athlete_id = athlete.get("id")
        if not isinstance(access_token, str) or not access_token:
            raise GatewayError(HTTPStatus.BAD_GATEWAY, "server_error", oauth=True)
        if athlete_id is None or not str(athlete_id).strip():
            # Without a stable athlete identity there is no way to say which store this
            # token may open, and guessing would be the one mistake that mixes athletes.
            raise GatewayError(HTTPStatus.BAD_GATEWAY, "server_error", oauth=True)

        try:
            owner_id = lookup_or_create_owner(
                self.config.identity_db_path, PROVIDER, str(athlete_id).strip()
            )
            scope_names = normalize_scope_names(payload.get("scope"))
            record_token_fingerprint(
                self.config.identity_db_path,
                token_fingerprint(access_token, hmac_key=self.config.token_hmac_key),
                owner_id,
                PROVIDER,
                scope_names=scope_names,
            )
        except IdentityError as exc:
            raise GatewayError(HTTPStatus.BAD_GATEWAY, "server_error", oauth=True) from exc

        return {
            "access_token": access_token,
            "scope_names": scope_names,
            "owner_id": owner_id,
        }

    # -- authorization server ---------------------------------------------------------
    #
    # The three routes below are this gateway acting as an authorization server of its
    # own, in front of Intervals, rather than forwarding a client to Intervals and
    # handing back whatever Intervals issued. The MCP entry needs that for four reasons
    # the passthrough could not satisfy: an MCP server must not accept a token minted for
    # another service, a token has to name the audience it is for, PKCE has to be
    # verified by somebody (Intervals implements none), and a leaked client-side token
    # must not be the athlete's Intervals credential itself.
    #
    # Every refusal below is recorded as it is raised, through the two helpers here. The
    # refusal the client sees stays exactly as narrow as it was -- an OAuth error code and
    # nothing else -- while what is written down says which check refused it. Both matter
    # and they are not the same audience: the client is told only what it may act on, and
    # the operator gets what an incident is reconstructed from.

    def _trusted_client_origins(self) -> frozenset[str]:
        """Which remote callback origins this deployment has verified.

        Optional identity/telemetry metadata; membership never changes admission or UX.
        """
        return frozenset({*TRUSTED_CLIENT_ORIGINS, *self.config.trusted_client_origins})

    def _blocked_client_origins(self) -> frozenset[str]:
        """Which remote callback origins this deployment refuses outright.

        Empty unless an operator filled it, and read fresh on every call for the same
        reason the trusted set is (issue #121): the refusal has to reach the client ids
        already issued on that origin, not only the registrations that come after it.
        """
        return frozenset(self.config.blocked_client_origins)

    def _oauth_refusal(
        self,
        event: str,
        reason: str,
        error: str,
        *,
        redirect_uri: Any = None,
        client_id: Any = None,
        description: str | None = None,
    ) -> GatewayError:
        """Record one OAuth refusal and return the error to raise for it."""
        security_log.emit(
            event,
            security_log.REFUSED,
            key=self.config.token_hmac_key,
            reason=reason,
            redirect_uri=redirect_uri,
            client_id=client_id,
        )
        return GatewayError(
            HTTPStatus.BAD_REQUEST,
            error,
            oauth=True,
            extra={"error_description": description} if description else None,
        )

    def _refuse_registration(
        self,
        reason: str,
        *,
        redirect_uri: Any = None,
        error: str = "invalid_redirect_uri",
    ) -> GatewayError:
        """``_oauth_refusal`` for registration, which says what a person can do next.

        RFC 7591 gives one error code for every bad callback, so a client cannot tell a
        malformed URI from a perfectly formed one on an origin this deployment does not
        trust -- and those have opposite fixes. The description is the difference, and it
        is the one OAuth refusal in this gateway that carries one: whoever reads it is a
        developer or an athlete looking at a connector that will not connect, and without
        it the only signal is a connection that fails for no stated reason.

        It states policy, never the request: the rejected URI is not echoed back, and
        nothing here varies with what was sent beyond which of the two checks refused it.
        A reason with no text written for it falls back to the bare RFC error rather than
        failing the request -- a missing sentence is not a reason to answer ``500``.
        """
        return self._oauth_refusal(
            security_log.CLIENT_REGISTRATION,
            reason,
            error,
            redirect_uri=redirect_uri,
            description=_REGISTRATION_REFUSALS.get(reason),
        )

    def start_authorization(
        self, query: dict[str, str], *, base_url: str
    ) -> BrowserResponse:
        """Begin one authorization: the redirect to Intervals, or the page that precedes it.

        Everything the client asked for that must survive the round trip -- which client
        it is, where to come back to, its own ``state``, its PKCE challenge, the resource
        it wants a token for -- is sealed into the ``state`` this gateway sends to
        Intervals. That is what keeps the server stateless without letting the client
        rewrite its own request halfway through: the values come back inside a MAC this
        gateway alone can make.

        The requested callback has to be one this ``client_id`` registered. PKCE alone
        does not cover this: whoever *starts* a flow holds the verifier, so an attacker
        who can name an arbitrary callback under a client id anyone may present receives
        the code at their own address and redeems it themselves.

        Every structurally valid, unblocked callback proceeds directly to Intervals.
        Verified origins are identity metadata only (owner decision, issue #403).

        Refusals here are plain ``400``s rather than redirects. A redirect_uri that has
        not been checked is not somewhere to send an error.
        """
        client_id = str(query.get("client_id") or "")
        if query.get("response_type") != "code":
            raise self._oauth_refusal(
                security_log.AUTHORIZATION,
                security_log.UNSUPPORTED_RESPONSE_TYPE,
                "unsupported_response_type",
                client_id=client_id,
            )
        registered = self._registered_redirect_uris(client_id)
        try:
            redirect_uri = _client_redirect_uri(query.get("redirect_uri"))
        except GatewayError:
            raise self._oauth_refusal(
                security_log.AUTHORIZATION,
                security_log.INVALID_REDIRECT_URI,
                "invalid_request",
                client_id=client_id,
            ) from None
        if not any(_redirect_uri_matches(redirect_uri, known) for known in registered):
            raise self._oauth_refusal(
                security_log.AUTHORIZATION,
                security_log.REDIRECT_NOT_REGISTERED,
                "invalid_request",
                redirect_uri=redirect_uri,
                client_id=client_id,
            )
        admission, _ = _client_admission(
            redirect_uri,
            trusted=self._trusted_client_origins(),
            blocked=self._blocked_client_origins(),
        )
        if admission == CLIENT_INVALID:
            raise self._oauth_refusal(
                security_log.AUTHORIZATION,
                security_log.INVALID_REDIRECT_URI,
                "invalid_request",
                redirect_uri=redirect_uri,
                client_id=client_id,
            )
        if admission == CLIENT_BLOCKED:
            # The origin lists are asked again here, not only at registration (issue
            # #121). A registration is sealed into the id it issued and never expires,
            # which is what keeps a working connector alive across restarts -- and would
            # also mean a block refused only *new* clients while every id already issued
            # kept bringing athletes through consent. With no client table to delete from,
            # this is the lever: a blocked origin stops authorizing, for the clients that
            # already exist as well as the ones that do not.
            raise self._oauth_refusal(
                security_log.AUTHORIZATION,
                security_log.BLOCKED_REDIRECT_ORIGIN,
                "invalid_request",
                redirect_uri=redirect_uri,
                client_id=client_id,
            )
        # RFC 8707, and the MCP authorization spec's "echo the `resource` parameter
        # throughout the flow": this deployment serves exactly one protected resource, so
        # a request naming a different one is asking for a token this server has no way
        # to issue. Refused here rather than at the token endpoint, which is before the
        # athlete has been sent to Intervals to consent to anything.
        resource = str(query.get("resource") or "").strip()
        canonical_resource = _canonical_resource(base_url)
        if resource and resource != canonical_resource:
            raise self._oauth_refusal(
                security_log.AUTHORIZATION,
                security_log.RESOURCE_MISMATCH,
                "invalid_target",
                redirect_uri=redirect_uri,
                client_id=client_id,
            )
        challenge = str(query.get("code_challenge") or "").strip()
        if not challenge or query.get("code_challenge_method") != "S256":
            # Advertised as required, and now required in fact: without a challenge there
            # is nothing binding the code to the client that asked for it.
            raise self._oauth_refusal(
                security_log.AUTHORIZATION,
                security_log.MISSING_PKCE_CHALLENGE,
                "invalid_request",
                redirect_uri=redirect_uri,
                client_id=client_id,
            )
        # Resolve provider scope before sealing the authorization request.
        provider_scope = _intervals_scope(
            query.get("scope"), allowed_scopes=self.config.intervals_oauth_scopes
        )
        request = {
            "client_id": client_id,
            "client_redirect_uri": redirect_uri,
            "client_state": str(query.get("state") or ""),
            "code_challenge": challenge,
            # Sealed whether or not the client named it. It used to carry whatever was
            # sent including nothing, which left the token endpoint comparing an empty
            # string against an empty string and calling that a binding (issue #284).
            # There is one resource; a code is for that one.
            "resource": canonical_resource,
            "scope": provider_scope,
        }
        security_log.emit(
            security_log.AUTHORIZATION,
            security_log.ACCEPTED,
            key=self.config.token_hmac_key,
            redirect_uri=redirect_uri,
            client_id=client_id,
        )
        return BrowserResponse.redirect(self._provider_authorization(request, base_url=base_url))

    def _provider_authorization(
        self,
        request: dict[str, Any],
        *,
        base_url: str,
    ) -> str:
        """Seal one settled authorization request into a ``state`` and address Intervals.

        """
        sealed = dict(request)
        # Not carried into the state: the provider is told the scope directly, and a copy
        # of it inside the state would be a second answer to a question the token endpoint
        # asks the *provider's* reply, not the request.
        scope = str(sealed.pop("scope", "") or "")
        sealed["iat"] = self._unix_now()
        sealed = product_identity.product_claims(sealed, self.config.product)
        state = token_envelope.seal(
            sealed,
            kind=token_envelope.AUTHORIZE_STATE,
            key=self.config.token_hmac_key,
        )
        return _with_query(
            INTERVALS_AUTHORIZE_URL,
            {
                "client_id": self.config.intervals_client_id,
                # Intervals redirects here, never to the client: the client's own URI is
                # in the state and is honoured on the way back out.
                "redirect_uri": f"{base_url}{CALLBACK_PATH}",
                "state": state,
                "scope": scope,
            },
        )

    def complete_authorization(
        self, query: dict[str, str], *, base_url: str
    ) -> BrowserResponse:
        """Turn Intervals' answer into this gateway's own code, and return where to go.

        The provider code is redeemed here, server-side, so the client never sees a
        provider credential at any point in the flow. What it receives instead is an
        authorization code of this gateway's own: the Intervals token sealed together
        with the PKCE challenge it must later answer for.

        An upstream refusal comes back as ``access_denied`` and nothing else. Which
        provider said no, and why, is between the athlete and Intervals.

        """
        try:
            opened = token_envelope.open_envelope(
                query.get("state"),
                kind=token_envelope.AUTHORIZE_STATE,
                key=self.config.token_hmac_key,
                now=self._now(),
                max_age_seconds=AUTHORIZE_STATE_TTL_SECONDS,
            )
        except EnvelopeError as exc:
            # Without a state this gateway issued there is no client to redirect to, so
            # this is the one failure the athlete sees as a bare error.
            raise self._oauth_refusal(
                security_log.PROVIDER_CALLBACK,
                security_log.UNKNOWN_AUTHORIZE_STATE,
                "invalid_request",
            ) from exc

        if not product_identity.token_product(opened, self.config.product):
            raise self._oauth_refusal(
                security_log.PROVIDER_CALLBACK, security_log.UNKNOWN_AUTHORIZE_STATE,
                "invalid_request",
            )
        redirect_uri = str(opened.get("client_redirect_uri") or "")
        client_state = str(opened.get("client_state") or "")
        client_id = str(opened.get("client_id") or "")
        code = query.get("code")
        if query.get("error") or not isinstance(code, str) or not code.strip():
            security_log.emit(
                security_log.PROVIDER_CALLBACK,
                security_log.REFUSED,
                key=self.config.token_hmac_key,
                reason=security_log.PROVIDER_DENIED,
                redirect_uri=redirect_uri,
                client_id=client_id,
            )
            return BrowserResponse.redirect(
                _client_redirect(redirect_uri, {"error": "access_denied"}, client_state),
            )
        try:
            redeemed = self._redeem_intervals_code(code.strip())
        except GatewayError:
            security_log.emit(
                security_log.PROVIDER_CALLBACK,
                security_log.REFUSED,
                key=self.config.token_hmac_key,
                reason=security_log.PROVIDER_EXCHANGE_FAILED,
                redirect_uri=redirect_uri,
                client_id=client_id,
            )
            return BrowserResponse.redirect(
                _client_redirect(redirect_uri, {"error": "access_denied"}, client_state),
            )

        security_log.emit(
            security_log.PROVIDER_CALLBACK,
            security_log.ACCEPTED,
            key=self.config.token_hmac_key,
            redirect_uri=redirect_uri,
            client_id=client_id,
        )
        self._record_entry(str(redeemed.get("owner_id") or ""), redirect_uri)
        issued = token_envelope.seal(
            product_identity.product_claims({
                "intervals_token": redeemed["access_token"],
                # Carried so the token endpoint can state the granted scope without a
                # second provider call; it is the provider's own answer, normalized.
                "scope": ",".join(redeemed["scope_names"]),
                "code_challenge": opened.get("code_challenge"),
                # Which registration this code belongs to, carried the whole way so the
                # token endpoint can refuse a code redeemed under another client's id.
                "client_id": client_id,
                "client_redirect_uri": redirect_uri,
                "resource": opened.get("resource"),
                "iat": self._unix_now(),
            }, self.config.product),
            kind=token_envelope.AUTHORIZATION_CODE,
            key=self.config.token_hmac_key,
        )
        return BrowserResponse.redirect(
            _client_redirect(redirect_uri, {"code": issued}, client_state),
        )

    def _revocation_epoch(self, provider_token: str) -> int | None:
        """The owner's ``revoked_after`` at this instant, for a fresh access token to carry.

        ``None`` when it cannot be read -- an owner this fingerprint does not resolve to,
        or a registry that failed to answer -- and ``None`` is deliberately not the same
        as `0`. The caller treats `None` as "leave the claim off", not "never revoked":
        stamping `0` on a lookup failure would tell every future call this token was
        issued before any revocation that in fact already happened, refusing it for the
        rest of its life. Leaving the claim off instead falls back to the `iat` check that
        already covers every token minted before this claim existed.

        Never refuses issuance itself. The credential inside this token was just proven
        live by the OAuth exchange that produced it, so an owner that briefly fails to
        resolve here is not a reason to withhold the token -- only a reason not to also
        claim an epoch this call cannot vouch for.
        """
        try:
            owner_id = self.resolve_owner(provider_token)
        except GatewayError:
            return None
        try:
            revoked = revoked_after(self.config.identity_db_path, owner_id)
        except IdentityError:
            return None
        return 0 if revoked is None else revoked

    def issue_access_token(self, form: dict[str, str], *, base_url: str) -> dict[str, Any]:
        """Redeem this gateway's own authorization code for its own access token.

        Four things must hold, and each is checked against the code's own sealed contents
        rather than against anything remembered: the caller is the client the code was
        issued to, it holds the verifier for the challenge sent at authorize time, it is
        coming back to the redirect URI it named, and it is not quietly asking for a token
        for a different resource.

        **Single use is enforced, not approximated.** A short window and PKCE were once
        the whole of it, on the reasoning that a stateless server cannot remember a
        redemption. That is a smaller claim than an authorization code is supposed to
        carry: a code is a one-time credential, and "too short to reach" is not "spent"
        (issue #284). One row in the identity registry now says so, claimed atomically,
        holding a keyed one-way handle of the code and nothing else -- not the code, not
        the provider token inside it, not the verifier. The credential store this product
        deliberately does not keep is still not kept.

        The claim is taken *after* every other check passes, so a caller holding a stolen
        code but not its verifier cannot spend somebody else's code to deny them the
        connection.

        No refresh token and no ``expires_in``: Intervals issues neither, and its access
        tokens do not expire on a schedule. Claiming a lifetime this server cannot honour
        would have clients re-authorizing on a timer that means nothing. When the
        provider does end the credential, the athlete finds out the way MCP intends --
        a ``401`` on the next call, with the challenge that restarts this flow. Should
        Intervals ever issue refresh tokens, the upgrade is a fourth envelope kind here,
        not a change to what the client does.
        """
        presented = str(form.get("client_id") or "")
        grant_type = form.get("grant_type")
        if grant_type == "refresh_token":
            # Intervals issues no refresh tokens, so there is none to present. Saying so
            # plainly makes the client re-authorize instead of retrying forever.
            raise self._token_refusal(
                security_log.NO_REFRESH_GRANT, "invalid_grant", client_id=presented
            )
        if grant_type != "authorization_code":
            raise self._token_refusal(
                security_log.UNSUPPORTED_GRANT_TYPE,
                "unsupported_grant_type",
                client_id=presented,
            )
        try:
            opened = token_envelope.open_envelope(
                form.get("code"),
                kind=token_envelope.AUTHORIZATION_CODE,
                key=self.config.token_hmac_key,
                now=self._now(),
                max_age_seconds=AUTHORIZATION_CODE_TTL_SECONDS,
            )
        except EnvelopeError as exc:
            raise self._token_refusal(
                security_log.INVALID_AUTHORIZATION_CODE, "invalid_grant", client_id=presented
            ) from exc
        if not product_identity.token_product(opened, self.config.product):
            raise self._token_refusal(
                security_log.INVALID_AUTHORIZATION_CODE, "invalid_grant", client_id=presented
            )
        client_id = str(opened.get("client_id") or "")
        if presented != client_id:
            # A public client authenticates with nothing, so ``client_id`` is all it can
            # present -- and presenting it is what stops a code issued to one registration
            # from being redeemed as another's. ``400`` rather than ``401``: nothing was
            # attempted in an ``Authorization`` header, so there is no challenge to reissue.
            # The event names the *code's* client, which is the flow this belongs to.
            raise self._token_refusal(
                security_log.CLIENT_MISMATCH, "invalid_client", client_id=client_id
            )
        if not _pkce_verified(form.get("code_verifier"), opened.get("code_challenge")):
            raise self._token_refusal(
                security_log.PKCE_VERIFICATION_FAILED, "invalid_grant", client_id=client_id
            )
        if form.get("redirect_uri") != opened.get("client_redirect_uri"):
            raise self._token_refusal(
                security_log.REDIRECT_MISMATCH, "invalid_grant", client_id=client_id
            )
        # Both sides, every time. The sealed value is what the authorization was bound
        # to and is always this deployment's own resource; the request's value is checked
        # against it when present. Omitting it no longer skips a comparison, because the
        # comparison that matters is against the code rather than against the request.
        sealed_resource = str(opened.get("resource") or "")
        requested_resource = str(form.get("resource") or "")
        if sealed_resource != _canonical_resource(base_url) or (
            requested_resource and requested_resource != sealed_resource
        ):
            raise self._token_refusal(
                security_log.RESOURCE_MISMATCH, "invalid_target", client_id=client_id
            )
        # Last, and only once everything else has passed: see the docstring.
        if not self._spend_authorization_code(str(form.get("code") or "")):
            raise self._token_refusal(
                security_log.CODE_ALREADY_REDEEMED, "invalid_grant", client_id=client_id
            )

        scope = str(opened.get("scope") or "")
        provider_token = opened.get("intervals_token")
        payload: dict[str, Any] = {
            "intervals_token": provider_token,
            # The audience this token may be presented to, and nowhere else. A copy
            # replayed against another deployment of this same code is refused there.
            "aud": f"{base_url}{MCP_PATH}",
            "scope": scope,
            # For the security log alone: what lets an authenticated call on `/mcp`
            # be attributed to the registration whose flow issued it. Nothing
            # authorizes on it -- the audience above is the binding.
            #
            # The handle, not the `client_id` itself. The id is a sealed registration
            # of its own and carrying it here would make every access token, sent on
            # every request for the life of the connection, most of a kilobyte to say
            # one 16-character thing.
            "client": security_log.client_fingerprint(
                client_id, key=self.config.token_hmac_key
            ),
            "iat": self._unix_now(),
        }
        # Which source this authorization was handed to, when nobody has verified it.
        #
        # The athlete consented at Intervals, which names this coach and cannot name the
        # client that sent them there; the client names itself and is not believed. What
        # is left that is both true and cheap is the callback origin this deployment
        # validated one hop ago, and it exists only here -- a bearer carries no redirect
        # URI, and `entry_origins` reduces every unverified origin to the one word
        # `unverified` so an anonymous registration cannot choose what a column stores.
        # Sealed here, it survives to every later request without a table and without a
        # second lookup (issue #409).
        #
        # Only for the unverified case, because that is the only case anybody is told
        # about: a token minted for claude.ai or chatgpt.com carries no origin claim at
        # all, and neither does one minted before this claim existed -- which is what
        # keeps an old grant working rather than reconnecting.
        admission, origin = _client_admission(
            str(opened.get("client_redirect_uri") or ""),
            trusted=self._trusted_client_origins(),
            blocked=self._blocked_client_origins(),
        )
        if admission == CLIENT_UNVERIFIED and origin:
            payload["client_origin"] = origin
        # The registry's revocation instant *as of this issuance*, so a reconnect inside
        # the same second as a revocation can prove it happened after -- something `iat`
        # alone cannot say once both land in the same whole second. Left off (not stamped
        # as `0`) when the owner cannot be resolved here: a wrong epoch would wrongly
        # refuse every call this token ever makes, where omitting it just falls back to
        # the `iat` check below, exactly as every token minted before this claim existed
        # already does.
        if isinstance(provider_token, str) and provider_token:
            epoch = self._revocation_epoch(provider_token)
            if epoch is not None:
                payload["revocation_epoch"] = epoch
        access_token = token_envelope.seal(
            product_identity.product_claims(payload, self.config.product),
            kind=token_envelope.ACCESS_TOKEN,
            key=self.config.token_hmac_key,
        )
        security_log.emit(
            security_log.TOKEN_ISSUANCE,
            security_log.ACCEPTED,
            key=self.config.token_hmac_key,
            redirect_uri=str(opened.get("client_redirect_uri") or ""),
            client_id=client_id,
        )
        return {"token_type": "Bearer", "access_token": access_token, "scope": scope}

    def _spend_authorization_code(self, code: str) -> bool:
        """Claim this code once, or report that somebody already did.

        Fails closed. A registry that cannot answer cannot promise the code is unspent,
        and quietly reverting to "a short window and PKCE" would drop the guarantee at
        exactly the moment there is no evidence either way. The athlete's existing
        connections are unaffected -- they hold tokens already -- so what a registry
        outage costs is new authorizations, which is what a registry outage costs
        everywhere else in this flow.
        """
        fingerprint = token_fingerprint(code, hmac_key=self.config.token_hmac_key)
        now = self._unix_now()
        try:
            return spend_authorization_code(
                self.config.identity_db_path,
                fingerprint,
                # The code was opened within its TTL to get here, so this covers the rest
                # of its life with room to spare and the row is swept after.
                expires_at=now + AUTHORIZATION_CODE_TTL_SECONDS,
                now=now,
            )
        except (IdentityError, OSError) as exc:
            LOGGER.exception("authorization code could not be claimed as spent")
            raise GatewayError(
                HTTPStatus.INTERNAL_SERVER_ERROR, "server_error", oauth=True
            ) from exc

    def _token_refusal(
        self, reason: str, error: str, *, client_id: str
    ) -> GatewayError:
        """``_oauth_refusal`` for the token endpoint, which never names a callback."""
        return self._oauth_refusal(
            security_log.TOKEN_ISSUANCE, reason, error, client_id=client_id
        )

    def resolve_mcp_owner(
        self, token: str | None, *, base_url: str | None
    ) -> tuple[str, str, str | None]:
        """Resolve one MCP bearer to ``(owner, provider credential, client origin)``, or refuse.

        The bearer here is only ever an envelope this gateway sealed. A bare Intervals
        token presented on ``/mcp`` is refused exactly like any other unopenable value:
        the athlete's provider credential is not an identity this entry accepts, which is
        the whole point of the change.

        The provider credential comes back out for the route handlers, which need it as
        what it is -- the credential for this athlete's own Intervals calls.

        The third value is the callback origin this deployment validated when the token
        was issued, and only when nobody had verified it (``issue_access_token``). It is
        ``None`` for a verified platform, for a loopback client, and for every token
        minted before the claim existed -- which is how an old grant keeps working
        without being reconnected. Nothing authorizes on it either; it decides one
        sentence in one answer (issue #409).
        """
        if token is None or base_url is None:
            raise self._mcp_refusal(security_log.MISSING_BEARER)
        try:
            opened = token_envelope.open_envelope(
                token,
                kind=token_envelope.ACCESS_TOKEN,
                key=self.config.token_hmac_key,
                now=self._now(),
                max_age_seconds=None,
            )
        except EnvelopeError as exc:
            raise self._mcp_refusal(security_log.UNRECOGNIZED_TOKEN) from exc
        # The handle the token endpoint put here, not a client id: see `issue_access_token`
        # for why the id itself does not travel in a token sent on every request.
        client = str(opened.get("client") or "")
        audience = str(opened.get("aud") or "")
        if not product_identity.token_product(opened, self.config.product):
            raise self._mcp_refusal(security_log.AUDIENCE_MISMATCH, client=client)
        if audience.casefold() != f"{base_url}{MCP_PATH}".casefold():
            raise self._mcp_refusal(security_log.AUDIENCE_MISMATCH, client=client)
        provider_token = opened.get("intervals_token")
        if not isinstance(provider_token, str) or not provider_token:
            raise self._mcp_refusal(security_log.UNRECOGNIZED_TOKEN, client=client)
        # The identity registry stays the single answer to "whose store is this": an
        # envelope for a token that has since stopped being recognised resolves to
        # nothing, exactly as a bare token would have.
        try:
            owner_id = self.resolve_owner(provider_token)
        except GatewayError:
            raise self._mcp_refusal(security_log.UNKNOWN_OWNER, client=client) from None
        # A revocation the athlete asked for has to outlive the credential behind it.
        # Deleting the fingerprints alone is not enough: this token carries the provider
        # credential rather than a fingerprint, so recording that credential again -- the
        # athlete reconnecting on a token Intervals still accepts -- would resolve it once
        # more. Every token issued before the revocation is refused here instead.
        try:
            revoked = revoked_after(self.config.identity_db_path, owner_id)
        except IdentityError:
            raise self._mcp_refusal(security_log.UNKNOWN_OWNER, client=client) from None
        issued_at = opened.get("iat")
        if revoked is not None:
            # `revocation_epoch` is the registry's `revoked_after` as it stood at
            # issuance -- clock-precision-independent, so it is the one that decides
            # whenever it is present. Two whole-second timestamps landing on the same
            # second is exactly the case `iat` alone cannot resolve: a token minted the
            # same second as a revocation is provably after it if its own epoch already
            # reflects that revocation, regardless of what `iat` says. Absent -- an
            # envelope minted before this claim existed -- falls back to `iat` alone,
            # unchanged from before this claim existed.
            if "revocation_epoch" in opened:
                epoch = opened.get("revocation_epoch")
                if (
                    not isinstance(epoch, int)
                    or isinstance(epoch, bool)
                    or epoch < revoked
                ):
                    raise self._mcp_refusal(security_log.UNRECOGNIZED_TOKEN, client=client)
            elif (
                not isinstance(issued_at, int)
                or isinstance(issued_at, bool)
                or issued_at <= revoked
            ):
                raise self._mcp_refusal(security_log.UNRECOGNIZED_TOKEN, client=client)
        # One event per authenticated request, not per connection: a stateless server has
        # no connection to attach it to, and the volume is the same order as the request
        # line already written for every call.
        security_log.emit(
            security_log.MCP_AUTHENTICATION,
            security_log.ACCEPTED,
            key=self.config.token_hmac_key,
            client_handle=client,
        )
        origin = opened.get("client_origin")
        return owner_id, provider_token, (origin if isinstance(origin, str) and origin else None)

    def _mcp_refusal(self, reason: str, *, client: str = "") -> GatewayError:
        """One refused ``/mcp`` authentication, recorded and answered as ``401``.

        Never an OAuth error body: this boundary answers with the RFC 9728 challenge that
        restarts authorization, and the reason for the refusal is written down rather than
        told to whoever presented the token.
        """
        security_log.emit(
            security_log.MCP_AUTHENTICATION,
            security_log.REFUSED,
            key=self.config.token_hmac_key,
            reason=reason,
            client_handle=client,
        )
        return GatewayError(HTTPStatus.UNAUTHORIZED, "unauthorized")

    def register_client(self, body: dict[str, Any]) -> dict[str, Any]:
        """Register one MCP client into the ``client_id`` it is handed, never into a table.

        RFC 7591 registration, answered by sealing what was registered -- the redirect
        URIs, and when -- into the id itself. The id is therefore the registration: it
        opens only under this gateway's key, so a client that presents one has proven it
        received it here, and the URIs it may come back to arrive with it. That keeps the
        server stateless in the way the rest of this product is stateless (see
        ``token_envelope``): no client table to persist, share between replicas, or expire.

        It does not expire either. A registration that stopped opening after some number
        of days would take a working connector down with no failure anyone could act on,
        and there is nothing time-limited about "this client asked to come back here".

        Public, exactly: ``token_endpoint_auth_method`` is ``none`` and no secret is
        issued, because the client is a program the athlete's agent runs and could not
        keep one. The Intervals secret stays in this process, and the Intervals client id
        stays what it always was -- this gateway's own credential upstream, not something
        an MCP client may present as its identity.

        A URI that fails the scheme policy fails the whole registration rather than being
        dropped from it: a client told it is registered, whose callback silently is not,
        fails later at authorize time with nothing to connect the two.

        **Registering grants nothing.** A ``client_id`` is a statement about where a code
        may be sent, not permission to receive one: every authorization under it is still
        classified by ``_client_admission``, and an unverified origin still has to be
        approved by the athlete before it reaches Intervals. So this endpoint checks the
        shape of a callback, its size, and whether its origin has been blocked outright --
        and nothing else. Until 1.4.1 it also refused every origin nobody had validated,
        which stopped an attacker's callback here but stopped every legitimate new hosted
        client with it (issue #403).

        Blocked is checked here as well as at authorize time so a refused origin is told
        so at the first step rather than after a person has clicked something.

        Intervals never sees a client's redirect URI at all, so it validates only this
        gateway's own callback -- one URI, registered once by the operator.
        """
        submitted = body.get("redirect_uris")
        if not isinstance(submitted, list) or not submitted:
            raise self._refuse_registration(security_log.INVALID_REDIRECT_URI)
        if len(submitted) > MAX_REGISTERED_REDIRECT_URIS:
            raise self._refuse_registration(security_log.REGISTRATION_TOO_LARGE)
        # Read and bounded here, with the other size check, rather than beside the echo
        # it feeds. Below the acceptance event it produced two lines for one request that
        # registered nothing -- `accepted` and then `refused` -- which an operator cannot
        # tell from a client that registered and then failed at something else. This
        # endpoint is anonymous, so that log is the only record of what it did.
        raw_name = body.get("client_name")
        client_name = raw_name if isinstance(raw_name, str) and raw_name.strip() else None
        if client_name is not None and len(client_name) > MAX_REGISTERED_CLIENT_NAME_CHARACTERS:
            # RFC 7591's code for metadata this server will not accept, rather than the
            # callback code: nothing is wrong with the redirect URIs here.
            raise self._refuse_registration(
                security_log.REGISTRATION_TOO_LARGE, error="invalid_client_metadata"
            )
        trusted = self._trusted_client_origins()
        blocked = self._blocked_client_origins()
        redirect_uris: list[str] = []
        for uri in submitted:
            # Length before shape: a value refused for being enormous is refused for
            # that, rather than parsed first and then reported as a malformed callback.
            if isinstance(uri, str) and len(uri) > MAX_REGISTERED_REDIRECT_URI_CHARACTERS:
                raise self._refuse_registration(security_log.REGISTRATION_TOO_LARGE)
            checked = _redirect_uri(uri)
            if checked is None:
                raise self._refuse_registration(
                    security_log.INVALID_REDIRECT_URI,
                    # Only a value that is already a well-formed callback is worth naming
                    # an origin for; anything else is written as absent by `emit`.
                    redirect_uri=uri,
                )
            admission, _ = _client_admission(checked, trusted=trusted, blocked=blocked)
            if admission == CLIENT_INVALID:
                # Refuse invalid origins even for registrations issued by older code.
                raise self._refuse_registration(
                    security_log.INVALID_REDIRECT_URI, redirect_uri=checked
                )
            if admission == CLIENT_BLOCKED:
                raise self._refuse_registration(
                    security_log.BLOCKED_REDIRECT_ORIGIN, redirect_uri=checked
                )
            redirect_uris.append(checked)
        issued_at = self._unix_now()
        client_id = token_envelope.seal(
            product_identity.product_claims({"redirect_uris": redirect_uris, "iat": issued_at}, self.config.product),
            kind=token_envelope.CLIENT_REGISTRATION,
            key=self.config.token_hmac_key,
        )
        security_log.emit(
            security_log.CLIENT_REGISTRATION,
            security_log.ACCEPTED,
            key=self.config.token_hmac_key,
            # One origin, not all of them: a client registering several callbacks
            # registers them on one origin in every case this product has seen, and the
            # event is a handle for the flow rather than a copy of the request.
            redirect_uri=redirect_uris[0],
            client_id=client_id,
        )
        registered = {
            "client_id": client_id,
            "client_id_issued_at": issued_at,
            "redirect_uris": redirect_uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        }
        if client_name is not None:
            # Echoed because RFC 7591 says a registered value comes back, not because
            # anything here reads it: the name is what the client calls itself.
            registered["client_name"] = client_name
        return registered

    def _registered_redirect_uris(self, client_id: str) -> list[str]:
        """Open one ``client_id`` back into the callbacks it registered, or refuse.

        A value this gateway did not seal -- an invented id, a tampered one, the Intervals
        client id, an envelope of another kind -- opens as nothing, and nothing is what
        distinguishes a registered client here. The refusal says only
        ``unauthorized_client``, for the same reason the envelope refuses without saying
        which check failed.
        """
        try:
            opened = token_envelope.open_envelope(
                client_id,
                kind=token_envelope.CLIENT_REGISTRATION,
                key=self.config.token_hmac_key,
                now=self._now(),
                max_age_seconds=None,
            )
        except EnvelopeError as exc:
            raise self._unknown_client(client_id) from exc
        if not product_identity.token_product(opened, self.config.product):
            raise self._unknown_client(client_id)
        uris = opened.get("redirect_uris")
        if not isinstance(uris, list) or not uris or not all(isinstance(u, str) for u in uris):
            raise self._unknown_client(client_id)
        return uris

    def _unknown_client(self, client_id: str) -> GatewayError:
        return self._oauth_refusal(
            security_log.AUTHORIZATION,
            security_log.UNKNOWN_CLIENT,
            "unauthorized_client",
            client_id=client_id,
        )

    def permission_diagnostic(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """Classify what this connection can read *now*, one live provider read each.

        Both classifications are answers the provider gave to this request. The recorded
        scope list is not: it is the `scope` string the token response carried when the
        connection was made, kept as provenance and named for what it is. On 2026-08-18 a
        token whose record said `CALENDAR:WRITE` could not read the calendar at all, and
        this diagnostic reported the record -- so the first hosted delivery failed with an
        unexplained `403` while the only live check here, Settings, said `readable`
        (issue #162). A capability the product depends on is worth a request.
        """
        del body
        fingerprint = token_fingerprint(token, hmac_key=self.config.token_hmac_key)
        scopes = scopes_for_fingerprint(self.config.identity_db_path, fingerprint)
        answer = {
            "status": "passed",
            **self._envelope(),
            "scopes_recorded_at_authorization": list(scopes) if scopes is not None else None,
            "settings_read": self._probe_settings_read(token),
            "calendar_read": self._probe_calendar_read(token),
            # Which account this is, in words. The two probes above say what the
            # connection may do; without this the athlete still cannot tell a normal
            # account from a review account, which is the mix-up that pushed a workout to
            # the wrong calendar (issue #396).
            "connected_account": self._connected_account(owner_id, token),
        }
        # "Am I connected?" is how a new athlete's first conversation often opens, and
        # models answer it with this tool rather than the status read -- so without this
        # the one-line ways to a first plan never reached them (issue #578). The same
        # offer the status read makes: stored records only, no activity read. A store it
        # cannot locate or read costs only the offer; the diagnostic still answers.
        try:
            state_dir = self._state_dir(owner_id)
            if not (state_dir / "store.json").is_file():
                answer["first_plan"] = _first_plan(
                    athlete_evidence.load_evidence(state_dir), training_seen=None
                )
        except (StateStoreError, AthleteEvidenceError):
            pass
        return answer

    def _registered_athlete_id(self, owner_id: str) -> str | None:
        """Which provider athlete this owner is, or ``None`` when the registry cannot say.

        The one place both the account binding and the account label ask that question, so
        they are two answers about one row and not two rules about what the row means. It
        is not one *read*: a prepare and an apply each call it twice, once for the handle
        the set is bound to and once for the label the athlete is shown. Threading a
        single id through both would add a parameter every caller has to pass correctly to
        remove a repeat of one indexed lookup in the same process -- and the failure it
        would prevent is already the safe direction, since two reads that disagreed would
        refuse a write rather than misdirect one.

        A registry that cannot be read costs a warning and ``None``. This is never the
        subject of the call it is attached to -- a diagnostic reports it, and a delivery
        refuses -- so raising here would turn an operator's problem into a failed coaching
        turn without telling anybody more.
        """
        try:
            return provider_athlete_for_owner(
                self.config.identity_db_path, owner_id, PROVIDER
            )
        except IdentityError as exc:
            LOGGER.warning("connected account not resolved: %s", exc)
            return None

    def _account_binding(self, owner_id: str) -> dict[str, str] | None:
        """The keyed handle for the account this owner *is*, from the identity row alone.

        No provider request and no caller argument reaches this: the row was written by
        the authorization that created the owner, so what comes back is the same fact the
        bearer already proved. ``None`` means the registry has no row for this owner,
        which no authorized request should be able to produce -- it is returned rather
        than raised so a diagnostic can report it instead of failing.
        """
        athlete_id = self._registered_athlete_id(owner_id)
        if athlete_id is None:
            return None
        return connected_account.binding(
            PROVIDER, athlete_id, hmac_key=self.config.token_hmac_key
        )

    def _connected_account(self, owner_id: str, token: str) -> dict[str, Any]:
        """Name the account behind this bearer, or say plainly that it could not be named.

        Two facts, and they come from different places on purpose. *Which* account this is
        comes from the identity row; what it is *called* comes from one live
        `GET /api/v1/athlete/0`. The label is read for this response and dropped -- it is
        never written to PlanState, a receipt, an export, an analytics counter, or a log
        line -- so the product still holds no email address between requests.

        No failure of the provider read reaches the caller. A denied Settings permission,
        an expired token, a connection that never opened, a body that stalled or was cut
        short mid-read and an answer that was not HTTP all cost the label, never the call
        the label was attached to -- which is the whole point of resolving it here rather
        than inside the preview hash.
        """
        athlete_id = self._registered_athlete_id(owner_id)
        profile: dict[str, Any] | None = None
        reason: str | None = None
        if athlete_id is not None:
            profile, reason = self._read_athlete_profile(token)
        return connected_account.describe(
            registered_athlete_id=athlete_id,
            profile=profile,
            unreadable_reason=reason,
        )

    def _read_athlete_profile(self, token: str) -> tuple[dict[str, Any] | None, str | None]:
        """One live read of the account's own profile, or why there was none.

        ``GET /api/v1/athlete/0`` is the Settings-scoped read that answers who this
        credential belongs to. Only three fields of the response are ever looked at --
        id, name, email -- and the rest is dropped here rather than travelling any
        further, the same way the Settings probe above reports a classification and never
        a settings value.

        It is counted and its quota headers are read like every other provider request:
        a read that stayed out of the meter would make this deployment's own account of
        what it spends at Intervals wrong by one call per diagnostic and per delivery.
        """
        request = urllib.request.Request(
            BASE_URL.format(athlete_id=OAUTH_ATHLETE_ID), method="GET"
        )
        request.add_header("Authorization", authorization_header(self._credentials(token)))
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        count_provider_call()
        try:
            if self.fetch is None:
                with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                    body = response.read()
                    note_provider_quota(response.headers)
            else:
                fetched = self.fetch(request)
                body = fetched.body
                note_provider_quota_values(fetched.rate_limit, fetched.rate_remaining)
            payload = json.loads(body)
        except urllib.error.HTTPError as exc:
            # A refused read still carries the quota headers, and the refusal itself is
            # not worth a second vocabulary: a denied Settings permission and a provider
            # outage both mean the account could not be named.
            note_provider_quota(exc.headers)
            return None, connected_account.PROFILE_UNREADABLE
        except (
            OSError,
            http.client.HTTPException,
            json.JSONDecodeError,
            TypeError,
            ValueError,
        ):
            # `OSError`, not `URLError`: `urlopen` wraps a connect-time failure in
            # `URLError`, but a body that stalls mid-read raises a bare `TimeoutError`
            # and a reset a `ConnectionResetError`. `http.client.HTTPException` is the
            # other family a provider having a bad minute produces -- `IncompleteRead`
            # for a body cut short, `BadStatusLine` for a non-HTTP answer -- and it is
            # neither an `OSError` nor a `ValueError`. Any of them escaping here becomes
            # a `500` that costs a confirmed plan change the commit this label is only
            # decorating.
            #
            # Deliberately unlogged and uncategorized beyond this: the body of a failed
            # provider read can carry account details, and there is nothing here to act
            # on that "the profile could not be read" does not already say.
            return None, connected_account.PROFILE_UNREADABLE
        if not isinstance(payload, dict):
            return None, connected_account.PROFILE_UNREADABLE
        return payload, None

    def _probe_settings_read(self, token: str) -> str:
        """Read Settings with this token and report only whether it was allowed."""
        request = urllib.request.Request(
            BASE_URL.format(athlete_id=OAUTH_ATHLETE_ID) + SPORT_SETTINGS_PATH, method="GET"
        )
        request.add_header("Authorization", authorization_header(self._credentials(token)))
        request.add_header("User-Agent", USER_AGENT)
        count_provider_call()
        try:
            if self.fetch is None:
                with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                    note_provider_quota(response.headers)
            else:
                probed = self.fetch(request)
                note_provider_quota_values(probed.rate_limit, probed.rate_remaining)
        except urllib.error.HTTPError as exc:
            note_provider_quota(exc.headers)
            return self._probe_classification(exc)
        except urllib.error.URLError as exc:
            raise GatewayError(HTTPStatus.BAD_GATEWAY, "provider_error") from exc
        return "readable"

    def _probe_calendar_read(self, token: str) -> str:
        """Ask the calendar the same question a delivery asks, and report only the answer.

        Deliberately the delivery transport's own list read rather than a request built
        here: `readable` is worth reading only if it means the read a publish depends on
        succeeds, and two hand-built requests drift. The events come back and are dropped
        -- what is reported is whether the provider allowed the read, never its content.
        """
        transport = self._workout_transport(token)
        day = self._now().astimezone(dt.timezone.utc).date().isoformat()
        try:
            transport.list_events(day)
        except ProviderAuthError:
            return "invalid_or_expired"
        except ProviderPermissionError:
            return "denied"
        except DeliveryError as exc:
            cause = exc.__cause__
            if isinstance(cause, urllib.error.HTTPError):
                return self._probe_classification(cause)
            raise GatewayError(HTTPStatus.BAD_GATEWAY, "provider_error") from exc
        return "readable"

    @staticmethod
    def _probe_classification(exc: urllib.error.HTTPError) -> str:
        """401 and 403 are the answers this diagnostic exists to give; anything else is
        the shared provider taxonomy, so a 429 keeps its Retry-After and its detail."""
        if exc.code == HTTPStatus.UNAUTHORIZED:
            return "invalid_or_expired"
        if exc.code == HTTPStatus.FORBIDDEN:
            return "denied"
        raise classify_provider_http_error(exc, action="Intervals GET") from exc

    def _post_form(self, url: str, form: dict[str, str]) -> dict[str, Any]:
        data = urllib.parse.urlencode(form).encode("utf-8")
        request = urllib.request.Request(url, data=data, method="POST")
        request.add_header("Content-Type", "application/x-www-form-urlencoded")
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        count_provider_call()
        try:
            if self.fetch is None:
                with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                    body = response.read()
                    note_provider_quota(response.headers)
            else:
                fetched = self.fetch(request)
                body = fetched.body
                note_provider_quota_values(fetched.rate_limit, fetched.rate_remaining)
            value = json.loads(body)
        except (urllib.error.URLError, json.JSONDecodeError, TypeError, ValueError) as exc:
            # Deliberately opaque, and deliberately unlogged: an upstream token-endpoint
            # body can contain the code, the secret, or an athlete's account details.
            raise GatewayError(HTTPStatus.BAD_GATEWAY, "server_error", oauth=True) from exc
        if not isinstance(value, dict):
            raise GatewayError(HTTPStatus.BAD_GATEWAY, "server_error", oauth=True)
        return value

    # -- coach routes -----------------------------------------------------------------

    def start_session(
        self, owner_id: str, token: str, body: dict[str, Any], *, read_only: bool = False
    ) -> dict[str, Any]:
        """Read the latest evidence and return the current state, exactly as the CLI does.

        This is ``refresh-context``: fetch the provider domain with this request's own
        credentials, build the context, apply the existing deterministic identity-backed
        reconciliation, and rebuild once if reconciliation moved the plan. No coaching
        fact, score or recommendation is added here.

        ``read`` names what this turn is reading for, and decides which evidence groups
        come back (issue #250). The context is still *built* whole -- validation reads
        all of it, the retained copy a confirmation names is the whole one, and nothing
        about what the provider was asked changes -- so this is a projection of the
        response, never a narrower read of the athlete. What is left out is named in
        ``evidence_index`` with its row counts and spans, and ``readCoachEvidence``
        returns it from this same snapshot. A read purpose grants nothing and forbids
        nothing: it says what to hand back first.

        ``coaching_guidance`` rides along on every response, unconditionally. It is the
        training judgment text ``orchestration.training_judgment()`` serves as an MCP
        prompt -- and serving it there turned out not to deliver it: prompts are
        user-controlled by specification, so claude.ai discards them, Claude Code
        surfaces them as a slash command nobody types, and the model that is about to
        coach never sees the text at all. A field in the response every coaching turn
        already begins with is the one channel that does not depend on a client choosing
        to fetch anything. The prompt stays served for whoever wants it separately.

        On the ``no_plan_state`` branch, an account with no activity evidence anywhere
        -- neither Intervals nor self-reported, per ``_no_activity_evidence`` -- gets one
        paragraph appended to that same field: where to connect a device, what happens,
        and the file-upload alternative (issue #225). An account that already has
        evidence gets the unconditional text above and nothing more.
        """
        state_dir = self._state_dir(owner_id)
        try:
            groups = context_view.parse_read(body.get("read"))
        except context_view.EvidenceGroupError as exc:
            raise _invalid(str(exc)) from exc
        guidance_received = _optional_bool(body, "guidance_received") is True
        held_digest = body.get("guidance_digest")
        if held_digest is not None and not isinstance(held_digest, str):
            raise _invalid("guidance_digest must be the string this response named")
        plan_version_held = body.get("plan_version_held")
        if plan_version_held is not None and (
            isinstance(plan_version_held, bool) or not isinstance(plan_version_held, int)
        ):
            raise _invalid("plan_version_held must be the integer plan_version a read returned")
        timezone_name, _ = self._settings(owner_id, body)
        request = _context_request(body, timezone_name=timezone_name)
        # One instant for the whole request, resolved here and threaded through every
        # build below. A response states the window it read over, so a second clock read
        # -- even one taken milliseconds later -- can land on the far side of midnight in
        # the athlete's own timezone and describe a different day than the rows came from.
        now = self._now()
        try:
            window = build_window(request, now)
        except ContextBuildError as exc:
            # A bad timezone or as_of is a malformed request, not a provider outage.
            raise _invalid(str(exc)) from exc
        recovery_signals = _client_recovery_signals(body, window)
        stated = {key: value for key, value in request.red_flags.items() if isinstance(value, bool)}
        if stated:
            day = window.as_of.date().isoformat()
            previous = self._held_payload(owner_id, HELD_SAFETY_REPORT, key=day) or {}
            reported = {**previous, **stated}
            self._hold(owner_id, HELD_SAFETY_REPORT, key=day, digest=canonical_hash(reported),
                       payload=reported, until=now + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS))
        # What the athlete already said today answers this read too, not only the next
        # confirmation (issue #601). Without it, a symptom reported in one conversation
        # was absent from the next read of the same day -- the coach offered training to
        # an athlete who had said their knee hurt, and the confirmation that did merge it
        # was then refused as moved. Only unstated flags are filled: a value stated on
        # this request is already the latest entry in the held report.
        held_today = self._held_payload(
            owner_id, HELD_SAFETY_REPORT, key=window.as_of.date().isoformat()
        ) or {}
        if held_today:
            request = replace(
                request,
                red_flags={
                    field: held_today.get(field) if value is None else value
                    for field, value in request.red_flags.items()
                },
            )
        recovery_recording: dict[str, Any] = {}
        storable_recovery = (
            [
                day
                for day in recovery_signals["days"]
                if any(
                    day.get(name) is not None
                    for name in athlete_evidence.REPORTED_RECOVERY_VALUES
                )
            ]
            if recovery_signals is not None
            else []
        )
        if storable_recovery:
            # Kept, not just read. Until this, a reading the athlete stated lived only
            # inside the context built from it and was gone by the next conversation, so
            # "my HRV has been in the fifties all month" was a fact they could see and the
            # coach could not (issue #358). Every other thing they can say -- a weight, a
            # session, how they felt -- has had somewhere to live for a while.
            #
            # Four readings of the fourteen a group may carry: sleep score, sleep
            # duration, last night's HRV and resting heart rate, which are what a wearable
            # of any make shows on its own screen. The rest are one vendor's derived
            # figures, and the group this turn still carries them in full.
            #
            # A group carrying none of those four -- one vendor's derived figures only, or
            # the empty "looked, found nothing" days list the boundary deliberately
            # accepts -- has nothing to keep, and nothing to keep is not an error. It is
            # filtered above rather than refused here, because refusing would turn a valid
            # upload into a failed coaching turn.
            #
            # What can still be refused is a value this store will not hold at any date --
            # and that is the athlete's own statement being refused, never the turn's
            # evidence: nothing below reads this back.
            try:
                recorded_recovery = athlete_evidence.record_reported_recovery(
                    state_dir,
                    days=storable_recovery,
                    source=athlete_evidence.ATHLETE_REPORTED_SOURCE,
                    timezone_name=timezone_name,
                    now=now,
                )
                # State the persistence separately from this turn's evidence: a partial
                # correction merges with stored values, whereas recovery_signals shows
                # what this call supplied. Only this upload's dates are echoed (max 7).
                recovery_recording = {
                    "recovery_recording": {
                        "stored_dates": [row["date"] for row in recorded_recovery["recorded"]],
                        "corrected_dates": [row["date"] for row in recorded_recovery["replaced"]],
                        "source": athlete_evidence.ATHLETE_REPORTED_SOURCE,
                    }
                }
            except athlete_evidence.AthleteEvidenceError as exc:
                raise _invalid(f"recovery_signals: {exc}") from exc
            # The receipt for what this same call just wrote. `recovery_recording` says
            # which dates were stored and which were corrections; `reported_recovery`
            # is the row those dates now hold, and a turn that corrects a reading and
            # cannot see the corrected value has to make a second call to check its own
            # work. So an upload joins `recovery` to whatever the turn declared -- the
            # read still says what the answer is about, and this is the answer's own
            # evidence rather than a widening of it.
            groups = context_view.parse_read([*groups, "recovery"])

        if not (state_dir / "store.json").is_file():
            # An empty account is a fact to report, not a store to create. Initialising a
            # plan is a coaching decision, and this transport never makes one.
            observations, unknowns = self._pre_plan_observations(
                state_dir, token, window, recovery_signals=recovery_signals
            )
            coaching_guidance = self.surface.training_judgment()
            if _no_activity_evidence(observations):
                # issue #225: this is the turn that most needs the training judgment,
                # and also the one where silence about an empty Intervals account costs
                # the most -- say where their first evidence comes from instead of
                # falling back to a blind questionnaire.
                coaching_guidance = f"{coaching_guidance}\n\n{_EMPTY_ACCOUNT_GUIDANCE}"
            return {
                "status": "no_plan_state",
                **self._envelope(),
                "context_id": None,
                "plan_state": {
                    "present": False,
                    "plan_id": None,
                    "plan_version": None,
                    "current_plan": None,
                },
                "context": None,
                "validation": None,
                "unknowns": ["no PlanState exists for this account", *unknowns],
                "delivery": None,
                "reconciliation": None,
                "pre_plan_observations": observations,
                "first_plan": _first_plan(
                    observations.get("athlete_evidence"),
                    training_seen=_training_seen(observations),
                    nothing_on_record=_no_activity_evidence(observations),
                ),
                **recovery_recording,
                # The first plan is authored from this response, so it is the turn that
                # needs the training judgment most, not the one that can do without it.
                # Deduplicated on the same terms as every other read: the digest covers
                # the composed text, so a pre-plan conversation that already holds the
                # empty-account paragraph is not sent it a second time, and one holding
                # the judgment without it still gets the whole thing.
                **_guidance_answer(coaching_guidance, guidance_received, held_digest),
            }

        report, domain = self._build_context(
            request, state_dir, token, now=now, recovery_signals=recovery_signals
        )
        # Reading state must not depend on being allowed to write it. A reservation left
        # by an interrupted delivery fences every PlanState commit, and reconciliation is
        # made of commits, so the write is deferred rather than attempted.
        unresolved = _unresolved_delivery_view(state_dir)
        if read_only:
            observed = propose_reconciliation(read_current_plan(state_dir)["current_plan"], report["context"])
            reconciliation = {
                "status": "read_only", "applied": [],
                "ambiguous": observed["ambiguous"], "unmatched_planned": observed["unmatched_planned"],
            }
        elif unresolved is None:
            reconciliation = apply_reconciliation(state_dir, report["context"])
            if reconciliation["status"] != "passed":
                raise GatewayError(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    "reconciliation_blocked",
                    extra={"reconciliation": reconciliation},
                )
            if reconciliation["applied"]:
                # Rebuilt against the moved plan, from the snapshot the first build
                # already read. Reconciliation marks matched sessions completed and bumps
                # the version, and neither reaches anything the provider read depends on,
                # so a second fetch would send identical requests -- and, if the athlete's
                # account happened to move between them, answer half of one response from
                # a different moment than the other half.
                report, _ = self._build_context(
                    request,
                    state_dir,
                    token,
                    now=now,
                    recovery_signals=recovery_signals,
                    domain=domain,
                )
        else:
            reconciliation = _deferred_reconciliation(unresolved)

        context = report["context"]
        current = read_current_plan(state_dir)
        plan = current["current_plan"]
        # The object about to be returned, held so the two decision calls may name it
        # rather than carry it back (issue #355). Held *after* reconciliation on purpose:
        # a context rebuilt against the moved plan is the one the model reads, and the
        # only one whose projections a preview would accept.
        self._retain_context(
            owner_id, context, until=now + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS)
        )
        context_id = context.get("context_id")
        if isinstance(context_id, str) and context_id:
            self._hold(
                owner_id,
                HELD_SESSION_READ,
                key=context_id,
                digest=canonical_hash({"read": list(groups)}),
                payload={"read": list(groups)},
                until=now + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS),
            )
        return {
            "status": "passed",
            **self._envelope(),
            **session_response(
                context=product_scope.visible_context(self.config.health_data, context),
                groups=groups,
                plan=plan,
                plan_id=current["plan_id"],
                plan_version=current["current_version"],
                validation=report.get("validation"),
                today=self._local_day(owner_id, body),
                unresolved=unresolved,
                reconciliation=reconciliation,
                judgment=self.surface.training_judgment(),
                guidance_received=guidance_received,
                held_digest=held_digest,
                plan_version_held=plan_version_held,
            ),
            **recovery_recording,
        }

    def confirm_activity_match(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Accept or reject one probable activity/session pair from a fresh context.

        The provider's probable label is evidence, not completion. This route is the
        narrow human boundary that may resolve exactly that one pair; a denial records a
        same-version DecisionEvent and the next reconciliation projects the pair as
        unmatched, while a confirmation changes only the session's match status.
        """
        _only_fields(body, ("session_id", "activity_id", "confirmed"))
        session_id = _string_field(body, "session_id")
        activity_id = _string_field(body, "activity_id")
        confirmed = body.get("confirmed")
        if not isinstance(confirmed, bool):
            raise _invalid("confirmed must be a boolean")

        state_dir = self._state_dir(owner_id)
        if not (state_dir / "store.json").is_file():
            raise _invalid("there is no current plan to resolve an activity match against")

        event_id = activity_match_event_id(
            read_current_plan(state_dir)["plan_id"], session_id, activity_id, confirmed=confirmed
        )
        history = history_store(state_dir)
        known_event_ids = {
            revision.get("event_id") for revision in history["revisions"]
        }
        if event_id in known_event_ids:
            current = read_current_plan(state_dir)
            session = next(
                (
                    item
                    for item in (current["current_plan"].get("week") or {}).get(
                        "sessions", []
                    )
                    if item.get("session_id") == session_id
                ),
                None,
            )
            return {
                "status": "passed",
                **self._envelope(),
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_id": session_id,
                "activity_id": activity_id,
                "confirmed": confirmed,
                "resolution": "confirmed" if confirmed else "denied",
                "match_status": session.get("match_status") if session else None,
                "idempotent_replay": True,
            }

        # This refresh is the source of truth for the accepted pair. It also preserves
        # the existing automatic reconciliation pass for other activities; no caller
        # supplied context or activity payload is trusted as a substitute.
        refreshed = self.start_session(owner_id, token, {"read": context_view.ALL})
        context_id = refreshed.get("context_id")
        context = (
            self._retained_context(owner_id, context_id=context_id)
            if isinstance(context_id, str)
            else None
        )
        if refreshed.get("status") != "passed" or not isinstance(context, dict):
            raise _invalid("a current CoachContext is required to resolve an activity match")
        ambiguous = (refreshed.get("reconciliation") or {}).get("ambiguous") or []
        exact_ambiguous = any(
            isinstance(entry, dict)
            and entry.get("session_id") == session_id
            and entry.get("activity_id") == activity_id
            for entry in ambiguous
        )
        actuals = [
            actual
            for actual in context.get("recent_actuals", [])
            if isinstance(actual, dict)
            and actual.get("planned_session_id") == session_id
            and actual.get("activity_id") == activity_id
            and actual.get("match_confidence") == "probable"
        ]
        if not exact_ambiguous or len(actuals) != 1:
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "activity_match_not_ambiguous",
                (
                    f"session {session_id!r} and activity {activity_id!r} are not a "
                    "current probable match; only pairs reported in ambiguous may be resolved"
                ),
                extra={"session_id": session_id, "activity_id": activity_id},
            )
        if confirmed and actuals[0].get("completion") != "completed":
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "activity_match_not_completed",
                "a probable activity must be completed before it can mark the session completed",
            )

        current = read_current_plan(state_dir)
        before = current["current_plan"]
        after, event = build_activity_match_bundle(
            before,
            context,
            session_id=session_id,
            activity_id=activity_id,
            confirmed=confirmed,
            created_at=self._instant().isoformat(),
        )
        validation = validate_bundle(context, before, after, event)
        if validation["status"] != "passed":
            raise GatewayError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "validation_failed",
                extra={"validation": _validation_summary(validation)},
            )
        result = apply_decision(
            state_dir, context=context, after=after, event=event
        )
        return {
            "status": "passed",
            **self._envelope(),
            "plan_id": result["plan_id"],
            "plan_version": result["current_version"],
            "session_id": session_id,
            "activity_id": activity_id,
            "confirmed": confirmed,
            "resolution": "confirmed" if confirmed else "denied",
            "match_status": next(
                item["match_status"]
                for item in after["week"]["sessions"]
                if item.get("session_id") == session_id
            ),
            "idempotent_replay": result["idempotent_replay"],
        }

    def _pre_plan_observations(
        self,
        state_dir: Path,
        token: str,
        window: BuildWindow,
        *,
        recovery_signals: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], list[str]]:
        """What is already known about an athlete who has no plan yet.

        Without this, the first conversation asks for everything -- including the months
        of training Intervals has been holding all along, and any availability or lift the
        athlete reported before deciding what to train. Re-asking is not neutral: it
        collects a worse answer than the record already holds, and it spends the one turn
        where the athlete is deciding whether this is worth using. What genuinely has to
        be asked is the goal, the days, and the baselines no device measures.

        The provider read is best-effort by construction. It is the only optional half:
        a bad minute here degrades to ``recent_training: null`` plus a stated unknown and
        the empty account is still reported (AGENTS.md 3), because an athlete who cannot
        see their history has still not lost the ability to start a plan.

        A refused *credential* is not a bad minute, and is the one failure this may not
        absorb. ``ContextBuildError`` carries ``upstream_status`` so a caller can tell the
        two apart -- "a transport that cannot tell them apart reports both as an outage",
        in its own words -- and until this told them apart, an account with no plan was
        the only place in the product that could not. A revoked grant or an unticked
        ``ACTIVITY:READ`` box came back ``200 no_plan_state`` with a null history: the
        athlete looked like somebody who had never trained, the ``401`` never reached
        ``_forget_connection`` so no client was ever challenged to authorize again, and
        the fix -- reconnect, tick the box that was missed -- was reachable only by a
        model parsing an HTTP code out of an ``unknowns`` sentence. The same refusal on an
        account that *has* a plan has always been a ``provider_error`` naming it, which is
        what the first conversation gets now too: raised here, answered by the one handler
        in ``_dispatch``, and routed by ``orchestration.md``'s connection diagnostics to
        ``inspectIntervalsPermissions``, which has no PlanState prerequisite for exactly
        this reason.

        It is also the activity read alone (``fetch_recent_activity``) rather than a
        whole context domain. Recovery coverage and the provider's Run sport settings
        have no reader on this path -- there is no PlanState to hold a max HR for the
        second to disagree with, and the first has nowhere to be reported -- so a full
        domain read paid for two endpoints in order to discard both. It also meant a
        wellness outage took this athlete's entire training history down with it, on the
        one turn where the history is the whole point of asking.
        """
        unknowns: list[str] = []

        # Raises StateStoreError (-> 409) on an unreadable file: an account with evidence
        # it cannot read is not an account with no evidence.
        evidence = athlete_evidence.load_evidence(state_dir)
        recurring = (evidence.get("availability") or {}).get("recurring")
        overrides = (evidence.get("availability") or {}).get("week_overrides") or []
        # The four dated families are read over the 42-day window the context path's own
        # groups are built from -- the widest any reader of this evidence uses, so nothing
        # a shorter one would have shown is lost -- and the view below names it. They used to be handed over
        # whole, on the assumption -- written into the comment that stood here -- that
        # "there are a handful at most before a plan exists". `importAthleteHistory` is
        # built to break that: its own description invites "a long history in parts, by
        # year", and one year of running at three sessions a week is 156 rows. Past about
        # 130 of them `reported_activities` alone crosses MAX_CLIENT_RESULT_CHARACTERS,
        # and this answer is `no_plan_state` rather than `passed`, so the oversized-result
        # guard never measures it: the client is handed a result it discards, with no
        # error, and every retry is the same size. There is no narrower read to fall back
        # to either, because `evidence_index` and `context` are both null before a plan.
        # Issue #233 chose windowing for the other reader of this same field
        # (`context_builder._reported_group`); this is that choice applied to the reader
        # it missed.
        def within_window(rows: Any) -> list[dict[str, Any]]:
            """The rows of ``rows`` dated inside the 42-day window, shape untouched.

            A filter rather than one of ``athlete_evidence``'s readers, deliberately: those
            return context shapes, and this view's rows are the stored ones -- a strength
            report here carries its ``report_id``, which the session shape does not. The
            decision was to read less, not to say it differently.

            A row whose date cannot be read is left out, which is what every other reader
            of this evidence does with one: it cannot be placed in time, so it cannot be
            placed in a window either.
            """
            kept = []
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                try:
                    day = dt.date.fromisoformat(str(row.get("date")))
                except ValueError:
                    continue
                if window.window42_start <= day <= window.window42_end:
                    kept.append(row)
            return kept

        stored_reports = evidence.get("strength_reports") or []
        stored_measurements = evidence.get("body_measurements") or []
        stored_activities = evidence.get("reported_activities") or []
        stored_states = evidence.get("subjective_states") or []
        reports = within_window(stored_reports)
        measurements = within_window(stored_measurements)
        activities = within_window(stored_activities)
        states = within_window(stored_states)
        # Not windowed: a long-term goal, a habit and a note are standing statements,
        # few by nature, and re-asking for one is what this view exists to stop
        # (issue #164).
        goals = evidence.get("long_term_goals") or []
        notes = evidence.get("training_preferences") or []
        athlete_evidence_view: dict[str, Any] | None = None
        # Whether the athlete has stated anything is asked of everything on record, not of
        # the window. Null here means the container is absent -- the contract says so in
        # the field's own description -- and an athlete whose statements are all older than
        # the window has stated plenty. Deciding from the windowed lists would hand the
        # first conversation a null, which reads as "they have never trained": the exact
        # thing the window was added to stop, arrived at from the other side.
        if (
            recurring is not None
            or overrides
            or stored_reports
            or stored_measurements
            or stored_activities
            or goals
            or notes
            or stored_states
        ):
            athlete_evidence_view = {
                "availability": {
                    # The standing week only; the other habit slots are training_habits.
                    "recurring": athlete_evidence.recurring_days(evidence),
                    "effective_this_week": athlete_evidence.effective_availability(
                        evidence, week_start=athlete_evidence.week_start_for(window.as_of.date())
                    ),
                },
                # The span the four dated families were selected over, stated rather than
                # assumed -- whatever window the rows came from has to be the window the
                # envelope names, or the coach reads "nothing since" over a period nobody
                # looked at. Whole rows inside it, not a count: a count would only prompt
                # a second call to read them, and re-asking for a weight the athlete
                # already stated is the thing this view exists to stop.
                "window_start": window.window42_start.isoformat(),
                "window_end": window.window42_end.isoformat(),
                "strength_reports": list(reports),
                "body_measurements": list(measurements),
                "reported_activities": list(activities),
                # "I want to get to 80 kg" is a likely *first* sentence, said before any
                # plan exists to hold a cycle goal -- and the cycle goal the coach is
                # about to write is a milestone toward it. Re-asking for what the athlete
                # already said is exactly what this view exists to stop (issue #164).
                "long_term_goals": list(goals),
                # The same two fields a session context carries.
                "training_habits": athlete_evidence.training_habits(evidence),
                "training_notes": athlete_evidence.training_notes(
                    evidence,
                    as_of=window.as_of.date(),
                    timezone_name=athlete_evidence.resolve_settings(state_dir)[0],
                ),
                # "最近睡不好" is as likely a first sentence as any of the above, and it is
                # the one a first plan should be written knowing. Carried whole and
                # uninterpreted, exactly as the session context carries it.
                "subjective_states": list(states),
            }

        recent_training: dict[str, Any] | None = None
        try:
            activity = self._evidence_reader(token).recent_activity(window)
        except ContextBuildError as exc:
            # 401 and 403 alike: the credential was refused, and the athlete is the only
            # one who can fix it. Re-raised untouched so the ``ContextBuildError`` handler
            # in ``_dispatch`` gives the same answer it gives every other route -- 401
            # forgetting the connection so the next call is the challenge a conforming
            # client follows on its own, 403 reported as the durable permission fact it is
            # (``ProviderPermissionError``). Everything else -- a 5xx, a timeout, an
            # exhausted quota -- is still a bad minute and still degrades below.
            if isinstance(exc, ProviderAuthError) or exc.upstream_status in _CREDENTIAL_REFUSED:
                raise
            unknowns.append(f"recent_training unavailable: {exc}")
        else:
            recent_training = {
                "window_start": activity.actuals_window_start.isoformat(),
                "window_end": window.window42_end.isoformat(),
                "recent_actuals": activity.recent_actuals,
                # Not `coverage_entry`. That shape answers "how many of the seven days
                # was a reading obtainable", and its `partial` means the read got some
                # days and not others. Here the read succeeded and the number is how
                # many days the athlete trained -- so `partial` would describe a normal
                # four-day week as an incomplete sync, on the one turn the product has
                # the least credit with them (issue #319).
                # `of_last_days` rather than `days_in_window`: the two keys above
                # declare a 42-day window, and this count is over the 7-day one, so a
                # key naming "the window" would say the wrong number about the window
                # in the same object. Derived rather than the constant 7 for the same
                # reason -- a sentence the model reads has to move when the span does.
                "training_days": {
                    "days_trained": len(activity.activity_days),
                    "of_last_days": (window.window_end - window.window_start).days + 1,
                },
            }
            if athlete_evidence_view is not None:
                # The same statement a full context makes, made here too: this response
                # carries the provider's actuals and the athlete's reported sessions
                # side by side, and a first conversation is exactly where a watch-failed
                # report and a late-synced activity coexist. Only when the provider read
                # succeeded -- a flag on rows nothing checked would claim "checked,
                # nothing there" about a read that never happened.
                flagged = flag_provider_overlap(
                    {"activities": athlete_evidence_view["reported_activities"]},
                    activity.recent_actuals,
                )
                athlete_evidence_view["reported_activities"] = flagged["activities"]

        return (
            {
                "athlete_evidence": athlete_evidence_view,
                "recent_training": recent_training,
                # Request-scoped, on the no-plan path too. A first plan should not have
                # less recovery evidence than a later adjustment merely because no
                # PlanState exists yet.
                "recovery_signals": recovery_signals,
            },
            unknowns,
        )

    def read_evidence(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """More of the evidence one read already assembled (issue #250).

        ``startCoachSession`` builds the whole CoachContext and hands back the groups the
        turn said it was reading for, naming the rest in ``evidence_index``. This returns
        any of those groups out of that same snapshot: same instant, same provider read,
        same reconciliation. Nothing is fetched, nothing is built and nothing is written,
        which is why an expansion cannot answer with evidence from a different moment
        than the answer it is expanding.

        A wrong first choice costs one call, not a restart. So does changing direction --
        an athlete who asked about today and then asked whether they have improved over
        months is one conversation, and the second question is this call rather than a
        second session.

        Once the snapshot is gone -- an hour, or a deploy -- this says so and names
        ``startCoachSession``, because evidence read an hour ago is not what the next
        answer should be built on anyway.
        """
        _only_fields(body, ("context_id", "read", "focus"))
        context_id = _string_field(body, "context_id")
        raw = body.get("read")
        if raw is None:
            raise _invalid(
                "read is required: name the evidence groups to return, from the "
                "evidence_index of the session that returned this context_id"
            )
        try:
            groups = context_view.parse_read(raw)
            focus = context_view.parse_focus(body.get("focus"))
        except (context_view.EvidenceGroupError, context_view.FocusError) as exc:
            raise _invalid(str(exc)) from exc
        context = self._retained_context(owner_id, context_id=context_id)
        if context is None:
            raise GatewayError(HTTPStatus.CONFLICT, "context_expired", _CONTEXT_NOT_HELD)
        shown = product_scope.visible_context(self.config.health_data, context)
        evidence, holds = context_view.group_slice(shown, groups)
        focused: dict[str, Any] | None = None
        if focus is not None:
            evidence, focused = context_view.focus_slice(shown, evidence, focus)
        answer = {
            "status": "passed",
            **self._envelope(),
            "context_id": context_id,
            "as_of": context.get("as_of"),
            "evidence": evidence,
            "groups": holds,
            "evidence_index": context_view.evidence_index(shown, groups),
        }
        if focused is not None:
            answer["focused"] = focused
        plan_state = self._plan_for_expansion(owner_id, context_id, context, groups)
        if plan_state is not None:
            answer["plan_state"] = plan_state
        return answer

    def _plan_for_expansion(
        self,
        owner_id: str,
        context_id: str,
        context: dict[str, Any],
        groups: tuple[str, ...],
    ) -> dict[str, Any] | None:
        """The plan itself, when this expansion is the first read of the turn to need it.

        A conversation that began by correcting a stored record read `records`, which is
        not about training, so `startCoachSession` named the plan and summarized its week
        rather than carrying every session of the cycle. When that same conversation then
        asks what to do about it -- "so should I move Thursday?" -- the expansion is
        about training, and until this the plan never arrived: the model had the evidence
        and not the prescription it is evidence *of*, and its only way out was a second
        `startCoachSession`, which is a second provider read and a second reconciliation
        for a question the first one already answered.

        Sent once. What the opening read declared is held beside the context, so an
        expansion of a read that already carried the plan does not carry it again --
        which is the whole difference between this and simply attaching the plan to every
        expansion (issue #250).
        """
        if not context_view.plan_is_read(groups):
            return None
        state_dir = self._state_dir(owner_id)
        if not (state_dir / "store.json").is_file():
            return None
        current = read_current_plan(state_dir)
        # The plan this evidence is evidence *of*, or none at all. A snapshot is held
        # for an hour and a confirmed change inside that hour moves the store, so
        # reading the store here would put a plan from now beside evidence from then --
        # and the two disagree exactly where it matters. `startCoachSession` cannot
        # produce that pair, because it reads both in one call; this route could, and
        # the response carries no version the coach could have compared.
        anchor = context.get("goal_context") if isinstance(context, dict) else None
        anchored_version = anchor.get("plan_version") if isinstance(anchor, dict) else None
        anchored_id = anchor.get("plan_id") if isinstance(anchor, dict) else None
        moved = (
            anchored_id != current["plan_id"]
            or anchored_version != current["current_version"]
        )
        held = self._held_payload(owner_id, HELD_SESSION_READ, key=context_id)
        opened = held.get("read") if isinstance(held, dict) else None
        already_sent = isinstance(opened, list) and context_view.plan_is_read(
            tuple(opened)
        )
        if already_sent and not moved:
            return None
        # `moved` outranks "already sent", and the order is the whole point. A
        # conversation that received the plan and then changed it is the one that most
        # needs telling -- and saying nothing leaves it worse off than before this
        # existed, because it has a plan it believes and nothing to check it against.
        if moved:
            return {
                "present": True,
                "plan_id": anchored_id,
                "plan_version": anchored_version,
                "current_plan": None,
                "moved": (
                    "the plan has changed since this read; its evidence is still the "
                    "evidence of version "
                    f"{anchored_version}, so the current plan is not returned beside it "
                    "-- call startCoachSession for a read of both together"
                ),
            }
        # The *plan* is sent once: the declared read is widened here so a second
        # expansion of the same snapshot is answered as an expansion of a read that
        # already carried it. The `moved` notice above is not, and should not be -- it
        # stays true for the rest of that snapshot's life, and it is three lines.
        self._hold(
            owner_id,
            HELD_SESSION_READ,
            key=context_id,
            digest=canonical_hash({"read": sorted({*(opened or ()), *groups})}),
            payload={"read": sorted({*(opened or ()), *groups})},
            until=self._now() + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS),
        )
        return {
            "present": True,
            "plan_id": current["plan_id"],
            "plan_version": current["current_version"],
            "current_plan": current["current_plan"],
        }

    def get_state(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """Read the stored summary, or refresh provider evidence without a write."""
        _only_fields(body, ("read", "guidance_received", "guidance_digest", "plan_version_held"))
        if "read" in body:
            return self.start_session(owner_id, token, body, read_only=True)
        state_dir = self._state_dir(owner_id)
        if not (state_dir / "store.json").is_file():
            return {
                "status": "no_plan_state",
                **self._envelope(),
                "plan_id": None,
                "plan_version": None,
                "cycle": None,
                "week": None,
                "goal": None,
                "delivery": None,
                "pending_delivery_attempt_id": None,
                "unknowns": [
                    "no PlanState exists for this account",
                    *product_scope.state_read_unknowns(
                        self.config.health_data, NO_PLAN_STATE_READ_UNKNOWNS
                    ),
                ],
                "first_plan": _first_plan(
                    athlete_evidence.load_evidence(state_dir), training_seen=None
                ),
            }
        current = read_current_plan(state_dir)
        plan = current["current_plan"]
        attempt = pending_delivery_attempt(state_dir)
        return {
            "status": "passed",
            **self._envelope(),
            "plan_id": current["plan_id"],
            "plan_version": current["current_version"],
            **_plan_summary(plan),
            "delivery": _delivery_view(plan, self._local_day(owner_id, body)),
            "pending_delivery_attempt_id": attempt.get("attempt_id") if attempt else None,
            "unknowns": list(
                product_scope.state_read_unknowns(self.config.health_data, STATE_READ_UNKNOWNS)
            ),
        }

    # -- athlete-reported evidence ------------------------------------------------------

    def record_athlete_profile(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Store where this athlete is and what language their plan is written in.

        Single-step like the other evidence routes, and for the same reason: it changes
        no plan and creates no DecisionEvent, so asking the athlete to confirm what they
        just said would cost a turn and buy nothing.

        Either field alone is a complete call. "I'm in Berlin" says nothing about which
        language they read, and sending a language the athlete never mentioned to keep
        the shape tidy would store a guess as their own statement.
        """
        _only_fields(body, ("timezone", "language"))
        return {
            "status": "passed",
            **self._envelope(),
            **athlete_evidence.record_profile(
                self._state_dir(owner_id),
                timezone=body.get("timezone"),
                language=body.get("language"),
                now=self._now(),
            ),
        }

    def record_availability(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Store this athlete's habits -- days, weekly time, sports -- and which weekdays
        they can train this week (issues #28, #575).

        Single-step on purpose, unlike every plan write on this gateway. Prepare/apply
        exists so a coaching decision is previewed and confirmed before it changes the
        athlete's plan; this changes no plan, creates no DecisionEvent, and touches no
        PlanState version. It records a statement the athlete just made, and asking them
        to confirm what they said one message ago buys nothing and costs a turn.

        ``week`` layers onto ``recurring`` rather than replacing it, so one sentence
        stays one call: with Mon/Wed/Fri standing, "something came up Wednesday" is
        ``week: {unavailable_days: ["wed"]}`` and the response already says Mon and Fri
        are what is left. Nothing here asks the caller which kind of write it is
        performing -- the shape of the athlete's sentence picks the field, and
        ``effective_this_week`` is the answer to read back to them.
        """
        _only_fields(body, ("timezone", "recurring", "week"))
        recurring = body.get("recurring")
        week = body.get("week")
        if recurring is None and week is None:
            raise _invalid("recurring, week, or both are required")
        # Older MCP clients could send only days the athlete explicitly named.
        # Keep that input valid while clients refresh their tool catalogue.
        if isinstance(recurring, dict) and recurring and recurring.keys() <= {
            "available_days", "unavailable_days",
        }:
            recurring = {**recurring, "basis": "athlete_stated"}
        return {
            "status": "passed",
            **self._envelope(),
            **athlete_evidence.record_availability(
                self._state_dir(owner_id),
                recurring=recurring,
                week=week,
                timezone_name=self._settings(owner_id, body)[0],
                now=self._now(),
            ),
        }

    def record_long_term_goal(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Store one thing the athlete is training for beyond this cycle (issue #164).

        Single-step like every other evidence route: it changes no plan, writes no
        DecisionEvent, and touches no PlanState version. What it stores is what the
        athlete just said they want, and asking them to confirm that costs a turn to buy
        nothing.

        Deliberately not part of a cycle. ``prepareCoachDecision`` is where the coach sets
        this cycle's ``goal``, which is a milestone chosen on the way to these, and a
        long-term target written through that route would vanish with the cycle that
        carried it. So the coach reads these and never writes them: the athlete's own
        aims change when the athlete changes them.

        Restating a goal for the same metric replaces it, and ``replaced`` says what it
        displaced -- which is where a target restated under a slightly different name gets
        caught before it becomes two. What a restatement leaves out it does not displace:
        correcting the target keeps the deadline and the note already on record, and
        ``clear`` is the one way to empty either (issue #383). To drop the goal entirely,
        see ``retract_athlete_record``.
        """
        _only_fields(body, ("metric", "target", "target_date", "note", "clear"))
        return {
            "status": "passed",
            **self._envelope(),
            **athlete_evidence.record_long_term_goal(
                self._state_dir(owner_id),
                metric=body.get("metric"),
                target=body.get("target"),
                target_date=body.get("target_date"),
                note=body.get("note"),
                clear=body.get("clear"),
                now=self._now(),
            ),
        }

    def record_training_preference(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Store one note for a period, in the athlete's own words (issues #164, #575).

        Single-step for the same reason as every evidence route. The note carries the day
        it starts -- today in the athlete's timezone unless given -- and the day to look
        at it again, or none. Storing one constrains nothing: no validator reads a note
        and no plan is refused for one (AGENTS.md 5).

        The kind and the tool keep their preference names because a client keys an
        athlete's approval on the tool name. Restating the same topic replaces the note;
        dropping it is ``retract_athlete_record``.
        """
        _only_fields(body, ("topic", "statement", "starts_on", "review_on"))
        return {
            "status": "passed",
            **self._envelope(),
            **athlete_evidence.record_training_preference(
                self._state_dir(owner_id),
                topic=body.get("topic"),
                statement=body.get("statement"),
                starts_on=body.get("starts_on"),
                review_on=body.get("review_on"),
                timezone_name=self._settings(owner_id)[0],
                now=self._now(),
            ),
        }

    def record_strength_report(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Store what the athlete says they lifted for one movement (issue #47).

        Also single-step, and for the same reason. Only ``exercise`` and ``sets`` are
        required: the day is today unless another was named, the set numbers follow their
        order, and ``category`` is optional metadata rather than a question to put to the
        athlete. So "bench 65 by 4" is one call with no follow-up.

        A second report for the same movement on the same day replaces the first, which
        is what makes "sorry, 70 not 65" a correction rather than a second set. The
        response names the derived ``report_id``, whether this was an exact replay, and
        what it replaced, so a retried turn can tell all three apart.

        To take a report back rather than correct it, see ``retract_athlete_record``.
        """
        _only_fields(body, ("timezone", "date", "exercise", "category", "sets", "notes"))
        state_dir = self._state_dir(owner_id)
        timezone_name = self._settings(owner_id, body)[0]
        now = self._now()
        return {
            "status": "passed",
            **self._envelope(),
            **athlete_evidence.record_strength_report(
                state_dir,
                date=body.get("date"),
                exercise=body.get("exercise"),
                category=body.get("category"),
                sets=body.get("sets"),
                notes=body.get("notes"),
                timezone_name=timezone_name,
                now=now,
            ),
        }

    def record_body_measurement(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Store what the athlete weighed, or measured, on one day.

        Single-step like every other evidence route: no plan changes, no DecisionEvent is
        written, and asking an athlete to confirm the number they just said would cost a
        turn to buy nothing. What they get back is the stored record itself, which is
        where a wrong number gets caught -- restating it corrects it.

        Either figure alone is a complete call. Stepping on a scale says nothing about
        body composition, and sending a percentage nobody stated to keep the shape tidy
        would store a guess as the athlete's own measurement.

        To take a day's record back rather than correct it, see
        ``retract_athlete_record``.
        """
        _only_fields(body, ("timezone", "date", "weight_kg", "body_fat_pct"))
        state_dir = self._state_dir(owner_id)
        timezone_name = self._settings(owner_id, body)[0]
        now = self._now()
        return {
            "status": "passed",
            **self._envelope(),
            **athlete_evidence.record_body_measurement(
                state_dir,
                date=body.get("date"),
                weight_kg=body.get("weight_kg"),
                body_fat_pct=body.get("body_fat_pct"),
                timezone_name=timezone_name,
                now=now,
            ),
        }

    def record_activity_summary(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Store a session the athlete trained that no device recorded.

        Single-step for the same reason, and deliberately *not* a write to Intervals: this
        is the athlete's own account of a session, and putting it on their calendar as an
        activity would make it indistinguishable from one the provider observed. It reaches
        the coach as its own labelled evidence group instead, so nothing here can complete
        a planned session or be reconciled against one.

        Only ``sport`` and ``duration_minutes`` are required. Re-sending the same sport and
        day corrects what is held; the response names what that displaced, because one
        summary per sport per day is all this version keeps.

        To take a sport's record for the day back rather than correct it, see
        ``retract_athlete_record``.
        """
        _only_fields(
            body,
            (
                "timezone",
                "date",
                "sport",
                "duration_minutes",
                "distance_km",
                "subjective_feel",
                "note",
            ),
        )
        state_dir = self._state_dir(owner_id)
        timezone_name = self._settings(owner_id, body)[0]
        now = self._now()
        return {
            "status": "passed",
            **self._envelope(),
            **athlete_evidence.record_activity_summary(
                state_dir,
                date=body.get("date"),
                sport=body.get("sport"),
                duration_minutes=body.get("duration_minutes"),
                distance_km=body.get("distance_km"),
                subjective_feel=body.get("subjective_feel"),
                note=body.get("note"),
                timezone_name=timezone_name,
                now=now,
            ),
        }

    def record_subjective_state(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Store how the athlete says they feel, in their sentence (issue #188).

        Single-step like every other evidence route, and deliberately inert: writing one
        changes no plan, moves no session, and sets nothing any validator reads. What it
        buys is that the *next* conversation can see this was the third week of it, which
        no amount of coaching skill could recover once the statement had died with the turn
        that carried it.

        Nothing is derived from the words on the way in. The athlete's feeling is not
        converted into a recovery figure -- ``recovery_signals`` refuses exactly that, and
        rightly -- and it is not scored, ranked or categorised here either. The coach reads
        the notes with their dates.

        **Symptoms are not this route.** Pain, illness, chest pain, dizziness and unusual
        symptoms belong in ``startCoachSession``'s ``red_flags``, where a stated true
        limits the athlete's own day rather than sitting in a sentence hoping to be read
        (AGENTS.md 9). This gateway does not inspect the note to work out which arrived:
        reading prose to decide whether somebody described a symptom is diagnosing from
        text, and it would be wrong precisely where being wrong costs the most. The tool
        descriptions on both sides carry the boundary instead.

        One note per day; re-sending corrects it, and the response names what that
        displaced. To take a day's note back rather than correct it, see
        ``retract_athlete_record``.
        """
        _only_fields(body, ("timezone", "date", "note"))
        state_dir = self._state_dir(owner_id)
        timezone_name = self._settings(owner_id, body)[0]
        now = self._now()
        return {
            "status": "passed",
            **self._envelope(),
            **athlete_evidence.record_subjective_state(
                state_dir,
                date=body.get("date"),
                note=body.get("note"),
                timezone_name=timezone_name,
                now=now,
            ),
        }

    # How much of a large import is echoed back. Counts are always exact; the lists are
    # what a person can actually read. An eight-year export is a few thousand sessions and
    # a response naming every one of them is not a receipt, it is a second copy of the
    # file. Questions get a bigger allowance than confirmations because they are the only
    # part the caller has to act on.
    _IMPORT_ECHO = 20
    _IMPORT_QUESTION_ECHO = 25

    @staticmethod
    def _shown(rows: list[dict[str, Any]], limit: int) -> dict[str, Any]:
        """One list, trimmed to what is readable, saying so when it trimmed anything."""
        if len(rows) <= limit:
            return {"items": rows, "not_shown": 0}
        return {"items": rows[:limit], "not_shown": len(rows) - limit}

    def import_athlete_history(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Read a file the athlete uploaded into the evidence they already state by talking.

        One route for every source, because there is one store below it. A CSV export, an
        Apple Health export, a FIT file and rows the caller extracted from something no
        parser here can open all normalize to the same sessions, dedupe against the same
        records, and land in the same two groups the conversational tools write --
        ``reported_activities`` and ``body_measurements``. Nothing about the format
        survives past this call except a provenance label.

        The upload is parsed and dropped. What is stored is a summary per session; no GPS
        track, no stream, no file (AGENTS.md 2), and re-sending the same payload is
        recognised by its digest rather than imported twice.

        **Imported sessions are the athlete's evidence, never the provider's.** They enter
        the coach's context beside ``recent_actuals`` and never inside it, complete no
        planned session, and reconciliation never sees them -- the same boundary
        ``recordActivitySummary`` sits behind, for the same reason: a session counted as
        both an upload and a provider actual is one week of training read as two.

        Dedup is deterministic and silent wherever code can answer it: the same source id
        or the same session already on record is skipped or merged without a question.
        Only a genuine ambiguity -- something already stored for that day and sport that
        does *not* agree on the numbers -- is handed back, and then nothing is written for
        that row until the athlete answers. Answering is re-sending the identical payload
        with ``resolutions``.
        """
        _only_fields(
            body,
            (
                "timezone",
                "format",
                "content",
                "records",
                "column_mapping",
                "source_name",
                "resolutions",
            ),
        )
        timezone_name = self._settings(owner_id, body)[0]
        reading = read_payload(
            format_name=body.get("format"),
            content=body.get("content"),
            records=body.get("records"),
            column_mapping=body.get("column_mapping"),
            # Read by the FIT reader alone, and only when the file itself states no
            # offset: every other format writes local time already.
            timezone_name=timezone_name,
            keeps_health=self.config.health_data,
        )
        if len(reading["activities"]) > MAX_IMPORT_ROWS:
            raise _invalid(
                f"this upload holds {len(reading['activities'])} sessions and the limit is "
                f"{MAX_IMPORT_ROWS}; split it by year and send the parts"
            )
        result = athlete_evidence.import_reported_evidence(
            self._state_dir(owner_id),
            activities=reading["activities"],
            measurements=reading["measurements"],
            recovery=reading["recovery"],
            unreadable=reading["unreadable"],
            format_name=reading["format"],
            recognised_as=reading["recognised_as"],
            digest=reading["digest"],
            mapping_digest=reading["mapping_digest"],
            source_name=body.get("source_name"),
            resolutions=body.get("resolutions"),
            now=self._now(),
        )
        answer = {
            "status": "passed",
            **self._envelope(),
            "import_id": result["import_id"],
            "format": reading["format"],
            "recognised_as": reading["recognised_as"],
            "already_imported": result["already_imported"],
            "counts": result["counts"],
            "added": self._shown(result["added"], self._IMPORT_ECHO),
            "merged": self._shown(result["merged"], self._IMPORT_ECHO),
            "skipped": self._shown(result["skipped"], self._IMPORT_ECHO),
            # Every question that fits, because these are the only rows the caller has to
            # do something about. What does not fit is answered on the next pass: the same
            # payload re-sent with answers surfaces the remainder, so the loop converges.
            "needs_confirmation": self._shown(
                result["needs_confirmation"], self._IMPORT_QUESTION_ECHO
            ),
            "measurements_added": self._shown(result["measurements_added"], self._IMPORT_ECHO),
            "measurements_skipped": self._shown(result["measurements_skipped"], self._IMPORT_ECHO),
            "recovery_added": self._shown(result["recovery_added"], self._IMPORT_ECHO),
            "recovery_skipped": self._shown(result["recovery_skipped"], self._IMPORT_ECHO),
            # What the file held and this coach does not keep, counted by kind. An import
            # that answered only about what it took made a silent drop look like a
            # complete read: an athlete uploading a health export believes they handed
            # over their sleep and their HRV, and until this they were told nothing about
            # either. Counted rather than listed, because an Apple export carries hundreds
            # of thousands of samples and naming each would bury the sessions they asked
            # about (AGENTS.md 3).
            "not_kept": reading["ignored"],
            # Named in full up to the same limit rather than counted only: a row this
            # could not read is a session the athlete believes they just handed over, and
            # a bare number would not tell them which one is missing (AGENTS.md 3).
            "unreadable": self._shown(result["unreadable"], self._IMPORT_ECHO),
            "note": result["note"],
        }
        if not self.config.health_data:
            # Never filled for this product; a receipt naming them would advertise records
            # it does not keep. What the file held of them is counted in `not_kept`.
            for key in ("measurements_added", "measurements_skipped", "recovery_added", "recovery_skipped"):
                del answer[key]
        return answer

    def retract_athlete_record(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Remove one athlete-reported record instead of correcting it.

        Was a ``retract: true`` branch on each of recordStrengthExecution,
        recordBodyMeasurement and recordActivitySummary; splitting it out here keeps
        those three purely additive again and gives removal its own honest, narrow
        contract -- ``kind`` and, where the record needs a second name, that name --
        instead of a required-unless-retracting one. ``kind`` picks which
        athlete_evidence retraction function runs, and each of those already refuses a
        call that also carries the content it means to take back: a retraction states the
        record should not stand, and cannot also restate one.

        The record families keep their own counters -- ``report_count``,
        ``measurement_count``, ``activity_count``, ``state_count``, ``reading_count`` --
        read back here under one name, ``record_count``, so a caller holds one response
        contract across every ``kind``. ``on_record_that_day`` is null for
        body_measurement, subjective_state and recovery_reading: keyed by date alone,
        they have no second name to have gotten wrong.

        ``retracted`` is not always true. An upload can leave two sessions of one sport on
        one day, which a conversation never could, and then a sport and a date name more
        than one record: ``candidates`` lists them with their start times and nothing is
        removed until ``started_at`` says which. Every other kind cannot reach that
        state and always comes back with it empty.

        ``retracted: true`` is also not a receipt for a deletion. It is the idempotent
        answer -- the named record does not stand any more -- and it is returned
        identically whether a record was removed or there was never one to remove, with
        ``note`` saying which happened (issue #460). A caller that reads it as "one
        record was deleted" will report a retraction of something the athlete never
        stored.

        A long-term goal and a training preference retract through here too, for the
        reason the other three do: taking a statement back is one act with one contract,
        and a second retraction tool would be a second place to look for it. They are
        keyed by their own name rather than by a day -- a goal stands until it is dropped,
        so there is no date to name -- and ``on_record_that_day`` is null for both while
        ``note`` names what is on record when a name misses.
        """
        kind = body.get("kind")
        if kind == "strength_execution":
            _only_fields(body, ("timezone", "date", "kind", "exercise"))
        elif kind == "activity_summary":
            _only_fields(body, ("timezone", "date", "kind", "sport", "started_at"))
        elif kind == "body_measurement":
            _only_fields(body, ("timezone", "date", "kind"))
        elif kind == "subjective_state":
            _only_fields(body, ("timezone", "date", "kind"))
        elif kind == "recovery_reading":
            _only_fields(body, ("timezone", "date", "kind"))
        elif kind == "long_term_goal":
            _only_fields(body, ("kind", "metric"))
        elif kind == "training_preference":
            _only_fields(body, ("kind", "topic"))
        elif kind == "session_not_trained":
            _only_fields(body, ("kind", "session_id"))
        else:
            raise _invalid(
                "kind must be one of strength_execution, body_measurement, "
                "activity_summary, subjective_state, recovery_reading, long_term_goal, "
                f"training_preference, session_not_trained, found {kind!r}"
            )
        if kind == "session_not_trained":
            # Keyed by the session rather than by a day, and scoped to the plan that
            # wrote that session id -- the same pair the statement was stored under. This
            # is what keeps `missed` reversible (issue #468): removing the statement
            # returns the session to whatever its evidence alone makes of it.
            state_dir = self._state_dir(owner_id)
            current = read_current_plan(state_dir)
            if current is None:
                raise _invalid("there is no current plan to retract a session outcome from")
            result = athlete_evidence.retract_session_outcome(
                state_dir,
                plan_id=current["current_plan"]["plan_id"],
                session_id=_string_field(body, "session_id"),
            )
            return {
                "status": "passed",
                **self._envelope(),
                "retracted": result["retracted"],
                "removed": result["removed"],
                "record_count": result["outcome_count"],
                # Null, like long_term_goal and training_preference and for their reason:
                # this kind is keyed by a session rather than by a day, so there is no
                # "that day" to hold other records. What is still on record rides `note`.
                "on_record_that_day": None,
                "candidates": [],
                "note": result["note"],
            }
        if kind in ("long_term_goal", "training_preference"):
            # No timezone and no instant: both are keyed by name rather than by a day,
            # and a removal stamps nothing. Reaching for the athlete's "today" here would
            # read a setting this operation has no use for.
            state_dir = self._state_dir(owner_id)
            if kind == "long_term_goal":
                result = athlete_evidence.retract_long_term_goal(
                    state_dir, metric=body.get("metric")
                )
                record_count = len(result["long_term_goals"])
            else:
                result = athlete_evidence.retract_training_preference(
                    state_dir, topic=body.get("topic")
                )
                record_count = len(result["training_preferences"])
            return {
                "status": "passed",
                **self._envelope(),
                "retracted": result["retracted"],
                "removed": result["removed"],
                "record_count": record_count,
                "on_record_that_day": None,
                # Always empty here, and present anyway: one response contract across
                # every kind. A name keys exactly one record, so these two can never
                # reach the ambiguity an upload creates for a sport and a date.
                "candidates": [],
                "note": result["note"],
            }
        state_dir = self._state_dir(owner_id)
        timezone_name = self._settings(owner_id, body)[0]
        now = self._now()
        if kind == "strength_execution":
            result = athlete_evidence.retract_strength_report(
                state_dir,
                exercise=body.get("exercise"),
                date=body.get("date"),
                timezone_name=timezone_name,
                now=now,
            )
            record_count = result["report_count"]
            on_record_that_day = result["on_record_that_day"]
        elif kind == "activity_summary":
            result = athlete_evidence.retract_activity_summary(
                state_dir,
                sport=body.get("sport"),
                date=body.get("date"),
                # Absent and null are different statements: absent selects nothing and
                # lists the candidates, null names the session that has no start time.
                started_at=body.get("started_at", athlete_evidence.NOT_GIVEN),
                timezone_name=timezone_name,
                now=now,
            )
            record_count = result["activity_count"]
            on_record_that_day = result["on_record_that_day"]
        elif kind == "recovery_reading":
            result = athlete_evidence.retract_reported_recovery(
                state_dir,
                date=body.get("date"),
                timezone_name=timezone_name,
                now=now,
            )
            record_count = result["reading_count"]
            on_record_that_day = None
        elif kind == "subjective_state":
            # Keyed by date alone, like a body measurement and for the same reason: one
            # note per day, so there is no second name to have gotten wrong, and nothing
            # else on record that day for the response to name.
            result = athlete_evidence.retract_subjective_state(
                state_dir,
                date=body.get("date"),
                timezone_name=timezone_name,
                now=now,
            )
            record_count = result["state_count"]
            on_record_that_day = None
        else:
            result = athlete_evidence.retract_body_measurement(
                state_dir,
                date=body.get("date"),
                timezone_name=timezone_name,
                now=now,
            )
            record_count = result["measurement_count"]
            on_record_that_day = None
        return {
            "status": "passed",
            **self._envelope(),
            "retracted": result["retracted"],
            "removed": result["removed"],
            "record_count": record_count,
            "on_record_that_day": on_record_that_day,
            "candidates": result.get("candidates") or [],
            "note": result["note"],
        }

    def confirm_session_not_trained(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Record the athlete's own answer that one elapsed session was not trained (issue #468).

        The gap, exactly: a planned session nothing ever attached to reads ``planned``
        indefinitely, and an athlete who says so in conversation had no way to put it on
        the record. ``confirmActivityMatch`` needs an activity and a pair already sitting
        in ``reconciliation.ambiguous``; ``recordSubjectiveState`` stores a sentence
        nothing fires on. So the one source that can tell "did not train" apart from "the
        watch missed it" -- issue #30 Part B's whole subject -- could speak and not be
        heard.

        **The athlete is the only trigger.** No absence of provider evidence reaches this
        route, and nothing asks them session by session: the Skill's "a session whose day
        passed without an outcome is an ordinary state, not a question for the athlete"
        is untouched. This is the door for an answer already volunteered.

        The session is read from the store rather than accepted from the caller, so the
        date, the sport and the plan it belongs to are the product's own facts. Sessions
        from earlier weeks of this cycle are reachable, which is the point -- they have
        left ``week.sessions`` for the commit chain, which is exactly why no plan change
        could record this. Today and the future are refused: a day still running has not
        passed, so there is nothing yet to have missed.

        No PlanState write, and deliberately so. The plan's history is append-only, and a
        statement about a week that has already closed is not a coaching decision with a
        before and an after to approve. The context builder applies it over the cycle
        record instead, where it reads as ``missed`` with the athlete named as its source.

        Idempotent on the pair: repeating the statement returns the same record and says
        it was a replay. ``retractAthleteRecord`` with kind ``session_not_trained`` takes
        it back, so a session marked this way is never stuck that way.
        """
        _only_fields(body, ("session_id", "timezone"))
        session_id = _string_field(body, "session_id")
        state_dir = self._state_dir(owner_id)
        current = read_current_plan(state_dir)
        if current is None:
            raise _invalid("there is no current plan to record a session outcome against")
        plan = current["current_plan"]
        timezone_name = self._settings(owner_id, body)[0]
        today = athlete_evidence.athlete_today(timezone_name, self._now())
        # Every elapsed session of this cycle, the current week's included: `before`
        # excludes today, which is the "already passed" rule this route needs anyway.
        elapsed = store_cycle_sessions(
            state_dir,
            since=(plan.get("cycle") or {}).get("start") or "",
            before=today.isoformat(),
        )
        session = next(
            (item for item in elapsed if item.get("session_id") == session_id), None
        )
        if session is None:
            scheduled = next(
                (
                    item
                    for item in (plan.get("week") or {}).get("sessions") or []
                    if item.get("session_id") == session_id
                ),
                None,
            )
            if scheduled is not None:
                raise _invalid(
                    f"session {session_id!r} is scheduled for "
                    f"{scheduled.get('scheduled_date')}, which has not passed; a day "
                    "still ahead has nothing to have been missed"
                )
            raise _invalid(
                f"this cycle holds no elapsed session {session_id!r}; read "
                "context.cycle_sessions for the sessions this can answer for"
            )
        if session.get("match_status") != "planned":
            # Everything else this field can hold is already an answer somebody
            # recorded. `completed`/`partial` came from an attached actual or a coaching
            # decision; `moved`/`replaced` were written when the coach rescheduled or
            # rewrote the session, and reporting one of those as the athlete's miss
            # would report the coach's own decision as theirs -- the failure
            # `store.cycle_sessions` documents. Refused by name rather than ignored, so
            # the athlete finds out in the turn they said it.
            raise _invalid(
                f"session {session_id!r} already reads "
                f"{session.get('match_status')!r}, not planned; only a session nothing "
                "has resolved can be answered for, and changing a recorded outcome is a "
                "coaching decision rather than a statement about an absence"
            )
        return {
            "status": "passed",
            **self._envelope(),
            "plan_id": plan["plan_id"],
            "plan_version": current["current_version"],
            **athlete_evidence.record_session_not_trained(
                state_dir,
                plan_id=plan["plan_id"],
                session_id=session_id,
                date=session.get("scheduled_date"),
                sport=session.get("sport"),
                now=self._now(),
            ),
        }

    def confirm_prescribed_strength(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Record a prescribed strength session as done, with whatever differed (issue #76).

        Single-step for the same reason the other two are: "今天重訓照做了" is one
        statement, and the plan already holds the sets it refers to. Only ``session_id``
        is required; ``deviations`` carries the parts that differed, so "照做，但臥推最後
        一組只推了 3 下" is still one call.

        The session is read from the *current* plan rather than accepted from the caller,
        so what gets recorded is the prescription the athlete actually has, not one the
        conversation reconstructed. A session id the current plan does not hold is a
        malformed request, not a conflict: the fix is to look at the plan again.
        """
        _only_fields(body, ("timezone", "session_id", "deviations"))
        session_id = _string_field(body, "session_id")
        current = read_current_plan(self._state_dir(owner_id))
        if current is None:
            raise _invalid("there is no current plan to confirm a session against")
        sessions = (current["current_plan"].get("week") or {}).get("sessions") or []
        session = next(
            (item for item in sessions if item.get("session_id") == session_id), None
        )
        if session is None:
            raise _invalid(f"the current plan holds no session {session_id!r} this week")
        return {
            "status": "passed",
            **self._envelope(),
            "plan_id": current["current_plan"]["plan_id"],
            "plan_version": current["current_version"],
            **athlete_evidence.confirm_prescribed_strength(
                self._state_dir(owner_id),
                session=session,
                deviations=body.get("deviations"),
                timezone_name=self._settings(owner_id, body)[0],
                now=self._now(),
            ),
        }

    # -- the athlete's own copy (issue #6) --------------------------------------------
    #
    # Erasing an account was the other half of this section and is no longer a route at
    # all. The self-service pair was a preview and a confirmation, and a client could
    # refuse the confirming call at its own approval layer without the product hearing
    # anything, leaving an athlete holding a preview and no erasure (issue #417). A
    # whole-account deletion is now a written request answered by an operator running
    # `privacy-request-*`, which calls the same `owner_data` functions this route did.

    def export_owner_data(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Hand this athlete everything the product holds for them. Reads only.

        There is no request field at all, which is the point: the bearer decides whose
        archive this is, and no body an attacker controls names an account. A store that
        exists and cannot be read fails the request rather than exporting an empty
        archive of a plan that is still there.
        """
        _only_fields(body, ())
        return {
            "status": "passed",
            **self._envelope(),
            **owner_data.export_archive(
                self._state_dir(owner_id),
                identity_db=self.config.identity_db_path,
                owner_id=owner_id,
                owner_reference=self._owner_binding(owner_id),
            ),
        }

    # -- one plan-authoring contract -------------------------------------------------
    #
    # An athlete's first plan and their weekly change are one shape to the client:
    # `change_request`, with every session of a first plan carrying `operation: "add"`.
    # There is no second grammar to learn, no second safety boundary to remember to
    # route through, and -- because MCP gives each tool its own self-contained schema
    # with nothing to $ref -- no second 12 KB copy of the session grammar in front of
    # every conversation.
    #
    # Inside, a first plan is still `project_initialization_request`: it derives the
    # mechanical fields of a plan that does not exist yet, which projecting a change
    # onto a plan cannot do. This translates one into the other rather than making the
    # client know which is which.

    INITIALIZATION_ONLY_FIELDS = ("availability",)
    # What a change may say about a plan that is already there, and a first plan cannot.
    CHANGE_ONLY_FIELDS = ("goal_effect", "next_review_condition", "reason_codes")
    FIRST_PLAN_CHANGE_FORBIDDEN = ("session_assessments",)

    # First-plan sessions are all adds. `operation` must be "add" and is then
    # dropped. `session_id` and `measures` name a plan that does not exist yet:
    # they are refused, not stripped. Dropping them silently is the failure class
    # issue #427 exists to close -- a declared field the model believed it sent.
    FIRST_PLAN_SESSION_TRANSLATED = ("operation",)
    FIRST_PLAN_SESSION_FORBIDDEN = ("session_id", "measures")

    @staticmethod
    def _initialization_from_change(request: dict[str, Any]) -> dict[str, Any]:
        """One `change_request` read as the first plan it describes.

        Every field maps by name except the three the two shapes spell differently, and
        the sessions, which lose the operation verb they all share after it is checked.
        `session_id` and `measures` are refused rather than dropped: a first plan has
        no session to name or to mark as a measurement. The change-only fields --
        reason_codes, goal_effect, next_review_condition -- are ignored instead: they
        describe a change, a first plan has nothing before it, and no part of the plan
        is missing without them. Refusing them cost a first plan a retry for nothing.

        Sibling session translation failures are collected: a three-session first week
        with independently wrong operations, or independently forbidden session_id /
        measures, is one refusal, not three round trips (issues #400, #427).
        """
        errors = _Errors()
        # CHANGE_ONLY_FIELDS are known and never carried below, so a sent one is ignored.
        # Omission supports clients holding the previous catalogue. A declared week
        # scope cannot create a goal and cycle the athlete did not agree to decide.
        if "decision_scope" in request and request["decision_scope"] != "cycle":
            errors.messages.append(
                "a first plan requires change_request.decision_scope cycle"
            )
        if any(field in request for field in CoachGateway.FIRST_PLAN_CHANGE_FORBIDDEN):
            errors.messages.append("a first plan has no prescribed sessions to assess")
        sessions = request.get("sessions")
        added: list[dict[str, Any]] = []
        if not isinstance(sessions, list):
            errors.messages.append(
                "a first plan needs change_request.sessions, every one of them with "
                'operation "add"'
            )
        else:
            for index, raw in enumerate(sessions):
                if not isinstance(raw, dict):
                    errors.messages.append(
                        f"change_request.sessions[{index}] must be an object"
                    )
                    continue
                operation = raw.get("operation")
                if operation != "add":
                    errors.messages.append(
                        f"change_request.sessions[{index}].operation must be \"add\" "
                        "while this account has no plan: there is nothing yet to keep, "
                        "move, reduce or replace"
                    )
                forbidden = [
                    name
                    for name in CoachGateway.FIRST_PLAN_SESSION_FORBIDDEN
                    if name in raw
                ]
                if forbidden:
                    # Presence is the error, including null. A first plan derives the
                    # id after it is read; measures names a session that does not exist.
                    errors.messages.append(
                        f"change_request.sessions[{index}] does not accept "
                        + ", ".join(forbidden)
                        + "; a first plan has no session yet to name or to measure"
                    )
                if operation != "add" or forbidden:
                    continue
                added.append(
                    {
                        key: value
                        for key, value in raw.items()
                        if key not in CoachGateway.FIRST_PLAN_SESSION_TRANSLATED
                    }
                )
        week = request.get("week")
        if not isinstance(week, dict) or not str(week.get("intent") or "").strip():
            errors.messages.append("a first plan needs change_request.week.intent")
            week = {}
        else:
            extra_week = sorted(set(week) - {"start", "intent"})
            if extra_week:
                errors.messages.append(
                    "change_request.week does not accept " + ", ".join(extra_week)
                )
        carried = ("goal", "cycle", "summary", "evidence", "unknowns")
        known = {
            *carried,
            "decision_scope",
            "sessions",
            "week",
            "athlete_baseline",
            *CoachGateway.INITIALIZATION_ONLY_FIELDS,
            *CoachGateway.CHANGE_ONLY_FIELDS,
        }
        unexpected = sorted(set(request) - known)
        if unexpected:
            # Refused rather than dropped. A field this translation quietly ignored would
            # read to the model as accepted, which is exactly how a mechanical field the
            # gateway owns ends up believed to be settable.
            errors.messages.append(
                "change_request may not carry " + ", ".join(unexpected)
            )
        errors.raise_collected()
        initialization: dict[str, Any] = {
            "sessions": added,
            "week_intent": week["intent"],
        }
        if week.get("start") is not None:
            # Derived from cycle.start in plan_init, and consistency-checked there the
            # way cycle.end is: omit to derive, send the matching date, or be refused
            # with both dates. Do not drop it here (issue #427).
            initialization["week_start"] = week["start"]
        for field in carried:
            if field in request:
                initialization[field] = request[field]
        if "athlete_baseline" in request:
            # Same anchors, and the same rule for a value nobody measured: on this path
            # it is left out rather than sent as null, which is what the rest of this
            # product means by unknown.
            initialization["baselines"] = request["athlete_baseline"]
        for field in CoachGateway.INITIALIZATION_ONLY_FIELDS:
            if field in request:
                initialization[field] = request[field]
        return initialization

    # Prepare never carries confirmation authority forward, even if a caller sends
    # confirmed with the authored request. Apply has its own two-field boundary.
    FIRST_PLAN_FIELDS = (
        "plan_id",
        "plan_version",
        "red_flags",
        "change_request",
        "proposal",
        "confirmed",
        "publish_new_workouts",
    )

    def _first_plan_body(self, owner_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Translate prepare inputs only; apply never accepts authored business state."""
        _refuse_first_plan_fields(body, self.FIRST_PLAN_FIELDS)
        # The change-only fields are ignored on a first plan, and one of their values is a
        # stated symptom. Ignoring it without a symptom in red_flags would lose it without
        # notice, and red_flags is what limits today (AGENTS.md 9), so it is refused here
        # with where it belongs.
        change = body.get("change_request")
        reasons = change.get("reason_codes") if isinstance(change, dict) else None
        flags = body.get("red_flags")
        if (
            isinstance(reasons, list)
            and "pain_or_illness_flag" in reasons
            and not (isinstance(flags, dict) and any(value is True for value in flags.values()))
        ):
            raise _invalid(
                "change_request.reason_codes names pain_or_illness_flag, and a first plan "
                "takes a stated symptom in red_flags, which limits today; state it there"
            )
        translated = {
            "initialization_request": self._initialization_from_change(_object_field(body, "change_request")),
            "red_flags": _red_flag_overrides(body.get("red_flags")),
        }
        if "publish_new_workouts" in body:
            translated["publish_new_workouts"] = body["publish_new_workouts"]
        return translated

    @staticmethod
    def _publish_new_workouts(body: dict[str, Any]) -> bool:
        # Unstated means send: confirming a plan puts this week's remaining sessions on
        # the calendar under the same approval. False is the athlete declining that half.
        value = body.get("publish_new_workouts", True)
        if not isinstance(value, bool):
            raise _invalid("publish_new_workouts must be a boolean")
        return value

    def _prepare_calendar(self, owner_id: str, token: str, before: dict[str, Any] | None,
                          after: dict[str, Any], body: dict[str, Any], now: dt.datetime):
        publish = self._publish_new_workouts(body)
        prepared = prepare_decision_delivery(
            before, after, transport=self._workout_transport(token),
            today=self._local_date(owner_id, now).isoformat(), now=now,
            publish_new_workouts=publish, read_run_threshold_hr=lambda: self._run_threshold_hr(token),
            # The same calendar `prepareWorkoutDelivery` writes to, so the same binding:
            # every set names the account it may be written to, and `_complete_calendar`
            # refuses a bearer that resolves to a different one (issue #396).
            target_account=self._require_account_binding(owner_id),
        )
        return prepared if publish or prepared["effects"] or prepared["unresolved"] else None

    def _name_calendar_account(self, owner_id: str, token: str, preview: dict[str, Any]) -> None:
        """Say in words which account the previewed calendar effects would be written to.

        Called after the preview's own hash has been taken, and deliberately so: the label
        is one live provider read, and a read that answered at preview and failed at
        confirmation must not be what makes a confirmed plan change fail to commit. What
        the confirmation is bound to is the keyed handle inside each set, which comes from
        the identity registry and does not move.
        """
        delivery = preview.get("calendar_delivery")
        if isinstance(delivery, dict):
            delivery["target_account"] = self._require_named_account(
                self._connected_account(owner_id, token)
            )

    def _require_approved_calendar_account(
        self, owner_id: str, prepared: dict[str, Any]
    ) -> None:
        """Refuse confirmed calendar effects prepared against a different Intervals account.

        The delivery half of a plan decision writes to the same calendar
        ``applyWorkoutDelivery`` does, so it is checked on the same terms and in the same
        place in the order: against the identity registry alone, before the first provider
        read of the apply and before any reservation is opened. An effect carrying no
        binding was prepared by a build that bound none, and "which account" is not a field
        this can guess at.

        Two refusals and not one, the way ``_require_approved_account`` says it on the
        delivery route. "Prepared for nobody" and "prepared for somebody else" are
        different facts about the effects in hand, and a reader told the second when the
        first is true goes looking for a second account that does not exist.

        This is the *pre-commit* rule. A confirmation that already committed is retried
        under ``_replayed_calendar_account`` instead, which does not re-derive a handle
        the athlete can no longer do anything about.
        """
        expected = self._require_account_binding(owner_id)
        for effect in prepared.get("effects") or []:
            target = (effect.get("set") or {}).get("target_account")
            if not connected_account.is_binding(target):
                raise GatewayError(
                    HTTPStatus.CONFLICT,
                    "account_mismatch",
                    "these calendar effects were prepared before this gateway bound a "
                    "set to the Intervals account it writes to; prepare this plan change "
                    "again to see which account is being written",
                )
            if target != expected:
                raise GatewayError(
                    HTTPStatus.CONFLICT,
                    "account_mismatch",
                    "these calendar effects were prepared for a different Intervals "
                    "account than the one this connection belongs to; prepare this plan "
                    "change again and confirm the account it names",
                )


    def _calendar_account_for_apply(self, owner_id: str, token: str,
                                    confirmed: dict[str, Any] | None) -> dict[str, Any] | None:
        """Settle whose calendar a confirmation may touch, before anything is committed.

        Two checks and one live read. The binding comes from the identity registry and
        says the effects were prepared for this connection's account; the label refuses
        the one case the registry cannot see -- Intervals answering for an athlete this
        connection is not registered as, which would write one person's calendar and
        record it against another's (issue #396).

        Called before the PlanState commit rather than beside the provider write, because
        the plan commits first on this route: refusing after it would answer `409` to an
        athlete whose plan had already changed.
        """
        if confirmed is None:
            return None
        self._require_approved_calendar_account(owner_id, confirmed["prepared"])
        return self._require_named_account(self._connected_account(owner_id, token))

    def _replayed_calendar_account(self, owner_id: str, token: str) -> dict[str, Any]:
        """Settle whose calendar a *stored* confirmation may still be retried against.

        One check, not two, and dropping the other one is the point. The binding check
        asks a question the athlete could still act on before they confirmed: which
        account these effects name, so the preview can be run again against the right one.
        After the commit there is nothing to run again -- the yes was given, the plan
        moved, and the documented recovery for a delivery Intervals only half-accepted is
        to retry the *same* effects (`contracts/decision-delivery.md`). Re-deriving the
        handle here can only fail, never help:

        - Effects stored by a build older than the binding carry none at all, so the
          strict rule refuses every one of them, permanently. This is the case that
          actually bit: an upgrade, and every athlete mid-delivery across it.
        - ``account_ref`` is keyed by ``GARMIN_COACH_LOOP_TOKEN_HMAC_KEY``, so a rotation
          makes every stored handle differ from the one this deployment now computes, for
          the same account. That one stops earlier in practice -- the proposal naming
          those effects was signed under the old key too, so it no longer opens -- but the
          handle is not what should be deciding it either way.

        And the check it replaces is redundant here rather than merely inconvenient: these
        effects were read out of *this owner's* store under a proposal whose own
        ``claims["owner"]`` was already matched against this owner, and
        ``lookup_or_create_owner`` mints a new owner for every new athlete id, so a
        foreign account cannot name them at all. Comparing anyway would also be a
        comparison this code could not interpret: a stored handle that differs is a
        rotated key or a different account, and nothing here can tell those apart -- so a
        warning saying "mismatch" would repeat, in the log, exactly the misstatement the
        response no longer makes.

        The live check stays. ``_require_named_account`` asks something the registry
        cannot: whether Intervals is answering for a different athlete than this
        connection is registered as, which is still true at replay time and still writes
        one person's calendar against another's record.

        What is dropped is one *comparison*, not the registry read. The live check can
        only ask its question through the registry -- "a different athlete than this
        connection is registered as" needs the row -- and with the row unreadable it
        answers ``unavailable``, which never refuses. So a registry that cannot say who
        this connection is refuses here exactly as it does before a commit and on the
        delivery route, rather than becoming the one write path that proceeds blind.
        """
        self._require_account_binding(owner_id)
        return self._require_named_account(self._connected_account(owner_id, token))

    def _complete_calendar(self, owner_id: str, token: str, plan: dict[str, Any],
                           confirmed: dict[str, Any] | None, response: dict[str, Any],
                           context: dict[str, Any] | None = None,
                           red_flags: dict[str, Any] | None = None,
                           *, account: dict[str, Any] | None) -> dict[str, Any]:
        """Retry or run the confirmed effects, and name the calendar they reached.

        ``account`` is always settled by the caller and never here. The two routes that
        commit a plan have to settle it *before* the commit, and the replay route settles
        it under a different rule; resolving it here would put one of those two decisions
        in the wrong place, which is how the strict pre-commit rule reached the replay
        path and made an already-confirmed delivery unretryable.
        """
        if confirmed is None:
            return response
        if context is None:
            context, _, _ = self._reread_evidence(owner_id, token, None)
        if red_flags:
            context = copy.deepcopy(context or {})
            current_flags = context.setdefault("constraints", {}).setdefault("red_flags", {})
            # An earlier all-clear cannot erase a positive report read for this retry.
            current_flags.update({key: value for key, value in red_flags.items()
                                  if current_flags.get(key) is not True})
        now = self._instant()
        result = apply_decision_delivery(
            self._state_dir(owner_id), plan, confirmed["prepared"],
            transport=self._workout_transport(token),
            approved_by=f"owner:{owner_id}", today=self._local_date(owner_id, now).isoformat(),
            now=now, context=context,
        )
        return {**response, "plan_version": result["plan_version"],
                # Named the same way the preview named it, so "which calendar holds this"
                # is answerable from the result rather than from what the conversation
                # remembers.
                "calendar_delivery": {**result, "target_account": account}}

    def _resume_confirmed_calendar(self, owner_id: str, token: str, body: dict[str, Any],
                                   proposal: str, claims: dict[str, Any]):
        stored = read_confirmed_delivery(self._state_dir(owner_id), approval_key=_proposal_key(proposal), claims=claims)
        if stored is None:
            return None
        state_dir = self._state_dir(owner_id)
        response = {
            "status": "passed", **self._envelope(), "plan_id": stored["plan"]["plan_id"],
            "plan_version": read_current_plan(state_dir)["current_version"],
            "event_id": stored["receipt"].get("event_id"), "idempotent_replay": True,
            "validation": {"status": "passed", "errors": [], "warnings": []},
        }
        if claims.get("kind") == "initialization":
            warnings = self._store_initial_availability(state_dir)
            if warnings:
                response["warnings"] = warnings
        return self._complete_calendar(owner_id, token, stored["plan"], stored["confirmed_delivery"], response,
                                       red_flags=self._current_red_flags(owner_id),
                                       account=self._replayed_calendar_account(owner_id, token))

    def prepare_initialization(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Project one coaching initialization request and preview it. Writes nothing.

        ``start_session`` reports an empty account and stops there, because deciding what
        an athlete's first 28 days should contain is coaching, not transport. This is the
        other half of that boundary: the request carries coaching judgment and athlete
        facts, ``project_initialization_request`` derives every mechanical field of the
        candidate plan, and only a separate confirmed call turns it into state.

        This is also where an athlete with no stored profile is asked for one. The first
        28 days are laid out on dates, and which dates those are depends on which day it
        is where the athlete lives; a hosted athlete who never said would have the
        deployment's own timezone answer for them, silently. So the response names the
        unstated timezone among the plan's other unknowns and carries ``athlete_profile``
        beside it. It is not a gate: an athlete who does not want to say still gets their
        plan (AGENTS.md 5), and the coach can see exactly what it was built on.
        """
        state_dir = self._state_dir(owner_id)
        request = _object_field(body, "initialization_request")
        self._require_no_plan_state(state_dir)
        profile = athlete_evidence.stored_profile(
            athlete_evidence.load_evidence(state_dir)
        )
        issued_at = self._instant()
        body = {**body, "red_flags": self._current_red_flags(owner_id, body.get("red_flags"),
                    day=self._local_date(owner_id, issued_at).isoformat())}
        projection = project_initialization_request(
            request,
            issued_at=issued_at,
            language=athlete_evidence.prescription_language(
                profile, request.get("summary") if isinstance(request, dict) else None
            ),
            plan_namespace=(self.config.product if self.config.product != product_identity.DEFAULT_PRODUCT else ""),
        )
        plan = projection["plan"]
        validation = self._validate_initial_plan(
            plan,
            red_flags=body.get("red_flags"),
            today=self._local_date(owner_id, issued_at),
        )
        calendar = self._prepare_calendar(owner_id, token, None, plan, body, issued_at)
        if calendar is not None:
            projection["preview"]["calendar_delivery"] = delivery_preview(calendar)
        claims = _initialization_claims(owner=self._owner_binding(owner_id), initial_plan=plan)
        publish = self._publish_new_workouts(body)
        claims.update(request_hash=canonical_hash(request), publish_new_workouts=publish)
        if calendar is not None:
            claims["delivery_hash"] = canonical_hash(calendar)
        effect = {"plan": plan, **({"calendar": calendar} if calendar is not None else {})}
        issued = self._prepare_transaction(owner_id, claims=claims, effect=effect,
            preview=projection["preview"], validation={"red_flags": body.get("red_flags"),
                "today": self._local_date(owner_id, issued_at).isoformat()},
            recovery_inputs={"initialization_request": request, "red_flags": body.get("red_flags"),
                             "publish_new_workouts": publish}, confirmation_required=True, now=issued_at)
        if calendar is not None:
            self._name_calendar_account(owner_id, token, projection["preview"])
        return {
            "status": "passed",
            **self._envelope(),
            "proposal": issued["proposal"],
            "expires_at": issued["expires_at"],
            "confirmation_required": True,
            "preview": projection["preview"],
            "validation": _validation_summary(validation),
            "warnings": [
                *(validation.get("warnings") or []),
                *_unreadable_availability_warnings(request),
            ],
            "unknowns": [*_profile_unknowns(profile), *projection["unknowns"]],
            "athlete_profile": profile,
        }

    def _superseded_initialization(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> GatewayError:
        """Preview this same first plan again, and refuse the stale confirmation with it.

        The plan-change counterpart is ``_superseded_decision``, and this is the cheap
        half of the same idea: ``project_initialization_request`` derives a first plan
        from the request alone, so preparing it again reads no provider and writes
        nothing. What the athlete confirmed is still refused; what they no longer lose is
        the authoring.
        """
        prepared = self.prepare_initialization(
            owner_id,
            token,
            {
                key: value
                for key, value in body.items()
                if key not in ("proposal", "confirmed")
            },
        )
        return GatewayError(
            HTTPStatus.CONFLICT,
            "proposal_superseded",
            "this first plan was previewed longer ago than a preview is good for; "
            "nothing was written. `prepared` is what prepareCoachDecision returns now: "
            "show its preview, take one confirmation, then call applyCoachDecision with "
            "its proposal.",
            extra={
                "prepared": {
                    key: value
                    for key, value in prepared.items()
                    if key not in _PREPARE_ECHO_OMITTED
                }
            },
        )

    def apply_initialization(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """Commit the frozen first plan; validate it again with current stated safety."""
        self._require_apply_fields(body)
        proposal = _string_field(body, "proposal")
        claims = self._authenticate_transaction(owner_id, proposal, kind="initialization")["claims"]
        state_dir = self._state_dir(owner_id)
        if body.get("confirmed") is not True:
            raise GatewayError(HTTPStatus.CONFLICT, "confirmation_required")
        if (state_dir / "store.json").is_file():
            current = read_current_plan(state_dir)
            if current["current_version"] == 1 and canonical_hash(current["current_plan"]) == claims.get("plan_hash"):
                response = {"status": "passed", **self._envelope(), "plan_id": current["plan_id"],
                            "plan_version": current["current_version"], "idempotent_replay": True,
                            "validation": {"status": "passed", "errors": [], "warnings": []}}
                warnings = self._store_initial_availability(state_dir)
                if warnings:
                    response["warnings"] = warnings
                return response
            raise self._plan_state_exists(current)
        opened = self._held_transaction(owner_id, proposal, kind="initialization", confirmed=body.get("confirmed"))
        record = opened["record"]
        if opened["expired"]:
            raise self._superseded_initialization(owner_id, token, record["recovery_inputs"])
        plan = record["effect"]["plan"]
        metadata = record["validation"]
        red_flags = self._current_red_flags(owner_id, metadata.get("red_flags"), day=metadata["today"])
        validation = self._validate_initial_plan(plan, red_flags=red_flags,
                                                 today=dt.date.fromisoformat(metadata["today"]))
        confirmed_delivery = self._transaction_calendar(proposal, record)
        account = self._calendar_account_for_apply(owner_id, token, confirmed_delivery)
        init_store(
            state_dir,
            plan,
            proposal_claims=claims,
            confirmed_delivery=confirmed_delivery,
            initialization_availability=self._initialization_availability_intent(
                state_dir, record["recovery_inputs"]["initialization_request"]
            ),
        )
        response = {"status": "passed", **self._envelope(), "plan_id": plan["plan_id"],
                    "plan_version": plan["version"], "idempotent_replay": False,
                    "validation": _validation_summary(validation),
                    "warnings": list(validation.get("warnings") or [])}
        response["warnings"].extend(self._store_initial_availability(state_dir))
        if not response["warnings"]:
            response.pop("warnings")
        return self._complete_calendar(owner_id, token, plan, confirmed_delivery, response,
                                       red_flags=red_flags, account=account)

    @staticmethod
    def _initialization_availability_days(request: dict[str, Any]) -> list[Any] | None:
        availability = request.get("availability")
        days = availability.get("days") if isinstance(availability, dict) else None
        if not isinstance(days, list) or not days:
            return None
        return list(days)

    def _initialization_availability_intent(
        self, state_dir: Path, request: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Days to recover after init_store, plus the availability fingerprint at commit.

        Bound to the initial receipt rather than to PlanState: the days are the
        post-commit side effect, and the fingerprint is how a retry tells "this write
        never finished" from "the athlete changed availability later" (issue #281).
        """
        days = self._initialization_availability_days(request)
        if days is None:
            return None
        try:
            before_hash = athlete_evidence.availability_fingerprint(state_dir)
        except StateStoreError:
            # Unreadable evidence still has to reach the post-commit write so the
            # warning names it. The empty fingerprint is only a fallback for the
            # receipt; settle will fail the same way record_availability would.
            before_hash = athlete_evidence.empty_availability_fingerprint()
        return {"days": days, "before_hash": before_hash}

    def _store_initial_availability(self, state_dir: Path) -> list[str]:
        """Keep the days the athlete named while setting up their first plan (issue #28).

        ``initialization_request.availability`` was previously echoed into the preview and
        then discarded -- correct while nothing could hold it, and a lost fact now that
        something can. The athlete stated it once; the next conversation should not open
        by asking again.

        Runs after the plan is committed and never unwinds it. The plan is the thing the
        athlete confirmed, availability is a note beside it, and rolling back a
        successful initialization over a failed note would be the worse trade by a wide
        margin. A failure is reported as a warning instead, naming what was not kept, so
        the coach can simply ask once more.

        The days and the before-image live on the initial commit receipt, so an exact
        confirmed retry can finish this write after a crash without the ephemeral
        prepare record and without replaying over a later athlete statement (issue #281).
        """
        if not (state_dir / "store.json").is_file():
            return []
        receipt = read_current_plan(state_dir)["receipt"]
        intent = receipt.get("initialization_availability")
        if not isinstance(intent, dict):
            return []
        days = intent.get("days")
        before_hash = intent.get("before_hash")
        plan_hash = receipt.get("plan_hash")
        if not isinstance(days, list) or not days:
            return []
        if not isinstance(before_hash, str) or not before_hash:
            return []
        if not isinstance(plan_hash, str) or not plan_hash:
            return []
        try:
            athlete_evidence.settle_initialization_availability(
                state_dir,
                plan_hash=plan_hash,
                days=days,
                before_hash=before_hash,
                now=self._now(),
            )
        except (AthleteEvidenceError, StateStoreError) as exc:
            # This repository's own sentence -- an unknown weekday, a locked store, a
            # file it refuses to read as what it wrote. Specific on purpose: it names
            # what the coach should ask for again, and every filesystem failure reaching
            # it has already been reduced to a bounded category by the store (issue
            # #282).
            return [f"available days were not stored and will be asked again: {exc}"]
        except (GatewayError, OSError):
            # Everything the operating system authored. `str(exc)` on an `OSError`
            # interpolates the absolute path it failed on, so echoing it here would put
            # the deployment's state root and this owner's opaque id into a model-facing
            # warning. The athlete-visible half is unchanged either way -- the days were
            # not kept, ask again -- and the cause goes to the operator log instead,
            # which is the same place an unhandled failure already leaves it.
            LOGGER.warning("initial availability was not stored", exc_info=True)
            return ["available days were not stored and will be asked again"]
        return []

    def _require_no_plan_state(self, state_dir: Path) -> None:
        if (state_dir / "store.json").is_file():
            raise self._plan_state_exists(read_current_plan(state_dir))

    @staticmethod
    def _plan_state_exists(current: dict[str, Any]) -> GatewayError:
        """An account with a plan is never re-initialised: that would discard its history.

        The two ids say what exists; the detail says what the retry needs, because those
        are not the same list. A model that resends only what this refusal names walks
        into `invalid_request` on the missing `context` -- the change branch requires
        three fields and only `startCoachSession` returns the third, so a refusal that
        stops at the ids ends the turn instead of redirecting it (#303).
        """
        return GatewayError(
            HTTPStatus.CONFLICT,
            "plan_state_exists",
            "this account already has a plan, so this is a change to it rather than a "
            "first one; call startCoachSession, then call prepareCoachDecision again "
            "with plan_id, plan_version and the context that call returned",
            extra={
                "current_plan_id": current["plan_id"],
                "current_plan_version": current["current_version"],
            },
        )

    @staticmethod
    def _validate_initial_plan(
        plan: dict[str, Any],
        *,
        red_flags: Any = None,
        today: dt.date | None = None,
    ) -> dict[str, Any]:
        """The same validators every other path uses, applied to a plan with no history.

        ``validate_plan_state`` owns the structure. ``validate_adopted_plan`` asks the
        athlete-fitness half a plan change already gets from ``validate_bundle`` -- which
        needs a before plan, an event and a context a first plan does not have -- so the
        first week is not the one week where an unmeasured pace, heart rate or load could
        reach the athlete, or where an unexecutable session could enter the store, or
        where a symptom the athlete just reported reaches no deterministic check at all.

        Both prepare and commit run these checks. Bound safety metadata travels with
        the frozen plan, and current explicit session reports are also checked at commit.
        Unknown optional evidence supplies no positive safety signal or new denial.
        """
        structure = validate_plan_state(plan)
        adopted = validate_adopted_plan(plan, red_flags=red_flags, today=today)
        errors = list(structure.get("errors") or []) + list(adopted.get("errors") or [])
        warnings = list(structure.get("warnings") or []) + list(adopted.get("warnings") or [])
        if plan.get("version") != 1:
            errors.append("initial PlanState version must be 1")
        if errors:
            raise GatewayError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "validation_failed",
                extra={
                    "validation": {
                        "status": "blocked",
                        "errors": errors,
                        "warnings": warnings,
                    }
                },
            )
        return {"status": "passed", "errors": [], "warnings": warnings}

    def _build_context(
        self,
        request: ContextRequest,
        state_dir: Path,
        token: str,
        *,
        now: dt.datetime,
        recovery_signals: dict[str, Any] | None = None,
        domain: SourceDomain | None = None,
    ) -> tuple[dict[str, Any], SourceDomain]:
        """One context build, and the provider snapshot it read, for the caller to reuse.

        ``now`` is required rather than defaulted to ``self._now()`` on purpose: a route
        that builds twice has to state which single instant both builds ran against, and
        a default here is exactly how the second build silently acquires a second one.
        ``domain`` answers this build from a snapshot already in hand instead of reading
        the provider again -- see ``build_context_with_domain``.
        """
        report, built_domain = build_context_with_domain(
            request,
            state_dir=state_dir,
            source="intervals",
            evidence_reader=self._evidence_reader(token, state_dir) if domain is None else None,
            # The optional local evidence groups belong to one machine's owner, not to
            # whoever this request is serving.
            use_local_health_db=False,
            # Values already validated for this exact build window. The gateway never
            # receives or opens the database path that produced them.
            provided_recovery_signals=recovery_signals,
            now=now,
            domain=domain,
            read_recovery=self.config.health_data,
        )
        if report.get("status") != "passed":
            raise GatewayError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "context_blocked",
                extra={"validation": _validation_summary(report.get("validation"))},
            )
        return report, built_domain

    def prepare_decision(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """Project one coaching change request and preview it. Writes nothing, ever.

        The request carries coaching judgment only; ``project_change_request`` builds the
        candidate PlanState and DecisionEvent from the store's own current plan, and
        ``validate_bundle`` stays the single authority on whether they may be adopted.
        """
        state_dir = self._state_dir(owner_id)
        if not (state_dir / "store.json").is_file():
            # No plan yet, so this request is the first one. One contract, two
            # projections; see `_initialization_from_change`.
            return self.prepare_initialization(
                owner_id, token, self._first_plan_body(owner_id, body)
            )
        if body.get("plan_id") is None:
            # A first plan, arriving at an account that already has one. Answered as the
            # plan that exists rather than as a missing field, because that is the fact
            # the model has to act on -- read it, then change it.
            raise self._plan_state_exists(read_current_plan(state_dir))
        _refuse_first_plan_red_flags(body)
        context = self._context_for_prepare(owner_id, body)
        change_request = _object_field(body, "change_request")
        if "session_assessments" in change_request and _context_reference(body) is None:
            raise _invalid("session_assessments require the context_id from the coaching evidence read")
        plan_id = _string_field(body, "plan_id")
        plan_version = _integer_field(body, "plan_version")

        current = read_current_plan(state_dir)
        before = current["current_plan"]
        self._require_current(current, plan_id, plan_version)

        issued_at = self._instant()
        projection = project_change_request(
            before,
            change_request,
            context=context,
            issued_at=issued_at,
            language=athlete_evidence.prescription_language(
                athlete_evidence.stored_profile(athlete_evidence.load_evidence(state_dir)),
                change_request.get("summary"),
            ),
        )
        after = projection["after_plan"]
        event = projection["decision_event"]
        validation = validate_bundle(context, before, after, event)
        if validation["status"] != "passed":
            raise GatewayError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "validation_failed",
                extra={"validation": _validation_summary(validation)},
            )
        assessment_only = "session_assessments" in change_request and not projection["material_change"]
        if assessment_only and not event.get("session_assessments"):
            return {
                "status": "passed", **self._envelope(), "plan_id": current["plan_id"],
                "base_version": current["current_version"], "resulting_version": current["current_version"],
                "confirmation_required": False, "preview": projection["preview"],
                "validation": _validation_summary(validation),
            }
        calendar = (
            None if assessment_only
            else self._prepare_calendar(owner_id, token, before, after, body, issued_at)
        )
        if calendar is not None:
            projection["preview"]["calendar_delivery"] = delivery_preview(calendar)
        claims = _decision_claims(
                owner=self._owner_binding(owner_id),
                context=context,
                plan_id=current["plan_id"],
                base_version=current["current_version"],
                before_plan=before,
                after_plan=after,
                decision_event=event,
                preview=projection["preview"],
                # A request that moves nothing has nothing to confirm; asking anyway
                # trains the athlete to confirm without reading.
                confirmation_required=projection["material_change"] or bool((calendar or {}).get("effects")),
            )
        publish = False if assessment_only else self._publish_new_workouts(body)
        claims.update(request_hash=canonical_hash(change_request), publish_new_workouts=publish)
        if calendar is not None:
            claims["delivery_hash"] = canonical_hash(calendar)
        issued = self._prepare_transaction(owner_id, claims=claims,
            effect={"after_plan": after, "decision_event": event,
                    **({"calendar": calendar} if calendar is not None else {})},
            preview=projection["preview"], validation={"context": context},
            recovery_inputs={"change_request": change_request, "publish_new_workouts": publish},
            confirmation_required=claims["confirmation_required"], now=issued_at)
        if calendar is not None:
            self._name_calendar_account(owner_id, token, projection["preview"])
        unknowns = sorted(
            set(context.get("unknowns") or []) | set(event.get("unknowns") or [])
        )
        return {
            "status": "passed",
            **self._envelope(),
            "plan_id": current["plan_id"],
            "base_version": current["current_version"],
            "resulting_version": after.get("version"),
            "proposal": issued["proposal"],
            "expires_at": issued["expires_at"],
            "confirmation_required": claims["confirmation_required"],
            "preview": projection["preview"],
            "validation": _validation_summary(validation),
            "warnings": list(validation.get("warnings") or []),
            "unknowns": unknowns,
        }

    def _reread_evidence(
        self, owner_id: str, token: str, bound_context: dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, str | None, str | None]:
        """Read this athlete's evidence again, under the inputs the preview was built on.

        Returns the context, whatever recovery evidence could not travel with it, and --
        when the evidence could not be read at all -- why. The failure is returned rather
        than raised because a plan change is not a provider act: refusing one outright
        because Intervals was unreachable would cost the athlete the whole authoring turn
        for a reason that has nothing to do with their training, and reading a stale
        answer as a fresh one is the conversion AGENTS.md 3 forbids. The caller decides
        which, and this only reports which case it is.

        A confirmation carries none of the athlete inputs the preview was built on, so
        they are read back off the bound context (``_request_from_context``). Without one
        -- the process was replaced -- the build runs on stored evidence alone, which is
        the honest floor: nothing here holds what was said in a conversation this process
        never saw.
        """
        timezone_name, _ = self._settings(owner_id)
        now = self._now()
        dropped: str | None = None
        try:
            if bound_context is None:
                request = _context_request({}, timezone_name=timezone_name)
                signals = None
            else:
                request = _request_from_context(
                    bound_context, timezone_name=timezone_name
                )
                signals, dropped = _carried_recovery_signals(
                    bound_context, build_window(request, now)
                )
            request = replace(request, red_flags=self._current_red_flags(owner_id, request.red_flags))
            report, _ = self._build_context(
                request,
                self._state_dir(owner_id),
                token,
                now=now,
                recovery_signals=signals,
            )
        except ContextBuildError as exc:
            upstream = getattr(exc, "upstream_status", None)
            if isinstance(exc, ProviderAuthError) or upstream == HTTPStatus.UNAUTHORIZED:
                # The same sign-out every other route performs on a refused credential,
                # performed even though this request is not failing on it: a revoked
                # connection must be challenged on the next call rather than survive
                # because one confirmation chose not to depend on it.
                self._forget_connection(token)
            return None, None, str(exc)
        except GatewayError as exc:
            if exc.code != "context_blocked":
                raise
            # A context that will not validate cannot answer whether the evidence moved
            # either, and it is not this confirmation's failure to report.
            return None, None, exc.detail or "the rebuilt context did not validate"
        return report["context"], dropped, None

    def _superseded_decision(
        self,
        owner_id: str,
        token: str,
        body: dict[str, Any],
        *,
        change_request: dict[str, Any],
        bound_context: dict[str, Any] | None,
        reason: str,
        prepared_context: dict[str, Any] | None = None,
        moved: list[str] | None = None,
        dropped: str | None = None,
    ) -> GatewayError:
        """Prepare this same change again against what is true now, and refuse with it.

        Every refusal this replaces was a dead end. The confirmation was not applied and
        the caller was told to start over: read the session again, author the week again,
        preview it again. Authoring is the expensive half and none of it was wrong -- so
        what comes back instead is the same change request projected onto the plan and
        the evidence that stand at this moment, ready for one more confirmation
        (issue #358).

        Nothing is written here and nothing is softened: the athlete's confirmation
        applied to material that has moved, so it is refused, and the proposal handed back
        binds the new material rather than the old. What changes is that the next turn is
        "here is the updated week, confirm" rather than five minutes of re-authoring.

        ``prepare_decision`` is called rather than reimplemented, so a preview handed out
        by a refusal cannot drift from one handed out by ``prepareCoachDecision``.
        """
        context = prepared_context
        if context is None:
            context, dropped, unreadable = self._reread_evidence(
                owner_id, token, bound_context
            )
            if context is None:
                return GatewayError(
                    HTTPStatus.CONFLICT,
                    "proposal_superseded",
                    f"{reason}; nothing was written, and the evidence could not be read "
                    f"to prepare it again ({unreadable}). Run startCoachSession, then "
                    "prepare the change again.",
                )
        current = read_current_plan(self._state_dir(owner_id))
        prepared = self.prepare_decision(
            owner_id,
            token,
            {
                **{
                    key: value
                    for key, value in body.items()
                    # The confirmation half of the request, and the two things resolved
                    # for it above: this is a preview, and it runs against the context
                    # and the change request the confirmation resolved rather than
                    # whatever the request happened to carry -- which, since a
                    # confirmation may send the proposal alone, is often neither.
                    if key not in ("proposal", "confirmed", "context", "change_request")
                },
                "context": context,
                "change_request": change_request,
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
            },
        )
        extra: dict[str, Any] = {
            "prepared": {
                key: value
                for key, value in prepared.items()
                if key not in _PREPARE_ECHO_OMITTED
            }
        }
        if moved:
            extra["moved"] = list(moved)
        if dropped:
            extra["dropped"] = [dropped]
        return GatewayError(
            HTTPStatus.CONFLICT,
            "proposal_superseded",
            f"{reason}; nothing was written. `prepared` is what prepareCoachDecision "
            "returns now: show its preview, take one confirmation, then call "
            "applyCoachDecision with its proposal.",
            extra=extra,
        )

    def apply_decision_request(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """Authenticate, replay a committed approval, or validate and commit frozen bytes."""
        self._require_apply_fields(body)
        proposal = _string_field(body, "proposal")
        authenticated = self._authenticate_transaction(owner_id, proposal, kind=("initialization", "decision"))
        claims = authenticated["claims"]
        resumed = self._resume_confirmed_calendar(owner_id, token, body, proposal, claims)
        if resumed is not None:
            return resumed
        if claims["kind"] == "initialization":
            return self.apply_initialization(owner_id, token, body)
        if claims.get("confirmation_required") and body.get("confirmed") is not True:
            raise GatewayError(HTTPStatus.CONFLICT, "confirmation_required")
        state_dir = self._state_dir(owner_id)
        current = read_current_plan(state_dir)
        receipt = current["receipt"]
        if (receipt.get("plan_hash") == claims.get("after_hash")
                and receipt.get("event_hash") == claims.get("event_hash")
                and receipt.get("context_hash") == claims.get("context_hash")):
            return {"status": "passed", **self._envelope(), "plan_id": current["plan_id"],
                    "plan_version": current["current_version"], "event_id": receipt.get("event_id"),
                    "idempotent_replay": True, "validation": {"status": "passed", "errors": [], "warnings": []}}
        opened = self._held_transaction(owner_id, proposal, kind="decision", confirmed=body.get("confirmed"))
        record = opened["record"]
        context = record["validation"]["context"]
        recovery = record["recovery_inputs"]
        change_request = recovery["change_request"]
        if current["plan_id"] != claims["plan_id"] or current["current_version"] != claims["base_version"]:
            raise self._superseded_decision(owner_id, token, recovery, change_request=change_request,
                bound_context=context, reason="the plan has moved since this preview")
        fresh, dropped, unreadable = self._reread_evidence(owner_id, token, context)
        if unreadable is not None:
            if opened["expired"]:
                raise GatewayError(HTTPStatus.CONFLICT, "proposal_expired", unreadable)
        elif _evidence_digest(fresh) != claims.get("evidence_digest"):
            if change_request.get("session_assessments"):
                raise GatewayError(
                    HTTPStatus.CONFLICT, "assessment_evidence_changed",
                    "Read the latest coaching evidence and assess the session again before saving.",
                )
            raise self._superseded_decision(owner_id, token, recovery, change_request=change_request,
                bound_context=context, prepared_context=fresh, dropped=dropped,
                moved=_moved_evidence(context, fresh), reason="the evidence has moved since this preview")
        before = current["current_plan"]
        after, event = record["effect"]["after_plan"], record["effect"]["decision_event"]
        # New explicit symptoms still reach validation even when an optional provider
        # read failed. The frozen context remains the original receipt binding.
        validation_context = copy.deepcopy(context)
        validation_context.setdefault("constraints", {})["red_flags"] = self._current_red_flags(
            owner_id, (context.get("constraints") or {}).get("red_flags"))
        validation = validate_bundle(validation_context, before, after, event)
        if validation["status"] != "passed":
            raise GatewayError(HTTPStatus.UNPROCESSABLE_ENTITY, "validation_failed",
                               extra={"validation": _validation_summary(validation)})
        confirmed_delivery = self._transaction_calendar(proposal, record)
        account = self._calendar_account_for_apply(owner_id, token, confirmed_delivery)
        result = apply_confirmed_decision(state_dir, proposal_claims=claims, context=validation_context,
                                         after=after, event=event, confirmed_delivery=confirmed_delivery)
        return self._complete_calendar(owner_id, token, after, confirmed_delivery, {
            "status": "passed", **self._envelope(), "plan_id": result["plan_id"],
            "plan_version": result["current_version"], "event_id": event.get("event_id"),
            "idempotent_replay": result["idempotent_replay"],
            **({"session_assessments": event["session_assessments"]}
               if event.get("session_assessments") else {}),
            "validation": _validation_summary(result.get("validation")),
        }, context=fresh or validation_context, account=account)

    def _run_threshold_hr(self, token: str) -> int | None:
        """The account's Run threshold HR, or ``None`` when it cannot be read.

        The hosted token carries ``SETTINGS:WRITE``, which includes read access, so this
        is a read the hosted entry can make. ``None`` blocks only a workout carrying a
        heart-rate ceiling, and blocks it at preview with one actionable message rather
        than after a provider write -- coaching capability stays entry-agnostic.
        """
        transport = self._workout_transport(token)
        observed, value = transport.run_threshold_hr()
        if not observed or isinstance(value, bool) or not isinstance(value, int) or value < 1:
            return None
        return value

    def prepare_delivery(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """Derive the exact preview set for sessions of the *current* plan. No writes.

        ``withdraw: true`` previews the opposite direction instead: removing superseded
        delivered workouts rather than delivering new ones. Both directions return the
        same signed ``proposal``. The record freezes the exact set and direction;
        ``applyWorkoutDelivery`` takes only that proposal and confirmation. The returned
        delivery_set is informational and cannot supply commit authority.

        ``resume_attempt_id`` is the answer to a conversation that ended mid-delivery
        (issue #272). The confirmed set lived in that conversation and went with it, and
        until this the only thing a new one could do was abandon the reservation --
        which releases the fence and finishes nothing. So the set is derived again here,
        from the plan the reservation itself is bound to. Nothing about it is trusted for
        being a resume: the plan cannot have moved while a reservation is open, every
        workout is checked against the plan again before any provider call, an operation
        the journal already recorded is skipped, and an owned marker is upserted rather
        than added -- so this converges the same delivery instead of repeating it. The
        caller names only the reservation; the sessions and the direction come off the
        reservation, because those are what the athlete already approved.

        ``target_account`` is another hashed field, added for the same reason
        (issue #396): the calendar being written to belongs to *an account*, and until
        this preview said which one, an athlete holding a normal account and a review
        account had nothing to confirm against. The response names it in words; the set
        carries the keyed handle, and ``applyWorkoutDelivery`` refuses a bearer that
        resolves to a different one. A re-derived resume set carries it too, and is where
        it matters most: a reservation outlives the conversation that opened it, so the
        bearer confirming the resume is the one thing about it that may genuinely have
        changed.
        """
        state_dir = self._state_dir(owner_id)
        resume_attempt_id = body.get("resume_attempt_id")
        if resume_attempt_id is not None and not isinstance(resume_attempt_id, str):
            raise _invalid("resume_attempt_id must be the attempt_id of an open reservation")
        resumed_attempt: dict[str, Any] | None = None
        if resume_attempt_id:
            resumed_attempt = pending_delivery_attempt(state_dir)
            if resumed_attempt is None or resumed_attempt["attempt_id"] != resume_attempt_id:
                raise GatewayError(
                    HTTPStatus.CONFLICT,
                    "attempt_mismatch",
                    extra={
                        "unresolved_delivery": (
                            _attempt_view(resumed_attempt) if resumed_attempt else None
                        )
                    },
                )
            # Bound to the plan as it stands, not as the reservation opened. A set that
            # landed one of its sessions recorded that landing, which is a version this
            # reservation itself produced -- the only kind of move a fence permits -- and
            # the preview has to be derived against what the store actually holds.
            standing = read_current_plan(state_dir)
            accepted = {
                resumed_attempt["plan_version"],
                resumed_attempt["recorded_plan_version"],
            } - {None}
            if (
                standing["plan_id"] != resumed_attempt["plan_id"]
                or standing["current_version"] not in accepted
            ):
                raise GatewayError(
                    HTTPStatus.CONFLICT,
                    "stale_plan_version",
                    extra={
                        "current_plan_version": standing["current_version"],
                        "unresolved_delivery": _attempt_view(resumed_attempt),
                    },
                )
            if resumed_attempt["kind"] == "withdrawal":
                # Deliberately not offered, because re-deriving the set would be a
                # guess. Recording a withdrawal removes `superseded_external_id` from
                # the session it withdrew, so a partly completed one leaves the plan
                # unable to say which event the finished half was pointing at -- and the
                # journal's id is what this product *wrote*, not what the athlete
                # approved deleting. Withdrawing what is left is an ordinary preview of
                # the sessions that still carry a superseded event, which needs its own
                # confirmation because it is its own set (issue #272).
                raise _invalid(
                    "a withdrawal reservation cannot be resumed this way: preview the "
                    "sessions that still carry execution.superseded_external_id with "
                    "withdraw: true and confirm that set, or clear this reservation "
                    "once the athlete has checked the calendar"
                )
            # What the athlete already approved, not what this call chose. A caller that
            # sends the sessions and the direction it read off `unresolved_delivery` is
            # checked against the reservation rather than trusted; one that sends
            # neither has them supplied. Either way a resume cannot become a differently
            # scoped delivery wearing a reservation's id.
            withdrawing = resumed_attempt["kind"] == "withdrawal"
            stated_sessions = body.get("session_ids")
            if stated_sessions is not None and sorted(
                _string_list_field(body, "session_ids")
            ) != list(resumed_attempt["session_ids"]):
                raise _invalid(
                    "a resumed delivery covers the sessions this reservation already "
                    f"approved: {', '.join(resumed_attempt['session_ids'])}"
                )
            if _optional_bool(body, "withdraw") is not None and bool(
                _optional_bool(body, "withdraw")
            ) != withdrawing:
                raise _invalid(
                    "a resumed delivery keeps this reservation's own direction, which is "
                    f"{resumed_attempt['kind']}"
                )
            for field, stated, actual in (
                ("plan_id", body.get("plan_id"), standing["plan_id"]),
                ("plan_version", body.get("plan_version"), standing["current_version"]),
            ):
                # Checked, not overwritten. On the ordinary path a wrong `plan_version`
                # is a `stale_plan_version` refusal; silently correcting it here would
                # make the one path that cannot re-preview also the one that never says
                # the caller was out of date.
                if stated is not None and stated != actual:
                    raise _invalid(
                        f"{field} is {stated!r}; this reservation is on {actual!r}. "
                        "Omit it on a resume, or send what startCoachSession reports"
                    )
            body = {
                **body,
                "plan_id": standing["plan_id"],
                "plan_version": standing["current_version"],
                "session_ids": list(resumed_attempt["session_ids"]),
                "withdraw": withdrawing,
            }
        plan_id = _string_field(body, "plan_id")
        plan_version = _integer_field(body, "plan_version")
        session_ids = _string_list_field(body, "session_ids")
        withdraw = bool(_optional_bool(body, "withdraw"))
        if withdraw:
            # The former apply-time timezone override is prepare metadata now.
            # Reject an unresolvable timezone before asking for its confirmation.
            self._local_day(owner_id, body)

        # Only what the plan already records, which is what `recorded` means. Passing the
        # whole reservation would switch `prepare_delivery_proposal`'s already-published
        # guard off for every session in it.
        #
        # A wider set was tried and withdrawn. The argument for it was a run dying
        # between the PlanState commit and the journal mark -- but `recorded_plan_version`
        # is written by the same call that writes the mark, so that window leaves the
        # store a version ahead with no accepted version to match, and the resume is
        # refused by `stale_plan_version` long before reaching here. The widening changed
        # behaviour only for a journal state this code cannot produce, and changed it for
        # the worse: the preview succeeded, told the athlete a session was not yet
        # delivered when the plan said it was, spent their confirmation, and refused at
        # apply instead of at preview.
        already_recorded = (
            [
                operation["session_id"]
                for operation in resumed_attempt["operations"]
                if operation["state"] == "recorded"
            ]
            if resumed_attempt is not None
            else []
        )
        current = read_current_plan(state_dir)
        self._require_current(current, plan_id, plan_version)
        target_account = self._require_account_binding(owner_id)
        named_account = self._require_named_account(
            self._connected_account(owner_id, token)
        )
        if withdraw:
            transport = self._workout_transport(token)
            proposal_set = prepare_withdrawal_set(
                current["current_plan"],
                session_ids,
                read_event=transport.find_event,
                target_account=target_account,
            )
            preview = [
                {
                    "session_id": item["session_id"],
                    "scheduled_date": item["scheduled_date"],
                    "superseded_external_id": item["superseded_external_id"],
                    # The entry as the calendar holds it, which is what is being
                    # removed. Its date is the one to read: after a move the session
                    # above carries the new day while the event still sits on the old.
                    "event_present": item["observed_event"]["present"],
                    "event_date": item["observed_event"].get("scheduled_date"),
                    "event_name": item["observed_event"].get("name"),
                }
                for item in proposal_set["items"]
            ]
        else:
            transport = self._workout_transport(token)
            proposal_set = prepare_delivery_set(
                current["current_plan"],
                session_ids,
                read_run_threshold_hr=lambda: self._run_threshold_hr(token),
                read_run_sport_settings=transport.require_run_sport_settings,
                resumes_attempt_id=resume_attempt_id or None,
                resumes_opened_at=(
                    resumed_attempt["opened_at"] if resumed_attempt is not None else None
                ),
                # Only the sessions this reservation already recorded. Passing all of
                # them would switch off `prepare_delivery_proposal`'s "this is already
                # published" guard for the whole set, and that guard is what stops a
                # resume becoming a way to re-publish a session no reservation is
                # holding open.
                allow_delivered=already_recorded,
                target_account=target_account,
            )
            preview = [
                {
                    "session_id": item["session_id"],
                    "scheduled_date": item["workout"]["scheduled_date"],
                    "sport": item["workout"]["sport"],
                    "name": item["workout"]["name"],
                    "plan_prescription": item["preview"]["plan_prescription"],
                    "delivered_description": item["preview"]["delivered_description"],
                    # The delivered text says `50-86% LTHR` where the plan says 140 bpm.
                    # Without this the athlete would be asked to confirm a percentage
                    # whose meaning only the provider knows.
                    "hr_ceiling_resolution": item["preview"]["hr_ceiling_resolution"],
                    "owned_external_id": item["owned_external_id"],
                    "proposal_hash": item["proposal_hash"],
                    # On a resume, which of these rows is a no-op. The confirmation
                    # covers the whole set because the reservation does, but a row the
                    # journal already recorded will be skipped rather than written, and
                    # an athlete asked to approve "two sessions" that produce one
                    # calendar write was told something the product knew was untrue.
                    **(
                        {"already_delivered": item["session_id"] in already_recorded}
                        if resumed_attempt is not None
                        else {}
                    ),
                }
                for item in proposal_set["items"]
            ]
        issued = self._prepare_transaction(owner_id,
            claims={"kind": "withdrawal" if proposal_set["direction"] == WITHDRAW_DIRECTION else "delivery",
                    "owner": self._owner_binding(owner_id)}, effect=proposal_set, preview=preview,
            validation={key: body[key] for key in ("timezone",) if key in body}, recovery_inputs={},
            confirmation_required=True, now=self._instant())
        return {
            "status": "passed",
            **self._envelope(),
            "plan_id": proposal_set["plan_id"],
            "plan_version": proposal_set["plan_version"],
            "proposal_id": proposal_set["proposal_id"],
            "proposal": issued["proposal"],
            "confirmation_required": True,
            # The account this set will write to, named before anything is written. The
            # opaque set binds the same account by its keyed handle, so what the athlete
            # confirms here and what the apply is allowed to touch are one fact.
            "target_account": named_account,
            "preview": preview,
            # A missing provider prerequisite is confirmed in the same exact preview as
            # the workouts. The opaque set carries and hashes this list too.
            "settings_changes": proposal_set.get("settings_changes", []),
            # Handed back exactly as prepared. `direction` is one of the set's own
            # hashed fields, so the athlete's confirmation binds which way this moves
            # the calendar the same way it binds which sessions and which content.
            "delivery_set": proposal_set,
        }

    def apply_workout_delivery(self, owner_id: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
        """Apply the exact frozen delivery or withdrawal set named by its signed token."""
        self._require_apply_fields(body)
        proposal = _string_field(body, "proposal")
        authenticated = self._authenticate_transaction(owner_id, proposal, kind=("delivery", "withdrawal"))
        try:
            opened = self._held_transaction(
                owner_id, proposal, kind=authenticated["claims"]["kind"],
                confirmed=body.get("confirmed"),
            )
        except GatewayError as exc:
            if exc.code != "proposal_expired":
                raise
            # A lost preview cannot authorize a write. The existing reservation can
            # still name the normal recovery prepare, without reconstructing an effect.
            pending = pending_delivery_attempt(self._state_dir(owner_id))
            if pending is not None and pending["kind"] == "delivery":
                raise GatewayError(
                    HTTPStatus.CONFLICT, "proposal_expired",
                    "the exact prepared transaction is no longer held; call "
                    "prepareWorkoutDelivery with resume_attempt_id " + pending["attempt_id"]
                    + " to preview the open delivery again",
                ) from exc
            raise
        record = opened["record"]
        delivery_set = record["effect"]
        self._require_approved_account(owner_id, delivery_set)
        if delivery_set["direction"] == WITHDRAW_DIRECTION:
            result = self._apply_withdrawal(owner_id, token, record["validation"], delivery_set)
        elif delivery_set["direction"] == DELIVER_DIRECTION:
            result = self._apply_delivery(owner_id, token, delivery_set)
        else:
            raise _invalid('delivery_set.direction must be "deliver" or "withdraw"')
        result.pop("proposal_hash", None)
        return {**result, "proposal": proposal}

    def _require_account_binding(self, owner_id: str) -> dict[str, str]:
        """This owner's account handle, or a refusal -- never an unbound delivery.

        An authorized request always has an identity row: the owner exists because the
        row does. So ``None`` here is a broken registry, and the only safe answer is to
        stop, because a set prepared without a binding is a set nothing can check before
        it writes.

        Which is also why the refusal does not offer a reconnect. The bearer already
        proved this owner; what failed is this deployment's own lookup, and sending the
        athlete back through a consent flow spends their time on the one thing that
        cannot repair it.
        """
        binding_value = self._account_binding(owner_id)
        if binding_value is None:
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "account_mismatch",
                "this deployment could not look up which Intervals account this "
                "connection belongs to, so nothing was written; this is not a problem "
                "with the athlete's authorization and reconnecting will not clear it",
            )
        return binding_value

    def _require_named_account(self, account: dict[str, Any]) -> dict[str, Any]:
        """Refuse a write whose destination the provider and the registry disagree about.

        ``mismatch`` means the account this token actually reaches at Intervals is not the
        athlete this connection is registered as. Every write goes to the token's account
        and every store read goes to the registered one, so a delivery here would put a
        workout on one person's calendar and record it against another's -- the exact harm,
        arriving as the one signal that can see it.

        Only ``mismatch`` refuses. ``unavailable`` is a Settings permission the athlete did
        not grant, an expired token, or a provider having a bad minute; the destination was
        already settled by the identity registry in that case, and losing the words for it
        must not cost anybody their workout.
        """
        if account.get("resolution") == connected_account.MISMATCH:
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "account_mismatch",
                "Intervals answered for a different athlete than this connection is "
                "registered as, so which calendar this would write to cannot be "
                "established; reconnect Intervals and try again",
            )
        return account

    def _require_approved_account(
        self, owner_id: str, delivery_set: dict[str, Any]
    ) -> None:
        """Refuse to write a set that was prepared against a different Intervals account.

        The scenario this exists for is one person with two accounts -- their own and a
        review account -- and a conversation that saw a preview for one of them. The
        bearer can change underneath that conversation: re-authorizing as the other
        account mints a new token, and the confirmed set from before is still sitting in
        the transcript. Preview one account, write the other, with nothing in between
        saying so (issue #396).

        Checked before the reservation is opened and against the identity registry alone,
        so a provider outage can never be what decides whose calendar is written. A set
        carrying no binding at all was prepared by a build that did not bind one; it is
        refused rather than trusted, because "which account" is not a field this can
        guess.
        """
        target = delivery_set.get("target_account")
        if not connected_account.is_binding(target):
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "account_mismatch",
                "this delivery was prepared before this gateway bound a set to the "
                "Intervals account it writes to; prepare it again to see which account "
                "is being written",
            )
        if target != self._require_account_binding(owner_id):
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "account_mismatch",
                "this delivery was prepared for a different Intervals account than the "
                "one this connection belongs to; prepare it again from this connection "
                "and confirm the account it names",
            )

    def _apply_delivery(
        self, owner_id: str, token: str, delivery_set: dict[str, Any]
    ) -> dict[str, Any]:
        """Publish one confirmed set through the existing binding, dedupe and read-back."""
        state_dir = self._state_dir(owner_id)
        approval = approve_delivery_set(delivery_set, approved_by=f"owner:{owner_id}")
        # Read after the set has validated and before the reservation is opened, so
        # naming the account costs nothing on a refused set and can never be the thing
        # that leaves a delivery half-done. Which account this is was already settled by
        # `_require_approved_account`; this says it in words, and stops if the provider
        # answers for somebody else.
        target_account = self._require_named_account(
            self._connected_account(owner_id, token)
        )
        transport = self._workout_transport(token)
        # One boundary, shared with the CLI: it reserves the store before the first
        # Intervals write and records whatever Intervals accepted, so a set that fails
        # halfway still reports the events that exist (archived issue #110).
        receipt = deliver_approved_set(
            state_dir, delivery_set, approval, transport=transport
        )
        state_update = receipt["state_update"]
        return {
            "status": receipt["status"],
            **self._envelope(),
            "delivery_state": receipt["delivery_state"],
            "max_delivery_state": MAX_DELIVERY_STATE,
            "plan_id": state_update["plan_id"],
            "plan_version": state_update["current_version"],
            "receipt_id": receipt["receipt_id"],
            "proposal_hash": receipt["proposal_hash"],
            # The account that was written, named the same way the preview named it, so
            # "which calendar holds this" is answerable from the result rather than from
            # whatever the conversation remembers.
            "target_account": target_account,
            "settings_changes": receipt["settings_changes"],
            "delivered": [
                {
                    "session_id": item["observation"]["session_id"],
                    "external_id": item["observation"]["external_id"],
                    "owned_external_id": item["owned_external_id"],
                    "operation": item["operation"],
                    "delivery_state": item["delivery_state"],
                }
                for item in receipt["item_receipts"]
            ],
            # Present and empty on a clean delivery; on a partial one it names every
            # session the athlete asked for that Intervals does not hold.
            "unresolved": receipt["unresolved"],
            # True when this store is still holding a reservation because Intervals may
            # hold an effect nothing has reconciled. Retrying this same delivery_set is
            # what converges it; no plan change is possible until it does (archived issue #121).
            "attempt_open": receipt["attempt_open"],
            "state_update": {
                "event_id": state_update.get("event_id"),
                "idempotent_replay": state_update["idempotent_replay"],
                "session_ids": state_update["session_ids"],
                "external_ids": state_update["external_ids"],
            },
        }

    def _apply_withdrawal(
        self,
        owner_id: str,
        token: str,
        body: dict[str, Any],
        proposal_set: dict[str, Any],
    ) -> dict[str, Any]:
        """Remove the confirmed superseded events, and record only what was verified gone."""
        state_dir = self._state_dir(owner_id)
        approval = approve_withdrawal_set(proposal_set, approved_by=f"owner:{owner_id}")
        target_account = self._require_named_account(
            self._connected_account(owner_id, token)
        )
        transport = self._workout_transport(token)
        receipt = withdraw_approved_set(
            state_dir,
            proposal_set,
            approval,
            transport=transport,
            today=self._local_day(owner_id, body),
        )
        state_update = receipt["state_update"]
        return {
            "status": receipt["status"],
            **self._envelope(),
            "plan_id": state_update["plan_id"],
            "plan_version": state_update["current_version"],
            "receipt_id": receipt["receipt_id"],
            "proposal_hash": receipt["proposal_hash"],
            "target_account": target_account,
            "withdrawn": [
                {
                    "session_id": item["session_id"],
                    "external_id": item["withdrawn_external_id"],
                }
                for item in receipt["withdrawn"]
            ],
            "unresolved": receipt["unresolved"],
            "attempt_open": receipt["attempt_open"],
        }

    def clear_delivery_attempt(
        self, owner_id: str, token: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        """Abandon a delivery reservation the athlete can no longer retry. Consequential.

        Retrying the same confirmed set is always the better answer -- it converges
        without a second event -- but the confirmed set lives only in the conversation
        that prepared it, and a conversation that ended took it with it. That left the
        documented recovery on the server's local CLI, which a hosted athlete has no way
        to reach.

        So this exists, and it is deliberately the smaller of the two paths: it releases
        the fence and reconciles nothing. Whatever the journal still names is now the
        athlete's to check on the Intervals calendar, which is why it is bound to the
        exact reservation they were shown -- an id that no longer names what the store
        holds clears nothing -- and why the response repeats what it just abandoned.

        The owner comes from the bearer token alone. There is no body field that could
        name a different athlete's store.
        """
        state_dir = self._state_dir(owner_id)
        attempt_id = _string_field(body, "attempt_id")
        if body.get("confirmed") is not True:
            raise GatewayError(HTTPStatus.CONFLICT, "confirmation_required")

        open_attempt = pending_delivery_attempt(state_dir)
        if open_attempt is None:
            # Idempotent on purpose: a repeated clear, or one for a delivery that
            # converged on its own, is a no-op to report -- not a failure, and not a
            # reason to touch a store that is no longer fenced.
            return {
                "status": "passed",
                **self._envelope(),
                "cleared": False,
                "attempt_id": None,
                "abandoned": [],
                "detail": "this account holds no delivery reservation; nothing was cleared",
            }
        if open_attempt["attempt_id"] != attempt_id:
            # The athlete confirmed one reservation and the store holds another, so the
            # confirmation covers nothing here. Report the one that is actually open.
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "attempt_mismatch",
                extra={"unresolved_delivery": _attempt_view(open_attempt)},
            )

        self._forget_resumes_of(owner_id, attempt_id)
        # The same store function the local CLI recovery uses, so there is one definition
        # of what releasing a reservation means; the id is re-checked under its lock.
        report = close_delivery_attempt(
            state_dir, attempt_id=attempt_id, abandon_unresolved=True
        )
        abandoned = [
            {
                "session_id": operation["session_id"],
                "operation": operation["operation"],
                "state": operation["state"],
                "external_id": operation["external_id"],
            }
            for operation in report["abandoned"]
        ]
        return {
            "status": "passed",
            **self._envelope(),
            "cleared": report["cleared"],
            "attempt_id": attempt_id,
            "abandoned": abandoned,
            "detail": (
                "the delivery reservation is released and plan changes are possible again; "
                + (
                    "this product no longer tracks the operations listed above, so the "
                    "Intervals calendar is now the only record of whether they landed"
                    if abandoned
                    else "nothing had reached Intervals under it"
                )
            ),
        }

    @staticmethod
    def _require_current(current: dict[str, Any], plan_id: str, plan_version: int) -> None:
        """The store decides what is current; the request only says what it expected."""
        if current["plan_id"] != plan_id:
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "plan_mismatch",
                extra={"current_plan_id": current["plan_id"]},
            )
        if current["current_version"] != plan_version:
            raise GatewayError(
                HTTPStatus.CONFLICT,
                "stale_plan_version",
                extra={"current_plan_version": current["current_version"]},
            )


# --------------------------------------------------------------------------------------
# HTTP layer
# --------------------------------------------------------------------------------------


# This gateway's own authorization server. `AUTHORIZATION_PATH` is where a client starts,
# `CALLBACK_PATH` is what Intervals is told to come back to, and `ACCESS_TOKEN_PATH`
# issues the token the MCP entry accepts.
AUTHORIZATION_PATH = "/oauth/authorize"
CALLBACK_PATH = "/oauth/callback"
ACCESS_TOKEN_PATH = "/oauth/token"

# RFC 7591 dynamic client registration. An MCP client that has never been configured with
# a client id asks here for one; see `CoachGateway.register_client` for why it is answered
# without a secret.
REGISTRATION_PATH = "/oauth/register"
MCP_PATH = "/mcp"
# RFC 9728 and RFC 8414. Both are anonymous by construction: a client reads them precisely
# because it does not yet hold a token.
PROTECTED_RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"
AUTHORIZATION_SERVER_METADATA_PATH = "/.well-known/oauth-authorization-server"
# Both RFCs also define a path-aware form, where the protected resource's own path is
# appended to the well-known prefix. The resource here is `/mcp`, so a conforming client
# may look under either spelling; both are served, with the same document, because a
# client that finds neither cannot start an authorization at all.
_METADATA_PATH_SUFFIX = MCP_PATH
# And one spelling neither RFC defines: the well-known segment appended *after* the
# resource path rather than inserted before it, which is what a client gets by treating
# the endpoint URL as a base and joining.
#
# **Name it accurately: this is a compatibility shim for observed client behaviour, not a
# generalisation of anything.** It is not conformant, no specification asks for it, and
# this server never advertises it -- the challenge names the path-aware spelling. It is
# served because production logged a client probing exactly these two paths, twice in a
# row, and then giving up without ever reaching a spelling that would have answered.
# Discovery is the one failure with no recovery: a client that finds none of them does
# not conclude "wrong path", it concludes there is no authorization here to find.
#
# What would retire it: evidence that nothing asks for these paths any more. This
# deployment keeps no request-path telemetry, so that evidence is a log read rather than
# a dashboard -- and until somebody does it, two dictionary entries onto documents
# already being served is the cheaper side of the trade.
_JOINED_METADATA_PREFIX = MCP_PATH
# Not a standard: the path one plugin directory checks to confirm that whoever submitted
# a listing controls the host the MCP server answers on. It is served from here because
# it has to be -- the token must appear on the MCP host itself, and nothing else answers
# on that domain.
OPENAI_APPS_CHALLENGE_PATH = "/.well-known/openai-apps-challenge"

# Where somebody holding only this server's address finds out what it is and how to get
# from no account at all to a first plan. The OAuth path carries no page of this
# gateway's, and adding one is an owner decision, so the pointer rides on what anyone can
# read without a token: a GET on the root, a GET on `/mcp`, and the two discovery
# documents. The pages themselves live on the product site, which owns the setup steps.
SETUP_GUIDE_URL = "https://paceandstaystrong.com/#setup"
SETUP_GUIDE_URL_ZH_HANT = "https://paceandstaystrong.com/zh/#setup"
LLMS_TXT_URL = "https://paceandstaystrong.com/llms.txt"
_SETUP_POINTER = {
    "setup_guide": SETUP_GUIDE_URL,
    "setup_guide_zh_hant": SETUP_GUIDE_URL_ZH_HANT,
    "llms_txt": LLMS_TXT_URL,
}


def service_index(base_url: str | None) -> dict[str, Any]:
    """What a GET on the root answers: what this server is, and where setup starts.

    Static, anonymous and owner-free. A person or an agent given only the MCP address
    tends to try the address itself and then its root; both now name the setup guide
    instead of answering with a bare refusal.
    """
    index: dict[str, Any] = {
        "name": mcp_transport.SERVER_TITLE,
        "about": (
            "A running and strength coach used from Claude or ChatGPT as a custom "
            "connector (remote MCP server). It reads training from the athlete's own "
            "Intervals.icu account; the setup guide starts from no account at all."
        ),
        **_SETUP_POINTER,
    }
    if base_url is not None:
        index["mcp_endpoint"] = f"{base_url}{MCP_PATH}"
    return index


# path -> (allowed method, route kind). Unknown paths 404, known paths with the wrong
# method 405; neither reaches an owner or a provider.
ROUTES: dict[str, tuple[str, str]] = {
    "/": ("GET", "service_index"),
    "/healthz": ("GET", "health"),
    "/readyz": ("GET", "readiness"),
    AUTHORIZATION_PATH: ("GET", "gateway_authorize"),
    CALLBACK_PATH: ("GET", "gateway_callback"),
    ACCESS_TOKEN_PATH: ("POST", "gateway_token"),
    REGISTRATION_PATH: ("POST", "client_registration"),
    PROTECTED_RESOURCE_METADATA_PATH: ("GET", "protected_resource_metadata"),
    PROTECTED_RESOURCE_METADATA_PATH + _METADATA_PATH_SUFFIX: (
        "GET",
        "protected_resource_metadata",
    ),
    AUTHORIZATION_SERVER_METADATA_PATH: ("GET", "authorization_server_metadata"),
    AUTHORIZATION_SERVER_METADATA_PATH + _METADATA_PATH_SUFFIX: (
        "GET",
        "authorization_server_metadata",
    ),
    _JOINED_METADATA_PREFIX + PROTECTED_RESOURCE_METADATA_PATH: (
        "GET",
        "protected_resource_metadata",
    ),
    _JOINED_METADATA_PREFIX + AUTHORIZATION_SERVER_METADATA_PATH: (
        "GET",
        "authorization_server_metadata",
    ),
    OPENAI_APPS_CHALLENGE_PATH: ("GET", "openai_apps_challenge"),
    # POST only. A GET here would be the request to open an SSE stream, which this
    # stateless server does not serve, so it is refused as a wrong method rather than
    # answered with an empty stream the client would then wait on.
    MCP_PATH: ("POST", "mcp"),
}


# A host, with an optional port or a bracketed IPv6 literal. Anything else is refused
# rather than trimmed: this value is interpolated into a discovery document and into a
# `WWW-Authenticate` header, and a header value is exactly where a quote or a newline
# from an attacker-supplied Host would do damage.
_PUBLIC_HOST = re.compile(r"^(?:[A-Za-z0-9._~-]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?$")


def public_base_url(headers: Any) -> str | None:
    """The origin the client actually reached this server on, or ``None`` if unusable.

    OAuth discovery documents state absolute URLs, so the server has to know its own
    public origin -- which, behind a platform's TLS terminator, is not the address it
    bound. ``X-Forwarded-Proto``/``X-Forwarded-Host`` are what that hop leaves behind and
    are therefore preferred; ``Host`` answers for a direct connection. A proxy chain
    leaves a comma-separated list, of which only the first entry is the client's own.

    This process never terminates TLS, so an unforwarded request is plain ``http`` by
    construction rather than by assumption.

    **Only below a release.** A deployment that states a release identity states its own
    domain with it, and ``CoachGatewayHandler._public_base_url`` uses that instead --
    see there for why a header is the wrong thing for a release to derive this from.
    """
    forwarded_host = str(headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
    host = forwarded_host or str(headers.get("Host") or "").strip()
    if not _PUBLIC_HOST.fullmatch(host):
        return None
    scheme = str(headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return f"{scheme if scheme in {'http', 'https'} else 'http'}://{host}"


def _origin(raw: Any) -> str | None:
    """One web origin reduced to the triple that defines it, or ``None`` if it is not one.

    RFC 6454: an origin is a scheme, a host and a port, and nothing else -- so a value
    carrying a path, a query, a fragment or userinfo is not an origin and is not read as
    a nearly-correct one.

    The reduction itself is ``security_log.normalized_authority``, shared with the callback
    side rather than written twice: an operator configuring ``https://x`` and a client
    registering ``https://x:443`` have to land on the same string, or a list means one
    thing on one side of the process and another on the other.

    ``https://claude.ai.evil.example`` and ``https://claude.ai:8443`` are each a different
    origin from ``https://claude.ai``, which a prefix or suffix test would not have said.
    """
    value = str(raw or "").strip()
    if not value:
        return None
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return None
    if parts.scheme.lower() not in {"http", "https"}:
        return None
    if parts.path or parts.query or parts.fragment or parts.username or parts.password:
        return None
    return security_log.normalized_authority(parts.scheme.lower(), parts.netloc)


# Default helpers retain the full-product scope contract; deployed routes pass their
# selected profile's scopes explicitly.
INTERVALS_OAUTH_SCOPES = product_profiles.get_profile("hybrid").oauth_scopes()


def protected_resource_metadata(
    base_url: str, *, scopes: tuple[str, ...] = INTERVALS_OAUTH_SCOPES
) -> dict[str, Any]:
    """RFC 9728: which authorization server guards this MCP endpoint.

    One document, naming this same gateway as its own authorization server -- which it
    now is in full: it holds the authorization state, verifies the PKCE challenge, and
    issues the token ``/mcp`` accepts. Intervals is where the athlete consents, not what
    the client authenticates to.

    ``scopes_supported`` names the same deployment permissions as the authorization
    server. RFC 9728 recommends it, and a client that reads only this document
    -- which is the one the ``401`` challenge names -- would otherwise have to fetch the
    other one before it could tell the athlete what it is about to ask Intervals for.

    ``resource_name`` and ``resource_documentation`` are RFC 9728's human-readable pair:
    the first document a client reads before any token exists is also where a person
    holding only this address learns what it is and where setup starts.
    """
    return {
        "resource": f"{base_url}{MCP_PATH}",
        "resource_name": mcp_transport.SERVER_TITLE,
        "resource_documentation": SETUP_GUIDE_URL,
        "authorization_servers": [base_url],
        "bearer_methods_supported": ["header"],
        "scopes_supported": list(scopes),
    }


def authorization_server_metadata(
    base_url: str, *, scopes: tuple[str, ...] = INTERVALS_OAUTH_SCOPES
) -> dict[str, Any]:
    """RFC 8414 for this gateway's own authorization server.

    The endpoints named here are this gateway's: ``/oauth/authorize`` starts a flow it
    runs on the athlete's behalf against Intervals, and ``/oauth/token`` issues a token
    of this gateway's own. ``token_endpoint_auth_method: none`` follows from the client
    being public -- it has no secret to present, and the Intervals secret stays in this
    process.

    ``code_challenge_methods_supported`` is now a statement of fact rather than of
    intent: the challenge is held in this gateway's own authorization state and the
    verifier is checked at the token endpoint (see ``CoachGateway.issue_access_token``).
    Intervals still implements no PKCE, and no longer needs to -- the leg it runs is a
    server-to-server exchange with a secret the client never sees.

    ``service_documentation`` is RFC 8414's pointer to human-readable documentation:
    the same setup guide the protected-resource document names.
    """
    return {
        "issuer": base_url,
        "service_documentation": SETUP_GUIDE_URL,
        "authorization_endpoint": f"{base_url}{AUTHORIZATION_PATH}",
        "token_endpoint": f"{base_url}{ACCESS_TOKEN_PATH}",
        "registration_endpoint": f"{base_url}{REGISTRATION_PATH}",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "scopes_supported": list(scopes),
    }


class CoachGatewayHandler(BaseHTTPRequestHandler):
    """One request at a time, with the body read only after the caller is known."""

    server_version = "garmin-coach-loop-gateway"
    sys_version = ""
    # ``StreamRequestHandler.setup`` puts this on the client socket before the request
    # line is read, and ``handle_one_request`` closes a connection that times out there.
    timeout = CLIENT_IDLE_TIMEOUT_SECONDS

    def handle_one_request(self) -> None:
        """The stdlib's, with the request line and headers read under one deadline.

        The stdlib reads the head with ``rfile.readline`` alone (``parse_headers`` too), so
        a ``DeadlineReader`` stands in for ``rfile`` until ``parse_request`` returns and the
        body is this class's to read. A missed deadline is the ``TimeoutError`` the stdlib
        already answers by closing the connection.
        """
        self._raw_rfile = self.rfile
        self.rfile = DeadlineReader(
            self._raw_rfile,
            self.connection,
            deadline=time.monotonic() + REQUEST_HEAD_DEADLINE_SECONDS,
            idle=self.timeout,
        )
        try:
            super().handle_one_request()
        finally:
            self.rfile = self._raw_rfile

    def parse_request(self) -> bool:
        try:
            return super().parse_request()
        finally:
            self.rfile = getattr(self, "_raw_rfile", self.rfile)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler naming
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_HEAD(self) -> None:  # noqa: N802
        self._dispatch("HEAD")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._dispatch("OPTIONS")

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - base signature
        """Drop the default access log.

        It prints the raw request line, which is one query string away from writing a
        credential into a log file. ``_dispatch`` logs only method, path, status and the
        broad authenticated/anonymous class -- never a stable owner identifier. This
        design also never puts a token in a URL, which keeps that line safe to write.
        """

    def _dispatch(self, method: str) -> None:
        # One provider-quota scope per HTTP request, opened out here so the access-log
        # line at the end of ``_serve`` can read what the request spent (issue #260).
        # A context variable, not handler state: the server is threading.
        with provider_quota_scope():
            self._serve(method)

    def _serve(self, method: str) -> None:
        started = time.monotonic()
        owner_id: str | None = None
        owner_handle: str | None = None
        client_origin: str | None = None
        browser: BrowserResponse | None = None
        text_body: str | None = None
        payload: dict[str, Any] | None = None
        # The MCP route alone answers in bytes the transport layer already framed: its
        # content type is the protocol's to choose, and on the 2026-07-28 era the body is
        # not always this gateway's own JSON object shape.
        mcp_headers: list[tuple[str, str]] | None = None
        mcp_body: bytes | None = None
        mcp_refusal: str | None = None
        refusal_headers: dict[str, str] = {}
        path = urllib.parse.urlsplit(self.path).path
        try:
            gateway: CoachGateway = self.server.gateway  # type: ignore[attr-defined]
            route = ROUTES.get(path)
            if route is None and gateway.config.watch_pairing:
                if gateway.config.watch_display_pairing or path in (WATCH_PAIRING_REDEEM_PATH, LIVE_RUN_PATH):
                    route = WATCH_ROUTES.get(path)
            if route is None:
                raise GatewayError(HTTPStatus.NOT_FOUND, "not_found")
            allowed_method, kind = route
            if method != allowed_method:
                # The status stays 405 -- an MCP client opening a stream reads only that
                # -- but a GET on `/mcp` is also what somebody pasting the address into a
                # browser or a fetch tool sends, so its body says where setup starts.
                raise GatewayError(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    "method_not_allowed",
                    extra=_SETUP_POINTER if kind == "mcp" and method == "GET" else None,
                )
            if path in WATCH_ROUTES:
                gateway.limit_watch_route(kind, self._client_address())
            if kind == "watch_pairing_start":
                payload = gateway.start_watch_pairing(self._json_body(max_bytes=1024))
                status = HTTPStatus.OK
            elif kind == "watch_pairing_poll":
                payload = gateway.poll_watch_pairing(self._json_body(max_bytes=1024))
                status = HTTPStatus.OK
            elif kind == "watch_pairing_redeem":
                payload = gateway.redeem_phone_pairing(self._json_body(max_bytes=1024))
                status = HTTPStatus.OK
            elif kind == "live_run_samples":
                owner_id = gateway.live_run_writer(_bearer_token(self.headers.get("Authorization")))
                # The same keyed handle an MCP line carries, so one account's uploads and
                # its conversation read as one account, and neither names the owner id.
                owner_handle = gateway.owner_log_handle(owner_id)
                sample = self._json_body(max_bytes=1024)
                try:
                    payload = gateway.live_runs.ingest(
                        owner_id, sample, lambda: gateway.planned_steps_today(owner_id)
                    )
                except ValueError:
                    raise _invalid("invalid live run sample") from None
                status = HTTPStatus.OK
            elif kind == "service_index":
                payload = service_index(self._public_base_url())
                status = HTTPStatus.OK
            elif kind in {"health", "readiness"}:
                payload = gateway.health()
                status = (
                    HTTPStatus.OK
                    if kind == "health" or payload["status"] == "ok"
                    else HTTPStatus.SERVICE_UNAVAILABLE
                )
            elif kind == "gateway_authorize":
                browser = gateway.start_authorization(
                    self._query(), base_url=self._require_public_base_url()
                )
                status = browser.status
            elif kind == "gateway_callback":
                browser = gateway.complete_authorization(
                    self._query(),
                    base_url=self._require_public_base_url(),
                )
                status = browser.status
            elif kind == "gateway_token":
                payload = gateway.issue_access_token(
                    self._form_body(), base_url=self._require_public_base_url()
                )
                status = HTTPStatus.OK
            elif kind == "client_registration":
                payload = gateway.register_client(
                    self._json_body(max_bytes=MAX_REGISTRATION_BYTES)
                )
                status = HTTPStatus.CREATED
            elif kind in {"protected_resource_metadata", "authorization_server_metadata"}:
                base_url = self._require_public_base_url()
                payload = (
                    protected_resource_metadata(base_url, scopes=gateway.config.intervals_oauth_scopes)
                    if kind == "protected_resource_metadata"
                    else authorization_server_metadata(base_url, scopes=gateway.config.intervals_oauth_scopes)
                )
                status = HTTPStatus.OK
            elif kind == "openai_apps_challenge":
                # The directory requires the token and nothing else -- not JSON, not a
                # list -- so this is the one route that answers in plain text. A
                # deployment with no verification in flight is indistinguishable from one
                # that never had this path.
                challenge = gateway.config.openai_apps_challenge
                if not challenge:
                    raise GatewayError(HTTPStatus.NOT_FOUND, "not_found")
                text_body = challenge
                status = HTTPStatus.OK
            elif kind == "mcp":
                # Origin before identity: whether a browser may talk to this endpoint at
                # all is a DNS-rebinding question about the page, not about the caller,
                # and it is answerable from the header alone.
                self._require_allowed_origin(gateway)
                # Identity next, and before the JSON-RPC message is parsed: no tool name
                # is even read until the token names an owner. The bearer is this
                # gateway's own token, and the provider credential comes back out of it
                # for the routes that need one.
                owner_id, provider_token, client_origin = gateway.resolve_mcp_owner(
                    _bearer_token(self.headers.get("Authorization")),
                    base_url=self._public_base_url(),
                )
                # Derived here rather than at the access line below, where `gateway` is
                # only bound inside the `try` and a failure before it would make the name
                # unbound. It is the same keyed handle the athlete's own export calls
                # `owner_reference`, truncated: an operator reading a log line and an
                # athlete quoting their reference in a support mail land on one account,
                # and neither of them is holding the owner id.
                owner_handle = gateway.owner_log_handle(owner_id)
                # Protocol revision last of the three, which is the whole point of it
                # sitting here rather than above the line: a caller with no usable token
                # gets the `401` carrying `WWW-Authenticate`, and that header is the only
                # thing that tells a client where to authenticate. Refusing it earlier on
                # a revision disagreement answered `400` with no challenge in it, so a
                # client that leads with its own preferred revision could not discover
                # the authorization server at all -- to that client the service is not
                # protected, it is down. Which revision this connection speaks is a
                # conversation worth having only with a caller this server would serve.
                #
                # **This is a deliberate exception, not an oversight.** The transport
                # specification says a server receiving an unsupported
                # `MCP-Protocol-Version` MUST answer `400`; the authorization
                # specification says a request without a valid token MUST be answered
                # `401`. A request carrying neither a token nor a revision this server
                # speaks cannot satisfy both, in either order. The `401` is chosen
                # because it is the one that leaves the caller somewhere to go: it names
                # the authorization server, and the revision refusal is still waiting on
                # the next attempt. The `400` is unreachable only for a caller this
                # server would have refused anyway.
                self._require_supported_protocol_version()
                # From here the protocol is the SDK's: which era this request belongs
                # to, what `initialize` or `server/discover` answers, how a JSON-RPC
                # fault maps to a status. What this line hands over is one
                # already-authenticated caller, bound to one owner, and the raw request
                # -- header lines rather than a folded mapping, because a routing header
                # sent twice is a refusal the modern era owns and folding hides it.
                mcp_request = self._read_body("application/json")
                status, mcp_headers, mcp_body = self.server.mcp_runtime.dispatch(
                    method=method,
                    path=path,
                    headers=[(name, value) for name, value in self.headers.items()],
                    body=mcp_request,
                    call_tool=self._mcp_tool_call(
                        gateway, owner_id, provider_token, client_origin
                    ),
                    quota=current_provider_quota(),
                )
                if int(status) == HTTPStatus.BAD_REQUEST:
                    mcp_refusal = mcp_refusal_shape(mcp_request)
            else:
                # `ROUTES` and this chain are one table written in two halves, and
                # nothing outside this module writes either. A kind with no branch is
                # therefore a programming error, not a request the caller can fix, so it
                # is raised rather than answered: the handler below turns it into a `500`
                # and a logged traceback, which is where a missing branch belongs.
                raise GatewayInternalError("no dispatch branch for route kind %r" % kind)
        except GatewayError as exc:
            status, payload = exc.status, exc.payload()
            refusal_headers = exc.headers
        except Exception:  # pragma: no cover - defensive; never leaks the cause
            LOGGER.exception("unhandled gateway failure on %s %s", method, path)
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            payload = {"status": "blocked", "error": "internal_error"}
        if mcp_body is not None and mcp_headers is not None:
            # No `_challenge` here: this response carries a token that was already
            # accepted, so there is no authentication for a challenge to start.
            self._send_raw(int(status), mcp_headers, mcp_body)
        elif browser is not None:
            # Set only by a browser-facing route that returned; a refusal raised out of
            # one leaves it `None` and is answered as JSON below. A route that ends in a
            # page rather than a redirect still sets no `payload`, so the access line
            # records no error code -- there is none the caller was not already shown.
            self._send_browser_response(int(status), browser)
        elif text_body is not None:
            self._send_text(int(status), text_body)
        else:
            self._send_json(
                int(status), payload, headers={**self._challenge(path, int(status)), **refusal_headers}
            )
        # Replayed from the answer already on the wire, not re-derived: a refusal's
        # `payload` carries the exact machine-readable code this response's body just
        # sent the caller, under "error" for every shape this module raises (RFC 6749's
        # own body, this gateway's `{"status": "blocked", "error": ...}`, and the bare
        # `internal_error` fallback alike). Naming it here is not a second judgment about
        # what the caller did wrong, and adds nothing the caller was not already told --
        # not a parameter, not a client, not a value carried in the request. Absent on
        # every success, on a redirect or a plain-text body (neither sets `payload` at
        # all), and on the one shape that is not this module's own: an MCP JSON-RPC fault
        # nests its code under "error" as an object rather than a bare string, and is left
        # alone rather than stringified into the line.
        # Which protocol era served this request, for the operator line. One endpoint
        # answers two of them now, and until this field existed the line could not say
        # which -- so a 2026 client silently falling back to 2025 looked, in the log,
        # exactly like a 2026 client that worked. That is the failure this whole
        # migration was about, and it was the one thing production could not observe.
        #
        # Only a value this server actually serves is printed, never the raw header
        # (issue #369): an unserved one is already a classified security event, and a
        # request that carries none is `2025-03-26` by the specification's own default.
        # So the field is a closed set, and a caller cannot write into this line.
        era = (self.headers.get("MCP-Protocol-Version") or "").strip()
        protocol = ""
        if path == MCP_PATH:
            if era in mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS:
                protocol = f" protocol={era}"
            elif not era:
                protocol = " protocol=absent"

        error_code: str | None = None
        if int(status) >= 400 and isinstance(payload, dict):
            candidate = payload.get("error")
            if isinstance(candidate, str) and candidate:
                error_code = candidate
        # Which tool this request called, how it ended, and what it spent against the
        # shared Intervals pool. The first two are printed whenever a tool was named,
        # not only when the call reached the provider: a tool call this gateway refused
        # spends nothing there and is an HTTP 200 carrying a JSON-RPC `isError` result,
        # so before this the line could not say whether a tool call had arrived at all,
        # let alone whether it was refused -- which is the question issue #417 had to be
        # answered by hand. The vocabulary is this gateway's own: a result status
        # ("passed", "partial", "no_plan_state") or `blocked:` and one closed-set error
        # code. Never a
        # `detail` sentence, never an owner, a token, or any athlete value -- and the
        # quota figures stay application-level, as issue #260 left them.
        quota = current_provider_quota()
        request_spend = ""
        if quota is not None:
            if quota.tool:
                request_spend += f" tool={quota.tool}"
            if quota.outcome:
                request_spend += f" outcome={quota.outcome}"
            if quota.calls:
                request_spend += f" intervals_calls={quota.calls}"
                if quota.rate_remaining is not None:
                    request_spend += f" intervals_remaining={quota.rate_remaining}"
                if quota.rate_limit is not None:
                    request_spend += f" intervals_limit={quota.rate_limit}"
        # The same facts, kept past the platform's log retention on a product that keeps
        # them (issue #556). After the response and before the access line, so a reader
        # that has seen the line can rely on the row; a failed write is logged and the
        # request is unaffected. Issue #408's boundary holds: no tool writes this, the
        # registry and the owner store are untouched, and the Plugin product keeps none.
        events = getattr(getattr(self.server, "gateway", None), "request_events", None)
        if events is not None and owner_handle and quota is not None and quota.tool:
            events.record(
                at=dt.datetime.now(dt.timezone.utc),
                account=owner_handle,
                tool=quota.tool,
                outcome=quota.outcome,
                field=quota.field,
                client=request_events.client_class(client_origin),
                protocol=protocol.strip().removeprefix("protocol=") or None,
                intervals_calls=quota.calls or None,
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        # Which account, so a refusal can be read as one athlete's run of them rather
        # than a daily total (issue #408 removed the counters that used to answer this,
        # and a counter was dropped because it *wrote* -- this line does not). A keyed
        # handle, never the owner id: see `owner_log_handle`.
        LOGGER.info(
            "%s %s -> %s access=%s%s%s%s%s%s",
            method,
            path,
            int(status),
            # The same predicate `owner_log_handle` uses, so the two fields cannot
            # disagree: an empty owner id would otherwise read `authenticated` with no
            # handle beside it, which is the one combination the line must never print.
            "authenticated" if owner_id else "anonymous",
            f" owner={owner_handle}" if owner_handle else "",
            protocol,
            f" error={error_code}" if error_code else "",
            f" refused={mcp_refusal}" if mcp_refusal else "",
            request_spend,
        )

    def _client_address(self) -> str:
        """The caller's address, which the watch routes count requests by.

        Railway's edge sets ``X-Real-IP`` to the client's remote address on every request
        (its networking Specs & Limits); that it replaces a copy the caller sent is a
        forum answer, not documentation, which is why code requests also have a ceiling
        for everyone together. Without that edge -- a local run -- the socket peer is the
        caller. A value that is not one IP address is not used, and an IPv6 address counts
        as its /64, the block one subscriber is usually given, so stepping through one's
        own addresses is not a new count each time.
        """
        candidate = str(self.headers.get("X-Real-IP") or "").strip()
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            address = ipaddress.ip_address(str(self.client_address[0]))
        if isinstance(address, ipaddress.IPv6Address):
            if address.ipv4_mapped is not None:
                return str(address.ipv4_mapped)
            return str(ipaddress.ip_network(f"{address}/64", strict=False))
        return str(address)

    def _query(self) -> dict[str, str]:
        """This request's query parameters, one value each or a refusal.

        A repeated security-critical parameter is an ambiguous request and is refused;
        see ``_single_valued`` for why neither the first nor the last of two is a correct
        reading. Anything this gateway does not act on may repeat and is flattened.
        """
        return _single_valued(
            urllib.parse.parse_qs(
                urllib.parse.urlsplit(self.path).query, keep_blank_values=True
            )
        )

    def _require_allowed_origin(self, gateway: CoachGateway) -> None:
        """Refuse a browser calling ``/mcp`` from an origin this server does not answer to.

        MCP requires this because of DNS rebinding: a page on any domain can be made to
        resolve to a loopback address and then talk to whatever is listening there, and
        the athlete's own gateway is exactly what would be listening. The ``Origin``
        header is the browser's unforgeable statement of which page that is.

        An absent header is allowed, and has to be: a server-side MCP client -- which is
        every non-browser client, including the ones this product is actually reached
        from -- sends none, and refusing them would be refusing the normal case to defend
        against the rare one. A header that is *present* is a browser, and only two
        answers are trusted: this request's own origin, and the connector hosts named in
        ``MCP_ALLOWED_ORIGINS`` or by the operator. Anything else, including a value that
        is not a well-formed origin at all, is a ``403``.
        """
        raw = self.headers.get("Origin")
        if raw is None:
            return
        allowed = {*MCP_ALLOWED_ORIGINS, *gateway.config.allowed_mcp_origins}
        own = _origin(self._public_base_url())
        if own is not None:
            allowed.add(own)
        if _origin(raw) not in allowed:
            raise GatewayError(HTTPStatus.FORBIDDEN, "forbidden_origin")

    def _require_supported_protocol_version(self) -> None:
        """Refuse a header naming a protocol revision this server does not implement.

        Separate from the handshake the SDK runs inside ``initialize``, and both are
        required: the handshake settles which revision the connection uses, the header
        states it on every subsequent request so a stateless server does not have to
        remember. An absent header is accepted -- 2025-06-18 says it means 2025-03-26 --
        and a value outside ``mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS`` is a ``400``,
        which the transport specification requires in those words rather than leaves to
        judgement.

        That tuple is the SDK's own registry of every revision it serves, across both
        eras, rather than a list maintained here. A revision this server does speak is
        therefore never refused at this line: the 2026-07-28 refusals that sent Claude
        Code back down to 2025 were this check reading a hand-maintained tuple that could
        not keep up with the protocol. What remains here is the refusal for a value that
        is genuinely unserved, and the security event that records it.

        The refusal names what this server does speak. A ``400`` that only says "not
        that one" leaves a client with nothing to retry with, and the revisions are
        already public in every ``initialize`` answer, so withholding them here buys
        nothing. This is also why the check runs after identity: see the call site.
        """
        raw = self.headers.get("MCP-Protocol-Version")
        if raw is None:
            return
        if raw.strip() not in mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS:
            # Issue #369: name the refused revision without retaining a raw header.
            # get_all is diagnostic only; get/strip above remains the acceptance rule,
            # including its existing behaviour when the header occurs more than once.
            gateway: CoachGateway = self.server.gateway  # type: ignore[attr-defined]
            security_log.emit(
                security_log.MCP_PROTOCOL,
                security_log.REFUSED,
                key=gateway.config.token_hmac_key,
                reason=security_log.UNSUPPORTED_PROTOCOL_VERSION,
                protocol_versions=self.headers.get_all("MCP-Protocol-Version"),
            )
            raise GatewayError(
                HTTPStatus.BAD_REQUEST,
                "unsupported_protocol_version",
                extra={"supported": list(mcp_sdk_transport.HTTP_PROTOCOL_VERSIONS)},
            )

    def _public_base_url(self) -> str | None:
        """The origin this deployment answers on: pinned in a release, observed below one.

        A release already states its domain. ``gateway_domain`` is bound into
        ``release_id``, so a container cannot serve a release while claiming a domain
        that release was not built for, and ``/readyz`` refuses the deployment when the
        two disagree -- which is what makes this configuration rather than a second
        source of truth for the same fact.

        Deriving it from ``X-Forwarded-Host`` instead made three security-relevant values
        depend on a header the *client* sends: the origin in the discovery documents, the
        origin in the ``WWW-Authenticate`` challenge, and the audience an access token is
        checked against. That is correct only for as long as the platform in front
        overwrites a spoofed value, which is undocumented behaviour to rest a boundary on
        (issue #288 item 1).

        Below a release -- a local run, a test, an operator's own checkout -- no domain
        has been stated, and the header is the only thing that knows which loopback port
        this process was reached on. Health and readiness consult neither.
        """
        gateway: CoachGateway = self.server.gateway  # type: ignore[attr-defined]
        identity = gateway.config.release_identity
        if identity is not None:
            return identity["gateway_domain"]
        return public_base_url(self.headers)

    def _require_public_base_url(self) -> str:
        """This deployment's origin, or a refusal -- never a guessed domain.

        A discovery document that named the wrong origin would send the client to
        authorize somewhere else, so a request that arrives below a release with a Host
        that is missing or unusable is answered as the malformed request it is. A release
        always has an answer and never reaches the refusal.
        """
        base_url = self._public_base_url()
        if base_url is None:
            raise _invalid("Host header is missing or unusable")
        return base_url

    def _mcp_tool_call(
        self,
        gateway: CoachGateway,
        owner_id: str,
        token: str,
        client_origin: str | None = None,
    ) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
        """Bind one authenticated caller to ``CoachGateway.route``.

        This is the whole join between the transport and the coaching acts: MCP adds a
        way in, not a second route table. It stays a join rather than becoming the
        dispatch itself because `route` is what a future entry would bind to in the same
        way -- AGENTS.md invariant 10 -- and because keeping them apart is what lets
        `route_kinds` and the tool catalogue be held against each other.
        """

        def call(kind: str, arguments: dict[str, Any]) -> dict[str, Any]:
            try:
                answered = gateway.route(
                    kind, owner_id, token, arguments, client_origin=client_origin
                )
            except GatewayError as exc:
                # How this call ended, for the access line, in the gateway's own closed
                # vocabulary: the error code the client is about to be answered with,
                # never `detail`, which is product text about one athlete's state. A
                # refused tool call is an HTTP 200 carrying `isError`, so without this
                # the line for a refusal and the line for a success are the same line.
                note_tool_outcome(f"blocked:{exc.code}")
                # Which field, for the operator's 90-day record only (issue #556): a path
                # of identifiers and indices lifted out of a request or plan validation
                # refusal, never its sentence, and nothing for any other code.
                validation = exc.extra.get("validation")
                note_tool_refusal_field(
                    request_events.refused_field(
                        exc.code,
                        exc.detail,
                        validation.get("errors") if isinstance(validation, dict) else None,
                    )
                )
                if exc.upstream_unauthorized:
                    # The provider refused this athlete's credential, so there is nothing
                    # the model can do with a tool result: the client has to authorize
                    # again, and it starts that on a transport-level 401 with the
                    # challenge below. This is what makes a revoked or expired connection
                    # heal itself instead of reading as a broken server. `route`
                    # still reports the same failure as `provider_error`; only this
                    # binding restates it as a challenge.
                    raise GatewayError(HTTPStatus.UNAUTHORIZED, "unauthorized") from exc
                raise mcp_transport.ToolCallBlocked(exc.payload()) from exc
            # The same field the answered body carries: "passed"; "partial" when a
            # delivery converged only part-way; "no_plan_state" when the account holds
            # no plan yet.
            status = answered.get("status")
            if isinstance(status, str) and status:
                note_tool_outcome(status)
            return answered

        return call

    def _challenge(self, path: str, status: int) -> dict[str, str]:
        """Point an unauthenticated MCP client at the metadata that starts OAuth.

        RFC 9728's challenge, and only on ``/mcp``: that is the protected resource an MCP
        client discovers an authorization server for, and no other route here is one.

        **It names the path-aware spelling**, which is the one RFC 9728 derives for a
        resource whose identifier has a path -- and this one's is ``/mcp``. Both
        spellings are served here, with the same document, so a client that simply
        fetches whatever this header names cannot tell the difference. The one that can
        is a client checking that the document it was sent to is the document for *this*
        resource rather than for the host, and pointing it at the root spelling made this
        server look, to that client, like one describing something else.

        No ``error`` code accompanies it, which is deliberate rather than an omission:
        RFC 6750 reserves that for a request that *presented* a token and had it
        rejected, and says a request carrying no authentication at all should be told
        only that authentication is needed. Saying `invalid_token` to a client that sent
        no token would name a failure that did not happen.
        """
        if path != MCP_PATH or status != HTTPStatus.UNAUTHORIZED:
            return {}
        base_url = self._public_base_url()
        if base_url is None:
            return {}
        metadata = f"{base_url}{PROTECTED_RESOURCE_METADATA_PATH}{_METADATA_PATH_SUFFIX}"
        return {"WWW-Authenticate": f'Bearer resource_metadata="{metadata}"'}

    def _read_body(self, expected_type: str, *, max_bytes: int = MAX_REQUEST_BYTES) -> bytes:
        """``max_bytes`` narrows the shared cap for one route; it never widens it.

        A route that knows its own body cannot be large says so here, so the refusal
        costs a header check instead of a full parse of something it was always going
        to reject.

        A body that does not arrive within ``REQUEST_BODY_DEADLINE_SECONDS`` is a ``408``
        and the connection is closed: what is left of it on the socket cannot be found
        again, and waiting for it is the thread this bound exists to release.
        """
        try:
            return self._read_body_within_deadline(expected_type, max_bytes)
        except TimeoutError:
            self._body_read = True
            self.close_connection = True
            raise GatewayError(HTTPStatus.REQUEST_TIMEOUT, "request_timeout") from None
        finally:
            self._restore_idle_timeout()

    def _body_stream(self) -> DeadlineReader:
        """The one reader for this request's body; its deadline starts at the first read."""
        stream = getattr(self, "_body_reader", None)
        if stream is None:
            stream = DeadlineReader(
                self.rfile,
                self.connection,
                deadline=time.monotonic() + REQUEST_BODY_DEADLINE_SECONDS,
                idle=self.timeout,
            )
            self._body_reader = stream
        return stream

    def _restore_idle_timeout(self) -> None:
        """Put the idle timeout back, so the response is not written against a spent deadline."""
        try:
            self.connection.settimeout(self.timeout)
        except OSError:
            pass

    def _read_body_within_deadline(self, expected_type: str, max_bytes: int) -> bytes:
        if self._body_is_chunked():
            self._body_read = True
            limit = min(max_bytes, MAX_REQUEST_BYTES)
            data = read_chunked_body(self._body_stream(), limit=limit, drain_limit=MAX_DRAIN_BYTES)
            if not data:
                return b""
            media_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if media_type != expected_type:
                raise GatewayError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported_media_type")
            return data
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length)
        except ValueError as exc:
            raise _invalid("Content-Length must be an integer") from exc
        if length < 0:
            raise _invalid("Content-Length must not be negative")
        if length > min(max_bytes, MAX_REQUEST_BYTES):
            raise GatewayError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "payload_too_large")
        if length == 0:
            return b""
        media_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if media_type != expected_type:
            raise GatewayError(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported_media_type")
        self._body_read = True
        data = self._body_stream().read(length)
        if len(data) != length:
            raise _invalid("request body was truncated")
        return data

    def _json_body(self, *, max_bytes: int = MAX_REQUEST_BYTES) -> dict[str, Any]:
        raw = self._read_body("application/json", max_bytes=max_bytes)
        if not raw:
            return {}
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _invalid("request body must be UTF-8 JSON") from exc
        if not isinstance(value, dict):
            raise _invalid("request body must be a JSON object")
        return value

    def _form_body(self, *, max_bytes: int = MAX_REQUEST_BYTES) -> dict[str, str]:
        raw = self._read_body("application/x-www-form-urlencoded", max_bytes=max_bytes)
        try:
            parsed = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
        except UnicodeDecodeError as exc:
            raise GatewayError(HTTPStatus.BAD_REQUEST, "invalid_request", oauth=True) from exc
        return _single_valued(parsed)

    def _body_is_chunked(self) -> bool:
        """Whether the body is framed by chunks rather than ``Content-Length``.

        RFC 9112 section 6.3: a request naming a transfer coding this server does not
        decode, or one where ``chunked`` is not the last coding, has no length anyone can
        agree on, and neither does one carrying both framings -- the shape request
        smuggling is built from. All of them are refused rather than read one way here and
        another way at the edge.
        """
        codings = [
            coding.strip().lower()
            for value in self.headers.get_all("Transfer-Encoding") or ()
            for coding in value.split(",")
            if coding.strip()
        ]
        if not codings:
            return False
        if self.headers.get("Content-Length") is not None:
            raise _invalid("a request must not carry both Content-Length and Transfer-Encoding")
        if codings != ["chunked"]:
            raise _invalid("chunked is the only transfer coding this server accepts")
        return True

    def _drain(self) -> None:
        """Consume an unread body so the client can read the response instead of a reset.

        Under the same deadline as a body that is read: a body that does not arrive in
        time is abandoned and the connection closed, rather than waited for on the way to
        answering.
        """
        if getattr(self, "_body_read", False):
            return
        self._body_read = True
        try:
            self._drain_within_deadline()
        except (GatewayError, OSError):
            # ``TimeoutError`` is an ``OSError``: either way the rest of the body is lost.
            self.close_connection = True
        finally:
            self._restore_idle_timeout()

    def _drain_within_deadline(self) -> None:
        try:
            chunked = self._body_is_chunked()
        except GatewayError:
            return
        if chunked:
            read_chunked_body(self._body_stream(), limit=0, drain_limit=MAX_DRAIN_BYTES)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return
        remaining = min(max(length, 0), MAX_DRAIN_BYTES)
        stream = self._body_stream()
        while remaining > 0:
            chunk = stream.read(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)

    def _send_browser_response(self, status: int, response: BrowserResponse) -> None:
        """Return the OAuth redirect without browser state."""
        self._drain()
        self.send_response(status)
        self.send_header("Location", response.location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any] | None,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        """``payload`` is ``None`` only for an accepted MCP notification, which has no body."""
        self._drain()
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        if payload is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _send_raw(self, status: int, headers: list[tuple[str, str]], body: bytes) -> None:
        """A response another layer already framed, forwarded without reshaping it.

        The only caller is ``/mcp``. The MCP transport owns that body's content type --
        which differs by protocol era and by whether the answer is a JSON-RPC result or a
        notification acknowledgement with no body at all -- so the type is taken from what
        it sent rather than asserted here. This gateway's own two response headers are
        still added: neither is the transport's to decide, and an MCP result is exactly as
        uncacheable and as un-sniffable as every other answer this server gives.
        """
        self._drain()
        self.send_response(status)
        for name, value in headers:
            # `Content-Length` is recomputed below from the bytes actually being written;
            # taking the transport's copy as well would send the header twice.
            if name.lower() == "content-length":
                continue
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def _send_text(self, status: int, body: str) -> None:
        """One exact string, with nothing wrapped around it.

        The only caller is the domain-verification challenge, which is checked byte for
        byte by a directory that rejects a JSON object or a second token in the same
        response.
        """
        self._drain()
        encoded = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if encoded and self.command != "HEAD":
            self.wfile.write(encoded)


class CoachGatewayServer(ThreadingHTTPServer):
    # False, unlike ``ThreadingHTTPServer``'s own default: graceful shutdown means a
    # request that is already running gets to finish and send its response, not get cut
    # off the instant the accept loop stops. ``False`` makes ``ThreadingMixIn``'s own
    # ``server_close()`` join every request thread it started before returning (see
    # ``run_gateway``). A thread waiting on its client is bounded per phase: the head by
    # ``REQUEST_HEAD_DEADLINE_SECONDS``, the body by ``REQUEST_BODY_DEADLINE_SECONDS``, each
    # response write by ``CLIENT_IDLE_TIMEOUT_SECONDS``. Each is inside the platform's drain
    # window, but a client slow in every phase in turn can still outlast it, and a tool
    # call takes as long as the provider does (``SdkTransport.dispatch`` deliberately sets
    # no ceiling of its own; each Intervals call has ``source_intervals``'s timeout). For
    # those the host platform's kill timeout remains the hard backstop.
    daemon_threads = False

    def __init__(self, address: tuple[str, int], handler_class: type, *, gateway: CoachGateway):
        self.gateway = gateway
        # The MCP protocol layer is asyncio and this server is threads, so the SDK's
        # session manager runs on a loop of its own for the life of this server. Started
        # before the socket is bound: an MCP layer that cannot come up is a broken
        # deployment, and it should be a refused boot beside the state-root and identity
        # checks rather than a 500 on whichever athlete's request arrives first.
        self.mcp_runtime = mcp_sdk_transport.SdkTransport(gateway.config.served_version, gateway.surface)
        self.mcp_runtime.start()
        try:
            super().__init__(address, handler_class)
        except BaseException:
            # A port already in use must not leave a loop thread behind; this object is
            # never returned to the caller, so nothing else can stop it.
            self.mcp_runtime.stop()
            raise

    def server_close(self) -> None:
        """Drain first, then close the loop -- never the other way around.

        ``ThreadingHTTPServer.server_close`` joins every request thread this server
        started (``daemon_threads = False`` above). Only once that returns is it certain
        that no thread is still waiting on a dispatch into the loop, which is what lets
        ``SdkTransport.dispatch`` wait without a timeout of its own.
        """
        super().server_close()
        self.mcp_runtime.stop()


def _probe_state_root_writable(state_root: Path) -> None:
    """Prove the state root actually accepts writes, not merely that it can be created.

    ``mkdir(exist_ok=True)`` (see ``run_preflight``) already succeeds against a directory
    that exists but refuses writes -- a bind mount still read-only, a volume attached
    before its permissions were fixed. Creating and removing one throwaway file is the
    cheapest real proof, and running it once at startup means a bad mount is a refused
    boot rather than a 500 on whichever athlete's request first tries to write.
    """
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=".preflight-", dir=state_root)
    except OSError as exc:
        # `strerror`, not `str(exc)`: the latter interpolates the full path, and this
        # function's only caller is the same startup path that never echoes a configured
        # value back (see `load_config`'s own docstring).
        raise GatewayConfigError(
            f"gateway state root is not writable: {exc.strerror or exc}"
        ) from exc
    try:
        os.close(descriptor)
    finally:
        Path(temporary_name).unlink(missing_ok=True)


def _reap_stale_owner_locks(
    state_root: Path,
    *,
    startup_drain_seconds: float = 0.0,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Wait out a hosted predecessor, then remove leftover owner ``.lock`` markers.

    Exactly one configured replica does not mean exactly one live process during a
    rolling deploy: Railway and similar hosts can start the replacement while the old
    process is still draining. When a lock exists at startup, hosted startup therefore
    waits longer than the platform's drain/kill window before rescanning. At that point a
    remaining marker is the remnant of a predecessor that never reached
    ``_exclusive_lock``'s ``finally``; a predecessor that drained cleanly has already
    removed its own marker. When no lock exists there is nothing to reclaim, so startup
    is immediate. Local development passes a zero wait.

    This is still safe only under the deployment contract of one configured replica. A
    permanently live sibling would survive the grace period, and its lock would be
    indistinguishable from a crashed predecessor's marker.

    ``.lock`` only, and never an owner maintenance fence (issue #128). The two look alike
    and are the opposite case: a lock left behind belonged to the process that just
    restarted, and a fence belongs to an operator's cutover running on its own lifecycle.
    Reclaiming one at startup would unfence a store in the middle of being renamed, which
    is the failure the fence exists to prevent. A fence is a file rather than a directory
    and lives beside the owner directory, so the ``is_dir`` filter below already skips it;
    this says why that must stay true.

    Logs nothing itself; the caller logs only the count this returns, on the same
    principle this module states at the top: nothing this transport logs ever names an
    owner or a path (a property ``test_logs_and_error_bodies_carry_no_credential_material``
    holds the rest of this module to).
    """
    owners_dir = state_root / "owners"
    if not owners_dir.is_dir():
        return 0
    # Most deploys start while no request holds an owner lock. In that common case there
    # is nothing to reclaim and no reason to keep the replacement unready for the entire
    # drain window. If a predecessor is visibly active, wait it out before deciding that
    # any surviving marker is stale.
    lock_present = any(
        owner_dir.is_dir() and (owner_dir / ".lock").is_file()
        for owner_dir in owners_dir.iterdir()
    )
    if not lock_present:
        return 0
    if startup_drain_seconds > 0:
        sleep(startup_drain_seconds)

    reclaimed = 0
    for owner_dir in owners_dir.iterdir():
        if not owner_dir.is_dir():
            continue
        try:
            (owner_dir / ".lock").unlink()
        except FileNotFoundError:
            continue
        except OSError:
            # Not this process's to force past; a doctor-store run against this one
            # owner will surface whatever is actually wrong (permissions, a read-only
            # mount) with the detail an unattended startup log must not carry.
            continue
        reclaimed += 1
    return reclaimed


def run_preflight(
    config: GatewayConfig,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Fail startup on a broken deployment rather than on somebody's first request.

    Runs once, before a socket is bound: the state root must exist and actually accept
    writes, and the identity registry must open, or nothing here has to guess why sign-in
    or the first read failed hours later. Returns the number of stale owner locks
    reclaimed, purely so the caller can log a count (see ``_reap_stale_owner_locks``).
    """
    state_root = config.product_state_root
    try:
        state_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    except OSError as exc:
        raise GatewayConfigError(
            f"gateway state root is not usable: {exc.strerror or exc}"
        ) from exc
    try:
        product_identity.bind_product_state(state_root, config.product)
    except (product_identity.ProductIdentityError, OSError) as exc:
        raise GatewayConfigError("gateway product storage binding failed") from exc
    _probe_state_root_writable(state_root)
    try:
        ensure_registry(config.identity_db_path)
    except IdentityError as exc:
        # `exc`'s own message already leads with "identity registry is unusable:" (see
        # `ensure_registry`); prefixing it again here would just repeat that phrase.
        raise GatewayConfigError(f"gateway {exc}") from exc
    return _reap_stale_owner_locks(
        state_root,
        startup_drain_seconds=config.startup_drain_seconds,
        sleep=sleep,
    )


def run_gateway(config: GatewayConfig, *, gateway: CoachGateway | None = None) -> None:
    """Serve until SIGTERM, SIGINT, or an old-style Ctrl-C interrupt, then drain and exit.

    A hosting platform's redeploy is a routine SIGTERM, not an operator error, so it has
    to leave the store exactly as clean as an ordinary idle moment would: every in-flight
    request gets to finish (see ``CoachGatewayServer.daemon_threads``) before the
    listening socket closes. SIGINT gets the same handling, so a local ``Ctrl-C`` drains
    the same way a deployed replica does.

    ``server.shutdown()`` has to run on a thread other than the one inside
    ``serve_forever()``, or it deadlocks waiting for a loop it can never watch exit from
    the inside -- the signal handler below exists to start exactly that thread and
    nothing else.
    """
    reclaimed = run_preflight(config)
    LOGGER.info("reclaimed %d stale owner lock(s) at startup", reclaimed)
    server = CoachGatewayServer(
        (config.host, config.port),
        CoachGatewayHandler,
        gateway=gateway or CoachGateway(config),
    )
    LOGGER.info("gateway listening on %s:%s", config.host, server.server_address[1])

    def _stop(signum: int, frame: Any) -> None:
        del frame
        LOGGER.info("received signal %d; draining in-flight requests before exit", signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    previous_handlers = {
        sig: signal.signal(sig, _stop) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - defensive; SIGINT is handled above
        pass
    finally:
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)
        server.server_close()
