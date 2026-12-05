"""``week_edges``: the days on either side of the athlete's week (issue #602).

The scenario reads in ``coach_session_scenarios.py`` pin what a whole build hands the
coach. These pin the three distinctions the field's meaning rests on, which a fixture
that happens to be fresh and fully planned would never exercise:

- a day nothing was read for is ``recorded: null``, never an empty list (AGENTS.md 3);
- a day no plan reaches is ``prescribed: null``, while a planned rest day is ``[]``;
- only an unplanned day after the week carries ``latest_same_weekday``.
"""

from __future__ import annotations

import datetime as dt
import unittest

from garmin_coach_loop.context_core import _week_edges
from garmin_coach_loop.validation import _validate_week_edges

MONDAY = dt.date(2026, 8, 17)
SUNDAY = dt.date(2026, 8, 23)


def _session(session_id: str, date: str, sport: str, cost: str, body_stress: str) -> dict:
    return {
        "session_id": session_id, "scheduled_date": date, "sport": sport,
        "cost": cost, "body_stress": body_stress,
    }


def _plan(week_start: str, sessions: list[dict]) -> dict:
    return {"cycle": {"start": "2026-08-10"}, "week": {"start": week_start, "sessions": sessions}}


LAST_WEEK = [
    _session("run-long-01", "2026-08-10", "running", "easy", "lower"),
    _session("run-quality-01", "2026-08-15", "running", "hard", "lower"),
    _session("run-easy-02", "2026-08-16", "running", "easy", "lower"),
]
WEEKEND_RUNS = [
    {"date": "2026-08-15", "sport": "running", "duration_minutes": 42, "planned_session_id": "run-quality-01"},
    {"date": "2026-08-16", "sport": "running", "duration_minutes": 42, "planned_session_id": "run-easy-02"},
]


def _edges(*, plan=None, actuals=WEEKEND_RUNS, fresh=True, window_start=dt.date(2026, 7, 6),
           reported=None, as_of=MONDAY) -> dict:
    return _week_edges(
        week_start=MONDAY, week_end=SUNDAY, as_of_date=as_of,
        plan=plan if plan is not None else _plan("2026-08-10", LAST_WEEK),
        cycle_sessions=[], earlier_cycle_sessions=[],
        recent_actuals=actuals, reported_activities=reported,
        activities_fresh=fresh, actuals_window_start=window_start,
    )


class WhatTheEdgeDaysSay(unittest.TestCase):
    def test_the_weekend_before_monday_is_laid_out_with_what_it_held(self):
        before = _edges()["before"]
        self.assertEqual(["2026-08-14", "2026-08-15", "2026-08-16"], [day["date"] for day in before])
        self.assertEqual(["fri", "sat", "sun"], [day["weekday"] for day in before])
        saturday = before[1]
        self.assertEqual(
            [{"session_id": "run-quality-01", "sport": "running", "cost": "hard", "body_stress": "lower"}],
            saturday["prescribed"],
        )
        self.assertEqual("run-quality-01", saturday["recorded"][0]["planned_session_id"])

    def test_a_planned_rest_day_is_an_empty_list_and_a_day_before_the_plan_is_null(self):
        self.assertEqual([], _edges()["before"][0]["prescribed"])
        later_cycle = {"cycle": {"start": "2026-08-17"}, "week": {"start": "2026-08-17", "sessions": []}}
        self.assertIsNone(_edges(plan=later_cycle)["before"][2]["prescribed"])

    def test_a_day_the_read_does_not_cover_is_unknown_not_untrained(self):
        """AGENTS.md 3: a read that failed or does not reach the day is not a rest day."""
        for edges in (_edges(fresh=False), _edges(window_start=dt.date(2026, 8, 16))):
            self.assertIsNone(edges["before"][0]["recorded"])
        self.assertEqual([], _edges()["before"][0]["recorded"])

    def test_a_session_the_athlete_reported_is_recorded_and_says_so(self):
        reported = {"activities": [{"date": "2026-08-14", "sport": "strength", "duration_minutes": 50}]}
        friday = _edges(reported=reported)["before"][0]
        self.assertEqual(
            [{"sport": "strength", "duration_minutes": 50, "athlete_reported": True}], friday["recorded"]
        )

    def test_an_unplanned_day_after_the_week_reads_the_latest_same_weekday(self):
        monday = _edges()["after"][0]
        self.assertEqual("2026-08-24", monday["date"])
        self.assertIsNone(monday["prescribed"])
        self.assertEqual("2026-08-10", monday["latest_same_weekday"]["date"])
        self.assertEqual("run-long-01", monday["latest_same_weekday"]["prescribed"][0]["session_id"])

    def test_a_planned_day_after_the_week_states_its_plan_and_nothing_else(self):
        next_week = [_session("run-long-02", "2026-08-24", "running", "easy", "lower")]
        monday = _edges(plan=_plan("2026-08-24", next_week))["after"][0]
        self.assertEqual("run-long-02", monday["prescribed"][0]["session_id"])
        self.assertNotIn("latest_same_weekday", monday)

    def test_no_planned_same_weekday_in_reach_is_null(self):
        far = {"cycle": {"start": "2026-01-05"}, "week": {"start": "2026-01-05", "sessions": []}}
        self.assertIsNone(_edges(plan=far)["after"][0]["latest_same_weekday"])


class TheEdgesBelongToThisWeek(unittest.TestCase):
    def test_a_well_formed_edge_validates(self):
        errors: list[str] = []
        _validate_week_edges(_edges(), MONDAY, SUNDAY, errors)
        self.assertEqual([], errors)

    def test_an_edge_beside_a_different_week_is_refused(self):
        errors: list[str] = []
        _validate_week_edges(_edges(), MONDAY + dt.timedelta(days=7), SUNDAY + dt.timedelta(days=7), errors)
        self.assertTrue(any("adjacent" in error for error in errors), errors)

    def test_a_planned_day_cannot_also_carry_a_same_weekday_record(self):
        edges = _edges()
        edges["after"][0]["prescribed"] = []
        errors: list[str] = []
        _validate_week_edges(edges, MONDAY, SUNDAY, errors)
        self.assertTrue(any("unplanned" in error for error in errors), errors)


if __name__ == "__main__":
    unittest.main()
