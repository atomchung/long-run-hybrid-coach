"""weekly_training: sessions and minutes per sport per natural week (issue #575).

What a habit on record -- the days, the weekly time, the sports -- is read against. The
weeks are the weekly running rows' own (`_covered_weeks`): a week is stated only where a
source covers it, the first uncovered week ends the list, and a sport with no row in a
provider-covered week had no session of it recorded. An activity type no sport maps is
counted under its own name, and is unknown, not none, when the source cannot report it.
"""

from __future__ import annotations

import datetime as dt
import unittest

from garmin_coach_loop.context_core import (
    WEEKLY_TRAINING_ROW_FIELDS,
    _activity_observations,
    _weekly_running_volume,
    _weekly_training,
)


AS_OF = dt.date(2026, 8, 13)  # a Thursday
PROVIDER_START = dt.date(2026, 7, 27)  # a Monday: the provider covers three weeks


def _actual(date, sport, minutes, distance_km=None):
    return {"date": date, "sport": sport, "duration_minutes": minutes, "distance_km": distance_km}


def _stored(date, sport, minutes, source="athlete_imported"):
    return {"date": date, "sport": sport, "duration_minutes": minutes, "source": source}


def _observations(actuals=(), stored=(), strength_reports=()):
    return _activity_observations(list(actuals), list(stored), list(strength_reports))


def _weekly(actuals=(), stored=(), strength_reports=(), other=(), start=PROVIDER_START):
    return _weekly_training(
        _observations(actuals, stored, strength_reports),
        None if other is None else list(other),
        provider_window_start=start,
        as_of=AS_OF,
    )


def _rows(weekly, key="rows"):
    return [dict(zip(WEEKLY_TRAINING_ROW_FIELDS, row)) for row in weekly[key]]


class WeeklyTrainingTests(unittest.TestCase):
    def test_one_row_per_sport_per_week_newest_first_with_columns_named_once(self):
        weekly = _weekly(
            actuals=[
                _actual("2026-08-10", "running", 40),
                _actual("2026-08-12", "running", 50),
                _actual("2026-08-11", "strength", 60),
                _actual("2026-08-04", "cycling", 90),
            ]
        )

        self.assertEqual(list(WEEKLY_TRAINING_ROW_FIELDS), weekly["row_fields"])
        self.assertEqual(
            [
                ["2026-08-10", "running", 2, 90, 0],
                ["2026-08-10", "strength", 1, 60, 0],
                ["2026-08-03", "cycling", 1, 90, 0],
            ],
            weekly["rows"],
        )
        # Three covered weeks; the oldest holds no session of any sport.
        self.assertEqual(("2026-07-27", "2026-08-13"), (weekly["window_start"], weekly["window_end"]))
        self.assertEqual("2026-07-27", weekly["provider_weeks_from"])

    def test_the_weeks_are_exactly_the_running_rows_weeks(self):
        """One coverage rule: the same evidence gives the same weeks to both fields."""
        cases = (
            dict(actuals=[_actual("2026-08-11", "running", 45, 8.0)]),
            dict(stored=[_stored("2026-07-22", "running", 30)]),
            dict(stored=[_stored("2026-07-08", "running", 30)]),
            dict(actuals=[_actual("2026-07-30", "running", 40, 7.0)], start=dt.date(2026, 7, 29)),
        )
        for case in cases:
            with self.subTest(case=case):
                start = case.get("start", PROVIDER_START)
                observations = _observations(case.get("actuals", ()), case.get("stored", ()))
                running, _ = _weekly_running_volume(
                    observations, provider_window_start=start, as_of=AS_OF
                )
                weekly = _weekly_training(
                    observations, [], provider_window_start=start, as_of=AS_OF
                )
                self.assertEqual(
                    running[-1]["week_start"] if running else None,
                    weekly["window_start"] if weekly else None,
                )

    def test_a_week_only_stored_records_cover_states_what_they_hold(self):
        """Unknown is not zero: before the provider's read, only what was stored is known."""
        weekly = _weekly(stored=[_stored("2026-07-22", "running", 30)])

        self.assertEqual("2026-07-20", weekly["window_start"])
        # The record-only week is older than the first provider week.
        self.assertLess(weekly["window_start"], weekly["provider_weeks_from"])
        self.assertEqual(
            [{"week_start": "2026-07-20", "sport": "running", "sessions": 1, "minutes": 30,
              "sessions_missing_minutes": 0}],
            [row for row in _rows(weekly) if row["week_start"] == "2026-07-20"],
        )

    def test_a_week_the_provider_window_starts_inside_is_not_a_provider_week(self):
        start = dt.date(2026, 7, 29)  # a Wednesday
        weekly = _weekly(actuals=[_actual("2026-08-11", "running", 45)], start=start)

        self.assertEqual("2026-08-03", weekly["provider_weeks_from"])
        self.assertEqual("2026-08-03", weekly["window_start"])

    def test_an_uncovered_week_ends_the_list(self):
        weekly = _weekly(stored=[_stored("2026-07-08", "running", 30)])

        # Weeks of 07-20 and 07-13 are covered by nothing, so 07-06 is not reached.
        self.assertEqual("2026-07-27", weekly["window_start"])
        self.assertNotIn("2026-07-06", {row["week_start"] for row in _rows(weekly)})

    def test_no_covered_week_is_null(self):
        weekly = _weekly_training(
            [], [], provider_window_start=dt.date(2026, 8, 12), as_of=AS_OF
        )

        self.assertIsNone(weekly)

    def test_an_unmapped_activity_type_is_counted_under_its_own_name(self):
        weekly = _weekly(
            actuals=[_actual("2026-08-11", "running", 45)],
            other=[
                {"date": "2026-08-11", "provider_type": "Workout", "name": "cardio",
                 "duration_minutes": 105, "average_hr": 133},
                {"date": "2026-08-12", "provider_type": "Walk", "name": None,
                 "duration_minutes": None, "average_hr": None},
            ],
        )

        self.assertEqual([["2026-08-10", "running", 1, 45, 0]], weekly["rows"])
        self.assertEqual(
            [["2026-08-10", "Walk", 1, None, 1], ["2026-08-10", "Workout", 1, 105, 0]],
            weekly["unmapped_rows"],
        )

    def test_unmapped_types_a_source_cannot_report_are_unknown_not_none(self):
        self.assertIsNone(_weekly(actuals=[_actual("2026-08-11", "running", 45)], other=None)["unmapped_rows"])
        self.assertEqual([], _weekly(actuals=[_actual("2026-08-11", "running", 45)], other=[])["unmapped_rows"])

    def test_minutes_are_an_honest_partial_sum(self):
        """A strength report states no duration, and is counted without inventing one."""
        weekly = _weekly(
            actuals=[_actual("2026-08-10", "strength", 55)],
            strength_reports=[
                {"date": "2026-08-12", "source": "athlete_reported", "exercise": "squat"}
            ],
        )

        self.assertEqual([["2026-08-10", "strength", 2, 55, 1]], weekly["rows"])

    def test_at_most_eight_weeks(self):
        stored = [
            _stored((AS_OF - dt.timedelta(days=7 * offset)).isoformat(), "running", 30)
            for offset in range(12)
        ]

        weeks = {row[0] for row in _weekly(stored=stored)["rows"]}
        self.assertEqual(8, len(weeks))


if __name__ == "__main__":
    unittest.main()
