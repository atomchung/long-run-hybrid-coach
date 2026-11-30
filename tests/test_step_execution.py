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
    structured_run_steps,
)
from garmin_coach_loop.fit_laps import StepsUnreadable, laps_after_workout, steps_from_laps
from garmin_coach_loop.fit_sets import FitParseError
from garmin_coach_loop.source_intervals import (
    IntervalsCredentials,
    ProviderResponse,
    StepRowsCache,
    fetch_domain,
)
from garmin_coach_loop.validation import STEP_ROW_FIELDS, _validate_step_execution
from tests import fit_fixtures
from tests.fit_fixtures import NO_STEP
from tests.test_intervals_source import EMPTY_PACE_CURVES

CREDENTIALS = IntervalsCredentials("synthetic-test-key-not-real", "i0")
NOW = dt.datetime(2026, 1, 8, 12, 0, 0, tzinfo=dt.timezone.utc)


PACE = {"kind": "pace", "unit": "sec_per_km", "low_seconds_per_km": 355, "high_seconds_per_km": 365}


def _work(name: str, seconds: int | None = None, meters: int | None = None, target: dict | None = None) -> dict[str, Any]:
    duration = (
        {"kind": "time", "seconds": seconds}
        if seconds is not None
        else {"kind": "distance", "meters": meters}
    )
    return {"kind": "work", "name": name, "duration": duration, "target": target or {"kind": "open"}}


