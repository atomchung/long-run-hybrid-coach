"""Build a CoachContext activity/recovery domain from the athlete's own intervals.icu
account via its read-only REST API.

This is the product path: the default source, and the only one a fresh clone-and-run
install needs. Any user who connects Garmin -> intervals.icu themselves and pastes one
API key gets the full Coach Loop -- no personal-os infrastructure, no local health.db,
and (per ``resolve_credentials`` below) no requirement to even have this repository
checked out with a populated root ``.env``.

GET requests only -- never POST/PUT/DELETE. Never prints, logs, or embeds the API key;
only the ``Authorization`` header carries it, and errors never include header values.
"""

from __future__ import annotations

import base64
import collections
import concurrent.futures
import contextvars
import copy
import datetime as dt
import hashlib
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator

from .context_core import (
    BuildWindow,
    ContextBuildError,
    RecentActivity,
    SourceDomain,
    _classify_running,
    coverage_entry,
    _measured_number,
    _median_trend,
    _safe_float,
    earlier_cycle_attachments,
    strongly_attached_actuals,
    structured_run_steps,
)
from .fit_laps import StepsUnreadable, laps_after_workout, steps_from_laps
from .fit_sets import FitParseError, summarise_sets
from .store import REPO_ROOT
from .validation import (
    BEST_EFFORT_ROW_FIELDS,
    STEP_ROW_FIELDS,
    _validate_step_execution,
)


BASE_URL = "https://intervals.icu/api/v1/athlete/{athlete_id}"
# Per-activity reads hang off the activity, not the athlete, so they cannot go through
# BASE_URL. Verified live 2026-08-14 against the real account.
ACTIVITY_URL = "https://intervals.icu/api/v1/activity/{activity_id}"
# A custom User-Agent is REQUIRED: intervals.icu returns 403 for the default
# python-urllib UA (verified live 2026-08-10 against the real account -- no UA -> 403,
# the same key with a UA -> 200).
USER_AGENT = "garmin-coach-loop/0.1"
REQUEST_TIMEOUT_SECONDS = 15
SOURCE_NAME = "intervals-icu-api"

API_KEY_ENV_VAR = "INTERVALS_ICU_API_KEY"
ATHLETE_ID_ENV_VAR = "INTERVALS_ICU_ATHLETE_ID"

# Per-user config file: works for anyone regardless of whether this repository is even
# checked out. This is the second tier of resolve_credentials's precedence, ahead of the
# repo-root .env compatibility fallback.
USER_CONFIG_ENV_PATH = Path.home() / ".config" / "garmin-coach-loop" / ".env"


@dataclass(frozen=True)
class IntervalsCredentials:
    """One athlete's read credentials, in either of the two schemes Intervals accepts.

    ``auth_scheme`` defaults to ``"basic"``, the personal-API-key path every existing
    caller uses. ``"bearer"`` is the OAuth path: ``api_key`` then carries the OAuth access
    token verbatim and ``athlete_id`` is always ``"0"``, which Intervals resolves to
    whichever athlete the bearer token belongs to. Nothing else differs -- the same GETs,
    the same mapping, the same read-only guarantee.
    """

    api_key: str
    athlete_id: str
    auth_scheme: str = "basic"


@dataclass
class ProviderResponse:
    """One provider answer: the body, plus the two quota headers Intervals sends.

    Intervals returns ``X-RateLimit-Limit`` and ``X-RateLimit-Remaining`` on every
    response, and until issue #260 both were read off the socket and thrown away --
    this product could not state its own quota, its consumption, or its headroom.
    The fetch seam therefore hands back the pair alongside the body. Both are None
    when the response did not carry them (a test double, a proxy that strips them);
    None means unobserved, never zero (AGENTS.md 3).
    """

    body: bytes
    rate_limit: int | None = None
    rate_remaining: int | None = None


# A callable that performs one GET given a fully-prepared Request and returns the
# response. The default implementation is real urllib; tests inject a fake so the
# unit suite never touches the network.
Fetcher = Callable[[urllib.request.Request], "ProviderResponse"]


def _rate_limit_value(headers: Any, name: str) -> int | None:
    """One quota header as an int, or None when absent or unreadable."""
    raw = headers.get(name) if headers is not None else None
    if raw is None:
        return None
    try:
        value = int(str(raw).strip())
    except ValueError:
        return None
    return value if value >= 0 else None


@dataclass
class ProviderQuotaScope:
    """What one gateway request spent against the shared Intervals pool.

    The quota is granted per registered application, not per athlete, so these
    figures carry no athlete identity by construction -- which is what lets the
    access log print them under the transport's own rule that nothing logged names
    an owner, a path, or a credential. ``calls`` counts attempts, including ones
    the provider refused: a refused request spends the pool too.

    ``tool`` and ``outcome`` are not spend. They live here because this is the object
    one request already carries to the access line, and they answer the question the
    quota figures cannot: whether a tool call reached this gateway at all, and whether
    it was refused. Both are the gateway's own closed vocabulary.
    """

    calls: int = 0
    rate_limit: int | None = None
    rate_remaining: int | None = None
    tool: str | None = None
    outcome: str | None = None
    # The field path a refusal named, for the operator's tool-call record only
    # (`request_events`, issue #556); the access line does not print it.
    field: str | None = None
    # Set when this request honoured the provider's own Retry-After wait: the quota
    # window is expected to have rolled, so the next reading replaces the remaining count
    # rather than being held to the floor of readings taken before the wait.
    rate_floor_open: bool = False


_QUOTA_SCOPE: contextvars.ContextVar[ProviderQuotaScope | None] = contextvars.ContextVar(
    "garmin_coach_loop_provider_quota_scope", default=None
)


@contextmanager
def provider_quota_scope() -> Iterator[ProviderQuotaScope]:
    """Collect provider spend for one request, on whatever thread serves it.

    A context variable rather than gateway state because the gateway is a
    ``ThreadingHTTPServer``: two in-flight requests must not read each other's
    count. Both transports record into the ambient scope when one is open and do
    nothing when none is -- the CLI and the tests pay nothing for it.
    """
    scope = ProviderQuotaScope()
    token = _QUOTA_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _QUOTA_SCOPE.reset(token)


def current_provider_quota() -> ProviderQuotaScope | None:
    """The open scope, for whoever writes the log line; None outside any request."""
    return _QUOTA_SCOPE.get()


@contextmanager
def adopt_provider_quota_scope(scope: ProviderQuotaScope | None) -> Iterator[None]:
    """Re-open an already-open scope on a second thread, so its spend lands in one place.

    ``provider_quota_scope`` opens one scope per HTTP request on the thread that serves
    it. The MCP transport runs the tool call on a worker thread instead (the event loop
    serving every other in-flight request must not block on a delivery), and a context
    variable is not inherited across that hop. Handing the same ``ProviderQuotaScope``
    object over is what keeps the tool name, the outcome and the Intervals call count on
    the object the request thread will read for its access-log line.

    ``None`` is a run with no scope open -- the CLI, a test -- and costs nothing.
    """
    if scope is None:
        yield
        return
    token = _QUOTA_SCOPE.set(scope)
    try:
        yield
    finally:
        _QUOTA_SCOPE.reset(token)


# One build sends its provider requests from several threads into one scope
# (`_run_reads`), and `calls += 1` is a read and a write: two threads between them would
# count one request where two were sent. Every write to the spend fields takes this lock.
_QUOTA_LOCK = threading.Lock()


def count_provider_call() -> None:
    scope = _QUOTA_SCOPE.get()
    if scope is not None:
        with _QUOTA_LOCK:
            scope.calls += 1


def _record_quota(scope: ProviderQuotaScope, rate_limit: int | None, rate_remaining: int | None) -> None:
    """Keep the lowest remaining count this request has seen, under the lock.

    Responses sent together arrive in any order, and the provider's count only falls
    within one quota window, so the lowest reading is the most recent one the provider
    made; the last one to arrive may be older. The one exception is a reading taken after
    an honoured Retry-After wait (``rate_floor_open``), where the window is expected to
    have rolled and the count to have risen. Absent headers leave the reading standing.
    """
    with _QUOTA_LOCK:
        if rate_remaining is not None:
            if scope.rate_remaining is None or scope.rate_floor_open:
                scope.rate_remaining = rate_remaining
                scope.rate_floor_open = False
            else:
                scope.rate_remaining = min(scope.rate_remaining, rate_remaining)
        if rate_limit is not None:
            scope.rate_limit = rate_limit


def note_provider_quota(headers: Any) -> None:
    """Record a quota reading from response headers (see ``_record_quota``)."""
    scope = _QUOTA_SCOPE.get()
    if scope is None:
        return
    _record_quota(
        scope,
        _rate_limit_value(headers, "X-RateLimit-Limit"),
        _rate_limit_value(headers, "X-RateLimit-Remaining"),
    )


def note_provider_quota_values(rate_limit: int | None, rate_remaining: int | None) -> None:
    """The same record, from a ``ProviderResponse`` already parsed by the fetcher."""
    scope = _QUOTA_SCOPE.get()
    if scope is None:
        return
    _record_quota(scope, rate_limit, rate_remaining)


def _open_quota_floor() -> None:
    scope = _QUOTA_SCOPE.get()
    if scope is not None:
        with _QUOTA_LOCK:
            scope.rate_floor_open = True


def name_provider_quota_tool(tool: str) -> None:
    """Say which tool this request's spend belongs to, for the access-log line."""
    scope = _QUOTA_SCOPE.get()
    if scope is not None:
        scope.tool = tool


def note_tool_outcome(outcome: str) -> None:
    """Say how that tool call ended, for the same line: a status, or a refusal code.

    Only the gateway's own closed vocabulary reaches this -- ``passed``, ``partial``,
    ``no_plan_state``, ``blocked``, and the machine-readable error codes a refusal already answers the
    client with. Never a detail sentence, which is product text about one athlete's
    state, and never anything the caller sent. Outside a request scope it does nothing,
    so the CLI and the tests pay nothing for it.
    """
    scope = _QUOTA_SCOPE.get()
    if scope is not None:
        scope.outcome = outcome


def note_tool_refusal_field(field: str | None) -> None:
    """Say which field path a refused tool call was refused on, when it named one.

    Only ``request_events.refused_field``'s output reaches this: lowercase identifiers
    and indices, never the sentence around them.
    """
    scope = _QUOTA_SCOPE.get()
    if scope is not None:
        scope.field = field


# --------------------------------------------------------------------------------------
# Credential resolution
# --------------------------------------------------------------------------------------


def _parse_env_file(path: Path) -> dict[str, str]:
    """Minimal ``KEY=VALUE`` .env parser -- stdlib only, no external dotenv dependency.

    Ignores blank lines and ``#`` comments; strips one layer of matching quotes. Returns
    an empty mapping (never raises) when the file does not exist.
    """
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def resolve_credentials(
    *,
    env: dict[str, str] | None = None,
    user_config_env_file: Path | None = None,
    repo_env_file: Path | None = None,
) -> IntervalsCredentials | None:
    """Resolve intervals.icu credentials.

    Precedence, evaluated per key independently (a key present at an earlier tier is
    used as-is; a key missing there falls through to the next tier):

      1. the process environment -- works anywhere, including CI and hosted runs;
      2. ``~/.config/garmin-coach-loop/.env`` -- any user's per-machine config; works
         with no repository checked out at all, which is the point of the product path;
      3. the repo-root ``.env`` -- kept only for compatibility with a repo-checkout
         workflow. Never the only path: a fresh clone with no repo-root ``.env`` must
         still be configurable through tier 1 or 2.

    Returns ``None`` (never raises) when either credential cannot be resolved anywhere
    in the chain, so the caller can turn that into one explicit, honest block instead of
    a silent skip.
    """
    source_env = os.environ if env is None else env
    api_key = source_env.get(API_KEY_ENV_VAR)
    athlete_id = source_env.get(ATHLETE_ID_ENV_VAR)

    if not api_key or not athlete_id:
        user_config = _parse_env_file(
            user_config_env_file if user_config_env_file is not None else USER_CONFIG_ENV_PATH
        )
        api_key = api_key or user_config.get(API_KEY_ENV_VAR)
        athlete_id = athlete_id or user_config.get(ATHLETE_ID_ENV_VAR)

    if not api_key or not athlete_id:
        repo_config = _parse_env_file(repo_env_file if repo_env_file is not None else REPO_ROOT / ".env")
        api_key = api_key or repo_config.get(API_KEY_ENV_VAR)
        athlete_id = athlete_id or repo_config.get(ATHLETE_ID_ENV_VAR)

    if not api_key or not athlete_id:
        return None
    return IntervalsCredentials(api_key=api_key, athlete_id=athlete_id)


# --------------------------------------------------------------------------------------
# HTTP transport: GET only, one retry on URLError/HTTP 5xx, custom UA + Basic auth
# --------------------------------------------------------------------------------------


def _build_request(url: str, credentials: IntervalsCredentials) -> urllib.request.Request:
    request = urllib.request.Request(url, method="GET")
    request.add_header("Authorization", authorization_header(credentials))
    request.add_header("User-Agent", USER_AGENT)
    return request


def authorization_header(credentials: IntervalsCredentials) -> str:
    """Return the Intervals Authorization header value without logging it.

    ``bearer`` carries an OAuth access token; ``basic`` carries a personal API key. An
    unrecognized scheme fails closed rather than falling back to Basic, which would send
    an OAuth token as a password.
    """
    if credentials.auth_scheme == "bearer":
        # The OAuth access token is the credential itself; nothing is encoded around it.
        return f"Bearer {credentials.api_key}"
    if credentials.auth_scheme != "basic":
        raise ContextBuildError(
            f"unsupported intervals auth scheme: {credentials.auth_scheme!r}"
        )
    # Basic auth username is literally "API_KEY"; the API key itself is the password.
    token = base64.b64encode(f"API_KEY:{credentials.api_key}".encode("utf-8")).decode("ascii")
    return f"Basic {token}"


def _default_fetch(request: urllib.request.Request) -> ProviderResponse:
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # GET only
        return ProviderResponse(
            body=response.read(),
            rate_limit=_rate_limit_value(response.headers, "X-RateLimit-Limit"),
            rate_remaining=_rate_limit_value(response.headers, "X-RateLimit-Remaining"),
        )


class ProviderError(ContextBuildError):
    """Shared Intervals transport failure, used by both the read and delivery paths.

    Authentication, permission, rate-limit, outage, and response-shape failures are
    named subclasses. The HTTP status and, for a 429, the Retry-After header ride on
    the exception so a caller never has to parse a message or a URL to tell them
    apart. The response body is never copied here: it may carry a provider error
    payload or an athlete identifier.
    """

    def __init__(
        self,
        message: str,
        *,
        details: Any | None = None,
        upstream_status: int | None = None,
        retry_after_seconds: int | None = None,
        retry_after_raw: str | None = None,
    ) -> None:
        super().__init__(message, details=details, upstream_status=upstream_status)
        self.retry_after_seconds = retry_after_seconds
        self.retry_after_raw = retry_after_raw


class ProviderAuthError(ProviderError):
    """HTTP 401: the credential itself is no longer accepted.

    Not optional evidence. Optional readers must not catch this; the gateway forgets
    the observed connection and routes the athlete to reauthorization.
    """


class ProviderUnavailableError(ProviderError):
    """The provider could not answer: a network error or a 5xx, after the retry.

    A ``ContextBuildError`` like every other blocked step, so callers that catch the base
    class are unaffected. It is named apart for the one caller that lets a read fail --
    the optional wellness read in ``fetch_domain`` -- because that caller has to tell this
    apart from the other ways a read ends. This one is "the provider had a bad minute",
    and the next turn may well have it. Catching named classes rather than the base is
    what makes that an allow-list: a failure mode added later blocks until someone
    decides otherwise. It is not an authentication failure and must not forget the
    connection.
    """


class ProviderBudgetExhaustedError(ProviderError):
    """The provider is rate-limiting this application: an HTTP 429, after one bounded wait.

    Kept apart from an outage and from a permission failure because all three read the
    same to an athlete -- "it did not work" -- and mean three different things. The
    Intervals quota is granted per registered application, one pool shared by every
    connected athlete, so a 429 is never this athlete's connection being wrong and
    never something re-consenting fixes: it recovers on its own when the quota window
    rolls, and until then every athlete's turn is refused together (issue #260).
    Deliberately not caught by ``fetch_domain``'s optional-read allow-list: when the
    pool is dry, letting the turn limp on spends more of it for a degraded answer.

    ``retry_after_raw`` is the Retry-After header as received, when one was present;
    ``retry_after_seconds`` is that value only when it is a delay this code will honour.
    """


class ProviderPermissionError(ProviderError):
    """The provider refused this read for what the connection is allowed to see: a 403.

    Kept apart from an outage because the fix is different and the athlete owns it: the
    Intervals consent page grants permissions separately, so a capability whose
    permission was never granted -- or was dropped on a later re-consent -- fails every
    turn, in the same way, until the connection is granted it again. Reporting that as a
    bad minute would tell the athlete to wait for something that is not coming back on
    its own.

    Distinct from a 401, which is the credential itself being refused rather than one
    capability, and which the gateway acts on by forgetting the connection. A 403 does
    not invalidate the whole credential.
    """


class ProviderResponseShapeError(ProviderError):
    """The provider answered, but not with a shape this code understands.

    Distinct from a successful empty result -- an empty list, a missing Run sport
    setting -- and from an authentication or permission failure. Endpoint-specific
    fail-or-degrade policy is allowed; silently treating the body as "no data" is not.
    """


