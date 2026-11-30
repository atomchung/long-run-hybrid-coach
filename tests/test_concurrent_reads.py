"""A build sends its independent provider requests together (issue #575).

What has to stay true when it does: the context is the same whichever response arrives
first; at most ``MAX_IN_FLIGHT`` requests of one build, and ``PROCESS_MAX_IN_FLIGHT`` of
the whole process, are out at once; the quota scope counts every request that was sent
and keeps the lowest remaining count; a failure that ends the build is chosen by a fixed
precedence from fixed batches, so the same answers always raise the same error; a build
that has failed sends no retry; and the structured runs' files are the last reads, one at
a time.

Nothing here asserts a duration. Concurrency is proved by barriers that only release when
the requests really are in flight together; timings live in ``context_build_benchmark``.
"""

from __future__ import annotations

import dataclasses
import threading
import unittest
import urllib.error
from unittest import mock

from garmin_coach_loop import source_intervals
from garmin_coach_loop.context_core import ContextBuildError
from garmin_coach_loop.source_intervals import (
    ProviderAuthError,
    ProviderBudgetExhaustedError,
    ProviderResponse,
    ProviderResponseShapeError,
    StepRowsCache,
    _Read,
    _fails_optional,
    _fails_required,
    _run_reads,
    adopt_provider_quota_scope,
    count_provider_call,
    note_provider_quota_values,
    provider_quota_scope,
)
from tests import context_build_benchmark as bench

STAGE_ONE = ("/activities?", "/wellness?", "/pace-curves?", "/sport-settings")
# Generous: these only bound how long a broken test hangs. No assertion reads them.
LIVENESS = 5.0


def _is_run_file(url: str) -> bool:
    return url.endswith("/file") and url.split("/")[-2] in bench.RUN_DAYS


def _stage_one_barrier() -> callable:
    barrier = threading.Barrier(4, timeout=LIVENESS)

    def hold(url: str) -> None:
        if any(part in bench.path_of(url) for part in STAGE_ONE):
            barrier.wait()  # releases only when all four are in flight together

    return hold


