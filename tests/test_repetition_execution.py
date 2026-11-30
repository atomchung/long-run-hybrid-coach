"""The latest structured run's repetitions, read by the watch's step index (issue #562).

Two halves: ``fit_laps`` turns one original upload and the plan's steps into rows, and
``source_intervals`` decides which run to read and names every way it can come back
empty. No real activity file is committed (AGENTS.md 2): every file here is built by
``fit_fixtures``.
"""

from __future__ import annotations

import datetime as dt
import json
import unittest
import urllib.error
import urllib.request
from typing import Any

from garmin_coach_loop.context_core import BuildWindow, ContextBuildError, prescribed_repeat_runs
from garmin_coach_loop.fit_laps import StepIndexMismatch, repetition_execution
from garmin_coach_loop.fit_sets import FitParseError
from garmin_coach_loop.source_intervals import IntervalsCredentials, ProviderResponse, fetch_domain
from garmin_coach_loop.validation import REPETITION_ROW_FIELDS, _validate_repetition_execution
from tests import fit_fixtures
from tests.fit_fixtures import NO_STEP
from tests.test_intervals_source import EMPTY_PACE_CURVES

CREDENTIALS = IntervalsCredentials("synthetic-test-key-not-real", "i0")
NOW = dt.datetime(2026, 1, 8, 12, 0, 0, tzinfo=dt.timezone.utc)


def _work(name: str, seconds: int | None = None, meters: int | None = None) -> dict[str, Any]:
    duration = (
        {"kind": "time", "seconds": seconds}
        if seconds is not None
        else {"kind": "distance", "meters": meters}
    )
    return {"kind": "work", "name": name, "duration": duration, "target": {"kind": "open"}}


# Warm-up, 4 x (1 km, 2 min jog), cool-down: indices 0, 1, 2, 3 (the repeat), 4.
STEPS = [
    _work("暖身", seconds=600),
    {"kind": "repeat", "repetitions": 4, "steps": [_work("1公里", meters=1000), _work("慢跑", seconds=120)]},
    _work("緩和", seconds=600),
]


def _laps_for(reps: list[int]) -> list[tuple[int, int, int, int | None, int | None]]:
    laps: list[tuple[int, int, int, int | None, int | None]] = [(0, 600, 1500, 130, 140)]
    for seconds in reps:
        laps.append((1, seconds, 1000, 165, 172))
        laps.append((2, 120, 250, 150, 158))
    laps.append((4, 600, 1400, 138, 145))
    return laps