# The longest a 429's Retry-After is honoured for, in seconds. One bounded wait, not a
# backoff loop: past this, the caller is told the pool is dry rather than held on a
# socket the athlete is watching. Retry-After's HTTP-date form is treated as unusable
# on purpose -- a date means "much later", which is the refusal case, not the wait case.
RETRY_AFTER_CAP_SECONDS = 10


def _retry_after_raw(headers: Any) -> str | None:
    """The Retry-After header as received, or None. Never the rest of the headers."""
    raw = headers.get("Retry-After") if headers is not None else None
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _retry_after_seconds(headers: Any) -> int | None:
    raw = _retry_after_raw(headers)
    if raw is None:
        return None
    try:
        seconds = int(raw)
    except ValueError:
        return None
    return seconds if 0 < seconds <= RETRY_AFTER_CAP_SECONDS else None


def classify_provider_http_error(
    exc: urllib.error.HTTPError,
    *,
    action: str,
) -> ProviderError:
    """Map one Intervals HTTPError into the shared taxonomy.

    Used by both the read transport and the delivery transport so a 401 is a 401
    whichever endpoint observed it. Never reads the response body. ``action`` is this
    product's description of the call (``"intervals.icu request"``, ``"Intervals GET"``),
    never a URL.
    """
    status = int(exc.code)
    retry_raw = _retry_after_raw(exc.headers)
    retry_seconds = _retry_after_seconds(exc.headers)
    if status == 401:
        return ProviderAuthError(
            f"{action} failed with HTTP 401: this credential is no longer accepted",
            upstream_status=401,
        )
    if status == 403:
        return ProviderPermissionError(
            f"{action} failed with HTTP 403",
            upstream_status=403,
        )
    if status == 429:
        return ProviderBudgetExhaustedError(
            f"{action} was rate-limited (HTTP 429): the request budget is shared by "
            "every connected athlete, so this is not this connection's fault and "
            "reconnecting will not fix it. It recovers when the provider's quota "
            "window rolls.",
            upstream_status=429,
            retry_after_seconds=retry_seconds,
            retry_after_raw=retry_raw,
        )
    if status >= 500:
        return ProviderUnavailableError(
            f"{action} failed with HTTP {status}",
            upstream_status=status,
        )
    return ProviderError(
        f"{action} failed with HTTP {status}",
        upstream_status=status,
    )


def _budget_exhausted(cause: urllib.error.HTTPError) -> ProviderBudgetExhaustedError:
    error = classify_provider_http_error(cause, action="intervals.icu request")
    if isinstance(error, ProviderBudgetExhaustedError):
        return error
    return ProviderBudgetExhaustedError(
        "intervals.icu is rate-limiting this application (HTTP 429): the request "
        "budget is shared by every connected athlete, so this is not this "
        "connection's fault and reconnecting will not fix it. It recovers when "
        "the provider's quota window rolls.",
        upstream_status=429,
        retry_after_seconds=_retry_after_seconds(cause.headers),
        retry_after_raw=_retry_after_raw(cause.headers),
    )


def _propagate_required_provider_error(exc: ContextBuildError) -> None:
    """Re-raise failures an optional reader may not absorb.

    Authentication is never optional evidence. A dry shared request budget is not
    either: degrading and retrying would spend more of a pool that is already empty.
    """
    if isinstance(exc, (ProviderAuthError, ProviderBudgetExhaustedError)):
        raise


def _optional_read_unknown(exc: ContextBuildError, *, label: str) -> str:
    """One unknowns sentence for a degradable optional-read failure. No URL, no body."""
    if isinstance(exc, ProviderBudgetExhaustedError):
        return f"{label}: provider request budget exhausted"
    if isinstance(exc, ProviderPermissionError):
        return f"{label}: permission denied"
    if isinstance(exc, ProviderResponseShapeError):
        return f"{label}: provider response shape unsupported"
    if isinstance(exc, ProviderUnavailableError):
        return f"{label}: provider unavailable"
    return f"{label}: read failed"


# Every provider read this process sends, from every build of every athlete, holds one of
# these slots for exactly one HTTP attempt. Before issue #575 a build had one request out
# at a time, so N athletes served at once put N requests against the application-wide
# pool; one build now puts up to MAX_IN_FLIGHT (4). Sixteen is four builds at their
# widest stage at once -- more athletes than this gateway has ever served in the same
# second -- and past it builds share slots and slow down instead of putting 4N requests
# on the pool. It cannot deadlock: a slot is taken around one `fetch` call and released
# in a `finally`, the holder never waits on another slot, on another worker or on a
# Retry-After sleep while holding it, and no worker starts a stage of its own.
PROCESS_MAX_IN_FLIGHT = 16
_PROCESS_SLOTS = threading.BoundedSemaphore(PROCESS_MAX_IN_FLIGHT)

# Set, for one stage of one build, once a read in it has failed in a way that ends the
# build (`_run_reads`). Carried to worker threads the way the quota scope is. A read
# that would retry -- after a 5xx, a network error, or a 429 with a usable Retry-After --
# checks it first and gives up instead: the build is already lost, and a second attempt
# would spend a pool that may already be empty for an answer nobody will read.
_STAGE_STOP: contextvars.ContextVar[threading.Event | None] = contextvars.ContextVar(
    "garmin_coach_loop_stage_stop", default=None
)


class _ReadAbandoned(Exception):
    """A read that gave up its retry because its build had already failed.

    Deliberately not a ``ContextBuildError``: no reader may degrade it into a note, and
    ``_run_reads`` leaves it out of the failure it raises, which is chosen only from
    answers the provider actually gave.
    """


def _fetch_with_retry(url: str, credentials: IntervalsCredentials, *, fetch: Fetcher) -> bytes:
    """One retry on URLError, HTTP 5xx, or a 429 whose Retry-After fits the cap.

    Any other HTTPError fails immediately. Every attempt is counted against the
    ambient quota scope -- a refused request spends the shared pool too -- and the
    latest quota headers are recorded whether the attempt succeeded or not. No retry
    is made, and no Retry-After waited out, once this read's build has failed
    (``_STAGE_STOP``).
    """
    stop = _STAGE_STOP.get()
    last_error: Exception | None = None
    waited_for_budget = False
    for _attempt in range(2):
        try:
            with _PROCESS_SLOTS:
                # Checked once the slot is held, not before: a retry may wait here while
                # every slot is busy, and a sibling can fail the build in that time.
                if _attempt == 1 and stop is not None and stop.is_set():
                    raise _ReadAbandoned("the build failed before this read's retry")
                count_provider_call()
                response = fetch(_build_request(url, credentials))
        except urllib.error.HTTPError as exc:
            last_error = exc
            note_provider_quota(exc.headers)
            if exc.code == 429:
                # The pool, not this athlete: wait once if the provider names a
                # short-enough delay and an attempt remains to spend it on,
                # otherwise refuse with the budget's own error.
                wait = (
                    None
                    if waited_for_budget or _attempt == 1
                    else _retry_after_seconds(exc.headers)
                )
                if wait is None:
                    raise _budget_exhausted(exc) from exc
                waited_for_budget = True
                if stop is None:
                    time.sleep(wait)
                elif stop.wait(wait):
                    raise _ReadAbandoned("the build failed during this read's Retry-After wait")
                _open_quota_floor()
                continue
            if exc.code < 500:
                raise classify_provider_http_error(
                    exc, action="intervals.icu request"
                ) from exc
            # 5xx: fall through and retry once.
        except urllib.error.URLError as exc:
            last_error = exc
            # Network-level error: fall through and retry once.
        else:
            note_provider_quota_values(response.rate_limit, response.rate_remaining)
            return response.body
    status = last_error.code if isinstance(last_error, urllib.error.HTTPError) else None
    raise ProviderUnavailableError(
        f"intervals.icu request failed after retry: {last_error}",
        upstream_status=status if isinstance(status, int) else None,
    ) from last_error


def _get_json(path_and_query: str, credentials: IntervalsCredentials, *, fetch: Fetcher) -> Any:
    url = BASE_URL.format(athlete_id=credentials.athlete_id) + path_and_query
    body = _fetch_with_retry(url, credentials, fetch=fetch)
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ProviderResponseShapeError("intervals.icu returned invalid JSON") from exc


def _get_activity_json(
    activity_id: str, path: str, credentials: IntervalsCredentials, *, fetch: Fetcher
) -> Any:
    """Read one per-activity resource, which lives outside the athlete path."""
    url = ACTIVITY_URL.format(activity_id=activity_id) + path
    body = _fetch_with_retry(url, credentials, fetch=fetch)
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        raise ProviderResponseShapeError("intervals.icu returned invalid JSON") from exc


# --------------------------------------------------------------------------------------
# Concurrent reads
#
# A build's provider requests mostly do not depend on one another, and sent one after the
# other they are most of what a coach read costs the athlete in waiting (issue #575). So a
# build sends them in stages: the reads that need nothing, then the per-activity reads
# that need the activity list, each stage at most `MAX_IN_FLIGHT` at a time. What a stage
# returns is in the order its reads were listed, never the order they finished in, so the
# context built from it is the same whichever response arrives first.
# --------------------------------------------------------------------------------------

# Four, which is what one build needs to send its first stage at once (activities,
# wellness, pace curves, sport settings) and no more: every connected athlete draws on one
# application-wide request pool at the provider, so a build is not entitled to more of it
# at a time than its widest stage. One is the sequential build. Across builds the process
# is bounded too, by `PROCESS_MAX_IN_FLIGHT`.
MAX_IN_FLIGHT = 4


@dataclass(frozen=True)
class _Read:
    """One provider read in a stage, and which of its failures end the build.

    ``fails_build`` is the read's own policy as it stood when the reads ran one after the
    other: a required read fails the build on anything, an optional one only on what
    ``_propagate_required_provider_error`` lets through. A failure it does not name comes
    back as that read's outcome, for the read's own caller to degrade exactly as before.
    """

    run: Callable[[], Any]
    fails_build: Callable[[Exception], bool]


def _fails_required(exc: Exception) -> bool:
    return True


def _fails_optional(exc: Exception) -> bool:
    if not isinstance(exc, ContextBuildError):
        return True
    return isinstance(exc, (ProviderAuthError, ProviderBudgetExhaustedError))


def _failure_rank(exc: Exception) -> int:
    """Which build-ending failure is reported when more than one read ended the build.

    The credential first, because the gateway acts on it by forgetting the connection and
    no other failure would tell it to; then the shared pool running dry, which the athlete
    is told is nobody's connection; then anything else. Never whichever finished first.
    """
    if isinstance(exc, ProviderAuthError):
        return 0
    if isinstance(exc, ProviderBudgetExhaustedError):
        return 1
    return 2


def _run_reads(reads: list[_Read]) -> list[tuple[bool, Any]]:
    """Run one stage's reads in fixed batches of ``MAX_IN_FLIGHT``.

    Returns one ``(True, value)`` or ``(False, exception)`` per read, in the order given.
    Each batch is the next ``MAX_IN_FLIGHT`` reads in listed order, sent together and
    joined whole before anything is decided. If the batch held a failure that its read's
    ``fails_build`` says ends the build, no later batch is sent and the failure raised is
    the highest by ``_failure_rank``, the earliest listed among equals. Which reads are
    sent therefore depends only on the provider's answers, never on the order they
    arrive in. The error raised is a function of the terminal answers actually received
    from the reads that were sent. A read that would answer differently on a retry may or
    may not be retried, depending on when a sibling's build-ending failure lands, so that
    read's terminal answer -- and with it the error -- can differ between two runs.

    Inside a batch, the first build-ending failure sets the stage's stop flag, so a
    sibling still in flight answers once and does not retry or wait out a Retry-After
    (``_fetch_with_retry``); such a read is left out of the choice above. A request
    already sent is let finish -- it has spent the pool, and abandoning its thread would
    leave it writing into a finished scope.

    The ambient ``ProviderQuotaScope`` is a context variable, which a worker thread does
    not inherit: every worker adopts this thread's scope, so the requests it sends are
    counted where the request's access line reads them (``count_provider_call`` takes a
    lock for the same reason). The stop flag travels the same way.
    """
    results: list[tuple[bool, Any] | None] = [None] * len(reads)
    if MAX_IN_FLIGHT <= 1 or len(reads) <= 1:
        for index, read in enumerate(reads):
            try:
                results[index] = (True, read.run())
            except Exception as exc:
                if read.fails_build(exc):
                    raise
                results[index] = (False, exc)
        return results  # type: ignore[return-value]

    scope = current_provider_quota()
    stop = threading.Event()

    def call(read: _Read) -> Any:
        token = _STAGE_STOP.set(stop)
        try:
            with adopt_provider_quota_scope(scope):
                return read.run()
        except _ReadAbandoned:
            raise
        except Exception as exc:
            if read.fails_build(exc):
                stop.set()
            raise
        finally:
            _STAGE_STOP.reset(token)

    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_IN_FLIGHT) as pool:
        for first in range(0, len(reads), MAX_IN_FLIGHT):
            batch = list(range(first, min(first + MAX_IN_FLIGHT, len(reads))))
            futures = [pool.submit(call, reads[index]) for index in batch]
            concurrent.futures.wait(futures)
            failures: list[tuple[int, Exception]] = []
            abandoned: list[Exception] = []
            for index, future in zip(batch, futures):
                try:
                    results[index] = (True, future.result())
                except _ReadAbandoned as exc:
                    abandoned.append(exc)
                except Exception as exc:
                    if reads[index].fails_build(exc):
                        failures.append((index, exc))
                    else:
                        results[index] = (False, exc)
            if failures:
                raise min(failures, key=lambda item: (_failure_rank(item[1]), item[0]))[1]
            if abandoned:  # only a recorded failure sets the flag; kept for safety
                raise abandoned[0]
    return results  # type: ignore[return-value]


# --------------------------------------------------------------------------------------
# Endpoint readers
#
# Field names below were verified with live read-only GETs against the real account on
# 2026-08-10 (see /activities and /wellness response samples during development). They
# are hardcoded rather than rediscovered per request, matching the health.db mapping
# convention in source_personal_os.py.
# --------------------------------------------------------------------------------------


def _json_type_name(value: Any) -> str:
    """A short, safe label for a JSON value's shape -- never its content.

    Used only inside error messages, where naming *what kind of thing* came back
    ("object", "null", "string") is useful for diagnosis, but the value itself never is:
    it may carry a provider error body, or any other field this adapter must never
    surface (this file's docstring already guarantees the API key never leaks into an
    error; this extends the same guarantee to whatever the provider put in the body).
    """
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "list"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__


def _require_json_list(payload: Any, *, endpoint: str) -> list[Any]:
    """Fail closed when a provider root is not the list shape both endpoints below
    are documented to return (archived issue #111).

    Invariant: intervals.icu documents both ``/activities`` and ``/wellness`` as
    returning a JSON array. Before this guard, a non-list root -- an object (e.g. an
    error envelope returned with HTTP 200, or a permission/schema change), ``null``, or
    a bare scalar -- was silently treated as ``[]`` by the two callers below, and
    ``fetch_domain`` then reports that as a successful "fresh" read of zero activities:
    indistinguishable from "the athlete did not train this window" even though the
    provider never actually answered the question asked. That is exactly the failure
    this file's fail-closed contract exists to prevent elsewhere (see ``_get_json``'s
    invalid-JSON guard, which this is the shape-level sibling of) and exactly what
    AGENTS.md's "treat missing/stale/partial/failed reads as unknown, never convert
    them to zero" rule forbids -- a root that is not even the documented JSON type is at
    least as untrustworthy as JSON that fails to parse at all, which already blocks.

    A warning is not enough: nothing downstream of ``SourceDomain`` has a channel that
    guarantees a caller reads a soft warning before treating
    ``freshness.activities == "fresh"`` plus zero actuals as ground truth for a
    coaching decision -- the whole context is consumed as one fact-checked structure,
    not a warnings log a human necessarily reads first.

    False-positive cost: none for a correctly functioning account. A genuine empty
    result -- nothing recorded in the window -- already arrives as ``[]``, which this
    function returns unchanged; only a response that itself violates the documented API
    contract raises. Every valid workflow (a fresh account, a quiet week, a request that
    fails outright and is handled by ``_fetch_with_retry`` above) keeps building a
    context exactly as before; only "200 OK with the wrong JSON type" newly blocks,
    which is the one case this issue exists to close.

    Only the JSON *type* of the offending root is ever named in the raised message --
    never the payload, never the URL (which embeds the athlete id), never a credential.
    """
    if isinstance(payload, list):
        return payload
    raise ProviderResponseShapeError(
        f"intervals.icu {endpoint} did not return a JSON list (got {_json_type_name(payload)})"
    )


def _fetch_activities(
    credentials: IntervalsCredentials,
    window: BuildWindow,
    *,
    fetch: Fetcher,
) -> tuple[list[dict[str, Any]], int]:
    """The 42-day cycle-planning activity window. Confirmed fields: id, type,
    start_date_local, moving_time (s), distance (m), average_speed (m/s),
    average_heartrate, max_heartrate, stream_types, paired_event_id,
    total_elevation_gain (m), feel (1-5 athlete self-rating, 1 the strongest), and the
    provenance pair source and device_name (issue #627).

    Returns ``(rows, malformed_row_count)``. ``rows`` holds only dict-shaped list
    entries, exactly as before; a non-dict entry (a string, a number, ``null``, ...)
    inside an otherwise valid list is still excluded, but is now counted rather than
    disappearing with no trace, so broad row-schema drift cannot be reported as an
    unqualified fresh empty training history (archived issue #111)."""
    query = f"/activities?oldest={window.window42_start.isoformat()}&newest={window.window42_end.isoformat()}"
    payload = _get_json(query, credentials, fetch=fetch)
    rows = _require_json_list(payload, endpoint="/activities")
    parsed = [row for row in rows if isinstance(row, dict)]
    return parsed, len(rows) - len(parsed)


