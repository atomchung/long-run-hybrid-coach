"""A build sends its independent provider requests together (issue #575).

What has to stay true when it does: the context is the same whichever response arrives
first; at most ``MAX_IN_FLIGHT`` requests are out at once; the quota scope counts every
request that was sent; and a failure that ends the build is chosen by a fixed precedence,
never by which response came back first. The structured runs' files stay the last read.
"""

from __future__ import annotations

import dataclasses
import threading
import time
import unittest
import urllib.error

from garmin_coach_loop import source_intervals
from garmin_coach_loop.context_core import ContextBuildError
from garmin_coach_loop.source_intervals import (
    ProviderAuthError,
    ProviderBudgetExhaustedError,
    ProviderResponseShapeError,
    StepRowsCache,
    _Read,
    _fails_optional,
    _fails_required,
    _run_reads,
    provider_quota_scope,
)
from tests import context_build_benchmark as bench


class _Failing(bench.DelayedProvider):
    """The benchmark's provider, with chosen endpoints answering with an HTTP error."""

    def __init__(self, delay, failures: dict[str, int], **options):
        super().__init__(delay, **options)
        self.failures = failures

    def __call__(self, request):
        url = request.full_url
        for part, status in self.failures.items():
            if part in bench.path_of(url):
                with self._lock:
                    self.requests.append(url)
                time.sleep(self.delays.get(part, self.delay))
                raise urllib.error.HTTPError(url, status, "status", {}, None)
        return super().__call__(request)


class ConcurrentBuildTests(unittest.TestCase):
    def test_the_context_is_the_same_whatever_order_the_answers_arrive_in(self):
        sequential = source_intervals.MAX_IN_FLIGHT
        try:
            source_intervals.MAX_IN_FLIGHT = 1
            one_at_a_time, _ = bench.build(bench.DelayedProvider(0), None)
        finally:
            source_intervals.MAX_IN_FLIGHT = sequential
        orders = [
            # The activity list last, then first; streams before intervals, then after.
            {"/activities?": 0.03, "/streams?": 0.0, "/intervals": 0.02},
            {"/wellness?": 0.03, "/pace-curves?": 0.02, "/streams?": 0.02, "/intervals": 0.0},
        ]
        for delays in orders:
            with self.subTest(delays=delays):
                domain, _ = bench.build(bench.DelayedProvider(0.005, delays=delays), None)
                self.assertEqual(dataclasses.asdict(one_at_a_time), dataclasses.asdict(domain))

    def test_never_more_than_four_requests_are_out_at_once(self):
        provider = bench.DelayedProvider(0.01)

        bench.build(provider, None)

        self.assertEqual(4, source_intervals.MAX_IN_FLIGHT)
        self.assertEqual(4, provider.max_in_flight)

    def test_the_quota_scope_counts_every_request_sent_from_every_thread(self):
        for cache in (None, StepRowsCache()):
            for _ in range(2):  # cold, then warm when a cache is kept
                provider = bench.DelayedProvider(0.002)

                _, counted = bench.build(provider, cache)

                self.assertEqual(len(provider.requests), counted)

    def test_the_count_survives_many_threads_writing_at_once(self):
        """``calls += 1`` is a read and a write; the lock is what keeps it exact."""
        reads = [
            _Read(run=lambda: [source_intervals.count_provider_call() for _ in range(2000)],
                  fails_build=_fails_required)
            for _ in range(16)
        ]
        with provider_quota_scope() as scope:
            _run_reads(reads)
        self.assertEqual(16 * 2000, scope.calls)

    def test_the_structured_runs_files_are_still_read_last_and_alone(self):
        provider = bench.DelayedProvider(0.002)

        bench.build(provider, None)

        run_files = [url for url in provider.requests
                     if url.endswith("/file") and url.split("/")[-2] in bench.RUN_DAYS]
        self.assertEqual(3, len(run_files))
        self.assertEqual(run_files, provider.requests[-3:])

    def test_a_dry_pool_at_the_structured_runs_still_completes_the_build(self):
        """Every other read has answered before the first file is asked for."""

        class DryAtTheRuns(bench.DelayedProvider):
            def __call__(self, request):
                url = request.full_url
                if url.endswith("/file") and url.split("/")[-2] in bench.RUN_DAYS:
                    with self._lock:
                        self.requests.append(url)
                    raise urllib.error.HTTPError(url, 429, "status", {}, None)
                return super().__call__(request)

        provider = DryAtTheRuns(0.002)

        domain, _ = bench.build(provider, None)

        self.assertEqual([], domain.step_execution["sessions"])
        self.assertEqual(3, len(domain.step_execution["unreadable"]))
        # One request into the empty pool, then nothing more spent on it.
        self.assertEqual(1, sum(1 for url in provider.requests
                                if url.endswith("/file") and url.split("/")[-2] in bench.RUN_DAYS))


