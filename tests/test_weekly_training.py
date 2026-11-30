"""weekly_training: sessions and minutes per sport per natural week (issue #575).

What a habit on record -- the days, the weekly time, the sports -- is read against. The
coverage rule is the weekly running rows' own: a week is stated only where a source
covers it, the first uncovered week ends the list, and a zero is a zero only under the
provider's coverage. An activity type no sport maps is counted under its own name.
"""

from __future__ import annotations

import datetime as dt
import unittest

from garmin_coach_loop.context_core import _activity_observations, _weekly_training


AS_OF = dt.date(2026, 8, 13)  # a Thursday
PROVIDER_START = dt.date(2026, 7, 27)  # a Monday: the provider covers three weeks


def _actual(date, sport, minutes):
    return {"date": date, "sport": sport, "duration_minutes": minutes, "distance_km": None}


def _stored(date, sport, minutes, source="athlete_imported"):
    return {"date": date, "sport": sport, "duration_minutes": minutes, "source": source}


def _weekly(actuals=(), stored=(), strength_reports=(), other=None):
    return _weekly_training(
        _activity_observations(list(actuals), list(stored), list(strength_reports)),
        other,
        provider_window_start=PROVIDER_START,
        as_of=AS_OF,
    )


class WeeklyTrainingTests(unittest.TestCase):
    def test_sessions_and_minutes_per_sport_per_natural_week_newest_first(self):
        weekly = _weekly(
            actuals=[
                _actual("2026-08-10", "running", 40),
                _actual("2026-08-12", "running", 50),
                _actual("2026-08-11", "strength", 60),
                _actual("2026-08-04", "cycling", 90),
            ]
        )

        this_week, last_week, before = weekly["weeks"]
        self.assertEqual(("2026-08-10", "2026-08-13"), (this_week["week_start"], this_week["through"]))
        self.assertEqual(
            {"running": {"sessions": 2, "minutes": 90},
             "strength": {"sessions": 1, "minutes": 60}},
            this_week["sports"],
        )
        self.assertEqual({"cycling": {"sessions": 1, "minutes": 90}}, last_week["sports"])
        # Covered by the provider and empty: an observed week with nothing in it.
        self.assertEqual({}, before["sports"])
        self.assertEqual(["provider_actual"], before["sources"])
        self.assertEqual(("2026-07-27", "2026-08-13"), (weekly["window_start"], weekly["window_end"]))

    def test_a_week_only_stored_records_cover_is_listed_as_theirs_and_states_no_zero(self):
        """Unknown is not zero: before the provider's read, only what was stored is known."""
        weekly = _weekly(stored=[_stored("2026-07-22", "running", 30)])

        oldest = weekly["weeks"][-1]
        self.assertEqual("2026-07-20", oldest["week_start"])
        self.assertEqual(["athlete_imported"], oldest["sources"])
        self.assertNotIn("provider_actual", oldest["sources"])
        # The run that was stored is counted; strength is absent, not zero -- the week's
        # sources say nothing covered it.
        self.assertEqual({"running": {"sessions": 1, "minutes": 30}}, oldest["sports"])

    def test_an_uncovered_week_ends_the_list(self):
        weekly = _weekly(stored=[_stored("2026-07-08", "running", 30)])

        # Weeks of 07-20 and 07-13 are covered by nothing, so 07-06 is not reached.
        self.assertEqual(
            ["2026-08-10", "2026-08-03", "2026-07-27"],
            [week["week_start"] for week in weekly["weeks"]],
        )

    def test_no_covered_week_is_null(self):
        weekly = _weekly_training(
            [], None, provider_window_start=dt.date(2026, 8, 12), as_of=AS_OF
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

        this_week = weekly["weeks"][0]
        self.assertEqual({"running": {"sessions": 1, "minutes": 45}}, this_week["sports"])
        self.assertEqual(
            {"Walk": {"sessions": 1, "minutes": None, "sessions_missing_minutes": 1},
             "Workout": {"sessions": 1, "minutes": 105}},
            this_week["unmapped_types"],
        )

    def test_minutes_are_an_honest_partial_sum(self):
        """A strength report states no duration, and is counted without inventing one."""
        weekly = _weekly(
            actuals=[_actual("2026-08-10", "strength", 55)],
            strength_reports=[
                {"date": "2026-08-12", "source": "athlete_reported", "exercise": "squat"}
            ],
        )

        self.assertEqual(
            {"sessions": 2, "minutes": 55, "sessions_missing_minutes": 1},
            weekly["weeks"][0]["sports"]["strength"],
        )

    def test_at_most_eight_weeks(self):
        stored = [
            _stored((AS_OF - dt.timedelta(days=7 * offset)).isoformat(), "running", 30)
            for offset in range(12)
        ]

        self.assertEqual(8, len(_weekly(stored=stored)["weeks"]))


if __name__ == "__main__":
    unittest.main()
