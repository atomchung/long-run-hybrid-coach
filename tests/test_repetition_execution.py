"""The latest structured run's repetitions, read by the watch's step index (issue #562).

Two halves: ``fit_laps`` turns one original upload and the plan's steps into rows, and
``source_intervals`` decides which run to read -- the one reconciliation attaches to the
session, never the date alone -- and names every way it can come back empty. No real
activity file is committed (AGENTS.md 2): every file here is built by ``fit_fixtures``.
"""

from __future__ import annotations

import datetime as dt
import json
import unittest
import urllib.error
import urllib.request
from typing import Any

from garmin_coach_loop.context_core import (
    BuildWindow,
    ContextBuildError,
    plan_match_pool,
    repeat_run_steps,
)
from garmin_coach_loop.fit_laps import RepetitionsUnreadable, repetition_execution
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


def _laps_for(reps: list[int]) -> list[tuple]:
    laps: list[tuple] = [(0, 600, 1500, 130, 140)]
    for seconds in reps:
        laps.append((1, seconds, 1000, 165, 172))
        laps.append((2, 120, 250, 150, 158))
    laps.append((4, 600, 1400, 138, 145))
    return laps


def _read_laps(laps: list[tuple], steps: list[dict[str, Any]] = STEPS, **options):
    return repetition_execution(fit_fixtures.fit_file_with_laps(laps, **options), steps)


class AlignmentTests(unittest.TestCase):
    def test_each_repetition_is_read_under_the_step_the_watch_recorded_it_in(self):
        blocks = _read_laps(_laps_for([360, 356, 384, 331]))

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

        work = _read_laps(laps)[0]["steps"][0]

        self.assertEqual([1, 360, 1000, 360, 164, 179], work["reps"][0])
        self.assertEqual(2, work["reps"][1][0])

    def test_a_run_that_ends_early_has_fewer_rows_than_it_prescribed(self):
        laps = _laps_for([360, 358])[:-1]  # no cool-down, two of four repetitions

        work, jog = _read_laps(laps)[0]["steps"]

        self.assertEqual(2, len(work["reps"]))
        self.assertEqual(2, len(jog["reps"]))

    def test_a_repeat_left_early_for_the_cool_down_keeps_the_passes_it_had(self):
        laps = _laps_for([360, 358])  # two of four passes, then straight to the cool-down

        work, jog = _read_laps(laps)[0]["steps"]

        self.assertEqual([1, 2], [row[0] for row in work["reps"]])
        self.assertEqual(2, len(jog["reps"]))

    def test_laps_after_the_workout_ended_are_not_repetitions(self):
        laps = _laps_for([360, 356, 384, 331]) + [(NO_STEP, 900, 2500, 150, 160)]

        work, _ = _read_laps(laps)[0]["steps"]

        self.assertEqual(4, len(work["reps"]))

    def test_a_block_the_run_never_reached_keeps_its_steps_with_no_rows(self):
        blocks = _read_laps([(0, 600, 1500, 130, 140)])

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

        first, second = _read_laps(laps, steps)

        self.assertEqual([1, 2], [row[0] for row in first["steps"][0]["reps"]])
        self.assertEqual([45, 44], [row[1] for row in second["steps"][0]["reps"]])

    def test_a_run_not_recorded_against_a_workout_is_none(self):
        """No lap carries a step index: not an error, and not an empty session either."""
        self.assertIsNone(_read_laps([(NO_STEP, 1800, 5000, 150, 160), (NO_STEP, 1800, 5000, 152, 161)]))
        self.assertIsNone(repetition_execution(fit_fixtures.fit_file_without_sets(), STEPS))

    def test_bytes_that_are_not_a_fit_file_raise(self):
        with self.assertRaises(FitParseError):
            repetition_execution(b"not a fit file", STEPS)