def _fetch_wellness(
    credentials: IntervalsCredentials,
    window: BuildWindow,
    *,
    fetch: Fetcher,
) -> tuple[list[dict[str, Any]], int]:
    """The 42-day recovery window. Confirmed fields: id (the date, e.g.
    "2026-08-09"), sleepSecs, sleepScore, hrv, restingHR. This account's Garmin health
    feed is effectively not flowing yet (confirmed live: sleepSecs/sleepScore/hrv were
    null on both rows returned; restingHR was present on only one of two) -- callers must
    treat missing fields as genuinely missing, never fabricate them.

    Returns ``(rows, malformed_row_count)`` -- see ``_fetch_activities`` above; the same
    counted-not-silently-dropped treatment applies to this endpoint's rows."""
    # The full cycle window, not the 7-day one the coverage and trend readings are
    # computed over. Those two keep their own span below; what this widening buys is the
    # daily values themselves, which the coach could not see at all while the read
    # stopped at seven days -- a three-night collapse in sleep four days before the
    # window opens is evidence the provider holds and this product never asked for
    # (issue #358). One request either way, and a wellness row is a handful of numbers.
    query = f"/wellness?oldest={window.window42_start.isoformat()}&newest={window.window_end.isoformat()}"
    payload = _get_json(query, credentials, fetch=fetch)
    rows = _require_json_list(payload, endpoint="/wellness")
    parsed = [row for row in rows if isinstance(row, dict)]
    return parsed, len(rows) - len(parsed)


def _fetch_run_sport_settings(
    credentials: IntervalsCredentials, *, fetch: Fetcher
) -> dict[str, Any] | None:
    """The athlete's Run sport-settings entry, or ``None`` when none is configured.

    Optional supplementary evidence: the caller decides whether a transport failure
    degrades the build. Authentication and a dry request budget still raise -- those
    are not "no Run setting". A non-list root raises ``ProviderResponseShapeError``
    rather than impersonating absence. A list that simply has no Run entry returns
    ``None``, which is a successful look that found nothing.

    Mirrors ``delivery.IntervalsTransport.run_sport_settings`` (verified live against
    the real account to carry Settings read access, now included by the requested
    ``SETTINGS:WRITE``, that this credential also uses for ``/activities`` and
    ``/wellness``), independently, for the context-building path rather than the
    delivery one.
    """
    payload = _get_json("/sport-settings", credentials, fetch=fetch)
    if not isinstance(payload, list):
        raise ProviderResponseShapeError(
            "intervals.icu /sport-settings did not return a JSON list "
            f"(got {_json_type_name(payload)})"
        )
    for entry in payload:
        if isinstance(entry, dict) and "Run" in (entry.get("types") or []):
            return entry
    return None


def _run_sport_settings_max_hr(
    credentials: IntervalsCredentials, *, fetch: Fetcher
) -> float | None:
    """The max HR configured on the athlete's Run sport settings, or ``None``.

    One of the two sources a max-HR divergence report compares -- this file only reads
    it; ``context_core.assemble_context`` is the one place that puts it beside
    ``athlete_baseline.max_hr``. 0 is a sentinel, not a measurement, the same guard every
    other heart-rate field this module reads applies (see ``_map_segment``).
    """
    entry = _fetch_run_sport_settings(credentials, fetch=fetch)
    if entry is None:
        return None
    # Field name verified live 2026-08-16: the real /sport-settings Run entry carries
    # ``max_hr`` (alongside ``lthr`` and ``threshold_pace``, both already verified).
    value = _safe_float(entry.get("max_hr"))
    return value if value is not None and value > 0 else None


# --------------------------------------------------------------------------------------
# Mapping: raw API rows -> CoachContext pieces
# --------------------------------------------------------------------------------------


def _safe_feel(value: Any) -> int | None:
    """Parse intervals.icu's ``feel`` (1-5, athlete self-reported) into a strict int.

    CoachContext.recent_actuals[].subjective_feel requires an actual int, not a float
    (see validation._integer_or_null); a JSON number with no decimal point already
    parses as int, but this stays defensive in case the API ever emits ``3.0``. Anything
    else -- including an out-of-range value -- passes through unchanged rather than
    being guessed or clamped; validation is responsible for rejecting a bad value, not
    this mapper for silently making it look fine.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _feel_in_watch_order(value: Any) -> int | None:
    """intervals.icu's ``feel`` turned back into the order the watch asked it in.

    The watch's own question -- how did you feel, saved in the FIT session as
    ``workout_feel``, 0-100 in steps of 25 -- runs from weakest to strongest.
    intervals.icu stores the same answer as 1-5 the other way round: its own developer
    says so (forum.intervals.icu/t/26588), and an account's files agree -- a session the
    watch saved as ``workout_feel`` 75 reads back as ``feel`` 2, one saved as 25 reads
    back as 4.

    This product's 1-5 is the watch's order, 1 the weakest and 5 the strongest, because
    that is also the scale an athlete answers in when they report a session themselves
    (``recordActivitySummary``). Passing the provider's number through unchanged put two
    scales running opposite ways under one field name, and a coach read a good session
    as the worst of the week. An out-of-range value passes through unflipped, for
    validation to reject rather than for this mapper to disguise.
    """
    feel = _safe_feel(value)
    if feel is None or not 1 <= feel <= 5:
        return feel
    return 6 - feel


def _paired_event_id(value: Any) -> str | None:
    """Normalize Intervals' event identity to the PlanState external-id type."""
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _activity_date(row: dict[str, Any]) -> dt.date | None:
    raw = row.get("start_date_local")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return dt.datetime.fromisoformat(raw).date()
    except ValueError:
        return None


# The one `unknowns` line a context carries in place of a recovery read when its product
# does not collect recovery readings. Nothing here waits on a retry or a permission, so it
# names what to judge from instead of what to repair.
RECOVERY_NOT_COLLECTED_NOTE = (
    "recovery_not_collected: this coach does not read sleep, HRV, resting heart rate or "
    "body measurements; judge readiness from training evidence and what the athlete says "
    "about how they feel"
)


def _wellness_date(row: dict[str, Any]) -> dt.date | None:
    raw = row.get("id")
    if not isinstance(raw, str):
        return None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        return None


# The running-family members of Strava's public API v3 `sport_type` enum
# (developers.strava.com/docs/reference, "SportType"), which intervals.icu's own `type`
# field mirrors: confirmed both by this repo's live account sample (`type:
# "WeightTraining"`, itself a member of that same enum) and by intervals.icu naming
# "TrailRun" as the type its own "Trail Run" activity label carries. There is no
# separate "Treadmill" member in that vocabulary -- an indoor treadmill run is still
# typed "Run" -- so it is deliberately not invented as its own case here.
_RUNNING_ACTIVITY_TYPES = frozenset({"run", "trailrun", "virtualrun"})

# The one strength-family member ever observed live for this account, and the one
# Strava/intervals.icu vocabulary member that means what this product means by
# "strength". Unlike the code this replaced, membership here is exact, not a "contains
# the substring 'strength'" test -- see _map_activity_sport's docstring below for why
# that distinction is the entire point of archived issue #111's fix.
_STRENGTH_ACTIVITY_TYPES = frozenset({"weighttraining"})

# The cross-training families, from the same Strava `sport_type` vocabulary the two sets
# above are drawn from. Deliberately conservative: an e-bike ride is left out because a
# motor changes what the duration means, and a Walk is not a Hike. A member left out is
# never lost -- it surfaces as `activity_type_excluded:<type>` in unknowns, and adding it
# later is one string here.
_CYCLING_ACTIVITY_TYPES = frozenset({"ride", "virtualride", "mountainbikeride", "gravelride"})
_SWIMMING_ACTIVITY_TYPES = frozenset({"swim", "openwaterswim"})
_HIKING_ACTIVITY_TYPES = frozenset({"hike"})
_ROWING_ACTIVITY_TYPES = frozenset({"rowing", "virtualrow"})
# The type a planned mobility session is delivered as, so a recorded yoga or stretching
# session reconciles with it. `Workout` is deliberately not mapped to recovery: a generic
# workout activity is too broad to read as any one sport.
_MOBILITY_ACTIVITY_TYPES = frozenset({"yoga"})

_SPORT_BY_ACTIVITY_TYPE = {
    **{member: "running" for member in _RUNNING_ACTIVITY_TYPES},
    **{member: "strength" for member in _STRENGTH_ACTIVITY_TYPES},
    **{member: "cycling" for member in _CYCLING_ACTIVITY_TYPES},
    **{member: "swimming" for member in _SWIMMING_ACTIVITY_TYPES},
    **{member: "hiking" for member in _HIKING_ACTIVITY_TYPES},
    **{member: "rowing" for member in _ROWING_ACTIVITY_TYPES},
    **{member: "mobility" for member in _MOBILITY_ACTIVITY_TYPES},
}


def _map_activity_sport(activity_type: Any) -> str | None:
    """Map one provider activity ``type`` to this product's sport vocabulary, or
    ``None`` when the provider's type is not one this product acts on.

    A membership test against the two explicit vocabularies above -- never a substring
    or prefix test. archived issue #111: the code this replaced matched with
    ``str(activity_type).lower().startswith("run")``, which silently excluded
    "TrailRun" (it does not start with "run") from ``recent_actuals`` -- a completed
    trail run disappeared from training history with no trace. A membership test cannot
    make that mistake: a normalized type is either a named vocabulary member or it is
    not, regardless of where in the string anything sits.

    ``None`` covers two different things the caller must not conflate: a sport outside
    this product's vocabulary entirely (AlpineSki, Walk, ...), and a type string no
    vocabulary here recognizes at all (a future provider addition, a typo, a malformed
    value). Both stay excluded from ``recent_actuals``, but unlike before, making that
    exclusion observable is the caller's responsibility rather than a silent drop (see
    ``_build_recent_actuals``'s ``notes`` handling below).
    """
    return _SPORT_BY_ACTIVITY_TYPE.get(str(activity_type or "").strip().lower())


def _recorded_indoors(row: dict[str, Any]) -> bool | None:
    """Whether the recording device said this activity happened indoors.

    The provider's own ``trainer`` flag, read rather than guessed from ``type``.
    Verified live 2026-08-26 across six weeks of this account's runs: the flag is
    carried on every row, set on treadmill sessions and unset otherwise -- and set on
    one the provider typed plain ``Run`` as well as on the ones it typed
    ``VirtualRun``, so the type alone misses treadmill runs and this does not.

    Worth its place because a treadmill's distance is the machine's reading rather
    than a measurement, which makes a pace derived from it a different kind of number
    from a pace measured outdoors. Saying which kind this one is belongs here; what
    follows from it is the coach's to decide (AGENTS.md 4). No correction is applied
    and none could be -- how far a given treadmill is out is a property of that machine
    and that athlete, and a factor invented here would be invented precision.

    Three answers, not two. A row that carries the flag unset is a run the provider
    reported as not indoors; a row that carries no flag at all is one it said nothing
    about, and collapsing that into "outdoors" would be exactly the conversion
    AGENTS.md 3 forbids.
    """
    if "trainer" not in row:
        return None
    return row.get("trainer") is True


def _activity_type_label(raw_type: Any) -> str:
    """A short, stable label for an excluded activity's ``type``, for the
    ``activity_type_excluded`` note in ``_build_recent_actuals`` below.

    Never a raw provider body -- just the ``type`` string itself, which is normally a
    short enum-like token -- bounded defensively in case a future payload puts
    something unexpectedly large there."""
    if raw_type is None:
        return "missing"
    text = str(raw_type).strip()
    if not text:
        return "missing"
    return text[:40]


def _session_label(raw_name: Any) -> str | None:
    """A strength session's own name, or ``None`` when the provider carries none.

    Bounded the same way ``_activity_type_label`` is, and for the same reason: a name is
    normally a handful of characters the athlete typed, and nothing downstream should
    have to cope with a pathological one. An empty or whitespace name is ``None`` rather
    than an empty string -- the provider having no label is not a label.
    """
    if not isinstance(raw_name, str):
        return None
    text = raw_name.strip()
    return text[:80] if text else None


def _recorded_by(row: dict[str, Any]) -> dict[str, str] | None:
    """Where the provider says an activity came from, verbatim, or ``None`` when it said
    nothing (issue #627).

    Two supplied fields and nothing derived from them: ``source`` is the channel the
    activity reached Intervals through (``GARMIN_CONNECT``, ``UPLOAD``, ...) and
    ``device`` the recording device's own name (``device_name``). They are different
    facts -- an original Garmin file uploaded by hand arrives with source ``UPLOAD`` and
    a Garmin device name -- so both travel, each only when supplied. Neither is guessed:
    an absent key is a fact the provider did not state, and reading the pair into a
    "Garmin" attribution is described on the contract field the model reads. Bounded
    like every other provider string carried into a context.
    """
    recorded: dict[str, str] = {}
    for key, raw in (("source", row.get("source")), ("device", row.get("device_name"))):
        if isinstance(raw, str) and raw.strip():
            recorded[key] = raw.strip()[:80]
    return recorded or None


def _activity_coverage_days(activities: list[dict[str, Any]], window: BuildWindow) -> set[dt.date]:
    """Every distinct activity date in the 7-day window, regardless of mapped sport --
    mirrors source_personal_os's ``activity_days`` (any workout row counts toward
    coverage even if its type is later skipped for recent_actuals)."""
    days: set[dt.date] = set()
    for row in activities:
        day = _activity_date(row)
        if day is not None and window.window_start <= day <= window.window_end:
            days.add(day)
    return days