class FailurePrecedenceTests(unittest.TestCase):
    def _raised(self, failures: dict[str, int], delays: dict[str, float]) -> ContextBuildError:
        with self.assertRaises(ContextBuildError) as caught:
            bench.build(_Failing(0.002, failures, delays=delays), None)
        return caught.exception

    def test_a_refused_credential_wins_over_a_failure_that_answered_first(self):
        # The activity list fails fast with a 404; the pace curves' 401 arrives later.
        raised = self._raised({"/activities?": 404, "/pace-curves?": 401},
                              {"/activities?": 0.0, "/pace-curves?": 0.05})
        self.assertIsInstance(raised, ProviderAuthError)

    def test_a_dry_pool_wins_over_any_other_failure_but_the_credential(self):
        raised = self._raised({"/activities?": 404, "/wellness?": 429},
                              {"/activities?": 0.0, "/wellness?": 0.05})
        self.assertIsInstance(raised, ProviderBudgetExhaustedError)

        raised = self._raised({"/streams?": 429, "/intervals": 401},
                              {"/streams?": 0.0, "/intervals": 0.05})
        self.assertIsInstance(raised, ProviderAuthError)

    def test_an_optional_reads_degradable_failure_still_degrades(self):
        provider = _Failing(0.002, {"/intervals": 403, "/pace-curves?": 403})

        domain, _ = bench.build(provider, None)

        self.assertIsNone(domain.best_efforts)
        self.assertIn("best_efforts: permission denied", domain.extra_unknowns)
        self.assertTrue(any("permission denied" in note and note.startswith("segment_execution")
                            for note in domain.extra_unknowns))

    def test_a_failed_build_sends_no_stage_after_the_one_that_failed(self):
        provider = _Failing(0.002, {"/wellness?": 401})

        with self.assertRaises(ProviderAuthError):
            bench.build(provider, None)

        self.assertFalse(any("/activity/" in url for url in provider.requests))


class RunReadsTests(unittest.TestCase):
    def test_results_come_back_in_the_order_the_reads_were_listed(self):
        reads = [
            _Read(run=lambda n=n: (time.sleep(0.01 * (5 - n)), n)[1], fails_build=_fails_required)
            for n in range(6)
        ]

        self.assertEqual([(True, n) for n in range(6)], _run_reads(reads))

    def test_after_a_build_ending_failure_nothing_new_is_sent_and_in_flight_reads_finish(self):
        started: list[int] = []
        finished: list[int] = []
        lock = threading.Lock()

        def read(n: int):
            with lock:
                started.append(n)
            if n == 0:
                raise ProviderAuthError("refused", upstream_status=401)
            time.sleep(0.05)
            with lock:
                finished.append(n)
            return n

        reads = [_Read(run=lambda n=n: read(n), fails_build=_fails_optional) for n in range(8)]

        with self.assertRaises(ProviderAuthError):
            _run_reads(reads)

        self.assertEqual([0, 1, 2, 3], sorted(started))
        self.assertEqual([1, 2, 3], sorted(finished))

    def test_among_equal_failures_the_earliest_listed_is_raised(self):
        first = ProviderResponseShapeError("first")
        second = ProviderResponseShapeError("second")

        def slow_raise():
            time.sleep(0.03)
            raise first

        reads = [_Read(run=slow_raise, fails_build=_fails_required),
                 _Read(run=lambda: (_ for _ in ()).throw(second), fails_build=_fails_required)]

        with self.assertRaises(ProviderResponseShapeError) as caught:
            _run_reads(reads)
        self.assertIs(first, caught.exception)

    def test_a_failure_a_read_degrades_comes_back_as_its_outcome(self):
        refused = ProviderResponseShapeError("shape")
        reads = [_Read(run=lambda: (_ for _ in ()).throw(refused), fails_build=_fails_optional),
                 _Read(run=lambda: "ok", fails_build=_fails_optional)]

        self.assertEqual([(False, refused), (True, "ok")], _run_reads(reads))


class BenchmarkTests(unittest.TestCase):
    def test_concurrent_builds_wait_on_fewer_requests_in_a_row(self):
        results = bench.measure(0.03)

        before, after = results["before"], results["concurrent"]
        # The same requests cold; the warm build sends fewer because streams and
        # intervals are kept.
        self.assertEqual(before["cold"]["requests"], after["cold"]["requests"])
        self.assertLess(after["warm"]["requests"], before["warm"]["requests"])
        for phase in ("cold", "warm"):
            self.assertLess(after[phase]["seconds"], 0.75 * before[phase]["seconds"])
            for mode in results.values():
                self.assertEqual(mode[phase]["requests"], mode[phase]["counted"])


if __name__ == "__main__":
    unittest.main()