class SequenceTests(unittest.TestCase):
    """Laps the plan's own sequence cannot place are refused, not guessed at."""

    def _refused(self, laps: list[tuple], steps: list[dict[str, Any]] = STEPS) -> str:
        with self.assertRaises(RepetitionsUnreadable) as caught:
            _read_laps(laps, steps)
        return caught.exception.observed

    def test_an_index_the_plan_has_no_work_step_for(self):
        for index in (3, 9):  # the repeat's own index, and one past the end
            with self.subTest(index=index):
                observed = self._refused([(0, 600, 1500, 130, 140), (index, 360, 1000, 165, 172)])
                self.assertIn(f"workout step {index}", observed)

    def test_a_pass_more_than_the_block_prescribes(self):
        laps = _laps_for([360, 356, 384, 331])[:-1] + [(1, 340, 1000, 170, 178), (4, 600, 1400, 138, 145)]

        self.assertIn("do not follow", self._refused(laps))

    def test_a_return_to_the_repeat_after_the_cool_down(self):
        laps = _laps_for([360, 356, 384, 331]) + [(1, 340, 1000, 170, 178)]

        self.assertIn("do not follow", self._refused(laps))

    def test_a_workout_step_after_a_lap_that_carried_none(self):
        laps = _laps_for([360])[:3] + [(NO_STEP, 300, 800, 140, 150), (1, 356, 1000, 168, 175)]

        self.assertIn("after a lap that carried none", self._refused(laps))

    def test_a_repeat_of_a_single_step_cannot_be_split_into_passes(self):
        """Six 200 m repetitions and one repetition the watch split six ways record the
        same laps under the same index."""
        steps = [_work("暖身", seconds=600), {"kind": "repeat", "repetitions": 6, "steps": [_work("200公尺", meters=200)]}]
        laps = [(0, 600, 1500, 130, 140)] + [(1, 45, 200, 170, 178)] * 6

        self.assertIn("single step", self._refused(laps, steps))

    def test_a_single_step_repeat_of_one_pass_is_still_read(self):
        steps = [_work("暖身", seconds=600), {"kind": "repeat", "repetitions": 1, "steps": [_work("3公里", meters=3000)]}]
        laps = [(0, 600, 1500, 130, 140), (1, 300, 1000, 165, 170), (1, 300, 1000, 168, 172), (1, 300, 1000, 170, 176)]

        self.assertEqual([[1, 900, 3000, 300, 168, 176]], _read_laps(laps, steps)[0]["steps"][0]["reps"])


class CellTests(unittest.TestCase):
    """A cell the watch did not record is null, never zero, never a sum of part of it."""

    def _row(self, laps: list[tuple], **options) -> list[Any]:
        return _read_laps([(0, 600, 1500, 130, 140), *laps], **options)[0]["steps"][0]["reps"][0]

    def test_heart_rate_the_watch_did_not_record_is_null(self):
        self.assertEqual([1, 360, 1000, 360, None, None], self._row([(1, 360, 1000, None, None)]))

    def test_a_zero_heart_rate_is_not_a_reading(self):
        self.assertEqual([1, 360, 1000, 360, None, None], self._row([(1, 360, 1000, 0, 0)]))

    def test_a_lap_with_no_timer_leaves_time_and_pace_null(self):
        row = self._row([(1, 200, 600, 160, 166, 3000), (1, None, 400, 170, 179, 3100)])

        self.assertEqual([1, None, 1000, None, None, 179], row)

    def test_a_lap_with_no_distance_leaves_distance_null_and_pace_from_speed(self):
        row = self._row([(1, 360, None, 165, 172, 2778)])

        self.assertEqual([1, 360, None, 360, 165, 172], row)

    def test_pace_follows_the_watch_speed_where_the_rounded_distance_disagrees(self):
        """FR570 rounds lap distance to 10 m: 360 m over 120 s, at a speed that says 357 m."""
        row = self._row([(1, 120, 360, 154, 166, 2977)])

        self.assertEqual(360, row[2])
        self.assertEqual(336, row[3])

    def test_the_older_average_speed_field_is_read_when_the_enhanced_one_is_absent(self):
        row = self._row([(1, 120, 360, 154, 166, 2977)], speed_field=13)

        self.assertEqual(336, row[3])

    def test_with_no_speed_at_all_pace_comes_from_time_and_distance(self):
        row = self._row([(1, 360, 1000, 165, 172, None)])

        self.assertEqual(360, row[3])


class PlanHelperTests(unittest.TestCase):
    def test_only_a_running_session_holding_a_repeat_has_steps_to_align_to(self):
        def session(steps, sport="running"):
            return {"sport": sport, "plan": {"kind": "time_axis", "steps": steps}}

        self.assertEqual(STEPS, repeat_run_steps(session(STEPS)))
        self.assertIsNone(repeat_run_steps(session([_work("輕鬆跑", seconds=2400)])))
        self.assertIsNone(repeat_run_steps(session([_work("暖身", seconds=600), _work("節奏", seconds=1200)])))
        self.assertIsNone(repeat_run_steps(session(STEPS, sport="cycling")))

    def test_the_week_is_authoritative_over_the_same_session_in_the_chain(self):
        week = [{"session_id": "a", "status": "week"}]
        chain = [{"session_id": "a", "status": "chain"}, {"session_id": "b"}]

        self.assertEqual([week[0], chain[1]], plan_match_pool(week, chain))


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


def _session(session_id: str, day: str, steps: list[dict[str, Any]], event_id: str | None) -> dict[str, Any]:
    return {
        "session_id": session_id, "sport": "running", "scheduled_date": day, "planned_minutes": 60,
        "adaptation": "vo2", "body_stress": "lower", "cost": "hard",
        "plan": {"kind": "time_axis", "steps": steps},
        "execution": {"publish_supported": True, "external_id": event_id,
                      "delivery_state": "intervals_accepted" if event_id else "not_published"},
    }


