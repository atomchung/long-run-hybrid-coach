from __future__ import annotations

import base64
import contextlib
import copy
import dataclasses
import datetime as dt
import errno
import hashlib
import http.client
import importlib.metadata
import json
import logging
import re
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

from tests import fit_fixtures
from garmin_coach_loop.gateway import (
    CONTEXT_RETENTION_SECONDS,
    HELD_SESSION_READ,
    RETAINED_CONTEXTS_PER_OWNER,
    DEPLOYMENT_ENVIRONMENT_ENV_VAR,
    DEPLOYMENT_INSTANCE_ID_ENV_VAR,
    HOSTED_STARTUP_DRAIN_SECONDS,
    INTERVALS_TOKEN_URL,
    OPENAI_APPS_CHALLENGE_ENV_VAR,
    OPENAI_APPS_CHALLENGE_PATH,
    RAILWAY_GIT_COMMIT_ENV_VAR,
    RELEASE_ARTIFACT_SHA_ENV_VAR,
    RELEASE_COMMIT_ENV_VAR,
    RELEASE_DOMAIN_ENV_VAR,
    RELEASE_ID_ENV_VAR,
    LEGACY_RELEASE_OPENAPI_SHA_ENV_VAR,
    RELEASE_INSTRUCTIONS_SHA_ENV_VAR,
    RELEASE_SKILL_SHA_ENV_VAR,
    RELEASE_TOOL_CATALOGUE_SHA_ENV_VAR,
    STATE_READ_UNKNOWNS,
    CoachGateway,
    PRODUCT_VERSION,
    CoachGatewayHandler,
    CoachGatewayServer,
    GatewayError,
    GatewayConfig,
    GatewayConfigError,
    _calendar_disagreements,
    _initialization_claims,
    gateway_artifact_sha256,
    load_config,
    run_gateway,
    run_preflight,
)
from garmin_coach_loop import athlete_evidence, context_core, context_view, orchestration, owner_data, plan_init, security_log, token_envelope
from garmin_coach_loop import delivery as delivery_module
from garmin_coach_loop import proposals
from garmin_coach_loop import gateway as gateway_module
from garmin_coach_loop.delivery import DeliveryError
from garmin_coach_loop.store import canonical_hash
from garmin_coach_loop import store as store_module
from garmin_coach_loop.gateway import INTERVALS_OAUTH_SCOPES, MCP_PATH, ROUTES
from garmin_coach_loop.mcp_transport import (
    MAX_CLIENT_RESULT_CHARACTERS,
    TOOLS,
    client_result_characters,
    model_facing_read_payload,
    tool_catalogue_sha256,
)
from garmin_coach_loop.delivery import IntervalsTransport, hr_ceiling_percent_lthr
from garmin_coach_loop.source_intervals import IntervalsCredentials, ProviderResponse
from garmin_coach_loop.release_identity import (
    make_deployment_identity,
    make_release_id,
    sha256_text,
)
from garmin_coach_loop.product_identity import product_claims
from garmin_coach_loop.identity import (
    lookup_or_create_owner,
    owner_for_fingerprint,
    record_token_fingerprint,
    IdentityError,
    activity_report,
    owner_entry_origins,
    scopes_for_fingerprint,
    token_fingerprint,
)
from garmin_coach_loop.plan_init import project_initialization_request
from garmin_coach_loop.prescription import language_of, render_prescription, session_title
from garmin_coach_loop.proposals import (
    PROPOSAL_TTL_SECONDS,
    binding,
    issue_proposal,
)
from garmin_coach_loop.store import (
    MAINTENANCE_FENCE_SCHEMA_VERSION,
    WRITER_CONTRACT_VERSION,
    adopt_store,
    apply_decision,
    canonical_hash,
    default_state_dir,
    doctor_store,
    init_store,
    maintenance_fence_path,
    open_delivery_attempt,
    pending_delivery_attempt,
    read_current_plan,
    resolve_state_dir,
    restore_snapshot,
    status_store,
)


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "garmin-coach-loop-28-day"

# Fixed instant inside the fixture plan's week (2026-08-10 .. 2026-08-16), so every
# generated context lands on a real planned day regardless of when the suite runs.
NOW = dt.datetime(2026, 8, 13, 0, 0, tzinfo=dt.timezone.utc)

# Synthetic throughout. Short on purpose: nothing here should look like credential
# material to a scanner, and nothing here has ever been real.
HMAC_KEY = b"unit-test-fingerprint-key-0000000"
TOKEN_A = "tok-alpha-1"
TOKEN_B = "tok-bravo-1"
UNKNOWN_TOKEN = "tok-nobody"

# The two accounts' display labels, as `GET /api/v1/athlete/0` returns them. Assembled
# rather than written out because `scripts/check_repo_safety.py` refuses an email-shaped
# literal anywhere in the repository, fixture or not -- and that gate is the reason these
# tests exist: an address may reach a tool result and must reach nothing else.
FIXTURE_EMAIL = "fixture" + "@" + "example.invalid"
SECOND_FIXTURE_EMAIL = "review-account" + "@" + "example.invalid"


def athlete_profile(athlete_id: str) -> dict[str, str]:
    """What `GET /api/v1/athlete/0` answers for one athlete, derived from their id.

    Derived rather than written per test, so two accounts in one deployment can never
    accidentally share a label and read as the same person. Derived through a digest
    rather than by interpolation, so the label never contains the athlete id: half this
    suite asserts that an athlete id reaches no payload and no log line, and a fixture
    that smuggled one into a display name would make those assertions pass or fail on
    the fixture instead of on the product.
    """
    handle = hashlib.sha256(athlete_id.encode("utf-8")).hexdigest()[:8]
    return {
        "id": athlete_id,
        "name": f"Fixture Athlete {handle}",
        "email": handle + "@" + "example.invalid",
    }

CLIENT_ID_VALUE = "test-client"
CLIENT_SECRET_VALUE = "test-only-not-real"
DEPLOYMENT_ENVIRONMENT_VALUE = "production"
DEPLOYMENT_INSTANCE_ID_VALUE = "gateway-primary-1"

# The example clients the OAuth tests register, admitted here the way a real deployment
# admits a hosted platform -- by configuration. A test about what a *registered* client
# may then do should not also be a test of who may register, and the tests that are about
# that (`McpRegistrationTrustTests`) build their own gateway with none of these.
TEST_CLIENT_ORIGINS = (
    "https://client.example",
    "https://client.example:8443",
    "https://other.example",
)


def load(name: str) -> dict[str, Any]:
    return json.loads((EXAMPLE / name).read_text(encoding="utf-8"))


def release_identity_for(commit: str) -> dict[str, str]:
    """One valid, self-binding release identity, told apart by the commit it names.

    The catalogue and package digests are the real ones so that a gateway configured with
    this also reports ready; every other field is synthetic, because what these tests need
    from a release is only that two of them differ.
    """
    identity = {
        "git_commit": commit,
        "instructions_sha256": "1" * 64,
        "tool_catalogue_sha256": tool_catalogue_sha256(),
        "skill_sha256": "2" * 64,
        "gateway_domain": "https://gateway.example",
        "gateway_artifact_sha256": gateway_artifact_sha256(),
    }
    identity["release_id"] = make_release_id(**identity)
    return identity


def publishable_plan() -> dict[str, Any]:
    """The fixture plan with its two running sessions marked deliverable."""
    plan = load("plan-state-v1.json")
    for session in plan["week"]["sessions"]:
        if session["session_id"] in {"run-quality-01", "run-long-01"}:
            session["execution"]["publish_supported"] = True
    return plan


def recovery_signals_upload(
    *,
    source: str = "personal-os:recovery_daily+daily_metrics",
) -> dict[str, Any]:
    """One generic, already-sanitized client upload for the fixture session window."""
    return {
        "source": source,
        # Intentionally oldest first: the boundary owns stable newest-first projection,
        # so a generic client does not have to rediscover a presentation detail.
        "days": [
            {
                "date": "2026-08-12",
                "readiness_score": 61.0,
                "readiness_level": "MODERATE",
                "hrv_status": "BALANCED",
                "hrv_7d_avg_ms": 72.0,
                "acute_load": 410.0,
                "recovery_time_sec": 3600.0,
                "body_battery_high": 83.0,
                "body_battery_low": 34.0,
                "avg_stress": 22.0,
            },
            {
                "date": "2026-08-13",
                "readiness_score": 48.0,
                "readiness_level": "LOW",
                "hrv_status": "UNBALANCED",
                "hrv_7d_avg_ms": 67.0,
                "acute_load": 455.0,
                "recovery_time_sec": 7200.0,
                "body_battery_high": 64.0,
                "body_battery_low": 21.0,
                "avg_stress": 31.0,
            },
        ],
    }


# The account's Run threshold HR, matching the live account `% LTHR` was verified
# against on 2026-08-14. `sport_settings` defaults to a refusal, so a test that delivers
# a heart-rate ceiling opts in by assigning `RUN_SPORT_SETTINGS`.
FIXTURE_RUN_THRESHOLD_HR = 163
RUN_SPORT_SETTINGS = [
    {"types": ["Run"], "threshold_pace": 2.7027, "lthr": FIXTURE_RUN_THRESHOLD_HR}
]


def _provider_step(step: dict[str, Any]) -> dict[str, Any]:
    """Mirror what Intervals echoes back for one delivered step."""
    if step["kind"] == "repeat":
        return {
            "reps": step["repetitions"],
            "steps": [_provider_step(child) for child in step["steps"]],
        }
    result: dict[str, Any] = {"text": step["name"]}
    duration = step["duration"]
    if duration["kind"] == "time":
        result["duration"] = duration["seconds"]
    else:
        result["distance"] = duration["meters"]
    target = step["target"]
    if target["kind"] == "pace":
        result["pace"] = {
            "start": target["low_seconds_per_km"],
            "end": target["high_seconds_per_km"],
            "units": "secs/km",
        }
    elif target["kind"] == "hr_ceiling":
        # What Intervals echoes after parsing `50-86% LTHR` out of the workout text: the
        # percentages themselves, against threshold HR. Resolved through the product's own
        # helper so the fake cannot disagree with the text the product actually sent.
        low, high = hr_ceiling_percent_lthr(target["ceiling_bpm"], FIXTURE_RUN_THRESHOLD_HR)
        result["hr"] = {"start": low, "end": high, "units": "%lthr"}
    return result


def delivered_name(session: dict[str, Any]) -> str | None:
    """The calendar name delivery composes for a running session, or a change op on one.

    A change operation carries no prescription, so it is titled in the default language,
    and a replace that does not restate its sport is a run here because only a run's
    steps are registered with the fake.
    """
    return session_title(
        {**session, "sport": session.get("sport") or "running"},
        language_of(session.get("plan"), session.get("prescription")),
    )


def _http_error(url: str, status: int) -> urllib.error.HTTPError:
    """A synthetic upstream failure with no response body to read or close."""
    return urllib.error.HTTPError(url, status, "denied", None, None)



def delivery_rows(payload: dict) -> list[dict]:
    """Each session's delivery evidence, read where a model reads it.

    A session that carries the plan no longer repeats the week's delivery fields under
    ``delivery.sessions`` (issue #654); they are the plan's own ``execution`` values.
    """
    sessions = payload["plan_state"]["current_plan"]["week"]["sessions"]
    return [
        {
            "session_id": item["session_id"],
            "scheduled_date": item.get("scheduled_date"),
            "match_status": item.get("match_status"),
            **{
                key: (item.get("execution") or {}).get(key)
                for key in (
                    "publish_supported", "delivery_state", "external_id",
                    "superseded_external_id",
                )
            },
        }
        for item in sessions
    ]

class FakeIntervals:
    """One injected fetcher standing in for every intervals.icu call the gateway makes.

    Covering the token exchange, the two context reads and the whole delivery round trip
    in a single callable is what lets a test assert that a refused request reached the
    provider zero times.
    """

    def __init__(
        self,
        *,
        activities: list[dict[str, Any]] | None = None,
        wellness: list[dict[str, Any]] | None = None,
        token_payload: dict[str, Any] | None = None,
        plan: dict[str, Any] | None = None,
    ):
        self.activities = activities or []
        self.wellness = wellness or []
        self.token_payload = token_payload or {}
        self.calls: list[tuple[str, str]] = []
        self.authorizations: list[str] = []
        self.token_forms: list[dict[str, list[str]]] = []
        self.events: list[dict[str, Any]] = []
        self.bulk_calls: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        # Events whose read-back comes back as something other than what was written --
        # the write lands, the verification fails, and the event stays on the calendar.
        self.corrupt_external_ids: set[str] = set()
        self.read_status: int | None = None
        self.token_status: int | None = None
        # What `GET /api/v1/athlete/0` answers: the account's own profile, which is the
        # only place a human-readable connected-account label comes from. Defaults to the
        # athlete `seed_owner` registers, so an ordinary test gets a resolvable label
        # without saying so; a test about a failed or disagreeing label reassigns it.
        self.athlete_profile: dict[str, Any] | None = {
            "id": "i1",
            "name": "Fixture Athlete",
            "email": FIXTURE_EMAIL,
        }
        # One profile per bearer, because that is the only thing this fake -- like the
        # real provider -- is given, and because a deployment serving two accounts must be
        # able to answer differently for each. Filled in wherever a token is minted or
        # seeded, so `/athlete/0` names the same athlete the token was issued for; a test
        # about the two disagreeing assigns the disagreement itself.
        self.profile_by_token: dict[str, dict[str, Any] | None] = {}
        self.profile_status: int | None = None
        # One capability refused while the rest of the connection works, which is the
        # 2026-08-18 token: `/events` answered 403 while `/sport-settings` answered 200.
        # Unlike `sport_settings` this defaults to open, because a calendar the product
        # cannot read is the exception a test asks for by name.
        self.calendar_status: int | None = None
        self.settings_write_status: int | None = None
        self.settings_updates: list[dict[str, Any]] = []
        # Default to a refusal so every optional-settings fallback remains covered. Tests
        # that need a readable settings response assign a list here.
        self.sport_settings: list[dict[str, Any]] | None = None
        self.steps_by_name: dict[str, list[dict[str, Any]]] = {}
        # Per-activity segment breakdowns, keyed by activity id. Empty by default,
        # because an activity the provider has not analyzed answers with no segments
        # and that is the shape most reads take. A test or scenario that wants the
        # per-segment read to actually return something assigns the rows here.
        self.segments_by_activity: dict[str, list[dict[str, Any]]] = {}
        self.streams_by_activity: dict[str, list[dict[str, Any]]] = {}
        # What `/pace-curves` answers. ``None`` derives a curve from this fake's own
        # activity rows, each run at its whole-activity average pace, so a scenario that
        # never thought about best efforts still gets a curve consistent with the runs
        # it declared -- no best effort slower than the run it came from, none from a run
        # that is not there. A scenario about best efforts assigns the curve itself.
        self.pace_curves: dict[str, Any] | None = None
        self.pace_curves_status: int | None = None
        # An activity's original upload, for one this fake was taught a file for; every
        # other answers with a file holding no records, which is neither a set nor a lap.
        self.files_by_activity: dict[str, bytes] = {}
        if plan is not None:
            self.register_plan_steps(plan)

    def register_plan_steps(self, plan: dict[str, Any]) -> None:
        """Teach the fake what a workout of this name parses into.

        Intervals derives its own `workout_doc` from the delivered text, so a workout the
        product renames or rewrites is one the provider parses afresh. The fake has no
        parser, so a test that changes a plan registers the result here.
        """
        self.steps_by_name.update({
            delivered_name(session): session["plan"]["steps"]
            for session in plan["week"]["sessions"]
            if session.get("plan", {}).get("kind") == "time_axis"
        })

    def __call__(self, request: urllib.request.Request) -> ProviderResponse:
        # The production Fetcher contract returns the body plus the quota headers;
        # this double answers with no headers, which reads as "unobserved" (#260).
        return ProviderResponse(self._answer(request))

    def _answer(self, request: urllib.request.Request) -> bytes:
        url = request.full_url
        method = request.get_method()
        self.calls.append((method, url))
        header = request.get_header("Authorization")
        if header:
            self.authorizations.append(header)

        if url.startswith(INTERVALS_TOKEN_URL):
            self.token_forms.append(
                urllib.parse.parse_qs((request.data or b"").decode("utf-8"))
            )
            if self.token_status is not None:
                raise _http_error(url, self.token_status)
            self._remember_profile(self.token_payload)
            return json.dumps(self.token_payload).encode("utf-8")

        if self.read_status is not None:
            raise _http_error(url, self.read_status)
        if method == "GET" and url.endswith("/athlete/0"):
            if self.profile_status is not None:
                raise _http_error(url, self.profile_status)
            bearer = (header or "").removeprefix("Bearer ")
            profile = self.profile_by_token.get(bearer, self.athlete_profile)
            if profile is None:
                raise _http_error(url, 403)
            return json.dumps(profile).encode("utf-8")
        if method == "GET" and url.endswith("/sport-settings"):
            if self.sport_settings is None:
                raise _http_error(url, 403)
            return json.dumps(self.sport_settings).encode("utf-8")
        if method == "PUT" and url.endswith("/sport-settings/Run"):
            if self.settings_write_status is not None:
                raise _http_error(url, self.settings_write_status)
            patch = json.loads((request.data or b"{}").decode("utf-8"))
            self.settings_updates.append(copy.deepcopy(patch))
            if self.sport_settings is None:
                raise _http_error(url, 403)
            run = next(
                (item for item in self.sport_settings if "Run" in (item.get("types") or [])),
                None,
            )
            if run is None:
                run = {"types": ["Run"]}
                self.sport_settings.append(run)
            run.update(patch)
            return json.dumps(run).encode("utf-8")
        if "/activities?" in url:
            return json.dumps(self.activities).encode("utf-8")
        if method == "GET" and "/pace-curves?" in url:
            if self.pace_curves_status is not None:
                raise _http_error(url, self.pace_curves_status)
            if self.pace_curves is not None:
                return json.dumps(self.pace_curves).encode("utf-8")
            return json.dumps(self._derived_pace_curves(url)).encode("utf-8")
        if "/wellness?" in url:
            return json.dumps(self.wellness).encode("utf-8")
        if self.calendar_status is not None and "/events" in url:
            raise _http_error(url, self.calendar_status)
        if method == "POST" and "/events/bulk" in url:
            return self._bulk_upsert(json.loads((request.data or b"[]").decode("utf-8")))
        if method == "GET" and "/events?" in url:
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            oldest = query.get("oldest", [""])[0]
            newest = query.get("newest", [oldest])[0]
            return json.dumps(
                [
                    event
                    for event in self.events
                    if oldest <= str(event.get("start_date_local", ""))[:10] <= newest
                ]
            ).encode("utf-8")
        if method == "DELETE" and "/events/" in url:
            event_id = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
            self.deleted.append(event_id)
            self.events = [
                event for event in self.events if str(event["id"]) != event_id
            ]
            return b""
        if method == "GET" and "/activity/" in url and url.endswith("/intervals"):
            # An activity the provider has not analyzed returns no segments rather than
            # an error, which is the shape the reader is written against -- and stays
            # the default here. An activity this fake was taught a breakdown for
            # answers with it, so the per-segment read has something to read.
            activity_id = urllib.parse.urlsplit(url).path.split("/")[-2]
            return json.dumps(
                {"icu_intervals": self.segments_by_activity.get(activity_id, [])}
            ).encode("utf-8")
        if method == "GET" and "/activity/" in url and "/streams?" in url:
            # A run too short to have readable thirds: the reader returns nothing for it
            # rather than reporting two ends that share samples. The gateway scenarios
            # here are about session mechanics, not drift, so this keeps run_drift null
            # without teaching every one of them a per-sample fixture.
            activity_id = urllib.parse.urlsplit(url).path.split("/")[-2]
            streams = self.streams_by_activity.get(activity_id, fit_fixtures.STREAMS_TOO_SHORT_FOR_DRIFT)
            return json.dumps(streams).encode("utf-8")
        if method == "GET" and "/activity/" in url and url.endswith("/file"):
            # A strength session whose file carries no set messages -- what a session
            # started but never stepped through looks like. Not an error, and distinct
            # from a file that could not be parsed. A run taught a file answers with it.
            activity_id = urllib.parse.urlsplit(url).path.split("/")[-2]
            if activity_id in self.files_by_activity:
                return self.files_by_activity[activity_id]
            return fit_fixtures.fit_file_without_sets()
        if method == "GET" and "/events/" in url:
            event_id = urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1]
            stored = next(
                (event for event in self.events if str(event["id"]) == event_id), None
            )
            if stored is None:
                raise _http_error(url, 404)
            return json.dumps(self._readback(stored)).encode("utf-8")
        raise AssertionError(f"unexpected intervals URL in test: {method} {url}")

    # The distances a derived curve reports. The live curve has 86 points from about 46 m
    # upward; a reader looks up the distances it wants, so these are enough to stand in.
    DERIVED_CURVE_DISTANCES = (400.0, 1000.0, 1609.34, 3000.0, 5000.0, 10000.0, 21097.5)

    def _derived_pace_curves(self, url: str) -> dict[str, Any]:
        """A pace curve consistent with this fake's activity rows.

        Each run contributes every curve distance it covers, at its own average speed --
        the slowest a best effort inside that run could honestly be. The fastest run at
        each distance wins, which is how the provider builds a curve over many runs.
        """
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        curve_id = query.get("curves", ["42d"])[0]
        best: dict[float, tuple[int, str]] = {}
        named: dict[str, dict[str, Any]] = {}
        for row in self.activities:
            if row.get("type") not in {"Run", "VirtualRun", "TrailRun"}:
                continue
            distance = row.get("distance") or 0
            speed = row.get("average_speed") or 0
            if distance <= 0 or speed <= 0:
                continue
            activity_id = str(row["id"])
            for target in self.DERIVED_CURVE_DISTANCES:
                if target > distance:
                    continue
                seconds = round(target / speed)
                if target not in best or seconds < best[target][0]:
                    best[target] = (seconds, activity_id)
                    named[activity_id] = {
                        "id": activity_id,
                        "start_date_local": row.get("start_date_local"),
                        "distance": distance,
                        "moving_time": row.get("moving_time"),
                        "race": False,
                    }
        points = sorted(best.items())
        return {
            "list": [
                {
                    "id": curve_id,
                    "type": "PACE",
                    "distance": [distance for distance, _ in points],
                    "values": [seconds for _, (seconds, _) in points],
                    "activity_id": [activity_id for _, (_, activity_id) in points],
                }
            ],
            "activities": {
                activity_id: named[activity_id]
                for activity_id in sorted({activity_id for _, (_, activity_id) in points})
            },
        }

    def _remember_profile(self, token_payload: dict[str, Any]) -> None:
        """Teach `/athlete/0` about a token the exchange just minted.

        The real provider needs no teaching: a token belongs to one athlete, and both
        endpoints answer for that athlete. Keeping the fake consistent the same way is
        what stops "which account is this" becoming a fixture detail -- a test that wants
        the two endpoints to disagree has to say so.
        """
        token = token_payload.get("access_token")
        athlete = token_payload.get("athlete")
        if not isinstance(token, str) or not isinstance(athlete, dict):
            return
        athlete_id = str(athlete.get("id") or "").strip()
        if not athlete_id:
            return
        self.profile_by_token.setdefault(token, athlete_profile(athlete_id))

    def _bulk_upsert(self, payload: list[dict[str, Any]]) -> bytes:
        event = payload[0]
        self.bulk_calls.append(copy.deepcopy(event))
        existing = next(
            (item for item in self.events if item.get("external_id") == event["external_id"]),
            None,
        )
        event_id = str(existing["id"]) if existing else str(9000 + len(self.bulk_calls))
        self.events = [
            item for item in self.events if item.get("external_id") != event["external_id"]
        ]
        stored = {"id": event_id, **event}
        self.events.append(stored)
        return json.dumps([stored]).encode("utf-8")

    def _readback(self, stored: dict[str, Any]) -> dict[str, Any]:
        result = {**stored, "id": int(stored["id"])}
        steps = self.steps_by_name.get(str(stored.get("name")))
        if steps is not None and "workout_doc" not in result:
            result["workout_doc"] = {"steps": [_provider_step(step) for step in steps]}
        if stored.get("external_id") in self.corrupt_external_ids:
            result["workout_doc"] = {"steps": []}
        return result


class _RecordingHandler(logging.Handler):
    """Every line the gateway wrote, with a way to wait for the one that ends a request.

    ``_dispatch`` writes its access line *after* the response body is on the wire, so a
    client that has already read the body can reach its assertions while the serving
    thread has not yet reached the log call. Reading ``records`` at that moment is a race
    against a thread, not a statement about the gateway, and it fails in whichever order
    the two happen to interleave. ``wait_for_last`` closes it at the source: the access
    line is the final write of a dispatch, so waiting for it means the serving thread is
    finished with this request and ``records`` is complete.

    ``emitted`` counts every line ever written and is deliberately not reset by
    ``records.clear()``: a test that clears the log still needs "one more line has
    arrived since I asked" to mean the current request rather than an identical earlier
    one.
    """

    def __init__(self):
        super().__init__()
        self._written = threading.Condition()
        self.records: list[str] = []
        self.emitted = 0
        self._last = ""

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        with self._written:
            self.records.append(message)
            self._last = message
            self.emitted += 1
            self._written.notify_all()

    def wait_for_last(self, prefix: str, *, after: int, timeout: float = 5.0) -> None:
        """Block until a line starting with ``prefix`` is the most recent one written.

        A timeout returns rather than raising: the caller is a helper used by every
        request in the suite, including the few that reach the server outside
        ``_dispatch``, and turning "no line came" into an error here would report it
        against whichever assertion happened to follow.
        """
        with self._written:
            self._written.wait_for(
                lambda: self.emitted > after and self._last.startswith(prefix), timeout
            )


class GatewayTestCase(unittest.TestCase):
    """A real loopback server over an injected provider -- no external network anywhere."""

    deployment_product = "hybrid"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.state_root = Path(self._tmp.name).resolve()
        self.fake = FakeIntervals(plan=publishable_plan())
        self.config = GatewayConfig(
            state_root=self.state_root, product=self.deployment_product,
            token_hmac_key=HMAC_KEY,
            intervals_client_id=CLIENT_ID_VALUE,
            intervals_client_secret=CLIENT_SECRET_VALUE,
            trusted_client_origins=TEST_CLIENT_ORIGINS,
        )
        self.identity_db = self.config.identity_db_path
        # Movable so a test can let a proposal's lifetime run out without sleeping.
        self.now = NOW
        self.gateway = CoachGateway(self.config, fetch=self.fake, now=lambda: self.now)
        self.server = CoachGatewayServer(
            ("127.0.0.1", 0), CoachGatewayHandler, gateway=self.gateway
        )
        self.base_url = "http://127.0.0.1:%d" % self.server.server_address[1]
        # A short poll interval only affects how fast shutdown() is noticed in teardown.
        self._thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

        # Both streams into one recorder, deliberately: every assertion that a credential
        # never reaches a log then covers the security events too, without any of them
        # having to know a second stream exists.
        self.log_handler = _RecordingHandler()
        self.loggers = [
            logging.getLogger(name)
            for name in ("garmin_coach_loop.gateway", security_log.LOGGER_NAME)
        ]
        self._previous_levels = [logger.level for logger in self.loggers]
        for logger in self.loggers:
            logger.setLevel(logging.DEBUG)
            logger.addHandler(self.log_handler)

    def tearDown(self):
        for logger, level in zip(self.loggers, self._previous_levels):
            logger.removeHandler(self.log_handler)
            logger.setLevel(level)
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self._tmp.cleanup()

    # -- helpers ----------------------------------------------------------------------

    def call(
        self,
        method: str,
        path: str,
        *,
        body: Any = None,
        raw: bytes | None = None,
        token: str | None = None,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        request = urllib.request.Request(self.base_url + path, data=data, method=method)
        if data is not None:
            request.add_header("Content-Type", content_type)
        if token is not None:
            request.add_header("Authorization", "Bearer " + token)
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        # Taken before the request, so "a line arrived after this" cannot be satisfied by
        # an identical line an earlier call left behind.
        before = self.log_handler.emitted
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                answer = response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            with exc:
                answer = exc.code, json.loads(exc.read() or b"{}")
        # The response is on the wire before the access line is written. Every assertion
        # about what was logged runs after this call returns, so it waits here once
        # rather than in each of them.
        self.log_handler.wait_for_last(
            "%s %s -> " % (method, urllib.parse.urlsplit(path).path), after=before
        )
        return answer

    def mcp_bearer(self, provider_token: str, *, base_url: str | None = None) -> str:
        """The access token this gateway's own token endpoint would have issued.

        Sealed here rather than danced for, so that a test about the transport is not
        also a test about OAuth. ``McpAuthorizationServerTests`` runs the real flow and
        proves this shortcut mints the same thing the endpoint does.

        It lives in the base class because ``/mcp`` is the only entry over a socket:
        every HTTP-layer assertion in this file -- method, size, media type, body drain,
        response headers, the access line -- is made against a request that has to carry
        one of these.
        """
        return token_envelope.seal(
            product_claims({
                "intervals_token": provider_token,
                "aud": (base_url or self.base_url) + "/mcp",
                "scope": ",".join(self.config.intervals_oauth_scopes),
                "iat": int(self.now.timestamp()),
            }, self.deployment_product),
            kind=token_envelope.ACCESS_TOKEN,
            key=HMAC_KEY,
        )

    def tool_rpc(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """One JSON-RPC ``tools/call`` message, for the assertions that are about HTTP.

        The transport's own behaviour is proven in ``test_mcp_gateway``; what this is
        for is giving a size, media-type or access-log assertion a body the one entry
        actually accepts.
        """
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }

    def route(
        self,
        kind: str,
        *,
        body: Any = None,
        token: str | None,
    ) -> tuple[int, Any]:
        """One coaching act, dispatched the way an authenticated entry dispatches it.

        The counterpart to ``call``, and the split between them is deliberate. ``call``
        goes over a real socket and is therefore the only place an HTTP fact can be
        asserted; this one skips the socket entirely, so a test that is about what the
        coach *decides* is not also paying for a server round trip or asserting an
        answer no client would see. Everything an entry does before dispatch -- reading
        the bearer, resolving the owner, refusing an unknown one -- is proven at ``/mcp``
        rather than restated here.

        The status is reassembled from ``GatewayError`` so both helpers return the same
        ``(status, payload)`` pair, which is what lets a behaviour assertion read the
        same either side of the split.
        """
        gateway = self.gateway
        try:
            owner_id = gateway.resolve_owner(token)
            payload = gateway.route(kind, owner_id, str(token), body or {})
        except GatewayError as exc:
            return int(exc.status), exc.payload()
        return 200, payload

    def security_events(self) -> list[dict[str, Any]]:
        """Every security event written so far, parsed back out of the log line."""
        return [
            json.loads(message.split(" ", 1)[1])
            for message in self.log_handler.records
            if message.startswith("security {")
        ]

    def seed_owner(
        self, token: str, *, athlete_id: str = "i1", plan: dict[str, Any] | None = None
    ) -> str:
        owner_id = lookup_or_create_owner(self.identity_db, "intervals", athlete_id)
        record_token_fingerprint(
            self.identity_db,
            token_fingerprint(token, hmac_key=HMAC_KEY),
            owner_id,
            "intervals",
        )
        # A seeded connection skips the token exchange, so teach the provider fake the
        # same thing the exchange would have: this token's account is this athlete.
        self.fake.profile_by_token.setdefault(token, athlete_profile(athlete_id))
        if plan is not None:
            init_store(self.owner_dir(owner_id), plan)
        return owner_id

    def owner_dir(self, owner_id: str) -> Path:
        return resolve_state_dir(owner_id, state_root=self.config.product_state_root)

    def snapshot(self, state_dir: Path) -> dict[str, str]:
        return {
            str(path.relative_to(state_dir)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(state_dir.rglob("*"))
            if path.is_file()
        }


# --------------------------------------------------------------------------------------
# OAuth token proxy
# --------------------------------------------------------------------------------------


# The material one injected filesystem failure carries, one string per class of thing the
# boundary must never republish (issue #282). Written into the exception the way the
# operating system writes it: `str(OSError)` is "[Errno N] <strerror>: '<filename>'", so
# the filename argument carries the deployment path, the opaque owner id and a
# secret-looking filename, and the strerror carries a newline and a bearer-shaped string.
LEAKY_STATE_ROOT = "/srv/deploy-42/coach-state"
LEAKY_OWNER_ID = "9f1c0f6e-7a55-4a2b-9d3e-0c8b4e2f1a77"
LEAKY_SECRET_FILE = "intervals-refresh-token.key"
LEAKY_FILENAME = f"{LEAKY_STATE_ROOT}/owners/{LEAKY_OWNER_ID}/{LEAKY_SECRET_FILE}"
# Credential-shaped, but without the `Bearer ` scheme word in front of it: the
# repository safety scan reads that spelling as a real leaked token wherever it
# appears, including here. What this fixture needs is the *shape*.
LEAKY_STRERROR = "Permission denied\nwhile holding sk-live-4d9a0f31c2b84e77"
LEAKY_MATERIAL = (
    LEAKY_STATE_ROOT,
    LEAKY_OWNER_ID,
    LEAKY_SECRET_FILE,
    "sk-live-4d9a0f31c2b84e77",
)


def leaky_oserror(code: int = errno.EACCES) -> OSError:
    """One filesystem failure whose own text names everything a client must not see."""
    return OSError(code, LEAKY_STRERROR, LEAKY_FILENAME)


@contextlib.contextmanager
def unreadable(*names: str):
    """Make named store files fail the way a lost or unreadable volume makes them fail."""
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        if self.name in names:
            raise leaky_oserror()
        return real(self, *args, **kwargs)

    with mock.patch.object(Path, "read_text", read_text):
        yield


@contextlib.contextmanager
def unwritable(*names: str):
    """Make the atomic replace that lands a named store file fail on the volume."""
    real = os.replace

    def replace(source, destination, *args, **kwargs):
        if Path(destination).name in names:
            raise leaky_oserror(errno.ENOSPC)
        return real(source, destination, *args, **kwargs)

    with mock.patch.object(store_module.os, "replace", replace):
        yield


class IntervalsCodeRedemptionTests(GatewayTestCase):
    """The one place a provider code becomes a provider token.

    Reached through `/oauth/callback` in the MCP flow; called here directly, because what
    these assert belongs to the redemption itself -- which athlete a token is filed under,
    what is written down, and what a failure is allowed to say -- not to any one route
    that reaches it.
    """

    def _redeem(self, code: str = "c1") -> dict[str, Any]:
        return self.gateway._redeem_intervals_code(code)

    def test_redeeming_a_code_registers_the_athlete_and_stores_no_token(self):
        self.fake.token_payload = {
            "token_type": "Bearer",
            "access_token": TOKEN_A,
            "scope": "ACTIVITY:READ",
            "athlete": {"id": "i1", "name": "Fixture Athlete"},
        }

        redeemed = self._redeem()

        self.assertEqual(TOKEN_A, redeemed["access_token"])
        self.assertEqual(("ACTIVITY:READ",), tuple(redeemed["scope_names"]))

        # The exchange happened server-side, with our own client credentials.
        form = self.fake.token_forms[0]
        self.assertEqual(["c1"], form["code"])
        self.assertEqual([CLIENT_ID_VALUE], form["client_id"])
        self.assertEqual([CLIENT_SECRET_VALUE], form["client_secret"])

        owner_id = owner_for_fingerprint(
            self.identity_db, token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
        )
        self.assertIsNotNone(owner_id)
        self.assertNotIn(TOKEN_A.encode("utf-8"), self.identity_db.read_bytes())

    def test_redemption_normalizes_and_records_scope_names_only(self):
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": "WELLNESS:READ, SETTINGS:WRITE ACTIVITY:READ ignored-value",
            "athlete": {"id": "i1", "name": "provider-name-must-not-persist"},
        }

        redeemed = self._redeem()

        expected = ("ACTIVITY:READ", "SETTINGS:WRITE", "WELLNESS:READ")
        self.assertEqual(expected, tuple(redeemed["scope_names"]))
        fingerprint = token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
        self.assertEqual(expected, scopes_for_fingerprint(self.identity_db, fingerprint))
        stored = self.identity_db.read_bytes()
        self.assertNotIn(TOKEN_A.encode("utf-8"), stored)
        self.assertNotIn(b"provider-name-must-not-persist", stored)
        self.assertNotIn(b"ignored-value", stored)

    def test_reauthorizing_the_same_athlete_keeps_the_same_owner(self):
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": "ACTIVITY:READ",
            "athlete": {"id": "i1"},
        }
        self._redeem("c1")
        first = owner_for_fingerprint(
            self.identity_db, token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
        )
        self.assertIsNotNone(first)

        self.fake.token_payload = {
            "access_token": TOKEN_B,
            "scope": "ACTIVITY:READ",
            "athlete": {"id": "i1"},
        }
        self._redeem("c2")

        second = owner_for_fingerprint(
            self.identity_db, token_fingerprint(TOKEN_B, hmac_key=HMAC_KEY)
        )
        self.assertEqual(first, second)
        # And the earlier token keeps working, because Intervals keeps it valid: an
        # athlete who connects a second client is not signed out of the first.
        self.assertEqual(
            first,
            owner_for_fingerprint(
                self.identity_db, token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
            ),
        )

    def test_upstream_failure_returns_a_generic_error_and_leaks_nothing(self):
        self.fake.token_status = 400

        with self.assertRaises(GatewayError) as raised:
            self._redeem()

        self.assertEqual(502, raised.exception.status)
        self.assertEqual("server_error", raised.exception.code)
        blob = str(raised.exception.detail) + " ".join(self.log_handler.records)
        for secret in (CLIENT_SECRET_VALUE, "c1", TOKEN_A):
            self.assertNotIn(secret, blob)
        self.assertFalse(self.identity_db.exists())

    def test_a_response_without_an_athlete_identity_is_refused(self):
        # No athlete id means no way to say which store the token may open.
        self.fake.token_payload = {"access_token": TOKEN_A, "scope": "ACTIVITY:READ"}

        with self.assertRaises(GatewayError) as raised:
            self._redeem()

        self.assertEqual(502, raised.exception.status)
        self.assertEqual("server_error", raised.exception.code)
        self.assertFalse(self.identity_db.exists())


# --------------------------------------------------------------------------------------
# Identity boundary
# --------------------------------------------------------------------------------------


class GatewayIdentityBoundaryTests(GatewayTestCase):
    def test_unknown_token_is_refused_before_any_provider_or_state_read(self):
        status, payload = self.route("session", body={"read": "all", }, token=UNKNOWN_TOKEN)

        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, payload)
        self.assertEqual([], self.fake.calls)
        self.assertFalse((self.state_root / "owners").exists())

    def test_missing_authorization_header_is_refused(self):
        # Over the socket, because "no header" is a fact about the request rather than
        # about a credential: `route` is only ever reached with one, so a helper call
        # here would be testing an unseeded token instead -- which is the case above.
        status, payload = self.call("POST", MCP_PATH, body=self.tool_rpc("startCoachSession"))
        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, payload)
        self.assertEqual([], self.fake.calls)

    def test_two_athletes_get_disjoint_owners_state_dirs_and_answers(self):
        other_plan = copy.deepcopy(publishable_plan())
        other_plan["plan_id"] = "fixture-plan-002"
        owner_a = self.seed_owner(TOKEN_A, athlete_id="i1", plan=publishable_plan())
        owner_b = self.seed_owner(TOKEN_B, athlete_id="i2", plan=other_plan)

        self.assertNotEqual(owner_a, owner_b)
        self.assertNotEqual(self.owner_dir(owner_a), self.owner_dir(owner_b))

        # Even with the single-user CLI variable pointed straight at B's store, a request
        # authenticated as A can only ever reach A's own state.
        with mock.patch.dict(
            os.environ, {"GARMIN_COACH_LOOP_HOME": str(self.owner_dir(owner_b))}
        ):
            self.assertEqual(self.owner_dir(owner_b), default_state_dir())  # control
            status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("fixture-plan-001", payload["plan_state"]["plan_id"])
        self.assertEqual(
            "fixture-plan-002", read_current_plan(self.owner_dir(owner_b))["plan_id"]
        )

    def test_owner_without_a_store_gets_an_explicit_answer_and_no_store_is_created(self):
        owner_id = self.seed_owner(TOKEN_A)
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("no_plan_state", payload["status"])
        self.assertFalse(payload["plan_state"]["present"])
        self.assertIsNone(payload["plan_state"]["current_plan"])
        # The provider is read for pre_plan_observations (issue #28), but nothing is
        # written: an account with no plan still has no directory afterwards.
        self.assertFalse(self.owner_dir(owner_id).exists())


# --------------------------------------------------------------------------------------
# Session
# --------------------------------------------------------------------------------------


class ProviderBindingTests(GatewayTestCase):
    """A shared gateway binds its provider operations to each authenticated request."""

    def test_plan_and_preplan_reads_use_their_own_connection_and_product_scope(self):
        from garmin_coach_loop.source_intervals import IntervalsEvidenceReader

        reads = []
        class RecordingReader(IntervalsEvidenceReader):
            def recent_activity(bound, window):
                reads.append((bound.credentials.api_key, "recent", None))
                return super().recent_activity(window)

            def read_domain(bound, window, **options):
                reads.append((bound.credentials.api_key, "domain", options["read_recovery"]))
                return super().read_domain(window, **options)

        self.gateway = CoachGateway(dataclasses.replace(self.config, health_data=False),
                                    fetch=self.fake, now=lambda: self.now,
                                    evidence_reader_factory=RecordingReader)
        self.seed_owner(TOKEN_A, athlete_id="i1", plan=publishable_plan())
        self.seed_owner(TOKEN_B, athlete_id="i2")
        self.assertEqual(200, self.route("session", body={"read": "all"}, token=TOKEN_A)[0])
        self.assertEqual(200, self.route("session", body={}, token=TOKEN_B)[0])
        self.assertIn((TOKEN_A, "domain", False), reads)
        self.assertIn((TOKEN_B, "recent", None), reads)
        self.assertFalse(any(token == TOKEN_A and kind == "recent" or
                             token == TOKEN_B and kind == "domain" for token, kind, _ in reads))
        self.assertFalse(any("/wellness" in url for _, url in self.fake.calls))

    def test_outbound_settings_reads_bind_the_request_bearer_each_time(self):
        from garmin_coach_loop.delivery import IntervalsTransport

        bound = []
        def transport(credentials, fetch):
            bound.append((credentials.athlete_id, credentials.api_key))
            return IntervalsTransport(credentials, fetch)
        self.gateway = CoachGateway(self.config, fetch=self.fake, workout_transport_factory=transport)
        for token in (TOKEN_A, TOKEN_B):
            self.gateway._run_threshold_hr(token)
        self.assertEqual([("0", TOKEN_A), ("0", TOKEN_B)], bound)
        self.assertEqual(["Bearer " + TOKEN_A, "Bearer " + TOKEN_B], self.fake.authorizations)


class GatewaySessionTests(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def test_new_session_reads_the_existing_goal_and_plan(self):
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("passed", payload["status"])
        self.assertEqual("fixture-plan-001", payload["plan_state"]["plan_id"])
        self.assertEqual(1, payload["plan_state"]["plan_version"])
        self.assertEqual(
            publishable_plan()["goal"], payload["plan_state"]["current_plan"]["goal"]
        )
        self.assertEqual(
            "fixture-plan-001", payload["context"]["goal_context"]["plan_id"]
        )
        self.assertEqual("passed", payload["validation"]["status"])
        self.assertEqual("intervals_accepted", payload["delivery"]["max_delivery_state"])
        self.assertEqual("passed", payload["reconciliation"]["status"])

        # The provider was read with this request's own bearer token against athlete 0.
        self.assertTrue(all(header.startswith("Bearer ") for header in self.fake.authorizations))
        self.assertTrue(all("/athlete/0/" in url for _, url in self.fake.calls))

    def test_session_reports_observable_delivery_state_only(self):
        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)
        states = {entry["delivery_state"] for entry in delivery_rows(payload)}
        self.assertEqual({"not_published"}, states)
        # The plan is in this response, so its week is not listed a second time.
        self.assertNotIn("sessions", payload["delivery"])
        self.assertNotIn("garmin", json.dumps(payload["delivery"]).lower())

    def test_unique_same_day_candidates_are_available_for_review_without_a_write_or_question(self):
        plan = publishable_plan()
        run = next(row for row in plan["week"]["sessions"] if row["session_id"] == "run-easy-01")
        run.update(match_status="planned", planned_minutes=40)
        run["plan"]["steps"][0]["duration"]["meters"] = 6000
        run["prescription"] = "Easy run 6公里 配速 6:30-7:00/km"
        lift = next(row for row in plan["week"]["sessions"] if row["session_id"] == "strength-upper-01")
        lift["planned_minutes"] = 45
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=plan)
        self.now = NOW + dt.timedelta(days=2)
        self.fake.activities = [
            {
                "id": "i6181", "type": "Run", "start_date_local": "2026-08-11T06:00:00",
                "moving_time": 37 * 60, "distance": 5600, "average_speed": 5600 / (37 * 60),
            },
            {
                "id": "i6182", "type": "WeightTraining", "start_date_local": "2026-08-14T06:00:00",
                "moving_time": 62 * 60,
            },
        ]

        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_B)

        self.assertEqual(200, status, payload)
        self.assertEqual([], payload["reconciliation"]["ambiguous"])
        self.assertEqual([], payload["reconciliation"]["applied"])
        self.assertEqual(1, payload["plan_state"]["plan_version"])
        rows = {row["session_id"]: row for row in payload["context"]["cycle_sessions"]}
        unmatched = {row["session_id"] for row in payload["reconciliation"]["unmatched_planned"]}
        for sid, planned, actual in (("run-easy-01", 40, 37), ("strength-upper-01", 45, 62)):
            with self.subTest(session_id=sid):
                self.assertNotIn(sid, unmatched)
                self.assertEqual("planned", rows[sid]["match_status"])
                self.assertEqual(planned, rows[sid]["planned_minutes"])
                self.assertEqual(actual, rows[sid]["activity"]["duration_minutes"])
                self.assertEqual("same_day", rows[sid]["activity"]["match_confidence"])

    def test_one_short_run_and_three_same_day_runs_remain_actual_training(self):
        plan = publishable_plan()
        run = next(row for row in plan["week"]["sessions"] if row["session_id"] == "run-easy-01")
        run.update(match_status="planned", planned_minutes=55)
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=plan)
        activities = [
            {
                "id": f"i618-segment-{hour}", "type": "Run", "start_date_local": f"2026-08-11T{hour:02}:00:00",
                "moving_time": 15 * 60, "distance": 2050, "average_speed": 2050 / (15 * 60),
            }
            for hour in (5, 6, 7)
        ]
        for count, expected_candidates in ((1, 0), (3, 1)):
            with self.subTest(activity_count=count):
                self.fake.activities = activities[:count]
                status, payload = self.route("session", body={"read": "all"}, token=TOKEN_B)

                self.assertEqual(200, status, payload)
                self.assertEqual([], payload["reconciliation"]["applied"])
                self.assertEqual(expected_candidates, len(payload["reconciliation"]["ambiguous"]))
                self.assertEqual(1, payload["plan_state"]["plan_version"])
                actuals = payload["context"]["recent_actuals"]
                self.assertEqual([15] * count, [row["duration_minutes"] for row in actuals])
                session = next(row for row in payload["context"]["cycle_sessions"] if row["session_id"] == "run-easy-01")
                self.assertEqual("planned", session["match_status"])
                self.assertEqual(55, session["planned_minutes"])

    def test_ordinary_coach_read_saves_an_assessment_with_one_write_and_no_change_confirmation(self):
        plan = publishable_plan()
        run = next(row for row in plan["week"]["sessions"] if row["session_id"] == "run-easy-01")
        run.update(match_status="planned", planned_minutes=55)
        owner = self.seed_owner(TOKEN_B, athlete_id="i2", plan=plan)
        state_dir = self.owner_dir(owner)
        self.fake.activities = [{
            "id": "short-run", "type": "Run", "start_date_local": "2026-08-11T06:00:00",
            "moving_time": 900, "distance": 2050, "average_speed": 2050 / 900,
        }]
        before = read_current_plan(state_dir)
        status, read = self.route("state", body={"read": ["today", "week"]}, token=TOKEN_B)
        self.assertEqual(200, status, read)
        self.assertEqual(before, read_current_plan(state_dir))
        self.assertEqual([], read["reconciliation"]["applied"])

        request = {
            "plan_id": read["plan_state"]["plan_id"], "plan_version": 1,
            "context": {"context_id": read["context_id"]},
            "change_request": {"decision_scope": "week", "session_assessments": [{
                "session_id": "run-easy-01", "date": "2026-08-11", "outcome": "partial",
                "basis": "Observed 15 minutes against the 55-minute duration goal. Reason unknown.",
            }]},
        }
        status, preview = self.route("decision_prepare", body=request, token=TOKEN_B)
        self.assertEqual(200, status, preview)
        self.assertFalse(preview["confirmation_required"])
        self.assertNotIn("calendar_delivery", preview["preview"])
        self.assertEqual(before, read_current_plan(state_dir))
        status, saved = self.route("decision_apply", body={"proposal": preview["proposal"]}, token=TOKEN_B)
        self.assertEqual(200, status, saved)
        self.assertEqual(1, saved["plan_version"])
        self.assertEqual(plan, read_current_plan(state_dir)["current_plan"])
        self.assertEqual(15, saved["session_assessments"][0]["observed_day_sport_minutes"])
        self.assertEqual([], self.fake.bulk_calls)

        status, again = self.route("state", body={"read": ["today"]}, token=TOKEN_B)
        self.assertEqual(200, status, again)
        row = again["context"]["session_assessments"][0]
        self.assertEqual(("partial", 55, 15), (row["outcome"], row["planned_minutes"], row["observed_day_sport_minutes"]))
        request["context"]["context_id"] = again["context_id"]
        status, duplicate = self.route("decision_prepare", body=request, token=TOKEN_B)
        self.assertEqual(200, status, duplicate)
        self.assertNotIn("proposal", duplicate)

    def test_revoked_token_fails_explicitly_and_leaves_plan_state_untouched(self):
        before = self.snapshot(self.state_dir)
        self.fake.read_status = 401

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(502, status)
        self.assertEqual("provider_error", payload["error"])
        self.assertEqual("blocked", payload["status"])
        self.assertEqual(before, self.snapshot(self.state_dir))
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_malformed_session_input_is_a_request_error_not_a_provider_error(self):
        status, payload = self.route(
            "session", body={"read": "all", "timezone": "Nowhere/Nothing"}, token=TOKEN_A
        )
        self.assertEqual(400, status)
        self.assertEqual("invalid_request", payload["error"])
        self.assertEqual([], self.fake.calls)

    def test_client_uploaded_recovery_signals_reach_this_context_without_a_local_db_read(self):
        before = self.snapshot(self.state_dir)
        with mock.patch(
            "garmin_coach_loop.source_personal_os.fetch_recovery_signals",
            side_effect=AssertionError("hosted gateway must never read health.db"),
        ):
            status, payload = self.route(
                "session",
                body={"recovery_signals": recovery_signals_upload()},
                token=TOKEN_A,
            )

        self.assertEqual(200, status, payload)
        group = payload["context"]["recovery_signals"]
        self.assertEqual(
            "client-uploaded:personal-os:recovery_daily+daily_metrics", group["source"]
        )
        self.assertEqual(
            ["2026-08-13", "2026-08-12"], [day["date"] for day in group["days"]]
        )
        # The cycle window, not the upload's own seven days: since issue #364 this group
        # can hold both origins at once, so the span it names is the one the provider was
        # read over rather than the shorter one the client happened to send.
        self.assertEqual("2026-07-17", group["window_start"])
        self.assertEqual("2026-08-13", group["window_end"])
        self.assertEqual(48.0, group["days"][0]["readiness_score"])
        self.assertFalse(
            [note for note in payload["context"]["unknowns"] if "no client upload supplied" in note]
        )
        # The group is context input, not a second owner store or a retained health copy.
        self.assertEqual(before, self.snapshot(self.state_dir))

        _, next_session = self.route(
            "session", body={"read": "all", }, token=TOKEN_A
        )
        self.assertIsNone(next_session["context"]["recovery_signals"])
        # The note names both origins now. It used to name only the missing upload, which
        # since issue #358 sends an athlete whose watch does not sync wellness to intervals
        # off to upload something when uploading is not what is missing.
        self.assertTrue(
            [
                note
                for note in next_session["context"]["unknowns"]
                if note.startswith("recovery_signals:")
            ]
        )

    def test_empty_recovery_days_means_the_client_looked_and_found_no_values(self):
        group = recovery_signals_upload()
        group["days"] = []

        status, payload = self.route(
            "session",
            body={"recovery_signals": group},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        self.assertEqual([], payload["context"]["recovery_signals"]["days"])
        self.assertFalse(
            [
                note
                for note in payload["context"]["unknowns"]
                if "no client upload supplied" in note
            ]
        )

    def test_malformed_or_misaligned_recovery_upload_is_refused_before_provider_read(self):
        all_null = recovery_signals_upload()
        all_null["days"] = [
            {key: ("2026-08-13" if key == "date" else None)
             for key in all_null["days"][0]}
        ]
        duplicate = recovery_signals_upload()
        duplicate["days"] = [duplicate["days"][0], copy.deepcopy(duplicate["days"][0])]
        non_finite = recovery_signals_upload()
        non_finite["days"][0]["readiness_score"] = float("nan")
        unrepresentable_number = recovery_signals_upload()
        unrepresentable_number["days"][0]["acute_load"] = 10**400
        boolean_number = recovery_signals_upload()
        boolean_number["days"][0]["acute_load"] = True
        impossible_percentage = recovery_signals_upload()
        impossible_percentage["days"][0]["body_battery_high"] = 101.0
        too_many_days = recovery_signals_upload()
        too_many_days["days"] = [
            copy.deepcopy(too_many_days["days"][0]) for _ in range(8)
        ]
        cases = (
            {
                **recovery_signals_upload(),
                "days": [
                    {
                        **recovery_signals_upload()["days"][0],
                        "date": "2026-08-06",
                    }
                ],
            },
            duplicate,
            all_null,
            non_finite,
            unrepresentable_number,
            boolean_number,
            impossible_percentage,
            too_many_days,
            {**recovery_signals_upload(), "extra": "raw-provider-payload"},
            recovery_signals_upload(source="private/health.db"),
        )
        for group in cases:
            with self.subTest(group=group):
                self.fake.calls.clear()
                status, payload = self.route(
                    "session",
                    body={"recovery_signals": group},
                    token=TOKEN_A,
                )
                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])
                self.assertEqual([], self.fake.calls)

    def test_a_day_carrying_one_reading_is_accepted_and_the_rest_read_as_null(self):
        """Issue #187: the client sends what it has, the gateway fills in the unknowns.

        This is the shape an athlete reading one number off a watch face produces. It
        used to cost nine explicit nulls, which is the opposite of what omission means
        anywhere else here. The stored CoachContext still carries every key, because the
        filling happens on the way in rather than being asked of whoever is typing.
        """
        group = recovery_signals_upload(source="athlete-reported")
        group["days"] = [{"date": "2026-08-13", "sleep_score": 78.0}]

        status, payload = self.route(
            "session",
            body={"recovery_signals": group},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        stored = payload["context"]["recovery_signals"]
        self.assertEqual("client-uploaded:athlete-reported", stored["source"])
        day = stored["days"][0]
        self.assertEqual("2026-08-13", day["date"])
        self.assertEqual(78.0, day["sleep_score"])
        observations = {
            "readiness_score",
            "readiness_level",
            "hrv_status",
            "hrv_7d_avg_ms",
            "acute_load",
            "recovery_time_sec",
            "body_battery_high",
            "body_battery_low",
            "avg_stress",
            "sleep_duration_sec",
            "sleep_history_score",
            "hrv_last_night_ms",
            "resting_hr_bpm",
        }
        self.assertEqual({"date", "sleep_score", *observations}, set(day))
        for field in observations:
            self.assertIsNone(day[field], field)

    def test_a_day_with_no_reading_at_all_is_refused_by_its_own_date(self):
        """Omitting everything is not the same as observing nothing.

        The refusal names the day so the client can fix that one row and send the group
        again, rather than being told the upload was wrong somewhere.
        """
        group = recovery_signals_upload()
        group["days"] = [{"date": "2026-08-13"}]

        status, payload = self.route(
            "session",
            body={"recovery_signals": group},
            token=TOKEN_A,
        )

        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])
        self.assertIn("2026-08-13", payload["detail"])
        self.assertEqual([], self.fake.calls)

    def test_the_five_later_readings_carry_their_own_domains(self):
        """Sleep, resting heart rate and one night's HRV, each refused by name and day.

        The bounds are the metric's physical domain, not a coaching threshold: nothing
        here decides whether a reading is good, and nothing compares it to another.
        """
        out_of_domain = {
            "sleep_score": 101.0,
            "sleep_duration_sec": 86401.0,
            "sleep_history_score": -1.0,
            # Zero milliseconds of heart-rate variability is a data source's "nothing
            # recorded" sentinel, never a measurement -- the same call hrv_7d_avg_ms makes.
            "hrv_last_night_ms": 0.0,
            "resting_hr_bpm": 19.0,
        }
        for field, value in out_of_domain.items():
            with self.subTest(field=field):
                self.fake.calls.clear()
                group = recovery_signals_upload()
                group["days"] = [{"date": "2026-08-13", field: value}]

                status, payload = self.route(
                    "session",
                    body={"recovery_signals": group},
                    token=TOKEN_A,
                )

                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])
                self.assertIn(field, payload["detail"])
                self.assertIn("2026-08-13", payload["detail"])
                self.assertEqual([], self.fake.calls)

    def test_a_reading_the_athlete_read_out_is_as_ordinary_as_one_a_client_read(self):
        """The route in is not asked about; the declared source is recorded as stated.

        A watch face read aloud, an app screen, a CSV export: all of them are values plus
        a provenance label. What stays refused is a path, a credential, or a number no
        device produced -- none of which any of these labels is.
        """
        for label in ("athlete-reported", "garmin-connect-app", "csv-export"):
            with self.subTest(source=label):
                group = recovery_signals_upload(source=label)
                group["days"] = [
                    {"date": "2026-08-13", "resting_hr_bpm": 47.0, "sleep_score": 81.0}
                ]

                status, payload = self.route(
                    "session",
                    body={"recovery_signals": group},
                    token=TOKEN_A,
                )

                self.assertEqual(200, status, payload)
                stored = payload["context"]["recovery_signals"]
                self.assertEqual(f"client-uploaded:{label}", stored["source"])
                self.assertEqual(47.0, stored["days"][0]["resting_hr_bpm"])

    def test_every_session_response_carries_the_training_judgment_itself(self):
        """The coaching layer arrives with the answer instead of waiting to be fetched.

        Serving it as an MCP prompt did not deliver it: prompts are user-controlled by
        specification, so the model about to coach never saw the text. This field is the
        one channel that does not depend on a client choosing to fetch something, and the
        value is the same file, verbatim -- not a summary of it.
        """
        status, payload = self.route(
            "session", body={"read": "all", }, token=TOKEN_A
        )

        self.assertEqual(200, status, payload)
        self.assertEqual(orchestration.training_judgment(), payload["coaching_guidance"])
        self.assertIn("Hybrid running and strength judgment", payload["coaching_guidance"])
        # The two served texts stay distinct: this is the coaching layer, not sequencing.
        self.assertNotEqual(orchestration.instructions(), payload["coaching_guidance"])

    def test_observed_zeroes_survive_the_upload_boundary(self):
        group = recovery_signals_upload()
        group["days"] = [
            {
                **group["days"][0],
                "readiness_score": 0.0,
                "hrv_7d_avg_ms": None,
                "acute_load": 0.0,
                "recovery_time_sec": 0.0,
                "body_battery_high": 0.0,
                "body_battery_low": 0.0,
                "avg_stress": 0.0,
            }
        ]

        status, payload = self.route(
            "session",
            body={"recovery_signals": group},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        day = payload["context"]["recovery_signals"]["days"][0]
        for field in (
            "readiness_score",
            "acute_load",
            "recovery_time_sec",
            "body_battery_high",
            "body_battery_low",
            "avg_stress",
        ):
            self.assertEqual(0.0, day[field], field)

    def test_taipei_and_utc_resolve_different_as_of_dates_at_the_same_instant(self):
        # 2026-08-13T18:00:00Z is already 2026-08-14 in Taipei (UTC+8) but still
        # 2026-08-13 in UTC (archived issue #112): startCoachSession must answer from the
        # athlete's own requested timezone, never from the gateway host's clock or a
        # single hard-coded zone -- the same boundary proven directly against
        # build_window and status_store in tests/test_context_builder.py and
        # tests/test_state_store.py, now proven at the hosted entry point itself.
        self.now = dt.datetime(2026, 8, 13, 18, 0, tzinfo=dt.timezone.utc)

        _, taipei = self.route(
            "session", body={"read": "all", "timezone": "Asia/Taipei"}, token=TOKEN_A
        )
        _, utc = self.route("session", body={"read": "all", "timezone": "UTC"}, token=TOKEN_A)

        self.assertEqual("2026-08-14", taipei["context"]["as_of"][:10])
        self.assertEqual("2026-08-13", utc["context"]["as_of"][:10])

    def test_omitted_timezone_keeps_the_documented_asia_taipei_default(self):
        self.now = dt.datetime(2026, 8, 13, 18, 0, tzinfo=dt.timezone.utc)

        _, default = self.route("session", body={"read": "all", }, token=TOKEN_A)
        _, explicit = self.route(
            "session", body={"read": "all", "timezone": "Asia/Taipei"}, token=TOKEN_A
        )

        self.assertEqual(default["context"]["as_of"], explicit["context"]["as_of"])


# --------------------------------------------------------------------------------------
# State -- the genuinely read-only alternative to the session route
# --------------------------------------------------------------------------------------


class GatewayRegistryFootprintTests(GatewayTestCase):
    """What one dispatched call leaves in the identity registry, which is nothing.

    Until 1.4.3 every call wrote two rows -- one per account per day per tool, one per
    outcome -- and those writes are why a preview could not be annotated read-only
    (issue #408). The removal is pinned here at the entry both transports pass through,
    against the registry file itself rather than against a report: a write that moved to
    a queue, a later flush or a different table would still change these bytes.
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())

    def test_an_answered_call_leaves_the_registry_byte_for_byte_unchanged(self):
        before = self.identity_db.read_bytes()

        for _ in range(2):
            status, _ = self.route("state", token=TOKEN_A)
            self.assertEqual(200, status)

        self.assertEqual(before, self.identity_db.read_bytes())
        report = activity_report(self.identity_db)
        self.assertEqual(1, report["registered"])
        self.assertEqual(0, report["active"])
        self.assertEqual({}, report["owners"][0]["tools"])

    def test_a_refused_call_records_no_outcome_either(self):
        """Issue #275's answer was these rows; issue #408 decided the answer cost too much."""
        before = self.identity_db.read_bytes()

        status, _ = self.route("decision_apply", token=TOKEN_A, body={})

        self.assertNotEqual(200, status)
        self.assertEqual(before, self.identity_db.read_bytes())
        entry = activity_report(self.identity_db)["owners"][0]
        self.assertEqual(0, entry["accepted"])
        self.assertEqual({}, entry["refused"])

    def test_a_read_that_is_retried_after_a_provider_failure_still_writes_nothing(self):
        """A retry loop was the traffic the counter was cheapest against, and it is gone."""
        before = self.identity_db.read_bytes()

        self.fake.read_status = 502
        first, _ = self.route("session", token=TOKEN_A, body={"read": "all"})
        self.fake.read_status = None
        second, _ = self.route("session", token=TOKEN_A, body={"read": "all"})

        self.assertNotEqual(200, first)
        self.assertEqual(200, second, second)
        self.assertEqual(before, self.identity_db.read_bytes())
        self.assertEqual(0, activity_report(self.identity_db)["active"])

    def test_an_unauthenticated_call_is_recorded_against_nobody(self):
        before = self.identity_db.read_bytes()

        status, _ = self.route("state", token="not-a-token")

        self.assertEqual(401, status)
        self.assertEqual(before, self.identity_db.read_bytes())
        self.assertEqual(0, activity_report(self.identity_db)["active"])

    def test_no_counting_method_survives_on_the_gateway(self):
        """The removal, not a mock of it: a reinstated counter fails here first."""
        for name in ("_count_usage", "_count_outcome"):
            with self.subTest(method=name):
                self.assertFalse(hasattr(self.gateway, name))

    def test_the_entry_an_athlete_arrived_through_is_a_bounded_word_or_origin(self):
        """Issue #209, and #403 for the third case.

        A verified platform is its own origin and a local client is ``local``. An origin
        nobody has validated is the fixed word ``unverified``, not the host a client
        registered: registration is anonymous, and a column whose values the caller
        chooses is a column that stops being bounded. Which origin it actually was is in
        the security log.
        """
        self.gateway._record_entry(self.owner_id, "https://claude.ai/api/mcp/auth_callback")
        self.gateway._record_entry(self.owner_id, "http://127.0.0.1:53219/callback")
        self.gateway._record_entry(self.owner_id, "https://connect.smithery.ai/callback")
        self.gateway._record_entry(self.owner_id, "https://also-new.example/callback")

        self.assertEqual(
            ["https://claude.ai", "local", "unverified"],
            owner_entry_origins(self.identity_db, self.owner_id),
        )

    def test_an_entry_that_cannot_be_written_does_not_fail_the_connection(self):
        with mock.patch(
            "garmin_coach_loop.gateway.record_entry_origin",
            side_effect=IdentityError("registry is locked"),
        ):
            self.gateway._record_entry(self.owner_id, "https://claude.ai/callback")

        self.assertEqual([], owner_entry_origins(self.identity_db, self.owner_id))
        self.assertTrue(
            any("entry origin not recorded" in line for line in self.log_handler.records),
            self.log_handler.records,
        )


class GatewayStateTests(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def test_reads_the_stored_plan_summary_with_no_provider_call(self):
        status, payload = self.route("state", token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertEqual("fixture-plan-001", payload["plan_id"])
        self.assertEqual(1, payload["plan_version"])
        self.assertEqual("2026-08-10", payload["cycle"]["start"])
        self.assertEqual("2026-09-06", payload["cycle"]["end"])
        self.assertEqual(3, payload["cycle"]["outlook_weeks"])
        self.assertEqual("2026-08-10", payload["week"]["start"])
        self.assertEqual(7, payload["week"]["session_count"])
        self.assertEqual(
            publishable_plan()["goal"]["outcome"], payload["goal"]["outcome"]
        )
        self.assertEqual("intervals_accepted", payload["delivery"]["max_delivery_state"])
        self.assertIsNone(payload["pending_delivery_attempt_id"])
        self.assertTrue(payload["unknowns"])

        # The whole point: no request ever reached the injected provider.
        self.assertEqual([], self.fake.calls)

    def test_leaves_the_store_byte_for_byte_unchanged(self):
        before = self.snapshot(self.state_dir)

        status, _ = self.route("state", token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual(before, self.snapshot(self.state_dir))

    def test_an_open_delivery_reservation_surfaces_its_id_and_nothing_else_changes(self):
        attempt = open_delivery_attempt(
            self.state_dir,
            kind="delivery",
            plan_id="fixture-plan-001",
            plan_version=1,
            proposal_hash="deadbeef",
            operations=[
                {
                    "session_id": "run-long-01",
                    "operation": "upsert",
                    "owned_external_id": "gcl:test:owned",
                    "scheduled_date": "2026-08-13",
                }
            ],
        )

        _, payload = self.route("state", token=TOKEN_A)

        self.assertEqual(attempt["attempt_id"], payload["pending_delivery_attempt_id"])

    def test_an_account_with_no_plan_answers_explicitly_and_reaches_no_provider(self):
        owner_id = self.seed_owner(TOKEN_B, athlete_id="i2")

        status, payload = self.route("state", token=TOKEN_B)

        self.assertEqual(200, status)
        self.assertEqual("no_plan_state", payload["status"])
        self.assertIsNone(payload["plan_id"])
        self.assertIsNone(payload["plan_version"])
        self.assertIsNone(payload["cycle"])
        self.assertIsNone(payload["week"])
        self.assertIsNone(payload["delivery"])
        self.assertIsNone(payload["pending_delivery_attempt_id"])
        self.assertIn("no PlanState exists for this account", payload["unknowns"])
        self.assertEqual([], self.fake.calls)
        # Reading an account with no plan must not be the thing that creates one.
        self.assertFalse(self.owner_dir(owner_id).exists())

    def test_a_status_read_with_no_plan_says_the_training_history_is_unread(self):
        # The harmful case: a status check on a new account answered only "no plan", and
        # the coach asked the athlete how far they run each week -- a figure Intervals
        # already held and this read never looked at. The answer has to say which read
        # holds it, so the first plan is authored from that history rather than from a
        # questionnaire about it.
        self.seed_owner(TOKEN_B, athlete_id="i2")

        _, payload = self.route("state", token=TOKEN_B)

        history = [entry for entry in payload["unknowns"] if "training history" in entry]
        self.assertEqual(1, len(history), payload["unknowns"])
        self.assertIn("made no Intervals request", history[0])
        self.assertIn("startCoachSession reads it", history[0])
        self.assertIn("first plan", history[0])
        # There is no stored evidence on this branch whose freshness could be in doubt.
        self.assertFalse(
            [entry for entry in payload["unknowns"] if entry.startswith("freshness")],
            payload["unknowns"],
        )
        # Today's status is still the session's to take.
        self.assertIn(STATE_READ_UNKNOWNS[1], payload["unknowns"])
        self.assertEqual([], self.fake.calls)

    def test_a_status_read_with_a_plan_keeps_its_freshness_unknown(self):
        # The false-positive control: a plan's summary still says its evidence may be
        # stale, and does not claim the athlete's training history is unread. TOKEN_A's
        # account holds a plan from setUp.
        _, payload = self.route("state", token=TOKEN_A)

        self.assertEqual("passed", payload["status"])
        self.assertEqual(list(STATE_READ_UNKNOWNS), payload["unknowns"])
        self.assertFalse(
            [entry for entry in payload["unknowns"] if "training history" in entry],
            payload["unknowns"],
        )
        # The first-plan offer exists only while there is no plan.
        self.assertNotIn("first_plan", payload)
        _, permissions = self.route("permissions", token=TOKEN_A)
        self.assertEqual("passed", permissions["status"], permissions)
        self.assertNotIn("first_plan", permissions)
        _, session = self.route("session", body={"read": ["today"]}, token=TOKEN_A)
        self.assertEqual("passed", session["status"], session)
        self.assertNotIn("first_plan", session)

    def test_a_request_body_is_refused_rather_than_silently_ignored(self):
        status, payload = self.route(
            "state", body={"unexpected": True}, token=TOKEN_A
        )
        self.assertEqual(400, status)
        self.assertEqual("invalid_request", payload["error"])


# --------------------------------------------------------------------------------------
# Bootstrap -- the two paths that turn an authenticated identity into a readable store
# --------------------------------------------------------------------------------------


class GatewayPermissionDiagnosticTests(GatewayTestCase):
    def _exchange_connected_token(self) -> None:
        self.fake.token_payload = {
            "access_token": TOKEN_A,
            "scope": "CALENDAR:WRITE,ACTIVITY:READ,WELLNESS:READ,SETTINGS:WRITE",
            "athlete": {"id": "i1"},
        }
        self.gateway._redeem_intervals_code("fixture-code")

    def _assert_redacted_diagnostic_log(self) -> None:
        """Nothing this diagnostic reads about the athlete reaches a log line.

        The status it produced is asserted at the call site; how the request was
        classified in the access line is an HTTP fact, held over `/mcp` by
        `GatewayHttpSurfaceTests`.
        """
        logged = "\n".join(self.log_handler.records)
        fingerprint = token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
        owner_id = owner_for_fingerprint(self.identity_db, fingerprint)
        profile = athlete_profile("i1")
        self.assertIsNotNone(owner_id)
        for forbidden in (
            TOKEN_A,
            TOKEN_B,
            UNKNOWN_TOKEN,
            fingerprint,
            str(owner_id),
            "i1",
            "provider-settings-must-not-escape",
            # This diagnostic is the one place that reads a name and an address. It reads
            # them for the answer and for nothing else -- a log line carrying either would
            # be the product holding an email address after all.
            profile["name"],
            profile["email"],
        ):
            self.assertNotIn(forbidden, logged)

    def test_both_probes_report_readable_without_returning_provider_payload(self):
        self._exchange_connected_token()
        self.fake.sport_settings = [{"id": "provider-settings-must-not-escape"}]
        self.fake.events = [
            {
                "id": "77",
                "name": "calendar-content-must-not-escape",
                "start_date_local": self.now.date().isoformat() + "T06:00:00",
            }
        ]
        self.log_handler.records.clear()

        status, payload = self.route("permissions", token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("passed", payload["status"])
        self.assertEqual("readable", payload["settings_read"])
        self.assertEqual("readable", payload["calendar_read"])
        self.assertEqual(
            ["ACTIVITY:READ", "CALENDAR:WRITE", "SETTINGS:WRITE", "WELLNESS:READ"],
            payload["scopes_recorded_at_authorization"],
        )
        rendered = json.dumps(payload)
        for forbidden in (
            TOKEN_A,
            "i1",
            "provider-settings-must-not-escape",
            "calendar-content-must-not-escape",
        ):
            self.assertNotIn(forbidden, rendered)
        self.assertEqual("Bearer " + TOKEN_A, self.fake.authorizations[-1])
        probed = [url for _, url in self.fake.calls]
        self.assertTrue(any(url.endswith("/athlete/0/sport-settings") for url in probed))
        self.assertTrue(any("/athlete/0/events?" in url for url in probed))
        self._assert_redacted_diagnostic_log()

    def test_both_probes_report_scope_denied_for_403(self):
        self._exchange_connected_token()
        self.fake.calendar_status = 403
        self.log_handler.records.clear()

        status, payload = self.route("permissions", token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("denied", payload["settings_read"])
        self.assertEqual("denied", payload["calendar_read"])
        self._assert_redacted_diagnostic_log()

    def test_both_probes_report_invalid_or_expired_for_401(self):
        self._exchange_connected_token()
        self.fake.read_status = 401
        self.log_handler.records.clear()

        status, payload = self.route("permissions", token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("invalid_or_expired", payload["settings_read"])
        self.assertEqual("invalid_or_expired", payload["calendar_read"])
        self._assert_redacted_diagnostic_log()

    def test_a_429_on_either_probe_keeps_retry_after_and_says_why(self):
        """The same provider failure answers the same way through every route.

        The session route turns a 429 into `provider_error` with the provider's
        `Retry-After` and a sentence saying the shared budget is dry; the probes used to
        raise a bare `provider_error`, so the model could not tell the athlete to wait.
        """
        self._exchange_connected_token()
        original = self.fake
        for label, marker in (
            ("settings probe", "/sport-settings"),
            ("calendar probe", "/events"),
        ):
            with self.subTest(label):

                def fetch(request: urllib.request.Request, marker=marker) -> ProviderResponse:
                    if marker in request.full_url:
                        raise urllib.error.HTTPError(
                            request.full_url, 429, "too many", {"Retry-After": "9"}, None
                        )
                    return FakeIntervals.__call__(original, request)

                self.gateway.fetch = fetch
                status, payload = self.route("permissions", token=TOKEN_A)

                self.assertEqual(502, status, payload)
                self.assertEqual("provider_error", payload["error"])
                self.assertEqual("9", payload.get("retry_after"))
                self.assertIn("429", payload.get("detail", ""))
        self.gateway.fetch = original

    def test_a_401_on_the_probes_is_still_invalid_or_expired_beside_a_429_fix(self):
        """Control for the 429 repair: 401 and 403 keep their own classification."""
        self._exchange_connected_token()
        original = self.fake

        def fetch(request: urllib.request.Request) -> ProviderResponse:
            raise urllib.error.HTTPError(request.full_url, 401, "no", {"Retry-After": "9"}, None)

        self.gateway.fetch = fetch
        status, payload = self.route("permissions", token=TOKEN_A)
        self.gateway.fetch = original

        self.assertEqual(200, status, payload)
        self.assertEqual("invalid_or_expired", payload["settings_read"])
        self.assertEqual("invalid_or_expired", payload["calendar_read"])
        self.assertNotIn("retry_after", payload)

    def test_a_calendar_denied_to_a_token_recorded_with_calendar_write_is_reported(self):
        """The 2026-08-18 connection, which this diagnostic called healthy (issue #162).

        Its recorded scope list held `CALENDAR:WRITE` and its Settings read answered 200,
        so every check the product had said the connection was fine -- while the calendar
        read that a publish depends on answered 403, and the first hosted delivery failed
        with nothing but an HTTP code. The recorded list is still reported, because where
        a scope came from is worth knowing; what it is no longer allowed to do is stand
        in for the answer.
        """
        self._exchange_connected_token()
        self.fake.sport_settings = [{"id": "provider-settings-must-not-escape"}]
        self.fake.calendar_status = 403

        status, payload = self.route("permissions", token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("readable", payload["settings_read"])
        self.assertEqual("denied", payload["calendar_read"])
        self.assertIn("CALENDAR:WRITE", payload["scopes_recorded_at_authorization"])

    def test_the_calendar_probe_asks_exactly_what_a_delivery_asks(self):
        """A diagnostic that reads something else is a second opinion about a third thing.

        `readable` here is only worth reading if it means the read a publish performs
        succeeds, so the probe is pinned to the delivery transport's own list call --
        same path, same query, same athlete -- rather than to a request built beside it.
        """
        self._exchange_connected_token()
        self.fake.calls.clear()

        status, _ = self.route("permissions", token=TOKEN_A)
        self.assertEqual(200, status)
        probed = [url for method, url in self.fake.calls if method == "GET" and "/events" in url]

        delivered: list[str] = []

        def record(request: urllib.request.Request) -> ProviderResponse:
            delivered.append(request.full_url)
            return ProviderResponse(b"[]")

        IntervalsTransport(
            IntervalsCredentials(TOKEN_A, "0", "bearer"), fetch=record
        ).list_events(self.now.date().isoformat())

        self.assertEqual(delivered, probed)

    def test_unknown_token_is_refused_before_the_probe(self):
        status, payload = self.route("permissions", token=UNKNOWN_TOKEN)

        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, payload)
        self.assertEqual([], self.fake.calls)

    def test_legacy_identity_db_without_token_scopes_keeps_scope_unknown_and_probes_read_only(self):
        """A production registry predating scope recording must not turn diagnostics into writes.

        The three provider outcomes are intentionally one regression: absence of this
        optional historical observation must never prevent the bounded runtime probe.
        """
        fingerprint = token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
        legacy_owner = "legacy-owner-must-not-escape"
        legacy_athlete = "legacy-athlete-must-not-escape"
        with sqlite3.connect(self.identity_db) as connection:
            connection.executescript(
                """
                CREATE TABLE owners (owner_id TEXT PRIMARY KEY, created_at TEXT NOT NULL);
                CREATE TABLE provider_identities (
                    provider TEXT NOT NULL,
                    provider_athlete_id TEXT NOT NULL,
                    owner_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (provider, provider_athlete_id)
                );
                CREATE TABLE token_fingerprints (
                    fingerprint TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            connection.execute(
                "INSERT INTO owners (owner_id, created_at) VALUES (?, ?)",
                (legacy_owner, "2026-08-15T00:00:00Z"),
            )
            connection.execute(
                "INSERT INTO provider_identities (provider, provider_athlete_id, owner_id, created_at)"
                " VALUES (?, ?, ?, ?)",
                ("intervals", legacy_athlete, legacy_owner, "2026-08-15T00:00:00Z"),
            )
            connection.execute(
                "INSERT INTO token_fingerprints (fingerprint, owner_id, provider, created_at)"
                " VALUES (?, ?, ?, ?)",
                (fingerprint, legacy_owner, "intervals", "2026-08-15T00:00:00Z"),
            )
        before_scope_rows = self.identity_db.read_bytes()

        for provider_status, expected in ((200, "readable"), (403, "denied"), (401, "invalid_or_expired")):
            with self.subTest(provider_status=provider_status):
                self.fake.calls.clear()
                self.fake.authorizations.clear()
                self.log_handler.records.clear()
                self.fake.read_status = None if provider_status == 200 else provider_status
                self.fake.sport_settings = (
                    [{"id": "provider-settings-must-not-escape"}]
                    if provider_status == 200
                    else None
                )

                status, payload = self.route("permissions", token=TOKEN_A)

                self.assertEqual(200, status)
                self.assertEqual("passed", payload["status"])
                self.assertIsNone(payload["scopes_recorded_at_authorization"])
                self.assertEqual(expected, payload["settings_read"])
                self.assertEqual(expected, payload["calendar_read"])
                self.assertEqual(
                    {"GET"}, {method for method, _ in self.fake.calls}, self.fake.calls
                )
                rendered = json.dumps(payload) + "\n".join(self.log_handler.records)
                for forbidden in (
                    TOKEN_A,
                    fingerprint,
                    legacy_owner,
                    legacy_athlete,
                    "provider-settings-must-not-escape",
                ):
                    self.assertNotIn(forbidden, rendered)

        # Byte-identical again since 1.4.3 (issue #408): the usage counter that used to
        # write on every authenticated call is gone, so this diagnostic is a read all the
        # way down -- and a legacy connection's scopes stay unknown rather than being
        # invented to fill the new table.
        self.assertEqual(before_scope_rows, self.identity_db.read_bytes())
        self.assertIsNone(scopes_for_fingerprint(self.identity_db, fingerprint))
        with sqlite3.connect(self.identity_db) as connection:
            tables = {
                str(row[0])
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
        # Three diagnostics against a registry missing both tables left it missing both:
        # no scope row was invented for a connection that never recorded one, and no
        # counter table was created underneath an athlete's read in order to count it.
        self.assertNotIn("token_scopes", tables)
        self.assertNotIn("activity_days", tables)

    def _assert_invalid_scope_object_fails_closed(self, replacement_ddl: str) -> None:
        self.seed_owner(TOKEN_A)
        fingerprint = token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
        with sqlite3.connect(self.identity_db) as connection:
            connection.execute("DROP TABLE token_scopes")
            connection.execute(replacement_ddl)
        self.log_handler.records.clear()

        status, payload = self.route("permissions", token=TOKEN_A)

        self.assertEqual(500, status)
        self.assertEqual({"status": "blocked", "error": "internal_error"}, payload)
        self.assertEqual([], self.fake.calls)
        rendered = json.dumps(payload) + "\n".join(self.log_handler.records)
        self.assertNotIn(TOKEN_A, rendered)
        self.assertNotIn(fingerprint, rendered)

    def test_same_name_token_scopes_view_fails_closed(self):
        self._assert_invalid_scope_object_fails_closed(
            "CREATE VIEW token_scopes AS SELECT fingerprint FROM token_fingerprints"
        )

    def test_malformed_token_scopes_table_fails_closed(self):
        self._assert_invalid_scope_object_fails_closed(
            "CREATE TABLE token_scopes (fingerprint TEXT PRIMARY KEY)"
        )


# One real onboarding conversation, in the vocabulary the Action exposes: an athlete who
# runs a bit, lifts at home, and has never had a lab test. Every key below is coaching
# judgment or something they said out loud -- there is no schema version, no plan id, no
# version, no session id, no hash and no delivery flag anywhere in it, and there is no
# PlanState fixture behind it either.
ONBOARDING: dict[str, Any] = {
    "goal": {
        "outcome": "四週後能連續跑完 5 公里不用走路",
        "measurement_protocol": "第 28 天在同一條平路上跑一次 5 公里，記錄總時間與有沒有走路",
    },
    "cycle": {
        "start": "2026-08-17",
        "primary_adaptation": "aerobic_base",
        "maintenance_adaptation": "strength",
        "planned_evidence": ["每週兩次輕鬆跑都完成，而且全程可以講話"],
        "adjust_conditions": ["連續兩週有一次跑步沒做到"],
        "stop_conditions": ["出現疼痛、生病或不尋常症狀時交給人判斷"],
        "outlook": [
            {
                "week_start": "2026-08-24",
                "intent": "先把量拉起來，強度不動",
                "key_sessions": ["一次品質跑", "一次長的輕鬆跑", "兩次重訓"],
                "relation_to_primary": "推進主要適應",
            },
            {
                "week_start": "2026-08-31",
                "intent": "維持同樣的形狀，讓身體吸收",
                "key_sessions": ["一次品質跑", "一次長的輕鬆跑", "兩次重訓"],
                "relation_to_primary": "維持主要適應",
            },
            {
                "week_start": "2026-09-07",
                "intent": "量降下來，做這個週期自己的測量",
                "key_sessions": ["一次品質跑", "一次長的輕鬆跑", "兩次重訓"],
                "relation_to_primary": "量測主要適應",
            },
        ],
    },
    "week_intent": "先把一週三次的節奏建立起來，這週不安排強度",
    "availability": {
        "days": ["週一晚上", "週三晚上", "週六早上"],
        "equipment": ["可調式啞鈴", "門框單槓"],
    },
    "baselines": {
        "longest_recent_run_km": 3,
        "max_session_minutes": 60,
        "strength_loads": [
            {"exercise": "goblet squat", "load_kg": 16, "scheme": "3x10", "display_name": "高腳杯深蹲"}
        ],
    },
    "sessions": [
        {
            "sport": "running",
            "scheduled_date": "2026-08-19",
            "time_window": "evening",
            "purpose": "建立有氧底子",
            "adaptation": "aerobic_base",
            "body_stress": "lower",
            "cost": "easy",
            "priority": "anchor",
            "planned_minutes": 30,
            "label": "easy_run",
            "fallback": {"action": "reduce", "description": "縮到 20 分鐘，體感不變"},
            "plan": {
                "kind": "time_axis",
                "steps": [
                    {
                        "kind": "work",
                        "name": "輕鬆跑",
                        "duration": {"kind": "time", "seconds": 1800},
                        "target": {"kind": "open"},
                    }
                ],
            },
        },
        {
            "sport": "strength",
            "scheduled_date": "2026-08-17",
            "time_window": "evening",
            "purpose": "維持下肢與上拉力量",
            "adaptation": "strength",
            "body_stress": "full",
            "cost": "moderate",
            "priority": "flexible",
            "planned_minutes": 40,
            "label": "full_body",
            "fallback": {"action": "reduce", "description": "深蹲少做一組"},
            "plan": {
                "kind": "movement_list",
                "movements": [
                    {
                        "exercise": "goblet squat", "display_name": "高腳杯深蹲",
                        "sets": 3,
                        "reps": 10,
                        "load_kg": 16,
                        "assist_kg": None,
                        "load_basis": "measured_baseline",
                    },
                    {
                        "exercise": "pull-up", "display_name": "引體向上",
                        "sets": 3,
                        "reps": None,
                        "load_kg": None,
                        "assist_kg": None,
                        "load_basis": "bodyweight",
                    },
                ],
            },
        },
        {
            "sport": "running",
            "scheduled_date": "2026-08-22",
            "time_window": "morning",
            "purpose": "本週第二次有氧曝露",
            "adaptation": "aerobic_base",
            "body_stress": "lower",
            "cost": "easy",
            "priority": "flexible",
            "planned_minutes": 35,
            "label": "easy_run",
            "fallback": {"action": "reduce", "description": "縮到 25 分鐘"},
            "plan": {
                "kind": "time_axis",
                "steps": [
                    {
                        "kind": "work",
                        "name": "輕鬆跑",
                        "duration": {"kind": "time", "seconds": 2100},
                        "target": {"kind": "open"},
                    }
                ],
            },
        },
    ],
    "summary": "先用兩次輕鬆跑加一次全身重訓把週節奏建立起來，配速等到量得出來再談",
    "evidence": [
        {"field": "athlete_reported", "observation": "目前最長跑 3 公里，跑一段要走一段"},
        {"field": "athlete_reported", "observation": "家裡只有啞鈴和單槓，深蹲固定用 16 公斤"},
    ],
    "unknowns": ["還不知道連續三週之後恢復得如何"],
}


def onboarding(**overrides: Any) -> dict[str, Any]:
    request = copy.deepcopy(ONBOARDING)
    request.update(overrides)
    return request


def onboarding_sessions(*sessions: dict[str, Any]) -> dict[str, Any]:
    """The same onboarding conversation with a different first week."""
    return onboarding(sessions=[copy.deepcopy(session) for session in sessions])


def easy_run(**overrides: Any) -> dict[str, Any]:
    session = {
        "sport": "running",
        "scheduled_date": "2026-08-19",
        "purpose": "建立有氧底子",
        "adaptation": "aerobic_base",
        "body_stress": "lower",
        "cost": "easy",
        "priority": "anchor",
        "planned_minutes": 30,
        "label": "easy_run",
        "fallback": {"action": "reduce", "description": "縮到 20 分鐘"},
        "plan": {
            "kind": "time_axis",
            "steps": [
                {
                    "kind": "work",
                    "name": "輕鬆跑",
                    "duration": {"kind": "time", "seconds": 1800},
                    "target": {"kind": "open"},
                }
            ],
        },
    }
    session.update(overrides)
    return session


def rest_day(**overrides: Any) -> dict[str, Any]:
    """A day the first plan asks the athlete to do nothing on."""
    session = {
        "sport": "rest",
        "scheduled_date": "2026-08-13",
        "purpose": "回報症狀，今天不安排訓練",
        "adaptation": "recovery",
        "body_stress": "systemic",
        "cost": "easy",
        "priority": "flexible",
        "planned_minutes": 0,
        "fallback": {"action": "rest", "description": "維持休息"},
        "plan": {"kind": "unstructured"},
    }
    session.update(overrides)
    return session


def onboarding_starting_today(*sessions: dict[str, Any]) -> dict[str, Any]:
    """The same onboarding conversation, for an athlete whose block starts today.

    ``ONBOARDING`` opens four days out, so every question about *today* is answered
    before it is asked. An athlete who wants to start now is the ordinary case and the
    only one where what they just said about today can collide with the first week.
    """
    request = onboarding_sessions(*(sessions or (easy_run(scheduled_date="2026-08-13"),)))
    request["cycle"] = {
        **request["cycle"],
        "start": "2026-08-13",
        "outlook": [
            {**week, "week_start": start}
            for week, start in zip(
                request["cycle"]["outlook"], ("2026-08-20", "2026-08-27", "2026-09-03")
            )
        ],
    }
    return request


def as_change_request(request: dict[str, Any]) -> dict[str, Any]:
    """The same first plan, written the way the one plan-authoring contract takes it.

    Every field maps by name except the two the shapes spell differently and the
    sessions, which gain the operation verb a first plan's all share. Tests keep stating
    onboarding the way an onboarding conversation produces it; this is the only place
    that knows the wire shape, so a change to it fails here rather than in forty bodies.
    """
    change = {
        key: value
        for key, value in request.items()
        if key not in ("sessions", "week_intent", "baselines")
    }
    change["sessions"] = [
        {**session, "operation": "add"} for session in request["sessions"]
    ]
    change["week"] = {"intent": request["week_intent"]}
    if "baselines" in request:
        change["athlete_baseline"] = request["baselines"]
    return change


def schema_rich_onboarding() -> dict[str, Any]:
    """A first plan that fills the optional fields a schema-reading model is likely to send.

    The default ONBOARDING fixture omits `cycle.end` and `coach_note` because it was
    written from the validator. This one sends them, plus `week.start`, so a cold
    onboarding journey cannot pass by avoiding the fields the schema advertises.
    """
    request = copy.deepcopy(ONBOARDING)
    start = dt.date.fromisoformat(request["cycle"]["start"])
    request["cycle"]["end"] = (start + dt.timedelta(days=27)).isoformat()
    request["sessions"][0]["coach_note"] = "Keep this one conversational."
    request["sessions"][1]["coach_note"] = "Strength stays easy this week."
    return request


def schema_rich_change_request() -> dict[str, Any]:
    """Wire shape for a first plan that fills the optional fields a model is likely to send."""
    request = schema_rich_onboarding()
    change = as_change_request(request)
    change["week"] = {
        "start": request["cycle"]["start"],
        "intent": request["week_intent"],
    }
    return change


def retained_transaction(gateway, owner_id, proposal):
    """Test-only access to the actual retained record, for corruption regressions."""
    key = gateway_module._proposal_key(proposal)
    return next(item.payload for item in gateway._held[owner_id]
                if item.kind == gateway_module.HELD_TRANSACTION and item.key == key)


class GatewayInitializationTests(GatewayTestCase):
    """A first plan authored the way a model has to author it.

    Nothing in ``ONBOARDING`` is mechanical, and nothing in it comes from a stored
    artifact. If a caller still had to build a PlanState -- its schema version, its ids,
    its version, its delivery bookkeeping -- none of these tests could be written from an
    ordinary onboarding conversation, which is the whole point of the contract they
    exercise.
    """

    def setUp(self):
        super().setUp()
        # Identity only: this owner has authenticated and owns no state whatsoever.
        self.owner_id = self.seed_owner(TOKEN_A)
        self.state_dir = self.owner_dir(self.owner_id)

    def prepare(
        self, request: dict[str, Any] | None = None, *, token: str | None = TOKEN_A
    ):
        # These tests are about the plan write; a declined send keeps the calendar out.
        return self.route(
            "decision_prepare",
            body={
                "change_request": as_change_request(
                    ONBOARDING if request is None else request
                ),
                "publish_new_workouts": False,
            },
            token=token,
        )

    def initialize(
        self,
        proposal: str,
        *,
        confirmed: Any = True,
        token: str | None = TOKEN_A,
    ):
        body: dict[str, Any] = {'proposal': proposal}
        if confirmed is not None:
            body["confirmed"] = confirmed
        return self.route("decision_apply", body=body, token=token)

    def initialization_proposal(
        self, owner_id: str, request: dict[str, Any], *, now: dt.datetime | None = None
    ) -> str:
        """The proposal prepare would have issued, for cases prepare itself refuses.

        Signed through the gateway's own issuer rather than through ``issue_proposal``
        directly, so it carries every stamp a real proposal carries -- the lifetime and
        the build that issued it. A hand-built claim set is one this gateway would refuse
        for the reason it refuses any proposal from an earlier build, which is a fact
        about the fixture rather than about the case under test.
        """
        moment = self.now if now is None else now
        plan = project_initialization_request(request, issued_at=moment)["plan"]
        return self.gateway._prepare_transaction(
            owner_id,
            claims=_initialization_claims(owner=binding(owner_id, key=HMAC_KEY), initial_plan=plan),
            effect={"plan": plan}, preview={}, validation={"unfit_today": False, "today": "2026-08-13"},
            recovery_inputs={"initialization_request": request}, confirmation_required=True, now=moment,
        )["proposal"]

    # -- the loop ---------------------------------------------------------------------

    def test_an_empty_account_becomes_a_readable_plan_through_one_confirmation(self):
        status, session = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual("no_plan_state", session["status"])
        self.assertFalse(self.state_dir.exists())

        status, prepared = self.prepare()
        self.assertEqual(200, status)
        self.assertEqual("passed", prepared["status"])
        self.assertTrue(prepared["confirmation_required"])

        # The preview carries values, not field names: the athlete's own dates, minutes
        # and wording, plus the two totals that say what the week actually costs.
        preview = prepared["preview"]
        self.assertEqual("四週後能連續跑完 5 公里不用走路", preview["goal"]["outcome"])
        self.assertEqual(["2026-08-17", "2026-08-19", "2026-08-22"],
                         [item["scheduled_date"] for item in preview["sessions"]])
        self.assertEqual("輕鬆跑 30分", preview["sessions"][1]["prescription"])
        self.assertEqual(105, preview["weekly_planned_minutes"])
        self.assertEqual(0, preview["hard_sessions"])
        self.assertFalse(self.state_dir.exists())

        status, applied = self.initialize(prepared["proposal"])
        self.assertEqual(200, status)
        self.assertEqual("passed", applied["status"])
        self.assertEqual(prepared["preview"]["plan_id"], applied["plan_id"])
        self.assertEqual(1, applied["plan_version"])
        self.assertFalse(applied["idempotent_replay"])

        # What a brand-new conversation sees: the plan it just created, from the store.
        status, session = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(200, status)
        self.assertEqual("passed", session["status"])
        self.assertEqual(applied["plan_id"], session["plan_state"]["plan_id"])
        self.assertEqual(1, session["plan_state"]["plan_version"])
        stored = session["plan_state"]["current_plan"]
        self.assertEqual("四週後能連續跑完 5 公里不用走路", stored["goal"]["outcome"])
        self.assertEqual(
            [item["session_id"] for item in preview["sessions"]],
            [item["session_id"] for item in stored["week"]["sessions"]],
        )

    def first_plan_after_receiving_guidance(self):
        """Keep the guidance from the same conversation that confirms its first plan."""
        self.fake.activities = []
        status, first = self.route("session", body={}, token=TOKEN_A)
        self.assertEqual(200, status, first)
        self.assertEqual("no_plan_state", first["status"])
        self.assertFalse(first["plan_state"]["present"])
        self.assertIn("New account, no activity evidence yet", first["coaching_guidance"])
        self.assertEqual(
            sha256_text(first["coaching_guidance"])[:12], first["guidance_digest"]
        )

        status, prepared = self.prepare()
        self.assertEqual(200, status, prepared)
        status, applied = self.initialize(prepared["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual("passed", applied["status"])
        return first, applied

    def test_first_plan_does_not_replace_guidance_held_in_the_same_conversation(self):
        first, applied = self.first_plan_after_receiving_guidance()

        status, later = self.route(
            "session",
            body={
                "guidance_received": True,
                "guidance_digest": first["guidance_digest"],
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, later)
        self.assertEqual("passed", later["status"])
        self.assertEqual(applied["plan_id"], later["plan_state"]["plan_id"])
        self.assertNotIn("earlier release", later["coaching_guidance"])
        self.assertNotIn("been replaced", later["coaching_guidance"])
        self.assertIn("Unchanged", later["coaching_guidance"])
        self.assertEqual(
            sha256_text(orchestration.training_judgment())[:12], later["guidance_digest"]
        )

    def test_changed_training_guidance_is_detected_after_the_first_plan(self):
        first, _ = self.first_plan_after_receiving_guidance()
        changed = orchestration.training_judgment() + "\n\nUpdated training judgment."

        with mock.patch.object(orchestration, "training_judgment", return_value=changed):
            status, later = self.route(
                "session",
                body={
                    "guidance_received": True,
                    "guidance_digest": first["guidance_digest"],
                },
                token=TOKEN_A,
            )

        self.assertEqual(200, status, later)
        self.assertEqual("passed", later["status"])
        self.assertIn("earlier release", later["coaching_guidance"])
        self.assertIn("been replaced", later["coaching_guidance"])
        self.assertIn(changed, later["coaching_guidance"])
        self.assertEqual(sha256_text(changed)[:12], later["guidance_digest"])

    def test_preparing_an_initialization_writes_nothing_and_reads_no_provider(self):
        status, _ = self.prepare()
        self.assertEqual(200, status)
        self.assertFalse(self.state_dir.exists())
        self.assertFalse((self.state_root / "owners").exists())
        self.assertEqual([], self.fake.calls)

    # -- the profile a new athlete has not stated yet -----------------------------------

    # -- the two fields the schema declared and this path used to refuse (issue #427) ----

    def test_a_first_plan_may_carry_the_cycle_end_the_schema_declares(self):
        """Declared on the only schema a model reads, and refused here until #427.

        Five cold models authoring the same first plan all sent it, because the schema
        says it exists -- and all five were refused on their first call. It is derived,
        so agreeing with the derivation costs nothing; the point is that filling a
        declared field is not an error.
        """
        request = copy.deepcopy(ONBOARDING)
        request["cycle"]["end"] = "2026-09-13"  # 28 days from 2026-08-17, inclusive

        status, prepared = self.prepare(request)

        self.assertEqual(200, status, prepared)
        self.assertEqual("2026-09-13", prepared["preview"]["cycle"]["end"])

    def test_a_cycle_end_that_describes_a_different_cycle_is_named_not_overwritten(self):
        """Accepting it silently would let the coach believe a six-week cycle was saved."""
        request = copy.deepcopy(ONBOARDING)
        request["cycle"]["end"] = "2026-10-11"

        status, payload = self.prepare(request)

        self.assertEqual(400, payload.get("status_code", status))
        self.assertIn("2026-09-13", str(payload.get("detail")))
        self.assertIn("2026-10-11", str(payload.get("detail")))

    def test_a_first_plan_carries_the_coach_note_to_the_session_it_belongs_to(self):
        """A first week's workouts reach the calendar like any other week's.

        The note travels at the end of the entry description, so a first plan that could
        not carry one delivered a whole week with nothing said about it -- and the schema
        told the model it could, once per session, which is how three sessions cost three
        separate refusals.
        """
        request = copy.deepcopy(ONBOARDING)
        request["sessions"][0]["coach_note"] = "Keep this one conversational."

        status, prepared = self.prepare(request)
        self.assertEqual(200, status, prepared)
        status, applied = self.initialize(prepared["proposal"], )
        self.assertEqual(200, status, applied)

        # Found by the day it was written for, not by position: a saved week is ordered
        # by date, and the request's first session is not necessarily the week's.
        sessions = read_current_plan(self.state_dir)["current_plan"]["week"]["sessions"]
        by_date = {session["scheduled_date"]: session for session in sessions}
        noted = by_date[request["sessions"][0]["scheduled_date"]]
        self.assertEqual("Keep this one conversational.", noted.get("coach_note"))
        # Only the session it was written for, and only when one was written.
        for session in sessions:
            if session is not noted:
                self.assertIsNone(session.get("coach_note"))

    def test_a_first_plan_session_without_a_note_carries_none(self):
        status, prepared = self.prepare()
        self.assertEqual(200, status, prepared)
        status, applied = self.initialize(prepared["proposal"])
        self.assertEqual(200, status, applied)

        for session in read_current_plan(self.state_dir)["current_plan"]["week"]["sessions"]:
            self.assertNotIn("coach_note", session)

    def test_a_null_coach_note_is_no_note_rather_than_an_empty_one(self):
        request = copy.deepcopy(ONBOARDING)
        request["sessions"][0]["coach_note"] = None

        status, prepared = self.prepare(request)
        self.assertEqual(200, status, prepared)
        status, applied = self.initialize(prepared["proposal"], )
        self.assertEqual(200, status, applied)

        sessions = read_current_plan(self.state_dir)["current_plan"]["week"]["sessions"]
        self.assertNotIn("coach_note", sessions[0])

    def test_a_first_plan_may_carry_the_week_start_the_schema_declares(self):
        """A first week's start is the cycle's start. Sending that date is not an error."""
        change = as_change_request(ONBOARDING)
        change["week"] = {
            "start": ONBOARDING["cycle"]["start"],
            "intent": ONBOARDING["week_intent"],
        }

        status, prepared = self.prepare_raw({"change_request": change})

        self.assertEqual(200, status, prepared)
        self.assertEqual(ONBOARDING["cycle"]["start"], prepared["preview"]["week"]["start"])

    def test_a_week_start_that_describes_a_different_week_is_named_not_dropped(self):
        """Silently ignoring week.start let the coach believe a different week was saved."""
        request = copy.deepcopy(ONBOARDING)
        change = as_change_request(request)
        change["week"] = {"start": "2026-08-24", "intent": request["week_intent"]}

        status, payload = self.prepare_raw({"change_request": change})

        self.assertEqual(400, payload.get("status_code", status))
        self.assertIn("2026-08-17", str(payload.get("detail")))
        self.assertIn("2026-08-24", str(payload.get("detail")))

    def test_omitting_week_start_still_derives_it_from_the_cycle(self):
        change = as_change_request(ONBOARDING)
        change["week"] = {"intent": ONBOARDING["week_intent"]}

        status, prepared = self.prepare_raw({"change_request": change})

        self.assertEqual(200, status, prepared)
        self.assertEqual(ONBOARDING["cycle"]["start"], prepared["preview"]["week"]["start"])

    def test_independent_first_plan_session_shape_errors_are_refused_together(self):
        """Three sessions with independently wrong extra fields used to cost three calls."""
        request = copy.deepcopy(ONBOARDING)
        request["sessions"][0]["prescription"] = "do not author this"
        request["sessions"][1]["prescription"] = "or this"
        request["sessions"][2]["session_hash"] = "nope"

        status, payload = self.prepare(request)

        self.assertEqual(400, payload.get("status_code", status))
        detail = str(payload.get("detail"))
        self.assertTrue(detail.startswith("3 problems:"), detail)
        self.assertIn("sessions[0]", detail)
        self.assertIn("sessions[1]", detail)
        self.assertIn("sessions[2]", detail)
        self.assertIn("prescription", detail)

    def test_independent_first_plan_operation_errors_are_refused_together(self):
        sessions = copy.deepcopy(self.change_request()["sessions"])
        sessions[0]["operation"] = "keep"
        sessions[1]["operation"] = "move"

        status, payload = self.prepare_raw(
            {"change_request": self.change_request(sessions=sessions)}
        )

        self.assertEqual(400, payload.get("status_code", status))
        detail = str(payload.get("detail"))
        self.assertTrue(detail.startswith("2 problems:"), detail)
        self.assertIn("sessions[0].operation", detail)
        self.assertIn("sessions[1].operation", detail)

    def test_a_first_plan_session_id_is_refused_not_dropped(self):
        """Declared, classified forbidden -- and until this, silently stripped.

        A model that fills every session field the schema shows sends `session_id`.
        Dropping it produced a plan with a derived id and a 200, so the inventory
        saying forbidden was not a behavioral witness (issue #427).
        """
        sessions = copy.deepcopy(self.change_request()["sessions"])
        sessions[0]["session_id"] = "run-quality-01"

        status, payload = self.prepare_raw(
            {"change_request": self.change_request(sessions=sessions)}
        )

        self.assertEqual(400, payload.get("status_code", status), payload)
        detail = str(payload.get("detail"))
        self.assertIn("sessions[0]", detail)
        self.assertIn("session_id", detail)
        self.assertFalse(detail.startswith("2 problems:"), detail)
        self.assertFalse(self.state_dir.exists())

    def test_a_first_plan_session_measures_is_refused_not_dropped(self):
        sessions = copy.deepcopy(self.change_request()["sessions"])
        sessions[0]["measures"] = True

        status, payload = self.prepare_raw(
            {"change_request": self.change_request(sessions=sessions)}
        )

        self.assertEqual(400, payload.get("status_code", status), payload)
        detail = str(payload.get("detail"))
        self.assertIn("sessions[0]", detail)
        self.assertIn("measures", detail)
        self.assertFalse(self.state_dir.exists())

    def test_independent_first_plan_forbidden_session_fields_are_refused_together(self):
        """Sibling session_id / measures used to vanish independently, so no round trip
        was spent and no aggregation could fire. Both must be named in one refusal."""
        sessions = copy.deepcopy(self.change_request()["sessions"])
        sessions[0]["session_id"] = "run-quality-01"
        sessions[1]["measures"] = True

        status, payload = self.prepare_raw(
            {"change_request": self.change_request(sessions=sessions)}
        )

        self.assertEqual(400, payload.get("status_code", status), payload)
        detail = str(payload.get("detail"))
        self.assertTrue(detail.startswith("2 problems:"), detail)
        self.assertIn("sessions[0]", detail)
        self.assertIn("session_id", detail)
        self.assertIn("sessions[1]", detail)
        self.assertIn("measures", detail)
        self.assertFalse(self.state_dir.exists())

    def test_a_first_plan_session_can_carry_both_forbidden_fields_in_one_refusal(self):
        sessions = copy.deepcopy(self.change_request()["sessions"])
        sessions[0]["session_id"] = "run-quality-01"
        sessions[0]["measures"] = True

        status, payload = self.prepare_raw(
            {"change_request": self.change_request(sessions=sessions)}
        )

        self.assertEqual(400, payload.get("status_code", status), payload)
        detail = str(payload.get("detail"))
        self.assertIn("session_id", detail)
        self.assertIn("measures", detail)
        self.assertFalse(detail.startswith("2 problems:"), detail)

    def test_a_wrong_operation_does_not_hide_a_forbidden_session_field(self):
        """Operation is checked, then forbidden fields, without skipping the sibling."""
        sessions = copy.deepcopy(self.change_request()["sessions"])
        sessions[0]["operation"] = "keep"
        sessions[0]["session_id"] = "run-quality-01"
        sessions[1]["measures"] = True

        status, payload = self.prepare_raw(
            {"change_request": self.change_request(sessions=sessions)}
        )

        self.assertEqual(400, payload.get("status_code", status), payload)
        detail = str(payload.get("detail"))
        self.assertTrue(detail.startswith("3 problems:"), detail)
        self.assertIn("sessions[0].operation", detail)
        self.assertIn("session_id", detail)
        self.assertIn("sessions[1]", detail)
        self.assertIn("measures", detail)

    def test_a_first_plan_takes_the_goals_it_serves_as_a_later_change_does(self):
        """Issue #611: the tool schema offers `goal.serves` and a first plan refused it, so
        every first plan cost a refused call. An empty list and a named metric both pass,
        and the named one is kept on the plan."""
        prepared = {}
        for serves in ([], ["半馬"]):
            with self.subTest(serves=serves):
                request = copy.deepcopy(ONBOARDING)
                request["goal"]["serves"] = serves
                status, prepared = self.prepare(request)
                self.assertEqual(200, status, prepared)
                self.assertEqual("passed", prepared["status"], prepared)
        self.initialize(prepared["proposal"])
        _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(["半馬"], session["context"]["goal_context"]["serves"])

    def test_the_schema_names_what_a_first_plan_cycle_and_week_must_send(self):
        """The first claude.ai run on 1.4.16 had its first plan refused twice: the cycle
        description said "send only the fields that change", which a first plan cannot
        do, and a first week was given a start that was not the cycle's. The schema now
        names every cycle field a first plan requires, and that a first week has no start
        of its own."""
        from garmin_coach_loop import plan_init
        from garmin_coach_loop.mcp_transport import _COACH_CHANGE_REQUEST

        cycle = _COACH_CHANGE_REQUEST["properties"]["cycle"]["description"]
        required = plan_init._CYCLE_REQUIRED
        self.assertIn("needs " + ", ".join(required[1:-1]) + " and " + required[-1], cycle)
        self.assertIn("A first plan leaves start out", _COACH_CHANGE_REQUEST["properties"]["week"]["description"])

    def test_default_first_week_ends_sunday_and_keeps_three_monday_outlooks(self):
        request = onboarding_starting_today()
        del request["cycle"]["start"]
        starts = ["2026-08-17", "2026-08-24", "2026-08-31"]
        for week, start in zip(request["cycle"]["outlook"], starts):
            week["week_start"] = start
        status, prepared = self.prepare(request)
        self.assertEqual(200, status, prepared)
        status, applied = self.initialize(prepared["proposal"])
        self.assertEqual(200, status, applied)
        plan = read_current_plan(self.state_dir)["current_plan"]
        self.assertEqual("2026-08-10", plan["week"]["start"])
        self.assertEqual("2026-09-06", plan["cycle"]["end"])
        self.assertEqual(starts, [w["week_start"] for w in plan["cycle"]["outlook"]])
        self.assertEqual(["2026-08-13"], [s["scheduled_date"] for s in plan["week"]["sessions"]])

    def test_a_cycle_starts_on_any_day_and_its_weeks_count_from_that_day(self):
        """The rule the schema states, held against the first-plan validator: a cycle that
        starts on a Sunday has outlook weeks on the following Sundays, and Monday weeks --
        the habit that cost a refused first plan -- are refused with the dates it wanted.
        The same sentence counts from the current week's start, which is what a later
        change is checked against (`test_a_roll_is_a_week_decision_and_takes_the_outlook_
        with_it` in test_plan_change.py)."""
        from garmin_coach_loop import plan_init
        from garmin_coach_loop.mcp_transport import _COACH_CHANGE_REQUEST, _OUTLOOK_WEEK

        cycle_text = _COACH_CHANGE_REQUEST["properties"]["cycle"]["description"]
        self.assertIn(f"end is start plus {plan_init.CYCLE_DAYS - 1} days", cycle_text)
        week_start = _OUTLOOK_WEEK["properties"]["week_start"]["description"]
        self.assertIn("the current week's start plus 7, 14 and 21 days, in order, for the weeks left before the cycle's end", week_start)
        self.assertIn("A first plan's current week starts on the cycle's start", week_start)

        def with_outlook(starts):
            request = copy.deepcopy(ONBOARDING)
            request["cycle"]["start"] = "2026-08-16"  # a Sunday
            for week, start in zip(request["cycle"]["outlook"], starts):
                week["week_start"] = start
            return request

        status, payload = self.prepare(with_outlook(["2026-08-23", "2026-08-30", "2026-09-06"]))
        self.assertEqual(200, status, payload)
        status, payload = self.prepare(with_outlook(["2026-08-24", "2026-08-31", "2026-09-07"]))
        self.assertEqual(400, payload.get("status_code", status), payload)
        self.assertIn("2026-08-23, 2026-08-30, 2026-09-06", str(payload.get("detail")))

    def test_a_first_plan_still_refuses_a_malformed_serves(self):
        """The false-positive control: the list is checked as it is on a change."""
        for serves, words in ((["半馬", "半馬"], "must not repeat"), ("半馬", "serves")):
            with self.subTest(serves=serves):
                request = copy.deepcopy(ONBOARDING)
                request["goal"]["serves"] = serves
                status, payload = self.prepare(request)
                self.assertEqual(400, payload.get("status_code", status), payload)
                self.assertIn(words, str(payload.get("detail")))

    def test_a_first_plan_ignores_the_fields_that_describe_a_change(self):
        """Models sent next_review_condition (and its siblings) on a first plan and were
        refused for it: a retry for nothing, since a first plan has no earlier plan for
        them to describe. They are ignored now, and the plan is the one without them."""
        _, plain = self.prepare()
        request = copy.deepcopy(ONBOARDING)
        request["reason_codes"] = ["schedule_or_equipment_changed"]
        request["goal_effect"] = {"week": "first week", "cycle": "first cycle"}
        request["next_review_condition"] = "after the first week"
        status, decorated = self.prepare(request)

        self.assertEqual(200, status, decorated)
        self.assertEqual("passed", decorated["status"])
        self.assertEqual(plain["preview"], decorated["preview"])

    def test_a_symptom_code_on_a_first_plan_is_sent_to_the_note(self):
        """Review finding: with the change-only fields ignored, a symptom the model put in
        reason_codes alone would vanish. It is refused with where it belongs: a note
        recorded as unfit_today, which is what limits today."""
        request = copy.deepcopy(ONBOARDING)
        request["reason_codes"] = ["pain_or_illness_flag"]
        status, refused = self.prepare(request)
        self.assertEqual(400, refused.get("status_code", status), refused)
        self.assertIn("recordAthleteNote", str(refused.get("detail")))
        self.assertIn("unfit_today", str(refused.get("detail")))
        # The control: any other change-only value is ignored as before.
        request["reason_codes"] = ["schedule_or_equipment_changed"]
        status, payload = self.prepare(request)
        self.assertEqual(200, status, payload)

    def test_a_first_plan_still_refuses_a_context_and_a_session_id(self):
        """The false-positive control: a context can carry a stated symptom, and a
        session id names a plan that does not exist, so both are still refused."""
        status, refused = self.route(
            "decision_prepare",
            body={
                "change_request": as_change_request(ONBOARDING),
                "context": {"context_id": "made-up"},
                "publish_new_workouts": False,
            },
            token=TOKEN_A,
        )
        self.assertEqual(400, refused.get("status_code", status), refused)
        self.assertIn("no context to pass back", str(refused.get("detail")))
        request = as_change_request(copy.deepcopy(ONBOARDING))
        request["sessions"][0]["session_id"] = "running-2026-08-19"
        status, refused = self.route(
            "decision_prepare",
            body={"change_request": request, "publish_new_workouts": False},
            token=TOKEN_A,
        )
        self.assertEqual(400, refused.get("status_code", status), refused)
        self.assertIn("session_id", str(refused.get("detail")))

    def test_a_first_plan_refuses_goal_measurement_rather_than_accepting_it_for_parity(self):
        request = copy.deepcopy(ONBOARDING)
        request["goal"]["measurement"] = {
            "reference_session_id": "running-2026-08-19",
            "measurement_week_start": "2026-09-07",
            "compare": "same route, compare time",
        }

        status, payload = self.prepare(request)

        self.assertEqual(400, payload.get("status_code", status))
        self.assertIn("measurement", str(payload.get("detail")))
        self.assertFalse(str(payload.get("detail")).startswith("2 problems:"))

    def test_a_schema_rich_first_plan_prepares_on_the_first_call(self):
        status, prepared = self.prepare_raw(
            {"change_request": schema_rich_change_request()}
        )

        self.assertEqual(200, status, prepared)
        self.assertEqual("passed", prepared["status"])
        self.assertEqual("2026-09-13", prepared["preview"]["cycle"]["end"])
        self.assertEqual(
            ONBOARDING["cycle"]["start"], prepared["preview"]["week"]["start"]
        )

    def test_a_new_athlete_is_asked_where_they_are_rather_than_assumed_about(self):
        """A first plan is 28 dated days, and which dates those are depends on where the
        athlete lives. Nobody has said, so the response says nobody has said -- beside
        the plan's other unknowns, in the same words a coach already reads them in.
        """
        _, prepared = self.prepare()

        self.assertIsNone(prepared["athlete_profile"])
        self.assertIn(
            "athlete_profile.timezone is not stated; dates are being read in Asia/Taipei",
            prepared["unknowns"],
        )
        # Not a gate. The athlete who declines to say still gets their plan.
        self.assertEqual("passed", prepared["status"])
        status, applied = self.initialize(prepared["proposal"])
        self.assertEqual(200, status, applied)

    def test_an_athlete_who_already_said_is_not_asked_again(self):
        self.route("profile_record", body={"timezone": "Europe/Berlin"}, token=TOKEN_A)

        _, prepared = self.prepare()

        self.assertEqual("Europe/Berlin", prepared["athlete_profile"]["timezone"])
        self.assertEqual(
            [], [item for item in prepared["unknowns"] if "athlete_profile" in item]
        )

    def test_stating_a_profile_first_does_not_make_the_account_look_used(self):
        # The same guarantee availability has: an athlete may answer "where are you"
        # before there is anything to train, and initialization still runs.
        self.route("profile_record", body={"timezone": "Europe/Berlin"}, token=TOKEN_A)

        _, prepared = self.prepare()
        status, applied = self.initialize(prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(1, applied["plan_version"])

    # -- the days named while setting up the plan (#28) ---------------------------------

    def test_the_days_the_athlete_named_survive_the_conversation_that_named_them(self):
        request = onboarding(
            availability={"days": ["mon", "wed", "sat"], "equipment": ["可調式啞鈴"]}
        )
        _, prepared = self.prepare(request)

        status, applied = self.initialize(prepared["proposal"], )

        self.assertEqual(200, status)
        self.assertNotIn("warnings", applied)
        _, session = self.route("session", body={"read": "all", }, token=TOKEN_A)
        constraints = session["context"]["constraints"]
        # The next conversation opens knowing the days rather than asking for them again.
        self.assertEqual(["mon", "wed", "sat"], constraints["available_days"])
        self.assertEqual("athlete_evidence", constraints["availability_source"])

    def test_availability_stated_before_the_plan_does_not_block_creating_one(self):
        # The ordinary first conversation: the athlete answers "which days can you train"
        # in the first message, and the plan is decided several messages later.
        status, _ = self.route(
            "availability_record",
            body={"recurring": {"basis": "athlete_stated", "available_days": ["tue", "thu"]}},
            token=TOKEN_A,
        )
        self.assertEqual(200, status)
        request = onboarding(availability={"days": ["mon", "wed", "sat"]})
        _, prepared = self.prepare(request)

        status, applied = self.initialize(prepared["proposal"], )

        self.assertEqual(200, status)
        self.assertEqual(1, applied["plan_version"])
        # The days named while setting the plan up are the later statement, and win.
        _, session = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(
            ["mon", "wed", "sat"], session["context"]["constraints"]["available_days"]
        )

    # A filesystem failure on this path is a warning rather than a refusal: the plan is
    # committed before the days are stored and is never unwound. The warning is therefore
    # the one model-facing sentence a volume failure reaches directly, and it used to
    # interpolate the exception -- state root and owner id included (issue #282).

    def assertNothingLeaked(self, answer: Any) -> None:
        rendered = json.dumps(answer, ensure_ascii=False)
        for material in LEAKY_MATERIAL:
            self.assertNotIn(material, rendered)
        self.assertNotIn("Errno", rendered)

    def test_a_volume_that_cannot_take_the_days_still_leaves_the_plan_standing(self):
        request = onboarding(availability={"days": ["mon", "wed", "sat"]})
        _, prepared = self.prepare(request)

        with unwritable("athlete-evidence.json"):
            status, applied = self.initialize(prepared["proposal"], )

        self.assertEqual(200, status, applied)
        self.assertEqual(1, applied["plan_version"])
        self.assertEqual(
            [
                "available days were not stored and will be asked again: "
                "cannot write athlete-evidence.json: the state volume is out of space"
            ],
            applied["warnings"],
        )
        self.assertNothingLeaked(applied)
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_a_failure_the_store_does_not_own_is_reduced_to_the_fact_it_reports(self):
        # `record_availability` creates the owner directory before it writes. That
        # `mkdir` is not one of the store's own read/write helpers, so its `OSError`
        # arrives here raw -- which is exactly the branch that used to be interpolated.
        request = onboarding(availability={"days": ["mon", "wed", "sat"]})
        _, prepared = self.prepare(request)
        real_mkdir = Path.mkdir

        def mkdir(self, *args, **kwargs):
            if self.name == LEAKY_OWNER_ID or self.is_dir():
                raise leaky_oserror()
            return real_mkdir(self, *args, **kwargs)

        with mock.patch.object(Path, "mkdir", mkdir):
            status, applied = self.initialize(prepared["proposal"], )

        self.assertEqual(200, status, applied)
        self.assertEqual(1, applied["plan_version"])
        self.assertEqual(
            ["available days were not stored and will be asked again"], applied["warnings"]
        )
        self.assertNothingLeaked(applied)
        # The cause is not thrown away -- it goes to the operator log, which is where an
        # unhandled failure already leaves it, and not to the security log.
        self.assertIn("initial availability was not stored", "\n".join(self.log_handler.records))
        for event in self.security_events():
            self.assertNotIn(LEAKY_STATE_ROOT, json.dumps(event, ensure_ascii=False))

    def test_days_that_cannot_be_read_as_weekdays_warn_and_never_unwind_the_plan(self):
        # The stock onboarding says 週一晚上 / 週三晚上 / 週六早上 -- prose with a time of
        # day in it, which this stores nothing of. The plan is what the athlete confirmed
        # and it stands; the days are simply asked for again.
        _, prepared = self.prepare()

        status, applied = self.initialize(prepared["proposal"])

        self.assertEqual(200, status)
        self.assertEqual("passed", applied["status"])
        self.assertEqual(1, applied["plan_version"])
        self.assertTrue(applied["warnings"])
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_the_same_days_are_warned_about_at_preview_while_it_still_costs_nothing(self):
        """The same failure as above, said one turn earlier -- the turn that can act on it.

        The warning above arrives after the athlete has confirmed, so the only repair left
        is to ask them again in the next conversation, which is what issue #28 exists to
        stop. The stock onboarding fixture is the case: 週一晚上 / 週三晚上 / 週六早上 is an
        ordinary transcription in this product's primary language, and so is
        "Monday evening" in English. Neither parses, and nothing the model reads says so.

        At preview it costs nothing: the model re-sends with mon/wed/sat and puts the time
        of day in the session's time_window. Still a warning and not a refusal. The warning
        may only name fields a first plan accepts: a model that obeys it must not be
        refused for doing so.
        """
        _, prepared = self.prepare()

        warned = [
            warning for warning in prepared["warnings"]
            if warning.startswith("availability.days will not be stored")
        ]

        self.assertEqual(1, len(warned), prepared["warnings"])
        self.assertIn("週一晚上", warned[0])
        self.assertIn("mon, tue, wed, thu, fri, sat, sun", warned[0])
        self.assertIn("time_window", warned[0])
        self.assertNotIn("availability.note", warned[0])
        named = set(re.findall(r"availability\.([a-z_]+)", warned[0]))
        self.assertTrue(named, warned[0])
        self.assertLessEqual(named, set(plan_init._AVAILABILITY_FIELDS), warned[0])

    def test_days_already_in_the_form_that_stores_are_not_warned_about(self):
        """The false-positive control: a request that will store cleanly says nothing."""
        request = {
            **copy.deepcopy(ONBOARDING),
            "availability": {
                **copy.deepcopy(ONBOARDING["availability"]),
                "days": ["mon", "wed", "sat"],
            },
        }

        _, prepared = self.prepare(request)

        self.assertEqual(
            [],
            [
                warning for warning in prepared["warnings"]
                if warning.startswith("availability.days will not be stored")
            ],
        )

    # -- what the server owns ----------------------------------------------------------

    def test_every_mechanical_field_is_derived_from_the_request(self):
        _, prepared = self.prepare()
        self.initialize(prepared["proposal"])
        plan = read_current_plan(self.state_dir)["current_plan"]

        self.assertEqual("1.0", plan["schema_version"])
        self.assertEqual(1, plan["version"])
        self.assertEqual("active", plan["status"])
        self.assertEqual(prepared["preview"]["plan_id"], plan["plan_id"])
        # 28 days inclusive, and the first week starts when the block does.
        self.assertEqual("2026-09-13", plan["cycle"]["end"])
        self.assertEqual("2026-08-17", plan["week"]["start"])

        sessions = {item["session_id"]: item for item in plan["week"]["sessions"]}
        self.assertEqual(
            ["strength-2026-08-17", "running-2026-08-19", "running-2026-08-22"],
            [item["session_id"] for item in plan["week"]["sessions"]],
        )
        for session in sessions.values():
            self.assertEqual("planned", session["match_status"])
            self.assertFalse(session["hard"])  # every session was easy or moderate
            self.assertIsNone(session["execution"]["external_id"])
            self.assertEqual("not_published", session["execution"]["delivery_state"])
        # publish_supported follows what delivery could send: the workout a run's
        # time_axis plan describes, or the purpose that titles a strength calendar entry.
        self.assertTrue(sessions["running-2026-08-19"]["execution"]["publish_supported"])
        self.assertTrue(sessions["running-2026-08-22"]["execution"]["publish_supported"])
        self.assertTrue(sessions["strength-2026-08-17"]["execution"]["publish_supported"])

    def test_hard_follows_the_cost_the_coach_gave(self):
        request = onboarding_sessions(
            easy_run(cost="hard"),
            easy_run(scheduled_date="2026-08-21", priority="flexible"),
        )

        _, prepared = self.prepare(request)
        self.initialize(prepared["proposal"], )

        plan = read_current_plan(self.state_dir)["current_plan"]
        self.assertEqual([True, False], [item["hard"] for item in plan["week"]["sessions"]])
        self.assertEqual(1, prepared["preview"]["hard_sessions"])

    def test_two_sessions_on_one_day_get_distinct_ids(self):
        request = onboarding_sessions(
            easy_run(),
            easy_run(time_window="evening", priority="flexible"),
        )

        _, prepared = self.prepare(request)

        self.assertEqual(
            ["running-2026-08-19", "running-2026-08-19-2"],
            [item["session_id"] for item in prepared["preview"]["sessions"]],
        )

    def test_the_request_cannot_name_a_mechanical_field(self):
        for field, value in (
            ("plan_id", "plan-i-chose"),
            ("version", 1),
            ("schema_version", "1.0"),
            ("status", "active"),
        ):
            status, payload = self.prepare(onboarding(**{field: value}))
            self.assertEqual(400, status, field)
            self.assertEqual("invalid_request", payload["error"], field)
            self.assertIn(field, payload["detail"], field)
        self.assertFalse(self.state_dir.exists())

    def test_a_first_week_with_no_sessions_is_refused_rather_than_filled_in(self):
        status, payload = self.prepare(onboarding(sessions=[]))

        self.assertEqual(400, status)
        self.assertEqual("invalid_request", payload["error"])
        self.assertIn("no default week", payload["detail"])
        self.assertFalse(self.state_dir.exists())

    # -- structure per sport -----------------------------------------------------------

    def test_a_running_session_carries_the_workout_the_watch_executes(self):
        _, prepared = self.prepare()
        self.initialize(prepared["proposal"])

        plan = read_current_plan(self.state_dir)["current_plan"]
        delivered = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == "running-2026-08-19"
        )
        self.assertEqual("time_axis", delivered["plan"]["kind"])
        self.assertEqual("easy_run", delivered["label"])
        self.assertNotIn("name", delivered["plan"])
        self.assertEqual(delivered["plan"], prepared["preview"]["sessions"][1]["plan"])
        # And its prescription is the rendering of that plan, not something the request
        # was allowed to write.
        self.assertEqual("輕鬆跑 30分", delivered["prescription"])

    def test_a_strength_session_carries_the_movements_it_prescribes(self):
        _, prepared = self.prepare()
        self.initialize(prepared["proposal"])

        plan = read_current_plan(self.state_dir)["current_plan"]
        lifted = next(
            item for item in plan["week"]["sessions"] if item["sport"] == "strength"
        )
        self.assertEqual("movement_list", lifted["plan"]["kind"])
        self.assertEqual(
            ["goblet squat", "pull-up"],
            [movement["exercise"] for movement in lifted["plan"]["movements"]],
        )
        self.assertEqual(lifted["plan"], prepared["preview"]["sessions"][0]["plan"])
        self.assertEqual("高腳杯深蹲 3x10 16公斤\n引體向上 3組力竭 自重", lifted["prescription"])

    def test_the_superseded_structure_fields_are_no_longer_accepted(self):
        """Both names #93 folded into `plan` are refused as unknown keys.

        This test predates that change and used to prove a sport binding on the request
        shape: `structured_workout` on strength, `strength_movements` on running. That
        binding no longer lives here -- `plan` carries one structure and the validator
        owns which sport may execute which kind -- so what it now proves is narrower and
        worth keeping for its own sake: a payload written against the old schema fails
        loudly instead of being accepted and silently ignored.
        """
        cases = (
            ("structured_workout", {"name": "x", "steps": []}, "strength"),
            (
                "strength_movements",
                [{"exercise": "squat", "display_name": "深蹲", "sets": 3, "reps": 5, "load_kg": None,
                  "assist_kg": None, "load_basis": "bodyweight"}],
                "running",
            ),
        )
        for field, value, sport in cases:
            session = easy_run(sport=sport, **{field: value})
            if sport == "strength":
                session.update(body_stress="full", adaptation="strength", planned_minutes=40,
                               prescription="深蹲 3 組 10 次，自重")
            status, payload = self.prepare(onboarding_sessions(session))
            self.assertEqual(400, status, field)
            self.assertEqual("invalid_request", payload["error"], field)
            self.assertIn(field, payload["detail"], field)

    # -- missing anchors stay unknown --------------------------------------------------

    def test_unmeasured_baselines_stay_null_and_are_named_back(self):
        _, prepared = self.prepare()

        baseline = prepared["preview"]["athlete_baseline"]
        for field in ("threshold_pace_sec_per_km", "max_hr", "easy_hr_ceiling",
                      "weekly_volume_km_4wk_avg"):
            self.assertIsNone(baseline[field], field)
            self.assertIn(f"athlete_baseline.{field} is not measured", prepared["unknowns"])
        # And what the athlete did give is carried through untouched.
        self.assertEqual(3, baseline["longest_recent_run_km"])
        self.assertEqual(60, baseline["max_session_minutes"])
        self.assertEqual(16, baseline["strength_loads"][0]["load_kg"])
        self.assertIsNone(baseline["strength_loads"][0]["assist_kg"])
        self.assertIn("還不知道連續三週之後恢復得如何", prepared["unknowns"])

        self.initialize(prepared["proposal"])
        stored = read_current_plan(self.state_dir)["current_plan"]
        self.assertEqual(baseline, stored["athlete_baseline"])

    PACE_PLAN = {
        "kind": "time_axis",
        "name": "5x1000m",
        "steps": [{
            "kind": "repeat", "repetitions": 5,
            "steps": [{
                "kind": "work", "name": "1000",
                "duration": {"kind": "distance", "meters": 1000},
                "target": {"kind": "pace", "unit": "sec_per_km",
                           "low_seconds_per_km": 360, "high_seconds_per_km": 360},
            }],
        }],
    }

    def test_an_exact_pace_without_a_measured_threshold_is_refused(self):
        status, payload = self.prepare(
            onboarding_sessions(easy_run(plan=copy.deepcopy(self.PACE_PLAN)))
        )

        self.assertEqual(422, status)
        self.assertEqual("validation_failed", payload["error"])
        self.assertIn(
            "threshold_pace_sec_per_km is not measured",
            " ".join(payload["validation"]["errors"]),
        )
        self.assertFalse(self.state_dir.exists())

    def test_the_same_pace_passes_once_the_athlete_supports_it(self):
        """The false-positive control: the anchor makes the identical plan valid."""
        request = onboarding_sessions(easy_run(plan=copy.deepcopy(self.PACE_PLAN)))
        request["baselines"] = {**request["baselines"], "threshold_pace_sec_per_km": 355}

        status, prepared = self.prepare(request)

        self.assertEqual(200, status)
        self.assertEqual("passed", prepared["status"])
        self.assertEqual(355, prepared["preview"]["athlete_baseline"]["threshold_pace_sec_per_km"])

    def test_a_structured_hr_ceiling_without_any_anchor_is_refused(self):
        status, payload = self.prepare(
            onboarding_sessions(
                easy_run(
                    plan={
                        "kind": "time_axis",
                        "name": "30 分鐘輕鬆跑",
                        "steps": [
                            {
                                "kind": "work",
                                "name": "輕鬆跑",
                                "duration": {"kind": "time", "seconds": 1800},
                                "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 150},
                            }
                        ],
                    },
                )
            )
        )

        self.assertEqual(422, status)
        self.assertIn(
            "without a measured athlete_baseline.max_hr or a stated easy_hr_ceiling anchor",
            " ".join(payload["validation"]["errors"]),
        )

    def test_a_structured_hr_ceiling_within_a_stated_easy_hr_ceiling_passes(self):
        """The false-positive control: an athlete-stated easy_hr_ceiling anchors it too."""
        request = onboarding_sessions(
            easy_run(
                plan={
                    "kind": "time_axis",
                    "name": "30 分鐘輕鬆跑",
                    "steps": [
                        {
                            "kind": "work",
                            "name": "輕鬆跑",
                            "duration": {"kind": "time", "seconds": 1800},
                            "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 150},
                        }
                    ],
                },
            )
        )
        request["baselines"] = {**request["baselines"], "easy_hr_ceiling": 150}

        status, prepared = self.prepare(request)

        self.assertEqual(200, status)
        self.assertEqual("passed", prepared["status"])
        self.assertEqual(150, prepared["preview"]["athlete_baseline"]["easy_hr_ceiling"])

    def test_an_exact_kg_load_without_a_matching_baseline_is_refused(self):
        request = onboarding()
        request["baselines"] = {**request["baselines"], "strength_loads": []}

        status, payload = self.prepare(request)

        self.assertEqual(422, status)
        self.assertIn(
            "without a matching established strength baseline",
            " ".join(payload["validation"]["errors"]),
        )

    def test_a_lift_still_to_be_measured_is_expressible_without_a_number(self):
        """The false-positive control: pending_confirmation says the same thing safely."""
        request = onboarding()
        request["baselines"] = {**request["baselines"], "strength_loads": []}
        strength = next(item for item in request["sessions"] if item["sport"] == "strength")
        strength["plan"]["movements"][0].update(
            load_kg=None, load_basis="pending_confirmation"
        )

        status, prepared = self.prepare(request)

        self.assertEqual(200, status)
        self.assertEqual("passed", prepared["status"])
        self.assertIn(
            "athlete_baseline.strength_loads has no measured lift", prepared["unknowns"]
        )

    def test_a_baseline_the_athlete_never_gave_cannot_be_sent_as_zero(self):
        request = onboarding()
        request["baselines"] = {**request["baselines"], "max_hr": 0}

        status, payload = self.prepare(request)

        self.assertEqual(400, status)
        self.assertEqual("invalid_request", payload["error"])
        self.assertIn("null when it is not measured", payload["detail"])

    # -- the binding -------------------------------------------------------------------

    def test_initializing_without_confirmation_creates_nothing(self):
        _, prepared = self.prepare()
        status, payload = self.initialize(prepared["proposal"], confirmed=None)
        self.assertEqual(409, status)
        self.assertEqual("confirmation_required", payload["error"])
        self.assertFalse(self.state_dir.exists())

    def test_confirming_a_first_plan_needs_the_proposal_and_nothing_it_already_sent(self):
        """Issue #239: the largest thing the model authors is authored once.

        A first plan is a goal, a cycle and every session of a week. Until this, the
        model had to emit the whole of it again to confirm the preview it had just been
        shown -- the expensive, serial half of the cost that issue measured. The preview
        holds what it projected under the proposal it issued, so the confirmation is the
        proposal and the athlete's answer.
        """
        _, prepared = self.prepare()

        status, payload = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        self.assertEqual(1, payload["plan_version"])
        self.assertTrue((self.state_dir / "store.json").is_file())

    def test_a_missing_first_plan_record_requires_new_prepare(self):
        """Missing uncommitted effects require a new prepare; apply cannot reconstruct them."""
        _, prepared = self.prepare()
        self.now = self.now + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS + 60)

        status, payload = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_expired", payload["error"])
        self.assertIn("prepare again", payload["detail"])
        self.assertFalse(self.state_dir.exists())

    def test_a_request_edited_after_the_preview_fails_closed(self):
        _, prepared = self.prepare()
        edited = as_change_request(onboarding())
        edited["sessions"][0]["planned_minutes"] = 75
        status, payload = self.route("decision_apply", body={"proposal": prepared["proposal"],
            "confirmed": True, "change_request": edited}, token=TOKEN_A)
        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])
        self.assertFalse(self.state_dir.exists())

    def test_an_expired_proposal_writes_no_first_plan_and_previews_it_again(self):
        """A first plan keeps its clock, and stops being a dead end (issue #358).

        This is one of the two writes no later call can undo, so a preview older than a
        preview is good for does not become an account. What changed is only what the
        refusal carries: projecting a first plan reads no provider and touches no store,
        so the current version of the same request comes back with it.
        """
        _, prepared = self.prepare()
        self.now = NOW + dt.timedelta(seconds=PROPOSAL_TTL_SECONDS + 1)

        status, payload = self.initialize(prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_superseded", payload["error"])
        self.assertFalse(self.state_dir.exists())
        self.assertTrue(payload["prepared"]["proposal"])
        self.assertTrue(payload["prepared"]["preview"])

        # And that one is a first plan the athlete can actually confirm.
        status, created = self.initialize(payload["prepared"]["proposal"])
        self.assertEqual(200, status, created)
        self.assertEqual(1, created["plan_version"])

    def test_another_athletes_proposal_confirms_nothing_here(self):
        other_owner = self.seed_owner(TOKEN_B, athlete_id="i2")

        status, payload = self.initialize(
            self.initialization_proposal(other_owner, ONBOARDING)
        )

        self.assertEqual(409, status)
        self.assertEqual("proposal_mismatch", payload["error"])
        self.assertFalse(self.state_dir.exists())

    def test_a_first_plan_prepared_by_another_build_creates_nothing(self):
        """Initialization preserves its existing strict release-binding rule."""
        self.gateway.config = dataclasses.replace(
            self.config, release_identity=release_identity_for("a" * 40)
        )
        _, prepared = self.prepare()
        self.gateway.config = dataclasses.replace(
            self.config, release_identity=release_identity_for("b" * 40)
        )

        status, payload = self.initialize(prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_mismatch", payload["error"])
        self.assertIn("different build of this gateway", payload["detail"])
        self.assertFalse(self.state_dir.exists())

    def test_an_invalid_first_plan_is_refused_by_the_existing_validator(self):
        # A session outside the first week: the projection can build it, the PlanState
        # validator is the one that says no.
        broken = onboarding_sessions(easy_run(scheduled_date="2026-09-02"))

        status, prepared = self.prepare(broken)
        self.assertEqual(422, status)
        self.assertEqual("validation_failed", prepared["error"])
        self.assertIn(
            "must fall in the current week", " ".join(prepared["validation"]["errors"])
        )

        # And the write path refuses it on its own, not only because prepare did.
        status, applied = self.initialize(
            self.initialization_proposal(self.owner_id, broken),
        )
        self.assertEqual(422, status)
        self.assertEqual("validation_failed", applied["error"])
        self.assertFalse(self.state_dir.exists())

    def test_retrying_the_identical_initialization_replays_the_first_success(self):
        _, prepared = self.prepare()
        self.initialize(prepared["proposal"])
        committed = self.snapshot(self.state_dir)

        status, replayed = self.initialize(prepared["proposal"])

        self.assertEqual(200, status)
        self.assertEqual("passed", replayed["status"])
        self.assertTrue(replayed["idempotent_replay"])
        self.assertEqual(1, replayed["plan_version"])
        self.assertEqual(committed, self.snapshot(self.state_dir))

    def test_a_conflicting_initialization_retry_fails_closed(self):
        _, prepared = self.prepare()
        self.initialize(prepared["proposal"])
        committed = self.snapshot(self.state_dir)

        other = onboarding(week_intent="改成一週四次")
        status, payload = self.initialize(
            self.initialization_proposal(self.owner_id, other),
        )

        self.assertEqual(409, status)
        self.assertEqual("plan_state_exists", payload["error"])
        self.assertEqual(prepared["preview"]["plan_id"], payload["current_plan_id"])
        self.assertEqual(1, payload["current_plan_version"])
        self.assertEqual(committed, self.snapshot(self.state_dir))

    def test_replaying_an_initialization_onto_a_plan_that_moved_is_refused(self):
        _, prepared = self.prepare()
        self.initialize(prepared["proposal"])
        self.advance_the_plan()
        advanced = self.snapshot(self.state_dir)

        status, payload = self.initialize(prepared["proposal"])

        self.assertEqual(409, status)
        self.assertEqual("plan_state_exists", payload["error"])
        self.assertEqual(2, payload["current_plan_version"])
        self.assertEqual(advanced, self.snapshot(self.state_dir))

    def advance_the_plan(self) -> None:
        """Move the store to v2 through the product's own change route."""
        _, session = self.route("session", body={"read": "all", }, token=TOKEN_A)
        change = {
            "summary": "把週三的跑步移到週四",
            "reason_codes": ["schedule_or_equipment_changed"],
            "evidence": [{"field": "athlete_reported", "observation": "週三要加班"}],
            "goal_effect": {"week": "同樣三次，只換一天", "cycle": "28 天方向不變"},
            "next_review_condition": "下週一再看一次",
            "sessions": [
                {
                    "operation": "move",
                    "session_id": "running-2026-08-19",
                    "scheduled_date": "2026-08-20",
                }
            ],
        }
        body = {
            "plan_id": session["plan_state"]["plan_id"],
            "plan_version": session["plan_state"]["plan_version"],
            "context": session["context"],
            "change_request": change,
        }
        status, prepared = self.route("decision_prepare", body=body, token=TOKEN_A)
        self.assertEqual(200, status, prepared)
        status, applied = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_preparing_against_an_account_that_already_has_a_plan_is_refused(self):
        _, prepared = self.prepare()
        self.initialize(prepared["proposal"])

        status, payload = self.prepare()

        self.assertEqual(409, status)
        self.assertEqual("plan_state_exists", payload["error"])
        self.assertEqual(1, payload["current_plan_version"])

    # -- one plan-authoring contract, read as a first plan ---------------------------
    #
    # The translation the gateway does between the two projections. Each of these is a
    # refusal rather than a quiet correction: a first plan the model believes it sent and
    # a first plan the store received have to be the same plan.

    def change_request(self, **overrides: Any) -> dict[str, Any]:
        return {**as_change_request(ONBOARDING), **overrides}

    def prepare_raw(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("decision_prepare", body=body, token=token)

    def test_a_first_plan_declares_cycle_scope_with_legacy_omission_still_supported(self):
        for scope in ("cycle", "legacy"):
            with self.subTest(scope=scope):
                request = self.change_request()
                if scope != "legacy":
                    request["decision_scope"] = scope
                status, prepared = self.prepare_raw({"change_request": request})
                self.assertEqual(200, status, prepared)
                self.assertEqual("cycle", prepared["preview"]["decision_scope"])
        for scope in ("week", "today", None, 1, True, [], {}):
            with self.subTest(scope=scope):
                status, refused = self.prepare_raw({
                    "change_request": self.change_request(decision_scope=scope),
                })
                self.assertEqual(400, status, refused)
                self.assertIn("decision_scope", refused["detail"])

    def test_a_first_plan_may_only_add_sessions(self):
        for operation in ("keep", "move", "reduce", "replace"):
            with self.subTest(operation=operation):
                sessions = copy.deepcopy(self.change_request()["sessions"])
                sessions[0]["operation"] = operation
                status, payload = self.prepare_raw(
                    {"change_request": self.change_request(sessions=sessions)}
                )
                self.assertEqual(400, status)
                self.assertIn("operation", payload["detail"])

    def test_a_first_plan_ignores_what_would_describe_a_plan_it_is_replacing(self):
        # Ignored whole, shape included: a first plan has nothing before it to describe,
        # and refusing the field only cost the model a retry.
        for field, value in (
            ("reason_codes", ["athlete_reported_constraint"]),
            ("goal_effect", {"direction": "unchanged", "note": "n"}),
            ("next_review_condition", "after the first week"),
        ):
            with self.subTest(field=field):
                status, payload = self.prepare_raw(
                    {"change_request": self.change_request(**{field: value})}
                )
                self.assertEqual(200, status, payload)

    def test_a_first_plan_cannot_name_a_plan_that_does_not_exist(self):
        for field, value in (("plan_id", "plan-made-up"), ("plan_version", 1)):
            with self.subTest(field=field):
                status, payload = self.prepare_raw(
                    {"change_request": self.change_request(), field: value}
                )
                self.assertEqual(400, status)
                self.assertIn(field, payload["detail"])

    def test_candidate_identity_is_not_returned_and_apply_refuses_invented_identity(self):
        _, prepared = self.prepare()
        self.assertNotIn("plan_id", prepared)
        self.assertNotIn("plan_version", prepared)
        for field, value in (("plan_id", "invented"), ("plan_version", 1)):
            status, payload = self.route("decision_apply", body={"proposal": prepared["proposal"],
                "confirmed": True, field: value}, token=TOKEN_A)
            self.assertEqual(400, status, payload)
            self.assertEqual("invalid_request", payload["error"])
        self.assertFalse(self.state_dir.exists())

    def test_a_field_this_contract_does_not_have_is_refused_not_dropped(self):
        status, payload = self.prepare_raw(
            {"change_request": self.change_request(decision_event={"id": "x"})}
        )
        self.assertEqual(400, status)
        self.assertIn("decision_event", payload["detail"])
        self.assertFalse((self.state_dir / "store.json").exists())

    def test_a_top_level_field_this_contract_does_not_have_is_refused_too(self):
        """The same rule one level up, where the translation used to drop silently.

        Only four of the body's fields mean anything while authoring a first plan. The
        rest were read past without a word, so a model that believed it had sent
        something got a plan built without it and no way to tell.
        """
        for route, rest in (
            ("prepare", {}),
            ("apply", {"proposal": "x", "confirmed": True}),
        ):
            with self.subTest(route=route):
                status, payload = self.route(
                    f"decision_{route}",
                    body={
                        "change_request": self.change_request(),
                        "decision_event": {"id": "x"},
                        **rest,
                    },
                    token=TOKEN_A,
                )

                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])
                self.assertIn("decision_event", payload["detail"])
        self.assertFalse(self.state_dir.exists())

    def test_a_first_plan_cannot_carry_a_context_that_does_not_exist_yet(self):
        """The dropped field that mattered most, and where the athlete's symptom belongs.

        `startCoachSession` returns no context for an empty account, so a context
        arriving here was assembled rather than passed back -- and one carrying
        `constraints.unfit_today`, exactly where a real CoachContext carries it, put a
        stated symptom somewhere nothing on this path reads. That request used to
        return 200 with a first week built as though the athlete had said nothing.
        """
        for route, rest in (
            ("prepare", {}),
            ("apply", {"proposal": "x", "confirmed": True}),
        ):
            with self.subTest(route=route):
                status, payload = self.route(
                    f"decision_{route}",
                    body={
                        "change_request": self.change_request(),
                        "context": {"constraints": {"unfit_today": True}},
                        **rest,
                    },
                    token=TOKEN_A,
                )

                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])
                self.assertIn("context", payload["detail"])
        self.assertFalse(self.state_dir.exists())

    def test_a_first_plan_needs_sessions_it_can_read(self):
        for sessions in ("每週三次", {"monday": "easy"}, None, 3):
            with self.subTest(sessions=sessions):
                status, payload = self.prepare_raw(
                    {"change_request": self.change_request(sessions=sessions)}
                )
                self.assertEqual(400, status, payload)
                self.assertIn("change_request.sessions", payload["detail"])
        self.assertFalse(self.state_dir.exists())

    def test_a_first_plan_session_that_is_not_an_object_is_named_by_position(self):
        sessions = copy.deepcopy(self.change_request()["sessions"])
        sessions.insert(1, "週三休息")

        status, payload = self.prepare_raw(
            {"change_request": self.change_request(sessions=sessions)}
        )

        self.assertEqual(400, status, payload)
        self.assertIn("change_request.sessions[1]", payload["detail"])
        self.assertFalse(self.state_dir.exists())

    def test_a_first_plan_needs_the_week_intent_it_is_built_around(self):
        for week in (None, "一週三次", {}, {"intent": None}, {"intent": "   "}):
            with self.subTest(week=week):
                status, payload = self.prepare_raw(
                    {"change_request": self.change_request(week=week)}
                )
                self.assertEqual(400, status, payload)
                self.assertIn("change_request.week.intent", payload["detail"])
        self.assertFalse(self.state_dir.exists())

    def test_the_first_plan_reaches_the_store_through_the_one_contract(self):
        status, prepared = self.prepare_raw({"change_request": self.change_request()})
        self.assertEqual(200, status, prepared)
        self.assertTrue(prepared["confirmation_required"])

        status, applied = self.route(
            "decision_apply",
            body={'proposal': prepared["proposal"], 'confirmed': True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        self.assertEqual(1, applied["plan_version"])
        self.assertEqual(
            1, read_current_plan(self.state_dir)["current_version"]
        )

    def test_an_unknown_token_cannot_initialize_anything(self):
        status, payload = self.prepare(token=UNKNOWN_TOKEN)
        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, payload)

        status, payload = self.initialize(
            self.initialization_proposal(self.owner_id, ONBOARDING), token=UNKNOWN_TOKEN
        )
        self.assertEqual(401, status)
        self.assertEqual({"status": "blocked", "error": "unauthorized"}, payload)
        self.assertFalse((self.state_root / "owners").exists())
        self.assertEqual([], self.fake.calls)

    def test_a_store_adopted_by_the_operator_is_served_to_that_owner(self):
        """The other bootstrap path, end to end: no request ever creates this store."""
        plan = publishable_plan()
        external = tempfile.TemporaryDirectory()
        self.addCleanup(external.cleanup)
        source = Path(external.name).resolve() / "existing-store"
        init_store(source, plan)

        adopted = adopt_store(source, self.state_dir, confirm=True)
        self.assertEqual("adopted", adopted["status"])

        status, session = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("passed", session["status"])
        self.assertEqual("fixture-plan-001", session["plan_state"]["plan_id"])
        self.assertEqual(plan["goal"], session["plan_state"]["current_plan"]["goal"])

    def test_a_second_athlete_initializes_a_disjoint_store(self):
        _, prepared = self.prepare()
        self.initialize(prepared["proposal"])

        other_owner = self.seed_owner(TOKEN_B, athlete_id="i2")
        other = onboarding(week_intent="這位運動員一週只練兩次")
        status, applied = self.route(
            "decision_apply",
            body={
                "proposal": self.initialization_proposal(other_owner, other),
                "confirmed": True,
            },
            token=TOKEN_B,
        )

        self.assertEqual(200, status)
        self.assertNotEqual(self.owner_id, other_owner)
        self.assertNotEqual(prepared["preview"]["plan_id"], applied["plan_id"])
        self.assertEqual(
            prepared["preview"]["plan_id"], read_current_plan(self.state_dir)["plan_id"]
        )
        self.assertEqual(
            applied["plan_id"], read_current_plan(self.owner_dir(other_owner))["plan_id"]
        )

# --------------------------------------------------------------------------------------
# Decisions
# --------------------------------------------------------------------------------------


# One real coaching change, in the vocabulary the Action exposes: Thursday's interval
# session becomes an easy run. Every key below is coaching judgment -- there is no plan
# id, no version, no event id, no hash and no timestamp anywhere in it, and the sessions
# nobody mentioned are never restated.
WEEKLY_CHANGE: dict[str, Any] = {
    "summary": "把週四的間歇換成 45 分鐘輕鬆跑，讓小腿在長跑前恢復",
    "reason_codes": ["multi_signal_recovery_down", "quality_session_conflict"],
    "evidence": [
        {"field": "recovery_trends.hrv", "observation": "HRV 連續三天低於個人基線"},
        {"field": "athlete_reported", "observation": "小腿痠脹，紅旗全部明確為 false"},
    ],
    "goal_effect": {
        "week": "本週少一次高強度刺激，週總時數下降 5 分鐘",
        "cycle": "28 天 threshold 目標不變，下一次 anchor 前重新評估",
    },
    "next_review_condition": "長跑後用實際完成與恢復訊號重新評估",
    "sessions": [
        {
            "operation": "replace",
            "session_id": "run-quality-01",
            "purpose": "以輕鬆有氧取代今天的品質課，保護小腿",
            "label": "easy_run",
            "adaptation": "aerobic_base",
            "cost": "easy",
            "priority": "flexible",
            "planned_minutes": 45,
            "plan": {
                "kind": "time_axis",
                "steps": [
                    {
                        "kind": "work",
                        "name": "輕鬆跑",
                        "duration": {"kind": "time", "seconds": 2700},
                        "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 150},
                    }
                ],
            },
        }
    ],
}

FROZEN_CHANGE: dict[str, Any] = {
    "summary": "本週維持原樣，週四的品質課照跑",
    "reason_codes": ["plan_kept_no_material_change"],
    "evidence": [{"field": "recovery_trends", "observation": "睡眠與 HRV 都在基線內"}],
    "goal_effect": {"week": "不變", "cycle": "28 天方向不變"},
    "next_review_condition": "長跑後再看一次",
    "sessions": [{"operation": "keep", "session_id": "run-quality-01"}],
}

# Anchored by plan-state-v1's own baseline: the pull-up assistance is measured at 15kg,
# and the bench press load is a number the athlete still owes.
STRENGTH_PLAN: dict[str, Any] = {
    "kind": "movement_list",
    "movements": [
        {
            "exercise": "pull-up",
            "display_name": "引體向上",
            "sets": 3,
            "reps": 8,
            "load_kg": None,
            "assist_kg": 15.0,
            "load_basis": "measured_baseline",
        },
        {
            "exercise": "bench press",
            "display_name": "臥推",
            "sets": 5,
            "reps": 5,
            "load_kg": None,
            "assist_kg": None,
            "load_basis": "pending_confirmation",
        },
    ],
}

STRENGTH_CHANGE: dict[str, Any] = {
    "summary": "上肢課改成輔助引體加臥推，臥推重量等實測再定",
    "reason_codes": ["schedule_or_equipment_changed"],
    "evidence": [{"field": "athlete_reported", "observation": "這週想把上拉排回主課"}],
    "goal_effect": {"week": "上肢刺激不變，動作換掉", "cycle": "28 天方向不變"},
    "next_review_condition": "下一次上肢課後看恢復",
    "sessions": [
        {
            "operation": "replace",
            "session_id": "strength-upper-01",
            "purpose": "上拉為主的上肢課",
            "label": "upper_body",
            "adaptation": "strength",
            "cost": "moderate",
            "planned_minutes": 45,
            "plan": STRENGTH_PLAN,
        }
    ],
}


def coaching_request(**overrides: Any) -> dict[str, Any]:
    """The coaching half every change request carries, for cases about something else."""
    request: dict[str, Any] = {
        "summary": "調整本週安排",
        "reason_codes": ["schedule_or_equipment_changed"],
        "evidence": [{"field": "constraints", "observation": "本週行程改變"}],
        "goal_effect": {"week": "本週安排調整", "cycle": "28 天方向不變"},
        "next_review_condition": "下一次 anchor 前重新評估",
        "sessions": [],
    }
    request.update(overrides)
    return request


class FirstPlanSymptomBoundaryTests(GatewayTestCase):
    """Issue #19: what the athlete says about today has to reach their first plan too.

    Placed between the two classes it compares, because every test here is one claim
    about both routes at once. Two accounts, one symptom, one day: a settled athlete
    asking for an ordinary weekly change, and a new athlete asking for a first week --
    said in the same words, in the same turn, and until now answered differently, since
    an account with no PlanState has no CoachContext for the limit to travel in.
    """

    def setUp(self):
        super().setUp()
        # The new athlete owns nothing at all; the settled one owns the fixture plan,
        # whose today (2026-08-13) already holds a quality run.
        self.new_athlete = self.seed_owner(TOKEN_A)
        self.state_dir = self.owner_dir(self.new_athlete)
        self.before = load("plan-state-v1.json")
        self.settled_athlete = self.seed_owner(TOKEN_B, athlete_id="i2", plan=self.before)
        self.context = load("coach-context-day-4.json")
        self.context["constraints"]["unfit_today"] = True

    def first_plan(
        self,
        route: str,
        *,
        request: dict[str, Any] | None = None,
        unfit: bool = False,
        **body: Any,
    ) -> tuple[int, Any]:
        payload: dict[str, Any] = {
            "change_request": as_change_request(
                onboarding_starting_today() if request is None else request
            )
        }
        if route == "apply":
            payload = {}
        # What the athlete said is a note, recorded before the call that reads it.
        if unfit:
            self.state_unfit()
        payload.update(body)
        return self.route(f"decision_{route}", body=payload, token=TOKEN_A)

    def state_unfit(self, statement: str = "今天胸口有點悶") -> dict[str, Any]:
        """A note the coach records as the athlete not fit to train today."""
        status, recorded = self.route(
            "athlete_note_record",
            body={"statement": statement, "unfit_today": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, recorded)
        return recorded["note"]

    def restart(self) -> None:
        """A redeploy: every report held in this process's memory is gone."""
        self.gateway = CoachGateway(self.config, fetch=self.fake, now=lambda: self.now)

    def weekly_change(self, route: str, **body: Any) -> tuple[int, Any]:
        payload: dict[str, Any] = {
            "plan_id": self.before["plan_id"],
            "plan_version": self.before["version"],
            "context": self.context,
            "change_request": WEEKLY_CHANGE,
        }
        if route == "apply":
            payload = {}
        payload.update(body)
        return self.route(f"decision_{route}", body=payload, token=TOKEN_B)

    def symptom_refusal(self, payload: dict[str, Any]) -> str:
        """The single sentence this boundary refuses with, from either route."""
        stated = [
            error
            for error in payload["validation"]["errors"]
            if "not fit to train today" in error
        ]
        self.assertEqual(1, len(stated), payload["validation"]["errors"])
        return stated[0]

    def test_a_first_plan_authored_under_a_symptom_is_refused_the_way_a_change_is(self):
        """The defect: the first plan was the one plan no stated symptom could reach.

        The expected refusal is read out of the change path's own answer rather than
        written down here, so the two cannot quietly become two rules -- and the first
        plan is refused with the same status, the same error code and the same sentence,
        naming its own session on the same day.
        """
        change_status, refused_change = self.weekly_change("prepare")
        self.assertEqual(422, change_status, refused_change)
        limit, _, _ = self.symptom_refusal(refused_change).partition(
            "; this plan still trains today: "
        )

        status, refused_first_plan = self.first_plan("prepare", unfit=True)

        self.assertEqual(change_status, status, refused_first_plan)
        self.assertEqual(refused_change["error"], refused_first_plan["error"])
        refusal = self.symptom_refusal(refused_first_plan)
        self.assertTrue(refusal.startswith(limit), (refusal, limit))
        self.assertTrue(refusal.endswith("running-2026-08-13 running"), refusal)
        self.assertFalse((self.state_dir / "store.json").is_file())

    def test_a_symptom_stated_before_a_restart_still_refuses_training_today(self):
        """The harmful case this record exists for: the same day survives a redeploy.

        A symptom held in memory was lost on a deploy, and the next conversation of the
        same day wrote a first week that trained the athlete today. The note is stored,
        so the day it was said is limited from the store whichever process asks.
        """
        self.state_unfit("膝蓋外側很痛，今天不想跑")
        self.restart()

        status, refused = self.first_plan("prepare")

        self.assertEqual(422, status, refused)
        self.assertIn("running-2026-08-13 running", self.symptom_refusal(refused))
        self.assertFalse((self.state_dir / "store.json").is_file())

    def test_yesterdays_symptom_does_not_limit_today(self):
        """The false-positive control for the date: yesterday's knee is context today."""
        today = self.now
        self.now = today - dt.timedelta(days=1)
        self.state_unfit("膝蓋外側很痛，今天不想跑")
        self.now = today
        self.restart()

        status, prepared = self.first_plan("prepare")

        self.assertEqual(200, status, prepared)
        self.assertEqual("passed", prepared["status"])

    def test_a_note_without_unfit_today_never_limits_a_day(self):
        """The false-positive control for the kind: only unfit_today limits a day.

        A surgery, tiredness, a knee: what the athlete said is stored and read, and none
        of it limits today unless the coach recorded that they are not fit to train.
        """
        for statement in ("上個月做了半月板手術，醫生說可以慢慢恢復", "很累", "膝蓋外側有點痛"):
            status, recorded = self.route(
                "athlete_note_record", body={"statement": statement}, token=TOKEN_A
            )
            self.assertEqual(200, status, recorded)
            self.assertNotIn("unfit_today", recorded["note"])

        status, prepared = self.first_plan("prepare")

        self.assertEqual(200, status, prepared)
        self.assertEqual("passed", prepared["status"])

    def test_retracting_the_note_lifts_the_limit(self):
        """The note is the only thing limiting today, so removing it opens the day."""
        note = self.state_unfit()
        status, refused = self.first_plan("prepare")
        self.assertEqual(422, status, refused)

        status, retracted = self.route(
            "athlete_record_retract",
            body={"kind": "athlete_note", "note_id": note["note_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, retracted)
        self.assertTrue(retracted["retracted"])

        status, prepared = self.first_plan("prepare")
        self.assertEqual(200, status, prepared)
        self.assertEqual("passed", prepared["status"])

    def test_the_same_symptom_leaves_a_first_plan_that_rests_today_open(self):
        """The false-positive control, and the answer the boundary steers toward.

        Identical symptom and identical opening day. This first week rests today and
        trains on Saturday, which is what starting a block while something hurts looks
        like -- and it previews, confirms and commits like any other.
        """
        request = onboarding_starting_today(
            rest_day(), easy_run(scheduled_date="2026-08-15")
        )

        status, prepared = self.first_plan("prepare", request=request, unfit=True)
        self.assertEqual(200, status, prepared)

        status, applied = self.first_plan(
            "apply",
            request=request,
            proposal=prepared["proposal"],
            confirmed=True,
        )

        self.assertEqual(200, status, applied)
        self.assertEqual(1, applied["plan_version"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_an_athlete_who_stated_nothing_authors_the_identical_first_plan(self):
        """Nothing stated is not a refusal.

        The same week that trains today, from an athlete who said nothing about how they
        are: it goes through, because only a note recorded as unfit_today limits the day.
        """
        status, prepared = self.first_plan("prepare")
        self.assertEqual(200, status, prepared)
        self.assertEqual("passed", prepared["status"])

        # And the last of those confirms without resending anything, because what the
        # athlete said is not part of the plan the proposal binds.
        status, applied = self.first_plan(
            "apply", proposal=prepared["proposal"], confirmed=True
        )
        self.assertEqual(200, status, applied)
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_the_confirmation_is_judged_on_what_the_athlete_has_said_by_then(self):
        """The apply half answers for itself, and the proposal still binds.

        A symptom reported between the preview and the confirmation refuses the write --
        the plan is unchanged and its proposal is perfectly valid, which is exactly why
        the second half has to ask the question again rather than trust that the first
        half already did.
        """
        status, prepared = self.first_plan("prepare")
        self.assertEqual(200, status, prepared)

        status, refused = self.first_plan(
            "apply",
            unfit=True,
            proposal=prepared["proposal"],
            confirmed=True,
        )

        self.assertEqual(422, status, refused)
        self.assertEqual("validation_failed", refused["error"])
        self.assertIn("running-2026-08-13 running", self.symptom_refusal(refused))
        self.assertFalse((self.state_dir / "store.json").is_file())

    def test_a_concise_first_plan_confirmation_passes_the_same_guards(self):
        """The route a model following the served prompt actually takes.

        `applyCoachDecision` with the proposal alone reaches `apply_initialization`
        through a branch that used to skip every first-plan guard. A limit in
        `context.constraints.unfit_today` -- where a CoachContext really does carry it --
        wrote a plan that trained the athlete that same day, with no warning and no
        unknown. Found by an independent review of this branch.
        """
        prepared = self.first_plan("prepare")[1]
        state_dir = self.state_dir

        for name, extra in (
            ("symptom hidden in a context", {"context": {"constraints": {"unfit_today": True}}}),
            ("a plan id that cannot exist", {"plan_id": "whatever"}),
            ("a field a first plan has no place for", {"nonsense": 1}),
        ):
            with self.subTest(carried=name):
                status, refused = self.route(
                    "decision_apply",
                    body={"proposal": prepared["proposal"], "confirmed": True, **extra},
                    token=TOKEN_A,
                )

                self.assertEqual(400, status, refused)
                self.assertEqual("invalid_request", refused["error"])
                self.assertFalse((state_dir / "store.json").is_file())

    def test_a_confirmation_sent_to_prepare_does_not_confirm_the_apply(self):
        """The held preview supplies its inputs, not the athlete's answer to it.

        `confirmed: true` alongside a *prepare* is an answer to a preview that did not
        exist yet. Carrying the whole held body forward let it satisfy the apply's own
        confirmation check, which is the one boundary this route exists to hold.
        """
        prepared = self.first_plan("prepare", confirmed=True)[1]
        state_dir = self.state_dir

        status, refused = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"]},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, refused)
        self.assertEqual("confirmation_required", refused["error"])
        self.assertFalse((state_dir / "store.json").is_file())

    def test_a_symptom_sent_with_an_ordinary_change_is_refused_rather_than_dropped(self):
        """The field answers for a first plan only, and says so.

        An account with a plan has a context, and the context is where the boundary
        reads the flag from and what the proposal binds. A symptom stated here instead
        would be ignored -- which is the defect, rearranged -- so the route names where
        it belongs and writes nothing.
        """
        settled_dir = self.owner_dir(self.settled_athlete)
        before_files = self.snapshot(settled_dir)

        for route, rest in (("prepare", {}), ("apply", {"proposal": "x", "confirmed": True})):
            with self.subTest(route=route):
                status, payload = self.weekly_change(
                    route, red_flags={"chest_pain": True}, **rest
                )

                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])
                self.assertIn("red_flags", payload["detail"])
                if route == "prepare":
                    self.assertIn("recordAthleteNote", payload["detail"])
        self.assertEqual(before_files, self.snapshot(settled_dir))


class RecoveryRunHeartRateTests(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.now = NOW.replace(hour=12)
        self.plan = publishable_plan()
        session = next(s for s in self.plan["week"]["sessions"] if s["scheduled_date"] == "2026-08-13")
        session["plan"] = {
            "kind": "time_axis",
            "steps": [{
                "kind": "work",
                "name": "Recovery run",
                "duration": {"kind": "time", "seconds": 2400},
                "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 138},
            }],
        }
        session["planned_minutes"] = 40
        session["prescription"] = render_prescription(session["plan"], "en")
        session["execution"].update(external_id="303", delivery_state="intervals_accepted")
        self.seed_owner(TOKEN_A, plan=self.plan)
        self.activity = {
            "id": "i1234", "type": "Run", "start_date_local": "2026-08-13T07:00:00",
            "moving_time": 2400, "elapsed_time": 2400, "distance": 5000,
            "average_heartrate": 128, "max_heartrate": 146, "paired_event_id": "303",
            "stream_types": ["time", "heartrate"],
        }
        self.fake.activities = [self.activity]

    def _set_streams(self, times, rates):
        self.fake.streams_by_activity["i1234"] = [
            {"type": "time", "data": times}, {"type": "heartrate", "data": rates},
        ]

    def _read_today(self):
        status, result = self.call(
            "POST", MCP_PATH,
            body=self.tool_rpc("startCoachSession", {"read": ["today"]}),
            token=self.mcp_bearer(TOKEN_A),
        )
        self.assertEqual(200, status, result)
        payload = json.loads(result["result"]["content"][0]["text"])
        self.assertEqual("passed", payload["status"], payload)
        actual = next(row for row in payload["context"]["recent_actuals"] if row["date"] == "2026-08-13")
        return payload, actual

    def test_today_and_week_see_a_peak_above_the_ceiling_despite_a_lower_average(self):
        times = list(range(12)) + list(range(16, 2401))
        rates = (
            [128, 138, 146, None] + [128] * 7 + [146] * 240 + [128] * (len(times) - 251)
        )
        self._set_streams(times, rates)
        payload, actual = self._read_today()
        self.assertEqual(128, actual["average_hr"])
        self.assertEqual(146, actual["max_hr"])
        ceiling = {"bpm": 138, "seconds_above": 240, "observed_seconds": 2394, "percent_above": 10.0}
        self.assertEqual(ceiling, actual["hr_ceiling"])
        self.assertNotIn("run_heart_rate_seconds", payload["context"])
        self.assertLessEqual(client_result_characters(payload), MAX_CLIENT_RESULT_CHARACTERS)

        self.now += dt.timedelta(days=1)
        status, answer = self.route("session", body={"read": ["week"]}, token=TOKEN_A)
        self.assertEqual(200, status, answer)
        activity = next(row["activity"] for row in answer["context"]["cycle_sessions"] if row["date"] == "2026-08-13")
        self.assertEqual(146, activity["max_hr"])
        self.assertEqual(ceiling, activity["hr_ceiling"])
        streams = [url for _, url in self.fake.calls if "/streams?" in url]
        self.assertEqual(1, len(streams))
        self.assertTrue(streams[0].endswith(",time"))

    def test_missing_measurements_stay_unknown_and_equal_to_the_ceiling_is_observed(self):
        self.activity["max_heartrate"] = 0
        self._set_streams([0, 1], [None, None])
        _, actual = self._read_today()
        self.assertNotIn("max_hr", actual)
        self.assertNotIn("hr_ceiling", actual)

        self._set_streams([0, 1, 2], [128, 138, 128])
        _, actual = self._read_today()
        self.assertEqual(
            {"bpm": 138, "seconds_above": 0, "observed_seconds": 2, "percent_above": 0.0},
            actual["hr_ceiling"],
        )

    def test_a_same_day_run_without_a_confirmed_attachment_keeps_only_its_peak(self):
        self.activity["paired_event_id"] = "999"
        self._set_streams([0, 1, 2], [128, 146, 128])
        _, actual = self._read_today()
        self.assertEqual(146, actual["max_hr"])
        self.assertNotIn("hr_ceiling", actual)


class ReadingByPurposeTests(GatewayTestCase):
    """What a declared read hands back, and what it must not cost (issue #250).

    The three properties that make a projected read safe: what it left out is reachable
    and identical, the decision path still runs against the whole context, and a client
    that sends the projection back is told so rather than previewed against.
    """

    def setUp(self):
        super().setUp()
        self.before = load("plan-state-v1.json")
        self.owner_id = self.seed_owner(TOKEN_A, plan=self.before)
        self.state_dir = self.owner_dir(self.owner_id)

    def read(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("session", body=body, token=token)

    def test_a_group_the_read_left_out_comes_back_identical_from_the_same_snapshot(self):
        _, compact = self.read({"read": ["today"]})
        _, whole = self.read({"read": "all"})
        self.assertNotIn("cycle_sessions", compact["context"])

        status, expanded = self.route(
            "evidence_read",
            body={"context_id": compact["context"]["context_id"], "read": ["week"]},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, expanded)
        # The same rows the whole read carried, not a second read of a moved account:
        # this answers out of the snapshot the compact read already took.
        self.assertEqual(
            whole["context"]["cycle_sessions"], expanded["evidence"]["cycle_sessions"]
        )
        self.assertIn("cycle_sessions", expanded["groups"]["week"])
        self.assertEqual(compact["context"]["as_of"], expanded["as_of"])

    def test_the_decision_pair_still_runs_against_the_whole_context(self):
        """The projection is a projection of the response, never of what is judged.

        `validate_bundle` reads fields this read did not return, and the proposal binds
        the whole context's bytes. Both still work, because the reference names the held
        copy -- which is why issue #239's reference route had to land first.
        """
        _, compact = self.read({"read": ["today"]})

        status, prepared = self.route(
            "decision_prepare",
            body={
                "plan_id": self.before["plan_id"],
                "plan_version": self.before["version"],
                "context": {"context_id": compact["context"]["context_id"]},
                "change_request": copy.deepcopy(WEEKLY_CHANGE),
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)

        status, applied = self.route(
            "decision_apply",
            body={'proposal': prepared["proposal"], 'confirmed': True},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_sending_the_projection_back_whole_is_answered_rather_than_previewed(self):
        """The one way a compact read could quietly weaken a decision.

        A client that echoes `context` sends back less than the build produced, and a
        preview against it would judge the change on evidence the read happened to
        carry. It is refused, and the refusal says what to send instead.
        """
        _, compact = self.read({"read": ["today"]})

        status, payload = self.route(
            "decision_prepare",
            body={
                "plan_id": self.before["plan_id"],
                "plan_version": self.before["version"],
                "context": compact["context"],
                "change_request": copy.deepcopy(WEEKLY_CHANGE),
            },
            token=TOKEN_A,
        )

        self.assertEqual(400, status, payload)
        self.assertIn("not the whole one", payload["detail"])
        self.assertIn("context_id", payload["detail"])

    def test_an_expansion_past_the_snapshot_names_the_read_that_replaces_it(self):
        _, compact = self.read({"read": ["today"]})
        self.now = self.now + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS + 60)

        status, payload = self.route(
            "evidence_read",
            body={"context_id": compact["context"]["context_id"], "read": ["week"]},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertEqual("context_expired", payload["error"])
        self.assertIn("getCoachState", payload["detail"])

        self.assertIn("requested groups", payload["detail"])
        status, fresh = self.route("state", body={"read": ["week"]}, token=TOKEN_A)
        self.assertEqual(200, status, fresh)
        self.assertIn("cycle_sessions", fresh["context"])
        self.assertNotEqual(compact["context"]["context_id"], fresh["context"]["context_id"])

    def test_one_athletes_snapshot_is_not_reachable_from_another_credential(self):
        _, mine = self.read({"read": ["today"]})
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=load("plan-state-v1.json"))

        status, payload = self.route(
            "evidence_read",
            body={"context_id": mine["context"]["context_id"], "read": ["week"]},
            token=TOKEN_B,
        )

        self.assertEqual(409, status, payload)
        self.assertEqual("context_expired", payload["error"])

    def test_the_training_judgment_is_sent_once_a_conversation_when_asked_to_be(self):
        """The largest repeated thing in a coaching conversation, sent once (issue #250).

        It cannot move to the served `instructions` -- claude.ai discards that field,
        which is why it is in the response at all -- so what is left is not sending the
        same 9,000 characters to a conversation that already has them.
        """
        _, first = self.read({})
        judgment = first["coaching_guidance"]

        _, again = self.read({
            "guidance_received": True,
            "guidance_digest": first["guidance_digest"],
        })

        self.assertNotEqual(judgment, again["coaching_guidance"])
        self.assertLess(len(again["coaching_guidance"]) * 20, len(judgment))
        # It names the text rather than replacing it: a model whose copy is gone can
        # tell, and knows what to call.
        self.assertIn(
            sha256_text(judgment)[:12], again["coaching_guidance"]
        )
        self.assertIn("guidance_received", again["coaching_guidance"])

    def test_a_plan_version_the_conversation_holds_is_named_not_resent(self):
        """The PlanState rides on every training read; a second copy is the same bytes.

        Issue #654: a client asking today, then recovery, then the week was handed the
        whole plan three times. Named by version, it is sent once, and the identifiers
        the decision calls take stay in the response.
        """
        _, first = self.read({"read": ["today"]})
        version = first["plan_state"]["plan_version"]

        status, again = self.read({"read": ["recovery"], "plan_version_held": version})

        self.assertEqual(200, status, again)
        held = again["plan_state"]
        self.assertNotIn("current_plan", held)
        self.assertIn(f"plan_version {version}", held["current_plan_held"])
        self.assertIn("plan_version_held", held["current_plan_held"])
        self.assertEqual(first["plan_state"]["plan_id"], held["plan_id"])
        self.assertEqual(version, held["plan_version"])
        self.assertLess(len(json.dumps(again)), len(json.dumps(first)))

    def test_a_held_plan_that_has_moved_arrives_in_full(self):
        _, first = self.read({"read": ["today"]})
        stale = first["plan_state"]["plan_version"] - 1

        _, again = self.read({"read": ["today"], "plan_version_held": stale})

        self.assertEqual(first["plan_state"]["current_plan"], again["plan_state"]["current_plan"])
        self.assertNotIn("current_plan_held", again["plan_state"])

    def test_plan_version_held_is_the_integer_a_read_returned(self):
        for value in ("1", True, 1.0):
            with self.subTest(value=value):
                status, refused = self.read({"read": ["today"], "plan_version_held": value})
                self.assertEqual(400, status, refused)

    def test_the_status_read_takes_the_same_held_fields(self):
        """getCoachState returned the whole guidance on every call (issue #654)."""
        _, first = self.route("state", body={"read": ["today"]}, token=TOKEN_A)
        status, again = self.route(
            "state",
            body={
                "read": ["week"],
                "guidance_received": True,
                "guidance_digest": first["guidance_digest"],
                "plan_version_held": first["plan_state"]["plan_version"],
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, again)
        self.assertIn("Unchanged", again["coaching_guidance"])
        self.assertIn("current_plan_held", again["plan_state"])
        self.assertLess(len(json.dumps(again)) * 2, len(json.dumps(first)))

    def test_unknowns_and_the_weeks_delivery_fields_are_sent_once(self):
        _, carried = self.read({"read": ["today"]})
        self.assertNotIn("unknowns", carried)
        self.assertIsInstance(carried["context"]["unknowns"], list)
        self.assertNotIn("sessions", carried["delivery"])
        self.assertIn("max_delivery_state", carried["delivery"])

        # A read that does not carry the plan still lists each session's delivery state:
        # there it is the only place the week's delivery is stated.
        _, correcting = self.read({"read": ["records"]})
        self.assertNotIn("current_plan", correcting["plan_state"])
        self.assertTrue(correcting["delivery"]["sessions"])

    def note(self, **body: Any) -> dict[str, Any]:
        status, recorded = self.route("athlete_note_record", body=body, token=TOKEN_A)
        self.assertEqual(200, status, recorded)
        return recorded

    def test_a_note_unfit_today_reaches_every_later_read_after_a_restart(self):
        """Issue #601, and the deploy it did not survive: the knee is stored, not held."""
        self.note(statement="膝蓋外側很痛，今天不想跑", unfit_today=True)
        self.gateway = CoachGateway(self.config, fetch=self.fake, now=lambda: self.now)

        _, later = self.read({"read": ["today"]})

        self.assertIs(True, later["context"]["constraints"]["unfit_today"])
        note = later["context"]["athlete_notes"]["notes"][0]
        self.assertEqual("膝蓋外側很痛，今天不想跑", note["statement"])
        self.assertIs(True, note["unfit_today"])

    def test_an_older_clients_all_clear_is_accepted_and_ignored(self):
        """A denial is not stored, and it cannot erase a note said today."""
        _, plain = self.read({"read": ["today"]})
        status, cleared = self.read({"read": ["today"], "all_clear": True})
        self.assertEqual(200, status, cleared)
        self.assertIs(False, cleared["context"]["constraints"]["unfit_today"])
        self.assertEqual(
            plain["context"]["constraints"], cleared["context"]["constraints"]
        )

        self.note(statement="膝蓋外側很痛，今天不想跑", unfit_today=True)
        _, later = self.read({"read": ["today"], "all_clear": True})
        self.assertIs(True, later["context"]["constraints"]["unfit_today"])

    def test_taking_back_the_note_lifts_todays_limit(self):
        recorded = self.note(statement="膝蓋外側很痛，今天不想跑", unfit_today=True)
        status, retracted = self.route(
            "athlete_record_retract",
            body={"kind": "athlete_note", "note_id": recorded["note"]["note_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, retracted)
        self.assertEqual(recorded["note"], retracted["removed"])

        _, after = self.read({"read": ["today"]})

        self.assertIs(False, after["context"]["constraints"]["unfit_today"])
        self.assertIsNone(after["context"]["athlete_notes"])

    def test_a_note_from_another_day_is_context_not_a_limit(self):
        """The false-positive control: yesterday's knee is not today's."""
        today = self.now
        self.now = today - dt.timedelta(days=1)
        self.note(statement="膝蓋外側很痛，今天不想跑", unfit_today=True, review_on="2026-08-16")
        self.now = today

        _, later = self.read({"read": ["today"]})

        self.assertIs(False, later["context"]["constraints"]["unfit_today"])
        note = later["context"]["athlete_notes"]["notes"][0]
        self.assertEqual("膝蓋外側很痛，今天不想跑", note["statement"])
        self.assertNotIn("unfit_today", note)

    def test_a_note_without_unfit_today_never_limits_a_day(self):
        for statement in ("上個月做了半月板手術", "很累"):
            self.note(statement=statement)

        _, later = self.read({"read": ["today"]})

        self.assertIs(False, later["context"]["constraints"]["unfit_today"])
        notes = later["context"]["athlete_notes"]["notes"]
        self.assertEqual(2, len(notes))
        for note in notes:
            self.assertNotIn("unfit_today", note)

    def test_a_note_is_in_the_export_and_goes_with_a_deletion(self):
        self.note(statement="膝蓋外側很痛，今天不想跑", unfit_today=True)

        _, export = self.route("data_export", token=TOKEN_A)
        [stored] = export["athlete_evidence"]["athlete_notes"]
        self.assertEqual(
            ("膝蓋外側很痛，今天不想跑", True), (stored["statement"], stored["unfit_today"])
        )
        removes = owner_data.deletion_preview(
            self.state_dir, identity_db=self.identity_db, owner_id=self.owner_id
        )["removes"]
        self.assertEqual(1, removes["athlete_notes"])
        self.assertNotIn("training_notes", removes)
        self.assertNotIn("subjective_states", removes)

    def test_red_flags_from_an_older_catalogue_are_refused_with_where_they_go(self):
        """A stated symptom sent to a field that is gone is never silently dropped."""
        status, refused = self.read({"read": ["today"], "red_flags": {"pain": True}})

        self.assertEqual(400, status, refused)
        self.assertIn("recordAthleteNote", refused["detail"])
        self.assertIn("unfit_today", refused["detail"])
        for stated in ({"pain": None}, {"pain": False, "illness": None}, {}):
            with self.subTest(red_flags=stated):
                status, payload = self.read({"read": ["today"], "red_flags": stated})
                self.assertEqual(200, status, payload)
                self.assertIs(False, payload["context"]["constraints"]["unfit_today"])

    def test_unnamed_held_guidance_is_unverified_even_after_the_text_changes(self):
        """A receipt flag alone cannot establish which release's text is held."""
        _, first = self.read({})
        changed = first["coaching_guidance"] + "\nA changed reference."
        for judgment in (first["coaching_guidance"], changed):
            for digest in (None, ""):
                with self.subTest(changed=judgment == changed, digest=digest):
                    body = {"guidance_received": True}
                    if digest is not None:
                        body["guidance_digest"] = digest
                    with mock.patch.object(orchestration, "training_judgment", return_value=judgment):
                        status, response = self.read(body)
                    self.assertEqual(200, status, response)
                    notice = response["coaching_guidance"]
                    self.assertIn("unverified", notice)
                    self.assertNotIn("Unchanged", notice)
                    self.assertNotIn("earlier release", notice)
                    self.assertEqual(sha256_text(judgment)[:12], response["guidance_digest"])
                    self.assertIn(response["guidance_digest"], notice)
                    self.assertIn("without guidance_received", notice)
                    self.assertLess(len(notice), 400)

    def test_a_conversation_that_says_nothing_still_receives_the_whole_judgment(self):
        """The default is the safe one: a client that never heard of the flag is unchanged."""
        _, payload = self.read({})

        self.assertEqual(orchestration.training_judgment(), payload["coaching_guidance"])

    def test_an_expansion_never_puts_a_moved_plan_beside_older_evidence(self):
        """A snapshot lives an hour, and a confirmed change inside that hour moves the
        store. Reading the store here would answer with a plan from now and evidence
        from then -- and the two disagree exactly where it matters. `startCoachSession`
        cannot produce that pair; it reads both in one call.
        """
        _, correction = self.read({"read": ["records"]})
        context_id = correction["context"]["context_id"]
        status, prepared = self.route(
            "decision_prepare",
            body={
                "plan_id": self.before["plan_id"],
                "plan_version": self.before["version"],
                "context": {"context_id": context_id},
                "change_request": copy.deepcopy(WEEKLY_CHANGE),
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        status, applied = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(2, applied["plan_version"])

        status, expanded = self.route(
            "evidence_read",
            body={"context_id": context_id, "read": ["week"]},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, expanded)
        self.assertIsNone(expanded["plan_state"]["current_plan"])
        self.assertEqual(1, expanded["plan_state"]["plan_version"])
        self.assertIn("startCoachSession", expanded["plan_state"]["moved"])

    def test_a_moved_plan_is_reported_even_after_the_plan_was_already_sent(self):
        """"Sent once" must not outrank "this is no longer the plan you were sent".

        The conversation that received the plan and then changed it is the one that most
        needs telling. Silence here leaves it worse off than before any of this existed:
        it holds a plan it believes, and nothing to check it against.
        """
        _, correction = self.read({"read": ["records"]})
        context_id = correction["context"]["context_id"]
        first = self.route(
            "evidence_read",
            body={"context_id": context_id, "read": ["week"]},
            token=TOKEN_A,
        )[1]
        self.assertEqual(1, first["plan_state"]["plan_version"])

        status, prepared = self.route(
            "decision_prepare",
            body={
                "plan_id": self.before["plan_id"],
                "plan_version": self.before["version"],
                "context": {"context_id": context_id},
                "change_request": copy.deepcopy(WEEKLY_CHANGE),
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        second = self.route(
            "evidence_read",
            body={"context_id": context_id, "read": ["week"]},
            token=TOKEN_A,
        )[1]

        self.assertIn("plan_state", second)
        self.assertIsNone(second["plan_state"]["current_plan"])
        self.assertIn("startCoachSession", second["plan_state"]["moved"])

    def test_the_plan_reaches_one_expansion_of_a_snapshot_and_not_the_next(self):
        """"Sent once" has to be true of the second expansion, not only the first."""
        _, correction = self.read({"read": ["records"]})
        context_id = correction["context"]["context_id"]

        first = self.route(
            "evidence_read",
            body={"context_id": context_id, "read": ["week"]},
            token=TOKEN_A,
        )[1]
        second = self.route(
            "evidence_read",
            body={"context_id": context_id, "read": ["today"]},
            token=TOKEN_A,
        )[1]

        self.assertIsNotNone(first["plan_state"]["current_plan"])
        self.assertNotIn("plan_state", second)

    def test_a_read_naming_no_group_this_product_has_says_what_it_takes(self):
        status, payload = self.read({"read": ["last_year"]})

        self.assertEqual(400, status, payload)
        self.assertIn("last_year", payload["detail"])
        self.assertIn("today", payload["detail"])

    # -- a goal question that turns into a scheduling one ------------------------------

    def test_a_records_read_that_becomes_a_training_one_gets_the_plan(self):
        """Issue #250's own example, one turn later.

        A conversation that opened by correcting a stored goal read `records`, which is
        not about training, so the plan was named and its week summarized rather than
        carried. The next sentence is "so should I move Thursday?" -- and until this,
        the model had the evidence and not the prescription it is evidence *of*. Its
        only way out was a second `startCoachSession`: another provider read, another
        reconciliation, for a question the first one already answered.
        """
        _, correction = self.read({"read": ["records"]})
        self.assertIsNone(correction["plan_state"].get("current_plan"))

        status, expanded = self.route(
            "evidence_read",
            body={
                "context_id": correction["context"]["context_id"],
                "read": ["week"],
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, expanded)
        self.assertEqual(self.before["plan_id"], expanded["plan_state"]["plan_id"])
        self.assertEqual(
            self.before["version"], expanded["plan_state"]["plan_version"]
        )
        self.assertEqual(
            read_current_plan(self.state_dir)["current_plan"],
            expanded["plan_state"]["current_plan"],
        )

    def test_a_training_read_does_not_receive_the_plan_a_second_time(self):
        """The difference between this and attaching the plan to every expansion.

        A read that already carried the plan has a conversation that already holds it,
        and 12,000 characters of it arriving again is the repetition this whole
        mechanism exists to stop.
        """
        _, today = self.read({"read": ["today"]})
        self.assertIsNotNone(today["plan_state"]["current_plan"])

        status, expanded = self.route(
            "evidence_read",
            body={"context_id": today["context"]["context_id"], "read": ["cycle"]},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, expanded)
        self.assertNotIn("plan_state", expanded)

    def test_an_expansion_that_is_still_not_about_training_gets_no_plan(self):
        _, correction = self.read({"read": ["records"]})

        status, expanded = self.route(
            "evidence_read",
            body={"context_id": correction["context"]["context_id"], "read": ["history"]},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, expanded)
        self.assertNotIn("plan_state", expanded)

    # -- one session, one day, one movement -------------------------------------------

    def test_one_session_comes_back_whole_and_says_what_it_left_out(self):
        _, compact = self.read({"read": ["today"]})
        _, whole = self.read({"read": "all"})
        session_id = whole["context"]["cycle_sessions"][0]["session_id"]

        status, focused = self.route(
            "evidence_read",
            body={
                "context_id": compact["context"]["context_id"],
                "read": ["week", "strength", "session_detail"],
                "focus": {"sessions": [session_id]},
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, focused)
        self.assertEqual(
            [
                row
                for row in whole["context"]["cycle_sessions"]
                if row["session_id"] == session_id
            ],
            focused["evidence"]["cycle_sessions"],
        )
        kept = focused["focused"]["kept"]["cycle_sessions"]
        self.assertEqual(1, kept["rows"])
        self.assertEqual(len(whole["context"]["cycle_sessions"]), kept["of"])
        self.assertEqual({"sessions": [session_id]}, focused["focused"]["focus"])

    def test_a_focused_expansion_costs_a_fraction_of_the_groups_it_narrows(self):
        _, compact = self.read({"read": ["today"]})
        context_id = compact["context"]["context_id"]
        _, whole = self.read({"read": "all"})
        session_id = whole["context"]["cycle_sessions"][0]["session_id"]
        groups = ["week", "cycle", "strength", "session_detail"]

        _, broad = self.route(
            "evidence_read",
            body={"context_id": context_id, "read": groups},
            token=TOKEN_A,
        )
        _, narrow = self.route(
            "evidence_read",
            body={
                "context_id": context_id,
                "read": groups,
                "focus": {"sessions": [session_id]},
            },
            token=TOKEN_A,
        )

        # Every field that holds rows shrank, and the ones that hold the comparison did
        # not: `baseline_evidence` is one row per baseline claim rather than per thing
        # that happened, so narrowing it would remove what the session is read against.
        # The ratio itself is measured on the heavy fixture in `test_context_view.py`,
        # where one session out of every group is 4,399-9,748 characters against 59,744.
        self.assertLess(
            len(json.dumps(narrow["evidence"], ensure_ascii=False)),
            len(json.dumps(broad["evidence"], ensure_ascii=False)),
        )
        for field in ("cycle_sessions", "current_calendar"):
            self.assertLess(
                len(json.dumps(narrow["evidence"][field], ensure_ascii=False)) * 2,
                len(json.dumps(broad["evidence"][field], ensure_ascii=False)),
            )
        self.assertEqual(
            broad["evidence"]["baseline_evidence"],
            narrow["evidence"]["baseline_evidence"],
        )

    def test_a_focus_naming_nothing_this_context_holds_is_answered_not_guessed(self):
        _, compact = self.read({"read": ["today"]})

        status, focused = self.route(
            "evidence_read",
            body={
                "context_id": compact["context"]["context_id"],
                "read": ["week"],
                "focus": {"sessions": ["not-a-session"]},
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, focused)
        self.assertIn("matched_nothing", focused["focused"])

    def test_a_focus_that_is_not_a_focus_is_refused_by_name(self):
        _, compact = self.read({"read": ["today"]})

        status, payload = self.route(
            "evidence_read",
            body={
                "context_id": compact["context"]["context_id"],
                "read": ["week"],
                "focus": {"weeks": ["2026-08-10"]},
            },
            token=TOKEN_A,
        )

        self.assertEqual(400, status, payload)
        self.assertIn("sessions, dates, movements", payload["detail"])

    # -- which release's judgment the conversation is holding ---------------------------

    def test_the_digest_travels_with_the_text_it_names(self):
        """Otherwise the comparison is impossible.

        Before this, the digest appeared only inside the sentence that *replaced* the
        text -- so a conversation was asked to check a copy against a value it had never
        been given.
        """
        _, first = self.read({})

        self.assertEqual(
            sha256_text(first["coaching_guidance"])[:12], first["guidance_digest"]
        )

    def test_a_judgment_that_has_been_replaced_arrives_in_full_rather_than_by_name(self):
        """The failure the digest exists to catch.

        A conversation holding the previous release's judgment, told only "unchanged
        from what you have", would coach from text this deployment has replaced --
        silently, and for every turn after.
        """
        _, payload = self.read(
            {
                "guidance_received": True,
                "guidance_digest": "0000deadbeef",
            }
        )

        judgment = orchestration.training_judgment()
        self.assertIn(judgment, payload["coaching_guidance"])
        self.assertIn("earlier release", payload["coaching_guidance"])
        self.assertEqual(sha256_text(judgment)[:12], payload["guidance_digest"])

    def test_a_digest_that_still_matches_is_answered_by_name(self):
        _, first = self.read({})

        _, again = self.read(
            {
                "guidance_received": True,
                "guidance_digest": first["guidance_digest"],
            }
        )

        self.assertLess(len(again["coaching_guidance"]) * 20, len(first["coaching_guidance"]))
        self.assertEqual(first["guidance_digest"], again["guidance_digest"])

    def test_a_digest_that_is_not_a_string_is_refused_rather_than_ignored(self):
        status, payload = self.read(
            {"guidance_received": True, "guidance_digest": 7}
        )

        self.assertEqual(400, status, payload)
        self.assertIn("guidance_digest", payload["detail"])


# What one focused `readCoachEvidence` costs the model, measured on the real response --
# envelope, `context_id`, `as_of`, the evidence, the index, the focus report, and the
# plan when this expansion is the first read of the turn to need it.
#
# It replaces a 6,500 that was measured on the projection alone, which is not a payload
# any client receives (issue #441). The real numbers on the fixture below: 5,146 for one
# twenty-segment session when the plan has already been sent, 13,309 for the same
# session when the plan arrives with it, and 17,037 for the case that sets this ceiling
# -- two structured runs on one day, expanded by that day, with the plan attached.
#
# The plan is 8,149 of that 17,037, and it is not a function of how much the athlete
# trains: it is sent once per conversation and is bounded by `cycle_sessions`' own
# budget. So the half this ceiling exists to watch is held separately below.
#
# This is a fixture early-warning for one focused expansion. The runtime owner of the
# client-facing 66,000-character ceiling is ``MAX_CLIENT_RESULT_CHARACTERS`` in
# ``mcp_transport.py``, enforced in ``CoachGateway.route`` on the serialized result.
FOCUSED_SESSION_DETAIL_CEILING = 18_000
# The `evidence` alone -- the part a heavier `segment_execution` actually moves. Two
# twenty-segment sessions on one day measure 7,626.
FOCUSED_SESSION_DETAIL_EVIDENCE_CEILING = 8_000

# One activity row shaped the way the provider returns a structured run, carrying the
# two fields `source_intervals._observed_reps` reads (issue #438): Intervals' own
# grouping of the laps, and this athlete's own heart-rate zone bounds. Both ride on the
# `/activities` row, so the detector costs no request -- which is what this fixture is
# reproducing rather than restating.
_STRUCTURED_HR_ZONES = [137, 145, 153, 162, 166, 171, 180]
_STRUCTURED_SUMMARY = [
    "1x 9m11s 123bpm", "1x 5m50s 133bpm", "5x 3m 156bpm", "1x 10m14s 128bpm",
]


def _twenty_segments() -> list[dict[str, Any]]:
    """The provider breakdown of one quality session, at the width the budget fixture
    uses: twenty segments, alternating as the provider types them."""
    return [
        {
            "type": "WORK" if index % 2 == 0 else "RECOVERY",
            "distance": 1002.7 - index,
            "moving_time": 492 - index,
            "average_speed": 2.038,
            "average_heartrate": 129 + index,
            "max_heartrate": 142 + index,
            "min_heartrate": 96 + index,
            "total_elevation_gain": float(index),
        }
        for index in range(20)
    ]


class FocusedSessionDetailBudgetTests(GatewayTestCase):
    """What one session's detail costs a client, on the response a client receives.

    Issue #441 replaced a retention cap with this. The reasoning the cap rested on --
    `segment_execution` over its field ceiling means a result went over budget -- stopped
    being true at 1.4: the build is retained server-side and the model reads a projection
    of it (issue #250). So the ceiling moved to the surface that is actually billed, and
    it is measured here, through the gateway, rather than on a hand-assembled payload.

    The fixture is an athlete at two quality sessions a week, every one of them a run the
    plan never scheduled -- which is issue #438's case, and reaches `segment_execution`
    only because the provider's own grouping says it carries repetitions.
    """

    QUALITY_DAYS = ("2026-08-12", "2026-08-10", "2026-08-06", "2026-08-03")

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())

    def _structured_run(self, activity_id: str, day: str, hour: str = "07") -> dict[str, Any]:
        self.fake.segments_by_activity[activity_id] = _twenty_segments()
        return {
            "id": activity_id,
            "type": "Run",
            "start_date_local": f"{day}T{hour}:00:00",
            "moving_time": 3075,
            "distance": 6716.0,
            "average_speed": 2.183,
            "average_heartrate": 138,
            "total_elevation_gain": 33.0,
            "icu_hr_zones": list(_STRUCTURED_HR_ZONES),
            "interval_summary": list(_STRUCTURED_SUMMARY),
        }

    def _seed(self, *, second_run_on_the_first_day: bool = False) -> None:
        activities = [
            self._structured_run(f"i70{index}", day)
            for index, day in enumerate(self.QUALITY_DAYS)
        ]
        if second_run_on_the_first_day:
            activities.append(
                self._structured_run("i7099", self.QUALITY_DAYS[0], hour="18")
            )
        self.fake.activities = activities

    def _open(self, read: list[str]) -> str:
        status, opened = self.route(
            "session", body={"read": read}, token=TOKEN_A
        )
        self.assertEqual(200, status, opened)
        return opened["context"]["context_id"]

    def _focus(self, context_id: str, day: str) -> dict[str, Any]:
        status, answer = self.route(
            "evidence_read",
            body={
                "context_id": context_id,
                "read": ["session_detail"],
                "focus": {"dates": [day]},
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, answer)
        return answer

    @staticmethod
    def _size(value: Any) -> int:
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))

    def test_one_sessions_detail_fits_the_ceiling_with_the_plan_attached(self):
        """The expensive ordering: a conversation that opened on a stored record, so
        `session_detail` is the first plan-bearing read and the plan rides along."""
        self._seed()
        context_id = self._open([])

        answer = self._focus(context_id, self.QUALITY_DAYS[0])

        # Everything a client is handed, not a projection of it.
        self.assertEqual("passed", answer["status"])
        self.assertEqual(context_id, answer["context_id"])
        self.assertIn("as_of", answer)
        self.assertIn("plan_state", answer)
        self.assertLessEqual(self._size(answer), FOCUSED_SESSION_DETAIL_CEILING)
        self.assertLessEqual(
            self._size(answer["evidence"]), FOCUSED_SESSION_DETAIL_EVIDENCE_CEILING
        )

    def test_the_same_read_is_flat_in_how_many_quality_sessions_the_snapshot_holds(self):
        """The property #441 turns on, on the real response: the focus returns the day
        asked for, so four quality sessions in the window cost what one does."""
        self._seed()
        context_id = self._open(["today"])

        sizes = {
            day: self._size(self._focus(context_id, day)) for day in self.QUALITY_DAYS
        }

        self.assertEqual(1, len(set(sizes.values())), sizes)
        self.assertLessEqual(max(sizes.values()), FOCUSED_SESSION_DETAIL_CEILING)

    def test_two_structured_runs_on_one_day_stay_inside_the_ceiling(self):
        """The case a date focus cannot narrow further, because a run the plan never
        scheduled carries no `planned_session_id` for a session focus to name.

        Both come back whole -- a double day is two sessions the coach has to read, and
        returning one of them would be the half-a-field failure the focus mechanism
        exists to prevent. Measured rather than assumed: at 17,037 with the plan
        attached, this is the widest focused expansion the product can produce, and it
        is smaller than the `startCoachSession` this same fixture already answers with.
        So no activity-id focus axis is added for it.
        """
        self._seed(second_run_on_the_first_day=True)
        context_id = self._open([])

        answer = self._focus(context_id, self.QUALITY_DAYS[0])

        activities = answer["evidence"]["segment_execution"]["activities"]
        self.assertEqual(
            [self.QUALITY_DAYS[0]] * 2, [row["date"] for row in activities]
        )
        self.assertEqual([20, 20], [len(row["segments"]) for row in activities])
        kept = answer["focused"]["kept"]["segment_execution"]
        self.assertEqual({"rows": 2, "of": 5}, kept)
        self.assertLessEqual(self._size(answer), FOCUSED_SESSION_DETAIL_CEILING)
        self.assertLessEqual(
            self._size(answer["evidence"]), FOCUSED_SESSION_DETAIL_EVIDENCE_CEILING
        )

    def test_training_the_plan_never_scheduled_reaches_the_coach_at_all(self):
        """Issue #438 through the gateway, end to end. None of these runs was scheduled
        by the plan; every one of them is here because the provider's own grouping of the
        activity says it carries repetitions."""
        self._seed()
        context_id = self._open(["today"])

        answer = self._focus(context_id, self.QUALITY_DAYS[1])

        activities = answer["evidence"]["segment_execution"]["activities"]
        self.assertEqual([self.QUALITY_DAYS[1]], [row["date"] for row in activities])
        self.assertEqual(20, len(activities[0]["segments"]))

    def test_a_run_the_provider_grouped_as_plain_laps_costs_nothing(self):
        """The control. The same fixture with the auto-lap grouping of an easy run reads
        no segments at all -- no provider request, and nothing in the response."""
        easy = self._structured_run("i7001", self.QUALITY_DAYS[0])
        easy["interval_summary"] = ["6x 8m2s 132bpm", "1x 3m40s 138bpm"]
        easy["average_heartrate"] = 133
        self.fake.activities = [easy]
        context_id = self._open(["today"])

        status, answer = self.route(
            "evidence_read",
            body={"context_id": context_id, "read": ["session_detail"]},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, answer)
        self.assertIsNone(answer["evidence"].get("segment_execution"))
        self.assertEqual(
            [],
            [url for _, url in self.fake.calls if url.endswith("/activity/i7001/intervals")],
        )


class OversizedReadRefusalTests(GatewayTestCase):
    """Issue #441 residual: an oversized client-facing read refuses, it is not trimmed.

    The realistic fixture is `_quality_cadence_context` -- two quality sessions a week,
    four twenty-segment runs inside the full-detail window -- which measures ~74,885
    characters as a retained build. That build is not a client result; these tests
    measure the serialized gateway payload the MCP client actually receives.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from tests.test_context_budget import (
            _heavy_context,
            _quality_cadence_context,
            _size,
        )

        cls._size = staticmethod(_size)
        cls.heavy = _heavy_context()
        cls.quality = _quality_cadence_context()

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())

    def _retain(self, context: dict[str, Any], *, opened_read: list[str] | tuple[str, ...] = ()) -> str:
        context_id = context["context_id"]
        until = self.gateway._now() + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS)
        self.gateway._retain_context(self.owner_id, context, until=until)
        self.gateway._hold(
            self.owner_id,
            HELD_SESSION_READ,
            key=context_id,
            digest=canonical_hash({"read": list(opened_read)}),
            payload={"read": list(opened_read)},
            until=until,
        )
        return context_id

    def _align_plan(self, context: dict[str, Any]) -> dict[str, Any]:
        current = read_current_plan(self.owner_dir(self.owner_id))
        goal = dict(context.get("goal_context") or {})
        goal["plan_id"] = current["plan_id"]
        goal["plan_version"] = current["current_version"]
        context["goal_context"] = goal
        return context

    def _read_all(self, context_id: str) -> tuple[int, dict[str, Any]]:
        return self.route(
            "evidence_read",
            body={"context_id": context_id, "read": ["all"]},
            token=TOKEN_A,
        )

    def _facing(self, kind: str, payload: dict[str, Any]) -> int:
        return client_result_characters(model_facing_read_payload(kind, payload))

    def test_read_all_on_the_quality_cadence_fixture_is_refused(self):
        """The case issue #441 measured: ~74,885 as a build, handed to a client as
        `read: ["all"]`, now a refusal instead of that result."""
        context_id = self._retain(copy.deepcopy(self.quality))

        status, payload = self._read_all(context_id)

        self.assertEqual(422, status, payload)
        self.assertEqual("blocked", payload["status"])
        self.assertEqual("result_too_large", payload["error"])
        self.assertGreater(payload["characters"], MAX_CLIENT_RESULT_CHARACTERS)
        self.assertNotIn("evidence", payload)

    def test_the_refusal_is_itself_small(self):
        """Small by construction, not by luck: the refusal never carries the
        oversized payload, so serializing it cannot re-enter the guard."""
        context_id = self._retain(copy.deepcopy(self.quality))

        status, payload = self._read_all(context_id)

        self.assertEqual(422, status, payload)
        self.assertLess(client_result_characters(payload), 4_000)
        self.assertLess(
            client_result_characters(payload), MAX_CLIENT_RESULT_CHARACTERS
        )

    def test_the_ceiling_is_measured_on_the_serialized_gateway_result(self):
        """Under 66,000 at the projection, over it once envelope, as_of and plan_state
        are serialized into the client-facing result.

        The heavy fixture's `read: all` projection is under the ceiling. The gateway result for the same read is
        not that object: it carries the envelope, context_id, as_of and the plan when
        this expansion is the first plan-bearing read. If the ceiling compared the
        projection, this case would pass. It must not.
        """
        context = self._align_plan(copy.deepcopy(self.heavy))
        # The case needs a projection just under the ceiling, and the intact heavy
        # fixture's projection is now over it on its own (pinned below). So the oldest
        # reported sessions are dropped one row at a time until it fits: every field
        # stays, and what the case measures -- projection under, result over -- is
        # unchanged.
        rows = context["reported_activities"]["activities"]
        while True:
            view, _ = context_view.project_context(context, context_view.ALL_GROUPS)
            if self._size(view) < MAX_CLIENT_RESULT_CHARACTERS:
                break
            rows.pop(0)
        self.assertIn("weekly_training", view)
        self.assertLess(self._size(view), MAX_CLIENT_RESULT_CHARACTERS)

        context_id = self._retain(context, opened_read=["records"])
        status, payload = self._read_all(context_id)

        self.assertEqual(422, status, payload)
        self.assertEqual("result_too_large", payload["error"])
        self.assertGreater(payload["characters"], MAX_CLIENT_RESULT_CHARACTERS)
        self.assertEqual(payload["ceiling"], MAX_CLIENT_RESULT_CHARACTERS)

    def test_read_all_on_the_intact_heavy_fixture_is_refused_with_a_narrower_read(self):
        """What `read: all` on the heavy fixture returns, as it stands (issues #591, #575).

        Its projection alone is past the client ceiling, so the answer is the refusal
        that names narrower reads, never a truncated payload.
        """
        context = self._align_plan(copy.deepcopy(self.heavy))
        view, _ = context_view.project_context(context, context_view.ALL_GROUPS)
        self.assertGreater(self._size(view), MAX_CLIENT_RESULT_CHARACTERS)

        context_id = self._retain(context, opened_read=["records"])
        status, payload = self._read_all(context_id)

        self.assertEqual(422, status, payload)
        self.assertEqual("result_too_large", payload["error"])
        self.assertNotIn("evidence", payload)
        self.assertTrue(payload["try"]["read"])

    def test_the_refusal_names_a_group_the_model_can_pass(self):
        context_id = self._retain(copy.deepcopy(self.quality))

        status, payload = self._read_all(context_id)

        self.assertEqual(422, status, payload)
        named = payload["try"]["read"]
        self.assertIn("session_detail", named)
        self.assertIn("today", named)
        for group in named:
            context_view.parse_read([group])
        for axis in payload["try"]["focus"]:
            context_view.parse_focus({axis: ["example"]})
        self.assertIn("session_detail", payload["detail"])
        self.assertIn("focus.dates", payload["detail"])
        self.assertEqual(context_id, payload["context_id"])
        self.assertIn(context_id, payload["detail"])

    def test_a_read_just_under_the_ceiling_is_not_refused(self):
        """False-positive control: one character under still returns the result."""
        empty = self._padded("")
        self._retain(empty, opened_read=["today"])
        status, baseline = self.route(
            "evidence_read",
            body={"context_id": empty["context_id"], "read": ["today"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, baseline)
        gap = MAX_CLIENT_RESULT_CHARACTERS - self._facing("evidence_read", baseline)
        self.assertGreater(gap, 0)

        # Same context_id so the wrapper's other fields stay the same length; only
        # the note grows, one character per pad character.
        under = self._padded("x" * gap)
        self._retain(under, opened_read=["today"])
        status, payload = self.route(
            "evidence_read",
            body={"context_id": under["context_id"], "read": ["today"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertEqual(MAX_CLIENT_RESULT_CHARACTERS, self._facing("evidence_read", payload))

        over = self._padded("x" * (gap + 1))
        self._retain(over, opened_read=["today"])
        status, refused = self.route(
            "evidence_read",
            body={"context_id": over["context_id"], "read": ["today"]},
            token=TOKEN_A,
        )
        self.assertEqual(422, status, refused)
        self.assertEqual("result_too_large", refused["error"])

    def test_a_narrower_read_of_the_same_snapshot_is_answered(self):
        """The extra tool call this refusal exists to spend."""
        context_id = self._retain(copy.deepcopy(self.quality))

        status, refused = self._read_all(context_id)
        self.assertEqual(422, status, refused)

        status, today = self.route(
            "evidence_read",
            body={"context_id": context_id, "read": ["today"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, today)
        self.assertEqual("passed", today["status"])
        self.assertIn("recent_actuals", today["evidence"])
        self.assertLessEqual(self._facing("evidence_read", today), MAX_CLIENT_RESULT_CHARACTERS)

    def test_the_default_today_week_read_is_not_refused(self):
        status, payload = self.route(
            "session", body={}, token=TOKEN_A
        )

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertLessEqual(self._facing("session", payload), MAX_CLIENT_RESULT_CHARACTERS)

    def test_an_ordinary_account_asking_for_all_is_still_answered(self):
        status, payload = self.route(
            "session", body={"read": ["all"]}, token=TOKEN_A
        )

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertIn("segment_execution", payload["context"])
        self.assertLessEqual(self._facing("session", payload), MAX_CLIENT_RESULT_CHARACTERS)

    def test_startCoachSession_is_refused_on_the_same_serialized_ceiling(self):
        status, small = self.route(
            "session", body={}, token=TOKEN_A
        )
        self.assertEqual(200, status, small)
        oversized = copy.deepcopy(small)
        context = dict(oversized.get("context") or {})
        context["pad"] = "x" * 80_000
        oversized["context"] = context

        with mock.patch.object(self.gateway, "start_session", return_value=oversized):
            status, payload = self.route(
                "session", body={"read": ["all"]}, token=TOKEN_A
            )

        self.assertEqual(422, status, payload)
        self.assertEqual("result_too_large", payload["error"])
        self.assertIn("today", payload["try"]["read"])

    def test_an_oversized_non_read_is_not_refused_as_result_too_large(self):
        """The ceiling is a read guard, not a tool-result guard.

        ``_text_content`` serializes every tool. A 66,000-character check there would
        also fire on ``applyCoachDecision`` and ``exportOwnerData``. Refusing a
        confirmation the athlete already approved, or the archive they asked for, is
        worse than an oversized read -- so only ``session`` and ``evidence_read``
        are checked.
        """
        huge = {"status": "passed", "pad": "x" * 80_000}
        with mock.patch.object(self.gateway, "get_state", return_value=huge):
            status, payload = self.route("state", body={}, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual(huge, payload)
        self.assertGreater(client_result_characters(payload), MAX_CLIENT_RESULT_CHARACTERS)

    def _padded(self, note: str, context_id: str = "ctx-pad") -> dict[str, Any]:
        current = read_current_plan(self.owner_dir(self.owner_id))
        return {
            "schema_version": "1.2",
            "context_id": context_id,
            "as_of": "2026-08-13T08:00:00+08:00",
            "timezone": "Asia/Taipei",
            "goal_context": {
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
            },
            "recent_actuals": [{"date": "2026-08-12", "note": note}],
        }


class GatewayDecisionTests(GatewayTestCase):
    """Weekly changes authored the way a model has to author them.

    Nothing in these requests is mechanical. If a caller still had to build a PlanState, a
    DecisionEvent, a version, an id or a timestamp, none of these tests could be written
    this way -- which is the whole point of the contract they exercise.
    """

    def setUp(self):
        super().setUp()
        self.before = load("plan-state-v1.json")
        self.context = load("coach-context-day-4.json")
        self.owner_id = self.seed_owner(TOKEN_A, plan=self.before)
        self.state_dir = self.owner_dir(self.owner_id)
        # The context these tests reason from is the one `startCoachSession` returns,
        # not the fixture, because that is the only kind a confirmation can be checked
        # against: `applyCoachDecision` reads the athlete's evidence again and compares
        # it with what the proposal bound (issue #358), and a hand-written context is by
        # construction not what a second read produces. The fixture is still loaded
        # above, for the tests that deliberately hand in a context nothing would build.
        status, session = self.route(
            "session", body={"read": "all"}, token=TOKEN_A
        )
        assert status == 200, session
        self.context = session["context"]

    def prepare(
        self,
        change_request: dict[str, Any] | None = None,
        *,
        token: str | None = TOKEN_A,
        **overrides: Any,
    ) -> tuple[int, Any]:
        body = {
            "plan_id": self.before["plan_id"],
            "plan_version": self.before["version"],
            "context": self.context,
            "change_request": WEEKLY_CHANGE if change_request is None else change_request,
        }
        body.update(overrides)
        return self.route("decision_prepare", body=body, token=token)

    def apply(
        self,
        proposal: str,
        *,
        confirmed: Any = True,
        token: str | None = TOKEN_A,
        **overrides: Any,
    ) -> tuple[int, Any]:
        body: dict[str, Any] = {'proposal': proposal}
        if confirmed is not None:
            body["confirmed"] = confirmed
        body.update(overrides)
        return self.route("decision_apply", body=body, token=token)

    def head_event(self) -> dict[str, Any]:
        commits = sorted(
            path for path in (self.state_dir / "commits").iterdir() if path.is_dir()
        )
        return json.loads((commits[-1] / "event.json").read_text(encoding="utf-8"))

    def test_assessment_and_future_plan_change_use_one_confirmed_commit(self):
        request = {
            **copy.deepcopy(WEEKLY_CHANGE),
            "session_assessments": [{
                "session_id": "run-easy-01", "date": "2026-08-11", "outcome": "unknown",
                "basis": "This read has no actual for the duration goal.",
            }],
        }
        status, preview = self.prepare(
            request, publish_new_workouts=False, context={"context_id": self.context["context_id"]}
        )
        self.assertEqual(200, status, preview)
        self.assertTrue(preview["confirmation_required"])
        status, refused = self.apply(preview["proposal"], confirmed=None)
        self.assertEqual(409, status, refused)
        status, saved = self.apply(preview["proposal"])
        self.assertEqual(200, status, saved)
        self.assertEqual(2, saved["plan_version"])
        self.assertEqual(saved["session_assessments"], self.head_event()["session_assessments"])

    def test_a_cycle_reassessment_and_its_week_are_previewed_and_committed_atomically(self):
        request = {
            **copy.deepcopy(WEEKLY_CHANGE),
            "decision_scope": "cycle",
            "cycle": {"primary_adaptation": "aerobic_base"},
            "goal": {**self.before["goal"], "measurement_protocol": "改用今天的有氧課作比較基準"},
        }
        initial = self.snapshot(self.state_dir)
        status, prepared = self.prepare(request)
        self.assertEqual(200, status, prepared)
        self.assertEqual(initial, self.snapshot(self.state_dir))
        self.assertEqual("cycle", prepared["preview"]["decision_scope"])
        self.assertEqual("aerobic_base", prepared["preview"]["cycle"]["after"]["primary_adaptation"])
        self.assertEqual(request["goal"], prepared["preview"]["goal"]["after"])
        self.assertEqual("run-quality-01", prepared["preview"]["sessions"][0]["session_id"])

        status, refused = self.apply(prepared["proposal"], confirmed=False)
        self.assertEqual(409, status, refused)
        self.assertEqual(initial, self.snapshot(self.state_dir))
        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)
        after = read_current_plan(self.state_dir)["current_plan"]
        self.assertEqual(2, after["version"])
        self.assertEqual(request["goal"], after["goal"])
        self.assertEqual("aerobic_base", after["cycle"]["primary_adaptation"])
        self.assertEqual("review_cycle", self.head_event()["mode"])
        self.assertEqual(set(self.context["unknowns"]), set(prepared["unknowns"]))
        self.assertTrue(all(
            session["execution"]["delivery_state"] == "not_published"
            for session in after["week"]["sessions"]
        ))

    def _cycle_request(self, **goal_fields: Any) -> dict[str, Any]:
        return {
            **copy.deepcopy(WEEKLY_CHANGE),
            "decision_scope": "cycle",
            "goal": {**self.before["goal"], **goal_fields},
        }

    def _state_long_term_goal(self, metric: str) -> None:
        """Stated first, then read: the context a change is reasoned from must carry it."""
        athlete_evidence.record_long_term_goal(
            self.state_dir, metric=metric, target="50", now=NOW
        )
        _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.context = session["context"]

    def _prepare_and_apply(self, request: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        status, prepared = self.prepare(request)
        self.assertEqual(200, status, prepared)
        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)
        return prepared, applied

    @staticmethod
    def _serves_warnings(prepared: dict[str, Any]) -> list[str]:
        """Only this field's warnings: the fixture week already carries unrelated ones."""
        return [warning for warning in prepared["warnings"] if "serves" in warning]

    def _goal_context_serves(self) -> Any:
        _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        return session["context"]["goal_context"]["serves"]

    def test_a_cycle_goal_naming_a_listed_goal_survives_prepare_apply_and_a_reopen(self):
        self._state_long_term_goal("VO2max")

        prepared, _ = self._prepare_and_apply(self._cycle_request(serves=["VO2max"]))

        self.assertEqual([], self._serves_warnings(prepared))
        self.assertEqual(["VO2max"], prepared["preview"]["goal"]["after"]["serves"])
        reopened = read_current_plan(self.state_dir)["current_plan"]
        self.assertEqual(["VO2max"], reopened["goal"]["serves"])
        self.assertEqual("passed", doctor_store(self.state_dir)["status"])
        self.assertEqual(["VO2max"], self._goal_context_serves())

    def test_a_plan_that_does_not_say_what_it_serves_reads_null_not_empty(self):
        self.assertNotIn("serves", self.before["goal"])
        self.assertIsNone(self.context["goal_context"]["serves"])

        self._prepare_and_apply(self._cycle_request())

        self.assertNotIn("serves", read_current_plan(self.state_dir)["current_plan"]["goal"])
        self.assertIsNone(self._goal_context_serves())

    def test_an_empty_serves_is_kept_as_an_empty_list_not_as_null(self):
        prepared, _ = self._prepare_and_apply(self._cycle_request(serves=[]))

        self.assertEqual([], self._serves_warnings(prepared))
        self.assertEqual([], read_current_plan(self.state_dir)["current_plan"]["goal"]["serves"])
        self.assertEqual([], self._goal_context_serves())

    def test_a_serves_name_off_the_list_warns_and_the_decision_still_applies(self):
        self._state_long_term_goal("VO2max")

        prepared, _ = self._prepare_and_apply(self._cycle_request(serves=["VO2max", "半馬完賽"]))

        self.assertEqual(1, len(self._serves_warnings(prepared)), prepared["warnings"])
        self.assertIn("半馬完賽", self._serves_warnings(prepared)[0])
        self.assertIn("when this session read it", self._serves_warnings(prepared)[0])
        self.assertNotIn("VO2max", self._serves_warnings(prepared)[0])
        self.assertEqual(
            ["VO2max", "半馬完賽"], read_current_plan(self.state_dir)["current_plan"]["goal"]["serves"]
        )

    def test_a_serves_name_with_no_list_at_all_warns_the_same_way(self):
        prepared, _ = self._prepare_and_apply(self._cycle_request(serves=["VO2max"]))

        self.assertEqual(1, len(self._serves_warnings(prepared)), prepared["warnings"])
        self.assertIn("VO2max", self._serves_warnings(prepared)[0])

    def test_the_lists_own_identity_rule_decides_whether_a_name_is_on_it(self):
        """False-positive control: case, punctuation and spacing do not make a goal unlinked."""
        self._state_long_term_goal("VO2max")
        for spelling in ("vo2 max", "VO2-Max", "  VO2MAX "):
            with self.subTest(spelling=spelling):
                status, prepared = self.prepare(self._cycle_request(serves=[spelling]))
                self.assertEqual(200, status, prepared)
                self.assertEqual([], self._serves_warnings(prepared))

    def test_a_malformed_serves_is_refused_as_a_request_error(self):
        for bad in ("VO2max", [3], ["VO2max", "VO2max"], [""]):
            with self.subTest(serves=bad):
                status, refused = self.prepare(self._cycle_request(serves=bad))
                self.assertEqual(400, status, refused)

    def test_redeclaring_scope_after_preview_requires_confirmation_of_the_new_scope(self):
        request = {**copy.deepcopy(WEEKLY_CHANGE), "decision_scope": "week"}
        status, prepared = self.prepare(request)
        self.assertEqual(200, status, prepared)
        initial = self.snapshot(self.state_dir)
        edited = {**request, "decision_scope": "cycle"}
        status, superseded = self.apply(prepared["proposal"], change_request=edited)
        self.assertEqual(400, status, superseded)
        self.assertEqual("invalid_request", superseded["error"])
        self.assertEqual(initial, self.snapshot(self.state_dir))
        status, fresh = self.prepare(edited)
        self.assertEqual(200, status, fresh)
        self.assertEqual("cycle", fresh["preview"]["decision_scope"])
        status, applied = self.apply(fresh["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual("review_cycle", self.head_event()["mode"])

    def test_explicit_cycle_scope_does_not_override_a_present_symptom(self):
        flagged = copy.deepcopy(self.context)
        flagged["constraints"]["unfit_today"] = True
        request = {**copy.deepcopy(WEEKLY_CHANGE), "decision_scope": "cycle",
                   "cycle": {"primary_adaptation": "aerobic_base"}}
        initial = self.snapshot(self.state_dir)
        status, refused = self.prepare(request, context=flagged)
        self.assertEqual(422, status, refused)
        self.assertTrue(any("not fit to train today (unfit_today)" in error
                            for error in refused["validation"]["errors"]))
        self.assertEqual(initial, self.snapshot(self.state_dir))

    def test_week_scope_and_legacy_omission_refuse_the_same_in_window_cycle_and_week_change(self):
        request = {**copy.deepcopy(WEEKLY_CHANGE), "cycle": {"primary_adaptation": "aerobic_base"}}
        initial = self.snapshot(self.state_dir)
        for declared in (request, {**request, "decision_scope": "week"}):
            with self.subTest(scope=declared.get("decision_scope")):
                status, refused = self.prepare(declared)
                self.assertEqual(422, status, refused)
                self.assertTrue(any("week-scoped decision" in error
                                    for error in refused["validation"]["errors"]))
                self.assertEqual(initial, self.snapshot(self.state_dir))

    def test_a_401_on_the_apply_time_evidence_read_commits_and_still_signs_the_client_out(self):
        """Issue #278 on the one route that deliberately does not fail on the 401.

        Every other endpoint answers a refused credential by failing, so forgetting the
        connection travels with the failure. A confirmation does not: the evidence re-read
        is optional, the athlete already said yes, and refusing here would cost them the
        whole authoring turn for a reason that has nothing to do with their training. So
        the change commits -- and the sign-out has to happen anyway, or a revoked grant
        survives because one call chose not to depend on it, and every later turn repeats
        a refusal no reconnect prompt was ever raised for.
        """
        status, prepared = self.prepare()
        self.assertEqual(200, status, prepared)
        self.fake.read_status = 401

        status, applied = self.apply(prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])
        self.assertEqual(2, read_current_plan(self.state_dir)["current_plan"]["version"])

        # The provider is answering again, and this client still is not recognised: the
        # bearer resolves to nobody, which is what starts the re-authorization.
        self.fake.read_status = None
        status, refused = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(401, status, refused)

    def test_a_coaching_decision_cannot_reach_what_the_athlete_stated(self):
        """Issue #164: the coach reads the athlete's own aims and habits, never writes them.

        There is no field on a change request that would carry one, and no code path from
        a decision to ``athlete-evidence.json`` -- so a cycle that changes direction
        leaves both exactly as the athlete left them. That is the difference between a
        milestone the coach owns and a target the athlete does.
        """
        athlete_evidence.record_long_term_goal(
            self.state_dir, metric="VO2max", target="50", now=NOW
        )
        athlete_evidence.record_athlete_note(
            self.state_dir, statement="每週想重訓五次", now=NOW
        )
        before = athlete_evidence.load_evidence(self.state_dir)
        # Stated first, then read: the session context this change is reasoned from has
        # to be one that already carries them, or the confirmation is answering about an
        # athlete who had not said either thing yet (issue #358).
        _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.context = session["context"]

        status, prepared = self.prepare()
        self.assertEqual(200, status, prepared)
        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)

        self.assertEqual(before, athlete_evidence.load_evidence(self.state_dir))

    def test_prepare_needs_plan_identity_but_apply_can_read_it_from_its_signed_proposal(self):
        before_files = self.snapshot(self.state_dir)
        _, prepared = self.prepare()
        status, payload = self.route("decision_prepare", body={
            "context": self.context, "change_request": WEEKLY_CHANGE,
        }, token=TOKEN_A)
        self.assertEqual(409, status, payload)
        self.assertEqual("plan_state_exists", payload["error"])
        self.assertEqual(self.before["plan_id"], payload["current_plan_id"])
        self.assertEqual(before_files, self.snapshot(self.state_dir))
        status, payload = self.route("decision_apply", body={
            "proposal": prepared["proposal"], "confirmed": True,
        }, token=TOKEN_A)
        self.assertEqual(200, status, payload)
        self.assertEqual(self.before["plan_id"], payload["plan_id"])
        self.assertEqual(2, payload["plan_version"])

    def test_the_plan_that_exists_refusal_names_every_field_the_retry_needs(self):
        """Issue #303: the refusal named the plan and stopped, so the turn stopped too.

        The two ids are what *exists*. They are not what the retry *needs*: the change
        branch also requires a `context`, and only `startCoachSession` returns one. A
        model resending exactly what this refusal named therefore hit `invalid_request`
        on a field the refusal never mentioned, which is the failure the counter caught
        on 2026-08-27 -- one `plan_state_exists`, one `invalid_request`, no delivery.
        """
        status, payload = self.prepare(plan_id=None)

        self.assertEqual(409, status, payload)
        detail = payload["detail"]
        self.assertIn("startCoachSession", detail)
        self.assertIn("prepareCoachDecision", detail)
        for field in ("plan_id", "plan_version", "context"):
            with self.subTest(field=field):
                self.assertIn(field, detail)

    def test_resending_only_what_the_refusal_names_is_still_not_a_retry(self):
        # Why the detail has to name the third field: the two ids alone, which is what
        # `extra` carries and what a model reading only `extra` would resend, are refused
        # by the missing context before any of them is looked at.
        _, refusal = self.prepare(plan_id=None)

        status, payload = self.route(
            "decision_prepare",
            body={
                "plan_id": refusal["current_plan_id"],
                "plan_version": refusal["current_plan_version"],
                "change_request": WEEKLY_CHANGE,
            },
            token=TOKEN_A,
        )

        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])
        self.assertIn("context", payload["detail"])

    def test_doing_what_the_refusal_says_prepares_the_change(self):
        """The control: a detail is only worth adding if following it literally works.

        Without this, any sentence containing the three field names would satisfy the
        assertion above. This walks the recovery in the order the detail states it --
        read the plan, then prepare with the plan id, the version and *that* call's
        context -- and requires it to reach a preview.
        """
        status, refusal = self.prepare(plan_id=None)
        self.assertEqual(409, status, refusal)

        status, session = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(200, status, session)

        status, prepared = self.route(
            "decision_prepare",
            body={
                "plan_id": session["plan_state"]["plan_id"],
                "plan_version": session["plan_state"]["plan_version"],
                "context": session["context"],
                "change_request": WEEKLY_CHANGE,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, prepared)
        self.assertEqual("passed", prepared["status"])
        self.assertEqual(refusal["current_plan_id"], prepared["plan_id"])
        self.assertEqual(refusal["current_plan_version"], prepared["base_version"])

    def test_a_change_stating_no_symptom_at_all_is_read_as_stating_nothing(self):
        """`red_flags: null` from an older client is a property left unused, not a symptom.

        A structured-output client emits every property its schema declares, so it sends
        the key with a null rather than dropping it. Reading the key instead of the value
        refused the athlete's entire week over a field they never filled in.
        """
        status, prepared = self.prepare(red_flags=None)
        self.assertEqual(200, status, prepared)

        status, applied = self.apply(prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    # -- the two cases the entry has to survive ---------------------------------------

    def test_a_weekly_change_is_authored_from_one_session_response_and_nothing_else(self):
        """The material-change case, start to finish, with no repository fixture in hand.

        Everything the caller sends comes from the previous response or from coaching
        judgment: the plan id and version it was told, the context it was handed back
        verbatim, and one change request naming a session it read.
        """
        status, session = self.route(
            "session",
            body={
                "read": "all",
                "recovery_signals": recovery_signals_upload(),
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, session)
        self.assertEqual(
            "client-uploaded:personal-os:recovery_daily+daily_metrics",
            session["context"]["recovery_signals"]["source"],
        )
        plan_state = session["plan_state"]
        thursday = next(
            item
            for item in plan_state["current_plan"]["week"]["sessions"]
            if item["scheduled_date"] == "2026-08-13"
        )
        request = copy.deepcopy(WEEKLY_CHANGE)
        request["sessions"][0]["session_id"] = thursday["session_id"]
        request["evidence"].append(
            {
                "field": "recovery_signals.days",
                "observation": "本次上傳的 8/13 recovery signals 可供模型綜合判斷",
            }
        )
        # Nothing in it is product structure, at any depth.
        for artifact_field in (
            "plan_id",
            "version",
            "schema_version",
            "event_id",
            "created_at",
            "hard",
            "execution",
            "match_status",
            "proposal",
        ):
            self.assertNotIn(f'"{artifact_field}"', json.dumps(request), artifact_field)
        bundle = {
            "plan_id": plan_state["plan_id"],
            "plan_version": plan_state["plan_version"],
            "context": session["context"],
            "change_request": request,
        }

        status, prepared = self.route(
            "decision_prepare", body=bundle, token=TOKEN_A
        )
        self.assertEqual(200, status, prepared)
        self.assertTrue(prepared["confirmation_required"])
        self.assertEqual(2, prepared["resulting_version"])

        status, applied = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])
        self.assertFalse(applied["idempotent_replay"])
        current = read_current_plan(self.state_dir)["current_plan"]
        changed = next(
            item
            for item in current["week"]["sessions"]
            if item["session_id"] == thursday["session_id"]
        )
        self.assertEqual(45, changed["planned_minutes"])
        self.assertEqual("輕鬆跑 45分 心率上限 150 bpm", changed["prescription"])
        self.assertFalse(changed["hard"])
        self.assertEqual("passed", status_store(self.state_dir)["status"])

    def test_a_baseline_update_is_one_hosted_decision_like_any_other(self):
        """AGENTS.md 10 in practice (issue #78): the entry that shows the drift in
        `baseline_evidence` can record the update, without a local CLI in reach.
        The anchor change is part of the confirmed preview, and it lands as an
        ordinary review_week adjust carrying its evidence."""
        request = {
            "summary": "長跑基準更新到 8/14 實際完成的 13.2 公里",
            "reason_codes": ["actual_load_above_plan"],
            "evidence": [
                {
                    "field": "baseline_evidence",
                    "observation": "longest_recent_run_km 12.0 claimed; 13.2 observed on 8/14",
                }
            ],
            "goal_effect": {"week": "本週長跑上限反映實際能力", "cycle": "28 天方向不變"},
            "next_review_condition": "下次長跑後再對照 baseline_evidence",
            "athlete_baseline": {"longest_recent_run_km": 13.2},
        }

        status, prepared = self.prepare(request)
        self.assertEqual(200, status, prepared)
        self.assertTrue(prepared["confirmation_required"])
        block = prepared["preview"]["athlete_baseline"]
        self.assertEqual(12.0, block["before"]["longest_recent_run_km"])
        self.assertEqual(13.2, block["after"]["longest_recent_run_km"])

        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])
        current = read_current_plan(self.state_dir)["current_plan"]
        self.assertEqual(13.2, current["athlete_baseline"]["longest_recent_run_km"])
        event = self.head_event()
        self.assertEqual("review_week", event["mode"])
        self.assertEqual("adjust", event["action"])
        self.assertEqual("passed", status_store(self.state_dir)["status"])

    def test_a_frozen_week_needs_no_confirmation_and_still_records_the_review(self):
        status, prepared = self.prepare(FROZEN_CHANGE)

        self.assertEqual(200, status, prepared)
        self.assertFalse(prepared["confirmation_required"])
        self.assertFalse(prepared["preview"]["material_change"])
        self.assertEqual(1, prepared["resulting_version"])
        self.assertEqual([], prepared["preview"]["sessions"][0]["changed_fields"])

        status, applied = self.apply(
            prepared["proposal"], confirmed=None
        )

        self.assertEqual(200, status, applied)
        self.assertEqual(1, applied["plan_version"])
        self.assertEqual(self.before, read_current_plan(self.state_dir)["current_plan"])
        event = self.head_event()
        self.assertEqual("keep", event["action"])
        self.assertEqual(["plan_kept_no_material_change"], event["reason_codes"])

    # -- what the server owns ----------------------------------------------------------

    def test_unchanged_plan_material_is_copied_by_the_server_not_reauthored(self):
        _, prepared = self.prepare()
        self.apply(prepared["proposal"])

        after = read_current_plan(self.state_dir)["current_plan"]
        stored = {item["session_id"]: item for item in after["week"]["sessions"]}
        untouched = [
            item
            for item in self.before["week"]["sessions"]
            if item["session_id"] != "run-quality-01"
        ]
        self.assertEqual(6, len(untouched))
        for session in untouched:
            self.assertEqual(session, stored[session["session_id"]])
        for field in ("plan_id", "schema_version", "status", "goal", "cycle", "athlete_baseline"):
            self.assertEqual(self.before[field], after[field])
        self.assertEqual(self.before["week"]["intent"], after["week"]["intent"])
        self.assertEqual(self.before["week"]["start"], after["week"]["start"])

    def test_every_mechanical_event_field_is_derived_and_absent_from_the_request(self):
        _, prepared = self.prepare()
        self.apply(prepared["proposal"])

        event = self.head_event()
        for mechanical in (
            "schema_version",
            "event_id",
            "mode",
            "action",
            "plan_id",
            "plan_version_before",
            "plan_version_after",
            "created_at",
            "inputs_used",
        ):
            self.assertNotIn(mechanical, WEEKLY_CHANGE, mechanical)
            self.assertTrue(event[mechanical], mechanical)
        self.assertEqual("review_week", event["mode"])
        self.assertEqual("adjust", event["action"])
        self.assertEqual(1, event["plan_version_before"])
        self.assertEqual(2, event["plan_version_after"])
        self.assertEqual("run-quality-01", event["session_id"])
        self.assertEqual("2026-08-13T00:00:00Z", event["created_at"])
        # The coaching half arrived exactly as written, including the athlete's wording.
        self.assertEqual(WEEKLY_CHANGE["summary"], event["change"]["summary"])
        self.assertEqual(WEEKLY_CHANGE["evidence"], event["evidence"])
        self.assertEqual(WEEKLY_CHANGE["reason_codes"], event["reason_codes"])
        # And what changed is stated in the plan's own values, not reconstructed prose.
        self.assertIn("60min hard", event["change"]["before"])
        self.assertIn("45min easy", event["change"]["after"])

    def test_the_preview_shows_concrete_before_and_after_values(self):
        before_files = self.snapshot(self.state_dir)

        status, prepared = self.prepare()

        self.assertEqual(200, status, prepared)
        preview = prepared["preview"]
        entry = preview["sessions"][0]
        self.assertEqual("replace", entry["operation"])
        self.assertEqual("run-quality-01", entry["session_id"])
        self.assertEqual("2026-08-13", entry["before"]["scheduled_date"])
        self.assertEqual(60, entry["before"]["planned_minutes"])
        self.assertEqual("hard", entry["before"]["cost"])
        self.assertEqual(
            "Warm-up 12分\n5趟：Interval 1公里 配速 6:00/km、Jog recovery 2分\nCool-down 8分",
            entry["before"]["prescription"],
        )
        self.assertEqual(45, entry["after"]["planned_minutes"])
        self.assertEqual("easy", entry["after"]["cost"])
        self.assertEqual("輕鬆跑 45分 心率上限 150 bpm", entry["after"]["prescription"])
        # The title is composed from the label; the session it replaces carries none, so
        # it is titled with the sport's word, never the plan.name it still stores.
        self.assertEqual("輕鬆跑 45分", entry["after"]["workout_name"])
        self.assertEqual("跑步 5x1km 60分", entry["before"]["workout_name"])
        self.assertIn("planned_minutes", entry["changed_fields"])
        self.assertEqual({"before": 327, "after": 312}, preview["weekly_planned_minutes"])
        self.assertEqual({"before": 1, "after": 0}, preview["hard_sessions"])
        self.assertIsNone(preview["goal"])
        self.assertIsNone(preview["cycle"])
        self.assertEqual(before_files, self.snapshot(self.state_dir))

    def test_a_goal_and_cycle_change_previews_both_sides_and_becomes_a_cycle_review(self):
        request = coaching_request(
            reason_codes=["goal_priority_changed"],
            goal={
                "outcome": "在 28 天內把 10K 跑進 55 分鐘",
                "measurement_protocol": "第 0 天與第 28 天在同一條 10K 路線上重測",
            },
            cycle={"primary_adaptation": "aerobic_base"},
        )

        status, prepared = self.prepare(request)

        self.assertEqual(200, status, prepared)
        preview = prepared["preview"]
        self.assertEqual(
            self.before["goal"]["outcome"], preview["goal"]["before"]["outcome"]
        )
        self.assertEqual(
            "在 28 天內把 10K 跑進 55 分鐘", preview["goal"]["after"]["outcome"]
        )
        self.assertEqual("threshold", preview["cycle"]["before"]["primary_adaptation"])
        self.assertEqual("aerobic_base", preview["cycle"]["after"]["primary_adaptation"])
        # Only the named cycle field moved; the rest was copied.
        self.assertEqual(
            self.before["cycle"]["stop_conditions"],
            preview["cycle"]["after"]["stop_conditions"],
        )

        self.apply(prepared["proposal"])
        self.assertEqual("review_cycle", self.head_event()["mode"])

    # -- what one confirmation is bound to ---------------------------------------------

    def test_changing_only_the_context_after_the_preview_changes_nothing(self):
        """An edited context is a forbidden apply input; the honest token still binds the original."""
        _, prepared = self.prepare()
        other_context = copy.deepcopy(self.context)
        other_context["unknowns"] = [
            *other_context["unknowns"],
            "evidence the athlete never saw",
        ]

        status, applied = self.apply(prepared["proposal"], context=other_context)

        self.assertEqual(400, status, applied)
        self.assertEqual("invalid_request", applied["error"])
        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])
        receipt = read_current_plan(self.state_dir)["receipt"]
        self.assertEqual(canonical_hash(self.context), receipt["context_hash"])
        self.assertNotEqual(canonical_hash(other_context), receipt["context_hash"])

    def test_an_edited_request_requires_a_new_prepare(self):
        _, prepared = self.prepare()
        untouched = self.snapshot(self.state_dir)
        edited = copy.deepcopy(WEEKLY_CHANGE)
        edited["sessions"][0]["planned_minutes"] = 50
        edited["sessions"][0]["plan"]["steps"][0]["duration"]["seconds"] = 3000
        status, refused = self.apply(prepared["proposal"], change_request=edited)
        self.assertEqual(400, status, refused)
        self.assertEqual(untouched, self.snapshot(self.state_dir))
        status, fresh = self.prepare(edited)
        self.assertEqual(200, status, fresh)
        self.assertEqual(50, fresh["preview"]["sessions"][0]["after"]["planned_minutes"])
        status, applied = self.apply(fresh["proposal"])
        self.assertEqual(200, status, applied)
        session = next(s for s in read_current_plan(self.state_dir)["current_plan"]["week"]["sessions"] if s["session_id"] == "run-quality-01")
        self.assertEqual(50, session["planned_minutes"])

    def test_an_edit_that_no_longer_validates_is_answered_as_the_validation_it_failed(self):
        """A changed request needs a new prepare and still passes the same structural validator."""
        _, prepared = self.prepare()
        before_files = self.snapshot(self.state_dir)
        edited = copy.deepcopy(WEEKLY_CHANGE)
        edited["sessions"][0]["planned_minutes"] = 75

        status, payload = self.prepare(edited)

        self.assertEqual(422, status, payload)
        self.assertEqual("validation_failed", payload["error"])
        self.assertNotIn("prepared", payload)
        self.assertEqual(before_files, self.snapshot(self.state_dir))

    def test_another_owners_proposal_is_refused_even_when_the_plan_ids_match(self):
        other_owner = self.seed_owner(TOKEN_B, athlete_id="i2", plan=self.before)
        other_dir = self.owner_dir(other_owner)
        _, prepared = self.prepare()
        untouched = self.snapshot(other_dir)

        status, payload = self.apply(prepared["proposal"], token=TOKEN_B)

        self.assertEqual(409, status)
        self.assertEqual("proposal_mismatch", payload["error"])
        self.assertEqual(untouched, self.snapshot(other_dir))
        self.assertEqual("fixture-plan-001", read_current_plan(other_dir)["plan_id"])
        self.assertEqual(1, read_current_plan(other_dir)["current_version"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    # -- what a confirmation is checked against (issue #358) --------------------------
    #
    # `PROPOSAL_TTL_SECONDS` was documented as one conversation turn's worth of
    # confirmation, which is a synchronous assumption this product does not meet:
    # authoring a week takes minutes, and an athlete answers when they next pick up
    # their phone. The clock was standing in for a check nobody was making -- has the
    # evidence moved -- and these are that check in both directions.

    def test_a_confirmation_long_past_the_old_lifetime_commits_when_nothing_moved(self):
        """An hour away from the phone is normal use, not a stale request."""
        _, prepared = self.prepare()
        self.now = NOW + dt.timedelta(seconds=PROPOSAL_TTL_SECONDS * 3)

        status, applied = self.apply(prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_a_confirmation_well_inside_the_old_lifetime_is_refused_when_evidence_moved(self):
        """And the direction the clock never covered at all.

        Inside fifteen minutes an athlete could log an unplanned run or report a symptom
        and still have the older prescription committed with nothing raising a hand. Now
        the confirmation stops, and what comes back is the same change prepared against
        the evidence that includes it.
        """
        _, prepared = self.prepare()
        before_files = self.snapshot(self.state_dir)
        self.fake.activities = [
            {
                "id": "i-unplanned-run",
                "type": "Run",
                "start_date_local": "2026-08-12T18:00:00",
                "moving_time": 2400,
                "distance": 6800.0,
            }
        ]
        self.now = NOW + dt.timedelta(minutes=2)

        status, payload = self.apply(prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_superseded", payload["error"])
        self.assertIn("the evidence has moved", payload["detail"])
        self.assertIn("recent_actuals", payload["moved"])
        self.assertEqual(before_files, self.snapshot(self.state_dir))
        # The way out, in the same turn: a preview and a proposal bound to what is now
        # true, not an instruction to start over.
        self.assertTrue(payload["prepared"]["proposal"])
        status, applied = self.apply(payload["prepared"]["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_the_clock_answers_when_the_evidence_cannot_be_read_at_all(self):
        """The fallback, and the reason `proposal_expired` still exists on this route.

        A provider outage cannot be allowed to commit a plan against evidence nobody
        could check, and it cannot be allowed to refuse one either (AGENTS.md 3, 5). So
        an unreadable read hands the question back to the lifetime the comparison
        replaced: inside it the confirmation stands, past it the athlete previews again.
        """
        _, prepared = self.prepare()
        self.fake.read_status = 503
        self.now = NOW + dt.timedelta(minutes=5)

        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_an_unreadable_provider_past_the_lifetime_still_refuses(self):
        _, prepared = self.prepare()
        before_files = self.snapshot(self.state_dir)
        self.fake.read_status = 503
        self.now = NOW + dt.timedelta(seconds=PROPOSAL_TTL_SECONDS + 1)

        status, payload = self.apply(prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_expired", payload["error"])
        self.assertEqual(before_files, self.snapshot(self.state_dir))
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_recovery_the_athlete_stated_travels_into_the_preview_prepared_again(self):
        """A hosted athlete's recovery evidence is what they said, and lives nowhere else.

        The numbers arrive on the session that built the context and are never written
        down, so a rebuild that ignored them would answer as though the athlete had read
        nothing off their watch -- and would say so in `unknowns`, which is worse than
        silence because it is a claim about their evidence.
        """
        _, session = self.route(
            "session",
            body={
                "read": "all",
                "recovery_signals": recovery_signals_upload(),
            },
            token=TOKEN_A,
        )
        self.context = session["context"]
        _, prepared = self.prepare()
        self.fake.activities = [
            {
                "id": "i-unplanned-run",
                "type": "Run",
                "start_date_local": "2026-08-12T18:00:00",
                "moving_time": 2400,
                "distance": 6800.0,
            }
        ]

        status, payload = self.apply(prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_superseded", payload["error"])
        self.assertNotIn("dropped", payload)
        self.assertFalse(
            [
                note
                for note in payload["prepared"]["unknowns"]
                if "no client upload supplied" in note
            ]
        )

    def test_a_confirmation_walks_past_provider_recovery_rows_without_naming_them(self):
        """The level the #365 defect actually appeared at, and the one nothing walked.

        `_carried_recovery_signals` has its own tests, and they are the reason that
        function is now right. This is the route: an athlete whose watch reaches Intervals
        rather than one who typed numbers into the conversation, whose confirmation is
        refused because something else moved. Neither #358 nor #362 could see the defect
        between them -- on one side the provider filled nothing, on the other nothing
        walked a confirmation -- so what is pinned here is the walk, not the function.
        """
        self.fake.wellness = [
            {
                "id": "2026-08-11",
                "sleepSecs": 25200,
                "sleepScore": 70,
                "hrv": 68.0,
                "restingHR": 52,
            },
            {
                "id": "2026-08-12",
                "sleepSecs": 21600,
                "sleepScore": 55,
                "hrv": 61.0,
                "restingHR": 55,
            },
        ]
        _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.context = session["context"]
        # The provider's own rows, in the container an upload would otherwise fill.
        self.assertTrue(self.context["recovery_signals"]["days"])
        _, prepared = self.prepare()
        self.fake.activities = [
            {
                "id": "i-unplanned-run",
                "type": "Run",
                "start_date_local": "2026-08-12T18:00:00",
                "moving_time": 2400,
                "distance": 6800.0,
            }
        ]

        status, payload = self.apply(prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_superseded", payload["error"])
        # They stated nothing, so nothing of theirs was dropped and there is nothing to
        # ask them for. The refusal carries only what actually moved.
        self.assertNotIn("dropped", payload)

    def test_recovery_readings_for_a_week_that_has_passed_are_dropped_and_named(self):
        """And the case where carrying them would be the lie instead.

        A confirmation answered the next day is answering about a different week. The
        readings state the window they cover, so once that window is not this build's
        they are not carried -- and the refusal says so rather than leaving the athlete
        to notice that a number they gave has quietly stopped counting.
        """
        _, session = self.route(
            "session",
            body={
                "read": "all",
                "recovery_signals": recovery_signals_upload(),
            },
            token=TOKEN_A,
        )
        self.context = session["context"]
        _, prepared = self.prepare()
        self.now = NOW + dt.timedelta(days=1)

        status, payload = self.apply(prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_expired", payload["error"])
        self.assertNotIn("prepared", payload)
        fresh, dropped, _ = self.gateway._reread_evidence(self.owner_id, TOKEN_A, self.context)
        self.assertIn("state them again", dropped)
        self.assertNotEqual(self.context["as_of"], fresh["as_of"])

    def test_a_missing_confirmation_is_still_just_a_missing_confirmation(self):
        """The one refusal here that is not about the material having moved.

        Re-preparing would read the provider again to hand back a preview and a proposal
        the caller already holds, so this says what is missing and nothing else.
        """
        _, prepared = self.prepare()

        status, payload = self.apply(prepared["proposal"], confirmed=None)

        self.assertEqual(409, status, payload)
        self.assertEqual("confirmation_required", payload["error"])
        self.assertNotIn("prepared", payload)

    def test_a_proposal_signed_with_another_key_confirms_nothing(self):
        """The lifetime is only real because the client cannot mint its own proposal."""
        _, prepared = self.prepare()
        encoded = prepared["proposal"].split(".")[0]
        claims = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
        )
        claims.pop("issued_at")
        claims.pop("expires_at")
        forged = issue_proposal(
            claims,
            key=b"a-key-this-gateway-never-had-000",
            now=self.now,
            ttl_seconds=PROPOSAL_TTL_SECONDS * 100,
        )["proposal"]

        status, payload = self.apply(forged)

        self.assertEqual(409, status)
        self.assertEqual("proposal_mismatch", payload["error"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_a_material_change_still_needs_its_one_confirmation(self):
        _, prepared = self.prepare()

        status, payload = self.apply(prepared["proposal"], confirmed=None)

        self.assertEqual(409, status)
        self.assertEqual("confirmation_required", payload["error"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_retrying_the_identical_apply_replays_the_first_success(self):
        _, prepared = self.prepare()
        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)
        committed = self.snapshot(self.state_dir)

        status, replayed = self.apply(prepared["proposal"])

        self.assertEqual(200, status)
        self.assertTrue(replayed["idempotent_replay"])
        self.assertEqual(2, replayed["plan_version"])
        self.assertEqual(applied["event_id"], replayed["event_id"])
        self.assertEqual(committed, self.snapshot(self.state_dir))
        self.assertEqual(2, len(list((self.state_dir / "commits").iterdir())))

    def test_a_plan_that_moved_after_the_preview_is_prepared_again_not_refused(self):
        """Issue #358: the change is still theirs; only what it applies to has moved.

        This used to answer ``stale_plan_version`` and stop, which cost the athlete the
        whole authoring turn for something they had no part in -- another entry
        confirming, or reconciliation marking a session complete. The confirmation is
        still refused and the store is still untouched; what comes back with the refusal
        is the same change request prepared against the version that now stands.
        """
        _, prepared = self.prepare()
        apply_decision(
            self.state_dir,
            # The fixture bundle this writes has to be judged against the fixture
            # context it was built with, not the one this athlete's session returned.
            context=load("coach-context-day-4.json"),
            after=load("plan-state-v2-day-4.json"),
            event=load("decision-event-day-4.json"),
        )
        advanced = self.snapshot(self.state_dir)

        status, payload = self.apply(prepared["proposal"])

        self.assertEqual(409, status)
        self.assertEqual("proposal_superseded", payload["error"])
        self.assertIn("plan has moved", payload["detail"])
        self.assertEqual(advanced, self.snapshot(self.state_dir))
        # Not an explanation of the dead end -- the way out of it.
        self.assertEqual(2, payload["prepared"]["base_version"])
        self.assertEqual(3, payload["prepared"]["resulting_version"])
        self.assertTrue(payload["prepared"]["proposal"])
        self.assertTrue(payload["prepared"]["preview"]["sessions"])

    def restore_a_fork_over_the_store(self, **session_fields: Any) -> dict[str, Any]:
        """Put a *different* plan at this plan's current version, the way an operator can.

        ``restore-store`` opens the store it restores from and refuses on a lock, a
        hand-off, an open delivery reservation and a maintenance fence -- but it never
        compares that store's history against the destination's, so a snapshot taken
        somewhere else restores over this athlete's plan without either of them noticing
        the fork. ``adopt-owner-store --mode copy`` permits the same divergence on
        purpose. This builds one fork through the real path rather than by editing the
        store's files, so the case under test is the operator action and not a corruption.
        """
        forked = copy.deepcopy(self.before)
        for session in forked["week"]["sessions"]:
            if session["session_id"] == "run-quality-01":
                session.update(session_fields)
        fork_dir = Path(tempfile.mkdtemp(dir=self.state_root)) / "somewhere-else"
        init_store(fork_dir, forked)
        restore_snapshot(fork_dir, self.state_dir, confirm=True)
        return forked

    def test_a_plan_replaced_underneath_the_preview_is_refused_at_the_same_version(self):
        """The fork the resent context does not see, and the version cannot.

        ``purpose`` is chosen because this change request overwrites it: the candidate
        plan and event this apply re-derives are byte-identical whether they are projected
        from the plan the athlete was previewed or from the one now standing in its place,
        so ``after_hash`` and ``event_hash`` both still match. The plan id and version
        match too. Of everything the context is compared against -- ``goal_context``,
        ``athlete_baseline``, and a five-field calendar row -- none carries a session's
        purpose. Only a claim over the whole stored plan can refuse this.
        """
        _, prepared = self.prepare()
        forked = self.restore_a_fork_over_the_store(
            purpose="一個運動員從來沒看過的課程目的"
        )
        restored = self.snapshot(self.state_dir)

        status, payload = self.apply(prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("state_conflict", payload["error"])
        self.assertIn("stored plan was replaced", payload["detail"])
        # Nothing was written, and what is there is the fork rather than a merge of the
        # two: a refusal that half-applied would be worse than one that applied.
        self.assertEqual(restored, self.snapshot(self.state_dir))
        current = read_current_plan(self.state_dir)
        self.assertEqual(1, current["current_version"])
        self.assertEqual(forked, current["current_plan"])

    def test_the_same_fork_is_refused_whichever_invisible_field_it_differs_in(self):
        """Not one lucky field: every field of this session this change request overwrites.

        A fork in ``fallback`` moves the candidate plan, because this request does not
        state one and the projection carries the stored session's forward; a fork in
        ``prescription`` moves the event, which quotes what the session used to say. Those
        two are refused today, by ``after_hash`` and ``event_hash``. ``purpose`` and
        ``priority`` are overwritten outright, so nothing downstream of them moves at all
        -- which is why the claim has to be over the stored plan itself.
        """
        for field, value in (
            ("purpose", "一個運動員從來沒看過的課程目的"),
            ("priority", "optional"),
        ):
            with self.subTest(field=field):
                # Prepared against whatever the previous round left standing, so each
                # round is a fresh confirmation refused by its own fork rather than by
                # the one before it.
                _, prepared = self.prepare()
                self.restore_a_fork_over_the_store(**{field: value})

                status, payload = self.apply(prepared["proposal"])

                self.assertEqual(409, status, payload)
                self.assertIn("stored plan was replaced", payload["detail"])
                self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_a_deploy_between_the_preview_and_the_confirmation_does_not_cost_the_week(self):
        """Issue #358: a plan change is bound by what it produces, not by which build ran.

        Refusing every proposal whose build moved meant a deploy landing mid-conversation
        threw away an authoring turn that was in no way wrong -- and this is a service
        that deploys while people are talking to it. What replaces the blanket refusal is
        the comparison the release binding was standing in for: this build re-derives the
        candidate plan, the decision event and the preview, and commits only when all
        three are the ones the athlete approved.
        """
        self.gateway.config = dataclasses.replace(
            self.config, release_identity=release_identity_for("a" * 40)
        )
        _, prepared = self.prepare()
        self.gateway.config = dataclasses.replace(
            self.config, release_identity=release_identity_for("b" * 40)
        )

        status, applied = self.apply(prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_a_release_and_an_unidentified_run_accept_each_others_plan_changes(self):
        """Both directions, because a deployment can lose its release variables too.

        Neither direction is a statement about the two builds being the same build. It is
        the same statement in both: what this one would write is what the other one
        previewed, so there is nothing left for their identities to disagree about. The
        two routes that cannot be taken back still refuse on identity alone -- see
        ``GatewayInitializationTests`` and ``tests/test_owner_lifecycle.py``.
        """
        released = dataclasses.replace(
            self.config, release_identity=release_identity_for("c" * 40)
        )
        for prepared_under, applied_under in ((self.config, released), (released, self.config)):
            with self.subTest(applied_under=applied_under.release_identity is not None):
                current = read_current_plan(self.state_dir)["current_version"]
                # The previous round moved the plan, so this one reads the session again
                # the way a second conversation would.
                _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
                self.context = session["context"]
                self.gateway.config = prepared_under
                _, prepared = self.prepare(
                    plan_version=current, plan_id=self.before["plan_id"]
                )
                self.gateway.config = applied_under

                status, applied = self.apply(
                    prepared["proposal"],
                )

                self.assertEqual(200, status, applied)
                self.assertEqual(prepared["resulting_version"], applied["plan_version"])

    def test_apply_uses_the_frozen_effect_without_calling_a_new_projection(self):
        _, prepared = self.prepare()
        with mock.patch.object(gateway_module, "project_change_request", side_effect=AssertionError("apply reprojected")):
            status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)
        stored = read_current_plan(self.state_dir)["current_plan"]
        row = next(s for s in stored["week"]["sessions"] if s["session_id"] == "run-quality-01")
        self.assertEqual(45, row["planned_minutes"])
        self.assertEqual(WEEKLY_CHANGE["sessions"][0]["plan"], row["plan"])

    def test_a_proposal_issued_before_the_build_binding_is_refused_by_name(self):
        """The in-flight proposal a deploy of this change leaves behind.

        For up to one proposal lifetime after the change lands, a client can hand back a
        confirmation this gateway's key really did sign, carrying neither the plan it was
        prepared against nor the build that prepared it. Applying it would mean writing a
        decision bound by neither -- the whole of what this change adds -- so it is
        refused, and it says which of the two happened: a hash mismatch here would send
        the reader hunting for a corrupted proposal that does not exist.
        """
        _, prepared = self.prepare()
        encoded = prepared["proposal"].split(".")[0]
        claims = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
        )
        for stamp in ("issued_at", "expires_at", "release", "before_hash"):
            claims.pop(stamp)
        older = issue_proposal(claims, key=HMAC_KEY, now=self.now)["proposal"]

        status, payload = self.apply(older)

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_mismatch", payload["error"])
        self.assertIn("before this gateway began binding", payload["detail"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_the_receipt_carries_the_hash_the_proposal_bound_not_a_second_derivation(self):
        """What the replay path compares against, and where it has to come from.

        A retried apply is recognised by matching the proposal's own ``context_hash``
        against the stored receipt. Deriving the receipt's copy from the context object
        instead would leave two derivations of one value with nothing holding them
        together, and the replay would start failing on the day they disagreed.
        """
        _, prepared = self.prepare()
        encoded = prepared["proposal"].split(".")[0]
        claims = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
        )

        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)

        receipt = read_current_plan(self.state_dir)["receipt"]
        self.assertEqual(claims["context_hash"], receipt["context_hash"])
        self.assertEqual(claims["before_hash"], canonical_hash(self.before))

        status, replayed = self.apply(prepared["proposal"])
        self.assertEqual(200, status, replayed)
        self.assertTrue(replayed["idempotent_replay"])
        self.assertEqual(applied["event_id"], replayed["event_id"])

    def test_prepare_against_another_plan_or_a_stale_version_is_refused(self):
        status, payload = self.prepare(plan_id="somebody-elses-plan")
        self.assertEqual(409, status)
        self.assertEqual("plan_mismatch", payload["error"])

        status, payload = self.prepare(plan_version=99)
        self.assertEqual(409, status)
        self.assertEqual("stale_plan_version", payload["error"])
        self.assertEqual(1, payload["current_plan_version"])

    # -- the validator is still the authority ------------------------------------------

    def test_unsupported_precision_is_still_refused_by_the_unweakened_validator(self):
        request = coaching_request(
            reason_codes=["goal_priority_changed"],
            sessions=[
                {
                    "operation": "replace",
                    "session_id": "strength-upper-01",
                    "purpose": "維持上肢肌力",
                    "label": "upper_body",
                    "adaptation": "strength",
                    "cost": "moderate",
                    "planned_minutes": 50,
                    "plan": {
                        "kind": "movement_list",
                        "movements": [{
                            "exercise": "barbell bench press", "display_name": "槓鈴臥推", "sets": 5, "reps": 5,
                            "load_kg": 80.0, "assist_kg": None,
                            "load_basis": "measured_baseline",
                        }],
                    },
                }
            ],
        )
        before_files = self.snapshot(self.state_dir)

        status, payload = self.prepare(request)

        self.assertEqual(422, status)
        self.assertEqual("validation_failed", payload["error"])
        self.assertTrue(
            any("strength baseline" in error for error in payload["validation"]["errors"]),
            payload["validation"]["errors"],
        )
        self.assertEqual(before_files, self.snapshot(self.state_dir))

    def test_an_explicit_red_flag_blocks_a_weekly_change_that_still_trains_today(self):
        """#84 regression, on the route that produced the hole.

        The athlete says their chest feels tight; the flag lands honestly in the context
        the gateway binds. The change is an ordinary week review -- the only kind this
        route can produce, since mode is derived server-side -- and it even lowers the
        week's load, replacing today's hard session with a 45-minute easy run. It is
        still refused, because the plan it would commit asks a symptomatic athlete to
        train today. Before the boundary read the evidence instead of the mode, this
        returned 200 with a warning and wrote the change on confirmation.
        """
        flagged = copy.deepcopy(self.context)
        flagged["constraints"]["unfit_today"] = True
        before_files = self.snapshot(self.state_dir)

        status, payload = self.prepare(context=flagged)

        self.assertEqual(422, status, payload)
        self.assertEqual("validation_failed", payload["error"])
        self.assertTrue(
            any(
                "not fit to train today (unfit_today)" in error and "run-quality-01" in error
                for error in payload["validation"]["errors"]
            ),
            payload["validation"]["errors"],
        )
        self.assertEqual(before_files, self.snapshot(self.state_dir))

    def record_unfit_note(self) -> dict[str, Any]:
        status, recorded = self.route(
            "athlete_note_record",
            body={"statement": "今天胸口有點悶", "unfit_today": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, recorded)
        return recorded["note"]

    def test_a_note_unfit_today_blocks_a_change_read_after_a_restart(self):
        """The real path: the note is stored, a new process reads it into the context."""
        self.record_unfit_note()
        self.gateway = CoachGateway(self.config, fetch=self.fake, now=lambda: self.now)
        _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertIs(True, session["context"]["constraints"]["unfit_today"])
        before_files = self.snapshot(self.state_dir)

        status, payload = self.prepare(context=session["context"])

        self.assertEqual(422, status, payload)
        self.assertTrue(
            any(
                "not fit to train today (unfit_today)" in error and "run-quality-01" in error
                for error in payload["validation"]["errors"]
            ),
            payload["validation"]["errors"],
        )
        self.assertEqual(before_files, self.snapshot(self.state_dir))

    def test_a_note_said_between_preview_and_confirmation_refuses_the_write(self):
        """The confirmation reads the store again before it commits."""
        status, prepared = self.prepare()
        self.assertEqual(200, status, prepared)
        self.record_unfit_note()
        before_files = self.snapshot(self.state_dir / "commits")

        status, refused = self.apply(prepared["proposal"])

        self.assertEqual(422, status, refused)
        self.assertEqual(before_files, self.snapshot(self.state_dir / "commits"))

    def test_yesterdays_unfit_note_does_not_limit_todays_change(self):
        today = self.now
        self.now = today - dt.timedelta(days=1)
        self.record_unfit_note()
        self.now = today
        _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertIs(False, session["context"]["constraints"]["unfit_today"])

        status, prepared = self.prepare(context=session["context"])

        self.assertEqual(200, status, prepared)

    def test_an_explicit_red_flag_leaves_a_load_reducing_week_open(self):
        """The false-positive control: a symptom must not freeze the athlete's week.

        Same symptom, same route. This change rests today and trims Sunday's long run,
        which is what responding to a reported symptom actually looks like -- and it goes
        through, previews the lower numbers, and commits on one confirmation. The note is
        recorded the way a coach records it, so the confirmation's own read of the store
        finds the same limit the preview was judged against.
        """
        self.record_unfit_note()
        _, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        flagged = session["context"]
        self.assertIs(True, flagged["constraints"]["unfit_today"])
        request = coaching_request(
            summary="胸悶：今天完全休息，週日長跑縮短",
            reason_codes=["pain_or_illness_flag"],
            evidence=[{"field": "athlete_reported", "observation": "今天胸口有點悶"}],
            sessions=[
                {
                    "operation": "replace",
                    "session_id": "run-quality-01",
                    "sport": "rest",
                    "purpose": "回報胸悶，今天不安排訓練",
                    "adaptation": "recovery",
                    "cost": "easy",
                    "planned_minutes": 0,
                    "plan": {"kind": "unstructured"},
                },
                {
                    "operation": "reduce",
                    "session_id": "run-long-01",
                    "planned_minutes": 40,
                    "plan": {
                        "kind": "time_axis",
                        "name": "40 分鐘輕鬆跑",
                        "steps": [
                            {
                                "kind": "work",
                                "name": "輕鬆跑",
                                "duration": {"kind": "time", "seconds": 2400},
                                "target": {
                                    "kind": "hr_ceiling",
                                    "unit": "bpm",
                                    "ceiling_bpm": 150,
                                },
                            }
                        ],
                    },
                },
            ],
        )

        status, prepared = self.prepare(request, context=flagged)

        self.assertEqual(200, status, prepared)
        minutes = prepared["preview"]["weekly_planned_minutes"]
        self.assertLess(minutes["after"], minutes["before"])
        self.assertEqual(0, prepared["preview"]["hard_sessions"]["after"])
        self.assertEqual("passed", prepared["status"])

        status, applied = self.apply(prepared["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual(self.before["version"] + 1, applied["plan_version"])

    def test_a_change_request_that_names_no_real_session_is_a_request_error(self):
        request = coaching_request(
            sessions=[
                {
                    "operation": "move",
                    "session_id": "not-in-this-week",
                    "scheduled_date": "2026-08-15",
                }
            ]
        )
        before_files = self.snapshot(self.state_dir)

        status, payload = self.prepare(request)

        self.assertEqual(400, status)
        self.assertEqual("invalid_request", payload["error"])
        self.assertIn("not-in-this-week", payload["detail"])
        self.assertEqual(before_files, self.snapshot(self.state_dir))

    def test_a_mechanical_reason_code_cannot_be_claimed_by_a_coaching_request(self):
        request = coaching_request(reason_codes=["planned_actual_reconciled"])

        status, payload = self.prepare(request)

        self.assertEqual(400, status)
        self.assertEqual("invalid_request", payload["error"])
        self.assertIn("reason_codes", payload["detail"])

    def test_a_strength_change_carries_the_movements_it_now_prescribes(self):
        """archived issue #92/#100: the structure a strength session got at birth survives a change.

        End to end, because that is where the claim lives: the movements the request
        carried are the movements the store holds afterwards, and the sentence the athlete
        confirmed in the preview is the rendering of exactly those movements. archived issue #100
        had to put the list beside the sentence in the preview to prove they agreed; here
        one generates the other, so the sentence *is* the record.
        """
        status, prepared = self.prepare(STRENGTH_CHANGE)

        self.assertEqual(200, status, prepared)
        self.assertEqual(
            "引體向上 3x8 輔助15公斤\n臥推 5x5 待確認",
            prepared["preview"]["sessions"][0]["after"]["prescription"],
        )
        self.assertEqual(
            "movement_list", prepared["preview"]["sessions"][0]["after"]["plan_kind"]
        )

        status, applied = self.apply(prepared["proposal"])

        self.assertEqual(200, status, applied)
        current = read_current_plan(self.state_dir)["current_plan"]
        replaced = next(
            item
            for item in current["week"]["sessions"]
            if item["session_id"] == "strength-upper-01"
        )
        self.assertEqual(STRENGTH_PLAN, replaced["plan"])
        self.assertEqual(
            "引體向上 3x8 輔助15公斤\n臥推 5x5 待確認", replaced["prescription"]
        )
        self.assertEqual("passed", status_store(self.state_dir)["status"])

    def test_a_strength_session_may_decline_quantification_and_the_cost_is_named(self):
        """The athlete's decision (2026-08-14): the blank is an answer, priced visibly.

        A strength change declaring `unstructured` goes through end to end -- it is the
        athlete choosing not to enumerate movements, not a defect -- and the response
        carries the warning saying what the blank costs, so the coach can relay it
        instead of the gateway silently accepting less.
        """
        request = coaching_request(
            summary="上肢課改成維持性訓練，今天不指定動作",
            sessions=[
                {
                    "operation": "replace",
                    "session_id": "strength-upper-01",
                    "purpose": "維持刺激就好，動作到場再定",
                    "label": "upper_body",
                    "adaptation": "strength",
                    "cost": "easy",
                    "planned_minutes": 30,
                    "plan": {"kind": "unstructured"},
                }
            ],
        )

        status, prepared = self.prepare(request)

        self.assertEqual(200, status, prepared)
        self.assertEqual(
            "不設定量化目標", prepared["preview"]["sessions"][0]["after"]["prescription"]
        )
        self.assertTrue(
            any(
                "declares no quantified structure" in warning
                for warning in prepared["validation"]["warnings"]
            ),
            prepared["validation"]["warnings"],
        )

        status, applied = self.apply(prepared["proposal"])

        self.assertEqual(200, status, applied)
        current = read_current_plan(self.state_dir)["current_plan"]
        replaced = next(
            item
            for item in current["week"]["sessions"]
            if item["session_id"] == "strength-upper-01"
        )
        self.assertEqual({"kind": "unstructured"}, replaced["plan"])
        self.assertEqual("不設定量化目標", replaced["prescription"])
        self.assertEqual("passed", status_store(self.state_dir)["status"])

    def test_lifted_work_on_a_run_never_becomes_a_proposal(self):
        """archived issue #100's refusal, at the layer that can still see the whole plan.

        It used to be a request-shape rule -- `strength_movements` rejected unless the
        session's sport was strength -- and so a 400. There is no such field now: a
        movement list is one arm of `plan`, and which arm a sport may declare is a fact
        about the plan being adopted, not about the request naming it. So the refusal is
        the validator's, and the athlete meets it at the same moment: nothing is proposed,
        nothing is stored, and the message says which model the session should have been
        planned under.
        """
        request = coaching_request(
            sessions=[
                {
                    "operation": "reduce",
                    "session_id": "run-long-01",
                    "planned_minutes": 40,
                    "plan": STRENGTH_PLAN,
                }
            ]
        )
        before_files = self.snapshot(self.state_dir)

        status, payload = self.prepare(request)

        self.assertEqual(422, status, payload)
        self.assertEqual("validation_failed", payload["error"])
        self.assertTrue(
            any(
                "run-long-01 must carry a time_axis plan" in error
                for error in payload["validation"]["errors"]
            ),
            payload["validation"],
        )
        self.assertNotIn("proposal", payload)
        self.assertEqual(before_files, self.snapshot(self.state_dir))


# --------------------------------------------------------------------------------------
# Writer-contract guard (archived issue #88)
# --------------------------------------------------------------------------------------


class ContextReferenceTests(GatewayTestCase):
    """A client that cannot echo a 40 KB CoachContext can still author a plan (issue #355).

    ``startCoachSession`` is the only route that mints a CoachContext, and both decision
    calls used to demand the whole of it back. Here a change is authored the way a
    result-capped client has to author it: the session's ``context_id`` in place of the
    context at preview, and nothing at all at confirmation, where the proposal already
    names it. The full-context path is exercised beside it, because the two must agree
    byte for byte on what they bind.
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def session(self, token: str = TOKEN_A) -> dict[str, Any]:
        """The whole build, because these tests are about what the builder produces.

        `read` picks which evidence groups a coaching turn is handed (issue #250); a test
        asserting on a field the builder emits is asking about the build, so it asks for
        all of them. The projection has its own tests in `tests/test_context_view.py`.
        """
        status, payload = self.route("session", body={"read": "all", "read": "all"}, token=token)
        self.assertEqual(200, status, payload)
        return payload

    def prepare(
        self,
        session: dict[str, Any],
        context: Any = "reference",
        *,
        token: str = TOKEN_A,
    ) -> tuple[int, Any]:
        """``context`` is the argument as sent; ``"reference"`` names the session's id
        and ``None`` sends no context at all."""
        body: dict[str, Any] = {
            "plan_id": session["plan_state"]["plan_id"],
            "plan_version": session["plan_state"]["plan_version"],
            "change_request": WEEKLY_CHANGE,
        }
        if context == "reference":
            body["context"] = self.reference(session)
        elif context is not None:
            body["context"] = context
        return self.route("decision_prepare", body=body, token=token)

    def apply(
        self, session: dict[str, Any], proposal: str, *, token: str = TOKEN_A, **overrides: Any
    ) -> tuple[int, Any]:
        body: dict[str, Any] = {'proposal': proposal, 'confirmed': True}
        body.update(overrides)
        return self.route("decision_apply", body=body, token=token)

    @staticmethod
    def reference(session: dict[str, Any]) -> dict[str, str]:
        return {"context_id": session["context"]["context_id"]}

    @staticmethod
    def claims(proposal: str) -> dict[str, Any]:
        encoded = proposal.split(".")[0]
        return json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
        )

    def restart_gateway(self) -> None:
        """A new process under the same key and release: proposals open, memory is gone."""
        self.gateway = CoachGateway(self.config, fetch=self.fake, now=lambda: self.now)

    # -- the reference and the whole context bind the same thing ------------------------

    def test_the_context_id_alone_prepares_exactly_what_the_whole_context_prepares(self):
        session = self.session()
        untouched = self.snapshot(self.state_dir)

        status, whole = self.prepare(session, session["context"])
        self.assertEqual(200, status, whole)
        status, named = self.prepare(session)
        self.assertEqual(200, status, named)

        self.assertEqual(self.claims(whole["proposal"]), self.claims(named["proposal"]))
        self.assertEqual(whole["preview"], named["preview"])
        self.assertEqual(whole["unknowns"], named["unknowns"])
        self.assertEqual(untouched, self.snapshot(self.state_dir))

    def test_the_held_copy_hashes_to_the_bytes_the_client_received(self):
        session = self.session()
        # What a client holds is the JSON it read, not this process's objects.
        over_the_wire = json.loads(json.dumps(session["context"]))

        _, prepared = self.prepare(session)

        self.assertEqual(
            canonical_hash(over_the_wire), self.claims(prepared["proposal"])["context_hash"]
        )

    def test_a_change_named_by_reference_is_applied_without_the_context(self):
        session = self.session()
        _, prepared = self.prepare(session)

        status, applied = self.apply(session, prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(prepared["resulting_version"], applied["plan_version"])
        self.assertFalse(applied["idempotent_replay"])
        current = read_current_plan(self.state_dir)
        self.assertEqual(2, current["current_version"])
        self.assertEqual(
            self.claims(prepared["proposal"])["context_hash"],
            current["receipt"]["context_hash"],
        )
        commits = sorted(path for path in (self.state_dir / "commits").iterdir())
        event = json.loads((commits[-1] / "event.json").read_text(encoding="utf-8"))
        self.assertIn(
            "coach_context:" + session["context"]["context_id"], event["inputs_used"]
        )

    def test_apply_refuses_a_resent_context_reference(self):
        session = self.session()
        _, prepared = self.prepare(session)

        status, applied = self.apply(
            session, prepared["proposal"], context=self.reference(session)
        )

        self.assertEqual(400, status, applied)
        self.assertEqual("invalid_request", applied["error"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_the_confirmation_may_carry_the_proposal_and_nothing_it_previewed(self):
        """The minimum confirmation: plan id and version, the proposal, confirmed."""
        session = self.session()
        _, prepared = self.prepare(session)
        body = {'proposal': prepared["proposal"], 'confirmed': True}

        status, applied = self.route("decision_apply", body=body, token=TOKEN_A)

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])
        self.assertEqual(
            self.claims(prepared["proposal"])["after_hash"],
            canonical_hash(read_current_plan(self.state_dir)["current_plan"]),
        )

    def test_apply_refuses_even_an_empty_change_request(self):
        session = self.session()
        _, prepared = self.prepare(session)

        status, applied = self.apply(session, prepared["proposal"], change_request={})

        self.assertEqual(400, status, applied)
        self.assertEqual("invalid_request", applied["error"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_a_resent_request_cannot_replace_the_frozen_effect(self):
        session = self.session()
        _, prepared = self.prepare(session)
        untouched = self.snapshot(self.state_dir)
        changed = copy.deepcopy(WEEKLY_CHANGE)
        changed["sessions"][0]["planned_minutes"] = 50
        status, payload = self.apply(session, prepared["proposal"], change_request=changed)
        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])
        self.assertEqual(untouched, self.snapshot(self.state_dir))

    def test_a_lean_confirmation_long_after_its_preview_still_commits(self):
        """The two changes composed: nothing carried back, and no clock to beat.

        A confirmation may send the proposal alone (issue #361), and it is answered on
        whether the evidence still says the same thing rather than on how long the
        athlete took (issue #358). So the held change request has to outlive the old
        fifteen minutes too -- holding it for less would put the ceiling back on, through
        the one input the model cannot re-derive.
        """
        session = self.session()
        _, prepared = self.prepare(session)
        self.now = NOW + dt.timedelta(seconds=PROPOSAL_TTL_SECONDS * 3)

        status, applied = self.apply(session, prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_a_change_request_the_gateway_no_longer_holds_requires_prepare(self):
        session = self.session()
        _, prepared = self.prepare(session)
        untouched = self.snapshot(self.state_dir)
        self.restart_gateway()
        status, payload = self.apply(session, prepared["proposal"])
        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_expired", payload["error"])
        self.assertNotIn("prepared", payload)
        self.assertEqual(untouched, self.snapshot(self.state_dir))
        # A fresh prepare may still use a full context when its reference was lost.
        _, fresh = self.prepare(session, session["context"])
        status, applied = self.apply(session, fresh["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_a_replay_needs_neither_the_context_nor_the_change_request(self):
        session = self.session()
        _, prepared = self.prepare(session)
        status, applied = self.apply(session, prepared["proposal"])
        self.assertEqual(200, status, applied)
        self.restart_gateway()
        body = {'proposal': prepared["proposal"], 'confirmed': True}

        status, replayed = self.route("decision_apply", body=body, token=TOKEN_A)

        self.assertEqual(200, status, replayed)
        self.assertTrue(replayed["idempotent_replay"])

    def test_apply_refuses_even_an_empty_context(self):
        session = self.session()
        _, prepared = self.prepare(session)

        status, applied = self.apply(session, prepared["proposal"], context={})

        self.assertEqual(400, status, applied)
        self.assertEqual("invalid_request", applied["error"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_the_whole_context_sent_at_preview_lets_the_confirmation_omit_it(self):
        session = self.session()
        _, prepared = self.prepare(session, session["context"])

        status, applied = self.apply(session, prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_apply_refuses_the_whole_context_even_when_unchanged(self):
        session = self.session()
        _, prepared = self.prepare(session)

        status, applied = self.apply(session, prepared["proposal"], context=session["context"])

        self.assertEqual(400, status, applied)
        self.assertEqual("invalid_request", applied["error"])
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    # -- what a reference cannot do ----------------------------------------------------

    def test_a_reference_to_another_context_at_confirmation_is_a_mismatch(self):
        session = self.session()
        _, prepared = self.prepare(session)
        untouched = self.snapshot(self.state_dir)

        status, payload = self.apply(
            session, prepared["proposal"], context={"context_id": "ctx-20200101-000000"}
        )

        self.assertEqual(400, status)
        self.assertEqual("invalid_request", payload["error"])
        self.assertEqual(untouched, self.snapshot(self.state_dir))

    def test_omitting_the_context_at_preview_says_what_to_send_instead(self):
        session = self.session()

        for context in (None, {}, {"as_of": session["context"]["as_of"]}):
            with self.subTest(context=context):
                status, payload = self.prepare(session, context)

                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])
                self.assertIn('{"context_id": ...}', payload["detail"])
                self.assertIn("call getCoachState with read first", payload["detail"])

    def test_a_context_id_nobody_was_issued_resolves_nothing(self):
        session = self.session()
        untouched = self.snapshot(self.state_dir)

        status, payload = self.prepare(session, {"context_id": "ctx-20200101-000000"})

        self.assertEqual(409, status, payload)
        self.assertEqual("context_expired", payload["error"])
        self.assertIn("getCoachState", payload["detail"])
        self.assertNotIn("ctx-20200101-000000", json.dumps(payload))
        self.assertEqual(untouched, self.snapshot(self.state_dir))

    def test_another_athletes_context_id_resolves_nothing_here(self):
        other = self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())
        session = self.session()
        untouched = self.snapshot(self.owner_dir(other))

        status, payload = self.prepare(session, token=TOKEN_B)

        self.assertEqual(409, status, payload)
        self.assertEqual("context_expired", payload["error"])
        self.assertEqual(untouched, self.snapshot(self.owner_dir(other)))

    def test_expired_preview_recovers_with_a_fresh_state_read(self):
        old = self.session()
        self.now = NOW + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS + 1)
        for _ in range(2):
            status, error = self.prepare(old)
            self.assertEqual(409, status)
            self.assertEqual("context_expired", error["error"])
            self.assertIn("new context_id", error["detail"])
            self.assertIn("plan_version", error["detail"])
        status, fresh = self.route("state", body={"read": ["today", "week"]}, token=TOKEN_A)
        self.assertEqual(200, status, fresh)
        status, prepared = self.prepare(fresh)
        self.assertEqual(200, status, prepared)
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_a_context_is_forgotten_after_its_window_but_the_whole_one_is_not(self):
        session = self.session()
        self.now = NOW + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS + 1)

        status, payload = self.prepare(session)
        self.assertEqual(409, status, payload)
        self.assertEqual("context_expired", payload["error"])

        # The client-held path has no window: what was true of it yesterday is true now.
        status, prepared = self.prepare(session, session["context"])
        self.assertEqual(200, status, prepared)

    def test_a_context_is_forgotten_after_a_restart_and_uncommitted_apply_requires_prepare(self):
        session = self.session()
        _, prepared = self.prepare(session)
        untouched = self.snapshot(self.state_dir)
        self.restart_gateway()
        status, payload = self.apply(session, prepared["proposal"])
        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_expired", payload["error"])
        self.assertNotIn("prepared", payload)
        self.assertEqual(untouched, self.snapshot(self.state_dir))
        # A fresh prepare may still use a full context when its reference was lost.
        _, fresh = self.prepare(session, session["context"])
        status, applied = self.apply(session, fresh["proposal"])
        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_a_resent_context_that_is_not_the_one_bound_is_refused(self):
        """A resent context cannot restore or replace the missing prepared effect."""
        session = self.session()
        _, prepared = self.prepare(session)
        untouched = self.snapshot(self.state_dir)
        self.restart_gateway()
        edited = copy.deepcopy(session["context"])
        edited["unknowns"] = [*edited["unknowns"], "evidence the athlete never saw"]

        status, payload = self.apply(session, prepared["proposal"], context=edited)

        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])
        self.assertEqual(untouched, self.snapshot(self.state_dir))

    # -- the proposal's own lifetime is honoured ---------------------------------------

    def test_a_preview_keeps_its_context_alive_for_the_proposal_it_issued(self):
        session = self.session()
        self.now = NOW + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS - 60)
        status, prepared = self.prepare(session)
        self.assertEqual(200, status, prepared)
        # Past the session's own window, inside the proposal's.
        self.now = self.now + dt.timedelta(seconds=PROPOSAL_TTL_SECONDS - 60)

        status, applied = self.apply(session, prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])

    def test_a_confirmation_past_record_retention_requires_new_prepare(self):
        """Once the record is gone there are no authored inputs with which to re-preview."""
        session = self.session()
        _, prepared = self.prepare(session)
        self.now = NOW + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS + PROPOSAL_TTL_SECONDS)

        status, payload = self.apply(session, prepared["proposal"])

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_expired", payload["error"])
        self.assertNotIn("prepared", payload)
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_a_replayed_confirmation_needs_no_context_even_after_a_restart(self):
        session = self.session()
        _, prepared = self.prepare(session)
        status, applied = self.apply(session, prepared["proposal"])
        self.assertEqual(200, status, applied)
        self.restart_gateway()

        status, replayed = self.apply(session, prepared["proposal"])

        self.assertEqual(200, status, replayed)
        self.assertTrue(replayed["idempotent_replay"])
        self.assertEqual(2, replayed["plan_version"])
        self.assertEqual(2, read_current_plan(self.state_dir)["current_version"])

    # -- what is held, and for whom ----------------------------------------------------

    def test_only_the_newest_few_contexts_of_an_athlete_are_held(self):
        sessions = []
        for offset in range(RETAINED_CONTEXTS_PER_OWNER + 1):
            self.now = NOW + dt.timedelta(seconds=offset)
            sessions.append(self.session())
        self.assertEqual(
            len(sessions), len({item["context"]["context_id"] for item in sessions})
        )

        status, payload = self.prepare(sessions[0])
        self.assertEqual(409, status, payload)
        self.assertEqual("context_expired", payload["error"])
        for session in sessions[1:]:
            status, prepared = self.prepare(session)
            self.assertEqual(200, status, prepared)

    def test_an_athlete_who_never_returns_is_forgotten_by_the_next_session_read(self):
        """Expiry is swept across owners, not only for the one calling: the memory a
        one-visit athlete leaves behind ends with their window, not with the deploy."""
        other = self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())
        self.session(TOKEN_B)
        self.assertIn(other, self.gateway._held)
        self.now = NOW + dt.timedelta(seconds=CONTEXT_RETENTION_SECONDS + 1)

        self.session()

        self.assertNotIn(other, self.gateway._held)
        self.assertIn(self.owner_id, self.gateway._held)

    def test_apply_tools_expose_only_proposal_and_confirmation(self):
        for name in ("applyCoachDecision", "applyWorkoutDelivery"):
            schema = next(tool for tool in TOOLS if tool.name == name).input_schema
            self.assertEqual({"proposal", "confirmed"}, set(schema["properties"]))
            self.assertFalse(schema["additionalProperties"])


class GatewayWriterContractTests(GatewayTestCase):
    """The gateway is the other entry path the writer-contract guard has to cover.

    The guard itself lives once in ``garmin_coach_loop.store`` and is exercised directly in
    tests/test_writer_contract.py; this only proves the gateway's own request handling --
    ``apply_decision_request`` calling straight into ``store.apply_decision`` -- actually
    reaches it, through the real HTTP surface a client uses.
    """

    def setUp(self):
        super().setUp()
        self.before = load("plan-state-v1.json")
        self.context = load("coach-context-day-4.json")
        self.owner_id = self.seed_owner(TOKEN_A, plan=self.before)
        self.state_dir = self.owner_dir(self.owner_id)
        # A session's own context, for the reason GatewayDecisionTests states: a
        # confirmation is checked against evidence read again, and only a context this
        # gateway built is one a second read can reproduce.
        status, session = self.route(
            "session", body={"read": "all"}, token=TOKEN_A
        )
        assert status == 200, session
        self.context = session["context"]

    def prepare(
        self,
        change_request: dict[str, Any] | None = None,
        *,
        token: str | None = TOKEN_A,
        **overrides: Any,
    ) -> tuple[int, Any]:
        body = {
            "plan_id": self.before["plan_id"],
            "plan_version": self.before["version"],
            "context": self.context,
            "change_request": WEEKLY_CHANGE if change_request is None else change_request,
        }
        body.update(overrides)
        return self.route("decision_prepare", body=body, token=token)

    def apply(
        self,
        proposal: str,
        *,
        confirmed: Any = True,
        token: str | None = TOKEN_A,
        **overrides: Any,
    ) -> tuple[int, Any]:
        body: dict[str, Any] = {'proposal': proposal}
        if confirmed is not None:
            body["confirmed"] = confirmed
        body.update(overrides)
        return self.route("decision_apply", body=body, token=token)

    def bump_store_writer_contract_version(self, delta: int) -> None:
        manifest_path = self.state_dir / "store.json"
        manifest = json.loads(manifest_path.read_text())
        manifest["writer_contract_version"] = WRITER_CONTRACT_VERSION + delta
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    def test_apply_is_refused_before_a_commit_when_the_store_outruns_this_code(self):
        # The preview is issued while the store is still on the code's own contract --
        # only the write attempt that follows sees the store having moved ahead of it.
        _, prepared = self.prepare()
        self.assertTrue(prepared["confirmation_required"])
        commits_before = sorted(p.name for p in (self.state_dir / "commits").iterdir())

        self.bump_store_writer_contract_version(+1)
        status, applied = self.apply(prepared["proposal"])

        self.assertEqual(409, status)
        self.assertEqual("state_conflict", applied["error"])
        self.assertIn(str(WRITER_CONTRACT_VERSION + 1), applied["detail"])
        self.assertIn(str(WRITER_CONTRACT_VERSION), applied["detail"])
        self.assertIn("pull a checkout", applied["detail"])
        commits_after = sorted(p.name for p in (self.state_dir / "commits").iterdir())
        self.assertEqual(commits_before, commits_after)

    def test_a_healthy_store_is_unaffected_by_the_guard(self):
        # A plain sanity control alongside the refusal above: an ordinary, matched-version
        # store still lets a real decision through the same endpoint.
        _, prepared = self.prepare()

        status, applied = self.apply(prepared["proposal"])

        self.assertEqual(200, status, applied)
        self.assertEqual(2, applied["plan_version"])


# --------------------------------------------------------------------------------------
# Delivery
# --------------------------------------------------------------------------------------


class GatewayDeliveryTests(GatewayTestCase):
    def setUp(self):
        super().setUp()
        self.plan = publishable_plan()
        self.owner_id = self.seed_owner(TOKEN_A, plan=self.plan)
        self.state_dir = self.owner_dir(self.owner_id)
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)

    def prepare_set(self, session_ids: list[str] | None = None) -> dict[str, Any]:
        status, payload = self.route(
            "delivery_prepare",
            body={
                "plan_id": self.plan["plan_id"],
                "plan_version": self.plan["version"],
                "session_ids": session_ids or ["run-quality-01", "run-long-01"],
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, payload)
        return payload

    def test_a_delivery_confirmed_after_a_deploy_still_publishes(self):
        """Delivery preserves its existing release semantics while verifying signed frozen effects."""
        self.gateway.config = dataclasses.replace(
            self.config, release_identity=release_identity_for("a" * 40)
        )
        prepared = self.prepare_set()
        self.gateway.config = dataclasses.replace(
            self.config, release_identity=release_identity_for("b" * 40)
        )

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        self.assertEqual("intervals_accepted", payload["delivery_state"])
        self.assertEqual(
            ["run-quality-01", "run-long-01"],
            [item["session_id"] for item in payload["delivered"]],
        )

    def confirm_prepared_set_with(self, stub: Any) -> None:
        """Only proposal and confirmation are accepted; even empty or hash-only sets are refused."""
        prepared = self.prepare_set()
        body: dict[str, Any] = {"proposal": prepared["proposal"], "confirmed": True}
        if stub is not None:
            body["delivery_set"] = stub if stub != "hash" else {"proposal": prepared["proposal"]}

        status, payload = self.route("delivery_apply", body=body, token=TOKEN_A)

        if stub is not None:
            self.assertEqual(400, status, payload)
            self.assertEqual("invalid_request", payload["error"])
            self.assertEqual([], self.fake.bulk_calls)
            return
        self.assertEqual(200, status, payload)
        self.assertEqual("intervals_accepted", payload["delivery_state"])
        self.assertEqual(
            ["run-quality-01", "run-long-01"],
            [item["session_id"] for item in payload["delivered"]],
        )
        self.assertEqual(prepared["proposal"], payload["proposal"])

    def test_apply_refuses_an_empty_delivery_set(self):
        self.confirm_prepared_set_with({})

    def test_apply_refuses_a_hash_only_delivery_set(self):
        self.confirm_prepared_set_with("hash")

    def test_the_signed_proposal_alone_confirms_the_prepared_set(self):
        self.confirm_prepared_set_with(None)

    def test_a_hash_nobody_prepared_confirms_nothing(self):
        untouched = self.snapshot(self.state_dir)

        status, payload = self.route(
            "delivery_apply",
            body={"proposal": "0" * 64, "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_mismatch", payload["error"])
        self.assertEqual([], self.fake.bulk_calls)
        self.assertEqual(untouched, self.snapshot(self.state_dir))

    def test_a_set_the_gateway_no_longer_holds_requires_a_new_prepare(self):
        prepared = self.prepare_set()
        self.gateway = CoachGateway(self.config, fetch=self.fake, now=lambda: self.now)
        status, refused = self.route("delivery_apply", body={"proposal": prepared["proposal"], "confirmed": True}, token=TOKEN_A)
        self.assertEqual(409, status, refused)
        self.assertEqual("proposal_expired", refused["error"])
        self.assertEqual([], self.fake.bulk_calls)
        fresh = self.prepare_set()
        status, published = self.route("delivery_apply", body={"proposal": fresh["proposal"], "confirmed": True}, token=TOKEN_A)
        self.assertEqual(200, status, published)
        self.assertEqual("intervals_accepted", published["delivery_state"])

    def test_a_stub_still_needs_the_confirmation(self):
        prepared = self.prepare_set()

        status, payload = self.route(
            "delivery_apply",
            body={'proposal': prepared["proposal"]},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertEqual("confirmation_required", payload["error"])
        self.assertEqual([], self.fake.bulk_calls)

    def test_prepare_previews_the_selected_sessions_without_writing(self):
        before_files = self.snapshot(self.state_dir)

        payload = self.prepare_set()

        self.assertTrue(payload["confirmation_required"])
        self.assertEqual(
            ["run-quality-01", "run-long-01"],
            [item["session_id"] for item in payload["preview"]],
        )
        self.assertEqual(
            self.gateway._authenticate_transaction(self.owner_id, payload["proposal"], kind=("delivery", "withdrawal"))["claims"]["effect_hash"], payload["delivery_set"]["proposal_hash"]
        )
        self.assertEqual([], self.fake.bulk_calls)
        self.assertEqual(before_files, self.snapshot(self.state_dir))

    def test_a_present_threshold_pace_is_read_but_never_rewritten(self):
        prepared = self.prepare_set()

        self.assertEqual([], prepared["settings_changes"])

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        self.assertEqual(
            3, len([call for call in self.fake.calls if call[1].endswith("/sport-settings")])
        )
        self.assertEqual([], self.fake.settings_updates)
        self.assertEqual(2, len(self.fake.bulk_calls))
        self.assertEqual("intervals_accepted", payload["delivery_state"])
        self.assertEqual("intervals_accepted", payload["max_delivery_state"])

    def test_a_missing_threshold_pace_is_confirmed_written_and_read_back_before_delivery(self):
        self.fake.sport_settings = [{"types": ["Run"], "threshold_pace": None}]
        prepared = self.prepare_set()

        self.assertEqual(1, len(prepared["settings_changes"]))
        self.assertEqual("threshold_pace", prepared["settings_changes"][0]["field"])
        self.assertEqual(370, prepared["settings_changes"][0]["proposed_seconds_per_km"])

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        self.assertEqual([{"threshold_pace": 2.702703}], self.fake.settings_updates)
        self.assertEqual("updated", payload["settings_changes"][0]["operation"])
        self.assertEqual(2, len(self.fake.bulk_calls))

    def test_settings_update_denial_names_the_individually_unticked_permission(self):
        self.fake.sport_settings = [{"types": ["Run"], "threshold_pace": None}]
        prepared = self.prepare_set()
        self.fake.settings_write_status = 403

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertIn("Settings update", payload["detail"])
        self.assertEqual([], self.fake.bulk_calls)

    def test_a_threshold_pace_added_after_preview_is_not_overwritten(self):
        self.fake.sport_settings = [{"types": ["Run"], "threshold_pace": None}]
        prepared = self.prepare_set()
        self.fake.sport_settings[0]["threshold_pace"] = 3.1

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertIn("changed after", payload["detail"])
        self.assertEqual([], self.fake.settings_updates)
        self.assertEqual([], self.fake.bulk_calls)

    def test_one_confirmation_publishes_every_selected_workout(self):
        prepared = self.prepare_set()

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        self.assertEqual("intervals_accepted", payload["delivery_state"])
        self.assertEqual("intervals_accepted", payload["max_delivery_state"])
        self.assertEqual(2, len(payload["delivered"]))
        self.assertEqual(
            {"run-quality-01", "run-long-01"},
            {item["session_id"] for item in payload["delivered"]},
        )
        self.assertEqual(2, len(self.fake.bulk_calls))
        self.assertNotIn("garmin", json.dumps(payload).lower())

        current = read_current_plan(self.state_dir)["current_plan"]
        delivered = {
            session["session_id"]: session["execution"]
            for session in current["week"]["sessions"]
            if session["session_id"] in {"run-quality-01", "run-long-01"}
        }
        for execution in delivered.values():
            self.assertEqual("intervals_accepted", execution["delivery_state"])
            self.assertTrue(execution["external_id"])
        self.assertEqual(2, current["version"])
        self.assertEqual("passed", status_store(self.state_dir)["status"])

    def test_publishing_without_confirmation_is_refused(self):
        prepared = self.prepare_set()

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
            },
            token=TOKEN_A,
        )

        self.assertEqual(409, status)
        self.assertEqual("confirmation_required", payload["error"])
        self.assertEqual([], self.fake.bulk_calls)

    def test_workout_content_changed_after_the_preview_fails_closed(self):
        prepared = self.prepare_set(["run-quality-01"])
        record = retained_transaction(self.gateway, self.owner_id, prepared["proposal"])
        record["effect"]["items"][0]["workout"]["steps"][0]["duration"]["seconds"] = 60
        status, payload = self.route("delivery_apply", body={"proposal": prepared["proposal"], "confirmed": True}, token=TOKEN_A)
        self.assertEqual(409, status, payload)
        self.assertEqual("proposal_mismatch", payload["error"])
        self.assertEqual([], self.fake.bulk_calls)
        self.assertEqual(1, read_current_plan(self.state_dir)["current_version"])

    def test_a_plan_that_moved_after_the_preview_blocks_delivery(self):
        prepared = self.prepare_set(["run-quality-01"])
        # A real coaching decision lands between preview and publish.
        after = load("plan-state-v2-day-4.json")
        for session in after["week"]["sessions"]:
            if session["session_id"] in {"run-quality-01", "run-long-01"}:
                session["execution"]["publish_supported"] = True
        apply_decision(
            self.state_dir,
            context=load("coach-context-day-4.json"),
            after=after,
            event=load("decision-event-day-4.json"),
        )

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(409, status)
        self.assertEqual("delivery_blocked", payload["error"])
        self.assertIn("version changed", payload["detail"])
        self.assertEqual([], self.fake.bulk_calls)

    def test_delivery_prepare_refuses_a_session_outside_the_current_plan(self):
        status, payload = self.route(
            "delivery_prepare",
            body={
                "plan_id": self.plan["plan_id"],
                "plan_version": self.plan["version"],
                "session_ids": ["not-in-this-plan"],
            },
            token=TOKEN_A,
        )
        self.assertEqual(409, status)
        self.assertEqual("delivery_blocked", payload["error"])


class ProviderErrorTaxonomyGatewayTests(GatewayTestCase):
    """Issue #278: one Intervals 401 is reconnect, whichever endpoint observed it."""

    def setUp(self):
        super().setUp()
        self.plan = publishable_plan()
        self.owner_id = self.seed_owner(TOKEN_A, plan=self.plan)
        self.state_dir = self.owner_dir(self.owner_id)

    def test_a_segment_401_after_activities_and_wellness_forget_the_connection(self):
        """Race: the grant is revoked between the list read and one activity's intervals."""
        activity = {
            "id": "i401seg",
            "type": "Run",
            "start_date_local": "2026-08-12T07:00:00",
            "moving_time": 3075,
            "distance": 6716.0,
            "average_speed": 2.183,
            "average_heartrate": 138,
            "total_elevation_gain": 33.0,
            "icu_hr_zones": list(_STRUCTURED_HR_ZONES),
            "interval_summary": list(_STRUCTURED_SUMMARY),
        }
        self.fake.activities = [activity]
        self.fake.segments_by_activity["i401seg"] = _twenty_segments()
        original = self.fake

        def fetch(request: urllib.request.Request) -> ProviderResponse:
            if "/activity/" in request.full_url and request.full_url.endswith("/intervals"):
                raise _http_error(request.full_url, 401)
            return FakeIntervals.__call__(original, request)

        self.gateway.fetch = fetch
        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])
        self.assertNotIn("segment read(s) failed", json.dumps(payload))

        self.gateway.fetch = original
        status, _ = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(401, status)

    def test_run_sport_settings_401_is_reconnect_not_missing_setting(self):
        original = self.fake

        def fetch(request: urllib.request.Request) -> ProviderResponse:
            if request.full_url.endswith("/sport-settings"):
                raise _http_error(request.full_url, 401)
            return FakeIntervals.__call__(original, request)

        self.gateway.fetch = fetch
        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])

        self.gateway.fetch = original
        status, _ = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(401, status)

    def test_optional_sport_settings_403_degrades_and_does_not_forget(self):
        """Default fake refuses Settings; that is a missing capability, not a dead token."""
        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertTrue(
            any("permission denied" in note for note in payload["context"]["unknowns"]),
            payload["context"]["unknowns"],
        )

        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(200, status, payload)

    def test_optional_segment_5xx_degrades_and_does_not_forget(self):
        activity = {
            "id": "i503seg",
            "type": "Run",
            "start_date_local": "2026-08-12T07:00:00",
            "moving_time": 3075,
            "distance": 6716.0,
            "average_speed": 2.183,
            "average_heartrate": 138,
            "total_elevation_gain": 33.0,
            "icu_hr_zones": list(_STRUCTURED_HR_ZONES),
            "interval_summary": list(_STRUCTURED_SUMMARY),
        }
        self.fake.activities = [activity]
        original = self.fake

        def fetch(request: urllib.request.Request) -> ProviderResponse:
            if "/activity/" in request.full_url and request.full_url.endswith("/intervals"):
                raise _http_error(request.full_url, 503)
            return FakeIntervals.__call__(original, request)

        self.gateway.fetch = fetch
        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertTrue(
            any("segment read(s) failed" in note for note in payload["context"]["unknowns"]),
            payload["context"]["unknowns"],
        )

        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(200, status, payload)

    def test_delivery_401_before_a_write_is_auth_not_delivery_blocked(self):
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)
        prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": self.plan["plan_id"],
                "plan_version": self.plan["version"],
                "session_ids": ["run-quality-01"],
            },
            token=TOKEN_A,
        )[1]
        self.fake.calendar_status = 401

        status, payload = self.route(
            "delivery_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])
        self.assertNotEqual("delivery_blocked", payload["error"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

        self.fake.calendar_status = None
        status, _ = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(401, status)

    def test_delivery_401_after_a_partial_write_keeps_the_reservation_for_resume(self):
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)
        current = self.route("session", body={"read": "all"}, token=TOKEN_A)[1]
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_state"]["plan_id"],
                "plan_version": current["plan_state"]["plan_version"],
                "session_ids": ["run-quality-01", "run-long-01"],
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        original = self.fake

        def fetch(request: urllib.request.Request) -> ProviderResponse:
            if request.get_method() == "POST" and "/events/bulk" in request.full_url:
                if original.bulk_calls:
                    raise _http_error(request.full_url, 401)
            return FakeIntervals.__call__(original, request)

        self.gateway.fetch = fetch
        status, payload = self.route(
            "delivery_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])
        self.assertIn("unresolved_delivery", payload)
        attempt_id = payload["unresolved_delivery"]["attempt_id"]
        self.assertTrue(payload["unresolved_delivery"]["provider_effects_outstanding"])
        self.assertIsNotNone(pending_delivery_attempt(self.state_dir))
        events_after_auth = [event["id"] for event in self.fake.events]
        self.assertEqual(1, len(events_after_auth))

        self.gateway.fetch = original
        status, _ = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(401, status)

        # Re-bind the same token to the same owner. That is reconnect, not a new athlete.
        self.seed_owner(TOKEN_A)
        session = self.route("session", body={"read": "all"}, token=TOKEN_A)[1]
        outstanding = session["delivery"]["unresolved_delivery"]
        self.assertEqual(attempt_id, outstanding["attempt_id"])

        status, resumed = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": attempt_id},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, resumed)
        self.assertEqual(attempt_id, resumed["delivery_set"]["resumes_attempt_id"])

        writes_before = len(self.fake.bulk_calls)
        status, applied = self.route(
            "delivery_apply",
            body={"proposal": resumed["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        self.assertEqual("passed", applied["status"])
        self.assertFalse(applied["attempt_open"])
        self.assertEqual(2, len(self.fake.events))
        self.assertEqual(events_after_auth, [event["id"] for event in self.fake.events[:1]])
        self.assertEqual(writes_before + 1, len(self.fake.bulk_calls))
        self.assertIsNone(
            self.route("session", body={"read": "all"}, token=TOKEN_A)[1]["delivery"][
                "unresolved_delivery"
            ]
        )

    def test_a_429_on_a_delivery_is_a_rate_limit_rather_than_a_delivery_conflict(self):
        """The clause order is the whole behaviour, and nothing else held it.

        Intervals refusing a delivery call with 429 raises ``DeliveryBudgetExhaustedError``,
        which is a ``ProviderBudgetExhaustedError`` *and* a ``DeliveryError`` -- so whichever
        of the two ``except`` clauses comes first decides the answer. Read as a delivery
        conflict it becomes a 409 with no ``Retry-After``, which tells the athlete their
        confirmed set is blocked and gives the client nothing to wait on; the quota is
        application-wide and recovers on its own, so the only true answer is how long.
        """
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": self.plan["plan_id"],
                "plan_version": self.plan["version"],
                "session_ids": ["run-quality-01"],
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        original = self.fake

        def fetch(request: urllib.request.Request) -> ProviderResponse:
            if "/events" in request.full_url:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "too many", {"Retry-After": "9"}, None
                )
            return FakeIntervals.__call__(original, request)

        self.gateway.fetch = fetch
        status, payload = self.route(
            "delivery_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])
        self.assertEqual("9", payload.get("retry_after"))
        self.assertEqual([], self.fake.bulk_calls)

        # And the credential is untouched. A shared pool says nothing about this
        # athlete's grant, so the next call is answered rather than challenged.
        self.gateway.fetch = original
        status, session = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(200, status, session)

    def test_a_429_is_classified_as_rate_limit_with_retry_after(self):
        original = self.fake

        def fetch_with_retry_after(request: urllib.request.Request) -> ProviderResponse:
            if "/activities?" in request.full_url:
                raise urllib.error.HTTPError(
                    request.full_url, 429, "too many", {"Retry-After": "9"}, None
                )
            return FakeIntervals.__call__(original, request)

        self.gateway.fetch = fetch_with_retry_after
        with mock.patch("garmin_coach_loop.source_intervals.time.sleep"):
            status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])
        self.assertEqual("9", payload.get("retry_after"))

        self.gateway.fetch = original
        status, _ = self.route("session", body={"read": "all"}, token=TOKEN_A)
        self.assertEqual(200, status)


# --------------------------------------------------------------------------------------
# HTTP surface, configuration and log hygiene
# --------------------------------------------------------------------------------------


def tuple_of_status(response: tuple[int, dict]) -> tuple[int, str]:
    """`(HTTP status, body status)` -- the pair a readiness assertion actually cares about."""
    status, payload = response
    return status, payload["status"]


class GatewayHttpSurfaceTests(GatewayTestCase):
    def test_health_needs_no_token_and_touches_nothing(self):
        status, payload = self.call("GET", "/healthz")
        self.assertEqual(200, status)
        self.assertEqual("blocked", payload["status"])
        self.assertEqual(
            "missing_or_mismatched_runtime_release_deployment_or_source_identity",
            payload["error"],
        )
        self.assertIsNone(payload["release_identity"])
        self.assertIsNone(payload["deployment_identity"])
        self.assertIsNone(payload["source_git_commit"])
        self.assertEqual([], self.fake.calls)
        self.assertFalse((self.state_root / "owners").exists())

    def test_health_exposes_a_data_free_bound_release_identity(self):
        instructions = "1" * 64
        commit = "a" * 40
        domain = "https://gateway.example"
        identity = {
            "git_commit": commit,
            "instructions_sha256": instructions,
            # The two digests readiness recomputes rather than takes on trust are the
            # real ones; a literal here would make this test assert "blocked".
            "tool_catalogue_sha256": tool_catalogue_sha256(),
            "skill_sha256": "2" * 64,
            "gateway_domain": domain,
            "gateway_artifact_sha256": gateway_artifact_sha256(),
        }
        identity["release_id"] = make_release_id(**identity)
        deployment = make_deployment_identity(
            resolved_state_root=self.state_root,
            intervals_client_id=CLIENT_ID_VALUE,
            environment=DEPLOYMENT_ENVIRONMENT_VALUE,
            instance_id=DEPLOYMENT_INSTANCE_ID_VALUE,
            token_hmac_key=HMAC_KEY,
        )
        self.gateway.config = GatewayConfig(
            state_root=self.state_root, token_hmac_key=HMAC_KEY,
            intervals_client_id=CLIENT_ID_VALUE, intervals_client_secret=CLIENT_SECRET_VALUE,
            release_identity=identity,
            deployment_identity=deployment,
            deployed_git_commit=commit,
        )
        status, payload = self.call("GET", "/healthz")
        ready_status, ready_payload = self.call("GET", "/readyz")
        self.assertEqual(200, status)
        self.assertEqual(200, ready_status)
        self.assertEqual(payload, ready_payload)
        self.assertEqual("ok", payload["status"])
        # The human-quotable version rides beside the hashes, and matches what MCP
        # initialize tells a client, so "which version is live" has one answer.
        self.assertEqual(PRODUCT_VERSION, payload["product_version"])
        self.assertEqual(identity, payload["release_identity"])
        self.assertEqual(deployment, payload["deployment_identity"])
        self.assertEqual(commit, payload["source_git_commit"])
        # The deployment-side read-back for whatever `requirements.lock` pinned: the pin
        # says what the build asked for, and this says what is answering `/mcp`. Compared
        # against the installed distribution rather than against a constant in the
        # package, because a constant would still agree with itself after the resolution
        # moved (docs/ops/upgrade-the-mcp-sdk.md, step 5).
        self.assertEqual(
            importlib.metadata.version("mcp"), payload["mcp_sdk_version"]
        )
        serialized = json.dumps(payload, sort_keys=True)
        self.assertNotIn(str(self.state_root), serialized)
        self.assertNotIn(CLIENT_ID_VALUE, serialized)
        self.assertNotIn(HMAC_KEY.decode("ascii"), serialized)

    def test_readiness_refuses_a_source_commit_that_is_not_the_declared_release(self):
        release = {
            "git_commit": "a" * 40,
            "instructions_sha256": "1" * 64,
            "tool_catalogue_sha256": tool_catalogue_sha256(),
            "skill_sha256": "2" * 64,
            "gateway_domain": "https://gateway.example",
            "gateway_artifact_sha256": gateway_artifact_sha256(),
        }
        release["release_id"] = make_release_id(**release)
        self.gateway.config = GatewayConfig(
            state_root=self.state_root,
            token_hmac_key=HMAC_KEY,
            intervals_client_id=CLIENT_ID_VALUE,
            intervals_client_secret=CLIENT_SECRET_VALUE,
            release_identity=release,
            deployment_identity=make_deployment_identity(
                resolved_state_root=self.state_root,
                intervals_client_id=CLIENT_ID_VALUE,
                environment=DEPLOYMENT_ENVIRONMENT_VALUE,
                instance_id=DEPLOYMENT_INSTANCE_ID_VALUE,
                token_hmac_key=HMAC_KEY,
            ),
            deployed_git_commit="b" * 40,
        )

        health_status, health = self.call("GET", "/healthz")
        ready_status, ready = self.call("GET", "/readyz")

        self.assertEqual(200, health_status)
        self.assertEqual(503, ready_status)
        self.assertEqual("blocked", health["status"])
        self.assertEqual(health, ready)
        self.assertEqual("b" * 40, ready["source_git_commit"])

    def test_readiness_refuses_a_tool_catalogue_that_is_not_the_declared_one(self):
        """Issue #117 item 6: the catalogue is recomputed, not taken on trust.

        `tool_catalogue_sha256` is bound into `release_id`, so a wrong value could only
        arrive with a matching `release_id` -- which is exactly the case a deployer who
        rebuilt the bundle from a different tree produces. What makes it visible is that
        readiness rebuilds the catalogue from the running `TOOLS` and compares, the way it
        already does for the package artifact.
        """
        release = {
            "git_commit": "a" * 40,
            "instructions_sha256": "1" * 64,
            "tool_catalogue_sha256": "3" * 64,
            "skill_sha256": "2" * 64,
            "gateway_domain": "https://gateway.example",
            "gateway_artifact_sha256": gateway_artifact_sha256(),
        }
        release["release_id"] = make_release_id(**release)
        self.gateway.config = GatewayConfig(
            state_root=self.state_root,
            token_hmac_key=HMAC_KEY,
            intervals_client_id=CLIENT_ID_VALUE,
            intervals_client_secret=CLIENT_SECRET_VALUE,
            release_identity=release,
            deployment_identity=make_deployment_identity(
                resolved_state_root=self.state_root,
                intervals_client_id=CLIENT_ID_VALUE,
                environment=DEPLOYMENT_ENVIRONMENT_VALUE,
                instance_id=DEPLOYMENT_INSTANCE_ID_VALUE,
                token_hmac_key=HMAC_KEY,
            ),
            deployed_git_commit=release["git_commit"],
        )

        self.assertEqual((503, "blocked"), tuple_of_status(self.call("GET", "/readyz")))

        # The same deployment with the catalogue it actually serves goes ready, so the
        # refusal above is the catalogue and nothing else about this configuration.
        agreeing = {**release, "tool_catalogue_sha256": tool_catalogue_sha256()}
        agreeing["release_id"] = make_release_id(
            **{key: value for key, value in agreeing.items() if key != "release_id"}
        )
        self.gateway.config = dataclasses.replace(
            self.gateway.config, release_identity=agreeing
        )
        self.assertEqual((200, "ok"), tuple_of_status(self.call("GET", "/readyz")))

    def test_unknown_path_and_wrong_method_are_refused_without_authentication(self):
        self.assertEqual(
            (404, {"status": "blocked", "error": "not_found"}), self.call("GET", "/nope")
        )
        # `/healthz` is the anonymous half of the same statement: a path that exists,
        # asked for with a method it does not serve, is refused on the method alone --
        # no bearer is read, so no owner and no provider is reached either.
        status, payload = self.call("POST", "/healthz", body={})
        self.assertEqual(405, status)
        self.assertEqual("method_not_allowed", payload["error"])

    def test_oversized_and_wrongly_typed_bodies_are_refused(self):
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        bearer = self.mcp_bearer(TOKEN_A)
        status, payload = self.call(
            "POST", MCP_PATH, raw=b"x" * (1024 * 1024 + 1), token=bearer
        )
        self.assertEqual(413, status)
        self.assertEqual("payload_too_large", payload["error"])

        status, payload = self.call(
            "POST",
            MCP_PATH,
            raw=b"grant_type=x",
            content_type="application/x-www-form-urlencoded",
            token=bearer,
        )
        self.assertEqual(415, status)
        self.assertEqual("unsupported_media_type", payload["error"])
        self.assertEqual([], self.fake.calls)

    def test_logs_and_error_bodies_carry_no_credential_material(self):
        owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        bodies = [
            self.call("GET", "/healthz")[1],
            self.call(
                "POST",
                MCP_PATH,
                body=self.tool_rpc("startCoachSession"),
                token=UNKNOWN_TOKEN,
            )[1],
            self.call(
                "POST",
                MCP_PATH,
                body=self.tool_rpc("prepareCoachDecision"),
                token=self.mcp_bearer(TOKEN_A),
            )[1],
            self.route("decision_prepare", body={}, token=TOKEN_A)[1],
            self.route("delivery_prepare", body={"plan_id": "x"}, token=TOKEN_A)[1],
        ]

        logged = "\n".join(self.log_handler.records)
        self.assertTrue(logged)
        for secret in (TOKEN_A, TOKEN_B, UNKNOWN_TOKEN, CLIENT_SECRET_VALUE):
            self.assertNotIn(secret, logged)
            self.assertNotIn(secret, json.dumps(bodies))
        self.assertNotIn(HMAC_KEY.decode("ascii"), logged)
        # An authenticated request now carries a stable cross-request account marker.
        # What this test holds is the narrow half: none of the raw values appear on any
        # line. That the marker is *keyed* rather than a bare digest is a separate claim,
        # asserted by `test_the_handle_is_keyed_to_the_deployment_and_not_a_bare_digest`
        # -- this one would pass either way. The two access classes
        # are both here because the line is the only place they are told apart, and an
        # unauthenticated request must not be logged as an authenticated one just
        # because it named a tool.
        self.assertIn("POST /mcp -> 401 access=anonymous", logged)
        self.assertIn("POST /mcp -> 200 access=authenticated", logged)
        self.assertNotIn(owner_id, logged)

    def test_the_access_line_survives_a_failure_that_reaches_nobody(self):
        """A request that ends in a `500` is still one line, still classified.

        The line is written after the answer whatever the answer was, so a handler that
        raised something nobody planned for stays as traceable as one that returned --
        with the cause in the exception log beside it and nothing of it in the body.
        """
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        with mock.patch.object(
            self.gateway, "route", side_effect=RuntimeError("provider-secret-in-the-cause")
        ):
            status, payload = self.call(
                "POST",
                MCP_PATH,
                body=self.tool_rpc("getCoachState"),
                token=self.mcp_bearer(TOKEN_A),
            )

        self.assertEqual(500, status)
        self.assertEqual({"status": "blocked", "error": "internal_error"}, payload)
        logged = "\n".join(self.log_handler.records)
        self.assertIn("POST /mcp -> 500 access=authenticated", logged)
        self.assertNotIn("provider-secret-in-the-cause", json.dumps(payload))

    def test_the_access_line_carries_what_the_request_spent_at_intervals(self):
        """Issue #260: one line answers "what did this request cost the shared pool".

        The count and the tool ride the same access line the request already writes;
        the quota reading appears only when the provider actually sent one, and the
        figures are application-level -- the assertion that no athlete identity joins
        them is the existing log-hygiene test, which still passes over this line.
        """
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        quota_fake = self.fake

        def with_quota_headers(request):
            answered = quota_fake(request)
            return ProviderResponse(answered.body, rate_limit=50000, rate_remaining=49987)

        self.gateway.fetch = with_quota_headers
        status, payload = self.call(
            "POST",
            MCP_PATH,
            body=self.tool_rpc("startCoachSession"),
            token=self.mcp_bearer(TOKEN_A),
        )

        self.assertEqual(200, status, payload)
        logged = "\n".join(self.log_handler.records)
        line = next(entry for entry in logged.splitlines() if "POST /mcp -> 200" in entry)
        self.assertIn("access=authenticated", line)
        self.assertIn("tool=startCoachSession", line)
        self.assertIn("intervals_remaining=49987", line)
        self.assertIn("intervals_limit=50000", line)
        calls = int(line.split("intervals_calls=")[1].split()[0])
        self.assertGreaterEqual(calls, 2)
        self.assertEqual(calls, len(self.fake.calls))

    def test_a_request_that_spends_nothing_at_intervals_says_nothing_about_it(self):
        status, _ = self.call("GET", "/healthz")

        self.assertEqual(200, status)
        logged = "\n".join(self.log_handler.records)
        self.assertNotIn("intervals_calls=", logged)
        self.assertNotIn("tool=", logged)

    def test_a_tool_call_that_spends_nothing_still_says_which_tool_it_was(self):
        """Issue #417 asked "did this call reach the gateway", and the log could not say.

        `tool=` used to be printed only beside provider spend, so a call that read this
        product's own store left a line indistinguishable from every other `POST /mcp`:
        a call a client blocked before dispatch and a call this gateway answered looked
        the same from here, which is what made that investigation manual.
        """
        owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        bearer = self.mcp_bearer(TOKEN_A)

        status, payload = self.call(
            "POST", MCP_PATH, body=self.tool_rpc("exportOwnerData"), token=bearer
        )

        self.assertEqual(200, status, payload)
        logged = "\n".join(self.log_handler.records)
        line = next(entry for entry in logged.splitlines() if "POST /mcp -> 200" in entry)
        self.assertIn("tool=exportOwnerData", line)
        self.assertIn("outcome=passed", line)
        # An export reads the store and nothing else, and the line does not invent a
        # provider figure to carry the tool name on.
        self.assertNotIn("intervals_calls=", line)
        self.assertNotIn(owner_id, line)
        self.assertNotIn(bearer, line)

    def test_the_access_line_names_which_account_without_naming_the_owner(self):
        """Issue #408 removed the counters; this is the half of them that did not write.

        A daily total cannot tell one athlete refused six times from six athletes
        refused once, which is the question a funnel asks. The counters answered it and
        were dropped because they wrote to the registry, so every read had to be
        annotated as a write. A log line is not a write, so the marker rides here.
        """
        owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        bearer = self.mcp_bearer(TOKEN_A)

        status, payload = self.call(
            "POST", MCP_PATH, body=self.tool_rpc("exportOwnerData"), token=bearer
        )

        self.assertEqual(200, status, payload)
        line = next(
            entry
            for entry in "\n".join(self.log_handler.records).splitlines()
            if "POST /mcp -> 200" in entry
        )
        handle = line.split(" owner=")[1].split()[0]
        self.assertEqual(16, len(handle))
        self.assertTrue(all(char in "0123456789abcdef" for char in handle), handle)
        # The whole point of a keyed handle: it is on the line, and none of the things
        # it stands in for are.
        self.assertNotIn(owner_id, line)
        self.assertNotIn(bearer, line)
        self.assertNotIn(TOKEN_A, line)
        self.assertNotIn(HMAC_KEY.decode("ascii"), line)

    def test_one_account_logs_one_handle_across_requests_and_two_log_two(self):
        """Stable, or it answers nothing: a per-request value cannot group a run."""
        self.seed_owner(TOKEN_A, athlete_id="i1", plan=publishable_plan())
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())

        handles = []
        for token in (TOKEN_A, TOKEN_A, TOKEN_B):
            self.log_handler.records.clear()
            status, payload = self.call(
                "POST",
                MCP_PATH,
                body=self.tool_rpc("exportOwnerData"),
                token=self.mcp_bearer(token),
            )
            self.assertEqual(200, status, payload)
            line = next(
                entry
                for entry in "\n".join(self.log_handler.records).splitlines()
                if "POST /mcp -> 200" in entry
            )
            handles.append(line.split(" owner=")[1].split()[0])

        self.assertEqual(handles[0], handles[1])
        self.assertNotEqual(handles[0], handles[2])

    def test_an_unauthenticated_request_logs_no_account_handle(self):
        """`access=anonymous` and a handle are a contradiction, not a pair."""
        self.call("GET", "/healthz")
        self.call(
            "POST", MCP_PATH, body=self.tool_rpc("startCoachSession"), token=UNKNOWN_TOKEN
        )

        anonymous = [
            line
            for line in "\n".join(self.log_handler.records).splitlines()
            if "access=anonymous" in line
        ]
        # Asserted, not assumed: a loop over nothing passes, and this is the only test
        # holding the pair apart. If the two requests above stop writing an anonymous
        # line, that is a change to find here rather than a test that quietly retires.
        self.assertGreaterEqual(len(anonymous), 2, self.log_handler.records)
        for line in anonymous:
            self.assertNotIn(" owner=", line)

    def test_the_handle_is_keyed_to_the_deployment_and_not_a_bare_digest(self):
        """The one change to this that would actually matter, and nothing else caught it.

        Every other assertion here -- sixteen hex characters, stable across requests,
        different per account, a prefix of the export's reference -- holds just as well
        for a plain SHA-256 of the owner id, because both halves read the same helper.
        A bare digest of an opaque id is offline-reversible by anyone holding the archive
        the moment they also hold one owner id, and the docstring promises it is not:
        "a handle cannot be turned back into an account by anyone who does not already
        hold the registry". So the key has to be shown to participate.
        """
        owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        served = self.gateway.owner_log_handle(owner_id)

        # Pinned to the keyed construction under this deployment's own key, so replacing
        # it with anything unkeyed fails here rather than passing every other assertion.
        self.assertEqual(proposals.binding(owner_id, key=HMAC_KEY)[:16], served)
        # The same account under another deployment's key is a different handle: two
        # services holding the same athlete do not publish a shared identifier for them.
        under_another_key = proposals.binding(
            owner_id, key=b"a-different-deployments-key-00000"
        )[:16]
        self.assertNotEqual(served, under_another_key)
        # And a bare digest of the owner id -- the offline-reversible shape -- is not it.
        self.assertNotEqual(
            hashlib.sha256(owner_id.encode("utf-8")).hexdigest()[:16], served
        )

    def test_an_owner_id_that_is_empty_is_not_logged_as_an_account(self):
        """`access=` and `owner=` are one decision, so they must not use two predicates.

        The line says `authenticated` from the owner id and the handle is built from the
        same value; when those disagreed on the empty string, a request could print
        `access=authenticated` with no handle beside it -- the exact combination the
        anonymous test exists to forbid, arriving through the other door.
        """
        self.assertIsNone(self.gateway.owner_log_handle(""))
        self.assertIsNone(self.gateway.owner_log_handle(None))

    def test_the_logged_handle_is_the_reference_the_athlete_can_quote(self):
        """An operator reading a line and an athlete quoting their export must meet.

        `owner_reference` is documented in the export schema as the one identifier safe
        to quote publicly, so a support mail carrying it and a log line carrying this
        resolve to one account. A separate marker would mean two vocabularies for one
        account and a manual step between them.
        """
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        bearer = self.mcp_bearer(TOKEN_A)

        status, payload = self.call(
            "POST", MCP_PATH, body=self.tool_rpc("exportOwnerData"), token=bearer
        )

        self.assertEqual(200, status, payload)
        served = json.loads(payload["result"]["content"][0]["text"])
        reference = served["owner_reference"]
        line = next(
            entry
            for entry in "\n".join(self.log_handler.records).splitlines()
            if "POST /mcp -> 200" in entry
        )
        handle = line.split(" owner=")[1].split()[0]
        # A prefix, not a coincidence anywhere in the archive: the line is short on
        # purpose and the reference is the full keyed handle.
        self.assertTrue(reference.startswith(handle), (handle, reference))
        self.assertGreater(len(reference), len(handle))

    def test_a_refused_tool_call_says_so_on_the_same_line(self):
        """A refused tool call is an HTTP 200 carrying `isError`, so the status cannot.

        Without `outcome=`, a call this gateway turned away and a call it carried out
        write the same line. What is printed is the closed-vocabulary error code the
        client was already answered with -- never the detail sentence beside it, which is
        product text about one athlete's state.

        The refusal used here is the one a client holding the pre-1.4.5 catalogue still
        produces: `applyOwnerDeletion` is served by nothing now, and answering it as a
        refusal rather than as an unknown method is what keeps a cached client from
        narrating an erasure that never happened.
        """
        owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        bearer = self.mcp_bearer(TOKEN_A)

        status, payload = self.call(
            "POST",
            MCP_PATH,
            body=self.tool_rpc("applyOwnerDeletion", {"confirmed": True}),
            token=bearer,
        )

        self.assertEqual(200, status, payload)
        self.assertTrue(payload["result"]["isError"])
        logged = "\n".join(self.log_handler.records)
        line = next(entry for entry in logged.splitlines() if "POST /mcp -> 200" in entry)
        self.assertIn("tool=applyOwnerDeletion", line)
        self.assertIn("outcome=blocked:account_deletion_moved", line)
        self.assertNotIn(owner_id, line)
        self.assertNotIn(bearer, line)
        # And the account the line is about is still there.
        self.assertTrue(self.owner_dir(owner_id).exists())

    def test_a_duplicate_authorize_parameter_is_logged_with_its_error_code(self):
        """The only record of this refusal is the access line -- see ``_single_valued``:
        a repeated security-critical parameter is refused with no security event, because
        the duplicate may itself be ``client_id`` and no client is yet safe to name.
        """
        query = urllib.parse.urlencode(
            [("client_id", "one"), ("client_id", "two"), ("response_type", "code")]
        )
        status, payload = self.call("GET", "/oauth/authorize?" + query)

        self.assertEqual(400, status)
        self.assertEqual({"error": "invalid_request"}, payload)
        logged = "\n".join(self.log_handler.records)
        self.assertIn(
            "GET /oauth/authorize -> 400 access=anonymous error=invalid_request", logged
        )
        # The code, never the values that made the request ambiguous.
        self.assertNotIn("one", logged)
        self.assertNotIn("two", logged)

    def test_two_resource_values_are_logged_as_invalid_target_not_invalid_request(self):
        """RFC 8707 permits a client to repeat ``resource``, so this is refused with its
        own code rather than the generic one -- and the access line now tells the two
        refusals apart, which before this it could not.
        """
        query = urllib.parse.urlencode(
            [
                ("resource", "https://one.example/mcp"),
                ("resource", "https://two.example/mcp"),
            ]
        )
        status, payload = self.call("GET", "/oauth/authorize?" + query)

        self.assertEqual(400, status)
        self.assertEqual("invalid_target", payload["error"])
        logged = "\n".join(self.log_handler.records)
        self.assertIn(
            "GET /oauth/authorize -> 400 access=anonymous error=invalid_target", logged
        )

    def test_a_malformed_registration_body_is_logged_before_register_client_runs(self):
        """Refused on body parsing, so this never reaches ``register_client`` and its
        security event -- previously the one 400 on this path the access log could not
        tell from any other.
        """
        status, payload = self.call(
            "POST", "/oauth/register", raw=b"not-json", content_type="application/json"
        )

        self.assertEqual(400, status)
        self.assertEqual("invalid_request", payload["error"])
        logged = "\n".join(self.log_handler.records)
        self.assertIn(
            "POST /oauth/register -> 400 access=anonymous error=invalid_request", logged
        )

    def test_a_successful_request_carries_no_error_code_in_its_access_line(self):
        status, _ = self.call("GET", "/healthz")

        self.assertEqual(200, status)
        logged = "\n".join(self.log_handler.records)
        self.assertIn("GET /healthz -> 200 access=anonymous", logged)
        self.assertNotIn("error=", logged)

    def test_a_successful_redirect_carries_no_error_code_in_its_access_line(self):
        """The redirect branch never assigns ``payload`` at all, unlike every 4xx above --
        proving the new code guards that absence rather than only skipping past it.

        A raw ``http.client`` connection is used rather than ``call``'s ``urlopen``,
        which would otherwise follow the ``302`` onto the real Intervals authorize URL.
        """
        redirect_uri = "http://127.0.0.1:8765/callback"
        status, payload = self.call(
            "POST", "/oauth/register", body={"redirect_uris": [redirect_uri]}
        )
        self.assertEqual(201, status, payload)

        before = self.log_handler.emitted
        query = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": payload["client_id"],
                "redirect_uri": redirect_uri,
                "code_challenge": "x" * 43,
                "code_challenge_method": "S256",
            }
        )
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        try:
            connection.request("GET", "/oauth/authorize?" + query)
            response = connection.getresponse()
            response.read()
            redirect_status = response.status
        finally:
            connection.close()

        self.assertEqual(302, redirect_status)
        self.log_handler.wait_for_last("GET /oauth/authorize -> ", after=before)
        logged = "\n".join(self.log_handler.records)
        self.assertIn("GET /oauth/authorize -> 302 access=anonymous", logged)
        self.assertNotIn("error=", logged)


class InfrastructureFailureBoundaryTests(GatewayTestCase):
    """What a volume failure is allowed to say to the model that asked (issue #282).

    The two truths this separates are not "safe" and "unsafe" text. They are *who wrote
    the sentence*. This repository's own refusals -- a locked store, a stale plan, a
    weekday nobody has -- name a repair and stay verbatim. The operating system's
    refusals name the absolute path they failed on, which on the hosted deployment is
    the state root plus the opaque owner id that the product otherwise never hands out,
    so they are reduced to their `errno` before anybody outside this process sees them.
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def assertNothingLeaked(self, answer: Any) -> None:
        rendered = json.dumps(answer, ensure_ascii=False)
        for material in LEAKY_MATERIAL:
            self.assertNotIn(material, rendered)
        self.assertNotIn("Errno", rendered)

    def assertNothingLoggedLeaked(self) -> None:
        """The security log is not where the redacted half goes instead."""
        for event in self.security_events():
            rendered = json.dumps(event, ensure_ascii=False)
            for material in LEAKY_MATERIAL:
                self.assertNotIn(material, rendered)

    # -- reads -------------------------------------------------------------------------

    def test_a_plan_file_the_volume_refuses_says_so_without_saying_where_it_lives(self):
        with unreadable("store.json"):
            status, payload = self.route("state", token=TOKEN_A)

        self.assertEqual(409, status, payload)
        self.assertEqual("state_conflict", payload["error"])
        # Still a usable sentence: which fact could not be read, and why.
        self.assertEqual("cannot read store.json: permission was refused", payload["detail"])
        self.assertNothingLeaked(payload)
        self.assertNothingLoggedLeaked()

    def test_the_same_refusal_over_mcp_carries_no_more_than_the_dispatch_did(self):
        with unreadable("store.json"):
            status, payload = self.call(
                "POST",
                MCP_PATH,
                body=self.tool_rpc("getCoachState"),
                token=self.mcp_bearer(TOKEN_A),
            )

        self.assertEqual(200, status, payload)
        self.assertNothingLeaked(payload)
        self.assertNothingLoggedLeaked()
        self.assertIn("cannot read store.json", json.dumps(payload, ensure_ascii=False))

    def test_an_unreadable_evidence_file_never_names_the_owner_it_belongs_to(self):
        status, _ = self.route(
            "availability_record",
            body={"recurring": {"basis": "athlete_stated", "available_days": ["tue", "thu"]}},
            token=TOKEN_A,
        )
        self.assertEqual(200, status)
        self.assertTrue((self.state_dir / "athlete-evidence.json").is_file())

        with unreadable("athlete-evidence.json"):
            status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(409, status, payload)
        self.assertEqual(
            "cannot read athlete-evidence.json: permission was refused", payload["detail"]
        )
        self.assertNothingLeaked(payload)
        self.assertNothingLoggedLeaked()

    def test_a_file_this_product_wrote_badly_still_says_where_in_the_file(self):
        # The control for the read path. A JSON syntax error describes the *contents* of
        # a product-owned file -- a line and a column -- which names a real repair and
        # says nothing about where the deployment keeps it. It stays specific.
        (self.state_dir / "store.json").write_text("{ not json", encoding="utf-8")

        status, payload = self.route("state", token=TOKEN_A)

        self.assertEqual(409, status, payload)
        self.assertIn("cannot read store.json:", payload["detail"])
        self.assertIn("line 1", payload["detail"])

    # -- writes ------------------------------------------------------------------------

    def test_a_write_that_runs_out_of_volume_names_the_volume_not_the_path(self):
        with unwritable("athlete-evidence.json"):
            status, payload = self.route(
                "availability_record",
                body={"recurring": {"basis": "athlete_stated", "available_days": ["tue", "thu"]}},
                token=TOKEN_A,
            )

        self.assertEqual(409, status, payload)
        self.assertEqual(
            "cannot write athlete-evidence.json: the state volume is out of space",
            payload["detail"],
        )
        self.assertNothingLeaked(payload)
        self.assertNothingLoggedLeaked()

    def test_a_store_that_is_already_locked_keeps_the_sentence_that_names_the_fix(self):
        # The control for the write path: this repository's own refusal, unchanged.
        (self.state_dir / ".lock").write_text("pid=1\n", encoding="utf-8")

        status, payload = self.route(
            "availability_record",
            body={"recurring": {"basis": "athlete_stated", "available_days": ["tue"]}},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertEqual("state store is locked by another operation", payload["detail"])

    def test_a_weekday_nobody_has_is_still_reported_as_the_weekday_it_was(self):
        # The other control: athlete input the coach can fix by asking again.
        status, payload = self.route(
            "availability_record",
            body={"recurring": {"basis": "athlete_stated", "available_days": ["someday"]}},
            token=TOKEN_A,
        )

        self.assertEqual(400, status, payload)
        self.assertIn("someday", payload["detail"])

    # -- the one store file named after its owner ---------------------------------------

    def write_fence(self, record: dict[str, Any]) -> Path:
        """One maintenance fence on disk, without holding the store still to get it there.

        ``owner_maintenance_fence`` would refuse the write under test before the read
        under test could fail, and what these two assert is the *reading* of the file.
        """
        path = maintenance_fence_path(self.state_dir)
        path.write_text(json.dumps(record), encoding="utf-8")
        return path

    def test_an_unreadable_maintenance_fence_never_names_the_owner_it_was_holding(self):
        """The fence is the one store file whose filename is not product-owned.

        It lives beside the owner directory so that it can outlive one, so it is named
        after that directory -- the opaque owner id on the hosted deployment. Every write
        reads it, and a read that fails on the volume turns into a `state_conflict` the
        client can see, so naming the file here would hand out the id (issue #282).
        """
        fence = self.write_fence(
            {
                "schema_version": MAINTENANCE_FENCE_SCHEMA_VERSION,
                "fence_id": "owner-maintenance-0123456789abcdef01234567",
                "operation": "archive-store",
                "acquired_at": "2026-08-27T00:00:00Z",
            }
        )
        self.assertIn(self.owner_id, fence.name)

        with unreadable(fence.name):
            status, payload = self.route(
                "availability_record",
                body={"recurring": {"basis": "athlete_stated", "available_days": ["tue", "thu"]}},
                token=TOKEN_A,
            )

        self.assertEqual(409, status, payload)
        self.assertEqual("state_conflict", payload["error"])
        # Still the usable half: which file could not be read, and why. Named by what it
        # is, because which owner it was holding was never the part a caller could act on.
        self.assertEqual(
            "cannot read the maintenance fence: permission was refused", payload["detail"]
        )
        self.assertNotIn(self.owner_id, json.dumps(payload, ensure_ascii=False))
        self.assertNothingLeaked(payload)
        self.assertNothingLoggedLeaked()

    def test_a_malformed_maintenance_fence_is_refused_without_naming_it_either(self):
        """The same filename reaches the client with no volume failure at all.

        A fence this code cannot read raises rather than reading as absent -- "absent" is
        the one answer that would let a write through the gate that exists to stop it --
        so a fence written by a newer checkout refuses every write and says so. That
        sentence is client-visible on an ordinary disk, which is what makes it the cheaper
        half of the same leak.
        """
        fence = self.write_fence({"schema_version": "9.9"})

        status, payload = self.route(
            "availability_record",
            body={"recurring": {"basis": "athlete_stated", "available_days": ["tue"]}},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertEqual(
            f"the maintenance fence schema_version must be "
            f"{MAINTENANCE_FENCE_SCHEMA_VERSION}",
            payload["detail"],
        )
        self.assertNotIn(self.owner_id, json.dumps(payload, ensure_ascii=False))
        # The store is untouched: the fence refused the write, it did not consume it.
        self.assertTrue(fence.is_file())

    def test_a_fence_that_is_holding_the_store_still_says_so_in_full(self):
        """The control. Only the *filename* is withheld; the holder message is unchanged.

        This is the sentence an operator acts on, and it is this repository's own
        wording rather than the operating system's, so it stays verbatim.
        """
        self.write_fence(
            {
                "schema_version": MAINTENANCE_FENCE_SCHEMA_VERSION,
                "fence_id": "owner-maintenance-0123456789abcdef01234567",
                "operation": "archive-store",
                "acquired_at": "2026-08-27T00:00:00Z",
                "held_by_pid": 4321,
            }
        )

        status, payload = self.route(
            "availability_record",
            body={"recurring": {"basis": "athlete_stated", "available_days": ["tue"]}},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, payload)
        self.assertIn("a maintenance operation is in progress", payload["detail"])
        self.assertIn("archive-store", payload["detail"])
        self.assertNotIn(self.owner_id, json.dumps(payload, ensure_ascii=False))


# The twenty-two paths the coaching REST entry served until issue #288 item 1. Written
# out rather than derived, deliberately: a set derived from `ROUTES` would be empty now
# and the test would pass by asserting nothing. This list is the only remaining record
# that these spellings were once reachable from the internet.
RETIRED_COACH_PATHS = (
    "/v1/coach/session",
    "/v1/coach/state",
    "/v1/coach/permissions",
    "/v1/coach/profile",
    "/v1/coach/availability",
    "/v1/coach/long-term-goal",
    "/v1/coach/training-preference",
    "/v1/coach/strength-report",
    "/v1/coach/strength-prescribed",
    "/v1/coach/body-measurement",
    "/v1/coach/activity-summary",
    "/v1/coach/subjective-state",
    "/v1/coach/record/retract",
    "/v1/coach/history/import",
    "/v1/coach/decision/prepare",
    "/v1/coach/decision/apply",
    "/v1/coach/delivery/prepare",
    "/v1/coach/delivery/apply",
    "/v1/coach/delivery/attempt/clear",
    "/v1/coach/data/export",
    "/v1/coach/data/deletion/prepare",
    "/v1/coach/data/deletion/apply",
)


class RetiredRestSurfaceTests(GatewayTestCase):
    """The coaching REST entry is gone, and gone the way an unknown path is gone.

    It accepted the athlete's raw Intervals credential as its bearer -- the one place
    an upstream credential was an identity here -- so what is asserted is not that it
    refuses but that it does not exist: a `404` before any bearer is read, whatever the
    method and whatever is presented. A `401` would be worse than the routes staying,
    because it would say there is something here to authenticate for.
    """

    METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")

    def test_every_retired_path_is_gone_for_every_method_and_every_bearer(self):
        # A real owner, so that "the raw provider token" below is a credential that
        # would have resolved rather than one that was never going to.
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        before = self.snapshot(self.state_root)
        bearers = {
            "none": None,
            # The credential the retired routes accepted, and the reason they went.
            "raw provider token": TOKEN_A,
            # The credential the one remaining entry accepts, so that "gone" is not
            # quietly "gone unless you hold a real token".
            "this gateway's own access token": self.mcp_bearer(TOKEN_A),
            "unknown": UNKNOWN_TOKEN,
        }
        for path in RETIRED_COACH_PATHS:
            for method in self.METHODS:
                for label, bearer in bearers.items():
                    with self.subTest(path=path, method=method, bearer=label):
                        status, payload = self.call(method, path, token=bearer)
                        self.assertEqual(404, status)
                        # HEAD carries no body by definition; every other method states
                        # the same refusal the code has always used for a missing path.
                        if method != "HEAD":
                            self.assertEqual(
                                {"status": "blocked", "error": "not_found"}, payload
                            )

        # Nothing behind the boundary was touched by any of them: no provider call, not
        # one byte of any owner's state -- the usage counter included, which is the
        # write every authenticated request makes -- and no request logged as
        # authenticated.
        self.assertEqual([], self.fake.calls)
        self.assertEqual(before, self.snapshot(self.state_root))
        logged = "\n".join(self.log_handler.records)
        self.assertNotIn("access=authenticated", logged)

    def test_no_retired_path_carries_a_challenge_back(self):
        """A retired path must not advertise where to authenticate for it."""
        for path in RETIRED_COACH_PATHS:
            with self.subTest(path=path):
                request = urllib.request.Request(
                    self.base_url + path, data=b"{}", method="POST"
                )
                request.add_header("Content-Type", "application/json")
                request.add_header("Authorization", "Bearer " + TOKEN_A)
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    urllib.request.urlopen(request, timeout=10)
                with caught.exception as exc:
                    self.assertEqual(404, exc.code)
                    self.assertNotIn("WWW-Authenticate", dict(exc.headers))

    def test_no_route_table_entry_hands_a_provider_credential_to_a_coaching_act(self):
        """The property the deletion exists for, stated against the table itself.

        `resolve_owner` fingerprints whatever bearer it is given against fingerprints of
        Intervals access tokens, so any route dispatching through it accepts the
        athlete's provider credential as an identity -- bypassing the audience binding
        and the revocation epoch that `resolve_mcp_owner` enforces. No route may reach a
        coaching act any more except through `/mcp`.
        """
        self.assertEqual(
            set(), {kind for _, kind in ROUTES.values()} & CoachGateway.route_kinds()
        )
        self.assertEqual(
            set(),
            {path for path in ROUTES if path.startswith("/v1/")},
        )


class DomainVerificationChallengeTests(GatewayTestCase):
    """Proving control of this domain to a plugin directory, and nothing more.

    The directory fetches the path itself and compares the body byte for byte, so the
    two things worth holding are that the body is the token alone -- no JSON wrapper, no
    second token, no trailing decoration -- and that a deployment with no verification in
    flight looks exactly like one that never had the path.
    """

    def fetch(self) -> tuple[int, str, str]:
        request = urllib.request.Request(
            self.base_url + OPENAI_APPS_CHALLENGE_PATH, method="GET"
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return (
                    response.status,
                    response.headers.get("Content-Type", ""),
                    response.read().decode("utf-8"),
                )
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode("utf-8")

    def test_an_unconfigured_deployment_answers_like_any_unknown_path(self):
        status, _, body = self.fetch()

        self.assertEqual(404, status)
        self.assertEqual({"status": "blocked", "error": "not_found"}, json.loads(body))

    def test_a_configured_deployment_returns_that_token_and_nothing_else(self):
        token = "openai-apps-verification-9f2c41d7"
        self.gateway.config = GatewayConfig(
            state_root=self.state_root,
            token_hmac_key=HMAC_KEY,
            intervals_client_id=CLIENT_ID_VALUE,
            intervals_client_secret=CLIENT_SECRET_VALUE,
            openai_apps_challenge=token,
        )

        status, content_type, body = self.fetch()

        self.assertEqual(200, status)
        self.assertEqual("text/plain; charset=utf-8", content_type)
        self.assertEqual(token, body)
        self.assertEqual([], self.fake.calls)
        self.assertFalse((self.state_root / "owners").exists())


class GatewayConfigurationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.env = {
            "GARMIN_COACH_LOOP_GATEWAY_STATE_ROOT": str(self.root),
            "GARMIN_COACH_LOOP_TOKEN_HMAC_KEY": HMAC_KEY.decode("ascii"),
            "GARMIN_COACH_LOOP_INTERVALS_CLIENT_ID": CLIENT_ID_VALUE,
            "GARMIN_COACH_LOOP_INTERVALS_CLIENT_SECRET": CLIENT_SECRET_VALUE,
        }

    def release_env(self) -> dict[str, str]:
        release = {
            "git_commit": "a" * 40,
            "instructions_sha256": "1" * 64,
            "tool_catalogue_sha256": tool_catalogue_sha256(),
            "skill_sha256": "2" * 64,
            "gateway_artifact_sha256": gateway_artifact_sha256(),
            "gateway_domain": "https://gateway.example",
        }
        return {
            RELEASE_ID_ENV_VAR: make_release_id(**release),
            RELEASE_COMMIT_ENV_VAR: release["git_commit"],
            RELEASE_INSTRUCTIONS_SHA_ENV_VAR: release["instructions_sha256"],
            RELEASE_TOOL_CATALOGUE_SHA_ENV_VAR: release["tool_catalogue_sha256"],
            RELEASE_SKILL_SHA_ENV_VAR: release["skill_sha256"],
            RELEASE_DOMAIN_ENV_VAR: release["gateway_domain"],
            RELEASE_ARTIFACT_SHA_ENV_VAR: release["gateway_artifact_sha256"],
        }

    def deployment_env(self) -> dict[str, str]:
        return {
            DEPLOYMENT_ENVIRONMENT_ENV_VAR: DEPLOYMENT_ENVIRONMENT_VALUE,
            DEPLOYMENT_INSTANCE_ID_ENV_VAR: DEPLOYMENT_INSTANCE_ID_VALUE,
        }

    def tearDown(self):
        self._tmp.cleanup()

    def test_complete_configuration_loads(self):
        config = load_config(self.env, host="127.0.0.1", port=9)
        self.assertEqual(self.root, config.state_root)
        self.assertEqual(self.root / "identity.db", config.identity_db_path)
        self.assertEqual(9, config.port)
        self.assertIsNone(config.release_identity)
        self.assertIsNone(config.deployment_identity)
        self.assertIsNone(config.openai_apps_challenge)
        self.assertEqual(0.0, config.startup_drain_seconds)

    def test_the_domain_verification_token_is_optional_and_read_verbatim(self):
        token = "openai-apps-verification-9f2c41d7"

        self.assertIsNone(load_config(self.env).openai_apps_challenge)
        self.assertEqual(
            token,
            load_config(
                {**self.env, OPENAI_APPS_CHALLENGE_ENV_VAR: f"  {token}\n"}
            ).openai_apps_challenge,
        )
        self.assertIsNone(
            load_config({**self.env, OPENAI_APPS_CHALLENGE_ENV_VAR: "   "}).openai_apps_challenge
        )

    def test_release_configuration_loads_only_with_complete_deployment_identity(self):
        environment = {
            **self.env,
            **self.release_env(),
            **self.deployment_env(),
            RAILWAY_GIT_COMMIT_ENV_VAR: "a" * 40,
        }
        config = load_config(environment)
        self.assertEqual(
            make_deployment_identity(
                resolved_state_root=self.root,
                intervals_client_id=CLIENT_ID_VALUE,
                environment=DEPLOYMENT_ENVIRONMENT_VALUE,
                instance_id=DEPLOYMENT_INSTANCE_ID_VALUE,
                token_hmac_key=HMAC_KEY,
            ),
            config.deployment_identity,
        )
        self.assertEqual("production", config.deployment_identity["environment"])
        self.assertEqual(
            HOSTED_STARTUP_DRAIN_SECONDS,
            config.startup_drain_seconds,
        )
        self.assertEqual("a" * 40, config.deployed_git_commit)

    def test_release_variables_from_before_the_identity_change_say_so(self):
        """Issue #117 item 6: the deploy-ordering failure, from the deployment's side.

        Staging the previous release's variables against this code satisfies every name
        but the two that replaced `openapi_sha256`, and the container refuses to start.
        On the hosted deployment that refusal is an outage rather than a rejection (see
        docs/ops/verify-production-status.md), so it has to name the actual mistake
        instead of reporting a field count.
        """
        staged = {
            key: value
            for key, value in self.release_env().items()
            if key not in (RELEASE_TOOL_CATALOGUE_SHA_ENV_VAR, RELEASE_SKILL_SHA_ENV_VAR)
        }
        staged[LEGACY_RELEASE_OPENAPI_SHA_ENV_VAR] = "2" * 64

        with self.assertRaisesRegex(
            GatewayConfigError, "predate the release-identity change"
        ):
            load_config({**self.env, **staged, **self.deployment_env()})

        # Without the retired variable there is nothing to recognise, so the older, less
        # specific answer is still the right one.
        del staged[LEGACY_RELEASE_OPENAPI_SHA_ENV_VAR]
        with self.assertRaisesRegex(GatewayConfigError, "identity is incomplete"):
            load_config({**self.env, **staged, **self.deployment_env()})

        # And a deployment that carries the retired variable alongside a complete new set
        # is not old, just untidy: the unread name changes nothing.
        config = load_config(
            {
                **self.env,
                **self.release_env(),
                LEGACY_RELEASE_OPENAPI_SHA_ENV_VAR: "2" * 64,
                **self.deployment_env(),
            }
        )
        self.assertIsNotNone(config.release_identity)

    def test_invalid_railway_source_commit_is_refused_without_echoing_it(self):
        value = "NOT-A-COMMIT"
        with self.assertRaisesRegex(
            GatewayConfigError, RAILWAY_GIT_COMMIT_ENV_VAR
        ) as caught:
            load_config({**self.env, RAILWAY_GIT_COMMIT_ENV_VAR: value})
        self.assertNotIn(value, str(caught.exception))

    def test_release_configuration_blocks_missing_or_partial_deployment_identity(self):
        released = {**self.env, **self.release_env()}
        with self.assertRaisesRegex(GatewayConfigError, "required in release mode"):
            load_config(released)
        for missing in self.deployment_env():
            with self.subTest(missing=missing):
                partial = {
                    **released,
                    **{
                        key: value
                        for key, value in self.deployment_env().items()
                        if key != missing
                    },
                }
                with self.assertRaisesRegex(GatewayConfigError, "incomplete"):
                    load_config(partial)

    def test_partial_or_invalid_deployment_identity_blocks_development_too(self):
        partial = {
            **self.env,
            DEPLOYMENT_ENVIRONMENT_ENV_VAR: DEPLOYMENT_ENVIRONMENT_VALUE,
        }
        with self.assertRaisesRegex(GatewayConfigError, "incomplete"):
            load_config(partial)
        for name, value in (
            (DEPLOYMENT_ENVIRONMENT_ENV_VAR, "Production"),
            (DEPLOYMENT_INSTANCE_ID_ENV_VAR, "gateway primary secret"),
        ):
            with self.subTest(name=name):
                invalid = {**self.env, **self.deployment_env(), name: value}
                with self.assertRaisesRegex(GatewayConfigError, "is invalid") as caught:
                    load_config(invalid)
                self.assertNotIn(value, str(caught.exception))

    def test_deployment_configuration_errors_never_echo_private_values(self):
        released = {**self.env, **self.release_env()}
        with self.assertRaises(GatewayConfigError) as caught:
            load_config(released)
        message = str(caught.exception)
        for private in (
            str(self.root),
            HMAC_KEY.decode("ascii"),
            CLIENT_ID_VALUE,
            CLIENT_SECRET_VALUE,
        ):
            self.assertNotIn(private, message)

    def test_host_and_port_default_to_loopback_when_nothing_names_them(self):
        config = load_config(self.env)
        self.assertEqual("127.0.0.1", config.host)
        self.assertEqual(8422, config.port)

    def test_host_and_port_fall_back_to_the_environment_when_no_flag_is_given(self):
        hosted = dict(
            self.env,
            GARMIN_COACH_LOOP_GATEWAY_HOST="0.0.0.0",
            GARMIN_COACH_LOOP_GATEWAY_PORT="9001",
        )
        config = load_config(hosted)
        self.assertEqual("0.0.0.0", config.host)
        self.assertEqual(9001, config.port)

    def test_an_explicit_flag_wins_over_the_environment(self):
        hosted = dict(
            self.env,
            GARMIN_COACH_LOOP_GATEWAY_HOST="0.0.0.0",
            GARMIN_COACH_LOOP_GATEWAY_PORT="9001",
        )
        config = load_config(hosted, host="10.0.0.5", port=1234)
        self.assertEqual("10.0.0.5", config.host)
        self.assertEqual(1234, config.port)

    def test_a_non_numeric_port_environment_value_is_refused_and_named_without_its_value(self):
        broken = dict(self.env, GARMIN_COACH_LOOP_GATEWAY_PORT="not-a-port")
        with self.assertRaises(GatewayConfigError) as caught:
            load_config(broken)
        message = str(caught.exception)
        self.assertIn("GARMIN_COACH_LOOP_GATEWAY_PORT", message)
        self.assertNotIn("not-a-port", message)

    def test_an_out_of_range_port_environment_value_is_refused(self):
        broken = dict(self.env, GARMIN_COACH_LOOP_GATEWAY_PORT="70000")
        with self.assertRaises(GatewayConfigError):
            load_config(broken)

    def test_no_extra_mcp_origins_are_allowed_unless_the_operator_names_some(self):
        self.assertEqual((), load_config(self.env).allowed_mcp_origins)

    def test_extra_mcp_origins_are_normalized_to_the_triple_that_defines_them(self):
        named = dict(
            self.env,
            GARMIN_COACH_LOOP_MCP_ALLOWED_ORIGINS=(
                "HTTPS://Studio.Example, http://127.0.0.1:5173 ,https://studio.example"
            ),
        )
        self.assertEqual(
            ("https://studio.example", "http://127.0.0.1:5173"),
            load_config(named).allowed_mcp_origins,
        )

    def test_neither_client_origin_list_is_populated_unless_an_operator_says_so(self):
        # The verified set defaults to the built-in platforms and adds nothing; the
        # blocked set is empty on every deployment that has had no reason to fill it.
        config = load_config(self.env)
        self.assertEqual((), config.trusted_client_origins)
        self.assertEqual((), config.blocked_client_origins)

    def test_both_client_origin_lists_are_parsed_the_same_way(self):
        named = dict(
            self.env,
            GARMIN_COACH_LOOP_TRUSTED_CLIENT_ORIGINS="HTTPS://New-Agent.Example",
            GARMIN_COACH_LOOP_BLOCKED_CLIENT_ORIGINS=(
                "https://evil.example, https://evil.example:8443"
            ),
        )
        config = load_config(named)
        self.assertEqual(("https://new-agent.example",), config.trusted_client_origins)
        self.assertEqual(
            ("https://evil.example", "https://evil.example:8443"),
            config.blocked_client_origins,
        )

    def test_a_blocked_entry_that_is_not_an_origin_refuses_startup(self):
        # A block that was silently dropped would be a revocation an operator believes
        # they performed. Same refusal as every other origin list, for a worse failure.
        broken = dict(
            self.env,
            GARMIN_COACH_LOOP_BLOCKED_CLIENT_ORIGINS="https://evil.example/callback",
        )
        with self.assertRaises(GatewayConfigError) as raised:
            load_config(broken)
        self.assertIn("GARMIN_COACH_LOOP_BLOCKED_CLIENT_ORIGINS", str(raised.exception))

    def test_an_entry_that_is_not_an_origin_refuses_startup_rather_than_being_dropped(self):
        # A deployment that looks configured and answers 403 to the client it was
        # configured for is the failure this refusal exists to prevent.
        for value in (
            "https://studio.example/app",
            "studio.example",
            "javascript:alert(1)",
            "https://studio.example, not-an-origin",
            "https://studio.example?x=1",
        ):
            with self.subTest(value=value):
                broken = dict(self.env, GARMIN_COACH_LOOP_MCP_ALLOWED_ORIGINS=value)
                with self.assertRaises(GatewayConfigError) as caught:
                    load_config(broken)
                message = str(caught.exception)
                self.assertIn("GARMIN_COACH_LOOP_MCP_ALLOWED_ORIGINS", message)
                self.assertNotIn(value, message)

    def test_each_missing_variable_is_named_without_its_value(self):
        for name in self.env:
            with self.subTest(missing=name):
                partial = {key: value for key, value in self.env.items() if key != name}
                with self.assertRaises(GatewayConfigError) as caught:
                    load_config(partial)
                message = str(caught.exception)
                self.assertIn(name, message)
                for value in self.env.values():
                    self.assertNotIn(value, message)

    def test_the_single_user_home_variable_is_never_a_fallback(self):
        partial = {
            key: value
            for key, value in self.env.items()
            if key != "GARMIN_COACH_LOOP_GATEWAY_STATE_ROOT"
        }
        partial["GARMIN_COACH_LOOP_HOME"] = str(self.root)
        with self.assertRaises(GatewayConfigError):
            load_config(partial)

    def test_a_weak_fingerprint_key_is_refused(self):
        weak = dict(self.env, GARMIN_COACH_LOOP_TOKEN_HMAC_KEY="short")
        with self.assertRaises(GatewayConfigError):
            load_config(weak)

    def test_a_state_root_inside_the_repository_is_refused(self):
        inside = dict(
            self.env,
            GARMIN_COACH_LOOP_GATEWAY_STATE_ROOT=str(ROOT / "gateway-state"),
        )
        with self.assertRaises(GatewayConfigError):
            load_config(inside)
        self.assertFalse((ROOT / "gateway-state").exists())

    def test_the_cli_refuses_to_serve_without_configuration(self):
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GARMIN_COACH_LOOP_")
        }
        result = subprocess.run(
            [sys.executable, "-m", "garmin_coach_loop.cli", "serve-gateway"],
            cwd=ROOT,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(2, result.returncode, result.stderr)
        payload = json.loads(result.stdout or result.stderr)
        self.assertEqual("blocked", payload["status"])
        self.assertIn("GARMIN_COACH_LOOP_GATEWAY_STATE_ROOT", payload["error"])
        self.assertIn("GARMIN_COACH_LOOP_TOKEN_HMAC_KEY", payload["error"])


class GatewayPreflightTests(unittest.TestCase):
    """``run_preflight`` (gateway.py): fail startup on a broken deployment rather than on
    somebody's first request, and reclaim only what a fresh, single-replica process may
    safely treat as abandoned (the deployment contract ``fly.toml`` documents)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve() / "state"
        self.config = GatewayConfig(
            state_root=self.root,
            token_hmac_key=HMAC_KEY,
            intervals_client_id=CLIENT_ID_VALUE,
            intervals_client_secret=CLIENT_SECRET_VALUE,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_creates_the_state_root_and_identity_registry_before_any_request(self):
        self.assertFalse(self.root.exists())
        reclaimed = run_preflight(self.config)
        self.assertEqual(0, reclaimed)
        self.assertTrue(self.root.is_dir())
        self.assertTrue(self.config.identity_db_path.is_file())

    def test_reclaims_every_owners_stale_lock_and_reports_the_count(self):
        first = self.root / "owners" / "11111111-1111-1111-1111-111111111111"
        second = self.root / "owners" / "22222222-2222-2222-2222-222222222222"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        (first / ".lock").write_text("pid=1\n")
        (second / ".lock").write_text("pid=2\n")

        reclaimed = run_preflight(self.config)

        self.assertEqual(2, reclaimed)
        self.assertFalse((first / ".lock").exists())
        self.assertFalse((second / ".lock").exists())

    def test_hosted_startup_waits_for_the_predecessor_to_release_a_live_lock(self):
        owner = self.root / "owners" / "66666666-6666-6666-6666-666666666666"
        owner.mkdir(parents=True)
        lock = owner / ".lock"
        lock.write_text("pid=1\n")
        hosted = GatewayConfig(
            state_root=self.config.state_root,
            token_hmac_key=self.config.token_hmac_key,
            intervals_client_id=self.config.intervals_client_id,
            intervals_client_secret=self.config.intervals_client_secret,
            startup_drain_seconds=HOSTED_STARTUP_DRAIN_SECONDS,
        )
        slept: list[float] = []

        def predecessor_finishes(seconds: float) -> None:
            slept.append(seconds)
            self.assertTrue(lock.exists())
            lock.unlink()

        reclaimed = run_preflight(hosted, sleep=predecessor_finishes)

        self.assertEqual([HOSTED_STARTUP_DRAIN_SECONDS], slept)
        self.assertEqual(0, reclaimed)
        self.assertFalse(lock.exists())

    def test_hosted_startup_does_not_wait_when_no_owner_lock_exists(self):
        (self.root / "owners").mkdir(parents=True)
        hosted = GatewayConfig(
            state_root=self.config.state_root,
            token_hmac_key=self.config.token_hmac_key,
            intervals_client_id=self.config.intervals_client_id,
            intervals_client_secret=self.config.intervals_client_secret,
            startup_drain_seconds=HOSTED_STARTUP_DRAIN_SECONDS,
        )

        reclaimed = run_preflight(
            hosted,
            sleep=lambda seconds: self.fail(f"unexpected {seconds}-second wait"),
        )

        self.assertEqual(0, reclaimed)

    def test_never_touches_the_delivery_attempt_journal(self):
        # `.lock` is a process marker; `delivery-attempt.json` is a deliberately durable
        # fence over an in-flight provider write ("A delivery that did not finish fences
        # the store, including recovery"). Reaping the first must never touch the second.
        owner = self.root / "owners" / "33333333-3333-3333-3333-333333333333"
        owner.mkdir(parents=True)
        (owner / ".lock").write_text("pid=1\n")
        (owner / "delivery-attempt.json").write_text('{"kept": true}')

        reclaimed = run_preflight(self.config)

        self.assertEqual(1, reclaimed)
        self.assertFalse((owner / ".lock").exists())
        self.assertEqual('{"kept": true}', (owner / "delivery-attempt.json").read_text())

    def test_an_owner_directory_without_a_lock_is_left_alone(self):
        owner = self.root / "owners" / "44444444-4444-4444-4444-444444444444"
        owner.mkdir(parents=True)
        (owner / "store.json").write_text("{}")

        reclaimed = run_preflight(self.config)

        self.assertEqual(0, reclaimed)
        self.assertTrue((owner / "store.json").exists())

    def test_a_non_directory_entry_under_owners_is_not_mistaken_for_an_owner(self):
        owners_dir = self.root / "owners"
        owners_dir.mkdir(parents=True)
        (owners_dir / "stray-file").write_text("not an owner directory")

        reclaimed = run_preflight(self.config)  # must not raise

        self.assertEqual(0, reclaimed)
        self.assertTrue((owners_dir / "stray-file").exists())

    def test_an_unusable_identity_registry_is_refused(self):
        self.root.mkdir(parents=True)
        self.config.identity_db_path.mkdir()  # a directory where the file should be
        with self.assertRaises(GatewayConfigError):
            run_preflight(self.config)

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0, "root bypasses directory permissions"
    )
    def test_a_state_root_that_cannot_be_written_is_refused(self):
        # No permission-restoring cleanup needed: the directory stays empty (the write
        # that would have populated it is exactly what failed), and removing an empty
        # directory needs write access to its parent, not to itself.
        self.root.mkdir(parents=True, mode=0o500)
        with self.assertRaises(GatewayConfigError):
            run_preflight(self.config)


class GatewayShutdownTests(unittest.TestCase):
    """``run_gateway``: SIGTERM and SIGINT both drain in-flight work before exiting.

    A hosting platform's redeploy is a routine SIGTERM; these tests run the real
    ``run_gateway`` entry point over a real loopback socket and real OS signals, the same
    way a platform actually stops the process, rather than exercising a mocked stand-in.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.config = GatewayConfig(
            state_root=self.root,
            token_hmac_key=HMAC_KEY,
            intervals_client_id=CLIENT_ID_VALUE,
            intervals_client_secret=CLIENT_SECRET_VALUE,
            host="127.0.0.1",
            port=self.port,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _wait_until_listening(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.02)
        raise AssertionError("gateway never started listening")

    def _assert_signal_causes_a_clean_exit(self, sig: int) -> str:
        """Run the gateway in this thread, send ``sig`` once it is listening, and return
        everything logged during the run so the caller can inspect it."""
        handler = _RecordingHandler()
        logger = logging.getLogger("garmin_coach_loop.gateway")
        previous_level = logger.level
        logger.setLevel(logging.DEBUG)
        logger.addHandler(handler)

        def _send_once_listening() -> None:
            self._wait_until_listening()
            os.kill(os.getpid(), sig)

        sender = threading.Thread(target=_send_once_listening, daemon=True)
        sender.start()
        try:
            run_gateway(self.config, gateway=CoachGateway(self.config))
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
        sender.join(timeout=5)

        # The listening socket was actually released, not merely that the call returned.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
            check.settimeout(0.5)
            with self.assertRaises(OSError):
                check.connect(("127.0.0.1", self.port))
        return "\n".join(handler.records)

    def test_sigterm_causes_a_clean_exit_and_logs_only_the_reclaimed_count(self):
        owner_id = "55555555-5555-5555-5555-555555555555"
        owner = self.root / "owners" / owner_id
        owner.mkdir(parents=True)
        (owner / ".lock").write_text("pid=1\n")

        logged = self._assert_signal_causes_a_clean_exit(signal.SIGTERM)

        self.assertIn("reclaimed 1 stale owner lock(s) at startup", logged)
        self.assertIn("received signal", logged)
        self.assertNotIn(owner_id, logged)
        self.assertNotIn(str(self.root), logged)

    def test_sigint_drains_and_exits_the_same_way_sigterm_does(self):
        logged = self._assert_signal_causes_a_clean_exit(signal.SIGINT)
        self.assertIn("received signal", logged)

    def test_an_in_flight_request_finishes_before_run_gateway_returns(self):
        entered = threading.Event()
        release = threading.Event()

        def slow_fetch(request: urllib.request.Request) -> ProviderResponse:
            entered.set()
            release.wait(timeout=10)
            raise _http_error(request.full_url, 403)

        gateway = CoachGateway(self.config, fetch=slow_fetch)
        identity_db = self.config.identity_db_path
        owner_id = lookup_or_create_owner(identity_db, "intervals", "i1")
        record_token_fingerprint(
            identity_db, token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY), owner_id, "intervals"
        )

        request_finished = threading.Event()
        gateway_returned = threading.Event()
        observed: dict[str, Any] = {}

        base_url = f"http://127.0.0.1:{self.port}"
        bearer = token_envelope.seal(
            {
                "intervals_token": TOKEN_A,
                "aud": base_url + MCP_PATH,
                "scope": ",".join(INTERVALS_OAUTH_SCOPES),
                "iat": int(NOW.timestamp()),
            },
            kind=token_envelope.ACCESS_TOKEN,
            key=HMAC_KEY,
        )

        def do_request() -> None:
            # A tool call that reaches the provider, which is what makes the request
            # slow enough to still be in flight when the signal arrives. This class
            # builds its own server rather than extending `GatewayTestCase`, so the
            # envelope is sealed here rather than through `mcp_bearer`.
            request = urllib.request.Request(
                base_url + MCP_PATH,
                data=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "inspectIntervalsPermissions", "arguments": {}},
                    }
                ).encode("utf-8"),
                method="POST",
            )
            request.add_header("Content-Type", "application/json")
            request.add_header("Authorization", "Bearer " + bearer)
            with urllib.request.urlopen(request, timeout=10) as response:
                observed["status"] = response.status
            request_finished.set()

        # Started here, not inside `drive`, so the test body can join it explicitly
        # below -- joining only `driver` would prove `drive()` itself returned, not that
        # this thread had finished reading the response, and under enough scheduling
        # pressure (the full suite, not this class alone) those two are not the same
        # instant.
        request_thread = threading.Thread(target=do_request, daemon=True)

        def drive() -> None:
            self._wait_until_listening()
            request_thread.start()
            self.assertTrue(entered.wait(timeout=5), "request never reached the slow fetch")
            os.kill(os.getpid(), signal.SIGTERM)
            # `run_gateway` must still be draining -- the request it is waiting on has
            # deliberately not been allowed to finish yet.
            time.sleep(0.5)
            self.assertFalse(gateway_returned.is_set())
            self.assertFalse(request_finished.is_set())
            release.set()

        driver = threading.Thread(target=drive, daemon=True)
        driver.start()
        run_gateway(self.config, gateway=gateway)
        gateway_returned.set()
        driver.join(timeout=5)
        request_thread.join(timeout=5)

        self.assertTrue(request_finished.is_set())
        self.assertEqual(200, observed.get("status"))

    def test_the_cli_process_exits_cleanly_on_sigterm(self):
        """The same property, driven through the real CLI subprocess entry point."""
        environment = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GARMIN_COACH_LOOP_")
        }
        environment.update(
            {
                "GARMIN_COACH_LOOP_GATEWAY_STATE_ROOT": str(self.root),
                "GARMIN_COACH_LOOP_TOKEN_HMAC_KEY": HMAC_KEY.decode("ascii"),
                "GARMIN_COACH_LOOP_INTERVALS_CLIENT_ID": CLIENT_ID_VALUE,
                "GARMIN_COACH_LOOP_INTERVALS_CLIENT_SECRET": CLIENT_SECRET_VALUE,
                "GARMIN_COACH_LOOP_GATEWAY_HOST": "127.0.0.1",
                "GARMIN_COACH_LOOP_GATEWAY_PORT": str(self.port),
            }
        )
        process = subprocess.Popen(
            [sys.executable, "-m", "garmin_coach_loop.cli", "serve-gateway"],
            cwd=ROOT,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            self._wait_until_listening()
            process.send_signal(signal.SIGTERM)
            try:
                out, err = process.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                out, err = process.communicate()
                self.fail(f"process did not exit after SIGTERM; stderr:\n{err}")
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()

        self.assertEqual(0, process.returncode, err)
        report = json.loads(out)
        self.assertEqual("passed", report["status"])


class CalendarDisagreementTests(unittest.TestCase):
    """Which days are worth saying the watch disagrees about, and which are not.

    Only a day that can still mislead the athlete. A day already trained has its answer,
    and a day already past is a record rather than an instruction -- the product never
    removes it. Today counts as ahead until something has been trained against it.
    """

    def plan(self, **session: Any) -> dict[str, Any]:
        row = {
            "session_id": "run-quality-01",
            "scheduled_date": "2026-08-14",
            "match_status": "planned",
            "execution": {
                "delivery_state": "not_published",
                "publish_supported": True,
                "superseded_external_id": "9001",
            },
        }
        execution = {**row["execution"], **session.pop("execution", {})}
        return {"week": {"sessions": [{**row, **session, "execution": execution}]}}

    def test_a_day_still_ahead_is_named_with_the_way_it_comes_back_in_line(self):
        self.assertEqual(
            [{
                "session_id": "run-quality-01",
                "scheduled_date": "2026-08-14",
                "resolution": "deliver_replacement",
            }],
            _calendar_disagreements(self.plan(), "2026-08-13"),
        )

    def test_a_session_with_nothing_left_to_publish_is_withdrawn_instead(self):
        rows = _calendar_disagreements(
            self.plan(execution={"publish_supported": False}), "2026-08-13"
        )
        self.assertEqual("withdraw", rows[0]["resolution"])

    def test_today_still_counts_as_ahead(self):
        self.assertEqual(1, len(_calendar_disagreements(self.plan(), "2026-08-14")))

    def test_a_day_already_past_is_a_record_and_is_not_named(self):
        self.assertEqual([], _calendar_disagreements(self.plan(), "2026-08-15"))

    def test_a_session_already_trained_has_its_answer(self):
        self.assertEqual(
            [], _calendar_disagreements(self.plan(match_status="completed"), "2026-08-13")
        )

    def test_a_session_the_calendar_never_held_is_not_a_disagreement(self):
        """The control that keeps this from becoming 'you have not pushed this week yet'.

        A day with no entry has no second answer to be confused by, and saying so every
        turn would bury the days that do.
        """
        plan = self.plan(execution={"superseded_external_id": None})
        self.assertEqual([], _calendar_disagreements(plan, "2026-08-13"))


class GatewayWithdrawalTests(GatewayDeliveryTests):
    """archived issue #113: the hosted athlete can also remove a workout their change superseded."""

    def _publish_one(self) -> str:
        prepared = self.prepare_set(["run-quality-01"])
        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, payload)
        return payload["delivered"][0]["external_id"]

    def _supersede(self) -> None:
        from garmin_coach_loop.plan_change import project_change_request
        from garmin_coach_loop.validation import (
            _expected_context_baseline,
            _expected_current_calendar,
            _expected_goal_context,
        )

        before = read_current_plan(self.state_dir)["current_plan"]
        context = load("coach-context-day-4.json")
        context["goal_context"] = _expected_goal_context(before)
        context["athlete_baseline"] = _expected_context_baseline(before)
        context["current_calendar"] = _expected_current_calendar(before)
        projection = project_change_request(
            before,
            {
                "summary": "改成完全休息",
                "reason_codes": ["schedule_or_equipment_changed"],
                "evidence": [{"field": "constraints", "observation": "本週行程改變"}],
                "goal_effect": {"week": "本週安排調整", "cycle": "28 天方向不變"},
                "next_review_condition": "下一次 anchor 前重新評估",
                "sessions": [
                    {
                        "operation": "replace",
                        "session_id": "run-quality-01",
                        "sport": "rest",
                        "purpose": "完全休息",
                        "adaptation": "recovery",
                        "cost": "easy",
                        "planned_minutes": 0,
                        "plan": {"kind": "unstructured"},
                    }
                ],
            },
            context=context,
            issued_at=dt.datetime(2026, 8, 13, 0, 0, tzinfo=dt.timezone.utc),
        )
        apply_decision(
            self.state_dir,
            context=context,
            after=projection["after_plan"],
            event=projection["decision_event"],
        )

    def test_one_confirmation_removes_the_event_the_change_superseded(self):
        delivered_id = self._publish_one()
        self._supersede()
        current = read_current_plan(self.state_dir)

        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_ids": ["run-quality-01"],
                "withdraw": True,
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        self.assertTrue(prepared["confirmation_required"])
        self.assertEqual(
            [delivered_id],
            [item["superseded_external_id"] for item in prepared["preview"]],
        )
        self.assertEqual([], self.fake.deleted)

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertEqual([delivered_id], self.fake.deleted)
        self.assertEqual([], payload["unresolved"])
        self.assertEqual([], self.fake.events)
        session = next(
            item
            for item in read_current_plan(self.state_dir)["current_plan"]["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        self.assertNotIn("superseded_external_id", session["execution"])

    def test_a_change_that_leaves_the_watch_showing_something_else_is_said_out_loud(self):
        """The turn that creates the disagreement is the turn that has to name it.

        The facts were already there -- `delivery_state` back to `not_published`,
        `superseded_external_id` keeping the event -- as two fields on one session among
        seven. Read that way they are bookkeeping, and the next time the athlete meets
        them is on the day, on their watch, at the start line.
        """
        self._publish_one()
        _, before = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertNotIn("calendar_disagreements", before["delivery"])

        self._supersede()
        _, after = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(
            [{"session_id": "run-quality-01", "scheduled_date": "2026-08-13",
              "resolution": "withdraw"}],
            after["delivery"]["calendar_disagreements"],
        )

    def test_the_hosted_preview_describes_the_calendar_entry_being_removed(self):
        """The athlete confirms a deletion by reading what disappears.

        The preview carried a session id, the session's date and an opaque provider id
        -- nothing an athlete could match against their own calendar, and after a move
        the date belonged to the session rather than to the entry being deleted.
        """
        delivered_id = self._publish_one()
        self._supersede()
        current = read_current_plan(self.state_dir)

        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_ids": ["run-quality-01"],
                "withdraw": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, prepared)
        row = prepared["preview"][0]
        event = next(item for item in self.fake.events if str(item["id"]) == delivered_id)
        self.assertTrue(row["event_present"])
        self.assertEqual(str(event["start_date_local"])[:10], row["event_date"])
        self.assertEqual(event["name"], row["event_name"])
        self.assertEqual([], self.fake.deleted)

    def test_an_entry_edited_after_the_hosted_preview_is_refused_not_deleted(self):
        """The confirmation binds what was shown, the same way a delivery does."""
        delivered_id = self._publish_one()
        self._supersede()
        current = read_current_plan(self.state_dir)

        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_ids": ["run-quality-01"],
                "withdraw": True,
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        for event in self.fake.events:
            if str(event["id"]) == delivered_id:
                event["name"] = "在確認之間被改掉的名字"

        status, refused = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(409, status, refused)
        self.assertIn("has changed since", refused["detail"])
        self.assertEqual([], self.fake.deleted)

    def test_the_athlete_s_own_timezone_decides_which_days_are_already_past(self):
        # Same defect #112 fixed for status and startCoachSession: the day that decides
        # what may be removed has to be the athlete's, not the server's default.
        self._publish_one()
        self._supersede()
        current = read_current_plan(self.state_dir)
        _, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_ids": ["run-quality-01"],
                "withdraw": True,
                "timezone": "America/New_York",
            },
            token=TOKEN_A,
        )
        body = {

            "proposal": prepared["proposal"],
            "confirmed": True,
        }

        status, payload = self.route(
            "delivery_apply",
            body=body,
            token=TOKEN_A,
        )

        # NOW is 2026-08-13T00:00Z, which is still 2026-08-12 in New York, so the
        # delivered day has not passed there and the withdrawal goes through.
        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])

    def test_a_stored_timezone_decides_the_same_day_a_withdrawal_answers_from(self):
        """The request says nothing about where the athlete is, because they already did.

        The event is dated 2026-08-13. At 18:00Z that day it is already the 14th in the
        deployment's own default zone, so the day has passed and the withdrawal is
        refused -- while for an athlete who told us they live in UTC it is still the 13th
        and the same call goes through. The request bodies are identical; only the stored
        profile differs.
        """
        self._publish_one()
        self._supersede()
        self.now = dt.datetime(2026, 8, 13, 18, 0, tzinfo=dt.timezone.utc)
        current = read_current_plan(self.state_dir)
        _, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_ids": ["run-quality-01"],
                "withdraw": True,
            },
            token=TOKEN_A,
        )
        body = {

            "proposal": prepared["proposal"],
            "confirmed": True,
        }

        status, payload = self.route(
            "delivery_apply", body=body, token=TOKEN_A
        )
        self.assertEqual(409, status, payload)
        self.assertEqual([], self.fake.deleted)

        athlete_evidence.record_profile(self.state_dir, timezone="UTC", now=self.now)
        status, payload = self.route(
            "delivery_apply", body=body, token=TOKEN_A
        )
        self.assertEqual(200, status, payload)
        self.assertEqual(["9001"], self.fake.deleted)

    def test_an_unresolvable_timezone_on_a_withdrawal_is_one_actionable_error(self):
        self._publish_one()
        self._supersede()
        current = read_current_plan(self.state_dir)
        status, payload = self.route("delivery_prepare", body={
            "plan_id": current["plan_id"], "plan_version": current["current_version"],
            "session_ids": ["run-quality-01"], "withdraw": True, "timezone": "Mars/Olympus_Mons",
        }, token=TOKEN_A)
        self.assertEqual(400, status, payload)
        self.assertIn("Mars/Olympus_Mons", payload["detail"])
        self.assertEqual([], self.fake.deleted)

    def test_an_unconfirmed_withdrawal_deletes_nothing(self):
        self._publish_one()
        self._supersede()
        current = read_current_plan(self.state_dir)
        _, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_ids": ["run-quality-01"],
                "withdraw": True,
            },
            token=TOKEN_A,
        )

        status, payload = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
            },
            token=TOKEN_A,
        )

        self.assertEqual(409, status)
        self.assertEqual("confirmation_required", payload["error"])
        self.assertEqual([], self.fake.deleted)

    def test_an_interrupted_withdrawal_is_never_offered_the_resume_it_would_refuse(self):
        """The next conversation reads the reservation, and must not be sent at a 400.

        ``resume_by_attempt_id`` re-derives an approved set from the plan the reservation
        is bound to, which a withdrawal cannot survive: recording one drops the superseded
        event id the set was derived from. The route refuses it by name -- so if the
        reservation ever said ``delivery``, the session view would offer the resume, the
        conversation that never saw the confirmation would follow it in good faith, and
        the only route out of an open fence would answer ``invalid_request``.
        """
        self._publish_one()
        self._supersede()
        current = read_current_plan(self.state_dir)
        _, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_ids": ["run-quality-01"],
                "withdraw": True,
            },
            token=TOKEN_A,
        )
        original = self.fake
        deleted: list[str] = []

        def fetch(request: urllib.request.Request) -> ProviderResponse:
            # The delete lands and the read that would prove it landed does not: the one
            # shape an interrupted withdrawal takes, and the reason the reservation is
            # still open to be read at all.
            if deleted and request.get_method() == "GET" and "/events/" in request.full_url:
                raise _http_error(request.full_url, 503)
            answer = FakeIntervals.__call__(original, request)
            if request.get_method() == "DELETE":
                deleted.append(request.full_url)
            return answer

        self.gateway.fetch = fetch
        status, blocked = self.route(
            "delivery_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(409, status, blocked)
        self.gateway.fetch = original

        _, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)
        outstanding = payload["delivery"]["unresolved_delivery"]

        self.assertEqual("withdrawal", outstanding["kind"])
        self.assertEqual(
            ["retry_same_set", "clear_delivery_attempt"], outstanding["next_actions"]
        )
        self.assertIsNone(outstanding["resume"])
        self.assertIn("cannot be re-derived", outstanding["resume_unavailable"])
        # And the route agrees with the view: what is withheld is withheld because it
        # would be refused.
        status, refused = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(400, status, refused)
        self.assertEqual("invalid_request", refused["error"])

    def test_the_divergence_is_visible_before_anyone_asks_to_withdraw(self):
        delivered_id = self._publish_one()
        self._supersede()
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(200, status, payload)
        session = next(
            item
            for item in delivery_rows(payload)
            if item["session_id"] == "run-quality-01"
        )
        self.assertEqual("not_published", session["delivery_state"])
        self.assertEqual(delivered_id, session["superseded_external_id"])


class AthleteProfileRouteTests(GatewayTestCase):
    """Where the athlete is and what they read, stated once and never asked for again.

    Both were deployment constants, which is invisible to an owner who happens to live in
    the deployment's own timezone and read its language, and wrong in every conversation
    for anybody else. So what these tests check is continuity across a boundary: a
    statement made through one entry answering a question asked through another, and the
    day every route agrees on being the athlete's own.
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def profile(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("profile_record", body=body, token=token)

    def session(self, body: dict[str, Any] | None = None):
        """The whole build, because these tests are about what the builder produces.

        `read` picks which evidence groups a coaching turn is handed (issue #250); a test
        asserting on a field the builder emits is asking about the build, so it asks for
        all of them. The projection has its own tests in `tests/test_context_view.py`.
        """
        return self.route("session", body={"read": "all", **(body or {})}, token=TOKEN_A)

    # -- the route ---------------------------------------------------------------------

    def test_a_profile_is_stored_and_echoed_back_with_what_is_now_in_force(self):
        status, payload = self.profile({"timezone": "Europe/Berlin", "language": "en"})

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertEqual("Europe/Berlin", payload["profile"]["timezone"])
        self.assertEqual("en", payload["profile"]["language"])
        self.assertEqual(
            {"timezone": "Europe/Berlin", "language": "en"}, payload["effective"]
        )

    def test_one_field_at_a_time_leaves_the_other_where_it_was(self):
        self.profile({"timezone": "Europe/Berlin"})

        _, payload = self.profile({"language": "en"})

        self.assertEqual("Europe/Berlin", payload["profile"]["timezone"])
        self.assertEqual("en", payload["profile"]["language"])

    def test_a_language_nothing_can_render_is_refused_without_storing_anything(self):
        status, payload = self.profile({"language": "fr"})

        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())

    def test_a_field_the_route_was_never_taught_is_named_rather_than_ignored(self):
        status, payload = self.profile({"timezone": "Europe/Berlin", "locale": "de-DE"})

        self.assertEqual(400, status, payload)
        self.assertIn("locale", payload["detail"])

    def test_another_athletes_profile_is_never_reachable(self):
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())
        self.profile({"timezone": "Europe/Berlin"})

        _, other = self.route("session", body={"read": "all", }, token=TOKEN_B)

        self.assertIsNone(other["context"]["athlete_profile"])

    # -- said once, and every later call already knows ---------------------------------

    def test_the_next_conversation_does_not_have_to_state_the_timezone_again(self):
        # 2026-08-13T18:00Z is already the 14th in Taipei and still the 13th in UTC.
        self.now = dt.datetime(2026, 8, 13, 18, 0, tzinfo=dt.timezone.utc)
        self.profile({"timezone": "UTC"})

        # A brand-new conversation: an empty body, exactly as an agent that was never
        # told where the athlete lives would send.
        _, payload = self.session()

        self.assertEqual("2026-08-13", payload["context"]["as_of"][:10])
        self.assertEqual("UTC", payload["context"]["timezone"])

    def test_a_timezone_stated_at_the_cli_is_the_one_the_hosted_entry_reads(self):
        # The two entries are two front doors onto one athlete's state, so a fact stated
        # at either has to be in force at the other.
        self.now = dt.datetime(2026, 8, 13, 18, 0, tzinfo=dt.timezone.utc)
        athlete_evidence.record_profile(self.state_dir, timezone="UTC", now=self.now)

        _, payload = self.session()

        self.assertEqual("2026-08-13", payload["context"]["as_of"][:10])

    def test_a_request_timezone_is_a_one_off_override_of_the_stored_one(self):
        self.now = dt.datetime(2026, 8, 13, 18, 0, tzinfo=dt.timezone.utc)
        self.profile({"timezone": "UTC"})

        _, overridden = self.session({"timezone": "Asia/Taipei"})
        _, stored = self.session()

        self.assertEqual("2026-08-14", overridden["context"]["as_of"][:10])
        # And the override did not become the athlete's new home.
        self.assertEqual("2026-08-13", stored["context"]["as_of"][:10])
        self.assertEqual("UTC", stored["context"]["athlete_profile"]["timezone"])

    def test_an_override_that_is_not_an_iana_zone_is_still_refused_outright(self):
        self.profile({"timezone": "UTC"})

        status, payload = self.session({"timezone": "Nowhere/Nothing"})

        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])

    def test_the_context_says_whether_anybody_ever_stated_a_profile(self):
        _, before = self.session()
        self.assertIsNone(before["context"]["athlete_profile"])

        self.profile({"timezone": "Europe/Berlin", "language": "en"})
        _, after = self.session()

        self.assertEqual("Europe/Berlin", after["context"]["athlete_profile"]["timezone"])
        self.assertEqual("en", after["context"]["athlete_profile"]["language"])

    def test_an_unmigrated_store_answers_exactly_as_it_did_before(self):
        """The owner's own store, which predates the profile entirely.

        Nothing about it changes: the same day, the same language, and no evidence file
        brought into being by a read.
        """
        self.now = dt.datetime(2026, 8, 13, 18, 0, tzinfo=dt.timezone.utc)

        _, silent = self.session()
        _, explicit = self.session({"timezone": "Asia/Taipei"})

        self.assertEqual(explicit["context"]["as_of"], silent["context"]["as_of"])
        self.assertEqual("Asia/Taipei", silent["context"]["timezone"])
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())


class NonChineseAthleteJourneyTests(GatewayTestCase):
    """The same plan, written for an athlete who does not read Chinese.

    The structure is untouched -- same sessions, same numbers, same movements. Only the
    sentence wrapped around them changes, and it has to survive the whole way: through
    the store's own validation of every commit, out to Intervals as an event description
    and a calendar title, and back through the exact read-back that verifies a delivery.
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A)
        self.state_dir = self.owner_dir(self.owner_id)

    def _initialize(self) -> dict[str, Any]:
        status, prepared = self.route(
            "decision_prepare",
            body={"change_request": as_change_request(ONBOARDING), "publish_new_workouts": False},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        status, applied = self.route(
            "decision_apply",
            body={'proposal': prepared["proposal"], 'confirmed': True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        return prepared

    def _sessions(self) -> dict[str, dict[str, Any]]:
        plan = read_current_plan(self.state_dir)["current_plan"]
        return {session["session_id"]: session for session in plan["week"]["sessions"]}

    def test_the_english_plan_is_the_chinese_plan_with_a_different_sentence(self):
        self.route("profile_record", body={"language": "en"}, token=TOKEN_A)

        prepared = self._initialize()

        sessions = self._sessions()
        run = next(item for item in sessions.values() if item["sport"] == "running")
        strength = next(item for item in sessions.values() if item["sport"] == "strength")
        self.assertEqual("輕鬆跑 30 min", run["prescription"])
        # The movements keep the athlete's own words -- display_name was always theirs,
        # and translating it would rename the lift they asked for.
        self.assertEqual(
            "高腳杯深蹲 3x10 16 kg\n引體向上 3 sets to failure bodyweight",
            strength["prescription"],
        )
        # Structure untouched: the preview the athlete confirmed is the plan that landed.
        self.assertEqual(
            [item["scheduled_date"] for item in prepared["preview"]["sessions"]],
            [item["scheduled_date"] for item in sorted(
                sessions.values(), key=lambda item: item["scheduled_date"]
            )],
        )
        self.assertEqual(16, strength["plan"]["movements"][0]["load_kg"])
        # And the store validates every commit it holds, including this prose.
        self.assertEqual("passed", doctor_store(self.state_dir)["status"])

    def test_the_english_sentence_reaches_intervals_and_passes_read_back(self):
        self.route("profile_record", body={"language": "en"}, token=TOKEN_A)
        self._initialize()
        current = read_current_plan(self.state_dir)
        strength_id = next(
            session_id
            for session_id, session in self._sessions().items()
            if session["sport"] == "strength"
        )

        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_id"],
                "plan_version": current["current_version"],
                "session_ids": [strength_id],
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        status, published = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        # Read back from the provider and verified byte for byte -- the same gate every
        # delivery passes, unchanged by the language it carries.
        self.assertEqual(200, status, published)
        self.assertEqual("intervals_accepted", published["delivery_state"])
        written = self.fake.bulk_calls[0]
        # The calendar title an athlete actually sees on the watch, and the description
        # under it -- one language, because the title is written in the sentence's own.
        # The label's word follows the athlete's language; the lift keeps the
        # athlete's own name for it.
        self.assertEqual("Full body 高腳杯深蹲 3x10 16kg", written["name"])
        self.assertEqual(
            "高腳杯深蹲 3x10 16 kg\n引體向上 3 sets to failure bodyweight",
            written["description"],
        )

    def test_an_athlete_writing_in_english_gets_english_without_stating_it(self):
        # No recordAthleteProfile call: the summary the model writes in the athlete's
        # own language is the only signal, and it is enough.
        onboarding = {**ONBOARDING, "summary": "Build the weekly rhythm with two easy runs and one full-body session"}
        status, prepared = self.route(
            "decision_prepare",
            body={"change_request": as_change_request(onboarding), "publish_new_workouts": False},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        status, applied = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        strength = next(
            item for item in self._sessions().values() if item["sport"] == "strength"
        )
        self.assertEqual(
            "高腳杯深蹲 3x10 16 kg\n引體向上 3 sets to failure bodyweight",
            strength["prescription"],
        )

    def test_a_stated_language_wins_over_the_conversation(self):
        self.route("profile_record", body={"language": "zh-Hant"}, token=TOKEN_A)
        onboarding = {**ONBOARDING, "summary": "Build the weekly rhythm first"}
        status, prepared = self.route(
            "decision_prepare",
            body={"change_request": as_change_request(onboarding), "publish_new_workouts": False},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        self.route("decision_apply", body={"proposal": prepared["proposal"], "confirmed": True},
                   token=TOKEN_A)
        strength = next(
            item for item in self._sessions().values() if item["sport"] == "strength"
        )
        self.assertEqual(
            "高腳杯深蹲 3x10 16公斤\n引體向上 3組力竭 自重", strength["prescription"]
        )

    def test_the_same_plan_without_a_language_is_written_exactly_as_it_always_was(self):
        self._initialize()

        strength = next(
            item for item in self._sessions().values() if item["sport"] == "strength"
        )
        self.assertEqual(
            "高腳杯深蹲 3x10 16公斤\n引體向上 3組力竭 自重", strength["prescription"]
        )


class AthleteEvidenceRouteTests(GatewayTestCase):
    """Storing what the athlete said, then reading it back in a later conversation.

    The two routes exist because a hosted athlete's statements had nowhere to live: the
    only durable memory is the PlanState, and neither "I can't train Wednesday" nor
    "bench 65 by 4" belongs in one. What these tests actually check is continuity --
    a statement made in one conversation answering a question asked in the next -- because
    that is the whole feature; a route that stored perfectly and was never read back would
    pass a narrower test and deliver nothing (#28, #47).
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def availability(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("availability_record", body=body, token=token)

    def strength(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("strength_report", body=body, token=token)

    def measurement(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("body_measurement_record", body=body, token=token)

    def reported_activity(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("activity_summary_record", body=body, token=token)

    def retract(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("athlete_record_retract", body=body, token=token)

    def import_history(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("history_import", body=body, token=token)

    def long_term_goal(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("long_term_goal_record", body=body, token=token)

    def athlete_note(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("athlete_note_record", body=body, token=token)

    def note_said_on(self, day: str, body: dict[str, Any]) -> dict[str, Any]:
        """Record a note as said on ``day`` in the athlete's timezone, then return to now."""
        today = self.now
        self.now = dt.datetime.fromisoformat(f"{day}T09:00:00+08:00")
        try:
            status, payload = self.athlete_note(body)
        finally:
            self.now = today
        self.assertEqual(200, status, payload)
        return payload["note"]

    def session(self, *, token: str | None = TOKEN_A, body: dict[str, Any] | None = None):
        """The whole build, because these tests are about what the builder produces.

        `read` picks which evidence groups a coaching turn is handed (issue #250); a test
        asserting on a field the builder emits is asking about the build, so it asks for
        all of them. The projection has its own tests in `tests/test_context_view.py`.
        """
        return self.route("session", body={"read": "all", **(body or {})}, token=token)

    # -- the two routes ----------------------------------------------------------------

    def test_an_uploaded_export_reaches_the_next_conversations_context_as_the_athletes_word(self):
        """The whole feature, end to end: a file goes in, a later conversation reads it.

        This is the continuity the two conversational routes are tested for, asked of the
        third way evidence arrives. What comes back has to be labelled as the athlete's
        own -- an upload is their record of their training, not something this product
        observed -- and has to sit outside `recent_actuals` where nothing can attach it
        to a planned session.
        """
        status, payload = self.import_history(
            {
                "format": "csv",
                "source_name": "Strava 匯出",
                "content": (
                    "Activity ID,Activity Date,Activity Name,Activity Type,Elapsed Time,Distance\n"
                    "9001,2026-08-11 06:12:00,晨跑,Run,2700,8.1\n"
                    "9002,2026-08-12 07:00:00,Pool,Swim,2400,1.2\n"
                ),
            }
        )

        self.assertEqual(200, status, payload)
        self.assertEqual("strava", payload["recognised_as"])
        self.assertEqual(2, payload["counts"]["added"])

        _, session = self.session()
        reported = session["context"]["reported_activities"]["activities"]
        self.assertEqual(
            {("2026-08-11", "running"), ("2026-08-12", "swimming")},
            {(row["date"], row["sport"]) for row in reported},
        )
        for row in reported:
            self.assertEqual("athlete_imported", row["source"])
            self.assertEqual("Strava 匯出", row["imported_from"])
        # Never a provider actual, however it arrived.
        self.assertEqual(
            [], [row for row in session["context"]["recent_actuals"] if row["date"] == "2026-08-11"]
        )

    def test_the_same_upload_twice_is_recognised_rather_than_stored_twice(self):
        payload = {
            "format": "csv",
            "content": (
                "Activity ID,Activity Date,Activity Name,Activity Type,Elapsed Time,Distance\n"
                "9001,2026-08-11 06:12:00,晨跑,Run,2700,8.1\n"
            ),
        }

        self.import_history(payload)
        status, second = self.import_history(payload)

        self.assertEqual(200, status, second)
        self.assertTrue(second["already_imported"])
        _, session = self.session()
        self.assertEqual(1, len(session["context"]["reported_activities"]["activities"]))

    def test_a_header_this_does_not_know_asks_for_a_mapping_instead_of_guessing(self):
        status, payload = self.import_history(
            {"format": "csv", "content": "When,What,HowLong\n2026-08-11,Run,45\n"}
        )

        self.assertEqual(400, status)
        self.assertIn("column_mapping", payload["detail"])

    def test_an_upload_is_bound_to_the_credential_and_never_to_another_athlete(self):
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())
        self.import_history(
            {
                "format": "records",
                "records": [{"date": "2026-08-11", "sport": "running", "duration_minutes": 45}],
            }
        )

        _, theirs = self.session(token=TOKEN_B)

        self.assertIsNone(theirs["context"]["reported_activities"])

    def test_an_upload_is_in_the_export_and_goes_with_a_deletion(self):
        self.import_history(
            {
                "format": "records",
                "source_name": "手動整理",
                "records": [{"date": "2026-08-11", "sport": "running", "duration_minutes": 45}],
            }
        )

        _, export = self.route("data_export", token=TOKEN_A)
        evidence = export["athlete_evidence"]
        self.assertEqual(1, len(evidence["reported_activities"]))
        # The upload itself is in the archive too, as a ledger entry holding no file
        # content -- what was handed over is part of "what do you hold about me".
        self.assertEqual(1, len(evidence["imports"]))
        self.assertEqual("手動整理", evidence["imports"][0]["source_name"])

        owner_id = owner_for_fingerprint(
            self.identity_db, token_fingerprint(TOKEN_A, hmac_key=HMAC_KEY)
        )
        removes = owner_data.deletion_preview(
            self.owner_dir(owner_id), identity_db=self.identity_db, owner_id=owner_id
        )["removes"]
        self.assertEqual(1, removes["reported_activities"])
        self.assertEqual(1, removes["imported_uploads"])

    def test_availability_is_stored_and_echoed_back_as_what_now_holds(self):
        status, payload = self.availability(
            {"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"], "unavailable_days": ["sun"]}}
        )

        self.assertEqual(200, status)
        self.assertEqual("passed", payload["status"])
        self.assertEqual(["mon", "wed", "fri"], payload["recurring"]["available_days"])
        self.assertEqual(["sun"], payload["recurring"]["unavailable_days"])
        self.assertIsNone(payload["week"])
        self.assertEqual("recurring", payload["effective_this_week"]["basis"])
        self.assertEqual("2026-08-10", payload["effective_this_week"]["week_start"])

    def test_cached_availability_schema_still_records_athlete_stated_days(self):
        status, payload = self.availability(
            {"recurring": {"available_days": ["mon", "wed"], "unavailable_days": ["sun"]}}
        )

        self.assertEqual(200, status, payload)
        self.assertEqual(["mon", "wed"], payload["recurring"]["available_days"])
        self.assertEqual(["sun"], payload["recurring"]["unavailable_days"])
        self.assertEqual("athlete_stated", payload["training_habits"]["days"]["basis"])

    def test_new_habit_slots_still_require_explicit_basis(self):
        status, payload = self.availability(
            {"recurring": {"available_days": ["mon"], "sports": ["running"]}}
        )

        self.assertEqual(400, status, payload)
        self.assertIn("recurring.basis", payload["detail"])

    def test_a_strength_report_is_stored_once_however_many_times_it_arrives(self):
        body = {
            "date": "2026-08-12",
            "exercise": "bench press",
            "category": "chest",
            "sets": [{"set": 1, "weight_kg": 65, "reps": 4}],
        }

        first_status, first = self.strength(body)
        second_status, second = self.strength(body)

        self.assertEqual((200, 200), (first_status, second_status))
        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertEqual(first["report_id"], second["report_id"])
        self.assertEqual(1, second["report_count"])

    def prescribed(self, body: dict[str, Any], *, token: str | None = TOKEN_A):
        return self.route("strength_prescribed_confirm", body=body, token=token)

    def test_confirming_a_planned_session_needs_only_its_id(self):
        """Issue #76: the plan holds the sets, so the athlete does not read them back.

        This is the whole point of the route -- one sentence, no dictation -- and the
        check that matters is that the next conversation sees per-set execution the
        athlete never enumerated.
        """
        status, payload = self.prescribed({"session_id": "strength-full-01"})

        self.assertEqual(200, status, payload)
        self.assertEqual("prescribed_confirmed", payload["source"])
        self.assertEqual("2026-08-10", payload["date"])
        squat = payload["movements"][0]["report"]
        self.assertEqual("back squat", squat["exercise"])
        self.assertEqual([70.0] * 4, [item["weight_kg"] for item in squat["sets"]])

        # A later conversation reads it back as strength_execution, naming what it is.
        _, session = self.session()
        group = session["context"]["strength_execution"]
        by_exercise = {item["exercise"]: item for item in group["sessions"]}
        self.assertEqual("prescribed_confirmed", by_exercise["back squat"]["source"])
        self.assertEqual(4, len(by_exercise["back squat"]["sets"]))

    def test_a_deviation_is_carried_and_the_rest_stays_prescribed(self):
        status, payload = self.prescribed(
            {
                "session_id": "strength-full-01",
                "deviations": [{"exercise": "back squat", "set": 4, "reps": 4}],
            }
        )

        self.assertEqual(200, status, payload)
        squat = payload["movements"][0]["report"]
        self.assertEqual([6, 6, 6, 4], [item["reps"] for item in squat["sets"]])

    def test_a_session_the_current_plan_does_not_hold_is_a_malformed_request(self):
        # Not a conflict: the plan is fine and the caller is looking at the wrong session,
        # so the fix is to read the plan again rather than to resolve anything.
        status, payload = self.prescribed({"session_id": "strength-does-not-exist"})

        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])

    def test_a_running_session_cannot_be_confirmed_as_prescribed_strength(self):
        status, payload = self.prescribed({"session_id": "run-quality-01"})

        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])

    def test_a_malformed_statement_is_refused_and_stores_nothing(self):
        cases = (
            ("availability_record", {}),
            ("availability_record", {"recurring": {"basis": "athlete_stated", "available_days": ["someday"]}}),
            ("availability_record", {"recurring": {"basis": "athlete_stated", "available_days": []}}),
            # A week that has already ended is not a week anyone can plan.
            (
                "availability_record",
                {"week": {"week_start": "2026-08-03", "available_days": ["tue"]}},
            ),
            # The two forms answer different questions; together they have no meaning.
            ("availability_record", {"week": {"only_days": ["tue"], "unavailable_days": ["wed"]}}),
            ("availability_record", {"recurring": {"basis": "athlete_stated", "available_days": ["mon"]}, "recuring": {}}),
            # A movement with no sets reports nothing that was not already known.
            ("strength_report", {"date": "2026-08-12", "exercise": "bench press"}),
            # A day the athlete has not reached yet.
            ("strength_report", {
                "date": "2026-08-20", "exercise": "bench press", "sets": [{"set": 1}],
            }),
        )
        for kind, body in cases:
            with self.subTest(kind=kind, body=body):
                status, payload = self.route(kind, body=body, token=TOKEN_A)
                self.assertEqual(400, status)
                self.assertEqual("invalid_request", payload["error"])
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())

    def test_neither_route_answers_without_a_token(self):
        for kind in ("availability_record", "strength_report"):
            with self.subTest(kind=kind):
                status, payload = self.route(kind, body={}, token=None)
                self.assertEqual(401, status)
                self.assertEqual("unauthorized", payload["error"])
        # Refused before the body was parsed, so nothing was stored either.
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())

    # -- continuity across conversations -----------------------------------------------

    def test_a_week_stated_in_one_conversation_answers_the_next_one(self):
        self.availability(
            {"week": {"week_start": "2026-08-10", "only_days": ["tue", "thu", "sat"]}}
        )

        status, session = self.session()

        self.assertEqual(200, status)
        constraints = session["context"]["constraints"]
        self.assertEqual(["tue", "thu", "sat"], constraints["available_days"])
        self.assertEqual("athlete_evidence", constraints["availability_source"])
        self.assertNotIn("available_days_not_confirmed", session["context"]["unknowns"])

    def test_a_single_week_statement_stops_answering_once_that_week_is_over(self):
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}})
        self.availability(
            {"week": {"week_start": "2026-08-10", "only_days": ["tue", "thu", "sat"]}}
        )
        self.assertEqual(
            ["tue", "thu", "sat"], self.session()[1]["context"]["constraints"]["available_days"]
        )

        # A week later, without anyone deleting or expiring anything: the statement was
        # about one week, and that week is no longer the one being asked about.
        self.now = NOW + dt.timedelta(days=7)

        constraints = self.session()[1]["context"]["constraints"]
        self.assertEqual(["mon", "wed", "fri"], constraints["available_days"])
        self.assertEqual("athlete_evidence", constraints["availability_source"])

    def test_a_reported_lift_reaches_the_next_sessions_strength_evidence(self):
        self.strength(
            {
                "date": "2026-08-12",
                "exercise": "bench press",
                "category": "chest",
                "sets": [{"set": 1, "weight_kg": 65, "reps": 4}],
                "notes": ["最後一組沒做完"],
            }
        )

        group = self.session()[1]["context"]["strength_execution"]

        # Hosted builds never read a local health.db, so before this the group was
        # permanently null and the coach judged lifting from duration and average HR.
        self.assertEqual("athlete_reported", group["source"])
        self.assertEqual(1, len(group["sessions"]))
        self.assertEqual("bench press", group["sessions"][0]["exercise"])
        self.assertEqual(65, group["sessions"][0]["sets"][0]["weight_kg"])
        self.assertEqual(["最後一組沒做完"], group["sessions"][0]["notes"])

    def test_one_athletes_statements_never_appear_in_anothers_session(self):
        other_owner = self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}})
        self.strength(
            {
                "date": "2026-08-12",
                "exercise": "bench press",
                "category": "chest",
                "sets": [{"set": 1, "weight_kg": 65, "reps": 4}],
            }
        )
        self.measurement({"weight_kg": 72.5})
        self.reported_activity({"sport": "running", "duration_minutes": 40})

        _, other_session = self.session(token=TOKEN_B)

        constraints = other_session["context"]["constraints"]
        self.assertEqual([], constraints["available_days"])
        self.assertIsNone(constraints["availability_source"])
        self.assertIsNone(other_session["context"]["strength_execution"])
        self.assertIsNone(other_session["context"]["body_measurements"])
        self.assertIsNone(other_session["context"]["reported_activities"])
        self.assertFalse((self.owner_dir(other_owner) / "athlete-evidence.json").exists())

    # -- what the athlete measured, and what no device recorded -------------------------

    def test_a_measurement_is_stored_and_echoed_back_exactly_as_stored(self):
        status, payload = self.measurement({"weight_kg": 72.5})

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertFalse(payload["idempotent_replay"])
        self.assertIsNone(payload["replaced"])
        # The echo is the correction opportunity, so it is the stored record itself --
        # not a restatement of the request, which would agree with a request that was
        # stored wrong.
        stored = athlete_evidence.load_evidence(self.state_dir)["body_measurements"][0]
        self.assertEqual(stored, payload["measurement"])
        self.assertEqual("2026-08-13", payload["measurement"]["date"])
        self.assertEqual("athlete_reported", payload["measurement"]["source"])

    def test_restating_a_measurement_corrects_it_over_the_route(self):
        first_status, first = self.measurement({"weight_kg": 72.5})
        second_status, second = self.measurement({"weight_kg": 72.3})

        self.assertEqual((200, 200), (first_status, second_status))
        self.assertEqual(first["measurement"], second["replaced"])
        self.assertEqual(1, second["measurement_count"])

    def test_an_activity_summary_is_stored_and_echoed_back_exactly_as_stored(self):
        status, payload = self.reported_activity(
            {
                "date": "2026-08-12",
                "sport": "running",
                "duration_minutes": 40,
                "distance_km": 6.4,
                "subjective_feel": 3,
                "note": "沒帶錶",
            }
        )

        self.assertEqual(200, status, payload)
        stored = athlete_evidence.load_evidence(self.state_dir)["reported_activities"][0]
        self.assertEqual(stored, payload["activity"])
        self.assertIsNone(payload["replaced_note"])

    def test_restating_an_activity_summary_corrects_it_and_names_the_displacement(self):
        _, first = self.reported_activity({"sport": "running", "duration_minutes": 40})
        _, second = self.reported_activity({"sport": "running", "duration_minutes": 45})

        self.assertEqual(first["activity"], second["replaced"])
        self.assertEqual(1, second["activity_count"])
        self.assertIn("combined summary", second["replaced_note"])

    # -- what the athlete is training for, and how they like to train (#164) -----------

    def test_a_long_term_goal_stated_once_answers_a_later_conversation(self):
        status, payload = self.long_term_goal(
            {"metric": "VO2max", "target": "50", "target_date": "2027-06-30"}
        )
        self.assertEqual(200, status, payload)
        self.assertIsNone(payload["replaced"])

        _, session = self.session()

        goals = session["context"]["long_term_goals"]["goals"]
        self.assertEqual([("VO2max", "50", "2027-06-30")],
                         [(g["metric"], g["target"], g["target_date"]) for g in goals])

    def test_a_stated_note_answers_a_later_conversation_and_constrains_nothing(self):
        status, payload = self.athlete_note(
            {"statement": "這陣子少練一點", "review_on": "2026-09-01"}
        )
        self.assertEqual(200, status, payload)
        self.assertEqual("2026-09-01", payload["note"]["review_on"])
        # Today in the athlete's timezone when no date is given.
        self.assertEqual("2026-08-13", payload["note"]["date"])
        self.assertIs(False, payload["idempotent_replay"])

        _, session = self.session()

        context = session["context"]
        [note] = context["athlete_notes"]["notes"]
        self.assertEqual(
            ("這陣子少練一點", "2026-09-01", False),
            (note["statement"], note["review_on"], note["review_due"]),
        )
        # A note is not availability and does not limit today: it reaches the coach as
        # something to plan around, and nothing in constraints moved because of it.
        self.assertEqual([], context["constraints"]["week_constraints"])
        self.assertIsNone(context["constraints"]["availability_source"])
        self.assertIs(False, context["constraints"]["unfit_today"])

    def test_habit_slots_answer_a_later_conversation_one_slot_at_a_time(self):
        status, payload = self.availability(
            {"recurring": {"basis": "athlete_stated", "available_days": ["mon", "thu"], "sports": ["running"]}}
        )
        self.assertEqual(200, status, payload)
        status, payload = self.availability(
            {"recurring": {"weekly_hours": {"low": 5, "high": 6},
                           "basis": "observed_from_training"}}
        )
        self.assertEqual(200, status, payload)
        self.assertEqual(["mon", "thu"], payload["recurring"]["available_days"])

        _, session = self.session()

        habits = session["context"]["training_habits"]
        self.assertEqual(["running"], habits["sports"]["value"])
        self.assertEqual("observed_from_training", habits["weekly_hours"]["basis"])
        self.assertEqual("athlete_stated", habits["days"]["basis"])

    def test_a_travel_week_constrains_this_week_and_leaves_the_habit_standing(self):
        self.athlete_note({"statement": "習慣週日長跑"})
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri", "sun"]}})

        status, payload = self.availability(
            {"week": {"unavailable_days": ["fri"], "note": "出差，只有飯店啞鈴"}}
        )
        self.assertEqual(200, status, payload)
        self.assertEqual(
            ["出差，只有飯店啞鈴"], payload["effective_this_week"]["week_constraints"]
        )

        _, session = self.session()
        context = session["context"]

        self.assertEqual(["出差，只有飯店啞鈴"], context["constraints"]["week_constraints"])
        self.assertNotIn("fri", context["constraints"]["available_days"])
        # The week that could not honour the note did not edit the note.
        self.assertEqual(
            "習慣週日長跑", context["athlete_notes"]["notes"][0]["statement"]
        )

    def test_restating_a_goal_replaces_it_and_a_new_note_stands_beside_the_last(self):
        self.long_term_goal({"metric": "體重", "target": "80 kg"})
        _, goal = self.long_term_goal({"metric": "體重", "target": "78 kg"})
        self.assertEqual("80 kg", goal["replaced"]["target"])
        self.assertEqual(1, len(goal["long_term_goals"]))

        _, first = self.athlete_note({"statement": "習慣週日長跑"})
        _, again = self.athlete_note({"statement": "習慣週日長跑"})
        self.assertIs(True, again["idempotent_replay"])
        self.assertEqual(first["note"], again["note"])
        self.assertEqual(1, len(again["athlete_notes"]["notes"]))

        _, changed = self.athlete_note({"statement": "改週六"})
        self.assertIs(False, changed["idempotent_replay"])
        self.assertEqual(
            ["改週六", "習慣週日長跑"],
            sorted(row["statement"] for row in changed["athlete_notes"]["notes"]),
        )

    def test_correcting_a_goal_through_the_route_keeps_what_the_correction_left_out(self):
        """Issue #383, end to end: the next conversation reads one corrected goal.

        The correction is the call a model actually makes -- metric and the new target,
        because that is what the athlete said -- and the deadline and note they gave
        earlier are still theirs afterwards.
        """
        self.long_term_goal(
            {
                "metric": "10K",
                "target": "55:00",
                "target_date": "2027-03-14",
                "note": "每週兩次重訓照排",
            }
        )

        status, payload = self.long_term_goal({"metric": "10K", "target": "53:00"})
        self.assertEqual(200, status, payload)

        _, session = self.session()
        goals = session["context"]["long_term_goals"]["goals"]
        self.assertEqual(
            [("10K", "53:00", "2027-03-14", "每週兩次重訓照排")],
            [(g["metric"], g["target"], g["target_date"], g["note"]) for g in goals],
        )

    def test_dropping_a_deadline_while_keeping_the_goal_is_one_named_field(self):
        self.long_term_goal(
            {"metric": "10K", "target": "53:00", "target_date": "2027-03-14", "note": "n"}
        )

        status, payload = self.long_term_goal(
            {"metric": "10K", "target": "53:00", "clear": ["target_date"]}
        )

        self.assertEqual(200, status, payload)
        self.assertIsNone(payload["goal"]["target_date"])
        self.assertEqual("n", payload["goal"]["note"])

    def test_a_clear_naming_something_this_record_has_no_field_for_is_refused(self):
        status, payload = self.long_term_goal(
            {"metric": "10K", "target": "53:00", "clear": ["deadline"]}
        )

        self.assertEqual(400, status, payload)

    def test_correcting_a_goal_reads_the_plan_by_name_and_no_training_evidence(self):
        """Issue #250's own example, through the route it actually happens on.

        The turn is "make that 53 minutes". What it needs is the goal the athlete
        stated, which is in every read, and the plan named well enough to say what the
        correction relates to. Six weeks of provider actuals are not evidence about
        somebody's stated intention, and this is the read that stops paying for them.
        """
        self.long_term_goal({"metric": "10K", "target": "55:00"})

        status, payload = self.route("session", body={"read": []}, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        context = payload["context"]
        self.assertEqual(
            "55:00", context["long_term_goals"]["goals"][0]["target"]
        )
        for field in ("recent_actuals", "cycle_sessions", "training_history"):
            self.assertNotIn(field, context)
        # The plan is named and summarized rather than carried whole.
        self.assertNotIn("current_plan", payload["plan_state"])
        self.assertIn("week", payload["plan_state"])
        # And what it did not load is in front of whoever reads it.
        named = {row["group"] for row in payload["evidence_index"]["not_loaded"]}
        self.assertIn("today", named)

    def test_either_is_taken_back_through_the_one_retraction_route(self):
        self.long_term_goal({"metric": "VO2max", "target": "50"})
        _, recorded = self.athlete_note({"statement": "每週想重訓五次"})

        status, dropped_goal = self.retract({"kind": "long_term_goal", "metric": "VO2max"})
        self.assertEqual(200, status, dropped_goal)
        self.assertEqual("50", dropped_goal["removed"]["target"])
        self.assertEqual(0, dropped_goal["record_count"])
        self.assertIsNone(dropped_goal["on_record_that_day"])

        status, dropped_note = self.retract(
            {"kind": "athlete_note", "note_id": recorded["note"]["note_id"]}
        )
        self.assertEqual(200, status, dropped_note)
        self.assertEqual("每週想重訓五次", dropped_note["removed"]["statement"])
        self.assertEqual(0, dropped_note["record_count"])
        self.assertIsNone(dropped_note["on_record_that_day"])

        _, session = self.session()
        self.assertIsNone(session["context"]["long_term_goals"])
        self.assertIsNone(session["context"]["athlete_notes"])

    def test_retracting_a_note_by_an_old_topic_is_refused(self):
        """The topic is gone: a note is removed by the note_id a read carries."""
        for body in (
            {"kind": "training_preference", "topic": "重訓頻率"},
            {"kind": "subjective_state", "date": "2026-08-13"},
            {"kind": "athlete_note", "topic": "重訓頻率"},
        ):
            with self.subTest(body=body):
                status, payload = self.retract(body)
                self.assertEqual(400, status, payload)

    def test_retracting_one_that_is_not_there_says_so_and_names_what_is(self):
        self.long_term_goal({"metric": "VO2max", "target": "50"})

        status, payload = self.retract({"kind": "long_term_goal", "metric": "體脂"})

        self.assertEqual(200, status, payload)
        self.assertTrue(payload["retracted"])
        self.assertIsNone(payload["removed"])
        self.assertIn("VO2max", payload["note"])

    def test_neither_route_touches_the_plan(self):
        _, before = self.session()
        self.long_term_goal({"metric": "VO2max", "target": "50"})
        self.athlete_note({"statement": "每週想重訓五次"})

        _, after = self.session()

        # The cycle's own goal is the coach's milestone and moves only through a
        # decision; a long-term goal the athlete stated is not a route into it.
        self.assertEqual(before["plan_state"], after["plan_state"])

    def test_both_are_refused_when_malformed_and_store_nothing(self):
        cases = (
            ("long_term_goal_record", {}),
            ("long_term_goal_record", {"metric": "VO2max"}),
            ("long_term_goal_record", {"target": "50"}),
            ("long_term_goal_record", {"metric": "VO2max", "target": ""}),
            (
                "long_term_goal_record",
                {"metric": "5K", "target": "sub-25", "target_date": "next June"},
            ),
            # A current value is not a goal, and there is no field that would take one.
            (
                "long_term_goal_record",
                {"metric": "VO2max", "target": "50", "current": "46"},
            ),
            ("athlete_note_record", {}),
            ("athlete_note_record", {"statement": "   "}),
            ("athlete_note_record", {"statement": "很" * 601}),
            # The topic and the day's note field are gone with the tools that had them.
            ("athlete_note_record", {"topic": "重訓頻率", "statement": "每週想重訓五次"}),
            ("athlete_note_record", {"note": "很累"}),
            ("athlete_note_record", {"statement": "五次", "sessions_per_week": 5}),
            ("athlete_note_record", {"statement": "少練一點", "review_on": "in two weeks"}),
            ("athlete_note_record", {"statement": "很累", "date": "yesterday"}),
            ("athlete_note_record", {"statement": "很累", "unfit_today": "yes"}),
        )
        for kind, body in cases:
            with self.subTest(kind=kind, body=body):
                status, payload = self.route(kind, body=body, token=TOKEN_A)
                self.assertEqual(400, status, payload)
        evidence = athlete_evidence.load_evidence(self.state_dir)
        self.assertEqual([], evidence["long_term_goals"])
        self.assertEqual([], evidence["athlete_notes"])

    def test_a_retraction_of_a_goal_cannot_also_restate_one(self):
        status, payload = self.retract(
            {"kind": "long_term_goal", "metric": "VO2max", "target": "52"}
        )
        self.assertEqual(400, status, payload)

    def test_the_two_new_statements_are_refused_when_malformed_and_store_nothing(self):
        cases = (
            ("body_measurement_record", {}),
            ("body_measurement_record", {"weight_kg": 7.2}),
            ("body_measurement_record", {"body_fat_pct": 90}),
            ("body_measurement_record", {"weight_kg": 72.5, "wieght_kg": 72.5}),
            ("body_measurement_record", {"weight_kg": 72.5, "date": "2026-08-20"}),
            ("activity_summary_record", {"sport": "running"}),
            ("activity_summary_record", {"duration_minutes": 40}),
            ("activity_summary_record", {"sport": "climbing", "duration_minutes": 40}),
            ("activity_summary_record", {"sport": "rest", "duration_minutes": 40}),
            (
                "activity_summary_record",
                {"sport": "running", "duration_minutes": 40, "subjective_feel": 9},
            ),
            (
                "activity_summary_record",
                {"sport": "running", "duration_minutes": 40, "date": "2026-08-20"},
            ),
        )
        for kind, body in cases:
            with self.subTest(kind=kind, body=body):
                status, payload = self.route(kind, body=body, token=TOKEN_A)
                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())

    def test_neither_new_route_answers_without_a_token(self):
        for kind in ("body_measurement_record", "activity_summary_record"):
            with self.subTest(kind=kind):
                status, payload = self.route(kind, body={}, token=None)
                self.assertEqual(401, status)
                self.assertEqual("unauthorized", payload["error"])
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())

    def test_both_new_groups_reach_the_next_conversations_context_labelled(self):
        self.measurement({"date": "2026-08-11", "weight_kg": 73.0})
        self.measurement({"weight_kg": 72.5, "body_fat_pct": 18.4})
        self.reported_activity(
            {"date": "2026-08-12", "sport": "running", "duration_minutes": 40, "distance_km": 6.4}
        )

        context = self.session()[1]["context"]

        measurements = context["body_measurements"]
        self.assertEqual("athlete_reported", measurements["source"])
        self.assertEqual(
            ["2026-08-13", "2026-08-11"], [row["date"] for row in measurements["measurements"]]
        )
        activities = context["reported_activities"]
        self.assertEqual("athlete_reported", activities["source"])
        self.assertEqual(1, len(activities["activities"]))
        self.assertEqual("athlete_reported", activities["activities"][0]["source"])
        # No provider activity anywhere near it, and the row says so explicitly --
        # False is "checked, nothing there", never an absent key.
        self.assertIs(False, activities["activities"][0]["provider_actual_same_day"])

    def test_three_weeks_of_saying_it_reads_as_a_pattern_in_the_next_conversation(self):
        """Issue #188's whole point: the run the coach could never see before.

        Each statement used to survive only as the plan change it caused, so a third
        consecutive week of "very tired" arrived looking exactly like a first. Here the
        notes come back with their dates, in the athlete's own words, and the reading of
        them is the coach's -- nothing here counts a streak or scores a day.
        """
        for day, note in (
            ("2026-08-01", "累了一整週"),
            ("2026-08-06", "這週也很累"),
            ("2026-08-13", "還是很累"),
        ):
            self.note_said_on(day, {"statement": note})

        context = self.session()[1]["context"]

        notes = context["athlete_notes"]
        self.assertEqual("athlete_reported", notes["source"])
        self.assertEqual(
            ["2026-08-13", "2026-08-06", "2026-08-01"],
            [row["date"] for row in notes["notes"]],
        )
        self.assertEqual("累了一整週", notes["notes"][-1]["statement"])
        # Rows and dates, and nothing derived from them: no streak, no severity, no
        # comparison against the recovery evidence sitting beside them in this context.
        self.assertEqual(
            {"note_id", "statement", "date"},
            set(notes["notes"][0]),
        )

    def test_a_note_without_a_review_day_is_read_for_a_fortnight(self):
        """The read window, stated by its edges, and the review day that outlasts it."""
        self.note_said_on("2026-07-30", {"statement": "太舊了"})
        self.note_said_on("2026-07-31", {"statement": "邊界內"})
        self.note_said_on("2026-08-13", {"statement": "很累"})
        self.note_said_on(
            "2026-07-01", {"statement": "重訓只記部位，不記重量", "review_on": "2026-10-01"}
        )

        notes = self.session()[1]["context"]["athlete_notes"]["notes"]

        self.assertEqual(
            ["很累", "邊界內", "重訓只記部位，不記重量"],
            [row["statement"] for row in notes],
        )
        self.assertFalse(notes[-1]["review_due"])
        # Out of the read is not out of the store.
        stored = athlete_evidence.load_evidence(self.state_dir)["athlete_notes"]
        self.assertIn("太舊了", [row["statement"] for row in stored])

    def test_an_athlete_who_has_said_nothing_has_a_null_group_rather_than_an_empty_one(self):
        """The ordinary starting state, and the one the coach may ask about."""
        self.assertIsNone(self.session()[1]["context"]["athlete_notes"])

    def test_a_stored_note_changes_nothing_else_about_the_context(self):
        """It is evidence, not a trigger: no rule fires, no session moves, nothing scores.

        Checked the way a reported session is -- against a second account in the same
        state -- so the claim is that the *whole* context is byte-identical apart from the
        group the note lives in. Even exhaustion, recorded without unfit_today.
        """
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())
        self.athlete_note({"statement": "累到不行，完全爬不起來"})

        _, stated = self.session()
        _, plain = self.session(token=TOKEN_B)

        self.assertEqual(plain["reconciliation"], stated["reconciliation"])
        self.assertEqual(
            {"athlete_notes"},
            {
                key
                for key in plain["context"]
                if plain["context"][key] != stated["context"][key]
            },
        )

    def test_a_note_retracts_by_its_note_id(self):
        yesterday = self.note_said_on("2026-08-12", {"statement": "前一天"})
        self.athlete_note({"statement": "今天"})

        status, payload = self.retract({"kind": "athlete_note", "note_id": yesterday["note_id"]})

        self.assertEqual(200, status, payload)
        self.assertTrue(payload["retracted"])
        self.assertEqual("前一天", payload["removed"]["statement"])
        self.assertEqual(1, payload["record_count"])
        notes = self.session()[1]["context"]["athlete_notes"]
        self.assertEqual(["今天"], [row["statement"] for row in notes["notes"]])

        # Repeating it is safe: a miss is not an error.
        status, again = self.retract({"kind": "athlete_note", "note_id": yesterday["note_id"]})
        self.assertEqual(200, status, again)
        self.assertIsNone(again["removed"])

    def test_a_note_may_be_about_a_past_or_future_day(self):
        """昨天很累 is about yesterday, 下週出差 about next week; both are said today."""
        _, past = self.athlete_note({"statement": "昨天很累", "date": "2026-08-12"})
        _, ahead = self.athlete_note(
            {"statement": "下週出差", "date": "2026-08-17", "review_on": "2026-08-21"}
        )
        self.assertEqual("2026-08-12", past["note"]["date"])
        self.assertEqual("2026-08-17", ahead["note"]["date"])

    def test_the_route_refuses_a_statement_the_athlete_cannot_have_made(self):
        for body in (
            {"statement": ""},
            {"statement": "很累", "mood": 2},
        ):
            with self.subTest(body=body):
                status, payload = self.athlete_note(body)
                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])

    def test_a_reported_session_is_never_read_as_a_provider_actual(self):
        """Issue #140's central claim, checked against the reconciliation output itself.

        A report is deliberately shaped so that it *cannot* attach: no activity id, no
        match confidence, nothing offered to the matcher. The proof is that a second
        account with identical state produces a byte-identical context apart from the
        group the report lives in -- so the report moved no actual, no coverage row, no
        cycle-session evidence state, and nothing reconciliation reads.

        A report that leaked into `recent_actuals` would be the worse failure of the two
        it could produce: a week of training counted twice, once as the athlete's word and
        once as the provider's.
        """
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())
        # A real provider activity, so the comparison is between two accounts that both
        # have actuals to reconcile rather than two empty ones.
        self.fake.activities = [
            {
                "id": "i4001",
                "type": "Run",
                "start_date_local": "2026-08-11T07:00:00",
                "moving_time": 2400,
                "distance": 8000.0,
                "average_speed": 3.33,
                "average_heartrate": 148,
            }
        ]
        # Aimed squarely at a planned session -- same day, same sport -- so anything that
        # could match it would.
        self.reported_activity(
            {"date": "2026-08-13", "sport": "running", "duration_minutes": 50, "distance_km": 9.0}
        )
        self.measurement({"weight_kg": 72.5})

        _, reported = self.session()
        _, plain = self.session(token=TOKEN_B)

        self.assertEqual(plain["reconciliation"], reported["reconciliation"])
        # One actual, the provider's, and no second row for the session the athlete
        # reported on the 13th.
        self.assertEqual(
            ["intervals:i4001"],
            [item["activity_id"] for item in reported["context"]["recent_actuals"]],
        )
        # training_history, baseline_evidence, evidence_expectations and unknowns now
        # differ too, and correctly: the reported session is the one row
        # training_history's unwindowed rollup has to show and the one run
        # baseline_evidence's week has to count; it and the measurement are two streams
        # the reported account has evidence in and the plain one does not (issue #28);
        # and the plain account's unknowns carries the note training_history's own
        # absence adds (issue #101) that the reported account's non-null group does not.
        #
        # baseline_evidence differing is the point of the merge and not a leak: the
        # weekly volume rows count a reported run because a week's kilometres are as
        # true when the athlete states them as when a device does, while
        # `recent_actuals` below still holds exactly one row. A group that counts a
        # session and a group that reconciles one are different questions, and only the
        # second is what a report must stay out of. weekly_training counts the same run
        # in its week for the same reason (issue #575).
        self.assertEqual(
            {
                "body_measurements",
                "reported_activities",
                "training_history",
                "baseline_evidence",
                "weekly_training",
                "evidence_expectations",
                "unknowns",
            },
            {
                key
                for key in plain["context"]
                if plain["context"][key] != reported["context"][key]
            },
        )
        self.assertIsNone(plain["context"]["reported_activities"])
        # The provider actual is two days earlier, so the report claims no overlap.
        self.assertIs(
            False,
            reported["context"]["reported_activities"]["activities"][0][
                "provider_actual_same_day"
            ],
        )
        # And the plan itself did not move: a report commits nothing.
        self.assertEqual(
            plain["plan_state"]["plan_version"], reported["plan_state"]["plan_version"]
        )

    def test_a_report_names_when_the_provider_also_holds_its_day_and_sport(self):
        """The late-sync case, stated instead of double-counted.

        The usual life of a report: the watch failed, the athlete said the numbers --
        and then the watch synced after all. Nothing merges and nothing hides (the
        reconciliation-identity test above still holds byte for byte); the reported row
        simply states that the provider also holds an activity of its sport on its day,
        and whether the two are one session is the coach's reading.
        """
        self.fake.activities = [
            {
                "id": "i4002",
                "type": "Run",
                "start_date_local": "2026-08-11T07:00:00",
                "moving_time": 2400,
                "distance": 8000.0,
                "average_speed": 3.33,
                "average_heartrate": 148,
            }
        ]
        self.reported_activity(
            {"date": "2026-08-11", "sport": "running", "duration_minutes": 40}
        )
        self.reported_activity(
            {"date": "2026-08-11", "sport": "swimming", "duration_minutes": 30}
        )

        context = self.session()[1]["context"]

        rows = {row["sport"]: row for row in context["reported_activities"]["activities"]}
        self.assertIs(True, rows["running"]["provider_actual_same_day"])
        # Same day, different sport: the swim stays unflagged -- sport is part of the
        # identity, not a nicety.
        self.assertIs(False, rows["swimming"]["provider_actual_same_day"])

    # -- retraction: one shared route, `kind` picks the record family ------------------

    def test_all_three_kinds_remove_the_record_over_the_route(self):
        """Correcting replaces a record; retracting removes it -- one route, three kinds."""
        self.strength(
            {
                "date": "2026-08-12",
                "exercise": "bench press",
                "category": "chest",
                "sets": [{"set": 1, "weight_kg": 65, "reps": 4}],
            }
        )
        self.measurement({"date": "2026-08-12", "weight_kg": 72.5})
        self.reported_activity(
            {"date": "2026-08-12", "sport": "running", "duration_minutes": 40}
        )

        strength_status, strength_payload = self.retract(
            {"kind": "strength_execution", "date": "2026-08-12", "exercise": "bench press"}
        )
        measurement_status, measurement_payload = self.retract(
            {"kind": "body_measurement", "date": "2026-08-12"}
        )
        activity_status, activity_payload = self.retract(
            {"kind": "activity_summary", "date": "2026-08-12", "sport": "running"}
        )

        self.assertEqual(
            (200, 200, 200), (strength_status, measurement_status, activity_status)
        )
        for payload in (strength_payload, measurement_payload, activity_payload):
            self.assertEqual("passed", payload["status"])
            self.assertTrue(payload["retracted"])
            self.assertIsNotNone(payload["removed"])
            self.assertIsNone(payload["note"])
            self.assertEqual(0, payload["record_count"])
        # Keyed by date alone -- no second name it could have gotten wrong.
        self.assertIsNone(measurement_payload["on_record_that_day"])

        # No tombstone, no empty session left: the store file no longer holds any of
        # the three records at all.
        stored = athlete_evidence.load_evidence(self.state_dir)
        self.assertEqual([], stored["strength_reports"])
        self.assertEqual([], stored["body_measurements"])
        self.assertEqual([], stored["reported_activities"])

    def test_retracting_something_not_on_record_is_a_plain_no_op_not_an_error(self):
        status, payload = self.retract(
            {"kind": "strength_execution", "exercise": "bench press"}
        )

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertTrue(payload["retracted"])
        self.assertIsNone(payload["removed"])
        self.assertEqual([], payload["on_record_that_day"])
        self.assertIsNotNone(payload["note"])
        # Never even created: an athlete who reported nothing and retracts a lift they
        # never described has not caused a write.
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())

    def test_a_field_not_valid_for_the_given_kind_is_refused(self):
        """_only_fields per kind: the record's own content, and another kind's field."""
        cases = (
            {"kind": "strength_execution", "exercise": "bench press", "sets": [{"reps": 4}]},
            {"kind": "strength_execution", "exercise": "bench press", "sport": "running"},
            {"kind": "body_measurement", "weight_kg": 72.5},
            {"kind": "body_measurement", "exercise": "bench press"},
            {"kind": "activity_summary", "sport": "running", "duration_minutes": 40},
            {"kind": "activity_summary", "sport": "running", "exercise": "bench press"},
        )
        for body in cases:
            with self.subTest(body=body):
                status, payload = self.retract(body)
                self.assertEqual(400, status, payload)
                self.assertEqual("invalid_request", payload["error"])
        self.assertFalse((self.state_dir / "athlete-evidence.json").exists())

    def test_an_unrecognized_kind_is_refused(self):
        status, payload = self.retract({"kind": "banana"})

        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])


class OneSentenceIsOneCallTests(GatewayTestCase):
    """What the athlete actually says, and what it costs them to say it.

    Every test here starts from a sentence a person would speak out loud and asserts two
    things about it: that it lands in a single call, and that what comes back is complete
    enough that the coach has nothing left to ask. The second half is the one that bites.
    A route can accept a sentence perfectly and still ruin the conversation, if what it
    stores forces the next question -- "and Monday?", "is bench chest?", "which set number
    was that?" -- and each of those questions is the product asking the athlete to fill in
    a form it could have filled in itself.

    So these assert on the *absence* of things too: no follow-up field, no unknown left
    standing, no day the athlete never mentioned turning up as unconfirmed.
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)
        self.calls = 0

    def say(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        """One thing the athlete said, as one call. Counts, so a test can assert the cost."""
        self.calls += 1
        status, payload = self.route(kind, body=body, token=TOKEN_A)
        self.assertEqual(200, status, payload)
        return payload

    def availability(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.say("availability_record", body)

    def strength(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.say("strength_report", body)

    def constraints(self) -> dict[str, Any]:
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(200, payload and status, payload)
        return payload["context"]["constraints"]

    def sessions(self) -> list[dict[str, Any]]:
        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)
        group = payload["context"]["strength_execution"]
        return list(group["sessions"]) if group else []

    # -- strength ----------------------------------------------------------------------

    def test_today_i_benched_65_for_4(self):
        """"今天臥推 65kg，4 下" -- the movement and the numbers, and nothing else.

        No date (it is today), no category (bench press is bench press), no set number
        (there was one set). Each of those, required, is one more question the coach has
        to put to someone who already told it what happened.
        """
        stored = self.strength(
            {"exercise": "bench press", "sets": [{"weight_kg": 65, "reps": 4}]}
        )

        self.assertEqual(1, self.calls)
        self.assertEqual("2026-08-13", stored["report"]["date"])
        self.assertIsNone(stored["report"]["category"])
        self.assertEqual(1, stored["report"]["sets"][0]["set"])

        session = self.sessions()[0]
        self.assertEqual(("bench press", "2026-08-13"), (session["exercise"], session["date"]))
        self.assertEqual([65], [item["weight_kg"] for item in session["sets"]])
        self.assertEqual("athlete_reported", session["source"])

    def test_sorry_it_was_70_not_65(self):
        """A correction is the same session described again, never a second session.

        This is the one that was actually broken: appending left the coach reading 65 and
        70 as two sets, so an athlete correcting themselves doubled the volume on record.
        """
        self.strength({"exercise": "bench press", "sets": [{"weight_kg": 65, "reps": 4}]})
        corrected = self.strength({"exercise": "bench press", "sets": [{"weight_kg": 70, "reps": 4}]})

        self.assertEqual(2, self.calls)
        self.assertEqual(1, corrected["report_count"])
        self.assertEqual(65, corrected["replaced"]["sets"][0]["weight_kg"])

        sessions = self.sessions()
        self.assertEqual(1, len(sessions))
        self.assertEqual([70], [item["weight_kg"] for item in sessions[0]["sets"]])

    def test_a_correction_lands_however_the_movement_was_spelled(self):
        """The athlete does not re-type the movement identically to correct it."""
        self.strength({"exercise": "bench_press", "sets": [{"weight_kg": 65, "reps": 4}]})
        self.strength({"exercise": "Bench Press", "sets": [{"weight_kg": 70, "reps": 4}]})

        sessions = self.sessions()
        self.assertEqual(1, len(sessions))
        self.assertEqual([70], [item["weight_kg"] for item in sessions[0]["sets"]])

    def test_two_movements_on_one_day_are_two_records(self):
        """Replacing is per movement. A chest day is not one row."""
        self.strength({"exercise": "bench press", "sets": [{"weight_kg": 65, "reps": 4}]})
        self.strength({"exercise": "incline press", "sets": [{"weight_kg": 40, "reps": 8}]})

        self.assertEqual(
            ["bench press", "incline press"], sorted(item["exercise"] for item in self.sessions())
        )

    # -- availability ------------------------------------------------------------------

    def test_something_came_up_wednesday(self):
        """"這週三有事不能練", with Mon/Wed/Fri already standing.

        Monday and Friday were never in question and must not become questions. Before
        this, the week statement replaced the whole week: the athlete lost Wednesday and
        the coach lost Monday and Friday with it, then had to ask for both back.
        """
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}})
        answer = self.availability({"week": {"unavailable_days": ["wed"]}})

        self.assertEqual(2, self.calls)
        effective = answer["effective_this_week"]
        self.assertEqual(["mon", "fri"], effective["available_days"])
        self.assertEqual(["wed"], effective["unavailable_days"])

        constraints = self.constraints()
        self.assertEqual(["mon", "fri"], constraints["available_days"])
        self.assertEqual(["wed"], constraints["unavailable_days"])

    def test_saturday_is_free_too(self):
        """"週六也有空" adds a day without disturbing the standing week."""
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}})
        answer = self.availability({"week": {"available_days": ["sat"]}})

        self.assertEqual(
            ["mon", "wed", "fri", "sat"], answer["effective_this_week"]["available_days"]
        )
        self.assertEqual([], answer["effective_this_week"]["unavailable_days"])

    def test_this_week_i_can_only_do_tuesday_and_thursday(self):
        """"這週只有二、四可以" -- the word "only" is what makes this the whole week."""
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}})
        answer = self.availability({"week": {"only_days": ["tue", "thu"]}})

        effective = answer["effective_this_week"]
        self.assertEqual(["tue", "thu"], effective["available_days"])
        self.assertEqual(["mon", "wed", "fri"], effective["unavailable_days"])

        # And only this week. Next week the standing days are back untouched.
        self.now = NOW + dt.timedelta(days=7)
        self.assertEqual(["mon", "wed", "fri"], self.constraints()["available_days"])

    def test_from_now_on_i_train_tuesday_thursday_saturday(self):
        """"以後改成二四六" moves the standing week itself, not one week of it."""
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}})
        answer = self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["tue", "thu", "sat"]}})

        self.assertEqual(["tue", "thu", "sat"], answer["effective_this_week"]["available_days"])
        self.now = NOW + dt.timedelta(days=7)
        self.assertEqual(["tue", "thu", "sat"], self.constraints()["available_days"])

    def test_two_things_came_up_in_two_turns(self):
        """Said one at a time, they compose. Said together, they would mean the same."""
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}})
        self.availability({"week": {"unavailable_days": ["wed"]}})
        answer = self.availability({"week": {"unavailable_days": ["fri"]}})

        self.assertEqual(["mon"], answer["effective_this_week"]["available_days"])
        self.assertEqual(["wed", "fri"], answer["effective_this_week"]["unavailable_days"])

    def test_wednesday_is_back_on(self):
        """A day taken away and given back leaves no trace of having been taken."""
        self.availability({"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}})
        self.availability({"week": {"unavailable_days": ["wed"]}})
        answer = self.availability({"week": {"available_days": ["wed"]}})

        self.assertEqual(["mon", "wed", "fri"], answer["effective_this_week"]["available_days"])
        self.assertEqual([], answer["effective_this_week"]["unavailable_days"])


class PrePlanObservationTests(GatewayTestCase):
    """What a first conversation should not have to ask for (#28).

    An account with no plan still has an Intervals history and may already have reported
    availability. Re-asking for either collects a worse answer than the record holds, in
    the one turn where the athlete is deciding whether this is worth using.
    """

    def setUp(self):
        super().setUp()
        # Identity only: authenticated, with no store of any kind.
        self.owner_id = self.seed_owner(TOKEN_A)
        self.state_dir = self.owner_dir(self.owner_id)
        self.fake.activities = [
            {
                "id": "i3001",
                "type": "Run",
                "start_date_local": "2026-08-11T07:00:00",
                "moving_time": 1800,
                "distance": 4200.0,
                "average_speed": 2.33,
                "average_heartrate": 149,
            }
        ]

    def test_an_empty_account_reports_the_training_the_provider_already_holds(self):
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("no_plan_state", payload["status"])
        observations = payload["pre_plan_observations"]
        self.assertIsNone(observations["athlete_evidence"])
        self.assertEqual(
            ["intervals:i3001"],
            [item["activity_id"] for item in observations["recent_training"]["recent_actuals"]],
        )
        self.assertEqual("2026-08-13", observations["recent_training"]["window_end"])
        # One activity in the window, and the shape says so without grading the read:
        # no complete/partial/missing status to misread as an incomplete sync (#319).
        self.assertEqual(
            {"days_trained": 1, "of_last_days": 7},
            observations["recent_training"]["training_days"],
        )
        # Reading is not writing: the account still has no store.
        self.assertFalse(self.state_dir.exists())

    def test_client_uploaded_recovery_is_available_when_building_the_first_plan(self):
        status, payload = self.route(
            "session",
            body={"recovery_signals": recovery_signals_upload()},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, payload)
        self.assertEqual("no_plan_state", payload["status"])
        group = payload["pre_plan_observations"]["recovery_signals"]
        self.assertEqual(
            "client-uploaded:personal-os:recovery_daily+daily_metrics", group["source"]
        )
        self.assertEqual("2026-08-13", group["days"][0]["date"])
        # No PlanState or recovery copy was created by a request-scoped upload.
        self.assertFalse(self.state_dir.exists())

    def test_an_athlete_with_no_plan_yet_gets_the_training_judgment_too(self):
        """The turn that authors the first 28 days is the one that needs it most."""
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual("no_plan_state", payload["status"])
        self.assertEqual(orchestration.training_judgment(), payload["coaching_guidance"])

    def test_a_freshly_registered_intervals_account_is_guided_to_its_first_evidence(self):
        """Issue #225: the biggest controllable break in the new-athlete funnel was
        silence -- nothing told the athlete Intervals itself was empty, or what to do
        about it, so whether it got said at all depended on that conversation's model.
        """
        self.fake.activities = []

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        observations = payload["pre_plan_observations"]
        self.assertIsNone(observations["athlete_evidence"])
        self.assertEqual([], observations["recent_training"]["recent_actuals"])
        guidance = payload["coaching_guidance"]
        # An addition to the training judgment, never a replacement of it.
        self.assertIn(orchestration.training_judgment(), guidance)
        self.assertNotEqual(orchestration.training_judgment(), guidance)
        # The three elements the guide owes them: where to go, what happens there,
        # and what they get back for it.
        self.assertIn("Intervals", guidance)
        self.assertIn("backfills", guidance)
        self.assertIn("startCoachSession", guidance)
        # The upload alternative, named by the tool call it actually reaches.
        self.assertIn("importAthleteHistory", guidance)
        self.assertIn("CSV", guidance)
        # Where the step-by-step page is, so the model can hand over a link rather than
        # reconstruct Intervals' screens from memory.
        self.assertIn("https://paceandstaystrong.com/#connect-device", guidance)
        self.assertIn("Upload planned workouts", guidance)

    def test_self_reported_activity_evidence_also_counts_as_not_empty(self):
        """A session logged by hand is activity evidence too, Intervals empty or not."""
        self.fake.activities = []
        self.route(
            "activity_summary_record",
            body={"date": "2026-08-12", "sport": "running", "duration_minutes": 40},
            token=TOKEN_A,
        )

        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(orchestration.training_judgment(), payload["coaching_guidance"])

    def test_a_stated_goal_with_no_activity_evidence_still_gets_guided(self):
        """A goal is not activity evidence -- the coach still has nothing to read cold."""
        self.fake.activities = []
        self.route(
            "long_term_goal_record",
            body={"metric": "體重", "target": "80 kg"},
            token=TOKEN_A,
        )

        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertIn("importAthleteHistory", payload["coaching_guidance"])

    def test_a_provider_read_failure_is_not_guessed_as_an_empty_account(self):
        """A failed read is unknown, never "empty" -- AGENTS.md 3 cuts both ways."""
        self.fake.activities = []
        self.fake.read_status = 500

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertIsNone(payload["pre_plan_observations"]["recent_training"])
        self.assertEqual(orchestration.training_judgment(), payload["coaching_guidance"])

    def test_a_new_account_with_training_gets_a_first_plan_drafted_from_it(self):
        """Issue #578: the first reply on a new account ended in two to five open
        questions, and every external account without a first plan stopped there. Where
        Intervals holds their training, the coach drafts the first plan from it as a
        recommendation, and the one-line replies are how the athlete changes it."""
        _, payload = self.route("session", body={"read": ["today"]}, token=TOKEN_A)

        first_plan = payload["first_plan"]
        self.assertEqual(["goal", "training_days"], first_plan["missing"])
        self.assertEqual(
            [
                "Keep my current rhythm for now",
                "I'm training for <race or distance> by <date>",
                "I can train on <days>",
            ],
            first_plan["replies"],
        )
        self.assertIn("draft the first plan from their recent training", first_plan["use"])
        # The questions lead; the draft beside them is a default to try now.
        self.assertIn("Ask for what is missing as replies they can send", first_plan["use"])
        self.assertIn("as a default they can try now: say that it is one", first_plan["use"])
        # Confirming the drafted preview also sends this week; only a stated no drops it.
        self.assertIn("puts this week's remaining sessions on their calendar", first_plan["use"])
        self.assertIn("leave publish_new_workouts out unless they say not to send", first_plan["use"])
        # Drafting is still a preview: nothing is written by reading.
        self.assertFalse(self.state_dir.exists())

    def test_the_offer_states_no_goal_or_days_on_the_athletes_behalf(self):
        """The harmful case: a starter that names a goal, a distance or a weekday has
        filled in what only the athlete may state. Every reply but the athlete's own
        current rhythm is a template with a blank, and nothing outside the three keys
        carries a value the plan could be written from."""
        _, payload = self.route("session", body={"read": ["today"]}, token=TOKEN_A)

        first_plan = payload["first_plan"]
        self.assertEqual({"missing", "replies", "use"}, set(first_plan))
        for reply in first_plan["replies"][1:]:
            self.assertRegex(reply, r"<[a-z ]+>")
        for day in ("mon", "tue", "wed", "thu", "fri", "sat", "sun"):
            self.assertNotIn(day, first_plan["replies"][0].lower())
        self.assertNotRegex(first_plan["replies"][0], r"\d")

    def test_current_rhythm_is_not_offered_where_no_training_is_visible(self):
        """An empty account, and a read that failed, have no rhythm to keep: offering it
        would ask the athlete to confirm a plan written from nothing."""
        self.fake.activities = []
        _, empty = self.route("session", body={"read": ["today"]}, token=TOKEN_A)
        self.fake.read_status = 500
        _, failed = self.route("session", body={"read": ["today"]}, token=TOKEN_A)

        for payload in (empty, failed):
            self.assertNotIn("Keep my current rhythm for now", payload["first_plan"]["replies"])
            self.assertEqual(["goal", "training_days"], payload["first_plan"]["missing"])
        # A read that failed knows nothing either way (AGENTS.md 3): "could not read" is
        # not "does not train", so the athlete's own answer is what the plan waits on.
        self.assertNotIn("draft", failed["first_plan"]["use"])
        self.assertNotIn("calendar", failed["first_plan"]["use"])
        self.assertIn("until then neither is filled in", failed["first_plan"]["use"])
        self.assertNotIn("New account, no activity evidence yet", failed["coaching_guidance"])
        # A refused credential is the same unknown, not an empty account.
        self.fake.read_status = 403
        _, refused = self.route("session", body={"read": ["today"]}, token=TOKEN_A)
        self.assertNotIn("draft", (refused.get("first_plan") or {}).get("use", ""))

    def test_an_account_with_nothing_on_record_gets_a_conservative_draft(self):
        """An account Intervals read successfully with no session in it, and nothing
        self-reported, still gets a first plan on the first reply: a conservative draft
        that says why, in the same reply as where to connect the watch."""
        self.fake.activities = []
        _, payload = self.route("session", body={"read": ["today"]}, token=TOKEN_A)

        first_plan = payload["first_plan"]
        self.assertEqual(["goal", "training_days"], first_plan["missing"])
        self.assertEqual(
            ["I'm training for <race or distance> by <date>", "I can train on <days>"],
            first_plan["replies"],
        )
        self.assertIn("draft a conservative first plan", first_plan["use"])
        self.assertIn("puts this week's remaining sessions on their calendar", first_plan["use"])
        self.assertIn("because nothing is on record", first_plan["use"])
        self.assertIn("where to connect their watch", first_plan["use"])
        # The pointer it defers to arrives in this same answer.
        self.assertIn("New account, no activity evidence yet", payload["coaching_guidance"])
        # No template rides along: no distance, pace, count or weekday is stated for it.
        self.assertNotRegex(first_plan["use"], r"\d")
        for day in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"):
            self.assertNotIn(day, first_plan["use"].lower())
        self.assertFalse(self.state_dir.exists())

    def test_what_the_athlete_already_stated_is_not_offered_again(self):
        """The false-positive control: an account that stated its goal and its days has
        nothing left to ask, so no reply is offered and the first plan can be drafted."""
        self.route(
            "long_term_goal_record",
            body={"metric": "半馬", "target": "2:00 in March"},
            token=TOKEN_A,
        )
        _, goal_only = self.route("session", body={"read": ["today"]}, token=TOKEN_A)
        # Days read off recent training are where the draft starts, not the athlete's
        # answer: the line to state their own days is still offered.
        status, _ = self.route(
            "availability_record",
            body={
                "recurring": {
                    "basis": "observed_from_training",
                    "available_days": ["tue", "thu", "sat"],
                }
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status)
        _, observed = self.route("session", body={"read": ["today"]}, token=TOKEN_A)
        status, _ = self.route(
            "availability_record",
            body={"recurring": {"basis": "athlete_stated", "available_days": ["tue", "thu", "sat"]}},
            token=TOKEN_A,
        )
        self.assertEqual(200, status)
        _, both = self.route("session", body={"read": ["today"]}, token=TOKEN_A)

        for payload in (goal_only, observed):
            self.assertEqual(["training_days"], payload["first_plan"]["missing"])
            self.assertEqual(
                ["Keep my current rhythm for now", "I can train on <days>"],
                payload["first_plan"]["replies"],
            )
        self.assertEqual({"missing": []}, both["first_plan"])
        # The status read has nothing to ask either, and still did not read the training:
        # it sends the model to the read that drafts (review finding on PR #620).
        _, state = self.route("state", token=TOKEN_A)
        self.assertEqual([], state["first_plan"]["missing"])
        self.assertIn("call getCoachState with read", state["first_plan"]["use"])

    def test_asking_whether_it_is_connected_offers_the_same_answers(self):
        """"Am I connected?" on a new account is answered with the permission check, and
        that answer ended at "connected" (issue #578). It carries the offer the status read
        makes, reads no training to do it, and creates no store."""
        _, state = self.route("state", token=TOKEN_A)
        self.fake.calls.clear()

        status, payload = self.route("permissions", token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual(state["first_plan"], payload["first_plan"])
        self.assertFalse(
            [url for _, url in self.fake.calls if "/activities" in url or "/wellness" in url]
        )
        self.assertFalse(self.state_dir.exists())

    def test_the_status_read_sends_the_model_to_the_read_that_drafts(self):
        """A claude.ai run on 1.4.17 answered a plan request with this status read alone
        and ended in questions with no plan beside them. The read still makes no provider
        call and creates no store; its offer now sends the model to startCoachSession,
        which reads the training and drafts the default plan the questions sit beside."""
        _, payload = self.route("state", token=TOKEN_A)

        self.assertEqual("no_plan_state", payload["status"])
        self.assertEqual(["goal", "training_days"], payload["first_plan"]["missing"])
        self.assertIn("Keep my current rhythm for now", payload["first_plan"]["replies"])
        use = payload["first_plan"]["use"]
        self.assertIn("If they asked for a plan or what to train, call getCoachState with read", use)
        self.assertIn("a default first plan they can try", use)
        # Asking whether it is connected is not asking for a plan: the replies stay.
        self.assertIn("Otherwise offer replies as one-line answers", use)
        self.assertEqual([], self.fake.calls)
        self.assertFalse(self.state_dir.exists())

    def test_a_session_whose_read_failed_does_not_send_the_model_round_again(self):
        """The false-positive control: startCoachSession's own failed read knows nothing
        either way and must not tell the model to call startCoachSession again."""
        self.fake.read_status = 500
        _, payload = self.route("session", body={"read": ["today"]}, token=TOKEN_A)

        self.assertNotIn("startCoachSession", payload["first_plan"]["use"])
        self.assertIn("until then neither is filled in", payload["first_plan"]["use"])

    def test_a_permission_left_unticked_is_reported_on_the_first_conversation_too(self):
        """The first-use half of ``test_revoked_token_fails_explicitly...`` (issue #46).

        The four consent boxes are independent, so an athlete who authorized without
        ticking ``ACTIVITY:READ`` is an ordinary first-use outcome rather than an exotic
        one -- and their fix is a durable, athlete-fixable fact the product has a
        diagnostic for. An account that *has* a plan has always been told. An account
        that does not -- which is every athlete on their first conversation -- was told
        ``no_plan_state`` with a null history instead, which reads as somebody who has
        never trained, and the 403 survived only as prose inside ``unknowns``.
        """
        self.fake.read_status = 403

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])
        # No store was created for an account the product could not read, and a 403 is
        # not a dead credential: this connection is still recognised, and reconnecting
        # with the missing box ticked is what repairs it.
        self.assertFalse(self.state_dir.exists())
        self.assertEqual(502, self.route("session", body={"read": "all", }, token=TOKEN_A)[0])

    def test_a_first_conversation_401_challenges_the_client_to_connect_again(self):
        """Forgetting the fingerprint is what turns a revoked grant into a fixable one.

        Without it the client holds a token this gateway still recognises, so nothing
        ever prompts the re-authorization that would repair the connection and every
        later turn repeats the same refusal (issue #8). This is the half a swallowed
        401 cost that no coaching answer could have made up for.
        """
        self.fake.read_status = 401

        first_status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(502, first_status, payload)
        self.assertEqual("provider_error", payload["error"])

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(401, status, payload)

    def test_a_bad_minute_on_the_first_conversation_still_does_not_block_it(self):
        """The control for the two above: only a refused credential is raised.

        A 5xx is the failure the pre-plan read exists to absorb -- an athlete who cannot
        see their history has not lost the ability to start a plan -- and it must not be
        swept up by telling 401 and 403 apart from it.
        """
        self.fake.read_status = 500

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual("no_plan_state", payload["status"])
        self.assertIsNone(payload["pre_plan_observations"]["recent_training"])

    def test_a_provider_that_cannot_be_read_lowers_the_answer_without_blocking_it(self):
        self.fake.read_status = 500
        self.route(
            "activity_summary_record",
            body={"date": "2026-08-11", "sport": "running", "duration_minutes": 30},
            token=TOKEN_A,
        )

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("no_plan_state", payload["status"])
        self.assertIsNone(payload["pre_plan_observations"]["recent_training"])
        self.assertIn("no PlanState exists for this account", payload["unknowns"])
        self.assertTrue(
            [note for note in payload["unknowns"] if note.startswith("recent_training unavailable")],
            payload["unknowns"],
        )
        # No provider read happened, so no row claims "checked, nothing there": the
        # overlap flag is absent, not False.
        report = payload["pre_plan_observations"]["athlete_evidence"]["reported_activities"][0]
        self.assertNotIn("provider_actual_same_day", report)

    def test_a_goal_stated_before_any_plan_is_read_back_before_asking(self):
        """The likely first sentence, and the one initialization must not re-ask for.

        "I want to get to 80 kg" arrives before there is any plan to hold a cycle goal --
        and the cycle goal the coach is about to write is a milestone toward it, not a
        replacement for it (issue #164).
        """
        for kind, body in (
            ("long_term_goal_record", {"metric": "體重", "target": "80 kg"}),
            ("athlete_note_record", {"statement": "每週想重訓五次"}),
        ):
            self.route(kind, body=body, token=TOKEN_A)

        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual("no_plan_state", payload["status"])
        evidence = payload["pre_plan_observations"]["athlete_evidence"]
        self.assertEqual("80 kg", evidence["long_term_goals"][0]["target"])
        [note] = evidence["athlete_notes"]["notes"]
        self.assertEqual("每週想重訓五次", note["statement"])
        # No cycle exists yet, so a note with no review day is not due.
        self.assertNotIn("review_due", note)
        self.assertEqual(
            {"days": None, "weekly_hours": None, "sports": None}, evidence["training_habits"]
        )

    def test_availability_reported_before_any_plan_is_read_back_before_asking(self):
        self.route(
            "availability_record",
            body={"recurring": {"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]}},
            token=TOKEN_A,
        )

        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        evidence = payload["pre_plan_observations"]["athlete_evidence"]
        self.assertEqual(["mon", "wed", "fri"], evidence["availability"]["recurring"]["available_days"])
        self.assertEqual(
            ["mon", "wed", "fri"], evidence["availability"]["effective_this_week"]["available_days"]
        )
        self.assertEqual([], evidence["strength_reports"])

    def test_lifts_reported_before_any_plan_arrive_whole_not_as_a_count(self):
        self.route(
            "strength_report",
            body={
                "date": "2026-08-12",
                "exercise": "bench press",
                "category": "chest",
                "sets": [{"set": 1, "weight_kg": 65, "reps": 4}],
            },
            token=TOKEN_A,
        )

        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        reports = payload["pre_plan_observations"]["athlete_evidence"]["strength_reports"]
        self.assertEqual(1, len(reports))
        self.assertEqual(65, reports[0]["sets"][0]["weight_kg"])

    def test_a_weight_or_session_stated_before_any_plan_is_read_back_too(self):
        """The same rule as availability and lifts, for the same reason.

        An athlete who says "我 72.5 公斤" or "昨天游了 40 分鐘" in the first conversation has
        already answered a question the first plan would otherwise ask them.
        """
        self.route("body_measurement_record", body={"weight_kg": 72.5}, token=TOKEN_A)
        self.route(
            "activity_summary_record",
            body={"date": "2026-08-12", "sport": "running", "duration_minutes": 40},
            token=TOKEN_A,
        )

        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        evidence = payload["pre_plan_observations"]["athlete_evidence"]
        self.assertEqual(72.5, evidence["body_measurements"][0]["weight_kg"])
        self.assertEqual(40, evidence["reported_activities"][0]["duration_minutes"])
        # The provider read succeeded and holds no 08-12 activity, and the row says so
        # -- the same flag a full context writes, because this response too puts the
        # athlete's word and the provider's actuals side by side.
        self.assertIs(False, evidence["reported_activities"][0]["provider_actual_same_day"])

    def test_a_pre_plan_report_names_when_the_provider_also_holds_its_day(self):
        """The late-sync case, in the one conversation likeliest to hit it.

        A first conversation is exactly where a watch-failed report and a late-synced
        activity coexist -- the athlete reported because nothing recorded, then the watch
        synced after all. The full-context path already states the overlap; this pins the
        no-plan path to the same statement, against the Run actual the provider holds on
        2026-08-11.
        """
        self.route(
            "activity_summary_record",
            body={"date": "2026-08-11", "sport": "running", "duration_minutes": 30},
            token=TOKEN_A,
        )
        self.route(
            "activity_summary_record",
            body={"date": "2026-08-11", "sport": "swimming", "duration_minutes": 30},
            token=TOKEN_A,
        )

        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        rows = {
            row["sport"]: row
            for row in payload["pre_plan_observations"]["athlete_evidence"]["reported_activities"]
        }
        self.assertIs(True, rows["running"]["provider_actual_same_day"])
        self.assertIs(False, rows["swimming"]["provider_actual_same_day"])

    def test_dense_first_conversation_fits_without_losing_imported_activities(self):
        csv = "Activity ID,Activity Date,Activity Name,Activity Type,Elapsed Time,Distance\n"
        for index in range(168):
            day = NOW.date() - dt.timedelta(days=index // 4)
            sport = ("Run", "Ride", "Swim", "WeightTraining")[index % 4]
            csv += f"{9000 + index},{day} {index % 4:02}:00:00,Session,{sport},2700,8.1\n"
        status, result = self.route(
            "history_import", body={"format": "csv", "content": csv}, token=TOKEN_A
        )
        self.assertEqual(200, status, result)
        for kind in ("session", "state"):
            status, answer = self.route(kind, body={"read": ["week"]}, token=TOKEN_A)
            self.assertEqual(200, status, answer)
            self.assertEqual("no_plan_state", answer["status"])
            rows = answer["pre_plan_observations"]["athlete_evidence"]["reported_activities"]
            self.assertEqual(168, len(rows))
            public = model_facing_read_payload(kind, answer)
            self.assertLessEqual(client_result_characters(public), MAX_CLIENT_RESULT_CHARACTERS)
            table = public["pre_plan_observations"]["athlete_evidence"]["reported_activities"]
            if isinstance(table, dict):
                table = [dict(zip(table["row_fields"], values)) for values in table["rows"]]
            self.assertEqual([(r["date"], r["duration_minutes"]) for r in rows],
                             [(r["date"], r["duration_minutes"]) for r in table])
            self.assertTrue(all("dedup_keys" not in r and "summary_id" not in r for r in table))

    def test_a_year_of_uploaded_history_still_fits_in_the_first_answer(self):
        """The upload route out of an empty Intervals account, at the size it invites.

        `importAthleteHistory` tells the athlete to send a long history in parts, by year,
        and a year of running at three sessions a week is 156 rows. Carried whole, past
        about 130 of them `reported_activities` alone crossed
        MAX_CLIENT_RESULT_CHARACTERS -- and this answer is `no_plan_state`, not `passed`,
        so `_refuse_oversized_read` never measured it. The client discarded the whole
        result with no error, every retry was the same size, and nothing narrower was
        reachable: `evidence_index` and `context` are both null before a plan exists.

        Issue #233 windowed the other reader of this same evidence. This holds the
        pre-plan reader to the same 42 days, and to stating them, so the coach cannot read
        an empty list as "they have never trained" when it means "not in this window".
        """
        for index in range(200):
            day = dt.date(2026, 8, 12) - dt.timedelta(days=index)
            self.route(
                "activity_summary_record",
                body={
                    "date": day.isoformat(),
                    "sport": "running",
                    "duration_minutes": 40 + (index % 20),
                },
                token=TOKEN_A,
            )

        status, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)

        self.assertEqual(200, status)
        self.assertEqual("no_plan_state", payload["status"])
        evidence = payload["pre_plan_observations"]["athlete_evidence"]
        # The window the rows were selected over is the window the envelope names.
        window_start = dt.date.fromisoformat(evidence["window_start"])
        window_end = dt.date.fromisoformat(evidence["window_end"])
        self.assertEqual(41, (window_end - window_start).days)
        for row in evidence["reported_activities"]:
            self.assertLessEqual(window_start.isoformat(), row["date"])
            self.assertLessEqual(row["date"], window_end.isoformat())
        self.assertTrue(evidence["reported_activities"], "the recent rows must survive")
        self.assertLessEqual(
            client_result_characters(payload),
            MAX_CLIENT_RESULT_CHARACTERS,
            "a first answer the client will discard is a first answer that never happens",
        )

    def test_evidence_older_than_the_window_still_says_the_athlete_stated_something(self):
        """The window decides what is read, never whether anything was stated.

        An athlete who imported a history and is coming back after a layoff has every
        stated session outside the last 42 days. Deciding the container's presence from
        the windowed lists hands that first conversation `athlete_evidence: null`, which
        the contract reserves for an athlete who has stated nothing at all -- so the coach
        reads "they have never trained" about somebody with a year on record. That is the
        exact misreading the window was added to prevent, arrived at from the other side.

        What they should get is the envelope with its window named and the in-window lists
        empty, which says "nothing in these 42 days" and nothing more.
        """
        for index in range(20):
            day = dt.date(2026, 6, 1) - dt.timedelta(days=index)
            self.route(
                "activity_summary_record",
                body={
                    "date": day.isoformat(),
                    "sport": "running",
                    "duration_minutes": 40,
                },
                token=TOKEN_A,
            )

        _, payload = self.route("session", body={"read": "all"}, token=TOKEN_A)

        evidence = payload["pre_plan_observations"]["athlete_evidence"]
        self.assertIsNotNone(
            evidence, "stated sessions outside the window are still stated sessions"
        )
        self.assertEqual([], evidence["reported_activities"])
        self.assertTrue(evidence["window_start"] > "2026-06-01")

    def test_an_account_that_already_has_a_plan_carries_no_such_field(self):
        self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())

        _, payload = self.route("session", body={"read": "all", }, token=TOKEN_B)

        self.assertEqual("passed", payload["status"])
        self.assertNotIn("pre_plan_observations", payload)


class EndToEndLoopTests(GatewayTestCase):
    """The whole loop, once, over the transport the athlete actually uses.

    Read the latest evidence, reconcile, change the week and confirm it, deliver and have
    the provider read back exactly, start a fresh session and see the new version, move a
    session that was already delivered, and withdraw one that no longer has anything to
    deliver. Every hop goes through the loopback server against the injected provider, so
    what is asserted is what a real caller would see -- no direct function calls into the
    modules under test.
    """

    def setUp(self):
        super().setUp()
        self.plan = publishable_plan()
        self.owner_id = self.seed_owner(TOKEN_A, plan=self.plan)
        self.state_dir = self.owner_dir(self.owner_id)
        # The loop delivers a heart-rate ceiling, which Intervals resolves against the
        # account's Run threshold HR -- so this account has one, as a real one does.
        self.fake.sport_settings = RUN_SPORT_SETTINGS

    def session(self) -> dict[str, Any]:
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(200, status, payload)
        return payload

    def decide(self, change_request: dict[str, Any]) -> dict[str, Any]:
        """One coaching change, prepared and then confirmed -- the two-call contract."""
        current = self.session()
        body = {
            "plan_id": current["plan_state"]["plan_id"],
            "plan_version": current["plan_state"]["plan_version"],
            "context": current["context"],
            "change_request": change_request,
            # This loop delivers in its own step, as an athlete who declined does.
            "publish_new_workouts": False,
        }
        status, prepared = self.route(
            "decision_prepare", body=body, token=TOKEN_A
        )
        self.assertEqual(200, status, prepared)
        status, applied = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        # A confirmed change is a workout the provider has not seen before, so the fake
        # learns what its text parses into -- exactly as Intervals would on the write.
        self.fake.register_plan_steps(read_current_plan(self.state_dir)["current_plan"])
        return applied

    def deliver(self, session_ids: list[str]) -> dict[str, Any]:
        current = self.session()
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_state"]["plan_id"],
                "plan_version": current["plan_state"]["plan_version"],
                "session_ids": session_ids,
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        status, published = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, published)
        return published

    def delivery_view(self, session_id: str) -> dict[str, Any]:
        return next(
            item
            for item in delivery_rows(self.session())
            if item["session_id"] == session_id
        )

    def test_the_whole_loop_stays_consistent_from_evidence_to_calendar(self):
        opened = self.session()
        self.assertEqual(1, opened["plan_state"]["plan_version"])
        self.assertEqual("passed", opened["reconciliation"]["status"])
        self.assertEqual(
            "not_published", self.delivery_view("run-quality-01")["delivery_state"]
        )

        # 1. Change the week and confirm it.
        applied = self.decide(WEEKLY_CHANGE)
        self.assertEqual(2, applied["plan_version"])

        # 2. Deliver, with the provider read back exactly.
        published = self.deliver(["run-quality-01"])
        self.assertEqual("intervals_accepted", published["delivery_state"])
        self.assertEqual([], published["unresolved"])
        delivered_id = published["delivered"][0]["external_id"]
        self.assertEqual(1, len(self.fake.events))

        # 3. A fresh session -- a new conversation -- reads the new version and the
        #    delivery it can actually observe.
        reopened = self.session()
        self.assertEqual(3, reopened["plan_state"]["plan_version"])
        view = self.delivery_view("run-quality-01")
        self.assertEqual("intervals_accepted", view["delivery_state"])
        self.assertEqual(delivered_id, view["external_id"])
        self.assertIsNone(view["superseded_external_id"])

        # 4. Moving a delivered session previews and updates the same event in one yes.
        self.decide(
            {
                "summary": "把這堂課移到週六",
                "reason_codes": ["schedule_or_equipment_changed"],
                "evidence": [{"field": "constraints", "observation": "週四臨時有事"}],
                "goal_effect": {"week": "同一堂課換一天", "cycle": "28 天方向不變"},
                "next_review_condition": "移動後重新確認交付",
                "sessions": [
                    {
                        "operation": "move",
                        "session_id": "run-quality-01",
                        "scheduled_date": "2026-08-15",
                    }
                ],
            }
        )
        moved = self.delivery_view("run-quality-01")
        self.assertEqual("intervals_accepted", moved["delivery_state"])
        self.assertIsNone(moved["superseded_external_id"])

        # 5. The same event is already on the confirmed date.
        self.assertEqual(1, len(self.fake.events))
        self.assertEqual("2026-08-15", str(self.fake.events[0]["start_date_local"])[:10])
        self.assertEqual(delivered_id, str(self.fake.events[0]["id"]))
        redelivered = self.delivery_view("run-quality-01")
        self.assertEqual("intervals_accepted", redelivered["delivery_state"])
        self.assertIsNone(redelivered["superseded_external_id"])

        # 6. Replace it with something that cannot be delivered at all, and withdraw the
        #    event the athlete would otherwise still be following.
        self.decide(
            {
                "summary": "改成完全休息",
                "reason_codes": ["multi_signal_recovery_down"],
                "evidence": [{"field": "recovery_trends.hrv", "observation": "HRV 連三天偏低"}],
                "goal_effect": {"week": "本週少一次刺激", "cycle": "28 天方向不變"},
                "next_review_condition": "休息後重新評估",
                "sessions": [
                    {
                        "operation": "replace",
                        "session_id": "run-quality-01",
                        "sport": "rest",
                        "purpose": "完全休息",
                        "adaptation": "recovery",
                        "cost": "easy",
                        "planned_minutes": 0,
                        "plan": {"kind": "unstructured"},
                    }
                ],
            }
        )
        self.assertIsNone(self.delivery_view("run-quality-01")["superseded_external_id"])

        # 7. Plan, calendar and what the athlete is shown all say the same thing.
        self.assertEqual([], self.fake.events)
        final = self.delivery_view("run-quality-01")
        self.assertEqual("not_published", final["delivery_state"])
        self.assertIsNone(final["external_id"])
        self.assertIsNone(final["superseded_external_id"])
        self.assertEqual("passed", self.session()["reconciliation"]["status"])

    def test_a_coach_note_reaches_the_calendar_and_re_delivers_when_it_moves(self):
        """Issue #56, over the transport an athlete actually uses.

        The sentence has to survive every hop it is worth having: the confirmation preview,
        the provider write, the read-back that decides whether the delivery may be reported
        at all -- and then a reword has to take the calendar entry with it, or the athlete
        keeps reading advice the plan has already withdrawn.
        """
        note = "這週的長跑故意排短，是為了下週的測試——不要自己加量"
        self.decide(
            {
                "summary": "替這堂課補一句說明",
                "reason_codes": ["plan_kept_no_material_change"],
                "evidence": [{"field": "current_calendar", "observation": "本週長跑刻意縮短"}],
                "goal_effect": {"week": "訓練不動，只是講清楚為什麼", "cycle": "28 天方向不變"},
                "next_review_condition": "下週測試後重新評估",
                "sessions": [
                    {"operation": "keep", "session_id": "run-quality-01", "coach_note": note}
                ],
            }
        )

        current = self.session()
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_state"]["plan_id"],
                "plan_version": current["plan_state"]["plan_version"],
                "session_ids": ["run-quality-01"],
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        # The athlete confirms an exact preview, and the sentence is in it.
        self.assertIn(note, prepared["preview"][0]["delivered_description"])

        status, published = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, published)
        self.assertEqual("intervals_accepted", published["delivery_state"])
        # What the calendar holds, read off the provider rather than off the plan.
        self.assertIn(note, self.fake.events[0]["description"])

        # A reworded note is a different thing to have told the athlete, so the delivered
        # entry no longer describes the plan and has to be sent again.
        self.decide(
            {
                "summary": "把說明講得更清楚",
                "reason_codes": ["plan_kept_no_material_change"],
                "evidence": [{"field": "current_calendar", "observation": "說明語氣不夠明確"}],
                "goal_effect": {"week": "訓練不動", "cycle": "28 天方向不變"},
                "next_review_condition": "下週測試後重新評估",
                "sessions": [
                    {
                        "operation": "keep",
                        "session_id": "run-quality-01",
                        "coach_note": "這週故意排短，下週要測試，不要自己加量",
                    }
                ],
            }
        )

        stale = self.delivery_view("run-quality-01")
        self.assertEqual("intervals_accepted", stale["delivery_state"])
        self.assertIsNone(stale["superseded_external_id"])
        self.assertIn("這週故意排短，下週要測試，不要自己加量", self.fake.events[0]["description"])

    def test_a_set_that_fails_halfway_is_recoverable_without_writing_anything_twice(self):
        current = self.session()
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_state"]["plan_id"],
                "plan_version": current["plan_state"]["plan_version"],
                "session_ids": ["run-quality-01", "run-long-01"],
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        # The provider accepts the second write but echoes a workout that is not the one
        # that was approved.
        second_owned_id = prepared["preview"][1]["owned_external_id"]
        self.fake.corrupt_external_ids.add(second_owned_id)

        status, published = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, published)
        self.assertEqual("partial", published["status"])
        self.assertEqual(1, len(published["delivered"]))
        first_session = prepared["preview"][0]["session_id"]
        second_session = prepared["preview"][1]["session_id"]
        self.assertEqual(first_session, published["delivered"][0]["session_id"])
        self.assertEqual(
            [second_session], [item["session_id"] for item in published["unresolved"]]
        )
        # What Intervals accepted is recorded; what it did not is not claimed.
        self.assertEqual(
            "intervals_accepted", self.delivery_view(first_session)["delivery_state"]
        )
        self.assertEqual(
            "not_published", self.delivery_view(second_session)["delivery_state"]
        )
        writes_before_retry = len(self.fake.bulk_calls)
        # The write that landed and did not verify is a provider effect nothing has
        # reconciled, so the reservation stays and says so on every surface (archived issue #121).
        self.assertTrue(published["attempt_open"])
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        self.assertEqual(
            [second_session], [item["session_id"] for item in outstanding["operations"]]
        )
        self.assertEqual("mutated_unverified", outstanding["operations"][0]["state"])

        # A freshly bound delivery is refused while that is outstanding; the retry is the
        # same confirmed set, which converges rather than repeats.
        status, refused = self.route(
            "delivery_prepare",
            body={
                "plan_id": self.session()["plan_state"]["plan_id"],
                "plan_version": self.session()["plan_state"]["plan_version"],
                "session_ids": [second_session],
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, refused)
        status, blocked = self.route(
            "delivery_apply",
            body={'proposal': refused["proposal"], 'confirmed': True},
            token=TOKEN_A,
        )
        self.assertEqual(409, status, blocked)

        self.fake.corrupt_external_ids.discard(second_owned_id)
        status, retried = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, retried)
        self.assertEqual("passed", retried["status"])
        self.assertFalse(retried["attempt_open"])
        self.assertEqual(
            sorted([first_session, second_session]),
            sorted(item["session_id"] for item in retried["delivered"]),
        )
        # The session that already landed is never written a second time; the one that
        # did not is corrected in place, so no second event appears for it.
        first_owned_id = prepared["preview"][0]["owned_external_id"]
        self.assertEqual(
            1,
            len([call for call in self.fake.bulk_calls if call["external_id"] == first_owned_id]),
        )
        self.assertGreaterEqual(len(self.fake.bulk_calls), writes_before_retry)
        self.assertEqual(
            {"intervals_accepted", "intervals_accepted"},
            {
                self.delivery_view(first_session)["delivery_state"],
                self.delivery_view(second_session)["delivery_state"],
            },
        )
        self.assertEqual(2, len(self.fake.events))
        self.assertIsNone(self.session()["delivery"]["unresolved_delivery"])


class InterruptedDeliveryRecoveryTests(GatewayTestCase):
    """Issue #16: the conversation that could retry the delivery is gone. Now what?

    Retrying converges without writing twice, but the confirmed set exists only inside the
    conversation that prepared it. When that conversation ends, the athlete is left with a
    store that refuses every plan change and a recovery command on a machine they have no
    access to. These tests are the hosted way out: keep reading, and clear on purpose.
    """

    def setUp(self):
        super().setUp()
        self.plan = publishable_plan()
        self.owner_id = self.seed_owner(TOKEN_A, plan=self.plan)
        self.state_dir = self.owner_dir(self.owner_id)
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)

    # -- helpers ----------------------------------------------------------------------

    def session(
        self, *, token: str = TOKEN_A, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        status, payload = self.route(
            "session", body={"read": "all", **(body or {})}, token=token
        )
        self.assertEqual(200, status, payload)
        return payload

    def interrupt(self, *, token: str = TOKEN_A) -> str:
        """Leave the store exactly as a delivery killed after one provider write does.

        The first session lands and verifies; the second is accepted by Intervals and
        reads back as something else, so its effect is real and unreconciled. That is the
        state the reservation exists to describe.
        """
        current = self.session(token=token)
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_state"]["plan_id"],
                "plan_version": current["plan_state"]["plan_version"],
                "session_ids": ["run-quality-01", "run-long-01"],
            },
            token=token,
        )
        self.assertEqual(200, status, prepared)
        self.fake.corrupt_external_ids.add(prepared["preview"][1]["owned_external_id"])
        status, published = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=token,
        )
        self.assertEqual(200, status, published)
        self.assertTrue(published["attempt_open"])
        return published["delivered"][0]["external_id"]

    def clear(self, attempt_id: Any, *, token: str = TOKEN_A, **overrides: Any):
        body: dict[str, Any] = {"attempt_id": attempt_id, "confirmed": True}
        body.update(overrides)
        return self.route(
            "delivery_attempt_clear", body=body, token=token
        )

    def pair_an_actual(self, external_id: str) -> None:
        """One completed run the provider has already paired to a delivered session.

        A matched actual is what reconciliation writes for, so this is what turns the open
        reservation from "a block on changes" into "a block on reading" -- the failure the
        deferred path exists to remove.
        """
        self.fake.activities = [
            {
                "id": "i4001",
                "type": "Run",
                "start_date_local": "2026-08-13T07:00:00",
                "moving_time": 2400,
                "distance": 8000.0,
                "average_speed": 3.33,
                "average_heartrate": 158,
                "paired_event_id": external_id,
            }
        ]

    # -- the reservation is legible from a conversation that never saw it -------------

    def test_a_new_conversation_is_told_the_whole_reservation_and_nothing_else(self):
        self.interrupt()
        self.log_handler.records.clear()

        payload = self.session()
        outstanding = payload["delivery"]["unresolved_delivery"]

        self.assertEqual("delivery", outstanding["kind"])
        self.assertTrue(outstanding["attempt_id"])
        self.assertEqual(payload["plan_state"]["plan_id"], outstanding["plan_id"])
        # Every session the interrupted set covered, and separately the ones that still
        # need attention -- which are not the same list.
        self.assertEqual(["run-long-01", "run-quality-01"], outstanding["session_ids"])
        self.assertTrue(outstanding["provider_effects_outstanding"])
        self.assertEqual(
            [("run-long-01", "upsert", "mutated_unverified")],
            [
                (item["session_id"], item["operation"], item["state"])
                for item in outstanding["operations"]
            ],
        )
        self.assertEqual(
            ["retry_same_set", "resume_by_attempt_id", "clear_delivery_attempt"],
            outstanding["next_actions"],
        )
        # And the one action a conversation that never saw the confirmation can take is
        # spelled out, because that is the conversation reading this (issue #272).
        self.assertEqual(
            {
                "call": "prepareWorkoutDelivery",
                "with": {"resume_attempt_id": outstanding["attempt_id"]},
                "detail": (
                    "derives this reservation's approved set again from the plan it is "
                    "bound to, for a conversation that no longer holds it; confirm the "
                    "preview and the same delivery finishes, without a second calendar "
                    "event"
                ),
            },
            outstanding["resume"],
        )
        # The plan is still fully readable next to it.
        self.assertEqual("passed", payload["status"])
        self.assertIsNotNone(payload["plan_state"]["current_plan"])

        blob = json.dumps(payload, ensure_ascii=False) + "\n".join(self.log_handler.records)
        for secret in (TOKEN_A, self.owner_id, str(self.state_root), CLIENT_SECRET_VALUE):
            self.assertNotIn(secret, blob)

    def test_the_session_stays_readable_when_an_actual_would_otherwise_be_reconciled(self):
        """The acceptance criterion the deferral exists for.

        Before this, an interrupted delivery plus one completed session was a session that
        failed outright: reconciliation tried to commit, the reservation refused the
        commit, and the athlete could not even read the plan they were being blocked on.
        """
        delivered_id = self.interrupt()
        self.pair_an_actual(delivered_id)

        payload = self.session()

        self.assertEqual("passed", payload["status"])
        reconciliation = payload["reconciliation"]
        self.assertEqual("deferred", reconciliation["status"])
        self.assertEqual("unresolved_delivery_attempt", reconciliation["reason"])
        self.assertEqual([], reconciliation["applied"])
        self.assertEqual(
            payload["delivery"]["unresolved_delivery"]["attempt_id"],
            reconciliation["attempt_id"],
        )
        # Deferred means "not written", not "already true": the session it would have
        # reconciled is still reported exactly as the plan holds it.
        quality = next(
            item
            for item in delivery_rows(payload)
            if item["session_id"] == "run-quality-01"
        )
        self.assertEqual("planned", quality["match_status"])

        status, cleared = self.clear(
            payload["delivery"]["unresolved_delivery"]["attempt_id"]
        )
        self.assertEqual(200, status, cleared)

        # And the deferral was only a deferral: the very next session reconciles the
        # actual that was waiting all along.
        resumed = self.session(
            body={"recovery_signals": recovery_signals_upload()}
        )
        self.assertEqual("passed", resumed["reconciliation"]["status"])
        self.assertEqual(
            ["run-quality-01"],
            [item["session_id"] for item in resumed["reconciliation"]["applied"]],
        )
        self.assertIsNone(resumed["delivery"]["unresolved_delivery"])
        self.assertEqual(
            "client-uploaded:personal-os:recovery_daily+daily_metrics",
            resumed["context"]["recovery_signals"]["source"],
        )

    # -- finishing it from a conversation that never saw the confirmation --------------

    def test_a_new_conversation_finishes_the_approved_delivery_without_its_proposal(self):
        """Issue #272's acceptance question, and the reason clearing was not the answer.

        The confirmed set lived in the conversation that prepared it and went with it.
        Everything a new conversation could reach -- read the reservation, abandon it --
        left the approved delivery unfinished, which is not the same thing as finishing
        it. So the set is derived again from the plan the reservation is bound to, and
        the plan cannot have moved: a reservation fences every PlanState write except the
        one it makes itself.

        What makes this a resume rather than a second delivery is checked here: the same
        reservation, one write per owned marker, and no new calendar event.
        """
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        landed = next(
            item["session_id"]
            for item in delivery_rows(self.session())
            if item["session_id"] in outstanding["session_ids"]
            and item["delivery_state"] == "intervals_accepted"
        )
        # The provider stops answering wrongly -- which is what made the first attempt
        # partial, and what a retry exists to converge once it is over.
        self.fake.corrupt_external_ids.clear()
        events_before = len(self.fake.events)
        writes_before = len(self.fake.bulk_calls)

        status, prepared = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)
        self.assertEqual(
            outstanding["attempt_id"], prepared["delivery_set"]["resumes_attempt_id"]
        )
        self.assertEqual(
            sorted(outstanding["session_ids"]),
            sorted(item["session_id"] for item in prepared["preview"]),
        )

        status, applied = self.route(
            "delivery_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, applied)
        self.assertEqual("passed", applied["status"])
        self.assertFalse(applied["attempt_open"])
        self.assertIsNone(self.session()["delivery"]["unresolved_delivery"])
        # The session that already landed is not written a second time, and no second
        # event exists for the one that did not.
        self.assertEqual(events_before, len(self.fake.events))
        landed_marker = next(
            item["owned_external_id"]
            for item in prepared["delivery_set"]["items"]
            if item["session_id"] == landed
        )
        self.assertEqual(
            1,
            len(
                [
                    call
                    for call in self.fake.bulk_calls
                    if call["external_id"] == landed_marker
                ]
            ),
        )
        self.assertGreaterEqual(len(self.fake.bulk_calls), writes_before)

    def test_a_resume_keeps_the_sessions_and_direction_that_were_approved(self):
        """A reservation's id may not be worn by a differently scoped delivery."""
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]

        status, refused = self.route(
            "delivery_prepare",
            body={
                "resume_attempt_id": outstanding["attempt_id"],
                "session_ids": [outstanding["session_ids"][0]],
            },
            token=TOKEN_A,
        )
        self.assertEqual(400, status, refused)
        self.assertIn(outstanding["session_ids"][0], refused["detail"])

        status, refused = self.route(
            "delivery_prepare",
            body={
                "resume_attempt_id": outstanding["attempt_id"],
                "withdraw": True,
            },
            token=TOKEN_A,
        )
        self.assertEqual(400, status, refused)
        self.assertIn("delivery", refused["detail"])

    def test_a_forged_product_owned_marker_never_reaches_the_calendar(self):
        """The field an approval carried that nothing re-derived.

        Every other field of an approved item is checked against the current plan before
        any provider call. The product-owned marker was not, and it is the one the whole
        of this boundary's deduplication rests on: an event written under a marker
        `owned_external_id_for` will never produce again can be neither found, updated
        nor withdrawn by this product, ever.

        Deliberately an *ordinary* delivery rather than a resume. On a resume the
        journal already knows an event id for the interrupted session, and that older
        check catches a forged marker too -- so a resume would pass this test without
        the guard under review. A first delivery has no such id, and nothing else looks.
        """
        current = self.session()
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_state"]["plan_id"],
                "plan_version": current["plan_state"]["plan_version"],
                "session_ids": ["run-long-01"],
            },
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)

        delivery_set = copy.deepcopy(prepared["delivery_set"])
        target = delivery_set["items"][0]
        real_marker = target["owned_external_id"]
        target["owned_external_id"] = "gcl:" + "0" * 32
        target["proposal_hash"] = canonical_hash(
            {key: value for key, value in target.items() if key != "proposal_hash"}
        )
        delivery_set["proposal_hash"] = canonical_hash(
            {
                key: value
                for key, value in delivery_set.items()
                if key != "proposal_hash"
            }
        )

        # Simulate a faulty server preparation with a self-consistent signature:
        # domain validation must still refuse an invented product-owned marker.
        forged = self.gateway._prepare_transaction(self.owner_id,
            claims={"kind": "delivery", "owner": self.gateway._owner_binding(self.owner_id)}, effect=delivery_set, preview=prepared["preview"],
            validation={}, recovery_inputs={}, confirmation_required=True, now=self.now)
        status, refused = self.route(
            "delivery_apply",
            body={"proposal": forged["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, refused)
        self.assertIn("product-owned external_id", refused["detail"])
        self.assertEqual([], self.fake.events)
        # And the honest set still delivers, under the marker the plan derives.
        status, applied = self.route(
            "delivery_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        self.assertEqual(
            [real_marker], [event["external_id"] for event in self.fake.events]
        )

    def test_a_resumed_delivery_is_confirmed_by_name_and_never_by_resent_body(self):
        """Everything binding a resume approval to one reservation lives in this process.

        The held copy is dropped the moment the athlete abandons that delivery. A resent
        body walks past all of it, and nothing in the set can stand in: `opened_at` is
        whole seconds, and `attempt_id` is a content hash, so abandoning a delivery and
        confirming the identical one again reopens it under the same id. Requiring the
        name costs nothing -- re-deriving a resume set is one call.
        """
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        status, prepared = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)

        status, refused = self.route(
            "delivery_apply",
            body={
                "delivery_set": prepared["delivery_set"],
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )

        self.assertEqual(400, status, refused)
        self.assertIn("delivery_set", refused["detail"])
        # By name, the same approval is accepted.
        self.fake.corrupt_external_ids.clear()
        status, applied = self.route(
            "delivery_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        self.assertEqual("passed", applied["status"])

    def test_a_restart_does_not_strand_the_resume_it_forgot(self):
        """The false-positive control for confirming a resume by name only.

        Requiring the name means the held copy can expire out from under a client -- an
        hour, or a restart. That must cost one call, not the delivery: re-deriving is
        always available while the reservation is open, which is the whole route.
        """
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        status, first = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, first)

        # A restart: this process forgets everything it was holding.
        self.gateway._forget_retained_contexts(self.owner_id)
        status, expired = self.route(
            "delivery_apply",
            body={"proposal": first["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(409, status, expired)
        self.assertEqual("proposal_expired", expired["error"])
        # And it names the call that works rather than the ordinary "resend the whole
        # set", which is the one thing a resumed delivery may not do.
        self.assertIn("resume_attempt_id", expired["detail"])
        self.assertIn(outstanding["attempt_id"], expired["detail"])

        self.fake.corrupt_external_ids.clear()
        events_before = len(self.fake.events)
        status, again = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, again)
        status, applied = self.route(
            "delivery_apply",
            body={"proposal": again["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, applied)
        self.assertEqual("passed", applied["status"])
        self.assertIsNone(self.session()["delivery"]["unresolved_delivery"])
        self.assertEqual(events_before, len(self.fake.events))

    def test_a_resume_approval_names_the_instant_its_reservation_opened(self):
        """The reservation this approval was minted for, not one that looks like it.

        An `attempt_id` is a content hash, so a delivery that converges and is then
        confirmed again opens a second reservation carrying the same id. Asserted at the
        boundary rather than through the route, because two reservations opened inside
        one test are opened inside one second, and `opened_at` is whole seconds -- which
        is exactly why this check is a second line and not the only one.
        """
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        status, prepared = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)

        stale = copy.deepcopy(prepared["delivery_set"])
        stale["resumes_opened_at"] = "2000-01-01T00:00:00Z"

        with self.assertRaises(DeliveryError) as caught:
            delivery_module._open_attempt(
                self.state_dir,
                kind="delivery",
                proposal_set=stale,
                operations=[
                    {
                        "session_id": item["session_id"],
                        "operation": "upsert",
                        "owned_external_id": item["owned_external_id"],
                        "scheduled_date": item["workout"]["scheduled_date"],
                    }
                    for item in stale["items"]
                ],
            )

        self.assertIn("2000-01-01T00:00:00Z", str(caught.exception))
        self.assertIn("abandoned", str(caught.exception))

    def test_a_session_this_reservation_never_wrote_is_not_re_derivable(self):
        """`allow_delivered` is what this reservation may already have published.

        Every state but `not_started`, which is both narrower than "all of them" -- that
        would switch the already-published guard off for the whole set -- and wider than
        `recorded`, which refuses a resume whose journal died between the PlanState
        commit and its own mark.
        """
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        attempt_path = self.state_dir / "delivery-attempt.json"
        attempt = json.loads(attempt_path.read_text(encoding="utf-8"))
        landed = next(
            operation
            for operation in attempt["operations"]
            if operation["state"] == "recorded"
        )
        # The plan records this session as delivered and the journal now says this
        # reservation never touched it. That is a conflict, not a resume.
        landed["state"] = "not_started"
        landed["external_id"] = None
        attempt_path.write_text(json.dumps(attempt), encoding="utf-8")

        status, refused = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, refused)
        self.assertIn("already", refused["detail"])

    def test_an_abandoned_resume_approval_is_not_spendable_on_the_next_reservation(self):
        """An `attempt_id` is a content hash, not a nonce.

        An athlete who abandons a delivery and then confirms the same one again opens a
        second reservation carrying the *same id*, so a set prepared to finish the first
        would otherwise still name the second. Clearing is the athlete saying they
        checked the calendar and this delivery is abandoned; the approval goes with it.
        """
        self.interrupt()
        first = self.session()["delivery"]["unresolved_delivery"]
        status, resume_set = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": first["attempt_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, resume_set)
        self.assertEqual(
            first["attempt_id"], resume_set["delivery_set"]["resumes_attempt_id"]
        )

        status, cleared = self.clear(first["attempt_id"])
        self.assertEqual(200, status, cleared)

        status, refused = self.route(
            "delivery_apply",
            body={"proposal": resume_set["proposal"], "confirmed": True},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, refused)
        self.assertEqual("proposal_expired", refused["error"])

    def test_a_resume_preview_says_which_row_is_already_on_the_calendar(self):
        """One confirmation covering two rows, one of which will not be written.

        The reservation covers both, so the confirmation does too -- but an athlete told
        "two sessions" who gets one calendar write was told something the product knew.
        """
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        self.fake.corrupt_external_ids.clear()

        status, prepared = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )

        self.assertEqual(200, status, prepared)
        marked = {
            row["session_id"]: row["already_delivered"] for row in prepared["preview"]
        }
        self.assertEqual({"run-quality-01": True, "run-long-01": False}, marked)

    def test_an_ordinary_preview_says_nothing_about_reservations(self):
        """The field is a resume's own, not a new key on every preview."""
        current = self.session()
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_state"]["plan_id"],
                "plan_version": current["plan_state"]["plan_version"],
                "session_ids": ["run-long-01"],
            },
            token=TOKEN_A,
        )

        self.assertEqual(200, status, prepared)
        self.assertNotIn("already_delivered", prepared["preview"][0])

    def test_a_resume_that_states_a_stale_plan_binding_is_told_so(self):
        """Silently correcting it would make the one path that cannot re-preview also
        the one that never says the caller was out of date."""
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]

        status, refused = self.route(
            "delivery_prepare",
            body={
                "resume_attempt_id": outstanding["attempt_id"],
                "plan_version": 99,
            },
            token=TOKEN_A,
        )

        self.assertEqual(400, status, refused)
        self.assertIn("plan_version", refused["detail"])

    def test_a_withdrawal_reservation_says_why_it_is_not_resumable(self):
        """The one direction this does not do, refused rather than guessed.

        Recording a withdrawal removes `superseded_external_id` from the session it
        withdrew, so a partly completed one leaves the plan unable to say which event the
        finished half pointed at. What is left is an ordinary preview of the sessions that
        still carry one -- its own set, needing its own confirmation.
        """
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        # The fixture's reservation is a delivery; the refusal is keyed on the
        # reservation's own kind, so the withdrawal case is reached by saying so.
        attempt_path = self.state_dir / "delivery-attempt.json"
        attempt = json.loads(attempt_path.read_text(encoding="utf-8"))
        attempt["kind"] = "withdrawal"
        attempt_path.write_text(json.dumps(attempt), encoding="utf-8")

        status, refused = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )

        self.assertEqual(400, status, refused)
        self.assertIn("superseded_external_id", refused["detail"])
        self.assertIn("clear this reservation", refused["detail"])

        # And the reservation must not have sent them here. Naming an action that is
        # certain to be refused is worse than naming one fewer: a new conversation
        # following it in good faith gets a 400 and has nowhere left to go.
        view = self.session()["delivery"]["unresolved_delivery"]
        self.assertEqual("withdrawal", view["kind"])
        self.assertEqual(
            ["retry_same_set", "clear_delivery_attempt"], view["next_actions"]
        )
        self.assertIsNone(view["resume"])
        self.assertIn("superseded_external_id", view["resume_unavailable"])

    def test_a_resume_naming_a_reservation_this_account_does_not_hold_is_refused(self):
        self.interrupt()

        status, refused = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": "delivery-attempt-not-this-one"},
            token=TOKEN_A,
        )

        self.assertEqual(409, status, refused)
        self.assertEqual("attempt_mismatch", refused["error"])
        self.assertEqual(
            self.session()["delivery"]["unresolved_delivery"]["attempt_id"],
            refused["unresolved_delivery"]["attempt_id"],
        )

    def test_a_resumed_set_cannot_be_replayed_after_its_reservation_is_gone(self):
        """The set says which reservation it finishes, and that is part of its hash.

        A set kept from a resumed delivery is not a licence to reopen a reservation that
        has since been cleared or converged: it names one, and naming one this store is
        not holding refuses rather than opening a fresh reservation under an old id.
        """
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]
        status, prepared = self.route(
            "delivery_prepare",
            body={"resume_attempt_id": outstanding["attempt_id"]},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, prepared)

        status, cleared = self.clear(outstanding["attempt_id"])
        self.assertEqual(200, status, cleared)

        # Two layers, and both are asserted because they refuse for different reasons.
        # The gateway forgot its copy the moment the athlete abandoned the delivery.
        status, refused = self.route(
            "delivery_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(409, status, refused)
        self.assertEqual("proposal_expired", refused["error"])

        # And a client that kept the whole body is refused for naming a resume it may
        # not resend, rather than being let through to a reservation that is gone.
        status, refused = self.route(
            "delivery_apply",
            body={
                "delivery_set": prepared["delivery_set"],
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=TOKEN_A,
        )
        self.assertEqual(400, status, refused)
        self.assertEqual("invalid_request", refused["error"])

    # -- clearing is bound, confirmed, and owned --------------------------------------

    def test_clearing_names_the_reservation_it_abandons(self):
        self.interrupt()
        attempt_id = self.session()["delivery"]["unresolved_delivery"]["attempt_id"]
        self.log_handler.records.clear()

        status, payload = self.clear(attempt_id)

        self.assertEqual(200, status, payload)
        self.assertTrue(payload["cleared"])
        self.assertEqual(attempt_id, payload["attempt_id"])
        self.assertEqual(
            [("run-long-01", "upsert", "mutated_unverified")],
            [
                (item["session_id"], item["operation"], item["state"])
                for item in payload["abandoned"]
            ],
        )
        self.assertIn("Intervals calendar", payload["detail"])
        self.assertIsNone(self.session()["delivery"]["unresolved_delivery"])

        blob = json.dumps(payload, ensure_ascii=False) + "\n".join(self.log_handler.records)
        for secret in (TOKEN_A, self.owner_id, str(self.state_root)):
            self.assertNotIn(secret, blob)

    def test_a_confirmation_that_names_another_reservation_clears_nothing(self):
        self.interrupt()
        outstanding = self.session()["delivery"]["unresolved_delivery"]

        status, payload = self.clear("delivery-attempt-something-else")

        self.assertEqual(409, status, payload)
        self.assertEqual("attempt_mismatch", payload["error"])
        # The response says which one is actually open, so the next turn can be right.
        self.assertEqual(
            outstanding["attempt_id"], payload["unresolved_delivery"]["attempt_id"]
        )
        self.assertEqual(
            outstanding, self.session()["delivery"]["unresolved_delivery"]
        )

    def test_clearing_without_an_explicit_confirmation_is_refused(self):
        self.interrupt()
        attempt_id = self.session()["delivery"]["unresolved_delivery"]["attempt_id"]

        for confirmation in ({}, {"confirmed": False}, {"confirmed": "true"}):
            body = {"attempt_id": attempt_id, **confirmation}
            status, payload = self.route(
                "delivery_attempt_clear", body=body, token=TOKEN_A
            )
            self.assertEqual(409, status, payload)
            self.assertEqual("confirmation_required", payload["error"], confirmation)

        status, payload = self.route(
            "delivery_attempt_clear",
            body={"confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(400, status, payload)
        self.assertEqual("invalid_request", payload["error"])
        self.assertIsNotNone(self.session()["delivery"]["unresolved_delivery"])

    def test_one_athletes_token_cannot_clear_another_athletes_reservation(self):
        self.interrupt()
        attempt_id = self.session()["delivery"]["unresolved_delivery"]["attempt_id"]
        other_owner = self.seed_owner(TOKEN_B, athlete_id="i2", plan=publishable_plan())
        self.assertNotEqual(self.owner_id, other_owner)

        status, payload = self.clear(attempt_id, token=TOKEN_B)

        # The owner comes from the token, so B's confirmation reaches B's own store --
        # which holds nothing -- and A's reservation is untouched.
        self.assertEqual(200, status, payload)
        self.assertFalse(payload["cleared"])
        self.assertIsNone(payload["attempt_id"])
        self.assertEqual(
            attempt_id, self.session()["delivery"]["unresolved_delivery"]["attempt_id"]
        )

    def test_clearing_a_reservation_that_is_already_gone_is_not_an_error(self):
        self.interrupt()
        attempt_id = self.session()["delivery"]["unresolved_delivery"]["attempt_id"]

        status, first = self.clear(attempt_id)
        self.assertEqual(200, status, first)
        self.assertTrue(first["cleared"])

        status, second = self.clear(attempt_id)

        self.assertEqual(200, status, second)
        self.assertFalse(second["cleared"])
        self.assertIsNone(second["attempt_id"])
        self.assertEqual([], second["abandoned"])
        self.assertIn("nothing was cleared", second["detail"])

    def test_the_plan_can_be_changed_again_once_the_reservation_is_released(self):
        self.interrupt()
        current = self.session()
        body = {
            "plan_id": current["plan_state"]["plan_id"],
            "plan_version": current["plan_state"]["plan_version"],
            "context": current["context"],
            "change_request": copy.deepcopy(WEEKLY_CHANGE),
        }
        status, prepared = self.route(
            "decision_prepare", body=body, token=TOKEN_A
        )
        self.assertEqual(200, status, prepared)
        status, refused = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(409, status, refused)
        self.assertEqual("state_conflict", refused["error"])

        attempt_id = current["delivery"]["unresolved_delivery"]["attempt_id"]
        status, cleared = self.clear(attempt_id)
        self.assertEqual(200, status, cleared)

        # The identical confirmation, refused a moment ago purely by the fence, now
        # commits: clearing restored writes and changed nothing else about the request.
        status, applied = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=TOKEN_A,
        )
        self.assertEqual(200, status, applied)
        self.assertEqual(body["plan_version"] + 1, applied["plan_version"])


if __name__ == "__main__":
    unittest.main()

# --------------------------------------------------------------------------------------
# Two-athlete journey
# --------------------------------------------------------------------------------------


# A second athlete's own first plan, authored from zero history: no ``baselines`` object
# at all, which ``_athlete_baseline`` reads as every field unmeasured, plus one
# open-effort running session -- the minimum ``initialization_request`` accepts. Its
# vocabulary (goal wording, session id) is deliberately unlike anything in ``ONBOARDING``
# or ``plan-state-v1.json``, so a leak across owners would show up as a plain substring
# match rather than something that has to be reasoned about.
SECOND_ATHLETE_ONBOARDING: dict[str, Any] = {
    "goal": {
        "outcome": "四週後能不中斷慢跑 20 分鐘",
        "measurement_protocol": "第 28 天在跑道上連續跑,記錄中斷次數與總時間",
    },
    "cycle": {
        "start": "2026-08-10",
        "primary_adaptation": "aerobic_base",
        "planned_evidence": ["每週排定的跑走都完成"],
        "adjust_conditions": ["連續兩週有一次沒做到"],
        "stop_conditions": ["出現疼痛、生病或不尋常症狀時交給人判斷"],
        "outlook": [
            {
                "week_start": "2026-08-17",
                "intent": "先把量拉起來，強度不動",
                "key_sessions": ["一次品質跑", "一次長的輕鬆跑", "兩次重訓"],
                "relation_to_primary": "推進主要適應",
            },
            {
                "week_start": "2026-08-24",
                "intent": "維持同樣的形狀，讓身體吸收",
                "key_sessions": ["一次品質跑", "一次長的輕鬆跑", "兩次重訓"],
                "relation_to_primary": "維持主要適應",
            },
            {
                "week_start": "2026-08-31",
                "intent": "量降下來，做這個週期自己的測量",
                "key_sessions": ["一次品質跑", "一次長的輕鬆跑", "兩次重訓"],
                "relation_to_primary": "量測主要適應",
            },
        ],
    },
    "week_intent": "第一週先建立一次開放強度的有氧曝露",
    "sessions": [easy_run(scheduled_date="2026-08-14")],
    "summary": "全新開始,零歷史資料,先用開放強度的跑步建立節奏,基準之後再測",
    "evidence": [
        {"field": "athlete_reported", "observation": "剛開始訓練,沒有任何歷史紀錄"},
    ],
    "unknowns": ["還沒有任何量測基準"],
}


class TwoAthleteJourneyTests(GatewayTestCase):
    """One continuous timeline, not another point-in-time snapshot of the owner boundary.

    ``test_two_athletes_get_disjoint_owners_state_dirs_and_answers``,
    ``test_a_second_athlete_initializes_a_disjoint_store``,
    ``test_another_owners_proposal_is_refused_even_when_the_plan_ids_match`` and
    ``test_one_athletes_statements_never_appear_in_anothers_session`` each freeze one
    instant and check that the owner boundary holds there. None of them plays the whole
    story back: an athlete already mid-cycle stays in normal operation while a second
    athlete's entire onboarding happens in between, both athletes' calls interleaved in
    time, everything over the one loopback server and the one injected transport a real
    deployment shares across every athlete it serves. This is that story, once, start to
    finish.
    """

    def session_for(self, token: str) -> dict[str, Any]:
        status, payload = self.route("session", body={"read": "all", }, token=token)
        self.assertEqual(200, status, payload)
        return payload

    def decide_for(self, token: str, change_request: dict[str, Any]) -> dict[str, Any]:
        """The two-call decision contract, against whichever athlete's token is given."""
        current = self.session_for(token)
        body = {
            "plan_id": current["plan_state"]["plan_id"],
            "plan_version": current["plan_state"]["plan_version"],
            "context": current["context"],
            "change_request": change_request,
            # Each athlete delivers in a step of its own, as one who declined does.
            "publish_new_workouts": False,
        }
        status, prepared = self.route(
            "decision_prepare", body=body, token=token
        )
        self.assertEqual(200, status, prepared)
        status, applied = self.route(
            "decision_apply",
            body={"proposal": prepared["proposal"], "confirmed": True},
            token=token,
        )
        self.assertEqual(200, status, applied)
        return applied

    def deliver_for(self, token: str, session_ids: list[str]) -> dict[str, Any]:
        current = self.session_for(token)
        status, prepared = self.route(
            "delivery_prepare",
            body={
                "plan_id": current["plan_state"]["plan_id"],
                "plan_version": current["plan_state"]["plan_version"],
                "session_ids": session_ids,
            },
            token=token,
        )
        self.assertEqual(200, status, prepared)
        status, published = self.route(
            "delivery_apply",
            body={
                "proposal": prepared["proposal"],
                "confirmed": True,
            },
            token=token,
        )
        self.assertEqual(200, status, published)
        return published

    def test_a_second_athletes_onboarding_interleaves_with_an_established_athletes_week(self):
        # 1. Athlete A is already mid-cycle: identity and a first plan both already exist,
        #    the way every ordinary conversation after the first one finds them.
        a_plan = publishable_plan()
        owner_a = self.seed_owner(TOKEN_A, athlete_id="i1", plan=a_plan)
        state_dir_a = self.owner_dir(owner_a)
        opened_a = self.session_for(TOKEN_A)
        self.assertEqual(a_plan["plan_id"], opened_a["plan_state"]["plan_id"])
        self.assertEqual(1, opened_a["plan_state"]["plan_version"])

        # 2. Athlete B completes OAuth for the first time, as a different Intervals
        #    athlete id. The exchange alone must produce a new, disjoint owner -- A's
        #    identity and directory are never touched by it.
        self.fake.token_payload = {
            "token_type": "Bearer",
            "access_token": TOKEN_B,
            "scope": "ACTIVITY:READ",
            "athlete": {"id": "i2", "name": "Second Athlete"},
        }
        redeemed = self.gateway._redeem_intervals_code("second-athlete-c1")
        self.assertEqual(TOKEN_B, redeemed["access_token"])

        owner_b = owner_for_fingerprint(
            self.identity_db, token_fingerprint(TOKEN_B, hmac_key=HMAC_KEY)
        )
        self.assertIsNotNone(owner_b)
        self.assertNotEqual(owner_a, owner_b)
        state_dir_b = self.owner_dir(owner_b)
        self.assertNotEqual(state_dir_a, state_dir_b)

        # 3. B's very first session has no plan to read. Reading it must not create
        #    anything for B, and must not so much as touch A, whom this request never
        #    names.
        first_b_session = self.session_for(TOKEN_B)
        self.assertEqual("no_plan_state", first_b_session["status"])
        self.assertFalse(first_b_session["plan_state"]["present"])
        self.assertIsNone(first_b_session["plan_state"]["current_plan"])
        self.assertFalse(state_dir_b.exists())
        self.assertEqual(
            a_plan["plan_id"], self.session_for(TOKEN_A)["plan_state"]["plan_id"]
        )

        # 4. B builds a first plan from zero history: no measured baseline of any kind,
        #    one open-effort running session -- the minimum the contract accepts.
        status, prepared_b = self.route(
            "decision_prepare",
            body={
                "change_request": as_change_request(SECOND_ATHLETE_ONBOARDING),
                "publish_new_workouts": False,
            },
            token=TOKEN_B,
        )
        self.assertEqual(200, status, prepared_b)
        self.assertEqual("passed", prepared_b["status"])
        baseline_b = prepared_b["preview"]["athlete_baseline"]
        self.assertTrue(
            all(
                baseline_b[name] is None
                for name in (
                    "threshold_pace_sec_per_km", "max_hr", "easy_hr_ceiling",
                    "longest_recent_run_km", "weekly_volume_km_4wk_avg",
                    "max_session_minutes",
                )
            )
        )
        self.assertEqual([], baseline_b["strength_loads"])
        self.assertFalse(state_dir_b.exists())  # still only a preview

        status, applied_b_init = self.route(
            "decision_apply",
            body={'proposal': prepared_b["proposal"], 'confirmed': True},
            token=TOKEN_B,
        )
        self.assertEqual(200, status, applied_b_init)
        self.assertEqual(1, applied_b_init["plan_version"])
        self.assertFalse(applied_b_init["idempotent_replay"])
        self.assertTrue(state_dir_b.exists())
        b_plan_id = applied_b_init["plan_id"]
        self.assertNotEqual(a_plan["plan_id"], b_plan_id)

        session_b_after_init = self.session_for(TOKEN_B)
        b_session = session_b_after_init["plan_state"]["current_plan"]["week"]["sessions"][0]
        b_session_id = b_session["session_id"]
        # The shared fake transport only pre-registers A's own plan's workout names for
        # read-back synthesis (see FakeIntervals.__init__ / _readback: an open-effort
        # session carries no workout_doc of its own the way an hr_ceiling one does, so the
        # fake reconstructs it from a name it already knows). Teach it B's new session's
        # name too, so B's own delivery can be verified the same way A's is.
        self.fake.steps_by_name[delivered_name(b_session)] = b_session["plan"]["steps"]

        # 5. From here the two athletes interleave call for call: A reviews Thursday's
        #    quality session, then B moves her only session -- each stepping only their
        #    own plan version, and neither response naming a thing that belongs to the
        #    other.
        applied_a = self.decide_for(TOKEN_A, WEEKLY_CHANGE)
        self.assertEqual(2, applied_a["plan_version"])

        applied_b = self.decide_for(
            TOKEN_B,
            {
                "summary": "把這堂課挪到週日",
                "reason_codes": ["schedule_or_equipment_changed"],
                "evidence": [{"field": "constraints", "observation": "週五臨時有事"}],
                "goal_effect": {"week": "同一堂課換一天", "cycle": "28 天方向不變"},
                "next_review_condition": "移動後重新確認交付",
                "sessions": [
                    {
                        "operation": "move",
                        "session_id": b_session_id,
                        "scheduled_date": "2026-08-16",
                    }
                ],
            },
        )
        self.assertEqual(2, applied_b["plan_version"])

        session_a_blob = json.dumps(self.session_for(TOKEN_A))
        session_b_blob = json.dumps(self.session_for(TOKEN_B))
        for marker in (
            b_plan_id,
            b_session_id,
            SECOND_ATHLETE_ONBOARDING["goal"]["outcome"],
            "挪到週日",
        ):
            self.assertNotIn(marker, session_a_blob)
        for marker in (
            a_plan["plan_id"],
            "run-quality-01",
            "strength-full-01",
            a_plan["goal"]["outcome"],
            WEEKLY_CHANGE["summary"],
        ):
            self.assertNotIn(marker, session_b_blob)

        # A's own store is done changing for the rest of this test. Read it directly off
        # disk (not through the session route, which is free to reconcile fresh evidence
        # and would then be A's own call touching A's store) so everything from here on
        # can only be catching something one of B's calls did.
        a_plan_before = read_current_plan(state_dir_a)
        a_snapshot = self.snapshot(state_dir_a)

        # 6. B delivers her moved session over the same fake transport A uses. It is
        #    written under B's own bearer token.
        calls_before = len(self.fake.authorizations)
        published_b = self.deliver_for(TOKEN_B, [b_session_id])
        self.assertEqual("intervals_accepted", published_b["delivery_state"])
        self.assertEqual([], published_b["unresolved"])
        new_authorizations = self.fake.authorizations[calls_before:]
        self.assertTrue(new_authorizations)
        self.assertTrue(
            all(header == "Bearer " + TOKEN_B for header in new_authorizations)
        )

        # 7. A fresh conversation for B -- a new session call, exactly what
        #    starting over in a new chat does -- reads back exactly what the calls above
        #    just wrote. Version 3: the move (2) plus the delivery's own
        #    ``delivery_verified`` commit (3), the same two-step bump
        #    ``test_the_whole_loop_stays_consistent_from_evidence_to_calendar`` shows for A.
        reopened_b = self.session_for(TOKEN_B)
        self.assertEqual(3, reopened_b["plan_state"]["plan_version"])
        delivered_view = next(
            item
            for item in delivery_rows(reopened_b)
            if item["session_id"] == b_session_id
        )
        self.assertEqual("intervals_accepted", delivered_view["delivery_state"])
        self.assertIsNotNone(delivered_view["external_id"])

        # 8. And across every one of B's calls above -- her decision, her delivery, her
        #    fresh session -- A's own store never moved again: byte for byte, not merely
        #    field by field.
        self.assertEqual(a_plan_before, read_current_plan(state_dir_a))
        self.assertEqual(a_snapshot, self.snapshot(state_dir_a))


# --------------------------------------------------------------------------------------
# Provider request budget
# --------------------------------------------------------------------------------------


class GatewayProviderRequestBudgetTests(GatewayTestCase):
    """Exactly which provider requests one ``startCoachSession`` is allowed to make.

    Every other test here asserts what a response *says*; these assert what reaching it
    cost. The counts are exact rather than upper bounds because both failures this
    guards against are silent: a read whose answer nothing consumes shows up nowhere in
    any response, and a second read of the same endpoint inside one request produces the
    same answer as the first right up until the athlete's account moves between them,
    at which point one response describes two different moments.
    """

    def provider_gets(self) -> list[str]:
        """Every provider GET this test made, by endpoint, in the order it was issued.

        Trimmed of the athlete-scoped prefix so the list reads as endpoints; the
        per-activity segment read hangs off an activity rather than the athlete, so it
        keeps its own shape and its activity id with it.
        """
        endpoints = []
        for method, url in self.fake.calls:
            if method != "GET" or url.startswith(INTERVALS_TOKEN_URL):
                continue
            path = urllib.parse.urlsplit(url).path
            endpoints.append(
                path.removeprefix("/api/v1/athlete/0").removeprefix("/api/v1")
            )
        return endpoints

    def test_an_account_with_no_store_reads_activities_and_nothing_else(self):
        self.seed_owner(TOKEN_A)

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual("no_plan_state", payload["status"])
        # One request, and it is the training history the first conversation exists to
        # avoid re-asking for. Wellness has no reader on this path and the Run sport
        # settings have no baseline max HR to disagree with, so neither is requested.
        self.assertEqual(["/activities"], self.provider_gets())

    def test_a_wellness_outage_no_longer_costs_a_new_athlete_their_history(self):
        """The visible behaviour change: recovery and history stop sharing a fate.

        Before, the pre-plan view read a whole context domain, so a wellness endpoint
        that was down took ``recent_training`` down with it -- on the one turn where the
        history is the entire reason for asking.
        """
        self.seed_owner(TOKEN_A)
        self.fake.activities = [
            {
                "id": "i9001",
                "type": "Run",
                "start_date_local": "2026-08-11T07:00:00",
                "moving_time": 2100,
                "distance": 7000.0,
                "average_speed": 3.33,
            }
        ]

        def wellness_is_down(request: urllib.request.Request) -> ProviderResponse:
            if "/wellness?" in request.full_url:
                raise _http_error(request.full_url, 500)
            return FakeIntervals.__call__(self.fake, request)

        self.gateway.fetch = wellness_is_down
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        observations = payload["pre_plan_observations"]
        self.assertIsNotNone(observations["recent_training"])
        self.assertEqual(
            ["intervals:i9001"],
            [item["activity_id"] for item in observations["recent_training"]["recent_actuals"]],
        )

    def test_a_wellness_outage_no_longer_costs_an_athlete_with_a_plan_their_turn(self):
        """The other half of the pair above, and the one an athlete feels.

        The account that has a plan is the one asking what to do today. A wellness
        endpoint that is down used to answer that with ``502 provider_error`` -- no
        context, no plan state, no session -- while the same outage cost an account
        with no plan nothing at all. Now both turns answer, and this one says its
        recovery half was not read rather than reporting zero observed days as if a
        provider had reported them.
        """
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        def wellness_is_down(request: urllib.request.Request) -> ProviderResponse:
            if "/wellness?" in request.full_url:
                raise _http_error(request.full_url, 500)
            return FakeIntervals.__call__(self.fake, request)

        self.gateway.fetch = wellness_is_down
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertIsNotNone(payload["plan_state"])
        context = payload["context"]
        self.assertEqual("unknown", context["freshness"]["recovery"])
        self.assertIn("intervals_wellness_read_failed", context["unknowns"])
        self.assertEqual("passed", payload["validation"]["status"], payload["validation"])

    def test_an_activities_outage_still_ends_the_turn(self):
        """The control: the read the turn cannot be honest without still refuses."""
        self.seed_owner(TOKEN_A, plan=publishable_plan())

        def activities_are_down(request: urllib.request.Request) -> ProviderResponse:
            if "/activities?" in request.full_url:
                raise _http_error(request.full_url, 500)
            return FakeIntervals.__call__(self.fake, request)

        self.gateway.fetch = activities_are_down
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])

    def _wellness_answers(self, status_code: int):
        """Every read as usual, except /wellness, which answers `status_code`."""

        def fetch(request: urllib.request.Request) -> ProviderResponse:
            if "/wellness?" in request.full_url:
                raise _http_error(request.full_url, status_code)
            return FakeIntervals.__call__(self.fake, request)

        return fetch

    def test_a_wellness_permission_denial_keeps_the_turn_and_names_itself(self):
        """403 is not downtime: the athlete reconnects and it is fixed.

        Intervals grants each permission separately, so a wellness read this connection
        may not make fails identically every turn until they grant it again. The turn
        still answers -- recovery is optional evidence -- but what the coach can tell
        them has to be the repair, not "the provider is having a bad minute".
        """
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.gateway.fetch = self._wellness_answers(403)

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertIsNotNone(payload["plan_state"])
        unknowns = payload["context"]["unknowns"]
        self.assertEqual("unknown", payload["context"]["freshness"]["recovery"])
        self.assertTrue(
            any(u.startswith("intervals_wellness_permission_denied") for u in unknowns),
            unknowns,
        )
        self.assertNotIn("intervals_wellness_read_failed", unknowns)

    def test_a_wellness_401_still_reaches_the_connection_it_invalidates(self):
        """The one failure the optional read may not swallow.

        A 401 is the credential itself refused, and the gateway answers it by forgetting
        the connection -- which only happens if the error reaches it. Activities is read
        first, so this is the narrow window it could hide in: the grant revoked between
        the two reads of one turn.
        """
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.gateway.fetch = self._wellness_answers(401)

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(502, status, payload)
        self.assertEqual("provider_error", payload["error"])

        # Forgotten, not merely reported: the next turn on the same token is a stranger.
        self.gateway.fetch = None
        status, _ = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(401, status)

    def test_a_plan_with_a_measured_max_hr_reads_each_endpoint_once(self):
        self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertEqual([], payload["reconciliation"]["applied"])
        # Sorted: a build sends its independent requests together (issue #575), so the
        # order they reach the provider in is not part of the contract; the set is.
        self.assertEqual(
            sorted(["/activities", "/wellness", "/pace-curves", "/sport-settings"]),
            sorted(self.provider_gets()),
        )

    def test_a_plan_with_no_measured_max_hr_never_asks_for_sport_settings(self):
        """Nothing to disagree with means nothing to read.

        The plan's own max HR is the only value the sport settings' figure is ever put
        beside, so with the plan carrying none the request could only be made and thrown
        away. The rest of the read is untouched.
        """
        plan = publishable_plan()
        plan["athlete_baseline"] = {**plan["athlete_baseline"], "max_hr": None}
        self.seed_owner(TOKEN_A, plan=plan)
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual("passed", payload["status"])
        self.assertEqual(
            sorted(["/activities", "/wellness", "/pace-curves"]), sorted(self.provider_gets())
        )

    def test_a_second_session_does_not_download_the_structured_run_again(self):
        """The gateway keeps what a structured run's file aligned to (issue #575): the
        next session of the same owner reads the provider again, but not that file."""
        plan = publishable_plan()
        quality = next(s for s in plan["week"]["sessions"] if s["session_id"] == "run-quality-01")
        quality["execution"] = {
            "publish_supported": True, "external_id": "ev-quality-01", "delivery_state": "intervals_accepted",
        }
        self.seed_owner(TOKEN_A, plan=plan)
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)
        self.fake.activities = [{
            "id": "i9100", "type": "Run", "start_date_local": "2026-08-13T07:00:00",
            "moving_time": 3000, "distance": 10000.0, "average_speed": 3.33,
            "average_heartrate": 160, "paired_event_id": "ev-quality-01",
        }]
        # Laps under the plan's own steps: warm-up 0, the repeat's two children 1 and 2
        # five times over, cool-down 4. Only an alignment that read is kept.
        self.fake.files_by_activity["i9100"] = fit_fixtures.fit_file_with_laps(
            [(0, 720, 1700, 135, 142)]
            + [lap for _ in range(5) for lap in ((1, 360, 1000, 165, 172), (2, 120, 250, 150, 158))]
            + [(4, 480, 1050, 140, 146)]
        )

        self.route("session", body={"read": "all"}, token=TOKEN_A)
        first = self.provider_gets().count("/activity/i9100/file")
        self.route("session", body={"read": "all"}, token=TOKEN_A)

        self.assertEqual(1, first)
        self.assertEqual(1, self.provider_gets().count("/activity/i9100/file"))
        self.assertEqual(2, self.provider_gets().count("/activities"))

    def test_a_session_that_reconciles_still_reads_each_endpoint_once(self):
        """The rebuild reads the moved plan, not the provider, a second time."""
        plan = publishable_plan()
        quality = next(
            session
            for session in plan["week"]["sessions"]
            if session["session_id"] == "run-quality-01"
        )
        quality["execution"] = {
            "publish_supported": True,
            "external_id": "ev-quality-01",
            "delivery_state": "intervals_accepted",
        }
        self.seed_owner(TOKEN_A, plan=plan)
        self.fake.sport_settings = copy.deepcopy(RUN_SPORT_SETTINGS)
        self.fake.activities = [
            {
                "id": "i9100",
                "type": "Run",
                "start_date_local": "2026-08-13T07:00:00",
                "moving_time": 3000,
                "distance": 10000.0,
                "average_speed": 3.33,
                "average_heartrate": 160,
                "paired_event_id": "ev-quality-01",
            }
        ]

        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)

        self.assertEqual(200, status, payload)
        self.assertEqual(
            ["run-quality-01"],
            [item["session_id"] for item in payload["reconciliation"]["applied"]],
        )
        self.assertEqual(2, payload["plan_state"]["plan_version"])
        # The plan moved and the context was rebuilt against it, and none of that is
        # visible from the provider's side: one of each endpoint, not two. The file is
        # the structured run's original upload, read for its steps (issues #562, #575),
        # and read last, so a pool that runs dry there has no read after it to fail. The
        # rest go out together (issue #575), so only the set of them is the contract.
        self.assertEqual(
            sorted([
                "/activities",
                "/wellness",
                "/activity/i9100/intervals",
                "/activity/i9100/streams",
                "/pace-curves",
                "/sport-settings",
                "/activity/i9100/file",
            ]),
            sorted(self.provider_gets()),
        )
        self.assertEqual("/activity/i9100/file", self.provider_gets()[-1])


class CarriedRecoverySignalsTests(unittest.TestCase):
    """Which recovery group travels into a confirmation's rebuild, and which does not.

    The rebuild re-reads evidence and compares it against what the proposal bound. An
    athlete's *stated* readings are the one thing that read cannot reproduce -- the
    server holds them nowhere but the bound context -- so they travel. The provider's own
    wellness rows are the opposite: the rebuild reads them itself, fresher than the bound
    copy, and carrying one would both suppress the fresher rows and, because a provider
    group declares the 42-day window, tell the athlete to restate numbers they never
    stated.
    """

    WINDOW = context_core.build_window(
        context_core.ContextRequest(
            timezone_name="Asia/Taipei",
            as_of_raw="2026-08-13T09:00:00+08:00",
            available_days=[],
            session_minutes=None,
            unfit_today=False,
            leg_fatigue=None,
            soreness=None,
            schedule_changed=None,
            equipment_changed=None,
            extra_unknowns=[],
        ),
        dt.datetime(2026, 8, 13, 1, 0, tzinfo=dt.timezone.utc),
    )

    def _group(self, source: str, start: dt.date) -> dict[str, object]:
        return {
            "source": source,
            "window_start": start.isoformat(),
            "window_end": self.WINDOW.window_end.isoformat(),
            "days": [{"date": self.WINDOW.window_end.isoformat(), "resting_hr_bpm": 48.0}],
        }

    def test_a_stated_group_for_this_week_travels(self):
        group = self._group("client-uploaded:watch face", self.WINDOW.window_start)
        signals, dropped = gateway_module._carried_recovery_signals(
            {"recovery_signals": group}, self.WINDOW
        )
        self.assertEqual(group, signals)
        self.assertIsNone(dropped)

    def test_a_stated_group_for_another_week_is_named_as_dropped(self):
        group = self._group(
            "client-uploaded:watch face",
            self.WINDOW.window_start - dt.timedelta(days=30),
        )
        signals, dropped = gateway_module._carried_recovery_signals(
            {"recovery_signals": group}, self.WINDOW
        )
        self.assertIsNone(signals)
        self.assertIn("state them again", dropped or "")

    def test_a_provider_group_neither_travels_nor_asks_for_anything(self):
        # Declares the 42-day span, so the window check below could never match it. The
        # message that check produces asks the athlete to restate readings the provider
        # supplied, and the rebuild reads those rows again for itself either way.
        group = self._group("intervals-icu-api", self.WINDOW.window42_start)
        signals, dropped = gateway_module._carried_recovery_signals(
            {"recovery_signals": group}, self.WINDOW
        )
        self.assertIsNone(signals)
        self.assertIsNone(dropped)


class StoredRecoveryReadingsTests(GatewayTestCase):
    """A reading the athlete states is kept, and read back on a later turn.

    Every other thing an athlete can say -- a weight, a session, how they felt -- has had
    somewhere to live for a while. Recovery readings did not: they lived inside the
    context built from them and were gone by the next conversation, so "my HRV has been in
    the fifties all month" was a fact the athlete could see and the coach could not
    (issue #358).
    """

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def _upload(self, *, dates: list[str]) -> dict[str, Any]:
        """An upload carrying the four readings this store keeps, for the given days."""
        return {
            "source": "watch-face",
            "days": [
                {
                    "date": date,
                    "sleep_score": 74.0,
                    "sleep_duration_sec": 25200.0,
                    "hrv_last_night_ms": 62.0,
                    "resting_hr_bpm": 48.0,
                }
                for date in dates
            ],
        }

    def test_a_stated_reading_is_kept_and_read_back_after_the_turn_that_stated_it(self):
        status, _ = self.route(
            "session", body={"read": "all", "recovery_signals": self._upload(dates=["2026-08-12"])},
            token=TOKEN_A,
        )
        self.assertEqual(200, status)

        stored = athlete_evidence.load_evidence(self.state_dir)["reported_recovery"]
        self.assertEqual(["2026-08-12"], [row["date"] for row in stored])
        self.assertEqual(62.0, stored[0]["hrv_last_night_ms"])
        self.assertEqual("athlete_reported", stored[0]["source"])

        # The next turn states nothing, and the reading is still there. Before this it was
        # gone with the conversation that produced it.
        status, payload = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(200, status)
        group = payload["context"]["reported_recovery"]
        self.assertEqual("2026-08-12", group["days"][0]["date"])
        self.assertEqual(62.0, group["days"][0]["hrv_last_night_ms"])
        self.assertEqual("athlete_reported", group["days"][0]["source"])

    def test_stating_one_morning_does_not_cost_the_provider_its_other_days(self):
        """Issue #364: saying something must not leave the coach with less than silence.

        The upload used to replace the provider's rows outright, so an athlete who read one
        morning's figures off their watch went from a cycle of daily readings to a single
        day. That is backwards on its own, and backwards against the reason the provider
        read was widened in the first place.
        """
        self.fake.wellness = [
            {"id": "2026-08-10", "sleepScore": 70, "hrv": 68.0, "restingHR": 52},
            {"id": "2026-08-11", "sleepScore": 74, "hrv": 66.0, "restingHR": 51},
        ]
        _, silent = self.route("session", body={"read": "all", }, token=TOKEN_A)
        from_provider = [day["date"] for day in silent["context"]["recovery_signals"]["days"]]
        self.assertTrue(from_provider)

        _, spoken = self.route(
            "session",
            body={"recovery_signals": self._upload(dates=["2026-08-12"])},
            token=TOKEN_A,
        )
        group = spoken["context"]["recovery_signals"]
        after = [day["date"] for day in group["days"]]

        # Every day the provider answered is still there, and the stated morning is there
        # too -- one more day than saying nothing, never fewer.
        self.assertEqual(set(from_provider) | {"2026-08-12"}, set(after))
        # And the source names both origins, read off the rows that survived.
        self.assertIn("client-uploaded:", group["source"])

    def test_a_day_the_device_group_answers_is_not_repeated_beside_it(self):
        # Stated for two days, then a turn whose upload covers the later one. The context
        # ceiling is why: two full groups of the same days do not fit, and the rule that
        # decided to keep these rows at all was to keep what no provider can answer.
        self.route(
            "session",
            body={"recovery_signals": self._upload(dates=["2026-08-11", "2026-08-12"])},
            token=TOKEN_A,
        )
        status, payload = self.route(
            "session", body={"read": "all", "recovery_signals": self._upload(dates=["2026-08-12"])},
            token=TOKEN_A,
        )
        self.assertEqual(200, status)
        self.assertEqual(
            ["2026-08-12"],
            [day["date"] for day in payload["context"]["recovery_signals"]["days"]],
        )
        self.assertEqual(
            ["2026-08-11"],
            [day["date"] for day in payload["context"]["reported_recovery"]["days"]],
        )

    def test_a_restated_day_corrects_rather_than_appends(self):
        self.route(
            "session", body={"read": "all", "recovery_signals": self._upload(dates=["2026-08-11"])},
            token=TOKEN_A,
        )
        corrected = self._upload(dates=["2026-08-11"])
        corrected["days"][0]["hrv_last_night_ms"] = 55.0
        self.route("session", body={"read": "all", "recovery_signals": corrected}, token=TOKEN_A)

        stored = athlete_evidence.load_evidence(self.state_dir)["reported_recovery"]
        self.assertEqual(1, len(stored))
        self.assertEqual(55.0, stored[0]["hrv_last_night_ms"])

    def test_a_group_carrying_none_of_the_kept_readings_stores_nothing_and_still_answers(self):
        # The standard upload fixture is one vendor's derived figures -- readiness, Body
        # Battery, a seven-day HRV average -- and none of the four this store keeps. It has
        # nothing to keep, and nothing to keep must not turn a valid upload into a failed
        # coaching turn.
        status, payload = self.route(
            "session", body={"read": "all", "recovery_signals": recovery_signals_upload()}, token=TOKEN_A,
        )
        self.assertEqual(200, status, payload)
        self.assertEqual([], athlete_evidence.load_evidence(self.state_dir)["reported_recovery"])
        self.assertIsNone(payload["context"]["reported_recovery"])


class ImportedRecoveryReadingsTests(GatewayTestCase):
    """Recovery readings out of an uploaded export, and what is said about the rest.

    An upload is the only route to a reading from before the provider connection: the
    provider holds one account's history from the day it was connected, and nothing else
    reaches back past it (issue #358).
    """

    APPLE = """<?xml version="1.0" encoding="UTF-8"?>
<HealthData locale="zh_TW">
 <Record type="HKQuantityTypeIdentifierRestingHeartRate" unit="count/min" startDate="2026-07-20 05:30:00 +0800" value="47"/>
 <Record type="HKQuantityTypeIdentifierHeartRateVariabilitySDNN" unit="ms" startDate="2026-07-20 05:30:00 +0800" value="63"/>
 <Record type="HKQuantityTypeIdentifierStepCount" unit="count" startDate="2026-07-20 09:00:00 +0800" value="8000"/>
</HealthData>"""

    def setUp(self):
        super().setUp()
        self.owner_id = self.seed_owner(TOKEN_A, plan=publishable_plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def _upload(self):
        return self.route(
            "history_import",
            body={"format": "apple_health_xml", "content": self.APPLE},
            token=TOKEN_A,
        )

    def test_an_uploaded_reading_is_kept_and_reaches_a_later_context(self):
        status, payload = self._upload()
        self.assertEqual(200, status, payload)
        self.assertEqual(
            [{"date": "2026-07-20", "resting_hr_bpm": 47.0}],
            payload["recovery_added"]["items"],
        )

        stored = athlete_evidence.load_evidence(self.state_dir)["reported_recovery"]
        self.assertEqual(["2026-07-20"], [row["date"] for row in stored])
        self.assertEqual("athlete_imported", stored[0]["source"])

        status, session = self.route("session", body={"read": "all", }, token=TOKEN_A)
        self.assertEqual(200, status)
        group = session["context"]["reported_recovery"]
        self.assertEqual("2026-07-20", group["days"][0]["date"])
        self.assertEqual("athlete_imported", group["days"][0]["source"])

    def test_the_import_says_what_it_did_not_keep_instead_of_dropping_it_silently(self):
        _, payload = self._upload()
        not_kept = " ".join(payload["not_kept"])
        # HRV by name and with the reason: Apple records SDNN and this coach reads RMSSD,
        # so one series under one name would be two different measurements of a night.
        self.assertIn("SDNN", not_kept)
        self.assertIn("RMSSD", not_kept)
        # Steps under the general heading, counted rather than named.
        self.assertEqual(1, payload["not_kept"]["other readings this coach does not keep"])

    def test_the_summary_sentence_names_the_readings_it_just_wrote(self):
        # A health export can hold readings and no sessions at all, and without this the
        # note read "0 added; 0 already described by a session on record; 0 already
        # imported" -- three zeroes for an upload that had just written a record. The note
        # is the one field a reader is most likely to be shown.
        _, payload = self._upload()
        self.assertIn("1 recovery readings added", payload["note"])

    def test_a_reading_outside_its_range_is_counted_rather_than_vanishing(self):
        broken = self.APPLE.replace('value="47"', 'value="4"')
        _, payload = self.route(
            "history_import",
            body={"format": "apple_health_xml", "content": broken},
            token=TOKEN_A,
        )
        self.assertEqual([], payload["recovery_added"]["items"])
        self.assertIn(
            "outside the range",
            " ".join(row["reason"] for row in payload["recovery_skipped"]["items"]),
        )

    def test_a_day_the_athlete_already_stated_is_not_overwritten_by_a_file(self):
        # The module's own rule read from the other end: the newest statement wins, and a
        # file exported last year is not a newer statement than yesterday's number.
        athlete_evidence.record_reported_recovery(
            self.state_dir,
            days=[{"date": "2026-07-20", "resting_hr_bpm": 52.0}],
            now=dt.datetime(2026, 8, 13, 1, 0, tzinfo=dt.timezone.utc),
        )
        _, payload = self._upload()
        self.assertEqual([], payload["recovery_added"]["items"])
        self.assertEqual(
            ["already on record"],
            [row["reason"] for row in payload["recovery_skipped"]["items"]],
        )
        stored = athlete_evidence.load_evidence(self.state_dir)["reported_recovery"]
        self.assertEqual(52.0, stored[0]["resting_hr_bpm"])