class AlignmentTests(unittest.TestCase):
    def test_each_repetition_is_read_under_the_step_the_watch_recorded_it_in(self):
        blocks = repetition_execution(fit_fixtures.fit_file_with_laps(_laps_for([360, 356, 384, 331])), STEPS)

        self.assertEqual(1, len(blocks))
        self.assertEqual(4, blocks[0]["repetitions"])
        work, jog = blocks[0]["steps"]
        self.assertEqual("1公里", work["name"])
        self.assertEqual({"kind": "distance", "meters": 1000}, work["duration"])
        self.assertEqual(
            [[1, 360, 1000, 360, 165, 172], [2, 356, 1000, 356, 165, 172],
             [3, 384, 1000, 384, 165, 172], [4, 331, 1000, 331, 165, 172]],
            work["reps"],
        )
        self.assertEqual([1, 2, 3, 4], [row[0] for row in jog["reps"]])
        self.assertEqual(len(REPETITION_ROW_FIELDS), len(work["reps"][0]))

    def test_laps_the_watch_split_inside_one_step_are_one_repetition(self):
        """A 1 km auto-lap inside a longer repetition is still that one repetition."""
        laps = [(0, 600, 1500, 130, 140), (1, 200, 600, 160, 166), (1, 160, 400, 170, 179),
                (2, 120, 250, 150, 158), (1, 356, 1000, 168, 175)]

        work = repetition_execution(fit_fixtures.fit_file_with_laps(laps), STEPS)[0]["steps"][0]

        self.assertEqual([1, 360, 1000, 360, 164, 179], work["reps"][0])
        self.assertEqual(2, work["reps"][1][0])

    def test_a_session_stopped_early_has_fewer_rows_than_it_prescribed(self):
        laps = _laps_for([360, 358])[:-1]  # no cool-down, two of four repetitions

        work, jog = repetition_execution(fit_fixtures.fit_file_with_laps(laps), STEPS)[0]["steps"]

        self.assertEqual(2, len(work["reps"]))
        self.assertEqual(2, len(jog["reps"]))

    def test_laps_after_the_workout_ended_are_not_repetitions(self):
        laps = _laps_for([360, 356, 384, 331]) + [(NO_STEP, 900, 2500, 150, 160)]

        work, _ = repetition_execution(fit_fixtures.fit_file_with_laps(laps), STEPS)[0]["steps"]

        self.assertEqual(4, len(work["reps"]))

    def test_heart_rate_the_watch_did_not_record_is_null_not_zero(self):
        laps = [(0, 600, 1500, None, None), (1, 360, 1000, None, None)]

        row = repetition_execution(fit_fixtures.fit_file_with_laps(laps), STEPS)[0]["steps"][0]["reps"][0]

        self.assertEqual([1, 360, 1000, 360, None, None], row)

    def test_a_block_the_run_never_reached_keeps_its_steps_with_no_rows(self):
        blocks = repetition_execution(fit_fixtures.fit_file_with_laps([(0, 600, 1500, 130, 140)]), STEPS)

        self.assertEqual([[], []], [step["reps"] for step in blocks[0]["steps"]])

    def test_two_repeat_blocks_are_read_apart(self):
        steps = [
            _work("暖身", seconds=600),
            {"kind": "repeat", "repetitions": 2, "steps": [_work("1公里", meters=1000), _work("慢跑", seconds=120)]},
            {"kind": "repeat", "repetitions": 2, "steps": [_work("200公尺", meters=200), _work("走路", seconds=60)]},
        ]
        # 0 warm-up; 1, 2 first block; 3 its repeat; 4, 5 second block; 6 its repeat.
        laps = [(0, 600, 1500, 130, 140), (1, 360, 1000, 165, 172), (2, 120, 250, 150, 158),
                (1, 358, 1000, 166, 173), (2, 120, 248, 151, 159), (4, 45, 200, 170, 178),
                (5, 60, 90, 140, 150), (4, 44, 200, 172, 180), (5, 60, 88, 141, 151)]

        first, second = repetition_execution(fit_fixtures.fit_file_with_laps(laps), steps)

        self.assertEqual([1, 2], [row[0] for row in first["steps"][0]["reps"]])
        self.assertEqual([45, 44], [row[1] for row in second["steps"][0]["reps"]])

    def test_a_run_not_recorded_against_a_workout_is_none(self):
        """No lap carries a step index: not an error, and not an empty session either."""
        laps = [(NO_STEP, 1800, 5000, 150, 160), (NO_STEP, 1800, 5000, 152, 161)]

        self.assertIsNone(repetition_execution(fit_fixtures.fit_file_with_laps(laps), STEPS))
        self.assertIsNone(repetition_execution(fit_fixtures.fit_file_without_sets(), STEPS))

    def test_a_step_index_the_plan_has_no_work_step_for_is_refused(self):
        for index in (3, 9):  # the repeat's own index, and one past the end
            with self.subTest(index=index), self.assertRaises(StepIndexMismatch):
                repetition_execution(
                    fit_fixtures.fit_file_with_laps([(0, 600, 1500, 130, 140), (index, 360, 1000, 165, 172)]),
                    STEPS,
                )

    def test_bytes_that_are_not_a_fit_file_raise(self):
        with self.assertRaises(FitParseError):
            repetition_execution(b"not a fit file", STEPS)


def _session(session_id: str, day: str, steps: list[dict[str, Any]], sport: str = "running") -> dict[str, Any]:
    return {"session_id": session_id, "sport": sport, "scheduled_date": day,
            "plan": {"kind": "time_axis", "steps": steps}}