def _run(activity_id: str, day: str, hour: int = 7, paired: str | None = None) -> dict[str, Any]:
    return {"id": activity_id, "type": "Run", "start_date_local": f"{day}T{hour:02d}:00:00",
            "moving_time": 3600, "distance": 9000.0, "average_speed": 2.5,
            "average_heartrate": 150, "trainer": False, "paired_event_id": paired}


class _Provider:
    """The reads a build makes, with each activity's original upload answered per id."""

    def __init__(self, activities, files=None, segments=None):
        self.activities = activities
        self.files = files or {}
        self.segments = segments or {}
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
            activity_id = url.split("/")[-2]
            return ProviderResponse(json.dumps({"icu_intervals": self.segments.get(activity_id, [])}).encode("utf-8"))
        if "/activities" in url:
            return ProviderResponse(json.dumps(self.activities).encode("utf-8"))
        if "/wellness" in url:
            return ProviderResponse(b"[]")
        if url.endswith("/sport-settings"):
            return ProviderResponse(b"[]")
        if "/pace-curves?" in url:
            return ProviderResponse(json.dumps(EMPTY_PACE_CURVES).encode("utf-8"))
        raise AssertionError(f"unexpected URL: {url}")


def _read(provider: _Provider, sessions: list[dict[str, Any]], confirmed=None):
    return fetch_domain(
        CREDENTIALS, WINDOW, fetch=provider,
        structured_dates=frozenset(dt.date.fromisoformat(s["scheduled_date"]) for s in sessions),
        match_pool=sessions, confirmed_matches=confirmed,
    )


QUALITY = [_session("run-quality", "2026-01-07", STEPS, "ev-quality")]
GOOD_FILE = fit_fixtures.fit_file_with_laps(_laps_for([360, 356, 384, 331]))


def _notes(domain) -> list[str]:
    return [note for note in domain.extra_unknowns if note.startswith("repetition_execution")]