class ConcurrentBuildTests(unittest.TestCase):
    def test_the_context_is_the_same_whatever_order_the_answers_arrive_in(self):
        shipped = source_intervals.MAX_IN_FLIGHT
        try:
            source_intervals.MAX_IN_FLIGHT = 1
            one_at_a_time, _ = bench.build(bench.DelayedProvider(0), None)
        finally:
            source_intervals.MAX_IN_FLIGHT = shipped
        orders = [
            # The activity list last, then first; streams before intervals, then after.
            {"/activities?": 0.03, "/streams?": 0.0, "/intervals": 0.02},
            {"/wellness?": 0.03, "/pace-curves?": 0.02, "/streams?": 0.02, "/intervals": 0.0},
        ]
        for delays in orders:
            with self.subTest(delays=delays):
                domain, _ = bench.build(bench.DelayedProvider(0.005, delays=delays), None)
                self.assertEqual(dataclasses.asdict(one_at_a_time), dataclasses.asdict(domain))

    def test_the_first_stage_is_four_requests_in_flight_together_and_never_more(self):
        provider = bench.DelayedProvider(0, hold=_stage_one_barrier())

        bench.build(provider, None)  # a sequential stage would break the barrier

        self.assertEqual(4, source_intervals.MAX_IN_FLIGHT)
        self.assertEqual(4, provider.max_in_flight)

    def test_two_builds_together_stay_under_the_process_bound(self):
        bound = 6
        condition = threading.Condition()
        released = threading.Event()
        provider = bench.DelayedProvider(0)

        def hold(url: str) -> None:
            # Hold every request until more than `bound` are in flight -- which the
            # process bound must prevent -- or until the liveness timeout lets them go.
            with condition:
                condition.notify_all()
                if not released.is_set():
                    condition.wait_for(lambda: provider._in_flight > bound, timeout=0.5)
                    released.set()
                    condition.notify_all()

        provider.hold = hold
        errors: list[BaseException] = []

        def one_build() -> None:
            try:
                bench.build(provider, None)
            except BaseException as exc:  # surfaced below
                errors.append(exc)

        with mock.patch.object(source_intervals, "_PROCESS_SLOTS", threading.BoundedSemaphore(bound)):
            builds = [threading.Thread(target=one_build) for _ in range(2)]
            for thread in builds:
                thread.start()
            for thread in builds:
                thread.join(LIVENESS)
        self.assertEqual([], errors)
        self.assertLessEqual(provider.max_in_flight, bound)
        self.assertEqual(16, source_intervals.PROCESS_MAX_IN_FLIGHT)

    def test_the_quota_scope_counts_every_request_sent_from_every_thread(self):
        for cache in (None, StepRowsCache()):
            for _ in range(2):  # cold, then warm when a cache is kept
                provider = bench.DelayedProvider(0)

                _, counted = bench.build(provider, cache)

                self.assertEqual(len(provider.requests), counted)

    def test_the_count_is_exact_when_two_threads_increment_at_once(self):
        """The read and the write of ``calls += 1`` are held apart until both threads
        have read; without the lock both would write 1."""
        barrier = threading.Barrier(2, timeout=0.5)

        class Interleaved:
            def __init__(self) -> None:
                self.value = 0

            def __iadd__(self, n: int) -> "Interleaved":
                seen = self.value
                try:
                    barrier.wait()  # the other thread reads here too, unless locked out
                except threading.BrokenBarrierError:
                    pass
                self.value = seen + n
                return self

        with provider_quota_scope() as scope:
            scope.calls = Interleaved()  # type: ignore[assignment]

            def increment() -> None:
                with adopt_provider_quota_scope(scope):
                    count_provider_call()

            threads = [threading.Thread(target=increment) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(LIVENESS)

        self.assertEqual(2, scope.calls.value)

    def test_the_structured_runs_files_are_read_last_and_alone(self):
        provider = bench.DelayedProvider(0)

        bench.build(provider, None)

        starts = [index for index, (kind, url, _) in enumerate(provider.events)
                  if kind == "start" and _is_run_file(url)]
        self.assertEqual(3, len(starts))
        before = provider.events[:starts[0]]
        # Every other request had ended before the first file was asked for ...
        self.assertEqual(
            sum(1 for kind, _, _ in before if kind == "start"),
            sum(1 for kind, _, _ in before if kind == "end"),
        )
        # ... and each file was the only request in flight, start to end.
        for kind, url, in_flight in provider.events[starts[0]:]:
            self.assertTrue(_is_run_file(url))
            self.assertEqual(1 if kind == "start" else 0, in_flight)

    def test_a_dry_pool_at_the_structured_runs_still_completes_the_build(self):
        def dry_at_the_runs(url: str) -> None:
            if _is_run_file(url):
                raise urllib.error.HTTPError(url, 429, "status", {}, None)

        provider = bench.DelayedProvider(0, hold=dry_at_the_runs)

        domain, _ = bench.build(provider, None)

        self.assertEqual([], domain.step_execution["sessions"])
        self.assertEqual(3, len(domain.step_execution["unreadable"]))
        # One request into the empty pool, then nothing more spent on it.
        self.assertEqual(1, sum(1 for url in provider.requests if _is_run_file(url)))


class FailurePrecedenceTests(unittest.TestCase):
    def _raised(self, **options) -> ContextBuildError:
        with self.assertRaises(ContextBuildError) as caught:
            bench.build(bench.DelayedProvider(0, **options), None)
        return caught.exception

    def test_in_one_batch_a_refused_credential_wins_over_a_dry_pool(self):
        failures = {"/wellness?": 429, "/pace-curves?": 401}
        for delays in ({"/wellness?": 0.0, "/pace-curves?": 0.02},
                       {"/wellness?": 0.02, "/pace-curves?": 0.0}):
            with self.subTest(delays=delays):
                raised = self._raised(failures=failures, delays=delays,
                                      hold=_stage_one_barrier())  # both in one batch
                self.assertIsInstance(raised, ProviderAuthError)

    def test_in_one_batch_a_dry_pool_wins_over_any_other_failure(self):
        for delays in ({"/activities?": 0.0, "/wellness?": 0.02},
                       {"/activities?": 0.02, "/wellness?": 0.0}):
            with self.subTest(delays=delays):
                raised = self._raised(failures={"/activities?": 404, "/wellness?": 429},
                                      delays=delays, hold=_stage_one_barrier())
                self.assertIsInstance(raised, ProviderBudgetExhaustedError)

    def test_a_404_on_the_activities_with_a_401_beside_it_forgets_the_connection(self):
        raised = self._raised(failures={"/activities?": 404, "/pace-curves?": 401},
                              hold=_stage_one_barrier())
        self.assertIsInstance(raised, ProviderAuthError)

    def test_a_failing_batch_sends_no_later_batch_whatever_order_answers_arrive_in(self):
        """Stage two lists four interval reads, then the streams: two batches.

        The intervals answer 429 and the streams would answer 401. However the answers
        are timed, the first batch decides, the streams are never sent, and the error is
        the budget's -- the same answers raise the same error every time."""
        for delays in ({"/intervals": 0.0}, {"/intervals": 0.02}):
            with self.subTest(delays=delays):
                provider = bench.DelayedProvider(
                    0, failures={"/intervals": 429, "/streams?": 401}, delays=delays
                )
                with self.assertRaises(ProviderBudgetExhaustedError):
                    bench.build(provider, None)
                self.assertFalse(any("/streams?" in url for url in provider.requests))

    def test_a_read_that_succeeds_early_does_not_open_a_slot_beyond_its_batch(self):
        """One interval read answers at once; its three batch peers are held, then 429.

        A loop that refilled a slot as soon as a read finished would send the first
        streams read -- the fifth read of the stage -- while the peers were held. Fixed
        batches send nothing beyond the batch until all four have answered, and then
        nothing at all, because the batch failed."""
        streams_sent = threading.Event()

        def hold(url: str) -> None:
            tail = bench.path_of(url)
            if "/streams?" in tail:
                streams_sent.set()
            elif tail.endswith("/intervals") and "/i-q1/" not in tail:
                streams_sent.wait(0.5)  # liveness only: under fixed batches it never comes
                raise urllib.error.HTTPError(url, 429, "status", {}, None)

        provider = bench.DelayedProvider(0, hold=hold)

        with self.assertRaises(ProviderBudgetExhaustedError):
            bench.build(provider, None)

        self.assertFalse(streams_sent.is_set())
        self.assertEqual(
            {"i-q1", "i-q2", "i-q3", "i-q4"},
            {url.split("/")[-2] for url in provider.requests if url.endswith("/intervals")},
        )

    def test_an_optional_reads_degradable_failure_still_degrades(self):
        provider = bench.DelayedProvider(0, failures={"/intervals": 403, "/pace-curves?": 403})

        domain, _ = bench.build(provider, None)

        self.assertIsNone(domain.best_efforts)
        self.assertIn("best_efforts: permission denied", domain.extra_unknowns)
        self.assertTrue(any("permission denied" in note and note.startswith("segment_execution")
                            for note in domain.extra_unknowns))

    def test_a_failed_build_sends_no_stage_after_the_one_that_failed(self):
        provider = bench.DelayedProvider(0, failures={"/wellness?": 401})

        with self.assertRaises(ProviderAuthError):
            bench.build(provider, None)

        self.assertFalse(any("/activity/" in url for url in provider.requests))


class LostBuildStopsSpendingTests(unittest.TestCase):
    """Once a build has failed, a sibling still in flight answers once and stops."""

    def _provider(self, retryable: urllib.error.HTTPError) -> bench.DelayedProvider:
        def hold(url: str) -> None:
            if "/activities?" in bench.path_of(url):
                return
            # Answer only once the activity list's failure has stopped this stage.
            stop = source_intervals._STAGE_STOP.get()
            assert stop is not None and stop.wait(LIVENESS), "the stage was never stopped"
            raise urllib.error.HTTPError(
                url, retryable.code, "status", retryable.headers, None
            )

        return bench.DelayedProvider(0, failures={"/activities?": 429}, hold=hold)

    def _assert_one_batch_and_no_retry(self, provider) -> None:
        with self.assertRaises(ProviderBudgetExhaustedError):
            bench.build(provider, None)
        # The first batch, each request once: no retry after the failure was known.
        self.assertEqual(4, len(provider.requests))
        self.assertEqual(4, len(set(provider.requests)))

    def test_a_5xx_beside_a_dry_pool_is_not_retried(self):
        self._assert_one_batch_and_no_retry(
            self._provider(urllib.error.HTTPError("u", 503, "status", {}, None))
        )

    def test_a_retry_after_beside_a_dry_pool_is_not_waited_out(self):
        # The wait is taken on the stage's stop flag, which is already set; an
        # uninterruptible sleep would be a nine-second wait for nothing.
        slept: list[float] = []
        with mock.patch.object(source_intervals.time, "sleep", side_effect=slept.append):
            self._assert_one_batch_and_no_retry(
                self._provider(urllib.error.HTTPError("u", 429, "status", {"Retry-After": "9"}, None))
            )
        self.assertEqual([], slept)


class StopCheckedInsideTheSlotTests(unittest.TestCase):
    def test_a_retry_that_waited_for_a_slot_is_not_sent_once_the_build_has_failed(self):
        """The retry passes the stop check while the build is still alive, then waits
        for a process slot; a sibling fails the build meanwhile. Holding the slot is
        where the check counts, so the retry is never sent and never counted."""
        waiting_for_slot = threading.Event()
        sent: list[str] = []

        class Slots:
            def __init__(self) -> None:
                self.entered = 0

            def __enter__(self) -> None:
                self.entered += 1
                if self.entered == 2:  # the retry, after its first attempt's 503
                    waiting_for_slot.set()
                    stop = source_intervals._STAGE_STOP.get()
                    assert stop is not None and stop.wait(LIVENESS), "never stopped"

            def __exit__(self, *exc) -> bool:
                return False

        def unavailable(request):
            sent.append(request.full_url)
            raise urllib.error.HTTPError(request.full_url, 503, "status", {}, None)

        def retrying() -> bytes:
            return source_intervals._fetch_with_retry(
                "https://intervals.icu/api/v1/athlete/i0/wellness", bench.CREDENTIALS,
                fetch=unavailable,
            )

        def sibling_fails() -> None:
            waiting_for_slot.wait(LIVENESS)
            raise ProviderAuthError("refused", upstream_status=401)

        with mock.patch.object(source_intervals, "_PROCESS_SLOTS", Slots()):
            with provider_quota_scope() as scope:
                with self.assertRaises(ProviderAuthError):
                    _run_reads([_Read(run=retrying, fails_build=_fails_optional),
                                _Read(run=sibling_fails, fails_build=_fails_optional)])

        self.assertEqual(1, len(sent))
        self.assertEqual(1, scope.calls)


class QuotaReadingTests(unittest.TestCase):
    def test_the_lowest_remaining_count_stands_whatever_order_answers_arrive_in(self):
        newer_recorded = threading.Event()

        def newer() -> None:  # the provider counted this one later: fewer remain
            note_provider_quota_values(50000, 80)
            newer_recorded.set()

        def older() -> None:  # sent at the same time, arrives after the newer one
            newer_recorded.wait(LIVENESS)
            note_provider_quota_values(50000, 95)

        with provider_quota_scope() as scope:
            _run_reads([_Read(run=older, fails_build=_fails_required),
                        _Read(run=newer, fails_build=_fails_required)])

        self.assertEqual(80, scope.rate_remaining)
        self.assertEqual(50000, scope.rate_limit)


class RunReadsTests(unittest.TestCase):
    def test_results_come_back_in_the_order_the_reads_were_listed(self):
        gates = [threading.Event() for _ in range(4)]

        def read(n: int) -> int:
            # Each read waits for the one listed after it, so they finish in reverse.
            if n < 3:
                gates[n + 1].wait(LIVENESS)
            gates[n].set()
            return n

        reads = [_Read(run=lambda n=n: read(n), fails_build=_fails_required) for n in range(4)]

        self.assertEqual([(True, n) for n in range(4)], _run_reads(reads))

    def test_after_a_failing_batch_nothing_new_is_sent_and_the_batch_finishes(self):
        started: list[int] = []
        finished: list[int] = []
        lock = threading.Lock()

        def read(n: int):
            with lock:
                started.append(n)
            if n == 0:
                raise ProviderAuthError("refused", upstream_status=401)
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
        second_raised = threading.Event()

        def slow_first():
            second_raised.wait(LIVENESS)
            raise first

        def fast_second():
            second_raised.set()
            raise second

        reads = [_Read(run=slow_first, fails_build=_fails_required),
                 _Read(run=fast_second, fails_build=_fails_required)]

        with self.assertRaises(ProviderResponseShapeError) as caught:
            _run_reads(reads)
        self.assertIs(first, caught.exception)

    def test_a_failure_a_read_degrades_comes_back_as_its_outcome(self):
        refused = ProviderResponseShapeError("shape")
        reads = [_Read(run=lambda: (_ for _ in ()).throw(refused), fails_build=_fails_optional),
                 _Read(run=lambda: "ok", fails_build=_fails_optional)]

        self.assertEqual([(False, refused), (True, "ok")], _run_reads(reads))


class BenchmarkTests(unittest.TestCase):
    """The benchmark's shape, never its timings, which belong to the module's own run."""

    def test_every_mode_builds_the_same_context_and_counts_what_it_sent(self):
        results = bench.measure(0)  # raises if the modes built different contexts

        before, after = results["before"], results["concurrent"]
        self.assertEqual(before["cold"]["requests"], after["cold"]["requests"])
        # Warm, the streams and the older runs' intervals are no longer read again.
        self.assertLess(after["warm"]["requests"], before["warm"]["requests"])
        for mode in results.values():
            for phase in ("cold", "warm"):
                self.assertEqual(mode[phase]["requests"], mode[phase]["counted"])


if __name__ == "__main__":
    unittest.main()