class PrescribedRepeatRunsTests(unittest.TestCase):
    def test_only_running_sessions_holding_a_repeat_are_kept(self):
        runs = prescribed_repeat_runs([
            _session("run-quality", "2026-01-07", STEPS),
            _session("run-easy", "2026-01-06", [_work("輕鬆跑", seconds=2400)]),
            _session("run-steps", "2026-01-05", [_work("暖身", seconds=600), _work("節奏", seconds=1200)]),
            _session("bike", "2026-01-04", STEPS, sport="cycling"),
        ])

        self.assertEqual({dt.date(2026, 1, 7): [("run-quality", STEPS)]}, runs)

    def test_the_same_session_from_the_week_and_the_chain_is_kept_once(self):
        session = _session("run-quality", "2026-01-07", STEPS)

        self.assertEqual(1, len(prescribed_repeat_runs([session, dict(session)])[dt.date(2026, 1, 7)]))


WINDOW = BuildWindow(
    as_of=dt.datetime(2026, 1, 8, 20, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))),
    resolved_now=NOW,
    now_iso="2026-01-08T12:00:00+00:00",
    window_start=dt.date(2026, 1, 2),
    window_end=dt.date(2026, 1, 8),
    window14_start=dt.date(2025, 12, 26),
    window14_end=dt.date(2026, 1, 8),
    window28_start=dt.date(2025, 12, 12),
    window28_end=dt.date(2026, 1, 8),
    window42_start=dt.date(2025, 11, 28),
    window42_end=dt.date(2026, 1, 8),
)


def _run(activity_id: str, day: str, hour: int = 7) -> dict[str, Any]:
    return {"id": activity_id, "type": "Run", "start_date_local": f"{day}T{hour:02d}:00:00",
            "moving_time": 3600, "distance": 9000.0, "average_speed": 2.5,
            "average_heartrate": 150, "trainer": False}


class _Provider:
    """The reads a build makes, with each activity's original upload answered per id."""

    def __init__(self, activities: list[dict[str, Any]], files: dict[str, Any] | None = None):
        self.activities = activities
        self.files = files or {}
        self.file_requests: list[str] = []

    def __call__(self, request: urllib.request.Request) -> ProviderResponse:
        url = request.full_url
        if url.endswith("/file"):
            activity_id = url.split("/")[-2]
            self.file_requests.append(activity_id)
            answer = self.files.get(activity_id, fit_fixtures.fit_file_without_sets())
            if isinstance(answer, int):
                raise urllib.error.HTTPError(url, answer, "status", {}, None)
            return ProviderResponse(answer)
        if "/streams?" in url:
            return ProviderResponse(json.dumps(fit_fixtures.STREAMS_TOO_SHORT_FOR_DRIFT).encode("utf-8"))
        if url.endswith("/intervals"):
            return ProviderResponse(json.dumps({"icu_intervals": []}).encode("utf-8"))
        if "/activities" in url:
            return ProviderResponse(json.dumps(self.activities).encode("utf-8"))
        if "/wellness" in url:
            return ProviderResponse(b"[]")
        if url.endswith("/sport-settings"):
            return ProviderResponse(b"[]")
        if "/pace-curves?" in url:
            return ProviderResponse(json.dumps(EMPTY_PACE_CURVES).encode("utf-8"))
        raise AssertionError(f"unexpected URL: {url}")


def _read(provider: _Provider, runs: dict[dt.date, list[tuple[str, list]]]):
    return fetch_domain(CREDENTIALS, WINDOW, fetch=provider,
                        structured_dates=frozenset(runs), structured_runs=runs)


QUALITY = {dt.date(2026, 1, 7): [("run-quality", STEPS)]}