# Warm-up, 4 x (1 km, 2 min jog), cool-down: indices 0, 1, 2, 3 (the repeat), 4.
STEPS = [
    _work("暖身", seconds=600),
    {"kind": "repeat", "repetitions": 4, "steps": [_work("1公里", meters=1000, target=PACE), _work("慢跑", seconds=120)]},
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
    return steps_from_laps(fit_fixtures.fit_file_with_laps(laps, **options), steps)


class AlignmentTests(unittest.TestCase):
    def test_each_repetition_is_read_under_the_step_the_watch_recorded_it_in(self):
        steps = _read_laps(_laps_for([360, 356, 384, 331]))

        self.assertEqual(3, len(steps))
        warm, block, cool = steps
        self.assertEqual([[1, 600, 1500, 400, 130, 140]], warm["rows"])
        self.assertEqual([[1, 600, 1400, 429, 138, 145]], cool["rows"])
        self.assertEqual(4, block["repetitions"])
        work, jog = block["steps"]
        self.assertEqual("1公里", work["name"])
        self.assertEqual({"kind": "distance", "meters": 1000}, work["duration"])
        self.assertEqual(
            [[1, 360, 1000, 360, 165, 172], [2, 356, 1000, 356, 165, 172],
             [3, 384, 1000, 384, 165, 172], [4, 331, 1000, 331, 165, 172]],
            work["rows"],
        )
        self.assertEqual([1, 2, 3, 4], [row[0] for row in jog["rows"]])
        self.assertEqual(len(STEP_ROW_FIELDS), len(work["rows"][0]))

    def test_laps_the_watch_split_inside_one_step_are_one_repetition(self):
        """A 1 km auto-lap inside a longer repetition is still that one repetition."""
        laps = [(0, 600, 1500, 130, 140), (1, 200, 600, 160, 166), (1, 160, 400, 170, 179),
                (2, 120, 250, 150, 158), (1, 356, 1000, 168, 175)]

        work = _read_laps(laps)[1]["steps"][0]

        self.assertEqual([1, 360, 1000, 360, 164, 179], work["rows"][0])
        self.assertEqual(2, work["rows"][1][0])

    def test_a_run_that_ends_early_has_fewer_rows_than_it_prescribed(self):
        laps = _laps_for([360, 358])[:-1]  # no cool-down, two of four repetitions

        work, jog = _read_laps(laps)[1]["steps"]

        self.assertEqual(2, len(work["rows"]))
        self.assertEqual(2, len(jog["rows"]))

    def test_a_repeat_left_early_for_the_cool_down_keeps_the_passes_it_had(self):
        laps = _laps_for([360, 358])  # two of four passes, then straight to the cool-down

        work, jog = _read_laps(laps)[1]["steps"]

        self.assertEqual([1, 2], [row[0] for row in work["rows"]])
        self.assertEqual(2, len(jog["rows"]))

    def test_laps_after_the_workout_ended_are_not_repetitions(self):
        laps = _laps_for([360, 356, 384, 331]) + [(NO_STEP, 900, 2500, 150, 160)]

        work, _ = _read_laps(laps)[1]["steps"]

        self.assertEqual(4, len(work["rows"]))

    def test_a_block_the_run_never_reached_keeps_its_steps_with_no_rows(self):
        steps = _read_laps([(0, 600, 1500, 130, 140)])

        self.assertEqual(1, len(steps[0]["rows"]))
        self.assertEqual([[], []], [step["rows"] for step in steps[1]["steps"]])
        self.assertEqual([], steps[2]["rows"])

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

        _, first, second = _read_laps(laps, steps)

        self.assertEqual([1, 2], [row[0] for row in first["steps"][0]["rows"]])
        self.assertEqual([45, 44], [row[1] for row in second["steps"][0]["rows"]])

    def test_a_run_not_recorded_against_a_workout_is_none(self):
        """No lap carries a step index: not an error, and not an empty session either."""
        self.assertIsNone(_read_laps([(NO_STEP, 1800, 5000, 150, 160), (NO_STEP, 1800, 5000, 152, 161)]))
        self.assertIsNone(steps_from_laps(fit_fixtures.fit_file_without_sets(), STEPS))

    def test_bytes_that_are_not_a_fit_file_raise(self):
        with self.assertRaises(FitParseError):
            steps_from_laps(b"not a fit file", STEPS)


class EveryStepTests(unittest.TestCase):
    """Every step of a structured plan has rows, whatever kind of session it is."""

    def test_a_tempo_block_between_a_warm_up_and_a_cool_down_is_read_whole(self):
        tempo = [_work("暖身", seconds=600), _work("節奏", seconds=1200, target=PACE), _work("緩和", seconds=600)]
        # The 20-minute block auto-lapped every kilometre: four laps, one pass.
        laps = [(0, 600, 1500, 130, 140), (1, 290, 1000, 158, 162), (1, 292, 1000, 160, 164),
                (1, 294, 1000, 162, 166), (1, 324, 1100, 163, 168), (2, 600, 1400, 138, 145)]

        warm, block, cool = _read_laps(laps, tempo)

        self.assertEqual("節奏", block["name"])
        self.assertEqual(PACE, block["target"])
        self.assertEqual([[1, 1200, 4100, 293, 161, 168]], block["rows"])
        self.assertEqual(1, len(warm["rows"]))
        self.assertEqual(1, len(cool["rows"]))


class AfterWorkoutTests(unittest.TestCase):
    def test_laps_after_the_workout_ended_are_summed_into_one_row(self):
        laps = _laps_for([360, 356, 384, 331]) + [(NO_STEP, 900, 2500, 150, 160), (NO_STEP, 300, 800, 148, 155)]

        self.assertEqual([1, 1200, 3300, 364, 150, 160], laps_after_workout(fit_fixtures.fit_file_with_laps(laps)))

    def test_no_laps_after_the_workout_is_none(self):
        self.assertIsNone(laps_after_workout(fit_fixtures.fit_file_with_laps(_laps_for([360]))))

    def test_a_session_carries_its_after_workout_row(self):
        laps = _laps_for([360, 356, 384, 331]) + [(NO_STEP, 900, 2500, 150, 160)]
        provider = _Provider([_run("i-quality", "2026-01-07", paired="ev-quality")],
                             {"i-quality": fit_fixtures.fit_file_with_laps(laps)})

        session = _read(provider, QUALITY).step_execution["sessions"][0]

        self.assertEqual(900, session["after_workout"][1])


class SequenceTests(unittest.TestCase):
    """Laps the plan's own sequence cannot place are refused, not guessed at."""

    def _refused(self, laps: list[tuple], steps: list[dict[str, Any]] = STEPS) -> str:
        with self.assertRaises(StepsUnreadable) as caught:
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

        self.assertEqual([[1, 900, 3000, 300, 168, 176]], _read_laps(laps, steps)[1]["steps"][0]["rows"])


class CellTests(unittest.TestCase):
    """A cell the watch did not record is null, never zero, never a sum of part of it."""

    def _row(self, laps: list[tuple], **options) -> list[Any]:
        return _read_laps([(0, 600, 1500, 130, 140), *laps], **options)[1]["steps"][0]["rows"][0]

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
    def test_structure_is_more_than_one_step_and_a_pace_target_never_a_kind(self):
        def session(steps, sport="running"):
            return {"sport": sport, "plan": {"kind": "time_axis", "steps": steps}}

        tempo = [_work("暖身", seconds=600), _work("節奏", seconds=1200, target=PACE), _work("緩和", seconds=600)]
        self.assertEqual(STEPS, structured_run_steps(session(STEPS)))
        self.assertEqual(tempo, structured_run_steps(session(tempo)))
        # One step, whatever its target: its execution is the whole-run average.
        self.assertIsNone(structured_run_steps(session([_work("輕鬆跑", seconds=2400, target=PACE)])))
        # Several steps, all open, no repeat: nothing prescribed to read against.
        self.assertIsNone(structured_run_steps(session([_work("暖身", seconds=600), _work("輕鬆", seconds=1200)])))
        # A repeat qualifies whatever its targets: hill repeats by effort, distance reps.
        hills = [_work("暖身", seconds=600), {"kind": "repeat", "repetitions": 6, "steps": [
            _work("上坡", seconds=60), _work("下坡走", seconds=90)]}]
        self.assertEqual(hills, structured_run_steps(session(hills)))
        # So does a step held to a heart-rate ceiling.
        hr = [_work("暖身", seconds=600), _work("穩定", seconds=1800,
              target={"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 150})]
        self.assertEqual(hr, structured_run_steps(session(hr)))
        # A repeat of one step and nothing else is still a repeat: it goes to alignment,
        # which says why its passes cannot be told apart, rather than vanishing.
        strides = [{"kind": "repeat", "repetitions": 6, "steps": [_work("400公尺", meters=400, target=PACE)]}]
        self.assertEqual(strides, structured_run_steps(session(strides)))
        self.assertIsNone(structured_run_steps(session(STEPS, sport="cycling")))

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
        self.requests: list[str] = []
        self.dry = False
        self.after_dry: list[str] = []

    def __call__(self, request: urllib.request.Request) -> ProviderResponse:
        url = request.full_url
        self.requests.append(url)
        if self.dry:
            self.after_dry.append(url)
            raise urllib.error.HTTPError(url, 429, "status", {}, None)
        if url.endswith("/file"):
            activity_id = url.split("/")[-2]
            self.file_requests.append(activity_id)
            answer = self.files.get(activity_id, fit_fixtures.fit_file_without_sets())
            if answer == "timeout":
                raise urllib.error.URLError(TimeoutError("timed out"))
            if answer == "dry":
                # The shared pool runs out here: this and every later request is a 429.
                self.dry = True
                raise urllib.error.HTTPError(url, 429, "status", {}, None)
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


def _read(provider: _Provider, sessions: list[dict[str, Any]], confirmed=None, *, cache=None,
          credentials=CREDENTIALS, namespace=None):
    return fetch_domain(
        credentials, WINDOW, fetch=provider,
        structured_dates=frozenset(dt.date.fromisoformat(s["scheduled_date"]) for s in sessions),
        match_pool=sessions, confirmed_matches=confirmed, step_cache=cache, cache_namespace=namespace,
    )


QUALITY = [_session("run-quality", "2026-01-07", STEPS, "ev-quality")]
OWNER = "/data/owners/owner-1"
GOOD_FILE = fit_fixtures.fit_file_with_laps(_laps_for([360, 356, 384, 331]))


def _notes(domain) -> list[str]:
    return [note for note in domain.extra_unknowns if note.startswith("step_execution")]


class SourceReadTests(unittest.TestCase):
    def test_the_paired_run_is_read_and_carries_its_provenance(self):
        provider = _Provider(
            [_run("i-quality", "2026-01-07", paired="ev-quality"), _run("i-easy", "2026-01-08")],
            {"i-quality": GOOD_FILE},
        )

        field = _read(provider, QUALITY).step_execution
        session = field["sessions"][0]

        self.assertEqual("intervals:i-quality", session["activity_id"])
        self.assertEqual("2026-01-07", session["date"])
        self.assertEqual("run-quality", session["planned_session_id"])
        self.assertEqual("reconciled", session["activity_source"])
        self.assertIs(False, session["recorded_indoors"])
        self.assertEqual(list(STEP_ROW_FIELDS), field["row_fields"])
        self.assertEqual(["i-quality"], provider.file_requests)
        errors: list[str] = []
        _validate_step_execution(field, "field", errors)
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
        self.assertEqual("intervals:i-quality", domain.step_execution["sessions"][0]["activity_id"])
        self.assertEqual([], _notes(domain))

    def test_a_second_run_the_same_day_does_not_hide_the_intervals(self):
        provider = _Provider(
            [_run("i-quality", "2026-01-07", 7, paired="ev-quality"), _run("i-easy", "2026-01-07", 18)],
            {"i-quality": GOOD_FILE},
        )

        domain = _read(provider, QUALITY)

        self.assertEqual(["i-quality"], provider.file_requests)
        self.assertEqual(1, len(domain.step_execution["sessions"]))

    def test_a_run_reconciliation_does_not_attach_is_never_read(self):
        """Same day as the session, but two runs and no pairing: nothing says which."""
        provider = _Provider([_run("i-a", "2026-01-07", 7), _run("i-b", "2026-01-07", 18)])

        domain = _read(provider, QUALITY)

        # Looked, and nothing was attached: an empty list, never null (AGENTS.md 3).
        self.assertEqual([], domain.step_execution["sessions"])
        self.assertEqual("2025-11-28", domain.step_execution["window_start"])
        self.assertEqual([], provider.file_requests)
        self.assertEqual([], _notes(domain))

    def test_an_athlete_confirmed_pairing_is_read(self):
        provider = _Provider([_run("i-a", "2026-01-07", 7), _run("i-b", "2026-01-07", 18)], {"i-a": GOOD_FILE})

        domain = _read(provider, QUALITY, confirmed=[{"session_id": "run-quality", "activity_id": "intervals:i-a"}])

        self.assertEqual(["i-a"], provider.file_requests)
        self.assertEqual(1, len(domain.step_execution["sessions"]))

    def test_the_three_newest_attached_runs_are_read_newest_first(self):
        days = ["2025-12-10", "2025-12-17", "2025-12-24", "2025-12-31"]
        sessions = [_session(f"run-{n}", day, STEPS, f"ev-{n}") for n, day in enumerate(days)]
        provider = _Provider(
            [_run(f"i-{n}", day, paired=f"ev-{n}") for n, day in enumerate(days)],
            {f"i-{n}": GOOD_FILE for n in range(len(days))},
        )

        field = _read(provider, sessions).step_execution

        self.assertEqual(["i-3", "i-2", "i-1"], provider.file_requests)
        self.assertEqual(["2025-12-31", "2025-12-24", "2025-12-17"], [s["date"] for s in field["sessions"]])

    def test_an_attached_run_outside_the_provider_window_is_not_read(self):
        sessions = [_session("run-old", "2025-11-20", STEPS, "ev-old")]
        provider = _Provider([_run("i-old", "2025-11-20", paired="ev-old")])

        domain = _read(provider, sessions)

        self.assertEqual([], domain.step_execution["sessions"])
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

                self.assertEqual([], domain.step_execution["sessions"])
                # Attached and unreadable is not "nothing attached": the run is named.
                [named] = domain.step_execution["unreadable"]
                self.assertEqual(("intervals:i-quality", "2026-01-07"), (named["activity_id"], named["date"]))
                self.assertIn(words, named["reason"])
                notes = _notes(domain)
                self.assertEqual(1, len(notes), domain.extra_unknowns)
                self.assertIn(words, notes[0])
                # Nothing in segment_execution holds this run, so the note points nowhere.
                self.assertNotIn("segment_execution", notes[0])

    def test_a_dry_request_budget_costs_this_read_and_not_the_build(self):
        days = ["2026-01-03", "2026-01-05", "2026-01-07"]
        sessions = [_session(f"run-{n}", day, STEPS, f"ev-{n}") for n, day in enumerate(days)]
        provider = _Provider(
            [_run(f"i-{n}", day, paired=f"ev-{n}") for n, day in enumerate(days)],
            {f"i-{n}": 429 for n in range(len(days))},
        )

        domain = _read(provider, sessions)

        # One request into an empty pool, then nothing more spent on it.
        self.assertEqual(["i-2"], provider.file_requests)
        self.assertEqual([], domain.step_execution["sessions"])
        self.assertEqual(
            ["intervals:i-2", "intervals:i-1", "intervals:i-0"],
            [item["activity_id"] for item in domain.step_execution["unreadable"]],
        )
        self.assertTrue(all("budget" in item["reason"] for item in domain.step_execution["unreadable"]))

    def test_a_lone_repeat_of_one_step_is_named_as_unreadable_not_dropped(self):
        strides = [{"kind": "repeat", "repetitions": 3, "steps": [_work("400公尺", meters=400, target=PACE)]}]
        laps = [(0, 100, 400, 160, 168), (0, 99, 400, 162, 170), (0, 98, 400, 163, 171)]
        provider = _Provider(
            [_run("i-strides", "2026-01-07", paired="ev-strides")],
            {"i-strides": fit_fixtures.fit_file_with_laps(laps)},
        )

        domain = _read(provider, [_session("run-strides", "2026-01-07", strides, "ev-strides")])

        self.assertEqual([], domain.step_execution["sessions"])
        [named] = domain.step_execution["unreadable"]
        self.assertEqual("intervals:i-strides", named["activity_id"])
        self.assertIn("a repeat of a single step", named["reason"])

    def test_a_pool_that_runs_dry_at_the_step_read_does_not_fail_the_build(self):
        """The step read is the last provider read, so a dry pool there has nothing
        after it to fail: the build completes with the runs named."""
        provider = _Provider([_run("i-quality", "2026-01-07", paired="ev-quality")], {"i-quality": "dry"})

        domain = _read(provider, QUALITY)

        self.assertEqual([], provider.after_dry)
        self.assertEqual([], domain.step_execution["sessions"])
        self.assertIn("budget", domain.step_execution["unreadable"][0]["reason"])

    def test_a_download_that_times_out_costs_that_run_only(self):
        provider = _Provider([_run("i-quality", "2026-01-07", paired="ev-quality")], {"i-quality": "timeout"})

        domain = _read(provider, QUALITY)

        self.assertEqual(["i-quality", "i-quality"], provider.file_requests)  # one retry
        self.assertEqual("its original file could not be read", domain.step_execution["unreadable"][0]["reason"])

    def test_segments_emptied_by_de_duplication_stay_an_object(self):
        segment = {"type": "WORK", "distance": 1000.0, "moving_time": 360, "average_speed": 2.78,
                   "average_heartrate": 165, "max_heartrate": 172, "min_heartrate": 150}
        provider = _Provider(
            [_run("i-quality", "2026-01-07", paired="ev-quality")], {"i-quality": GOOD_FILE},
            {"i-quality": [segment, dict(segment)]},
        )

        domain = _read(provider, QUALITY)

        self.assertEqual([], domain.segment_execution["activities"])

    def test_a_read_by_step_is_not_repeated_in_the_segments_and_one_that_failed_keeps_them(self):
        segment = {"type": "WORK", "distance": 1000.0, "moving_time": 360, "average_speed": 2.78,
                   "average_heartrate": 165, "max_heartrate": 172, "min_heartrate": 150}
        sessions = [_session("run-a", "2026-01-05", STEPS, "ev-a"), _session("run-b", "2026-01-07", STEPS, "ev-b")]
        provider = _Provider(
            [_run("i-a", "2026-01-05", paired="ev-a"), _run("i-b", "2026-01-07", paired="ev-b")],
            {"i-a": fit_fixtures.fit_file_without_sets(), "i-b": GOOD_FILE},
            {"i-a": [segment, dict(segment)], "i-b": [segment, dict(segment)]},
        )

        domain = _read(provider, sessions)

        self.assertEqual(["intervals:i-b"], [s["activity_id"] for s in domain.step_execution["sessions"]])
        self.assertEqual(["intervals:i-a"], [a["activity_id"] for a in domain.segment_execution["activities"]])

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


class CacheTests(unittest.TestCase):
    """A conversation's later builds do not download a structured run's file again."""

    def _provider(self, answer=GOOD_FILE) -> _Provider:
        return _Provider([_run("i-quality", "2026-01-07", paired="ev-quality")], {"i-quality": answer})

    def test_a_second_build_reuses_the_aligned_rows(self):
        cache = StepRowsCache()
        first, second = self._provider(), self._provider()

        a = _read(first, QUALITY, cache=cache, namespace=OWNER).step_execution
        b = _read(second, QUALITY, cache=cache, namespace=OWNER).step_execution

        self.assertEqual(["i-quality"], first.file_requests)
        self.assertEqual([], second.file_requests)
        self.assertEqual(a, b)

    def test_another_athlete_never_reads_these_rows(self):
        cache = StepRowsCache()
        _read(self._provider(), QUALITY, cache=cache, namespace=OWNER)
        other = self._provider()

        _read(other, QUALITY, cache=cache, credentials=IntervalsCredentials("synthetic-key-2", "i9"),
              namespace="/data/owners/someone-else")

        self.assertEqual(["i-quality"], other.file_requests)

    def test_a_deleted_owner_connecting_again_never_reads_the_old_rows(self):
        """Every hosted token reads as athlete "0", so the gateway keys by the owner's
        store. Deletion removes that store; the athlete who comes back gets a new one, and
        the rows read for the deleted account are unreachable from then on."""
        cache = StepRowsCache()
        _read(self._provider(), QUALITY, cache=cache, namespace="/data/owners/owner-old")
        returning = self._provider()

        _read(returning, QUALITY, cache=cache, namespace="/data/owners/owner-new")

        self.assertEqual(["i-quality"], returning.file_requests)

    def test_a_session_whose_steps_changed_is_aligned_again(self):
        cache = StepRowsCache()
        _read(self._provider(), QUALITY, cache=cache, namespace=OWNER)
        rewritten = [_session("run-quality", "2026-01-07", [*STEPS[:2], _work("緩和", seconds=900)], "ev-quality")]
        again = self._provider()

        _read(again, rewritten, cache=cache, namespace=OWNER)

        self.assertEqual(["i-quality"], again.file_requests)

    def test_rows_expire_after_their_time(self):
        now = [0.0]
        cache = StepRowsCache(ttl_seconds=60, clock=lambda: now[0])
        _read(self._provider(), QUALITY, cache=cache, namespace=OWNER)
        now[0] = 61.0
        later = self._provider()

        _read(later, QUALITY, cache=cache, namespace=OWNER)

        self.assertEqual(["i-quality"], later.file_requests)

    def test_the_cache_holds_at_most_its_size(self):
        cache = StepRowsCache(max_entries=2)
        for n in range(3):
            cache.put(("i0", f"i-{n}", "d"), "rows", [])

        self.assertEqual(2, len(cache))
        self.assertIsNone(cache.get(("i0", "i-0", "d")))

    def test_a_reason_a_file_could_not_be_read_is_not_kept(self):
        """A truncated download reads like a file with no steps; the next build asks again."""
        cache = StepRowsCache()
        _read(self._provider(fit_fixtures.fit_file_without_sets()), QUALITY, cache=cache, namespace=OWNER)
        again = self._provider(fit_fixtures.fit_file_without_sets())

        domain = _read(again, QUALITY, cache=cache, namespace=OWNER)

        self.assertEqual(["i-quality"], again.file_requests)
        self.assertIn("no lap carries a workout step", _notes(domain)[0])

    def test_without_an_owner_nothing_is_kept(self):
        """Every hosted token reads as athlete "0": no namespace, no cache."""
        cache = StepRowsCache()
        _read(self._provider(), QUALITY, cache=cache)
        again = self._provider()

        _read(again, QUALITY, cache=cache)

        self.assertEqual(["i-quality"], again.file_requests)
        self.assertEqual(0, len(cache))

    def test_expired_rows_leave_on_a_write_too(self):
        now = [0.0]
        cache = StepRowsCache(ttl_seconds=60, clock=lambda: now[0])
        cache.put(("/data/owners/gone", "i-1", "d"), "rows", [])
        now[0] = 61.0

        cache.put(("/data/owners/other", "i-2", "d"), "rows", [])

        self.assertEqual(1, len(cache))

    def test_expired_rows_of_another_owner_leave_on_a_read(self):
        now = [0.0]
        cache = StepRowsCache(ttl_seconds=60, clock=lambda: now[0])
        cache.put(("/data/owners/gone", "i-1", "d"), "rows", [])
        now[0] = 61.0

        self.assertIsNone(cache.get(("/data/owners/other", "i-2", "d")))

        self.assertEqual(0, len(cache))

    def test_a_provider_failure_is_not_kept(self):
        cache = StepRowsCache()
        _read(self._provider(500), QUALITY, cache=cache, namespace=OWNER)
        retry = self._provider()

        domain = _read(retry, QUALITY, cache=cache, namespace=OWNER)

        self.assertEqual(["i-quality"], retry.file_requests)
        self.assertEqual(1, len(domain.step_execution["sessions"]))


SEGMENT = {"type": "WORK", "distance": 1000.0, "moving_time": 360, "average_speed": 2.78,
           "average_heartrate": 165, "max_heartrate": 172, "min_heartrate": 150}


class PerActivityReadCacheTests(unittest.TestCase):
    """A run's streams and intervals are read once per owner too (issue #575)."""

    def _provider(self, day: str = "2026-01-05", **row) -> _Provider:
        run = {**_run("i-run", day), **row}
        return _Provider([run], segments={"i-run": [SEGMENT, dict(SEGMENT)]})

    def _sessions(self, day: str = "2026-01-05") -> list[dict[str, Any]]:
        # Structured that day, so its intervals are read; never paired, so no file is.
        return [_session("run-q", day, STEPS, None)]

    @staticmethod
    def _count(provider: _Provider, part: str) -> int:
        return sum(1 for url in provider.requests if url.split("intervals.icu", 1)[-1].find(part) >= 0)

    def test_a_second_build_reuses_the_drift_ends_and_the_segments(self):
        cache = StepRowsCache()
        first, second = self._provider(), self._provider()

        a = _read(first, self._sessions(), cache=cache, namespace=OWNER)
        b = _read(second, self._sessions(), cache=cache, namespace=OWNER)

        self.assertEqual((1, 1), (self._count(first, "/streams?"), self._count(first, "/intervals")))
        self.assertEqual((0, 0), (self._count(second, "/streams?"), self._count(second, "/intervals")))
        self.assertEqual(a.segment_execution, b.segment_execution)
        self.assertEqual(a.run_drift, b.run_drift)
        self.assertEqual(a.extra_unknowns, b.extra_unknowns)

    def test_ends_read_from_real_streams_are_the_same_from_the_cache(self):
        streams = fit_fixtures.drift_streams(
            heartrate=[140] * 600 + [150] * 600 + [160] * 600,
            velocity_smooth=[3.0] * 1800,
        )

        class Streams(_Provider):
            def __call__(self, request):
                if "/streams?" in request.full_url:
                    self.requests.append(request.full_url)
                    return ProviderResponse(json.dumps(streams).encode("utf-8"))
                return super().__call__(request)

        cache = StepRowsCache()
        first = Streams([_run("i-run", "2026-01-05")])
        second = Streams([_run("i-run", "2026-01-05")])

        a = _read(first, [], cache=cache, namespace=OWNER).run_drift
        b = _read(second, [], cache=cache, namespace=OWNER).run_drift

        self.assertIsNotNone(a)
        self.assertEqual(a, b)
        self.assertEqual(0, self._count(second, "/streams?"))

    def test_a_cropped_activity_is_read_again(self):
        for field, value in (("moving_time", 3000), ("elapsed_time", 4000), ("distance", 8000.0)):
            with self.subTest(field):
                cache = StepRowsCache()
                _read(self._provider(), self._sessions(), cache=cache, namespace=OWNER)
                cropped = self._provider(**{field: value})

                _read(cropped, self._sessions(), cache=cache, namespace=OWNER)

                self.assertEqual(1, self._count(cropped, "/streams?"))
                self.assertEqual(1, self._count(cropped, "/intervals"))

    def test_intervals_of_a_run_two_days_old_or_newer_are_read_every_build(self):
        """The athlete may still re-split them by hand, which moves no total."""
        for day in ("2026-01-08", "2026-01-07", "2026-01-06"):
            with self.subTest(day):
                cache = StepRowsCache()
                _read(self._provider(day), self._sessions(day), cache=cache, namespace=OWNER)
                again = self._provider(day)

                _read(again, self._sessions(day), cache=cache, namespace=OWNER)

                self.assertEqual(1, self._count(again, "/intervals"))
                # The streams are not re-split by hand, so they are kept at any age.
                self.assertEqual(0, self._count(again, "/streams?"))

    def test_without_an_owner_neither_is_kept(self):
        cache = StepRowsCache()
        _read(self._provider(), self._sessions(), cache=cache)
        again = self._provider()

        _read(again, self._sessions(), cache=cache)

        self.assertEqual((1, 1), (self._count(again, "/streams?"), self._count(again, "/intervals")))
        self.assertEqual(0, len(cache))

    def test_another_owner_never_reads_them(self):
        cache = StepRowsCache()
        _read(self._provider(), self._sessions(), cache=cache, namespace=OWNER)
        other = self._provider()

        _read(other, self._sessions(), cache=cache, namespace="/data/owners/someone-else")

        self.assertEqual((1, 1), (self._count(other, "/streams?"), self._count(other, "/intervals")))

    def test_a_failed_read_is_not_kept(self):
        class Failing(_Provider):
            def __call__(self, request):
                url = request.full_url
                if "/streams?" in url or url.endswith("/intervals"):
                    self.requests.append(url)
                    raise urllib.error.HTTPError(url, 500, "status", {}, None)
                return super().__call__(request)

        cache = StepRowsCache()
        failing = Failing([_run("i-run", "2026-01-05")], segments={"i-run": [SEGMENT, dict(SEGMENT)]})
        domain = _read(failing, self._sessions(), cache=cache, namespace=OWNER)
        self.assertIn("run_drift: 1 activity stream read(s) failed", domain.extra_unknowns)
        retry = self._provider()

        _read(retry, self._sessions(), cache=cache, namespace=OWNER)

        self.assertEqual((1, 1), (self._count(retry, "/streams?"), self._count(retry, "/intervals")))

    def test_a_body_that_is_not_a_list_of_streams_is_not_kept(self):
        class Odd(_Provider):
            def __call__(self, request):
                if "/streams?" in request.full_url:
                    self.requests.append(request.full_url)
                    return ProviderResponse(b"{}")
                return super().__call__(request)

        cache = StepRowsCache()
        _read(Odd([_run("i-run", "2026-01-05")]), [], cache=cache, namespace=OWNER)
        again = Odd([_run("i-run", "2026-01-05")])

        _read(again, [], cache=cache, namespace=OWNER)

        self.assertEqual(1, self._count(again, "/streams?"))

    def _streams_provider(self, body: Any) -> _Provider:
        class Answering(_Provider):
            def __call__(self, request):
                if "/streams?" in request.full_url:
                    self.requests.append(request.full_url)
                    return ProviderResponse(json.dumps(body).encode("utf-8"))
                return super().__call__(request)

        return Answering([_run("i-run", "2026-01-05")])

    def test_a_streams_body_without_usable_heart_rate_is_not_kept(self):
        """Not yet analysed reads the same as these; the next build asks again."""
        bodies = {
            "empty": [],
            "nulls": [None],
            "no heart-rate series": [{"type": "cadence", "data": [170] * 1200}],
            "heart rate of nulls": [{"type": "heartrate", "data": [None] * 1200}],
        }
        for name, body in bodies.items():
            with self.subTest(name):
                cache = StepRowsCache()
                first = _read(self._streams_provider(body), [], cache=cache, namespace=OWNER)
                again = self._streams_provider(body)

                _read(again, [], cache=cache, namespace=OWNER)

                self.assertIsNone(first.run_drift)
                self.assertEqual(1, self._count(again, "/streams?"))

    def test_a_run_that_really_is_too_short_is_kept_as_that(self):
        body = [{"type": "heartrate", "data": [140] * 600}]
        cache = StepRowsCache()
        first = _read(self._streams_provider(body), [], cache=cache, namespace=OWNER)
        again = self._streams_provider(body)

        second = _read(again, [], cache=cache, namespace=OWNER)

        self.assertIsNone(first.run_drift)
        self.assertIsNone(second.run_drift)
        self.assertEqual(0, self._count(again, "/streams?"))

    def test_the_default_bound_keeps_four_kinds_for_the_same_owners(self):
        self.assertEqual(2048, StepRowsCache()._max)


class StrengthFileCacheTests(unittest.TestCase):
    """A strength session's original file is read once per owner, too."""

    def _provider(self) -> _Provider:
        lift = {"id": "i-lift", "type": "WeightTraining", "start_date_local": "2026-01-07T18:00:00",
                "moving_time": 3600, "average_heartrate": 110}
        return _Provider([lift], {"i-lift": fit_fixtures.fit_file_with_sets([(40000, 1), (90000, 0)] * 3)})

    def test_a_second_build_reuses_the_set_summary(self):
        cache = StepRowsCache()
        first, second = self._provider(), self._provider()

        a = _read(first, [], cache=cache, namespace="/data/owners/o1")
        b = _read(second, [], cache=cache, namespace="/data/owners/o1")

        self.assertEqual(["i-lift"], first.file_requests)
        self.assertEqual([], second.file_requests)
        self.assertEqual(a.set_structure, b.set_structure)
        self.assertIsNotNone(a.set_structure)

    def test_a_deleted_owner_connecting_again_reads_the_file_again(self):
        cache = StepRowsCache()
        _read(self._provider(), [], cache=cache, namespace="/data/owners/o1")
        returning = self._provider()

        _read(returning, [], cache=cache, namespace="/data/owners/o2")

        self.assertEqual(["i-lift"], returning.file_requests)


class ValidationTests(unittest.TestCase):
    def _field(self) -> dict[str, Any]:
        provider = _Provider(
            [_run("i-quality", "2026-01-07", paired="ev-quality")],
            {"i-quality": fit_fixtures.fit_file_with_laps(_laps_for([360, 356]))},
        )
        return _read(provider, QUALITY).step_execution

    def _row(self, field: dict[str, Any]) -> list[Any]:
        return field["sessions"][0]["steps"][1]["steps"][0]["rows"][0]

    def _errors(self, field: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        _validate_step_execution(field, "field", errors)
        return errors

    def test_columns_declared_in_another_order_are_refused(self):
        field = self._field()
        field["row_fields"] = list(reversed(field["row_fields"]))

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

    def test_the_after_workout_row_is_checked_cell_by_cell(self):
        field = self._field()
        session = field["sessions"][0]
        session["after_workout"] = [1, 600, 1400, 429, 142, 150]
        self.assertEqual([], self._errors(field))

        session["after_workout"] = [1, 600, 1400, 429, 0, 150]  # zero is not a reading
        self.assertIn("field.sessions[0].after_workout.average_hr", " ".join(self._errors(field)))

        session["after_workout"] = [1, "600", 1400, 429, 142, 150]
        self.assertTrue(self._errors(field))

        session["after_workout"] = [1, None, None, None, None, None]  # nothing recorded is null
        self.assertEqual([], self._errors(field))


if __name__ == "__main__":
    unittest.main()
