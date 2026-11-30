"""How long one context build waits on the provider, before and after issue #575.

A synthetic athlete against a fake provider that answers every request after the same
injected delay, so the wall time of a build is the provider's latency times the number
of requests the build has to wait for one after another. Three ways of building the
same context are timed, each cold (nothing kept from an earlier build) and warm (the
same owner's second build in one gateway):

- ``before``: one request at a time, and only the original files kept between builds --
  what the build did before this change.
- ``cache``: one request at a time, with each run's streams and intervals kept too.
- ``concurrent``: what ships -- the cache, and up to ``MAX_IN_FLIGHT`` requests at once.

All three must build the same context, and the benchmark checks they do. Run it::

    python -m tests.context_build_benchmark            # 0.4 s per request
    python -m tests.context_build_benchmark --delay 0.1

The unit suite runs it with a short delay (``test_concurrent_reads``) so it stays fast.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from garmin_coach_loop import source_intervals
from garmin_coach_loop.source_intervals import (
    IntervalsCredentials,
    ProviderResponse,
    StepRowsCache,
    fetch_domain,
    provider_quota_scope,
)
from tests import fit_fixtures
from tests.test_intervals_source import EMPTY_PACE_CURVES
from tests.test_step_execution import STEPS, WINDOW, _laps_for, _run, _session

CREDENTIALS = IntervalsCredentials("synthetic-benchmark-key-not-real", "i0")
OWNER = "/data/owners/benchmark"

# Four structured runs inside the 28-day window, the newest a day old; three strength
# sessions inside 14 days. That is the owner's measured shape: four interval reads, three
# stream reads, and up to six original files on a cold build.
RUN_DAYS = {"i-q1": "2026-01-07", "i-q2": "2026-01-03", "i-q3": "2025-12-31", "i-q4": "2025-12-27"}
LIFT_DAYS = {"i-s1": "2026-01-06", "i-s2": "2026-01-04", "i-s3": "2026-01-01"}
SEGMENT = {"type": "WORK", "distance": 1000.0, "moving_time": 360, "average_speed": 2.78,
           "average_heartrate": 165, "max_heartrate": 172, "min_heartrate": 150}
STREAMS = fit_fixtures.drift_streams(
    heartrate=[140] * 600 + [150] * 600 + [160] * 600,
    velocity_smooth=[3.0] * 900 + [2.9] * 900,
    cadence=[172] * 1800,
)
RUN_FILE = fit_fixtures.fit_file_with_laps(_laps_for([360, 356, 384, 331]))
LIFT_FILE = fit_fixtures.fit_file_with_sets([(40000, 1), (90000, 0)] * 3)


def sessions() -> list[dict[str, Any]]:
    return [_session(f"run-{rid}", day, STEPS, f"ev-{rid}") for rid, day in RUN_DAYS.items()]


def activities() -> list[dict[str, Any]]:
    runs = [_run(rid, day, paired=f"ev-{rid}") for rid, day in RUN_DAYS.items()]
    lifts = [
        {"id": lid, "type": "WeightTraining", "start_date_local": f"{day}T18:00:00",
         "moving_time": 3600, "average_heartrate": 110}
        for lid, day in LIFT_DAYS.items()
    ]
    return runs + lifts


def path_of(url: str) -> str:
    """The URL after the host, so "/intervals" names the endpoint and not the host."""
    return url.split("intervals.icu", 1)[-1]


class DelayedProvider:
    """Answers every request after ``delay`` seconds, and records what was asked.

    ``sleep`` is injectable so a caller can stand a different clock in for it; the
    benchmark uses the real one, because concurrency is what is being measured. The unit
    tests use the other hooks instead and assert structure, never time:

    - ``failures`` maps a path fragment to the HTTP status that request answers with;
    - ``hold(url)`` runs while the request is in flight (a barrier, an event);
    - ``events`` logs ``("start" | "end", url, in_flight)`` in the order they happened.
    """

    def __init__(self, delay: float, sleep: Callable[[float], None] = time.sleep,
                 delays: dict[str, float] | None = None,
                 failures: dict[str, int] | None = None,
                 hold: Callable[[str], None] | None = None) -> None:
        self.delay = delay
        self.sleep = sleep
        self.delays = delays or {}
        self.failures = failures or {}
        self.hold = hold
        self.requests: list[str] = []
        self.events: list[tuple[str, str, int]] = []
        self._lock = threading.Lock()
        self._in_flight = 0
        self.max_in_flight = 0

    def _body(self, url: str) -> bytes:
        tail = path_of(url)
        if tail.endswith("/file"):
            activity_id = tail.split("/")[-2]
            return LIFT_FILE if activity_id in LIFT_DAYS else RUN_FILE
        if "/streams?" in tail:
            return json.dumps(STREAMS).encode("utf-8")
        if tail.endswith("/intervals"):
            return json.dumps({"icu_intervals": [SEGMENT, dict(SEGMENT)]}).encode("utf-8")
        if "/activities?" in tail:
            return json.dumps(activities()).encode("utf-8")
        if "/wellness?" in tail:
            return b"[]"
        if tail.endswith("/sport-settings"):
            return json.dumps([{"types": ["Run"], "max_hr": 188}]).encode("utf-8")
        if "/pace-curves?" in tail:
            return json.dumps(EMPTY_PACE_CURVES).encode("utf-8")
        raise AssertionError(f"unexpected URL: {url}")

    def __call__(self, request: urllib.request.Request) -> ProviderResponse:
        url = request.full_url
        tail = path_of(url)
        with self._lock:
            self.requests.append(url)
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
            self.events.append(("start", url, self._in_flight))
        try:
            if self.hold is not None:
                self.hold(url)
            delay = next((value for part, value in self.delays.items() if part in tail), self.delay)
            self.sleep(delay)
            status = next((value for part, value in self.failures.items() if part in tail), None)
            if status is not None:
                raise urllib.error.HTTPError(url, status, "status", {}, None)
            return ProviderResponse(self._body(url))
        finally:
            with self._lock:
                self._in_flight -= 1
                self.events.append(("end", url, self._in_flight))


class FilesOnlyCache(StepRowsCache):
    """The cache as it was before this change: original files only."""

    def put(self, key: tuple[str, str, str], kind: str, value: Any) -> None:
        if key[2].startswith(("drift:", "segments:")):
            return
        super().put(key, kind, value)


def build(provider: DelayedProvider, cache: StepRowsCache | None) -> tuple[Any, int]:
    """One build; returns the domain and the requests its quota scope counted."""
    with provider_quota_scope() as scope:
        domain = fetch_domain(
            CREDENTIALS, WINDOW, fetch=provider,
            structured_dates=frozenset(
                dt.date.fromisoformat(session["scheduled_date"]) for session in sessions()
            ),
            baseline_max_hr=188,
            match_pool=sessions(),
            step_cache=cache, cache_namespace=OWNER if cache is not None else None,
        )
    return domain, scope.calls


MODES = {
    "before": (1, FilesOnlyCache),
    "cache": (1, StepRowsCache),
    "concurrent": (source_intervals.MAX_IN_FLIGHT, StepRowsCache),
}


def measure(delay: float) -> dict[str, dict[str, dict[str, Any]]]:
    """Cold and warm wall time, request count and peak concurrency for every mode."""
    shipped = source_intervals.MAX_IN_FLIGHT
    results: dict[str, dict[str, dict[str, Any]]] = {}
    domains: list[Any] = []
    try:
        for mode, (in_flight, cache_type) in MODES.items():
            source_intervals.MAX_IN_FLIGHT = in_flight
            cache = cache_type()
            results[mode] = {}
            for phase in ("cold", "warm"):
                provider = DelayedProvider(delay)
                started = time.perf_counter()
                domain, counted = build(provider, cache)
                elapsed = time.perf_counter() - started
                domains.append(domain)
                results[mode][phase] = {
                    "seconds": round(elapsed, 3),
                    "requests": len(provider.requests),
                    "counted": counted,
                    "max_in_flight": provider.max_in_flight,
                }
    finally:
        source_intervals.MAX_IN_FLIGHT = shipped
    first = dataclasses.asdict(domains[0])
    if any(dataclasses.asdict(domain) != first for domain in domains[1:]):
        raise AssertionError("the modes built different contexts")
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--delay", type=float, default=0.4, help="seconds per request")
    args = parser.parse_args(argv)
    results = measure(args.delay)
    print(f"delay per request: {args.delay:.3f} s")
    print(f"{'mode':<11} {'phase':<5} {'seconds':>8} {'requests':>9} {'peak':>5}")
    for mode, phases in results.items():
        for phase, row in phases.items():
            print(f"{mode:<11} {phase:<5} {row['seconds']:>8.2f} {row['requests']:>9} {row['max_in_flight']:>5}")
    print("every mode built the same context")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