def _build_recent_actuals(
    activities: list[dict[str, Any]],
    window: BuildWindow,
    notes: list[str],
    threshold_sec_per_km: int | None,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    # Distinct excluded types only, reported once each after the loop below -- not one
    # note per activity. A sport this product does not act on (or a type-vocabulary
    # drift) is a per-type fact worth surfacing once, not a per-row flood that drowns
    # out everything else in `unknowns` for an athlete who, say, also logs bike rides.
    excluded_types: set[str] = set()
    for row in activities:
        day = _activity_date(row)
        if day is None or not (window.window42_start <= day <= window.window42_end):
            continue
        raw_type = row.get("type")
        sport = _map_activity_sport(raw_type)
        if sport is None:
            # archived issue #111: a type this vocabulary excludes (an unrelated sport, or one
            # genuinely unrecognized) must never look like the record was fully
            # understood and simply had nothing to report -- see _map_activity_sport's
            # docstring for the "unrelated sport vs unknown type" distinction this
            # deliberately does not need to make: both are observable the same way.
            excluded_types.add(_activity_type_label(raw_type))
            continue
        raw_id = row.get("id")
        if not raw_id:
            continue
        activity_id = f"intervals:{raw_id}"
        session_label: str | None = None
        if sport == "strength":
            # The sport is what this row is; how much of the body it worked and what
            # it cost to recover from are not things the record states. A pair of
            # constants here used to give a heavy leg day and an easy upper-body
            # session the same two labels, so null says the product did not judge it
            # -- duration, heart rate, stated feel and the athlete's own session name
            # below are what the coach reads instead (AGENTS.md 3, 4).
            adaptation, body_stress, cost = "strength", None, None
            # The one thing the provider knows about a strength session that nothing
            # else can supply. Verified live 2026-08-15 across this account's whole
            # strength history: `kg_lifted` is null on every one, `icu_lap_count` is 0,
            # and the streams are time and heart rate only -- so no exercise, no set and
            # no rep ever arrives from Garmin. What does arrive is the athlete's own name
            # for the session ("chest day", "back day"), and that is precisely the
            # grouping a coach would otherwise have to ask the athlete to restate.
            # Carried verbatim, never parsed into a category: reading "chest day" is the
            # coach's job, and a body-part lookup table here would be this product
            # guessing at a taxonomy it does not own (AGENTS.md 4).
            session_label = _session_label(row.get("name"))
        elif sport == "running":
            adaptation, cost = _classify_running(
                _safe_float(row.get("average_speed")), activity_id, notes, threshold_sec_per_km
            )
            body_stress = "lower"
        elif sport == "mobility":
            # Yoga is carried here rather than in other_activities because it is the type a
            # planned mobility session is delivered as, and it brings the athlete's own name
            # for the session with it: the same field a strength session's name travels in,
            # so the move out of other_activities does not cost the coach what it read there.
            # Everything else about it is as unstated as any cross-training actual below.
            adaptation = body_stress = cost = None
            session_label = _session_label(row.get("name"))
        else:
            # A cross-training actual states nothing it does not know. The running
            # classifier reads pace against the athlete's *run* threshold, and a swim or
            # a ride pushed through it would arrive labelled with somebody else's
            # intensity; null is the honest value, and the sport, duration and heart
            # rate beside it are what the coach actually judges from (AGENTS.md 3, 4).
            adaptation = body_stress = cost = None
        moving_time = _safe_float(row.get("moving_time"))
        distance_m = _safe_float(row.get("distance"))
        average_speed = _safe_float(row.get("average_speed"))
        average_hr = _safe_float(row.get("average_heartrate"))
        peak_hr = row.get("max_heartrate")
        duration_minutes = None
        if moving_time is not None and moving_time > 0:
            duration_minutes = max(1, round(moving_time / 60))
        candidates.append(
            {
                "activity_id": activity_id,
                "date": day.isoformat(),
                "sport": sport,
                "paired_event_id": _paired_event_id(row.get("paired_event_id")),
                "planned_session_id": None,
                "match_confidence": "unmatched",
                "adaptation": adaptation,
                "body_stress": body_stress,
                "cost": cost,
                "duration_minutes": duration_minutes,
                "distance_km": (
                    round(distance_m / 1000.0, 3)
                    if distance_m is not None and distance_m >= 0
                    else None
                ),
                "average_pace_sec_per_km": (
                    round(1000.0 / average_speed)
                    if average_speed is not None and average_speed > 0
                    else None
                ),
                "average_hr": average_hr if average_hr is not None and average_hr > 0 else None,
                "session_label": session_label,
                # Running only: on a lift the flag means nothing a coach reads, and on
                # a ride it would mean an indoor trainer, which is a different fact
                # this product has no consumer for yet.
                "recorded_indoors": _recorded_indoors(row) if sport == "running" else None,
                "completion": "completed",
                "elevation_gain_m": _safe_float(row.get("total_elevation_gain")),
                "subjective_feel": _feel_in_watch_order(row.get("feel")),
            }
        )
        if sport == "running" and type(peak_hr) is int and peak_hr > 0:
            candidates[-1]["max_hr"] = peak_hr
        recorded_by = _recorded_by(row)
        if recorded_by is not None:
            candidates[-1]["recorded_by"] = recorded_by
    for label in sorted(excluded_types):
        notes.append(f"activity_type_excluded:{label}")
    # Keep the bounded 42-day read intact. Cycle planning needs the full window; a
    # top-20 cap silently drops running evidence for athletes who lift most days.
    candidates.sort(key=lambda item: (item["date"], item["activity_id"]), reverse=True)
    recent = candidates
    recent.sort(key=lambda item: (item["date"], item["activity_id"]))
    return recent


# The distances a best-effort row is reported at. Three, not the provider's whole curve:
# the curve has 86 points from about 46 m upward, and its shortest ones are where its
# headline "best pace" lives -- tens of metres, which say nothing about a threshold. One
# kilometre is a repetition's length, five and ten are where a threshold claim is
# usually checked. Three rather than four because a 3 km row bought least: it is the
# distance most likely to span an interval session's recoveries.
BEST_EFFORT_DISTANCES_M: tuple[int, ...] = (1000, 5000, 10000)


def _build_best_efforts(
    activities: list[dict[str, Any]],
    window: BuildWindow,
    credentials: IntervalsCredentials,
    notes: list[str],
    *,
    fetch: Fetcher,
) -> dict[str, Any] | None:
    """The fastest continuous effort the provider recorded at each standard distance,
    over the same window the activity read covers -- or ``None`` when the read failed.

    Issue #563. The plan's threshold-pace claim was only ever set beside whole-run
    averages (``baseline_evidence``), and a whole-run average of a quality session spans
    its warm-up and every recovery jog, so nothing a coach read could contradict a claim
    the athlete no longer runs near. intervals.icu already computes the athlete's pace
    curve -- verified live 2026-11-29 on ``GET /athlete/{id}/pace-curves?type=Run`` -- and
    one request returns it for a stated date range (``curves=r.<start>.<end>``, end
    inclusive), which is how this read is kept to exactly the activity window: every row's
    source run is then a row of ``/activities`` too, so its date and its indoor flag come
    from the record this context already reads rather than from a second account of it.

    Each row carries the observation and its provenance and nothing else: distance, the
    pace it was covered at, the date, the run it came from, and whether that run was
    recorded indoors -- positional, in ``validation.BEST_EFFORT_ROW_FIELDS``' order, the
    compact shape ``segment_execution`` already uses for its older rows. No derived threshold, no gap to the claim, no stale flag -- whether
    an effort is a fair reading of what the athlete can hold is the coach's call
    (AGENTS.md 4). The provenance is what makes that call possible. A best effort over a
    distance longer than one repetition can come from inside an interval session and
    then includes the recoveries between repetitions, and a best effort run on a
    treadmill rests on the machine's distance.

    A distance the curve does not reach has no row; a curve that reaches none of them is
    an empty list, which is a read that found nothing. A failed read is ``None`` and is
    named in ``unknowns`` -- never an empty list, which would claim the athlete ran no
    effort at all (AGENTS.md 3).
    """
    [outcome] = _run_reads([_pace_curves_read(window, credentials, fetch=fetch)])
    return _finish_best_efforts(outcome, activities, window, notes)


def _pace_curves_read(
    window: BuildWindow, credentials: IntervalsCredentials, *, fetch: Fetcher
) -> _Read:
    start = window.window42_start.isoformat()
    end = window.window42_end.isoformat()

    def run() -> tuple[Any, dict[str, Any]]:
        payload = _get_json(
            f"/pace-curves?type=Run&curves=r.{start}.{end}", credentials, fetch=fetch
        )
        return payload, _first_pace_curve(payload)

    return _Read(run=run, fails_build=_fails_optional)


def _finish_best_efforts(
    outcome: tuple[bool, Any],
    activities: list[dict[str, Any]],
    window: BuildWindow,
    notes: list[str],
) -> dict[str, Any] | None:
    start = window.window42_start.isoformat()
    end = window.window42_end.isoformat()
    ok, value = outcome
    if not ok:
        notes.append(_optional_read_unknown(value, label="best_efforts"))
        return None
    payload, curve = value

    by_id = {str(row.get("id")): row for row in activities if row.get("id")}
    named = payload.get("activities") if isinstance(payload.get("activities"), dict) else {}
    efforts: list[list[Any]] = []
    for target in BEST_EFFORT_DISTANCES_M:
        point = _curve_point(curve, target)
        if point is None:
            continue
        seconds, raw_id = point
        row = by_id.get(raw_id)
        day = _activity_date(row) if row is not None else None
        if day is None:
            other = named.get(raw_id)
            day = _activity_date(other) if isinstance(other, dict) else None
        efforts.append(
            [
                target,
                round(seconds * 1000 / target),
                day.isoformat() if day is not None else None,
                f"intervals:{raw_id}",
                _recorded_indoors(row) if row is not None else None,
            ]
        )
    return {
        "source": SOURCE_NAME,
        "window_start": start,
        "window_end": end,
        "effort_fields": list(BEST_EFFORT_ROW_FIELDS),
        "efforts": efforts,
    }


def _first_pace_curve(payload: Any) -> dict[str, Any]:
    """The one curve a single-range request returns, or a shape error.

    Field names verified live 2026-11-29: the body is ``{"list": [curve], "activities":
    {id: {...}}}``, and a pace curve carries parallel ``distance`` (metres), ``values``
    (seconds to cover that distance) and ``activity_id`` arrays.
    """
    if not isinstance(payload, dict):
        raise ProviderResponseShapeError(
            f"intervals.icu /pace-curves did not return an object (got {_json_type_name(payload)})"
        )
    curves = payload.get("list")
    if not isinstance(curves, list) or not curves or not isinstance(curves[0], dict):
        raise ProviderResponseShapeError("intervals.icu /pace-curves returned no curve")
    curve = curves[0]
    for key in ("distance", "values", "activity_id"):
        if not isinstance(curve.get(key), list):
            raise ProviderResponseShapeError(
                f"intervals.icu /pace-curves curve has no {key} array"
            )
    if not len(curve["distance"]) == len(curve["values"]) == len(curve["activity_id"]):
        raise ProviderResponseShapeError(
            "intervals.icu /pace-curves curve arrays differ in length"
        )
    return curve


def _curve_point(curve: dict[str, Any], target_m: int) -> tuple[int, str] | None:
    """Seconds and source activity at exactly ``target_m``, or ``None`` if not reached.

    Exact to half a metre: the provider lists the standard distances themselves (1000.0,
    5000.0, ...) among its points, and interpolating between neighbours would report an
    effort nobody ran.
    """
    for distance, seconds, raw_id in zip(
        curve["distance"], curve["values"], curve["activity_id"]
    ):
        number = _safe_float(distance)
        if number is None or abs(number - target_m) > 0.5:
            continue
        value = _safe_float(seconds)
        if value is None or value <= 0 or not raw_id:
            return None
        return round(value), str(raw_id)
    return None


def _build_other_activities(
    activities: list[dict[str, Any]], window: BuildWindow
) -> list[dict[str, Any]]:
    """Every activity in the read window whose type ``_build_recent_actuals`` leaves out,
    as what was recorded and nothing more -- an empty list when the window holds none.

    Empty, never ``None``: this source read the window, so "none" is something it knows.
    ``None`` on a ``SourceDomain`` means a source that cannot tell, and the assembler
    leaves the field out for it rather than claiming there were none.

    ``_build_recent_actuals`` keeps a type this product does not plan out of
    ``recent_actuals`` and names it once in ``unknowns``. That keeps a generic
    ``Workout`` from being matched to a planned session or counted as a sport's volume,
    which stays right: the record does not say which sport a generic workout was. What it
    lost was the session itself: a type name with no date, no length and no heart rate
    read as nothing trained, and a coach reassessing a goal said a week
    holding a 105-minute workout had no activity at all (issue #558).

    So each such activity is carried as five facts the record states -- the date, the
    provider's type, the athlete's own name for it, minutes and average heart rate --
    plus ``recorded_by`` when the provider stated one, and none it does not: no sport,
    no intensity, no cost. Reading what a 105-minute
    "cardio" at heart rate 133 meant for the week is the coach's (AGENTS.md 4).
    """
    rows: list[dict[str, Any]] = []
    for row in activities:
        day = _activity_date(row)
        if day is None or not (window.window42_start <= day <= window.window42_end):
            continue
        raw_type = row.get("type")
        if _map_activity_sport(raw_type) is not None:
            continue
        moving_time = _safe_float(row.get("moving_time"))
        average_hr = _safe_float(row.get("average_heartrate"))
        rows.append(
            {
                "date": day.isoformat(),
                "provider_type": _activity_type_label(raw_type),
                "name": _session_label(row.get("name")),
                "duration_minutes": (
                    max(1, round(moving_time / 60))
                    if moving_time is not None and moving_time > 0
                    else None
                ),
                "average_hr": average_hr if average_hr is not None and average_hr > 0 else None,
            }
        )
        # The one more fact the record states, carried for attribution (issue #627):
        # a week's totals are read from these rows with no activity_id to join through.
        recorded_by = _recorded_by(row)
        if recorded_by is not None:
            rows[-1]["recorded_by"] = recorded_by
    rows.sort(key=lambda item: (item["date"], item["provider_type"], item["name"] or ""))
    return rows


def _segment_pace_sec_per_km(speed: float | None) -> int | None:
    return round(1000.0 / speed) if speed is not None and speed > 0 else None


def _map_segment(index: int, row: dict[str, Any]) -> dict[str, Any] | None:
    """Map one provider segment, keeping only fields a coach reads.

    The provider returns roughly eighty fields per segment, most of them null for a
    watch that does not measure them (power, lactate, core temperature, ...). Carrying
    them all would bury the four that decide whether a rep hit its target.

    Deliberately not filtered: segments that look like noise. This activity's own
    breakdown carries two 3-metre, 1-second entries, and a rule that drops them is a
    threshold this product would then own. A reader skips them at a glance; a
    hard-coded minimum silently deletes a genuinely short segment one day.
    """
    distance = _safe_float(row.get("distance"))
    moving_time = _safe_float(row.get("moving_time"))
    if distance is None and moving_time is None:
        return None
    average_hr = _safe_float(row.get("average_heartrate"))
    max_hr = _safe_float(row.get("max_heartrate"))
    min_hr = _safe_float(row.get("min_heartrate"))
    raw_type = row.get("type")
    return {
        "index": index,
        # What the provider called it. Not a claim that a WORK segment is the
        # prescribed work: on a real 5x1km this comes back with almost every segment
        # typed WORK, warm-up and recoveries included.
        "provider_type": raw_type if isinstance(raw_type, str) and raw_type else None,
        "distance_m": round(distance, 1) if distance is not None else None,
        "moving_time_sec": int(moving_time) if moving_time is not None else None,
        "average_pace_sec_per_km": _segment_pace_sec_per_km(_safe_float(row.get("average_speed"))),
        "average_hr": average_hr if average_hr is not None and average_hr > 0 else None,
        "max_hr": max_hr if max_hr is not None and max_hr > 0 else None,
        "min_hr": min_hr if min_hr is not None and min_hr > 0 else None,
        "elevation_gain_m": _safe_float(row.get("total_elevation_gain")),
    }


# What a segment keeps once the session is older than the full-detail window. Provider
# label, distance and elapsed time: between them they say how many repetitions were run,
# how long each took and how far each went, which is what a cycle review asks of a
# quality session from week one. Heart rate, pace and elevation are dropped rather than
# rounded -- pace is those two divided, and the rest answer a question nobody asks about
# a session four weeks old (issue #290). Order is the contract: it is written into every
# activity's own `segment_fields`.
SEGMENT_ROW_FIELDS = ("provider_type", "distance_m", "moving_time_sec")


def _fetch_activity_segments(
    activity_id: str, credentials: IntervalsCredentials, *, fetch: Fetcher
) -> list[dict[str, Any]]:
    """Read one activity's segment breakdown. Confirmed fields: type, distance (m),
    moving_time (s), average_speed (m/s), average/max/min_heartrate,
    total_elevation_gain (m), under the ``icu_intervals`` key.

    An activity the provider has not analyzed returns an empty ``icu_intervals``
    list rather than an error, which is why the caller treats that empty list as
    "nothing to report for this activity" and not as a failure. A payload that is
    not an object, or whose ``icu_intervals`` is present as something other than a
    list, is a shape this code no longer understands -- that raises rather than
    impersonating the empty result.
    """
    payload = _get_activity_json(activity_id, "/intervals", credentials, fetch=fetch)
    if not isinstance(payload, dict):
        raise ProviderResponseShapeError(
            "intervals.icu activity intervals did not return a JSON object "
            f"(got {_json_type_name(payload)})"
        )
    if "icu_intervals" not in payload:
        raise ProviderResponseShapeError(
            "intervals.icu activity intervals object has no icu_intervals list"
        )
    rows = payload.get("icu_intervals")
    if not isinstance(rows, list):
        raise ProviderResponseShapeError(
            "intervals.icu activity intervals icu_intervals was not a JSON list "
            f"(got {_json_type_name(rows)})"
        )
    mapped: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        segment = _map_segment(len(mapped), row)
        if segment is not None:
            mapped.append(segment)
    return mapped


def _totals_digest(row: dict[str, Any]) -> str:
    """The activity's own totals, as one key part for what was read out of it.

    Cropping an activity on intervals.icu rewrites its streams and its intervals and
    moves at least one of these three, so a key carrying them makes a cropped activity
    read again rather than answer from what the uncropped one held.
    """
    totals = [row.get("moving_time"), row.get("elapsed_time"), row.get("distance")]
    return hashlib.sha256(json.dumps(totals, sort_keys=True).encode("utf-8")).hexdigest()


# How many days before the build's own date an activity's intervals must be before what
# they were read into is kept between builds. The athlete can re-split an activity's
# intervals by hand on intervals.icu without moving any of its totals, so the totals
# digest cannot see that edit; it is made almost always on the day of the run or the day
# after, so a run older than that is read once, and a newer one every build.
_SEGMENT_CACHE_MIN_AGE_DAYS = 2


def _activity_segments(
    row: dict[str, Any],
    day: dt.date,
    window: BuildWindow,
    credentials: IntervalsCredentials,
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None,
    namespace: str | None,
) -> list[dict[str, Any]]:
    """One activity's mapped segments, from ``cache`` when it holds them for this owner.

    The mapped rows are kept, never the response body, and only a successful read: a
    provider failure raises before anything is stored.
    """
    activity_id = str(row.get("id"))
    usable = (
        cache
        if namespace and (window.window_end - day).days > _SEGMENT_CACHE_MIN_AGE_DAYS
        else None
    )
    key = (namespace or "", activity_id, "segments:" + _totals_digest(row))
    held = usable.get(key) if usable is not None else None
    if held is not None:
        return held[1]
    segments = _fetch_activity_segments(activity_id, credentials, fetch=fetch)
    if usable is not None:
        usable.put(key, "segments", segments)
    return segments


# Intervals' own segmentation of an activity, already carried on the activity row, so
# reading it costs no request: one string per group it collapsed the laps into, shaped
# "{count}x {duration} {average}bpm". Verified 2026-09-13 against the same account's
# /activity/{id}/intervals payloads -- every string was one `icu_groups` entry's count,
# moving_time and average_heartrate, in the same order.
#
# Only the count and the heart rate are read. The duration is skipped on purpose: the
# provider renders 180 seconds as "3m", 92 as "92s" and 119 as "1m59s", so a parser
# that had to agree with all three would break on the next shape it chooses.
_INTERVAL_GROUP = re.compile(r"^(\d+)x .* (\d+)bpm$")

def _above_half_the_ladder(zone: int, bounds: list[Any]) -> bool:
    """Whether a zone sits in the upper half of the athlete's own zone ladder.

    Expressed as a fraction of the ladder rather than as a zone number, because the
    ladder's length is the athlete's setting and not a constant. A fixed "zone 3 or
    above" reads as threshold on the seven bands this account holds and as easy on a
    ten-band one, where it flags an easy run's own auto-laps -- the exact false positive
    this discriminator exists to avoid. Checked against every run this account's
    provider history holds: the two read the same on seven bands, and only this one
    still reads the same on three, five and ten.
    """
    return zone > len(bounds) / 2


def _hr_zone(heart_rate: float | None, bounds: list[Any]) -> int | None:
    """Which of the athlete's own heart-rate zones a figure falls in.

    ``icu_hr_zones`` rides every activity row and holds the zone upper bounds
    ascending, so no zone is defined here -- they are the athlete's, held by the
    provider, and this reads them. Checked against ``icu_groups``' own ``zone`` on four
    of this account's activities on 2026-09-13: every group's zone computed this way
    matched the one the provider returned.
    """
    if heart_rate is None or heart_rate <= 0:
        return None
    for index, bound in enumerate(bounds, start=1):
        limit = _safe_float(bound)
        if limit is None:
            return None
        if heart_rate <= limit:
            return index
    return len(bounds) + 1


def _observed_reps(row: dict[str, Any]) -> bool:
    """Whether the provider's own grouping of this activity holds a repeated effort the
    whole-activity average does not represent.

    ``structured_dates`` beside this reads the plan, so until now a session the plan
    never scheduled could not be read at its own resolution however much structure it
    actually carried. On 2026-09-08 the athlete ran five repetitions off-plan, pace
    falling 5:14 to 4:49/km and heart rate climbing to 175, and the coach read one row:
    51 minutes, 7:38/km, 138 bpm (issue #438). This is the other half of the candidate
    set, and it asks the activity rather than the plan.

    Everything it reads is already on the activity row, so the gate costs no request.
    That is what keeps issue #233's budget closed: the interval endpoint is paid for
    only where this says the average is hiding something.

    A group has to be repeated -- one group is never enough. A continuous run's fastest
    kilometre is one group, and the average already reports what it was; requiring the
    provider to have seen the same effort more than once is what separates reps from a
    hill. A repeated group then qualifies on either of two readings of one fact:

    - it sits in the upper half of the athlete's own zone ladder. Needed alone for a
      session that was hard throughout: 2026-08-14's 5x1000m averaged 155 bpm, so
      nothing in it can sit above the activity average. Read as a fraction of the
      ladder rather than as a zone number -- see ``_above_half_the_ladder``.
    - it sits in a higher zone than the activity average sits in. Needed alone for
      repetitions modest in absolute terms: 2026-08-20's treadmill VO2max repetitions
      averaged 143 bpm, below zone 3, against an activity average of 135.

    Measured over every run this account's provider history holds -- 18 runs,
    2026-08-10 to 2026-09-12, six of them structured -- the two together separate all
    eighteen, and either alone misses one.

    Fail closed. An unparseable group string, an absent zone list, an absent average:
    none of them qualify, so the activity is read exactly as it is without this.
    """
    bounds = row.get("icu_hr_zones")
    groups = row.get("interval_summary")
    if not isinstance(bounds, list) or not bounds or not isinstance(groups, list):
        return False
    activity_zone = _hr_zone(_safe_float(row.get("average_heartrate")), bounds)
    if activity_zone is None:
        return False
    for group in groups:
        if not isinstance(group, str):
            continue
        parsed = _INTERVAL_GROUP.match(group)
        if parsed is None or int(parsed.group(1)) < 2:
            continue
        zone = _hr_zone(float(parsed.group(2)), bounds)
        if zone is None:
            continue
        if _above_half_the_ladder(zone, bounds) or zone > activity_zone:
            return True
    return False


def _build_segment_execution(
    activities: list[dict[str, Any]],
    window: BuildWindow,
    credentials: IntervalsCredentials,
    notes: list[str],
    *,
    fetch: Fetcher,
    structured_dates: frozenset[dt.date],
    cache: StepRowsCache | None = None,
    cache_namespace: str | None = None,
) -> dict[str, Any] | None:
    """Per-segment execution for recent runs, one provider read per activity.

    Scope is deliberately narrow, because this costs one request per activity, and
    every segment it returns is paid for by every later turn of the conversation it
    lands in (AGENTS.md 13):

    - running only. A strength entry carries no segments the provider can return,
      and per-set truth already arrives through ``strength_execution``.
    - two windows, not one, and neither is the 42-day one. Inside 14 days every
      segment is reported in full: the consumer is "how did the last hard session
      go", and that is read from the numbers. Between 14 and 28 days -- one cycle, which is the span a cycle
      review asks about -- the same session comes back as
      ``segment_rows`` -- one row per segment, carrying only what the provider called
      it, how far it went and how long it took. A cycle review on day 26 asks about
      week one, and ``recent_actuals`` cannot answer it: 44 minutes at 6:50/km reads
      the same whether three repetitions were run or five (issue #290). That review
      needs what the repetitions were and whether the same one keeps falling off; it
      does not need every heart rate that made them, and the full shape does not fit
      four weeks of them -- 3,701 characters against 537 for one 20-segment session,
      measured on the budget fixture.
    - runs with repetitions in them, which is either of two things and used to be only
      the first (issue #438). Prescribed: the plan scheduled more than one step that
      day (``structured_dates``, issue #233), matched by date rather than by paired
      event, so a second run on a prescribed-reps day is read too. Observed: the
      provider's own grouping of the activity holds a repeated effort the
      whole-activity average does not represent (``_observed_reps``), which is the only
      way training the plan never scheduled can be read at the resolution it had.
      A run that is neither -- "easy 40 minutes under 140 bpm", run as one continuous
      effort -- is completely stated by the average pace and average heart rate
      ``recent_actuals`` already carries, and comes back from the provider as whatever
      auto-laps the watch cut, which is a reading of nothing.

    Segments are reported exactly as the provider grouped them, in provider order,
    with no attempt to align them to the session's prescribed steps. That alignment
    looks obvious and is not: on 2026-08-14 a prescribed warm-up plus five reps plus a
    cool-down came back as fifteen segments, the warm-up split across two of them, and
    every segment but two typed WORK. Which segments are the work is a reading of the
    numbers, and readings belong to the coach (AGENTS.md 1).

    One activity failing does not fail the build: the others still report, and the
    failure is named in ``unknowns`` rather than looking like an activity with no
    segments.
    """
    candidates = _segment_candidates(activities, window, structured_dates)
    outcomes = _run_reads(
        _segment_reads(candidates, window, credentials, fetch=fetch,
                       cache=cache, cache_namespace=cache_namespace)
    )
    return _finish_segment_execution(candidates, outcomes, window, notes)


def _segment_candidates(
    activities: list[dict[str, Any]],
    window: BuildWindow,
    structured_dates: frozenset[dt.date],
) -> list[tuple[dict[str, Any], dt.date]]:
    """The runs ``_build_segment_execution`` reads, in activity-list order."""
    candidates: list[tuple[dict[str, Any], dt.date]] = []
    for row in activities:
        day = _activity_date(row)
        if day is None or not (window.window28_start <= day <= window.window28_end):
            continue
        if _map_activity_sport(row.get("type")) != "running":
            continue
        if day not in structured_dates and not _observed_reps(row):
            continue
        if not row.get("id"):
            continue
        candidates.append((row, day))
    return candidates


def _segment_reads(
    candidates: list[tuple[dict[str, Any], dt.date]],
    window: BuildWindow,
    credentials: IntervalsCredentials,
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None,
    cache_namespace: str | None,
) -> list[_Read]:
    return [
        _Read(
            run=lambda row=row, day=day: _activity_segments(
                row, day, window, credentials, fetch=fetch,
                cache=cache, namespace=cache_namespace,
            ),
            fails_build=_fails_optional,
        )
        for row, day in candidates
    ]


def _finish_segment_execution(
    candidates: list[tuple[dict[str, Any], dt.date]],
    outcomes: list[tuple[bool, Any]],
    window: BuildWindow,
    notes: list[str],
) -> dict[str, Any] | None:
    entries: list[dict[str, Any]] = []
    failed = 0
    permission_denied = 0
    shape_failed = 0
    for (row, day), (ok, segments) in zip(candidates, outcomes):
        raw_id = row.get("id")
        if not ok:
            if isinstance(segments, ProviderPermissionError):
                permission_denied += 1
            elif isinstance(segments, ProviderResponseShapeError):
                shape_failed += 1
            else:
                failed += 1
            continue
        if not segments:
            continue
        entry = {
            "activity_id": f"intervals:{raw_id}",
            "date": day.isoformat(),
            "sport": "running",
            # Repeated from the same activity's `recent_actuals` row rather than
            # left to be looked up there. This group is where the per-repetition
            # paces are, so it is where the kind of number they are has to be
            # legible; a reader who has to join two groups to find out is a reader
            # who will compare them to a prescribed pace without joining.
            "recorded_indoors": _recorded_indoors(row),
        }
        if day >= window.window14_start:
            entry["segments"] = segments
        else:
            # The same segments, in the same provider order, minus the fields a
            # four-week-old session is not reviewed on. `segment_fields` travels with
            # the rows rather than being implied by position alone, so the group stays
            # readable without this file open beside it.
            entry["segment_fields"] = list(SEGMENT_ROW_FIELDS)
            entry["segment_rows"] = [
                [segment.get(field) for field in SEGMENT_ROW_FIELDS]
                for segment in segments
            ]
        entries.append(entry)
    if failed:
        notes.append(f"segment_execution: {failed} activity segment read(s) failed")
    if permission_denied:
        notes.append(
            f"segment_execution: {permission_denied} activity segment read(s) "
            "permission denied"
        )
    if shape_failed:
        notes.append(
            f"segment_execution: {shape_failed} activity segment read(s) had an "
            "unsupported provider response shape"
        )
    if not entries:
        return None
    entries.sort(key=lambda item: (item["date"], item["activity_id"]))
    return {
        "source": SOURCE_NAME,
        # Stated, not implied: a run outside this window was never read for segments,
        # which is a different fact from a run that was read and had none. The same
        # holds one level finer for a run inside it that neither the plan nor the
        # provider's own grouping put repetitions in -- see the docstring; the coach
        # reads that run in recent_actuals.
        "window_start": window.window28_start.isoformat(),
        "window_end": window.window28_end.isoformat(),
        # Where the full shape stops and `segment_rows` begins. Without it, an
        # activity carrying rows reads as an activity whose heart rates the provider
        # did not return, which is a different fact and a worse one to act on.
        "full_detail_start": window.window14_start.isoformat(),
        "activities": entries,
    }


# --------------------------------------------------------------------------------------
# Within-session drift
#
# Everything above reports a session as one row of averages. A session's average is
# blind to the one thing that separates two sessions of identical duration: what
# happened between the start and the end. Two cases the averages cannot answer, both
# probed live on 2026-08-28 against the real account:
#
#   A run whose pace fell 2.6% while heart rate rose 4.3% and step length and ground
#   contact time held to within 1%. Cost paid by the circulation, not the legs -- but
#   the coach reads only "average 134 bpm at 8:23/km" and cannot see either half.
#
#   Two strength sessions the coach currently reads as the same seventy-odd minutes at
#   the same load. One went from 163s rest to 86s while set length went 26s to 62s; the
#   other went 163s to 142s while set length went 42s to 25s. Opposite sessions, one
#   summary.
#
# So what is carried here is the first third against the last third, and nothing else.
# No verdict, no threshold, no cause: whether a drift is heat, fatigue, or the session
# being built that way is the coach's reading (AGENTS.md 1, 11).
# --------------------------------------------------------------------------------------

# One provider request per activity, and the payload is the whole session, so these are
# the most expensive reads this module makes. Both are capped, both caps report what they
# dropped rather than silently truncating, and both are confined to the 14-day window --
# the consumer is "how did the last two weeks actually go", not a trend.
#
# Three, and the number is what the budget left rather than what training would pick.
# The question these answer is how the recent sessions ran, which is asked of this week
# far more often than the one before it, so the newest sessions are the ones worth the
# characters: `run_drift` rides in the `today` read, which every daily turn pays. Three
# covers most of a week at this athlete's frequency, and names every session it drops
# in unknowns, which is what keeps a capped read from looking like a quiet fortnight.
_MAX_DRIFT_ACTIVITIES = 3
_MAX_SET_STRUCTURE_ACTIVITIES = 3

# Request only the drift series and, when advertised, time for the HR ceiling comparison.
# Heart rate and speed are the pair that says whether cost rose while output fell; step
# cadence and ground contact time are what separates a circulatory cost from a mechanical
# one. Anything the device did not record simply comes back absent.
#
# Step length is deliberately not among them: speed is cadence times step length, so a
# pace and a cadence already state it (504 s/km at 73 gives 815 mm, against 812 measured
# on the real account). Carrying it would spend characters on a value the two beside it
# determine -- and the budget is finite, so a derivable field is the first to go.
#
# Cadence earns its place by being the only one of the three an athlete can act on
# mid-run. Speed is cadence times step length, so a slower last third is one or the
# other giving way -- and "take quicker steps" is an instruction a runner can follow,
# while step length and ground contact time are measured consequences, not moves. On
# the real account on 2026-08-29, every one of the three runs that slowed lost more
# cadence than step length (one lost 2.1% cadence against 0.3% step length), so without
# this series the coach sees a run give way and cannot say what gave.
_DRIFT_STREAM_TYPES = ("heartrate", "velocity_smooth", "cadence", "stance_time")

# Below a quarter of an hour there is no drift to read: a heat or fatigue cost needs time
# to develop, and thirds of a ten-minute run differ by warm-up, not by anything the coach
# would act on. Samples are one per second on this device.
_MIN_DRIFT_SAMPLES = 900


def _get_activity_bytes(
    activity_id: str, path: str, credentials: IntervalsCredentials, *, fetch: Fetcher
) -> bytes:
    """Read one per-activity resource that is not JSON, and return it unparsed.

    Used for the original uploaded file. The bytes are handed straight to a reader
    that returns a handful of integers and drops them; nothing here or downstream
    stores the file (AGENTS.md 2).
    """
    url = ACTIVITY_URL.format(activity_id=activity_id) + path
    return _fetch_with_retry(url, credentials, fetch=fetch)


def _thirds_mean(values: list[float]) -> tuple[float, float] | None:
    """Mean of the first and last third, or ``None`` when the series is too short.

    Three is the smallest length at which the two ends are disjoint. Shorter than
    that and both ends would read the same samples, so any difference between them
    would be an artefact of the arithmetic.
    """
    if len(values) < 3:
        return None
    size = len(values) // 3
    return sum(values[:size]) / size, sum(values[-size:]) / size


def _numeric_samples(stream: Any) -> list[float]:
    """The numeric samples of one stream, with gaps dropped rather than zeroed.

    A paused or unrecorded second arrives as ``null``. Reading it as 0 would drag an
    average toward a value the athlete never produced, which is the conversion
    AGENTS.md 3 forbids.
    """
    if not isinstance(stream, list):
        return []
    return [
        float(sample)
        for sample in stream
        if isinstance(sample, (int, float)) and not isinstance(sample, bool)
    ]


def _fetch_activity_streams(
    activity_id: str, credentials: IntervalsCredentials, *, fetch: Fetcher, with_time: bool
) -> dict[str, list[Any]] | None:
    """Read the named per-sample series for one activity, keyed by stream type.

    ``None`` when the body is not a list, which reads the same as no series at all to
    the caller but is not kept between builds.
    """
    types = (*_DRIFT_STREAM_TYPES, "time") if with_time else _DRIFT_STREAM_TYPES
    query = "/streams?types=" + ",".join(types)
    payload = _get_activity_json(activity_id, query, credentials, fetch=fetch)
    if not isinstance(payload, list):
        return None
    streams: dict[str, list[Any]] = {}
    for row in payload:
        if not isinstance(row, dict):
            continue
        name = row.get("type")
        data = row.get("data")
        if isinstance(name, str) and isinstance(data, list):
            streams[name] = data
    return streams


def _drift_ends(streams: dict[str, list[Any]]) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The four measurements at each end of the run, or ``None`` if it is too short.

    Every series is thirded on its own samples rather than on a shared index. A device
    that recorded ground contact time for only part of a run still reports the part it
    has, and a series it never recorded is simply absent from both ends -- neither is
    filled in, and neither costs the other three their reading.
    """
    heart_rate = _numeric_samples(streams.get("heartrate"))
    if len(heart_rate) < _MIN_DRIFT_SAMPLES:
        return None

    first: dict[str, Any] = {}
    last: dict[str, Any] = {}

    def carry(key: str, ends: tuple[float, float] | None, convert) -> None:
        if ends is None:
            return
        start, finish = convert(ends[0]), convert(ends[1])
        if start is None or finish is None:
            return
        first[key], last[key] = start, finish

    carry("average_hr", _thirds_mean(heart_rate), lambda value: round(value))
    carry(
        "average_pace_sec_per_km",
        _thirds_mean([sample for sample in _numeric_samples(streams.get("velocity_smooth")) if sample > 0]),
        _segment_pace_sec_per_km,
    )
    carry("average_cadence_spm", _thirds_mean(_numeric_samples(streams.get("cadence"))), lambda value: round(value))
    carry("stance_time_ms", _thirds_mean(_numeric_samples(streams.get("stance_time"))), lambda value: round(value))

    if "average_hr" not in first:
        return None
    return first, last


def _heart_rate_seconds(streams: dict[str, list[Any]]) -> dict[int, int]:
    """Count seconds at a recorded bpm without interpolating across gaps."""
    times = streams.get("time", [])
    rates = streams.get("heartrate", [])
    if len(times) != len(rates) or any(type(t) is not int or t < 0 for t in times):
        return {}

    seconds: dict[int, int] = {}
    for start, end, rate in zip(times, times[1:], rates):
        if end <= start:
            return {}
        if end == start + 1 and type(rate) is int and rate > 0:
            seconds[rate] = seconds.get(rate, 0) + 1
    return seconds


@dataclass(frozen=True)
class _RunStreamSummary:
    ends: tuple[dict[str, Any], dict[str, Any]] | None
    heart_rate_seconds: dict[int, int]


def _activity_run_stream_summary(
    activity_id: str,
    row: dict[str, Any],
    credentials: IntervalsCredentials,
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None,
    namespace: str | None,
) -> _RunStreamSummary | None:
    """Keep both derived readings in the owner's cache and discard the streams."""
    usable = cache if namespace else None
    stream_types = row.get("stream_types")
    with_time = isinstance(stream_types, list) and "time" in stream_types
    key = (namespace or "", activity_id, f"drift:{with_time}:" + _totals_digest(row))
    held = usable.get(key) if usable is not None else None
    if held is not None:
        return held[1]
    streams = _fetch_activity_streams(activity_id, credentials, fetch=fetch, with_time=with_time)
    if streams is None:
        return None
    summary = _RunStreamSummary(_drift_ends(streams), _heart_rate_seconds(streams))
    # An advertised time stream that did not arrive can still appear on the next read.
    if usable is not None and (
        summary.heart_rate_seconds
        or (not with_time and _numeric_samples(streams.get("heartrate")))
    ):
        usable.put(key, "drift", summary)
    return summary


def _build_run_drift(
    activities: list[dict[str, Any]],
    window: BuildWindow,
    credentials: IntervalsCredentials,
    notes: list[str],
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None = None,
    cache_namespace: str | None = None,
) -> dict[str, Any] | None:
    """First third against last third for recent runs, one provider read each.

    Every run in the 14-day window is eligible, not only the structured ones that
    ``segment_execution`` reads. The case this answers is loudest on an easy run:
    a steady effort is exactly where a rising heart rate at a falling pace means
    something, and where the session's own average hides it completely.
    """
    candidates, dropped = _drift_candidates(activities, window)
    outcomes = _run_reads(
        _drift_reads(candidates, credentials, fetch=fetch,
                     cache=cache, cache_namespace=cache_namespace)
    )
    return _finish_run_drift(candidates, dropped, outcomes, window, notes)


def _drift_candidates(
    activities: list[dict[str, Any]], window: BuildWindow
) -> tuple[list[tuple[dt.date, str, dict[str, Any]]], int]:
    """The newest runs ``_build_run_drift`` reads, newest first, and how many it drops."""
    candidates: list[tuple[dt.date, str, dict[str, Any]]] = []
    for row in activities:
        day = _activity_date(row)
        if day is None or not (window.window14_start <= day <= window.window14_end):
            continue
        if _map_activity_sport(row.get("type")) != "running":
            continue
        raw_id = row.get("id")
        if raw_id:
            candidates.append((day, str(raw_id), row))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    dropped = max(0, len(candidates) - _MAX_DRIFT_ACTIVITIES)
    return candidates[:_MAX_DRIFT_ACTIVITIES], dropped


def _drift_reads(
    candidates: list[tuple[dt.date, str, dict[str, Any]]],
    credentials: IntervalsCredentials,
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None,
    cache_namespace: str | None,
) -> list[_Read]:
    return [
        _Read(
            run=lambda activity_id=activity_id, row=row: _activity_run_stream_summary(
                activity_id, row, credentials, fetch=fetch,
                cache=cache, namespace=cache_namespace,
            ),
            fails_build=_fails_optional,
        )
        for _, activity_id, row in candidates
    ]


def _finish_run_drift(
    candidates: list[tuple[dt.date, str, dict[str, Any]]],
    dropped: int,
    outcomes: list[tuple[bool, Any]],
    window: BuildWindow,
    notes: list[str],
) -> dict[str, Any] | None:
    if dropped:
        # Named, never silent: a capped read that reports nothing reads exactly like a
        # window in which the athlete ran six times.
        notes.append(f"run_drift: {dropped} older run(s) in the window were not read")

    entries: list[dict[str, Any]] = []
    failed = 0
    for (day, activity_id, _), (ok, summary) in zip(candidates, outcomes):
        if not ok:
            failed += 1
            continue
        if summary is None or summary.ends is None:
            continue
        first, last = summary.ends
        entries.append(
            {
                "activity_id": f"intervals:{activity_id}",
                "date": day.isoformat(),
                "first_third": first,
                "last_third": last,
            }
        )

    if failed:
        notes.append(f"run_drift: {failed} activity stream read(s) failed")
    if not entries:
        return None
    entries.sort(key=lambda item: (item["date"], item["activity_id"]))
    return {
        "source": SOURCE_NAME,
        "window_start": window.window14_start.isoformat(),
        "window_end": window.window14_end.isoformat(),
        "activities": entries,
    }


def _build_set_structure(
    activities: list[dict[str, Any]],
    window: BuildWindow,
    credentials: IntervalsCredentials,
    notes: list[str],
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None = None,
    cache_namespace: str | None = None,
) -> dict[str, Any] | None:
    """Set structure for recent strength sessions, read out of the original upload.

    This is the only field in this module that does not come from a provider-parsed
    value. Intervals stores the file the watch uploaded and parses none of its set
    messages, so the activity endpoint has no set count, no set length and no rest at
    all -- see ``fit_sets`` for what was probed and what is deliberately left behind.

    A session whose file cannot be parsed is reported as a failure in ``unknowns``
    rather than as a session with no sets, because those are different facts: the
    second one is what a strength activity started but never stepped through looks
    like, and it legitimately returns nothing.
    """
    candidates, dropped = _set_structure_candidates(activities, window)
    outcomes = _run_reads(
        _set_structure_reads(candidates, credentials, fetch=fetch,
                             cache=cache, cache_namespace=cache_namespace)
    )
    return _finish_set_structure(candidates, dropped, outcomes, window, notes)


def _set_structure_candidates(
    activities: list[dict[str, Any]], window: BuildWindow
) -> tuple[list[tuple[dt.date, str]], int]:
    """The newest strength sessions ``_build_set_structure`` reads, and how many it drops."""
    candidates: list[tuple[dt.date, str]] = []
    for row in activities:
        day = _activity_date(row)
        if day is None or not (window.window14_start <= day <= window.window14_end):
            continue
        if _map_activity_sport(row.get("type")) != "strength":
            continue
        raw_id = row.get("id")
        if raw_id:
            candidates.append((day, str(raw_id)))

    candidates.sort(reverse=True)
    dropped = max(0, len(candidates) - _MAX_SET_STRUCTURE_ACTIVITIES)
    return candidates[:_MAX_SET_STRUCTURE_ACTIVITIES], dropped


def _session_sets(
    activity_id: str,
    credentials: IntervalsCredentials,
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None,
    cache_namespace: str | None,
) -> tuple[str, Any]:
    """``("summary", summary-or-None)`` or ``("unparsed", None)`` for one strength file.

    A finished strength session's file does not change either, so the gateway keeps what
    it was read into beside the structured runs' rows (issue #575): a summary, never the
    file. A provider failure raises and is not kept.
    """
    usable = cache if cache_namespace else None
    key = (cache_namespace or "", activity_id, "set_structure")
    held = usable.get(key) if usable is not None else None
    if held is not None:
        return held
    payload = _get_activity_bytes(activity_id, "/file", credentials, fetch=fetch)
    try:
        held = ("summary", summarise_sets(payload))
    except FitParseError:
        held = ("unparsed", None)
    # Only a summary is kept: a file that held no sets or could not be parsed may have
    # been a truncated download, so the next build asks again.
    if usable is not None and held[1] is not None:
        usable.put(key, *held)
    return held


def _set_structure_reads(
    candidates: list[tuple[dt.date, str]],
    credentials: IntervalsCredentials,
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None,
    cache_namespace: str | None,
) -> list[_Read]:
    return [
        _Read(
            run=lambda activity_id=activity_id: _session_sets(
                activity_id, credentials, fetch=fetch,
                cache=cache, cache_namespace=cache_namespace,
            ),
            fails_build=_fails_optional,
        )
        for _, activity_id in candidates
    ]


def _finish_set_structure(
    candidates: list[tuple[dt.date, str]],
    dropped: int,
    outcomes: list[tuple[bool, Any]],
    window: BuildWindow,
    notes: list[str],
) -> dict[str, Any] | None:
    if dropped:
        notes.append(
            f"set_structure: {dropped} older strength session(s) in the window were not read"
        )

    entries: list[dict[str, Any]] = []
    failed = 0
    for (day, activity_id), (ok, held) in zip(candidates, outcomes):
        if not ok:
            failed += 1
            continue
        kind, summary = held
        if kind == "unparsed":
            failed += 1
            continue
        if summary is None:
            continue
        entries.append(
            {
                "activity_id": f"intervals:{activity_id}",
                "date": day.isoformat(),
                **summary,
            }
        )

    if failed:
        notes.append(f"set_structure: {failed} strength file read(s) failed")
    if not entries:
        return None
    entries.sort(key=lambda item: (item["date"], item["activity_id"]))
    return {
        "source": SOURCE_NAME,
        "window_start": window.window14_start.isoformat(),
        "window_end": window.window14_end.isoformat(),
        "activities": entries,
    }


def _steps_digest(steps: list[dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(steps, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


class StepRowsCache:
    """What per-activity reads were reduced to, kept in memory between builds.

    Four kinds, each under its own tag: a structured run's aligned step rows and a
    strength session's set summary (both read out of the original file), a run's drift
    ends and observed seconds per bpm (out of its streams), and a run's mapped segments.

    Held by the long-lived gateway (issue #575), so a conversation's second and third
    build do not read the same activities again. A finished activity's file does not
    change and the rows depend only on it and on the session's steps, so the key is the
    owner (the owner's store, as the gateway names it), the activity and a digest of the
    steps: a plan revision that rewrites a session's steps is aligned again, and one
    process serving many athletes never hands one owner's rows to another. Streams and
    intervals do change when the athlete crops an activity, so their tags carry a digest
    of the activity's totals; intervals can also be re-split by hand without moving any
    total, so those are kept only for activities old enough that the athlete has
    stopped editing them (``_SEGMENT_CACHE_MIN_AGE_DAYS``). Only what a read was reduced
    to is kept -- never a file or a stream, which are parsed and dropped (AGENTS.md 2),
    and never a reason it could not be read, since a truncated download or an error
    page reads the same way, so the next build reads again. Nothing is written to disk
    or to the owner store, and nothing is kept without the owner's namespace -- every
    hosted token reads as athlete "0".
    """

    # Twenty-four hours, and not longer, although nothing it holds goes stale: the key
    # carries the session's steps or the activity's totals, and a finished activity's
    # original file does not change (a re-upload is a new activity). The bound is the
    # other property -- how long a deleted account's rows may stay in this process.
    # Deletion runs in another process (`delete-owner`), so it cannot reach this memory;
    # from the deletion on the rows are unreachable, because the key's owner store is gone
    # and a returning athlete gets a new one, and once a day has passed they are removed by
    # the next read or write of this cache, whichever owner it is for. The cost is one cold
    # build per athlete per day.
    #
    # The entry bound is how many owners stay warm, not a memory figure. At two kinds,
    # each at most three activities a build, an owner held at most 6 entries and 512 kept
    # about 85 owners warm. At four kinds an owner holds at most 3 step rows + 3 set
    # summaries + 3 drift ends + its segmented runs: every run of the 28-day window the
    # plan structured or the provider grouped into repetitions and older than two days --
    # about 12 for an athlete running three quality sessions a week. That is 21 entries,
    # 24 with a plan revision's or a crop's superseded keys still held, so the same ~85
    # owners need 85 * 24 = 2040, and the bound is 2048. Each entry is a few kilobytes of
    # rounded numbers at most (a 20-segment session is under 4 KB), so the bound holds the
    # process to single-digit megabytes.
    def __init__(
        self,
        *,
        ttl_seconds: float = 24 * 60 * 60,
        max_entries: int = 2048,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._max = max_entries
        self._clock = clock
        self._entries: collections.OrderedDict[tuple[str, str, str], tuple[float, str, Any]] = (
            collections.OrderedDict()
        )
        self._lock = threading.Lock()

    def _sweep(self, now: float) -> None:
        # Every expired entry, on every read and write, not only the one asked for: rows
        # of an owner nobody asks for again leave at the next use of this cache.
        for stale in [k for k, (stored_at, _, _) in self._entries.items() if now - stored_at > self._ttl]:
            del self._entries[stale]

    def get(self, key: tuple[str, str, str]) -> tuple[str, Any] | None:
        with self._lock:
            self._sweep(self._clock())
            held = self._entries.get(key)
            if held is None:
                return None
            _, kind, value = held
            self._entries.move_to_end(key)
            return kind, copy.deepcopy(value)

    def put(self, key: tuple[str, str, str], kind: str, value: Any) -> None:
        with self._lock:
            now = self._clock()
            self._sweep(now)
            self._entries[key] = (now, kind, copy.deepcopy(value))
            self._entries.move_to_end(key)
            while len(self._entries) > self._max:
                self._entries.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def _aligned_steps(
    activity_id: str,
    steps: list[dict[str, Any]],
    credentials: IntervalsCredentials,
    *,
    fetch: Fetcher,
    cache: StepRowsCache | None,
    namespace: str | None = None,
) -> tuple[str, Any]:
    """``("rows", steps)``, or why there are none: ``("no_index", None)``,
    ``("unparsed", None)`` or ``("unreadable", observed)``. A provider failure raises
    ``ContextBuildError`` and is not remembered."""
    usable = cache if namespace else None
    key = (namespace or "", activity_id, _steps_digest(steps))
    held = usable.get(key) if usable is not None else None
    if held is not None:
        return held
    payload = _get_activity_bytes(activity_id, "/file", credentials, fetch=fetch)
    try:
        aligned = steps_from_laps(payload, steps)
        outcome: tuple[str, Any] = (
            ("no_index", None)
            if aligned is None
            else ("rows", {"steps": aligned, "after_workout": laps_after_workout(payload)})
        )
    except FitParseError:
        outcome = ("unparsed", None)
    except StepsUnreadable as exc:
        outcome = ("unreadable", exc.observed)
    if usable is not None and outcome[0] == "rows":
        usable.put(key, *outcome)
    return outcome


# How many structured runs `step_execution` reads. Each is one original-file download
# the first time a build reads it; the gateway keeps what an alignment read
# (`StepRowsCache`), so later builds of the same owner download it again only once that
# expires, while the CLI, which keeps nothing between builds, downloads it every build.
# Three is what the planning reads were agreed to carry: the last three sessions a next
# one is prescribed from (#575).
_MAX_STEP_SESSIONS = 3


_STEP_BUDGET_REASON = "not read: the provider's request budget ran out"


def _build_step_execution(
    activities: list[dict[str, Any]],
    recent_actuals: list[dict[str, Any]],
    window: BuildWindow,
    credentials: IntervalsCredentials,
    notes: list[str],
    *,
    fetch: Fetcher,
    match_pool: list[dict[str, Any]],
    confirmed_matches: list[dict[str, str]] | None,
    earlier_sessions: list[dict[str, Any]],
    cycle_start: str | None,
    segmented_ids: frozenset[str],
    step_cache: StepRowsCache | None = None,
    cache_namespace: str | None = None,
) -> dict[str, Any]:
    """Every step of the most recent structured runs, aligned to their prescription.

    Up to three runs, newest first, inside the provider's activity window: each one
    attached to a session ``structured_run_steps`` accepts -- any repeat block, or more
    than one step with one whose target is not open. A session of the current
    cycle is attached by this build's reconciliation -- provider pairing, the
    ownership rule or the athlete's confirmation, never the calendar date alone. A
    session of an earlier cycle reads the activity the chain recorded for it while its
    cycle was current, and is matched now only when the chain records nothing
    (``earlier_cycle_attachments``); each session says which. Each is read out of its
    original upload (``fit_laps``), one download unless ``step_cache`` already holds the
    alignment for this owner.

    ``sessions`` and ``unreadable`` both empty means the window held no attached
    structured run. Every other one is in one of them: an attached run whose file reads
    as no steps, a run the chain recorded that is no longer in this read, and the runs
    left when the provider's request budget runs out are named in ``unreadable`` and in
    ``unknowns``, which points at ``segment_execution`` only when that field holds the
    run. The result
    is validated here, so an optional read that produced something the contract refuses
    is reported as unreadable rather than failing the whole context.
    """
    group: dict[str, Any] = {
        "source": SOURCE_NAME,
        "window_start": window.window42_start.isoformat(),
        "window_end": window.window42_end.isoformat(),
        "row_fields": list(STEP_ROW_FIELDS),
        "sessions": [],
        "unreadable": [],
    }
    rows = {str(row.get("id")): row for row in activities if row.get("id")}
    candidates: dict[str, tuple[dt.date, str, dict[str, Any], str | None, str]] = {}

    def offer(actual: dict[str, Any], session: dict[str, Any] | None, cycle: str | None, source: str) -> None:
        steps = structured_run_steps(session)
        raw_id = str(actual.get("activity_id") or "").removeprefix("intervals:")
        row = rows.get(raw_id)
        if steps is None or row is None or raw_id in candidates:
            return
        day = _activity_date(row)
        if day is None or not (window.window42_start <= day <= window.window42_end):
            return
        candidates[raw_id] = (day, str(row.get("start_date_local") or ""), session, cycle, source)

    if match_pool:
        sessions = {
            session.get("session_id"): session for session in match_pool if isinstance(session, dict)
        }
        for actual in strongly_attached_actuals(recent_actuals, match_pool, confirmed_matches):
            offer(actual, sessions.get(actual.get("planned_session_id")), cycle_start, "reconciled")
    entries = {
        (entry["cycle_start"], entry["session"].get("session_id")): entry for entry in earlier_sessions
    }
    gone: list[dict[str, Any]] = []
    for key, (actual, source) in earlier_cycle_attachments(recent_actuals, earlier_sessions).items():
        if actual is not None:
            offer(actual, entries[key]["session"], key[0], source)
            continue
        # Recorded, and not in this read: nothing to download, and not nothing attached.
        session = entries[key]["session"]
        day = session.get("scheduled_date")
        if structured_run_steps(session) is not None and isinstance(day, str) and (
            window.window42_start.isoformat() <= day <= window.window42_end.isoformat()
        ):
            gone.append({
                "activity_id": entries[key]["recorded_activity_id"],
                "date": day,
                "planned_session_id": session.get("session_id"),
                "reason": "its recorded activity is not in this read",
            })

    newest = sorted(candidates.items(), key=lambda item: (item[1][0], item[1][1], item[0]), reverse=True)
    for activity_id, (day, _, session, cycle, source) in newest[:_MAX_STEP_SESSIONS]:
        label = f"step_execution: the structured run intervals:{activity_id} on {day.isoformat()}"
        fallback = (
            "; its segments are in segment_execution"
            if f"intervals:{activity_id}" in segmented_ids
            else ""
        )

        def unreadable(reason: str) -> None:
            notes.append(f"{label}: {reason}{fallback}")
            group["unreadable"].append({
                "activity_id": f"intervals:{activity_id}",
                "date": day.isoformat(),
                "planned_session_id": session.get("session_id"),
                "reason": reason,
            })

        try:
            kind, blocks = _aligned_steps(
                activity_id, structured_run_steps(session) or [], credentials,
                fetch=fetch, cache=step_cache, namespace=cache_namespace,
            )
        except ProviderBudgetExhaustedError:
            # The shared request budget ran out after every required read succeeded. This
            # optional read gives way: this run and the older ones are named, and the
            # build goes on rather than spending more of a pool that is already empty.
            remaining = [item for item in newest[:_MAX_STEP_SESSIONS] if item[0] not in
                         {entry["activity_id"].removeprefix("intervals:") for entry in group["sessions"]}
                         and item[0] not in {entry["activity_id"].removeprefix("intervals:") for entry in group["unreadable"]}]
            for skipped_id, (skipped_day, _, skipped_session, _, _) in remaining:
                notes.append(
                    f"step_execution: the structured run intervals:{skipped_id} on "
                    f"{skipped_day.isoformat()}: not read, the provider's request budget ran out"
                )
                group["unreadable"].append({
                    "activity_id": f"intervals:{skipped_id}",
                    "date": skipped_day.isoformat(),
                    "planned_session_id": skipped_session.get("session_id"),
                    "reason": _STEP_BUDGET_REASON,
                })
            break
        except ContextBuildError as exc:
            _propagate_required_provider_error(exc)
            unreadable("its original file could not be read")
            continue
        if kind == "unparsed":
            unreadable("its original file could not be parsed")
            continue
        if kind == "unreadable":
            unreadable(blocks)
            continue
        if kind == "no_index":
            unreadable("no lap carries a workout step")
            continue
        entry = {
            "activity_id": f"intervals:{activity_id}",
            "date": day.isoformat(),
            "planned_session_id": session.get("session_id"),
            "label": session.get("label"),
            "cycle_start": cycle,
            "activity_source": source,
            "recorded_indoors": _recorded_indoors(rows[activity_id]),
            "steps": blocks["steps"],
            "after_workout": blocks["after_workout"],
        }
        errors: list[str] = []
        _validate_step_execution({**group, "sessions": [entry]}, "step_execution", errors)
        if errors:
            unreadable("its laps could not be read by step")
            continue
        group["sessions"].append(entry)
    for item in sorted(gone, key=lambda row: row["date"], reverse=True):
        notes.append(
            f"step_execution: the structured run {item['activity_id']} on {item['date']}: "
            f"{item['reason']}"
        )
        group["unreadable"].append(item)
    group["unreadable"].sort(key=lambda row: row["date"], reverse=True)
    return group


_RECOVERY_FIELDS = ("sleepScore", "hrv", "restingHR")


def _wellness_field_values(
    wellness: list[dict[str, Any]], window: BuildWindow, field: str,
    *, start: dt.date | None = None,
) -> dict[dt.date, float]:
    """Real values of one wellness field, by date, inside the 7-day coverage window.

    ``start`` overrides that span for the one reader whose question is about the whole
    read rather than the trend window: freshness grades what the request actually
    returned, and the request now covers the cycle window (issue #358).

    0 is a sentinel, not a measurement -- no living athlete has a resting HR, HRV, or
    sleep score of zero, so 0 must never count as evidence. Factored out (issue #95) so
    every reader of a field -- freshness grading, coverage counts, ``last_observed``, and
    trend calculation -- shares one answer to "does this day carry a real value" instead
    of each re-deriving it and risking disagreement: before this, freshness and
    coverage/trends each scanned wellness rows separately, and only a shared comment
    kept their "0 is a sentinel" handling in sync.
    """
    values: dict[dt.date, float] = {}
    first = start if start is not None else window.window_start
    for row in wellness:
        day = _wellness_date(row)
        if day is None or not (first <= day <= window.window_end):
            continue
        value = _safe_float(row.get(field))
        if value is not None and value > 0:
            values[day] = value
    return values


# Provider key -> `recovery_signals_day` key. Intervals carries raw RMSSD in ms and no
# Garmin-derived status, average or score, so only these four of that shape's fields can
# ever be filled from this source; every other key stays absent, which the shape reads as
# not observed rather than as a zero.
_RECOVERY_DAY_FIELDS = (
    ("sleepScore", "sleep_score"),
    ("sleepSecs", "sleep_duration_sec"),
    ("hrv", "hrv_last_night_ms"),
    ("restingHR", "resting_hr_bpm"),
)


def _recovery_days(
    wellness: list[dict[str, Any]], window: BuildWindow
) -> list[dict[str, Any]]:
    """Every day in the cycle window that carries at least one real recovery value.

    The values themselves, in the same per-day shape a local health database and a client
    upload already produce, so one container holds all three origins and the coach reads
    one thing. Nothing here is graded, averaged or compared: the trend and coverage
    readings above are computed separately and still over their own 7-day window.

    A day with no real value is omitted rather than written as a row of nulls -- the
    wellness endpoint returns a row for every date whether or not anything was measured,
    and a padded row would report an unmeasured day as an observed one. "Real" is
    ``_wellness_field_values``'s rule: 0 is a sentinel, never a measurement.
    """
    days: dict[dt.date, dict[str, Any]] = {}
    for row in wellness:
        day = _wellness_date(row)
        # One cycle, matching the stated readings this group is merged with (issue #364)
        # and the span a review asks about. The read itself still covers the whole
        # request -- freshness grades what came back, not what is handed on -- and the
        # rows past a cycle are what the context ceiling cannot afford: six weeks of them
        # beside a week's upload measured 220 characters past it.
        if day is None or not (window.window28_start <= day <= window.window_end):
            continue
        readings = {
            key: value
            for source_key, key in _RECOVERY_DAY_FIELDS
            if (value := _safe_float(row.get(source_key))) is not None and value > 0
        }
        if readings:
            days[day] = {"date": day.isoformat(), **readings}
    return [days[day] for day in sorted(days)]


def _last_observed_iso(values: dict[dt.date, float]) -> str | None:
    """The latest date in a per-day value mapping, as an ISO string, or None if empty."""
    return max(values).isoformat() if values else None


def _recovery_freshness(wellness: list[dict[str, Any]], window: BuildWindow) -> str:
    """Grade the wellness feed's recency -- a mechanical fact, not a coaching judgment.

    The wellness endpoint returns a row for a day even when nothing was measured (every
    field null), so a successful GET -- and even a recent row date -- proves nothing
    about recovery evidence. What this grade reports instead is how current the newest
    observed *signal* value is, per field (see ``_wellness_field_values``):

      - no field has any real value anywhere in the window        -> "failed"
      - some field's latest real value is <=1 day old (vs window_end) -> "fresh"
      - some field has a real value, but none of them that recent -> "stale"

    That is the whole grade. Before issue #95 this function also decided whether a
    single current signal was *enough* to lean on -- a "partial" tier sitting between
    stale and fresh -- which is a training judgment, and the deterministic layer is the
    wrong place for it: the model had no per-signal dates anywhere in the context to make
    that call itself. Sufficiency is the coach's judgment now, read from ``coverage``
    (each signal's ``observed_days`` and ``last_observed``, both per issue #95) and
    ``recovery_trends`` (per-signal direction) -- both carry the per-signal detail this
    field deliberately discards.
    """
    latest_dates: list[dt.date] = []
    for field in _RECOVERY_FIELDS:
        # The whole span the request covered, not the trend window inside it. Grading
        # "failed" -- no real value anywhere -- off seven days while the response carried
        # six weeks said the feed was empty in the same context that showed thirty days of
        # readings (issue #358). "fresh" is unchanged, still the newest value being at most
        # a day old; what moves is that a feed with values but none of them recent now
        # grades "stale", which is what that tier has always meant.
        values = _wellness_field_values(
            wellness, window, field, start=window.window42_start
        )
        if values:
            latest_dates.append(max(values))
    if not latest_dates:
        return "failed"
    if any((window.window_end - day).days <= 1 for day in latest_dates):
        return "fresh"
    return "stale"


def _build_recovery_domain(
    wellness: list[dict[str, Any]],
    window: BuildWindow,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Return (coverage_sleep, coverage_hrv, coverage_resting_hr, recovery_trends).

    Sleep uses sleepScore (same +/-10-point median logic as the personal-os sleep-percent
    trend). HRV uses +/-10% of the window median -- there is no Garmin baseline JSON on
    this path, unlike personal-os's HRV trend. Resting HR shares the same median logic
    as sleep. Each coverage entry's ``last_observed`` is the newest date inside the
    window that field carried a real value -- an acquisition fact the coach reads
    coverage for, never a verdict on whether it is recent enough (issue #95; that verdict
    used to live in ``_recovery_freshness``'s now-removed "partial" tier).
    """
    sleep_values = _wellness_field_values(wellness, window, "sleepScore")
    hrv_values = _wellness_field_values(wellness, window, "hrv")
    resting_values = _wellness_field_values(wellness, window, "restingHR")

    recovery_trends = {
        "sleep": _median_trend(sleep_values, window.window_end, band_points=10.0),
        "hrv": _median_trend(hrv_values, window.window_end, band_fraction=0.10),
        "resting_hr": _median_trend(resting_values, window.window_end, band_points=10.0),
    }
    coverage_sleep = coverage_entry(len(sleep_values))
    coverage_sleep["last_observed"] = _last_observed_iso(sleep_values)
    coverage_hrv = coverage_entry(len(hrv_values))
    coverage_hrv["last_observed"] = _last_observed_iso(hrv_values)
    coverage_resting_hr = coverage_entry(len(resting_values))
    coverage_resting_hr["last_observed"] = _last_observed_iso(resting_values)
    return (
        coverage_sleep,
        coverage_hrv,
        coverage_resting_hr,
        recovery_trends,
    )


# --------------------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------------------


def fetch_recent_activity(
    credentials: IntervalsCredentials,
    window: BuildWindow,
    *,
    fetch: Fetcher | None = None,
) -> RecentActivity:
    """Read the cycle-planning activity window on its own -- one GET, ``/activities``.

    For the caller that reports what the provider has been holding all along and nothing
    a plan would be needed to give meaning to. ``/wellness`` and ``/sport-settings`` are
    not requested, because nothing on that path reads either back: the coverage entries
    and trends built from wellness would be built and dropped, and the sport settings'
    max HR has no ``athlete_baseline.max_hr`` to be compared against until a PlanState
    exists to carry one.

    Raises ``ContextBuildError`` on any auth or network failure, exactly as
    ``fetch_domain`` does. What a failed read means for the response is the caller's
    decision, not this function's.

    Run intensity is classified unanchored here. There is no PlanState, so there is no
    threshold pace to classify against, and unmatched runs stay at the easy floor the
    same way ``fetch_domain`` leaves them when the baseline carries no threshold.
    Neither kind of note that produces travels back -- not the per-run classification
    notes, which on this path would all say the same thing about every run, and not the
    count of rows the provider returned in a shape this code cannot parse. The pre-plan
    view has never carried either; ``fetch_domain`` reports both from the first context
    build onward, and widening that is a change to what the first turn *says*, not to
    what it costs.
    """
    active_fetch = fetch if fetch is not None else _default_fetch
    activities, _ = _fetch_activities(credentials, window, fetch=active_fetch)
    discarded_notes: list[str] = []
    return RecentActivity(
        # _build_recent_actuals reads the whole 42-day window, the same span fetch_domain
        # reports, so the two paths cannot disagree about how far back was searched.
        actuals_window_start=window.window42_start,
        activity_days=frozenset(_activity_coverage_days(activities, window)),
        recent_actuals=_build_recent_actuals(activities, window, discarded_notes, None),
    )


# The latest six identifiable interval runs in the previous three cycles bound the
# provider cost. The longest observed bout is only a peak inside this sample.
_HISTORY_DETAIL_LIMIT = 6


def _timed_interval_session(activity_id: str, date: str, indoors: bool | None,
                            segments: list[dict],
                            recorded_by: dict[str, str] | None = None) -> dict | None:
    """Summarize an observed, evenly timed work/recovery set with measured distances.

    ``recorded_by`` rides along when the provider stated it (issue #627): a run older
    than the 42-day ``recent_actuals`` window has no row its activity_id could join to.
    """
    rows = list(segments)
    while rows and rows[0].get("provider_type") == "WARMUP":
        rows.pop(0)
    while rows and rows[-1].get("provider_type") == "COOLDOWN":
        rows.pop()
    if rows and rows[-1].get("provider_type") == "RECOVERY":
        rows.pop()
    if len(rows) < 3 or len(rows) % 2 == 0:
        return None
    if any(row.get("provider_type") != ("RECOVERY" if i % 2 else "WORK")
           for i, row in enumerate(rows)):
        return None
    work, rest = rows[::2], rows[1::2]
    work_times = [row.get("moving_time_sec") for row in work]
    rests = [row.get("moving_time_sec") for row in rest]
    distances = [row.get("distance_m") for row in work]
    if any(value is None or not math.isfinite(value) or value <= 0
           for value in work_times + rests + distances):
        return None
    # A fixed-time set, including a one-second split timing discrepancy. Keep the
    # observed ranges; a variable-duration ladder has no single repeated duration.
    if max(work_times) - min(work_times) > 2 or max(rests) - min(rests) > 2:
        return None
    paces = [round(1000 * seconds / metres) for seconds, metres in zip(work_times, distances)]
    if min(paces) < 1:
        return None
    summary = {
        "date": date, "activity_id": activity_id, "reps": len(work),
        "work_moving_sec": [min(work_times), max(work_times)],
        "recovery_moving_sec": [min(rests), max(rests)],
        "pace_sec_per_km": [min(paces), max(paces)], "recorded_indoors": indoors,
    }
    if recorded_by is not None:
        summary["recorded_by"] = recorded_by
    return summary


def _same_timed_format(left: dict, right: dict) -> bool:
    if (left["date"] == right["date"] or left["reps"] != right["reps"]
            or left["recorded_indoors"] != right["recorded_indoors"]):
        return False
    fastest_common = max(left["pace_sec_per_km"][0], right["pace_sec_per_km"][0])
    slowest_common = min(left["pace_sec_per_km"][1], right["pace_sec_per_km"][1])
    return fastest_common <= slowest_common + 1 and all(
        max(left[key][1], right[key][1]) - min(left[key][0], right[key][0]) <= 2
        for key in ("work_moving_sec", "recovery_moving_sec")
    )


def _interval_references(rows: list[dict]) -> tuple[dict | None, list[dict]]:
    ranked = sorted(rows, key=lambda row: (row["work_moving_sec"][0], row["date"], row["activity_id"]),
                    reverse=True)
    if not ranked:
        return None, []
    peak = ranked[0]
    for index, row in enumerate(ranked):
        partners = [other for other in ranked[index + 1:] if _same_timed_format(row, other)]
        if partners:
            # If the peak's own format recurs on two other days, show both of them.
            if row is peak:
                for other in partners[1:]:
                    if _same_timed_format(partners[0], other):
                        return peak, [partners[0], other]
            return peak, [row, partners[0]]
    return peak, []


def _historical_interval_runs(window, credentials, recent_segments, notes, *, fetch,
                              cache, cache_namespace, provenance=None):
    provenance = provenance or {}
    latest = None
    for entry in reversed((recent_segments or {}).get("activities", [])):
        rows = entry.get("segments")
        if rows is None:
            rows = [dict(zip(entry["segment_fields"], row)) for row in entry["segment_rows"]]
        latest = _timed_interval_session(entry["activity_id"], entry["date"],
                                         entry["recorded_indoors"], rows,
                                         provenance.get(entry["activity_id"]))
        if latest:
            break
    if latest is None:
        return None

    end = window.window28_start - dt.timedelta(days=1)
    start = end - dt.timedelta(days=83)
    older = replace(window, window42_start=start, window42_end=end,
                    window28_start=start, window28_end=end)
    try:
        activities, malformed = _fetch_activities(credentials, older, fetch=fetch)
    except ProviderAuthError:
        raise
    except ContextBuildError as exc:
        notes.append(_optional_read_unknown(exc, label="historical_interval_runs"))
        return None
    candidates = _segment_candidates(activities, older, frozenset())
    candidates.sort(key=lambda item: (item[1], str(item[0]["id"])), reverse=True)
    seen = set()
    distinct = []
    for row, day in candidates:
        if str(row["id"]) not in seen:
            distinct.append((row, day))
            seen.add(str(row["id"]))

    summaries = []
    inspected = 0
    incomplete = bool(malformed or len(distinct) > _HISTORY_DETAIL_LIMIT)
    for row, day in distinct[:_HISTORY_DETAIL_LIMIT]:
        try:
            segments = _activity_segments(row, day, window, credentials, fetch=fetch,
                                          cache=cache, namespace=cache_namespace)
        except ProviderAuthError:
            raise
        except ContextBuildError as exc:
            incomplete = True
            notes.append(_optional_read_unknown(exc, label="historical_interval_runs"))
            if isinstance(exc, ProviderBudgetExhaustedError):
                break
            continue
        inspected += 1
        summary = _timed_interval_session(f"intervals:{row['id']}", day.isoformat(),
                                          _recorded_indoors(row), segments,
                                          _recorded_by(row))
        if summary:
            summaries.append(summary)
    peak, repeated = _interval_references(summaries)
    return {
        "source": SOURCE_NAME, "window_start": start.isoformat(), "window_end": end.isoformat(),
        "candidates": len(distinct), "inspected": inspected, "usable": len(summaries),
        "partial": incomplete, "latest_observed": latest,
        "longest_format_repeated_on_separate_dates": repeated,
        "longest_single_bout_session": peak,
    }


def fetch_domain(
    credentials: IntervalsCredentials,
    window: BuildWindow,
    *,
    fetch: Fetcher | None = None,
    threshold_sec_per_km: int | float | None = None,
    structured_dates: frozenset[dt.date] = frozenset(),
    baseline_max_hr: Any = None,
    read_wellness: bool = True,
    match_pool: list[dict[str, Any]] | None = None,
    confirmed_matches: list[dict[str, str]] | None = None,
    earlier_sessions: list[dict[str, Any]] | None = None,
    cycle_start: str | None = None,
    step_cache: StepRowsCache | None = None,
    cache_namespace: str | None = None,
) -> SourceDomain:
    """Fetch and map one CoachContext activity/recovery domain from intervals.icu.

    Raises ``ContextBuildError`` when the *activity* read fails (after one retry on
    URLError/HTTP 5xx) -- never returns a partial or fabricated domain, and never falls
    back to anything else; that decision belongs to the caller, not this function.

    The wellness read is the exception, and it is one the caller could not make for
    itself. Two of the ways it can end return a domain whose recovery half is unread and
    says which one it was -- ``freshness_recovery`` "unknown", every coverage entry
    empty, and in ``extra_unknowns`` either ``intervals_wellness_read_failed``
    (``ProviderUnavailableError``: the provider had a bad minute) or
    ``intervals_wellness_permission_denied`` (``ProviderPermissionError``: the connection
    may not read wellness until the athlete grants it again). Nothing is fabricated by
    that; what would be fabricated is the alternative, where zero observed days from a
    read that never happened is indistinguishable from zero the provider reported -- or
    where a permission the athlete can restore reads as weather.

    Only those two degrade. A 401, which is the credential itself refused rather than one
    capability, and a body this code cannot parse both still raise from the wellness read
    exactly as they do from the activity one.

    Freshness is asymmetric between the two domains on purpose. Activities:
    "fresh" on read success, because activity sync is near-real-time and an empty
    window means the athlete did not train, not that the pipe is behind. Recovery:
    graded from observed signal values per field (see ``_recovery_freshness``),
    because the wellness endpoint returns rows even for unmeasured days and a
    successful GET of a value-empty feed is exactly the case where claiming
    "fresh" lets a decision pretend it has recovery evidence. Per-day detail
    stays in coverage and recovery_trends. Doctor check: the activity read doubles
    as the authenticated-GET doctor probe (already required for real data; a
    dedicated ``/profile`` call was verified live as an alternative but is redundant
    here). The wellness read used to share that job and no longer can -- it is
    allowed to come back unread -- so ``doctor_status`` "passed" now says the
    credential was accepted on the read that blocks, which is the one it has to be
    true of. ``threshold_sec_per_km`` (from the current PlanState's
    athlete_baseline) anchors unmatched-run intensity classification to the
    athlete's own threshold; without it unmatched runs stay unclassified at the
    easy floor. ``structured_dates`` are the days the plan prescribed more than one
    step on, and they are half of what bounds the per-segment read -- see
    ``_build_segment_execution``. An empty set is what a caller with no plan in hand
    should pass: the read then falls to the other half, which asks each activity
    whether the provider grouped repetitions into it, so an athlete with no plan still
    has their repetitions read and an easy run still costs nothing.
    ``baseline_max_hr`` is the PlanState figure the read of the provider's own Run
    sport settings exists to be compared against, and the whole reason that request is
    or is not made -- see below.

    ``read_wellness=False`` is a product that does not collect recovery readings at all
    (``product_scope``): the wellness endpoint is never requested, and the recovery half
    reads unknown with ``RECOVERY_NOT_COLLECTED_NOTE`` -- a design, so it must not read as
    an outage or as a permission the athlete could restore.
    """
    active_fetch = fetch if fetch is not None else _default_fetch
    # Stage one: every read that needs nothing from another, sent together (see
    # `_run_reads`). The activity list is required and fails the build on anything; each
    # of the others keeps the failure policy it had when the reads ran one after the
    # other, and is degraded below in the order its notes always had.
    #
    # The recovery half is optional evidence and its read is allowed to fail. Activities
    # are not: matching, the cycle record and baseline evidence all run on them, so a
    # turn without them has nothing to reconcile against and refusing is honest. A
    # wellness outage is a different fact -- the athlete still has a plan, a week and a
    # today -- and ending the turn on it answered "what should I do today?" with a
    # provider error. What must not happen is the unread feed reading as a measured one,
    # or two different reasons for it reading as one: `wellness_unread` carries both
    # facts to every field built from it below.
    #
    # Only the two named classes are let through. A 401 -- the credential itself refused,
    # which the gateway answers by forgetting the connection -- and a body this code
    # cannot parse still block from the wellness read exactly as they do from the
    # activity one, and so does any failure a later change invents.
    #
    # The Run sport settings' max HR is read only when the caller has a measured figure
    # for it to disagree with. That note (context_core._max_hr_divergence_note) is the
    # value's one and only reader, and it reports nothing unless both sides are measured
    # numbers, so with no baseline max HR this request cannot move a single field of the
    # context it would be spent on -- it can only be read and thrown away. The guard is
    # ``_measured_number`` itself, imported from the note rather than restated here,
    # because a gate that merely resembled the note's own test could drift into either of
    # the two failures that matter: a request whose answer is discarded, or a comparison
    # missing a side it could have had.
    reads = [
        _Read(
            run=lambda: _fetch_activities(credentials, window, fetch=active_fetch),
            fails_build=_fails_required,
        ),
        # One request per build, whatever the plan holds: a pace claim is not the only
        # thing these rows inform -- a first pace target needs them as much -- and a read
        # made only when a claim exists would leave a null that means "not asked" beside
        # one that means "the read failed".
        _pace_curves_read(window, credentials, fetch=active_fetch),
    ]
    if read_wellness:
        reads.append(_Read(
            run=lambda: _fetch_wellness(credentials, window, fetch=active_fetch),
            fails_build=lambda exc: not isinstance(
                exc, (ProviderUnavailableError, ProviderPermissionError)
            ),
        ))
    read_sport_settings = bool(_measured_number(baseline_max_hr))
    if read_sport_settings:
        reads.append(_Read(
            run=lambda: _run_sport_settings_max_hr(credentials, fetch=active_fetch),
            fails_build=_fails_optional,
        ))
    first = _run_reads(reads)
    activities, activities_malformed_rows = first[0][1]
    pace_curves = first[1]
    rest = iter(first[2:])
    wellness_outcome = next(rest) if read_wellness else None
    sport_settings_outcome = next(rest) if read_sport_settings else None

    wellness_unread: str | None = None
    wellness: list[dict[str, Any]] = []
    wellness_malformed_rows = 0
    if wellness_outcome is None:
        wellness_unread = RECOVERY_NOT_COLLECTED_NOTE
    elif wellness_outcome[0]:
        wellness, wellness_malformed_rows = wellness_outcome[1]
    elif isinstance(wellness_outcome[1], ProviderUnavailableError):
        wellness_unread = "intervals_wellness_read_failed"
    else:
        wellness_unread = (
            "intervals_wellness_permission_denied: the Intervals connection is not "
            "permitted to read wellness; recovery evidence stays unavailable until it "
            "is reconnected with that permission"
        )

    # Stage two: the per-activity reads, which need the activity list and nothing else.
    # The structured runs' original files are not among them -- see the step read below.
    segment_candidates = _segment_candidates(activities, window, structured_dates)
    drift_candidates, drift_dropped = _drift_candidates(activities, window)
    set_candidates, set_dropped = _set_structure_candidates(activities, window)
    second = _run_reads([
        *_segment_reads(segment_candidates, window, credentials, fetch=active_fetch,
                        cache=step_cache, cache_namespace=cache_namespace),
        *_drift_reads(drift_candidates, credentials, fetch=active_fetch,
                      cache=step_cache, cache_namespace=cache_namespace),
        *_set_structure_reads(set_candidates, credentials, fetch=active_fetch,
                              cache=step_cache, cache_namespace=cache_namespace),
    ])
    drift_from = len(segment_candidates)
    set_from = drift_from + len(drift_candidates)
    segment_outcomes = second[:drift_from]
    drift_outcomes = second[drift_from:set_from]
    set_outcomes = second[set_from:]

    activity_dates = {day for day in (_activity_date(row) for row in activities) if day is not None}
    wellness_dates = {day for day in (_wellness_date(row) for row in wellness) if day is not None}
    all_dates = activity_dates | wellness_dates
    data_through = max(all_dates).isoformat() if all_dates else None

    source_entry = {
        "source": SOURCE_NAME,
        "mode": "direct_rest_readonly",
        "doctor_status": "passed",
        "observed_at": window.now_iso,
        "data_through": data_through,
        "sanitized": True,
    }

    activity_days = _activity_coverage_days(activities, window)
    coverage_sleep, coverage_hrv, coverage_resting_hr, recovery_trends = _build_recovery_domain(wellness, window)

    notes: list[str] = []
    # Row-schema drift must not be reportable as an unqualified fresh empty training or
    # wellness history (archived issue #111): a non-dict row inside an otherwise-valid list is
    # still dropped, exactly as before, but the drop is now counted here so a broad
    # schema change is visible in `unknowns` instead of looking identical to "nothing to
    # report".
    if activities_malformed_rows:
        notes.append(f"intervals_activities_malformed_rows:{activities_malformed_rows}")
    if wellness_malformed_rows:
        notes.append(f"intervals_wellness_malformed_rows:{wellness_malformed_rows}")
    # The one place the difference is stated in words. Coverage says nothing was
    # observed, which is also what a provider that answered with an empty feed
    # produces; this says the feed was never read and why, so nothing about the
    # athlete's recovery can be concluded from those zeros in either direction, and a
    # permission the athlete can restore does not read as weather.
    if wellness_unread is not None:
        notes.append(wellness_unread)
    # Every note below is appended in one fixed order -- the order the reads were made in
    # when they ran one after the other -- whatever order their responses arrived in.
    recent_actuals = _build_recent_actuals(activities, window, notes, threshold_sec_per_km)
    segment_execution = _finish_segment_execution(segment_candidates, segment_outcomes, window, notes)
    run_drift = _finish_run_drift(drift_candidates, drift_dropped, drift_outcomes, window, notes)
    run_heart_rate_seconds = {
        f"intervals:{activity_id}": summary.heart_rate_seconds
        for (_, activity_id, _), (ok, summary) in zip(drift_candidates, drift_outcomes)
        if ok and summary is not None and summary.heart_rate_seconds
    }
    set_structure = _finish_set_structure(set_candidates, set_dropped, set_outcomes, window, notes)
    best_efforts = _finish_best_efforts(pace_curves, activities, window, notes)
    # The Run sport settings' own max HR, so a later divergence check has both sides to
    # compare (see context_core._max_hr_divergence_note). Authentication and a dry request
    # budget raised from the stage; a permission, outage, or unsupported shape degrades to
    # None and is named in unknowns so absence is not impersonated. A successful look with
    # no Run entry stays None without a note.
    sport_settings_max_hr = None
    if sport_settings_outcome is not None:
        if sport_settings_outcome[0]:
            sport_settings_max_hr = sport_settings_outcome[1]
        else:
            notes.append(
                _optional_read_unknown(sport_settings_outcome[1], label="run_sport_settings")
            )

    # After required reads, and before the historical sample: each structured
    # run's original file is an optional read, and when the shared request budget runs dry
    # here it gives way and the build still completes. So it starts only after every
    # other read of this build has answered -- nothing is left for a dry pool to fail --
    # and its files are read one after the other, so the first 429 is the last request
    # this read spends. With the gateway's cache warm it sends nothing at all.
    repetitions = _build_step_execution(
        activities, recent_actuals, window, credentials, notes, fetch=active_fetch,
        match_pool=match_pool or [], confirmed_matches=confirmed_matches,
        earlier_sessions=earlier_sessions or [], cycle_start=cycle_start,
        step_cache=step_cache, cache_namespace=cache_namespace,
        segmented_ids=frozenset(
            item.get("activity_id")
            for item in (segment_execution or {}).get("activities") or []
            if isinstance(item, dict)
        ),
    )
    historical_intervals = None
    if not any(row["reason"] == _STEP_BUDGET_REASON for row in repetitions["unreadable"]):
        historical_intervals = _historical_interval_runs(
            window, credentials, segment_execution, notes, fetch=active_fetch,
            cache=step_cache, cache_namespace=cache_namespace,
            provenance={
                f"intervals:{row.get('id')}": recorded_by
                for row in activities
                if (recorded_by := _recorded_by(row)) is not None
            },
        )
    # A run read by its steps is in step_execution and not here (issue #575): the same
    # laps, grouped by the provider, would be its second copy. A run whose laps could
    # not be read by step keeps its segments, so no session is left with neither.
    stepped = {entry["activity_id"] for entry in repetitions["sessions"]}
    if segment_execution is not None and stepped:
        kept = [item for item in segment_execution["activities"] if item.get("activity_id") not in stepped]
        # Kept as an object with what is left, possibly nothing: null would say no
        # source could produce segments, and this one did.
        segment_execution = {**segment_execution, "activities": kept}
    return SourceDomain(
        sources=[source_entry],
        freshness_activities="fresh",
        # "unknown" is the grade no successful read can produce: `_recovery_freshness`
        # answers fresh, stale or failed, and "failed" already means the feed answered
        # and carried no value anywhere in the window. An unread feed has to be its own
        # grade, or the two collapse into one and the coach cannot tell a provider
        # outage from a week the athlete measured nothing.
        freshness_recovery=(
            "unknown" if wellness_unread else _recovery_freshness(wellness, window)
        ),
        # _build_recent_actuals reads the whole 42-day window and caps nothing, so every
        # session of a cycle was searched for an attachment.
        actuals_window_start=window.window42_start,
        activity_days=frozenset(activity_days),
        coverage_sleep=coverage_sleep,
        coverage_hrv=coverage_hrv,
        coverage_resting_hr=coverage_resting_hr,
        recovery_trends=recovery_trends,
        recent_actuals=recent_actuals,
        segment_execution=segment_execution,
        run_drift=run_drift,
        set_structure=set_structure,
        sport_settings_max_hr=sport_settings_max_hr,
        extra_unknowns=list(notes),
        recovery_days=_recovery_days(wellness, window),
        other_activities=_build_other_activities(activities, window),
        best_efforts=best_efforts,
        best_efforts_read=True,
        historical_interval_runs=historical_intervals,
        step_execution=repetitions,
        run_heart_rate_seconds=run_heart_rate_seconds,
    )


@dataclass(frozen=True, repr=False)
class IntervalsEvidenceReader:
    """Read activity-only or full context using the credentials bound to this request."""

    credentials: IntervalsCredentials
    fetch: Fetcher | None = None
    # The gateway's own, so builds inside one process share aligned rows (issue #575),
    # and the owner they are kept under (see StepRowsCache).
    step_cache: StepRowsCache | None = None
    cache_namespace: str | None = None

    def recent_activity(self, window: BuildWindow) -> RecentActivity:
        return fetch_recent_activity(self.credentials, window, fetch=self.fetch)

    def read_domain(self, window: BuildWindow, *, threshold_sec_per_km: int | float | None,
                    structured_dates: frozenset[dt.date], baseline_max_hr: Any,
                    read_recovery: bool,
                    match_pool: list[dict[str, Any]] | None = None,
                    confirmed_matches: list[dict[str, str]] | None = None,
                    earlier_sessions: list[dict[str, Any]] | None = None,
                    cycle_start: str | None = None) -> SourceDomain:
        return fetch_domain(self.credentials, window, fetch=self.fetch,
                            threshold_sec_per_km=threshold_sec_per_km,
                            structured_dates=structured_dates, baseline_max_hr=baseline_max_hr,
                            read_wellness=read_recovery, match_pool=match_pool,
                            confirmed_matches=confirmed_matches,
                            earlier_sessions=earlier_sessions, cycle_start=cycle_start,
                            step_cache=self.step_cache, cache_namespace=self.cache_namespace)