class SourceReadTests(unittest.TestCase):
    def test_the_paired_run_is_read_and_carries_its_provenance(self):
        provider = _Provider(
            [_run("i-quality", "2026-01-07", paired="ev-quality"), _run("i-easy", "2026-01-08")],
            {"i-quality": GOOD_FILE},
        )

        field = _read(provider, QUALITY).repetition_execution
        session = field["sessions"][0]

        self.assertEqual("intervals:i-quality", session["activity_id"])
        self.assertEqual("2026-01-07", session["date"])
        self.assertEqual("run-quality", session["planned_session_id"])
        self.assertEqual("reconciled", session["activity_source"])
        self.assertIs(False, session["recorded_indoors"])
        self.assertEqual(list(REPETITION_ROW_FIELDS), field["rep_fields"])
        self.assertEqual(["i-quality"], provider.file_requests)
        errors: list[str] = []
        _validate_repetition_execution(field, "field", errors)
        self.assertEqual([], errors)

    def test_intervals_run_a_day_late_are_read_for_the_run_they_were(self):
        """Tuesday's intervals on Wednesday, Wednesday's easy run on Tuesday."""
        sessions = [_session("run-quality", "2026-01-06", STEPS, "ev-quality")]
        provider = _Provider(
            [_run("i-easy", "2026-01-06"), _run("i-quality", "2026-01-07", paired="ev-quality")],
            {"i-quality": GOOD_FILE},
        )

        domain = _read(provider, sessions)

        self.assertEqual(["i-quality"], provider.file_requests)
        self.assertEqual("intervals:i-quality", domain.repetition_execution["sessions"][0]["activity_id"])
        self.assertEqual([], _notes(domain))

    def test_a_second_run_the_same_day_does_not_hide_the_intervals(self):
        provider = _Provider(
            [_run("i-quality", "2026-01-07", 7, paired="ev-quality"), _run("i-easy", "2026-01-07", 18)],
            {"i-quality": GOOD_FILE},
        )

        domain = _read(provider, QUALITY)

        self.assertEqual(["i-quality"], provider.file_requests)
        self.assertEqual(1, len(domain.repetition_execution["sessions"]))

    def test_a_run_reconciliation_does_not_attach_is_never_read(self):
        """Same day as the session, but two runs and no pairing: nothing says which."""
        provider = _Provider([_run("i-a", "2026-01-07", 7), _run("i-b", "2026-01-07", 18)])

        domain = _read(provider, QUALITY)

        # Looked, and nothing was attached: an empty list, never null (AGENTS.md 3).
        self.assertEqual([], domain.repetition_execution["sessions"])
        self.assertEqual("2025-11-28", domain.repetition_execution["window_start"])
        self.assertEqual([], provider.file_requests)
        self.assertEqual([], _notes(domain))

    def test_an_athlete_confirmed_pairing_is_read(self):
        provider = _Provider([_run("i-a", "2026-01-07", 7), _run("i-b", "2026-01-07", 18)], {"i-a": GOOD_FILE})

        domain = _read(provider, QUALITY, confirmed=[{"session_id": "run-quality", "activity_id": "intervals:i-a"}])

        self.assertEqual(["i-a"], provider.file_requests)
        self.assertEqual(1, len(domain.repetition_execution["sessions"]))

    def test_the_three_newest_attached_runs_are_read_newest_first(self):
        days = ["2025-12-10", "2025-12-17", "2025-12-24", "2025-12-31"]
        sessions = [_session(f"run-{n}", day, STEPS, f"ev-{n}") for n, day in enumerate(days)]
        provider = _Provider(
            [_run(f"i-{n}", day, paired=f"ev-{n}") for n, day in enumerate(days)],
            {f"i-{n}": GOOD_FILE for n in range(len(days))},
        )

        field = _read(provider, sessions).repetition_execution

        self.assertEqual(["i-3", "i-2", "i-1"], provider.file_requests)
        self.assertEqual(["2025-12-31", "2025-12-24", "2025-12-17"], [s["date"] for s in field["sessions"]])

    def test_an_attached_run_outside_the_provider_window_is_not_read(self):
        sessions = [_session("run-old", "2025-11-20", STEPS, "ev-old")]
        provider = _Provider([_run("i-old", "2025-11-20", paired="ev-old")])

        domain = _read(provider, sessions)

        self.assertEqual([], domain.repetition_execution["sessions"])
        self.assertEqual([], provider.file_requests)
        self.assertEqual([], _notes(domain))

    def test_every_way_an_attached_run_comes_back_empty_says_what_was_seen(self):
        cases = {
            "no lap carries a workout step": fit_fixtures.fit_file_without_sets(),
            "could not be parsed": b"not a fit file",
            "could not be read": 500,
            "has no work step for": fit_fixtures.fit_file_with_laps([(7, 360, 1000, 165, 172)]),
        }
        for words, answer in cases.items():
            with self.subTest(words):
                provider = _Provider([_run("i-quality", "2026-01-07", paired="ev-quality")], {"i-quality": answer})

                domain = _read(provider, QUALITY)

                self.assertEqual([], domain.repetition_execution["sessions"])
                notes = _notes(domain)
                self.assertEqual(1, len(notes), domain.extra_unknowns)
                self.assertIn(words, notes[0])
                # Nothing in segment_execution holds this run, so the note points nowhere.
                self.assertNotIn("segment_execution", notes[0])

    def test_the_note_points_at_the_segments_only_when_they_hold_the_run(self):
        segment = {"type": "WORK", "distance": 1000.0, "moving_time": 360, "average_speed": 2.78,
                   "average_heartrate": 165, "max_heartrate": 172, "min_heartrate": 150}
        provider = _Provider(
            [_run("i-quality", "2026-01-07", paired="ev-quality")],
            {"i-quality": fit_fixtures.fit_file_without_sets()},
            {"i-quality": [segment, dict(segment)]},
        )

        domain = _read(provider, QUALITY)

        self.assertIsNotNone(domain.segment_execution)
        self.assertIn("its segments are in segment_execution", _notes(domain)[0])

    def test_a_refused_credential_still_fails_the_build(self):
        provider = _Provider([_run("i-quality", "2026-01-07", paired="ev-quality")], {"i-quality": 401})

        with self.assertRaises(ContextBuildError):
            _read(provider, QUALITY)


class ValidationTests(unittest.TestCase):
    def _field(self) -> dict[str, Any]:
        provider = _Provider(
            [_run("i-quality", "2026-01-07", paired="ev-quality")],
            {"i-quality": fit_fixtures.fit_file_with_laps(_laps_for([360, 356]))},
        )
        return _read(provider, QUALITY).repetition_execution

    def _row(self, field: dict[str, Any]) -> list[Any]:
        return field["sessions"][0]["repeats"][0]["steps"][0]["reps"][0]

    def _errors(self, field: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        _validate_repetition_execution(field, "field", errors)
        return errors

    def test_columns_declared_in_another_order_are_refused(self):
        field = self._field()
        field["rep_fields"] = list(reversed(field["rep_fields"]))

        self.assertTrue(self._errors(field))

    def test_a_zero_heart_rate_is_refused_where_null_is_accepted(self):
        field = self._field()
        row = self._row(field)
        row[4] = 0
        self.assertTrue(self._errors(field))

        row[4] = None
        self.assertEqual([], self._errors(field))

    def test_an_unrecorded_time_or_distance_is_accepted_as_null(self):
        field = self._field()
        row = self._row(field)
        row[1] = row[2] = row[3] = None

        self.assertEqual([], self._errors(field))


if __name__ == "__main__":
    unittest.main()