class SourceReadTests(unittest.TestCase):
    def test_the_latest_structured_run_is_read_and_carries_its_provenance(self):
        provider = _Provider(
            [_run("i-quality", "2026-01-07"), _run("i-easy", "2026-01-08")],
            {"i-quality": fit_fixtures.fit_file_with_laps(_laps_for([360, 356, 384, 331]))},
        )

        domain = _read(provider, QUALITY)

        field = domain.repetition_execution
        self.assertEqual("intervals:i-quality", field["activity_id"])
        self.assertEqual("2026-01-07", field["date"])
        self.assertEqual("run-quality", field["planned_session_id"])
        self.assertIs(False, field["recorded_indoors"])
        self.assertEqual(list(REPETITION_ROW_FIELDS), field["rep_fields"])
        self.assertEqual(["i-quality"], provider.file_requests)
        errors: list[str] = []
        _validate_repetition_execution(field, "field", errors)
        self.assertEqual([], errors)
        self.assertFalse([note for note in domain.extra_unknowns if "repetition_execution" in note])

    def test_only_the_newest_structured_run_costs_a_request(self):
        runs = {dt.date(2026, 1, 3): [("run-a", STEPS)], dt.date(2026, 1, 7): [("run-b", STEPS)]}
        provider = _Provider([_run("i-a", "2026-01-03"), _run("i-b", "2026-01-07")])

        _read(provider, runs)

        self.assertEqual(["i-b"], provider.file_requests)

    def test_no_structured_run_in_the_week_reads_nothing_and_says_nothing(self):
        provider = _Provider([_run("i-old", "2025-12-30"), _run("i-easy", "2026-01-07")])

        domain = _read(provider, {dt.date(2025, 12, 30): [("run-old", STEPS)]})

        self.assertIsNone(domain.repetition_execution)
        self.assertEqual([], provider.file_requests)
        self.assertFalse([note for note in domain.extra_unknowns if "repetition_execution" in note])

    def test_every_way_a_structured_run_comes_back_empty_is_named(self):
        cases = {
            "not recorded against the delivered workout's steps": fit_fixtures.fit_file_without_sets(),
            "could not be parsed": b"not a fit file",
            "could not be read": 500,
            "recorded against steps this plan's session does not have":
                fit_fixtures.fit_file_with_laps([(7, 360, 1000, 165, 172)]),
        }
        for words, answer in cases.items():
            with self.subTest(words):
                domain = _read(_Provider([_run("i-quality", "2026-01-07")], {"i-quality": answer}), QUALITY)

                self.assertIsNone(domain.repetition_execution)
                notes = [note for note in domain.extra_unknowns if note.startswith("repetition_execution")]
                self.assertEqual(1, len(notes), domain.extra_unknowns)
                self.assertIn(words, notes[0])

    def test_a_refused_credential_still_fails_the_build(self):
        with self.assertRaises(ContextBuildError):
            _read(_Provider([_run("i-quality", "2026-01-07")], {"i-quality": 401}), QUALITY)

    def test_a_day_with_two_structured_runs_is_not_guessed_at(self):
        runs = {dt.date(2026, 1, 7): [("run-am", STEPS), ("run-pm", STEPS)]}
        provider = _Provider([_run("i-quality", "2026-01-07")])

        domain = _read(provider, runs)

        self.assertIsNone(domain.repetition_execution)
        self.assertEqual([], provider.file_requests)
        self.assertTrue([note for note in domain.extra_unknowns if "2 structured runs" in note])


class ValidationTests(unittest.TestCase):
    def _field(self) -> dict[str, Any]:
        provider = _Provider(
            [_run("i-quality", "2026-01-07")],
            {"i-quality": fit_fixtures.fit_file_with_laps(_laps_for([360, 356]))},
        )
        return _read(provider, QUALITY).repetition_execution

    def test_columns_declared_in_another_order_are_refused(self):
        field = self._field()
        field["rep_fields"] = list(reversed(field["rep_fields"]))
        errors: list[str] = []

        _validate_repetition_execution(field, "field", errors)

        self.assertTrue(errors)

    def test_a_zero_heart_rate_is_refused_where_null_is_accepted(self):
        field = self._field()
        field["repeats"][0]["steps"][0]["reps"][0][4] = 0
        errors: list[str] = []

        _validate_repetition_execution(field, "field", errors)

        self.assertTrue(errors)

        field["repeats"][0]["steps"][0]["reps"][0][4] = None
        errors = []
        _validate_repetition_execution(field, "field", errors)
        self.assertEqual([], errors)


if __name__ == "__main__":
    unittest.main()
