from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from garmin_coach_loop import athlete_evidence, context_core, source_personal_os
from garmin_coach_loop.athlete_evidence import load_evidence
from garmin_coach_loop.prescription import render_prescription
from garmin_coach_loop.cli import main
from garmin_coach_loop.context_builder import (
    ALL_DAYS,
    DEFAULT_SESSION_MINUTES,
    DEFAULT_SOURCE,
    DEFAULT_TIMEZONE,
    VALID_SOURCES,
    ContextBuildError,
    ContextRequest,
    build_context,
)
from garmin_coach_loop.source_personal_os import PERSONAL_OS_SOURCE_NOTE
from garmin_coach_loop.store import cycle_sessions as store_cycle_sessions, init_store, status_store
from garmin_coach_loop.validation import validate_coach_context


# Fields that belong to ContextRequest (the athlete-input side of a build), as opposed to
# build_context's own orchestration kwargs (state_dir/source/db_path/now). Keeping this
# list next to _build below makes the split between the two explicit and easy to audit.
REQUEST_FIELDS = (
    "as_of_raw",
    "timezone_name",
    "available_days",
    "session_minutes",
    "unfit_today",
    "leg_fatigue",
    "soreness",
    "schedule_changed",
    "equipment_changed",
    "extra_unknowns",
)


ROOT = Path(__file__).resolve().parents[1]

# A fixed "wall clock" and "as of" moment shared by most tests, so freshness (measured
# against real now) and coverage/trend windows (measured against as_of) are both fully
# deterministic regardless of when the suite actually runs.
NOW = dt.datetime(2026, 1, 8, 12, 0, 0, tzinfo=dt.timezone.utc)
AS_OF_RAW = "2026-01-08T20:00:00+08:00"

ATHLETE_BASELINE_FIXTURE: dict[str, Any] = {
    "threshold_pace_sec_per_km": 370,
    "max_hr": 188,
    "easy_hr_ceiling": 150,
    "longest_recent_run_km": 12.0,
    "weekly_volume_km_4wk_avg": 32.0,
    "max_session_minutes": 75,
    "strength_loads": [
        {"exercise": "back squat", "load_kg": 70.0, "assist_kg": None, "scheme": "4x6"},
        {"exercise": "pull-up", "load_kg": None, "assist_kg": 15.0, "scheme": "3x8"},
    ],
}

PLAN_FIXTURE: dict[str, Any] = {
    "schema_version": "1.0",
    "plan_id": "test-plan-001",
    "version": 1,
    "status": "active",
    "goal": {
        "outcome": "improve repeatable 5K performance while maintaining lower-body strength",
        "measurement_protocol": "Repeat the same controlled 5K route in comparable conditions at Day 0 and Day 28",
    },
    "cycle": {
        "start": "2026-01-05",
        "end": "2026-02-01",
        "primary_adaptation": "threshold",
        "maintenance_adaptation": "strength",
        "planned_evidence": ["Complete one controlled threshold anchor per planned week"],
        "adjust_conditions": ["Two consecutive weeks miss the primary stimulus"],
        "stop_conditions": ["Pain, illness, chest pain, dizziness, or unusual symptoms require a human decision"],
        "outlook": [
            {
                "week_start": "2026-01-12",
                "intent": "Week of 2026-01-12: one quality exposure more than the week before.",
                "key_sessions": ["One quality run", "One long easy run", "Two strength sessions"],
                "relation_to_primary": "Builds the primary adaptation.",
            },
            {
                "week_start": "2026-01-19",
                "intent": "Week of 2026-01-19: the same shape, volume unchanged.",
                "key_sessions": ["One quality run", "One long easy run", "Two strength sessions"],
                "relation_to_primary": "Holds the primary adaptation.",
            },
            {
                "week_start": "2026-01-26",
                "intent": "Week of 2026-01-26: reduced volume and the cycle's own measurement.",
                "key_sessions": ["One quality run", "One long easy run", "Two strength sessions"],
                "relation_to_primary": "Measures the primary adaptation.",
            },
        ],
    },
    "week": {
        "start": "2026-01-05",
        "intent": "Protect Thursday quality while maintaining two strength exposures",
        "sessions": [
            {
                "session_id": "strength-full-01",
                "sport": "strength",
                "scheduled_date": "2026-01-05",
                "time_window": "evening",
                "purpose": "Maintain full-body strength without lower-body failure",
                "adaptation": "strength",
                "body_stress": "full",
                "cost": "moderate",
                "priority": "anchor",
                "planned_minutes": 55,
                "hard": False,
                "fallback": {"action": "reduce", "description": "Reduce lower-body accessory volume"},
                "execution": {"publish_supported": False, "external_id": None, "delivery_state": "not_published"},
                "match_status": "completed",
            },
            {
                "session_id": "run-easy-01",
                "sport": "running",
                "scheduled_date": "2026-01-06",
                "time_window": "morning",
                "purpose": "Support aerobic base at conversational effort",
                "adaptation": "aerobic_base",
                "body_stress": "lower",
                "cost": "easy",
                "priority": "flexible",
                "planned_minutes": 35,
                "hard": False,
                "fallback": {"action": "reduce", "description": "Shorten while retaining easy effort"},
                "execution": {"publish_supported": False, "external_id": None, "delivery_state": "not_published"},
                "match_status": "completed",
            },
            {
                "session_id": "mobility-01",
                "sport": "mobility",
                "scheduled_date": "2026-01-07",
                "time_window": None,
                "purpose": "Preserve recovery before the quality anchor",
                "adaptation": "recovery",
                "body_stress": "full",
                "cost": "easy",
                "priority": "optional",
                "planned_minutes": 20,
                "hard": False,
                "fallback": {"action": "rest", "description": "Rest if mobility is not useful"},
                "execution": {"publish_supported": False, "external_id": None, "delivery_state": "not_published"},
                "match_status": "completed",
            },
            {
                "session_id": "run-quality-01",
                "sport": "running",
                "scheduled_date": "2026-01-08",
                "time_window": "morning",
                "purpose": "Accumulate controlled threshold work",
                "adaptation": "threshold",
                "body_stress": "lower",
                "cost": "hard",
                "priority": "anchor",
                "planned_minutes": 50,
                "hard": True,
                "fallback": {"action": "replace", "description": "Replace with 30 minutes easy"},
                "execution": {"publish_supported": False, "external_id": None, "delivery_state": "not_published"},
                "match_status": "planned",
            },
            {
                "session_id": "strength-upper-01",
                "sport": "strength",
                "scheduled_date": "2026-01-09",
                "time_window": "evening",
                "purpose": "Maintain upper-body strength with low-volume lower accessory work",
                "adaptation": "strength",
                "body_stress": "upper",
                "cost": "moderate",
                "priority": "anchor",
                "planned_minutes": 50,
                "hard": False,
                "fallback": {"action": "reduce", "description": "Remove lower-body accessory work"},
                "execution": {"publish_supported": False, "external_id": None, "delivery_state": "not_published"},
                "match_status": "planned",
            },
            {
                "session_id": "rest-01",
                "sport": "rest",
                "scheduled_date": "2026-01-10",
                "time_window": None,
                "purpose": "Protect recovery before the long aerobic run",
                "adaptation": "recovery",
                "body_stress": "systemic",
                "cost": "easy",
                "priority": "anchor",
                "planned_minutes": 0,
                "hard": False,
                "fallback": {"action": "rest", "description": "Keep the day as rest"},
                "execution": {"publish_supported": False, "external_id": None, "delivery_state": "not_published"},
                "match_status": "planned",
            },
            {
                "session_id": "run-long-01",
                "sport": "running",
                "scheduled_date": "2026-01-11",
                "time_window": "morning",
                "purpose": "Build aerobic endurance at easy effort",
                "adaptation": "aerobic_base",
                "body_stress": "lower",
                "cost": "moderate",
                "priority": "anchor",
                "planned_minutes": 55,
                "hard": False,
                "fallback": {"action": "reduce", "description": "Shorten to 40 minutes at easy effort"},
                "execution": {"publish_supported": False, "external_id": None, "delivery_state": "not_published"},
                "match_status": "planned",
            },
        ],
    },
    "athlete_baseline": ATHLETE_BASELINE_FIXTURE,
}


def _default_plan(sport: str) -> dict[str, Any]:
    """The execution model each fixture sport is planned under (archived issue #93).

    Applied to the fixture below rather than written into every session literal: these
    tests are about context building, not about what any one session prescribes. An
    `open` target and a bodyweight movement are the shapes that need no measured anchor,
    so the fixture stays valid whatever baseline a test hands it.
    """
    if sport == "running":
        return {
            "kind": "time_axis",
            "name": "Fixture run",
            "steps": [{
                "kind": "work", "name": "Run",
                "duration": {"kind": "time", "seconds": 1800},
                "target": {"kind": "open"},
            }],
        }
    if sport == "strength":
        return {
            "kind": "movement_list",
            "movements": [{
                "exercise": "back squat", "display_name": "深蹲", "sets": 4, "reps": 6, "load_kg": None,
                "assist_kg": None, "load_basis": "bodyweight",
            }],
        }
    return {"kind": "unstructured"}


for _session in PLAN_FIXTURE["week"]["sessions"]:
    _session["plan"] = _default_plan(_session["sport"])
    _session["prescription"] = render_prescription(_session["plan"])


def _make_plan() -> dict[str, Any]:
    return copy.deepcopy(PLAN_FIXTURE)


def _create_health_db(
    path: Path,
    *,
    workouts: list[dict[str, Any]] = (),
    recovery: list[dict[str, Any]] = (),
    resting_hr: list[dict[str, Any]] = (),
    strength_log: list[dict[str, Any]] = (),
    recovery_daily_garmin: list[dict[str, Any]] = (),
    daily_metrics_garmin: list[dict[str, Any]] = (),
) -> None:
    """Create a synthetic health.db fixture with the same shape as the real schema.

    strength_log is always created (matching the real health.db, where it lives
    alongside the other tables in one file) even when no rows are given -- a test
    that resolves --health-db from the same shared env var as --db (see
    source_personal_os.HEALTH_DB_ENV_VARS) must find a real, empty table rather than
    a missing one. recovery_daily and daily_metrics likewise always carry the full
    real-schema columns (see source_personal_os.fetch_recovery_signals), whether or
    not any row is given.

    recovery_daily_garmin/daily_metrics_garmin insert source='garmin' rows carrying
    the recovery_signals columns (archived issue #37 slice 2) -- kept separate from
    recovery/resting_hr above, which insert source='fixture' rows read by the
    unrelated fetch_domain trend calculation. Different source values on the same
    (date, source) primary key mean a date can appear in both without collision.
    """
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "CREATE TABLE workouts ("
            "id TEXT PRIMARY KEY, source TEXT NOT NULL, start_time TEXT NOT NULL, "
            "activity_type TEXT, duration_sec REAL, avg_speed_mps REAL, ingested_at TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE recovery_daily ("
            "date TEXT NOT NULL, source TEXT NOT NULL, hrv_last_night_ms REAL, hrv_7d_avg_ms REAL, "
            "hrv_status TEXT, hrv_baseline_json TEXT, sleep_respiration_bpm REAL, sleep_spo2_pct REAL, "
            "readiness_score REAL, readiness_level TEXT, readiness_factors_json TEXT, "
            "acute_load REAL, recovery_time_sec REAL, "
            "vo2_max REAL, vo2_observed_date TEXT, training_status TEXT, "
            "ingested_at TEXT NOT NULL, PRIMARY KEY (date, source))"
        )
        connection.execute(
            "CREATE TABLE daily_metrics ("
            "date TEXT NOT NULL, source TEXT NOT NULL, metric TEXT NOT NULL, value REAL, unit TEXT, "
            "ingested_at TEXT NOT NULL, PRIMARY KEY (date, source, metric))"
        )
        connection.execute(
            "CREATE TABLE strength_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, category TEXT NOT NULL, "
            "exercise TEXT NOT NULL, set_number INTEGER NOT NULL, weight_kg REAL, assist_kg REAL, "
            "reps INTEGER, rpe REAL, slow_negative INTEGER, notes TEXT, created_at TEXT NOT NULL)"
        )
        for row in workouts:
            connection.execute(
                "INSERT INTO workouts (id, source, start_time, activity_type, duration_sec, "
                "avg_speed_mps, ingested_at) VALUES (?, 'fixture', ?, ?, ?, ?, ?)",
                (
                    row["id"],
                    row["start_time"],
                    row.get("activity_type"),
                    row.get("duration_sec"),
                    row.get("avg_speed_mps"),
                    row["ingested_at"],
                ),
            )
        for row in recovery:
            baseline = row.get("hrv_baseline")
            sleep_percent = row.get("sleep_percent")
            connection.execute(
                "INSERT INTO recovery_daily (date, source, hrv_last_night_ms, hrv_7d_avg_ms, "
                "hrv_baseline_json, readiness_factors_json, ingested_at) VALUES (?, 'fixture', ?, ?, ?, ?, ?)",
                (
                    row["date"],
                    row.get("hrv_last_night_ms"),
                    row.get("hrv_7d_avg_ms"),
                    json.dumps(baseline) if baseline is not None else None,
                    json.dumps({"sleep_score": {"percent": sleep_percent}}) if sleep_percent is not None else None,
                    row["ingested_at"],
                ),
            )
        for row in resting_hr:
            connection.execute(
                "INSERT INTO daily_metrics (date, source, metric, value, unit, ingested_at) "
                "VALUES (?, 'fixture', 'resting_hr', ?, 'bpm', ?)",
                (row["date"], row["value"], row["ingested_at"]),
            )
        for row in strength_log:
            connection.execute(
                "INSERT INTO strength_log (date, category, exercise, set_number, weight_kg, "
                "assist_kg, reps, rpe, slow_negative, notes, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["date"],
                    row["category"],
                    row["exercise"],
                    row["set_number"],
                    row.get("weight_kg"),
                    row.get("assist_kg"),
                    row.get("reps"),
                    row.get("rpe"),
                    row.get("slow_negative"),
                    row.get("notes"),
                    row.get("created_at", "2026-01-01T00:00:00"),
                ),
            )
        for row in recovery_daily_garmin:
            connection.execute(
                "INSERT INTO recovery_daily (date, source, readiness_score, readiness_level, "
                "hrv_status, hrv_7d_avg_ms, acute_load, recovery_time_sec, ingested_at) "
                "VALUES (?, 'garmin', ?, ?, ?, ?, ?, ?, ?)",
                (
                    row["date"],
                    row.get("readiness_score"),
                    row.get("readiness_level"),
                    row.get("hrv_status"),
                    row.get("hrv_7d_avg_ms"),
                    row.get("acute_load"),
                    row.get("recovery_time_sec"),
                    row.get("ingested_at", "2026-01-01T00:00:00"),
                ),
            )
        for row in daily_metrics_garmin:
            connection.execute(
                "INSERT INTO daily_metrics (date, source, metric, value, unit, ingested_at) "
                "VALUES (?, 'garmin', ?, ?, ?, ?)",
                (
                    row["date"],
                    row["metric"],
                    row.get("value"),
                    row.get("unit"),
                    row.get("ingested_at", "2026-01-01T00:00:00"),
                ),
            )
        connection.commit()
    finally:
        connection.close()


def _build(**overrides: Any) -> dict[str, Any]:
    """Call build_context with sensible defaults, overridable per test.

    Defaults ``source`` to "personal-os" explicitly (never relying on DEFAULT_SOURCE):
    this file exercises the personal-os path only, and the repo-root .env in this
    worktree carries real intervals.icu credentials, so falling through to
    DEFAULT_SOURCE ("intervals") would make these tests attempt a real network call
    instead of staying deterministic and offline.
    """
    request_kwargs: dict[str, Any] = {
        "as_of_raw": AS_OF_RAW,
        "timezone_name": DEFAULT_TIMEZONE,
        "available_days": list(ALL_DAYS),
        "session_minutes": DEFAULT_SESSION_MINUTES,
        "unfit_today": False,
        "leg_fatigue": "unknown",
        "soreness": "unknown",
        "schedule_changed": None,
        "equipment_changed": None,
        "extra_unknowns": [],
    }
    build_kwargs: dict[str, Any] = {"now": NOW, "source": "personal-os"}
    for key, value in overrides.items():
        if key in REQUEST_FIELDS:
            request_kwargs[key] = value
        else:
            build_kwargs[key] = value
    return build_context(ContextRequest(**request_kwargs), **build_kwargs)


class ContextBuilderTests(unittest.TestCase):
    def test_happy_path_passes_validation_and_links_goal_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            _create_health_db(
                db_path,
                workouts=[
                    {
                        "id": "fx-strength-01",
                        "start_time": "2026-01-08T06:00:00",
                        "activity_type": "strength_training",
                        "duration_sec": 3300,
                        "avg_speed_mps": None,
                        "ingested_at": (NOW - dt.timedelta(hours=1)).isoformat(),
                    }
                ],
            )

            report = _build(db_path=db_path, state_dir=state_dir, extra_unknowns=["fixture-manual-note"])

            self.assertEqual("passed", report["status"])
            self.assertEqual([], report["validation"]["errors"])
            context = report["context"]

            self.assertEqual(
                {
                    "plan_id": "test-plan-001",
                    "plan_version": 1,
                    "primary_goal": "threshold — improve repeatable 5K performance while maintaining lower-body strength",
                    "maintenance_goal": "strength",
                    "measurement_protocol": (
                        "Repeat the same controlled 5K route in comparable conditions at "
                        "Day 0 and Day 28"
                    ),
                    # This fixture's cycle declares its protocol in prose only, which is
                    # the state every cycle written before #13 is in. Null says so.
                    "measurement": None,
                    "serves": None,
                },
                context["goal_context"],
            )
            self.assertEqual(ATHLETE_BASELINE_FIXTURE, context["athlete_baseline"])
            self.assertEqual("passed", context["sources"][0]["doctor_status"])
            self.assertEqual("passed", context["sources"][1]["doctor_status"])
            self.assertEqual(7, len(context["current_calendar"]))
            self.assertEqual(1, len(context["recent_actuals"]))
            actual = context["recent_actuals"][0]
            self.assertEqual("strength", actual["sport"])
            self.assertEqual("strength", actual["adaptation"])
            # Same stance as the intervals source (issue #256): this row states the sport
            # and the duration it was read from, and says nothing about region or cost.
            self.assertIsNone(actual["body_stress"])
            self.assertIsNone(actual["cost"])
            self.assertEqual(55, actual["duration_minutes"])
            self.assertEqual("unmatched", actual["match_confidence"])
            self.assertIsNone(actual["planned_session_id"])
            # health.db has no elevation or subjective-feel columns -- never
            # fabricated. On a strength row elevation is structurally inapplicable,
            # so the key is omitted outright (issue #240 §3); feel applies to every
            # sport and stays an honest null.
            self.assertNotIn("elevation_gain_m", actual)
            self.assertIsNone(actual["subjective_feel"])
            self.assertIn("sleep_data_unavailable", context["unknowns"])
            self.assertIn("resting_hr_unavailable", context["unknowns"])
            # Nothing said today limits it, and that is not an unknown to confirm.
            self.assertIs(False, context["constraints"]["unfit_today"])
            self.assertNotIn("red_flags_not_confirmed", context["unknowns"])
            self.assertIn("fixture-manual-note", context["unknowns"])
            # This source is an owner-only patch, not the product path -- every build
            # from it says so explicitly.
            self.assertIn(PERSONAL_OS_SOURCE_NOTE, context["unknowns"])

    def test_health_db_configures_both_optional_evidence_groups_together(self):
        """The product path: --health-db (one flag, resolved once) feeds both
        standalone groups at once. Neither fetcher's wiring in build_context
        accidentally drops or shadows the other."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            _create_health_db(
                db_path,
                strength_log=[
                    {"date": "2026-01-08", "category": "chest", "exercise": "bench_press",
                     "set_number": 1, "weight_kg": 60.0, "reps": 5, "created_at": "2026-01-08T19:00:00"},
                ],
                recovery_daily_garmin=[
                    {"date": "2026-01-08", "readiness_score": 56.0, "readiness_level": "MODERATE",
                     "hrv_status": "NONE", "acute_load": 409.0, "recovery_time_sec": 682.0},
                ],
                daily_metrics_garmin=[
                    {"date": "2026-01-08", "metric": "body_battery_low", "value": 55.0},
                ],
            )

            report = _build(db_path=db_path, health_db=db_path, state_dir=state_dir)

            self.assertEqual("passed", report["status"], report)
            self.assertEqual([], report["validation"]["errors"])
            context = report["context"]
            self.assertEqual(1, len(context["strength_execution"]["sessions"]))
            self.assertEqual(1, len(context["recovery_signals"]["days"]))
            self.assertEqual(56.0, context["recovery_signals"]["days"][0]["readiness_score"])
            self.assertEqual(55.0, context["recovery_signals"]["days"][0]["body_battery_low"])

    def test_coverage_status_derivation_matches_observed_expected(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"

            window_dates = [f"2026-01-0{day}" for day in range(2, 9)]  # 2026-01-02 .. 2026-01-08
            fresh_ingested = (NOW - dt.timedelta(hours=1)).isoformat()
            recovery_rows = []
            for index, date_text in enumerate(window_dates):
                recovery_rows.append(
                    {
                        "date": date_text,
                        "sleep_percent": 65.0,
                        # Only the last 3 days (index 4, 5, 6 -> Jan6, Jan7, Jan8) get an hrv reading.
                        "hrv_last_night_ms": 45.0 if index >= 4 else None,
                        "ingested_at": fresh_ingested,
                    }
                )
            _create_health_db(
                db_path,
                recovery=recovery_rows,
                resting_hr=[
                    {"date": "2026-01-07", "value": 55.0, "ingested_at": fresh_ingested},
                    {"date": "2026-01-08", "value": 56.0, "ingested_at": fresh_ingested},
                ],
            )

            report = _build(db_path=db_path, state_dir=state_dir)
            self.assertEqual("passed", report["status"])
            self.assertEqual([], report["validation"]["errors"])
            coverage = report["context"]["coverage"]

            # last_observed is the newest date each signal's own day-set counts as
            # observed -- 2026-01-08 (the window's last day) for all three here, since
            # every field that has any row in the window has one on that day.
            self.assertEqual(
                {"observed_days": 7, "expected_days": 7, "status": "complete", "last_observed": "2026-01-08"},
                coverage["sleep"],
            )
            self.assertEqual(
                {"observed_days": 3, "expected_days": 7, "status": "partial", "last_observed": "2026-01-08"},
                coverage["hrv"],
            )
            self.assertEqual(
                {"observed_days": 2, "expected_days": 7, "status": "partial", "last_observed": "2026-01-08"},
                coverage["resting_hr"],
            )

    def test_stale_ingested_at_yields_stale_freshness_and_still_validates(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            stale_ingested = (NOW - dt.timedelta(days=3)).isoformat()  # between 36h and 7d old
            _create_health_db(
                db_path,
                workouts=[
                    {
                        "id": "fx-stale-01",
                        "start_time": "2026-01-06T07:00:00",
                        "activity_type": "running",
                        "duration_sec": 1800,
                        "avg_speed_mps": 2.5,
                        "ingested_at": stale_ingested,
                    }
                ],
                # The row must carry a real signal value: freshness only counts observed
                # rows, and this test is about ingested_at age, not signal absence.
                recovery=[{"date": "2026-01-06", "sleep_percent": 75.0, "ingested_at": stale_ingested}],
            )

            report = _build(db_path=db_path, state_dir=state_dir)

            self.assertEqual("passed", report["status"])
            self.assertEqual([], report["validation"]["errors"])
            self.assertEqual("stale", report["context"]["freshness"]["activities"])
            self.assertEqual("stale", report["context"]["freshness"]["recovery"])

    def test_recovery_rows_with_no_signal_values_read_as_failed_not_fresh(self):
        # A recovery_daily row with every signal null is a sync artifact. Before this
        # rule, a freshly-synced but value-empty row made recovery "fresh" -- the same
        # dishonesty the intervals source's signal-value grading rejects, surfaced on
        # this source by that PR's review.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            fresh_ingested = (NOW - dt.timedelta(hours=2)).isoformat()
            _create_health_db(
                db_path,
                workouts=[
                    {
                        "id": "fx-nullrow-01",
                        "start_time": "2026-01-08T07:00:00",
                        "activity_type": "running",
                        "duration_sec": 1800,
                        "avg_speed_mps": 2.5,
                        "ingested_at": fresh_ingested,
                    }
                ],
                recovery=[
                    {"date": "2026-01-07", "sleep_percent": None, "ingested_at": fresh_ingested},
                    {"date": "2026-01-08", "sleep_percent": None, "ingested_at": fresh_ingested},
                ],
            )

            report = _build(db_path=db_path, state_dir=state_dir)

            self.assertEqual("passed", report["status"])
            self.assertEqual("fresh", report["context"]["freshness"]["activities"])
            self.assertEqual("failed", report["context"]["freshness"]["recovery"])

    def test_missing_db_file_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            missing_db = tmp_path / "does-not-exist.db"

            with self.assertRaisesRegex(ContextBuildError, "not found"):
                _build(db_path=missing_db, state_dir=state_dir)

    def test_unfit_today_comes_from_the_request_or_a_note_said_today(self):
        """The one rule a note carries, read by date, and nothing else limits the day."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            _create_health_db(db_path, workouts=[], recovery=[], resting_hr=[])

            def unfit_today() -> bool:
                report = _build(db_path=db_path, state_dir=state_dir)
                self.assertEqual("passed", report["status"], report["validation"])
                return report["context"]["constraints"]["unfit_today"]

            self.assertIs(False, unfit_today())
            stated = _build(db_path=db_path, state_dir=state_dir, unfit_today=True)
            self.assertIs(True, stated["context"]["constraints"]["unfit_today"])

            # Yesterday's note limited yesterday; today it is context.
            athlete_evidence.record_athlete_note(
                state_dir, statement="膝蓋外側很痛", unfit_today=True,
                now=NOW - dt.timedelta(days=1),
            )
            # A note without unfit_today never limits a day, today's included.
            athlete_evidence.record_athlete_note(state_dir, statement="很累", now=NOW)
            self.assertIs(False, unfit_today())

            athlete_evidence.record_athlete_note(
                state_dir, statement="今天胸口有點悶", unfit_today=True, now=NOW
            )
            self.assertIs(True, unfit_today())

    def test_plan_predating_athlete_baseline_field_still_builds_with_null_baseline(self):
        """athlete_baseline is optional on a stored PlanState (validation.py's _keys
        ``optional=`` param) so an append-only history commit made before the field
        existed stays valid -- this is the real end-to-end path for that case, through
        the actual store rather than a direct assemble_context call."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            plan_without_baseline = _make_plan()
            del plan_without_baseline["athlete_baseline"]
            init_store(state_dir, plan_without_baseline)
            db_path = tmp_path / "health.db"
            _create_health_db(db_path, workouts=[], recovery=[], resting_hr=[])

            report = _build(db_path=db_path, state_dir=state_dir)

            self.assertEqual("passed", report["status"], report)
            self.assertEqual(context_core.ATHLETE_BASELINE_UNKNOWN, report["context"]["athlete_baseline"])
            self.assertIn("athlete_baseline_unavailable", report["context"]["unknowns"])

    def test_build_context_help_flag_exits_zero(self):
        with self.assertRaises(SystemExit) as cm:
            main(["build-context", "--help"])
        self.assertEqual(0, cm.exception.code)

    def test_cli_build_context_round_trip_writes_out_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            _create_health_db(
                db_path,
                workouts=[
                    {
                        "id": "fx-cli-strength-01",
                        "start_time": "2026-01-08T18:00:00",
                        "activity_type": "strength_training",
                        "duration_sec": 3000,
                        "avg_speed_mps": None,
                        "ingested_at": (NOW - dt.timedelta(hours=1)).isoformat(),
                    }
                ],
            )
            out_path = tmp_path / "context.json"

            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "garmin_coach_loop.cli",
                    "build-context",
                    "--state-dir",
                    str(state_dir),
                    "--db",
                    str(db_path),
                    "--as-of",
                    AS_OF_RAW,
                    "--source",
                    "personal-os",
                    "--unfit-today",
                    "--out",
                    str(out_path),
                ],
                cwd=ROOT,
                check=False,
                capture_output=True,
                text=True,
            )

            self.assertEqual(0, result.returncode, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual("passed", payload["status"])
            self.assertTrue(out_path.exists())
            written = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["context"], written)
            self.assertEqual("test-plan-001", written["goal_context"]["plan_id"])
            self.assertIs(True, written["constraints"]["unfit_today"])


class SourceSelectionPolicyTests(unittest.TestCase):
    """--source has exactly two values, "intervals" is the default, and degrading to
    "personal-os" is always an explicit, non-default choice with no guessed path."""

    def test_valid_sources_has_no_auto(self):
        self.assertEqual(("intervals", "personal-os"), VALID_SOURCES)
        self.assertEqual("intervals", DEFAULT_SOURCE)

    def test_unknown_source_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            init_store(state_dir, _make_plan())
            with self.assertRaisesRegex(ContextBuildError, "unknown --source"):
                _build(state_dir=state_dir, source="auto")

    def test_personal_os_source_without_db_or_env_var_is_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            init_store(state_dir, _make_plan())
            with mock.patch.dict(os.environ, {}, clear=False):
                for name in source_personal_os.HEALTH_DB_ENV_VARS:
                    os.environ.pop(name, None)
                with self.assertRaisesRegex(ContextBuildError, "personal-os source unavailable"):
                    # No db_path override -> db_path stays None; source="personal-os" is
                    # _build's own test default.
                    _build(state_dir=state_dir)

    def test_health_db_path_resolution_order(self):
        """--db wins, then the repo-specific var, then personal_os's own HEALTH_DB_PATH."""
        resolve = source_personal_os.resolve_health_db_path
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in source_personal_os.HEALTH_DB_ENV_VARS:
                os.environ.pop(name, None)
            self.assertIsNone(resolve(None))

            # The standard name any consumer of the database can set.
            os.environ["HEALTH_DB_PATH"] = "/tmp/standard.db"
            self.assertEqual(resolve(None), Path("/tmp/standard.db"))

            # A machine pointing this tool somewhere else on purpose.
            os.environ["GARMIN_COACH_LOOP_HEALTH_DB"] = "/tmp/override.db"
            self.assertEqual(resolve(None), Path("/tmp/override.db"))

            self.assertEqual(resolve(Path("/tmp/flag.db")), Path("/tmp/flag.db"))

    def test_personal_os_source_resolves_db_path_from_env_var(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            _create_health_db(db_path, workouts=[], recovery=[], resting_hr=[])

            with mock.patch.dict(os.environ, {"GARMIN_COACH_LOOP_HEALTH_DB": str(db_path)}):
                request = ContextRequest(
                    as_of_raw=AS_OF_RAW,
                    timezone_name=DEFAULT_TIMEZONE,
                    available_days=list(ALL_DAYS),
                    session_minutes=DEFAULT_SESSION_MINUTES,
                    unfit_today=False,
                    leg_fatigue="unknown",
                    soreness="unknown",
                    schedule_changed=None,
                    equipment_changed=None,
                    extra_unknowns=[],
                )
                # db_path intentionally omitted here -- must come from the env var alone.
                report = build_context(request, state_dir=state_dir, source="personal-os", now=NOW)

            self.assertEqual("passed", report["status"], report)


class BuildWindowTimezoneTests(unittest.TestCase):
    """`build_window`'s athlete-local date boundary (archived issue #112).

    Every context-building command (CLI `build-context`/`refresh-context`, and the
    hosted `startCoachSession`) threads `ContextRequest.timezone_name` through here, so
    the two instants below exercise the same UTC/local midnight boundary `status_store`
    is tested against directly in ``tests/test_state_store.py`` -- proving both layers
    agree on "today" at the same instant, not merely that each is internally consistent.
    """

    def _request(self, timezone_name: str) -> context_core.ContextRequest:
        return context_core.ContextRequest(
            as_of_raw=None,
            timezone_name=timezone_name,
            available_days=list(ALL_DAYS),
            session_minutes=DEFAULT_SESSION_MINUTES,
            unfit_today=False,
            leg_fatigue="unknown",
            soreness="unknown",
            schedule_changed=None,
            equipment_changed=None,
            extra_unknowns=[],
        )

    def test_taipei_and_utc_disagree_on_as_of_date_at_the_same_instant(self):
        # 2026-08-13T18:00:00Z is already 2026-08-14 in Taipei (UTC+8) but still
        # 2026-08-13 in UTC. as_of_raw is omitted, so as_of comes entirely from "now"
        # resolved into each request's own timezone -- exactly what a caller near a
        # Taipei midnight and a caller in UTC would each see for "today".
        now = dt.datetime(2026, 8, 13, 18, 0, tzinfo=dt.timezone.utc)

        taipei = context_core.build_window(self._request("Asia/Taipei"), now)
        utc = context_core.build_window(self._request("UTC"), now)

        self.assertEqual(dt.date(2026, 8, 14), taipei.as_of.date())
        self.assertEqual(dt.date(2026, 8, 13), utc.as_of.date())
        # window_end mirrors as_of.date() everywhere context_core derives it; asserting
        # it here is the same invariant from the caller's own side.
        self.assertEqual(taipei.as_of.date(), taipei.window_end)
        self.assertEqual(utc.as_of.date(), utc.window_end)

    def test_utc_and_new_york_disagree_across_the_utc_midnight_boundary(self):
        # 2026-08-14T00:30:00Z has just crossed UTC midnight; America/New_York
        # (UTC-4 in August) is still 2026-08-13 20:30 -- the other side of the same
        # boundary: here UTC has rolled over and a zone behind it has not.
        now = dt.datetime(2026, 8, 14, 0, 30, tzinfo=dt.timezone.utc)

        utc = context_core.build_window(self._request("UTC"), now)
        new_york = context_core.build_window(self._request("America/New_York"), now)

        self.assertEqual(dt.date(2026, 8, 14), utc.as_of.date())
        self.assertEqual(dt.date(2026, 8, 13), new_york.as_of.date())

    def test_an_explicit_as_of_still_needs_a_valid_timezone_to_interpret_it(self):
        # Unlike status_store's `today` override, as_of_raw may be a naive timestamp --
        # the timezone is what makes it unambiguous, so build_window resolves the zone
        # unconditionally, even when as_of is given explicitly.
        request = context_core.ContextRequest(
            as_of_raw="2026-08-13T20:00:00",
            timezone_name="Nowhere/Nothing",
            available_days=list(ALL_DAYS),
            session_minutes=DEFAULT_SESSION_MINUTES,
            unfit_today=False,
            leg_fatigue="unknown",
            soreness="unknown",
            schedule_changed=None,
            equipment_changed=None,
            extra_unknowns=[],
        )
        with self.assertRaisesRegex(ContextBuildError, "unknown timezone: 'Nowhere/Nothing'"):
            context_core.build_window(request, NOW)


class ContextCoreAssemblyTests(unittest.TestCase):
    """assemble_context is the one seam every source funnels through; exercise its
    defensive athlete_baseline handling directly rather than through a full source."""

    def _window(self) -> context_core.BuildWindow:
        return context_core.build_window(
            context_core.ContextRequest(
                as_of_raw=AS_OF_RAW,
                timezone_name=DEFAULT_TIMEZONE,
                available_days=list(ALL_DAYS),
                session_minutes=DEFAULT_SESSION_MINUTES,
                unfit_today=False,
                leg_fatigue="unknown",
                soreness="unknown",
                schedule_changed=None,
                equipment_changed=None,
                extra_unknowns=[],
            ),
            NOW,
        )

    def _empty_domain(
        self,
        *,
        sport_settings_max_hr: int | float | None = None,
        coverage_sleep: dict[str, Any] | None = None,
        coverage_hrv: dict[str, Any] | None = None,
        coverage_resting_hr: dict[str, Any] | None = None,
    ) -> context_core.SourceDomain:
        empty_coverage = context_core.coverage_entry(0)
        empty_trend = {"status": "unknown", "observed_days": 0, "expected_days": 7}
        return context_core.SourceDomain(
            sources=[
                {
                    "source": "fixture-source",
                    "mode": "offline",
                    "doctor_status": "passed",
                    "observed_at": "2026-01-08T12:00:00+00:00",
                    "data_through": None,
                    "sanitized": True,
                }
            ],
            freshness_activities="unknown",
            freshness_recovery="unknown",
            # Same 14-day span source_personal_os reads, so a fixture dated before it
            # exercises the "never searched" case rather than "searched, found nothing".
            actuals_window_start=NOW.date() - dt.timedelta(days=13),
            activity_days=frozenset(),
            # Each coverage_* defaults to the same all-missing, no-last_observed-key
            # shape as before -- a caller only needs to override the one(s) it cares
            # about, and a domain that never mentions last_observed at all (an older
            # source module, or a fixture predating issue #95) must still build fine.
            coverage_sleep=coverage_sleep if coverage_sleep is not None else empty_coverage,
            coverage_hrv=coverage_hrv if coverage_hrv is not None else empty_coverage,
            coverage_resting_hr=coverage_resting_hr if coverage_resting_hr is not None else empty_coverage,
            recovery_trends={"sleep": empty_trend, "hrv": empty_trend, "resting_hr": empty_trend},
            recent_actuals=[],
            segment_execution=None,
            run_drift=None,
            set_structure=None,
            sport_settings_max_hr=sport_settings_max_hr,
            extra_unknowns=[],
        )

    def test_missing_hrv_coverage_alone_yields_its_own_unknown(self):
        # Symmetry fix (issue #95): coverage.hrv missing must add hrv_data_unavailable
        # exactly like coverage.sleep/coverage.resting_hr already do for their own
        # domains -- previously context_core silently left hrv out of this check, so a
        # context could report sleep and resting-HR gaps but stay quiet about hrv.
        # sleep and resting_hr are fully observed here, so their unknowns must stay
        # absent -- this is not "missing coverage always adds all three".
        plan = _make_plan()
        domain = self._empty_domain(
            coverage_sleep=context_core.coverage_entry(7),
            coverage_hrv=context_core.coverage_entry(0),
            coverage_resting_hr=context_core.coverage_entry(7),
        )

        report = context_core.assemble_context(self._request(), plan, self._window(), domain)

        self.assertEqual("passed", report["status"], report)
        unknowns = report["context"]["unknowns"]
        self.assertIn("hrv_data_unavailable", unknowns)
        self.assertNotIn("sleep_data_unavailable", unknowns)
        self.assertNotIn("resting_hr_unavailable", unknowns)

    def test_missing_athlete_baseline_in_plan_fills_null_structure_and_records_unknown(self):
        plan = _make_plan()
        del plan["athlete_baseline"]
        request = context_core.ContextRequest(
            as_of_raw=AS_OF_RAW,
            timezone_name=DEFAULT_TIMEZONE,
            available_days=list(ALL_DAYS),
            session_minutes=DEFAULT_SESSION_MINUTES,
            unfit_today=False,
            leg_fatigue="unknown",
            soreness="unknown",
            schedule_changed=None,
            equipment_changed=None,
            extra_unknowns=[],
        )

        report = context_core.assemble_context(request, plan, self._window(), self._empty_domain())

        self.assertEqual("passed", report["status"], report)
        self.assertEqual(context_core.ATHLETE_BASELINE_UNKNOWN, report["context"]["athlete_baseline"])
        self.assertIn("athlete_baseline_unavailable", report["context"]["unknowns"])

    def test_other_activities_says_none_only_for_a_source_that_looked(self):
        # Issue #558. A source that cannot report activities of an unplanned type leaves
        # the field out; null is reserved for "read, and there were none" (AGENTS.md 3).
        row = {
            "date": "2026-01-07",
            "provider_type": "Walk",
            "name": "Walking",
            "duration_minutes": 24,
            "average_hr": 90,
        }
        cases = (
            (None, "absent"),
            ([], None),
            ([row], [row]),
            # Before the review horizon is history, which leaves a source that looked
            # with nothing to report rather than with nothing it could see.
            ([dict(row, date="2025-11-01")], None),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                domain = dataclasses.replace(self._empty_domain(), other_activities=value)
                report = context_core.assemble_context(
                    self._request(), _make_plan(), self._window(), domain
                )
                self.assertEqual("passed", report["status"], report)
                if expected == "absent":
                    self.assertNotIn("other_activities", report["context"])
                else:
                    self.assertEqual(expected, report["context"]["other_activities"])

    def test_a_health_db_context_does_not_claim_there_were_no_other_activities(self):
        # The local database skips a type it cannot place without a note, so it cannot
        # say whether there were any; the field stays out rather than reading as none.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            _create_health_db(
                db_path,
                workouts=[
                    {
                        "id": "fx-walk-01",
                        "start_time": "2026-01-07T08:00:00",
                        "activity_type": "Walking",
                        "duration_sec": 1500,
                        "avg_speed_mps": 1.1,
                        "ingested_at": (NOW - dt.timedelta(hours=1)).isoformat(),
                    }
                ],
            )
            report = _build(db_path=db_path, state_dir=state_dir)
        self.assertEqual("passed", report["status"], report)
        self.assertNotIn("other_activities", report["context"])

    def _request(self) -> context_core.ContextRequest:
        return context_core.ContextRequest(
            as_of_raw=AS_OF_RAW,
            timezone_name=DEFAULT_TIMEZONE,
            available_days=list(ALL_DAYS),
            session_minutes=DEFAULT_SESSION_MINUTES,
            unfit_today=False,
            leg_fatigue="unknown",
            soreness="unknown",
            schedule_changed=None,
            equipment_changed=None,
            extra_unknowns=[],
        )

    @staticmethod
    def _elapsed_session(**overrides: Any) -> dict[str, Any]:
        """One session of an earlier week, in the shape store.cycle_sessions returns."""
        session = {
            "session_id": "strength-mon-01",
            "scheduled_date": "2026-01-02",
            "sport": "strength",
            "adaptation": "strength",
            "body_stress": "upper",
            "cost": "moderate",
            "match_status": "planned",
            "planned_minutes": 60,
            "prescription": "臥推 5×5 @65kg",
        }
        session.update(overrides)
        return session

    @staticmethod
    def _actual(**overrides: Any) -> dict[str, Any]:
        actual = {
            "activity_id": "act-1",
            "date": "2026-01-02",
            "sport": "strength",
            "planned_session_id": None,
            "match_confidence": "unmatched",
            "adaptation": "strength",
            "body_stress": "full",
            "cost": "moderate",
            "duration_minutes": 55,
            "average_hr": 108.0,
            "completion": "completed",
            "elevation_gain_m": None,
            "subjective_feel": None,
        }
        actual.update(overrides)
        return actual

    def test_an_earlier_weeks_session_reaches_the_coach_beside_what_came_back_for_it(self):
        # The point of the record (archived issue #78): the prescription left the week the moment
        # it rolled over, and the activity is in a different group of the context. Without
        # this the coach retypes "did four sets of five, last one at 60kg" by hand.
        domain = self._empty_domain()
        domain.recent_actuals.append(self._actual())

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            domain,
            cycle_sessions=[self._elapsed_session()],
        )

        self.assertEqual("passed", report["status"], report)
        # 2026-01-02 sits in the week before as_of's -- the previous week keeps its
        # prose on purpose: a Monday review reads last week's prescriptions beside
        # what came back for them (issue #240 §3 drops prose one week further back).
        self.assertEqual(
            [
                {
                    "session_id": "strength-mon-01",
                    "date": "2026-01-02",
                    "week_start": "2025-12-29",
                    "sport": "strength",
                    "cost": "moderate",
                    "match_status": "planned",
                    "planned_minutes": 60,
                    "prescription": "臥推 5×5 @65kg",
                    "activity": {
                        "activity_id": "act-1",
                        "match_confidence": "same_day",
                        "duration_minutes": 55,
                        "average_hr": 108.0,
                        # No distance, pace or elevation keys: none of the three is a
                        # thing a strength session has, so a null there would state
                        # nothing was missing (issue #240 §3).
                        "subjective_feel": None,
                        "session_label": None,
                    },
                    "activity_evidence": "attached",
                    # The cycle that prescribed it: this one, so a statement may act on it.
                    "cycle_start": _make_plan()["cycle"]["start"],
                }
            ],
            report["context"]["cycle_sessions"],
        )
        # Nothing anywhere says how much of it got done: three sets against a five-set
        # prescription is a fact for the coach to weigh, not a ratio for code to write.
        self.assertNotIn("completion", report["context"]["cycle_sessions"][0])
        # The calendar-only attachment keeps the full actual for training analysis.
        (attached_row,) = [
            actual
            for actual in report["context"]["recent_actuals"]
            if actual["activity_id"] == "act-1"
        ]
        self.assertIn("average_hr", attached_row)
        self.assertIn("adaptation", attached_row)

    def test_a_week_before_the_previous_one_keeps_its_prescription_and_drops_the_id(self):
        """What is left of issue #240 §3, and what the A/B eval took back off it.

        Two weeks back the activity's id is gone -- naming things at a review runs on
        session_id -- but what the session asked for stays. A row saying only "sixty
        minutes, moderate" is what the eval caught the coach reading a whole-session
        average against an anchor it is not comparable to."""
        domain = self._empty_domain()
        domain.recent_actuals.append(
            self._actual(date="2025-12-26", paired_event_id="ev-old-01")
        )

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            domain,
            cycle_sessions=[
                self._elapsed_session(
                    scheduled_date="2025-12-26",
                    execution={
                        "publish_supported": True,
                        "external_id": "ev-old-01",
                        "delivery_state": "intervals_accepted",
                    },
                )
            ],
        )

        self.assertEqual("passed", report["status"], report)
        (record,) = report["context"]["cycle_sessions"]
        self.assertEqual("2025-12-22", record["week_start"])
        self.assertEqual("臥推 5×5 @65kg", record["prescription"])
        self.assertNotIn("activity_id", record["activity"])
        self.assertEqual(108.0, record["activity"]["average_hr"])
        self.assertEqual("strength-mon-01", record["session_id"])

    def test_every_week_of_one_build_carries_what_its_sessions_prescribed(self):
        """The realistic cycle-review shape: one call, rows from three different
        weeks, and the planned half present on all of them. A cycle review compares
        weeks to each other, which it can only do while every week says what it
        asked for."""
        domain = self._empty_domain()

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            domain,
            cycle_sessions=[
                # as_of 2026-01-08 (Thursday): current week starts Mon 2026-01-05.
                self._elapsed_session(
                    session_id="old-01", scheduled_date="2025-12-26"
                ),
                self._elapsed_session(
                    session_id="prev-01", scheduled_date="2026-01-02"
                ),
                self._elapsed_session(
                    session_id="cur-01", scheduled_date="2026-01-05"
                ),
            ],
        )

        self.assertEqual("passed", report["status"], report)
        by_id = {r["session_id"]: r for r in report["context"]["cycle_sessions"]}
        self.assertEqual("臥推 5×5 @65kg", by_id["old-01"]["prescription"])
        self.assertEqual("臥推 5×5 @65kg", by_id["prev-01"]["prescription"])
        self.assertEqual("臥推 5×5 @65kg", by_id["cur-01"]["prescription"])

    def test_recorded_by_rides_with_the_metrics_and_with_the_reduced_identity(self):
        """Issue #627: a settled attachment's metrics move onto the cycle record, so the
        attribution moves with them; the reduced row keeps it too, because step
        execution, run drift and the watch hand-off name an activity by activity_id."""
        garmin = {"source": "GARMIN_CONNECT", "device": "Garmin Forerunner 570"}
        domain = self._empty_domain()
        domain.recent_actuals.append(
            self._actual(paired_event_id="ev-mon-01", recorded_by=garmin)
        )
        domain.recent_actuals.append(
            self._actual(activity_id="act-2", date="2026-01-06", match_confidence="unmatched")
        )

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            domain,
            cycle_sessions=[
                self._elapsed_session(
                    execution={
                        "publish_supported": True,
                        "external_id": "ev-mon-01",
                        "delivery_state": "intervals_accepted",
                    }
                )
            ],
        )

        self.assertEqual("passed", report["status"], report)
        rows = {row["activity_id"]: row for row in report["context"]["recent_actuals"]}
        self.assertNotIn("adaptation", rows["act-1"])  # still reduced
        self.assertEqual(garmin, rows["act-1"]["recorded_by"])
        self.assertNotIn("recorded_by", rows["act-2"])
        (record,) = report["context"]["cycle_sessions"]
        self.assertEqual(garmin, record["activity"]["recorded_by"])

    def test_a_settled_attachment_reduces_its_row_to_the_reconciliation_identity(self):
        """The reading lives once, on the record's activity; the matched row keeps
        exactly what ownership re-derivation, reconciliation and event binding read
        (issue #240 §1)."""
        domain = self._empty_domain()
        domain.recent_actuals.append(self._actual(paired_event_id="ev-mon-01"))

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            domain,
            cycle_sessions=[
                self._elapsed_session(
                    execution={
                        "publish_supported": True,
                        "external_id": "ev-mon-01",
                        "delivery_state": "intervals_accepted",
                    }
                )
            ],
        )

        self.assertEqual("passed", report["status"], report)
        (attached_row,) = [
            actual
            for actual in report["context"]["recent_actuals"]
            if actual["activity_id"] == "act-1"
        ]
        self.assertEqual(
            {
                "activity_id", "date", "sport", "planned_session_id",
                "match_confidence", "duration_minutes", "completion",
                "paired_event_id",
            },
            set(attached_row),
        )
        self.assertEqual("ev-mon-01", attached_row["paired_event_id"])

    def test_an_activity_attached_to_nothing_in_the_cycle_record_keeps_its_reading(self):
        """The reduction applies exactly where the reading exists elsewhere. An
        unmatched activity -- a second run, a pre-cycle session, today's not-yet-rolled
        session -- has no cycle_sessions record holding its figures, so its
        recent_actuals row stays whole."""
        domain = self._empty_domain()
        domain.recent_actuals.append(self._actual())

        report = context_core.assemble_context(
            self._request(), _make_plan(), self._window(), domain, cycle_sessions=[]
        )

        self.assertEqual("passed", report["status"], report)
        (row,) = report["context"]["recent_actuals"]
        self.assertEqual("act-1", row["activity_id"])
        self.assertIn("average_hr", row)
        self.assertIn("adaptation", row)
        self.assertEqual(108.0, row["average_hr"])

    def test_a_session_with_nothing_recorded_that_day_says_exactly_that(self):
        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[self._elapsed_session()],
        )

        self.assertEqual("passed", report["status"], report)
        record = report["context"]["cycle_sessions"][0]
        self.assertIsNone(record["activity"])
        self.assertEqual("none_found", record["activity_evidence"])
        self.assertEqual("planned", record["match_status"])

    @staticmethod
    def _reported_strength(date: str) -> dict[str, Any]:
        """A strength_execution group holding one movement the athlete reported."""
        return {
            "source": "athlete_reported",
            "window_start": "2025-12-01",
            "window_end": "2026-01-10",
            "sessions": [
                {
                    "date": date,
                    "exercise": "bench press",
                    "category": None,
                    "sets": [
                        {"set": 1, "weight_kg": 65.0, "assist_kg": None, "reps": 4, "rpe": None}
                    ],
                    "notes": [],
                    "source": "athlete_reported",
                }
            ],
        }

    def test_a_session_the_athlete_says_they_did_is_not_a_missed_session(self):
        """No device recorded it and the athlete says it happened, so it happened.

        A watch that was off, flat, or failed to sync is the ordinary reason a session is
        missing. Reading that as "never trained" hands the coach a false signal, and the
        coach acts on it by easing the load of somebody who is in fact training
        (issue #66).
        """
        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[self._elapsed_session()],
            strength_execution=self._reported_strength("2026-01-02"),
        )

        record = report["context"]["cycle_sessions"][0]
        self.assertEqual("athlete_reported", record["activity_evidence"])
        # Still no activity, because none exists -- believing the athlete is not the same
        # as inventing a provider record for them.
        self.assertIsNone(record["activity"])
        # And still not completed: whether the prescription was finished is a claim about
        # the plan's own content, which one reported movement does not settle.
        self.assertEqual("planned", record["match_status"])
        self.assertEqual("passed", report["status"], report)

    def test_a_statement_about_one_day_says_nothing_about_another(self):
        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[self._elapsed_session()],
            strength_execution=self._reported_strength("2026-01-03"),
        )

        self.assertEqual("none_found", report["context"]["cycle_sessions"][0]["activity_evidence"])

    def test_a_measured_row_is_not_a_statement(self):
        """A local strength log is a measurement, and the provider read already saw it.

        Counting it here would let the same session answer for itself twice, and would
        make a machine with a health.db report evidence a hosted athlete could not have.
        """
        measured = self._reported_strength("2026-01-02")
        measured["source"] = "personal-os:strength_log"
        measured["sessions"][0]["source"] = "personal-os:strength_log"

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[self._elapsed_session()],
            strength_execution=measured,
        )

        self.assertEqual("none_found", report["context"]["cycle_sessions"][0]["activity_evidence"])

    # -- athlete-reported activity summaries (issue #30) --------------------------------

    @staticmethod
    def _reported_activity(date: str, sport: str, **overrides: Any) -> dict[str, Any]:
        """A reported_activities group holding one session record_activity_summary took."""
        row = {
            "date": date,
            "sport": sport,
            "duration_minutes": 40,
            "distance_km": None,
            "subjective_feel": None,
            "note": None,
            "source": "athlete_reported",
            "imported_from": None,
        }
        row.update(overrides)
        return {
            "source": "athlete_reported",
            "window_start": "2025-12-01",
            "window_end": "2026-01-10",
            "activities": [row],
        }

    def test_a_reported_activity_is_not_a_missed_session(self):
        """The activity-summary sibling of the strength case above (issue #30): a run the
        watch missed, described through record_activity_summary, must not read as
        untrained for the same reason a reported lift does not -- a watch that was off,
        flat, or failed to sync is the ordinary explanation for a missing session.
        """
        session = self._elapsed_session(
            session_id="run-mon-01",
            sport="running",
            planned_minutes=40,
            prescription="輕鬆跑 40 分鐘",
        )

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[session],
            reported_activities=self._reported_activity("2026-01-02", "running"),
        )

        record = report["context"]["cycle_sessions"][0]
        self.assertEqual("athlete_reported", record["activity_evidence"])
        self.assertEqual("passed", report["status"], report)

    def test_a_reported_activity_of_another_sport_the_same_day_is_not_a_match(self):
        # A misreport control: same day, wrong sport. Nothing here says the planned run
        # happened, so the record must read exactly as if nothing had been said at all.
        session = self._elapsed_session(session_id="run-mon-01", sport="running", planned_minutes=40)

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[session],
            reported_activities=self._reported_activity("2026-01-02", "swimming"),
        )

        self.assertEqual("none_found", report["context"]["cycle_sessions"][0]["activity_evidence"])

    def test_a_reported_activity_on_another_day_is_not_a_match(self):
        # The other misreport control: right sport, wrong day. A statement about Tuesday
        # says nothing about Monday's session (mirrors
        # test_a_statement_about_one_day_says_nothing_about_another for strength).
        session = self._elapsed_session(session_id="run-mon-01", sport="running", planned_minutes=40)

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[session],
            reported_activities=self._reported_activity("2026-01-03", "running"),
        )

        self.assertEqual("none_found", report["context"]["cycle_sessions"][0]["activity_evidence"])

    def test_a_reported_activity_does_not_attach_or_complete_the_session(self):
        """athlete_reported is an association strength, not completion evidence -- the
        same guarantee strength_execution's reported sessions already carry (AGENTS.md
        3). Nothing here gets an activity_id, nothing enters recent_actuals, and
        match_status does not move -- a session read this way must never be silently
        upgraded to completed.
        """
        session = self._elapsed_session(session_id="run-mon-01", sport="running", planned_minutes=40)

        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[session],
            reported_activities=self._reported_activity("2026-01-02", "running"),
        )

        self.assertEqual([], report["context"]["recent_actuals"])
        record = report["context"]["cycle_sessions"][0]
        self.assertIsNone(record["activity"])
        self.assertEqual("planned", record["match_status"])
        self.assertNotIn("completion", record)

    def test_a_day_that_holds_that_sport_is_never_reported_as_not_done(self):
        # Two strength sessions that day, one activity: it attaches to one of them, and
        # the other must not read as "never trained". Something of that sport was
        # recorded; which session it belongs to is a question about data, and reading it
        # as behaviour would tell the coach to lower a load the athlete is carrying.
        domain = self._empty_domain()
        domain.recent_actuals.append(self._actual())
        elapsed = [
            self._elapsed_session(),
            self._elapsed_session(session_id="strength-mon-02", planned_minutes=55),
        ]

        report = context_core.assemble_context(
            self._request(), _make_plan(), self._window(), domain, cycle_sessions=elapsed
        )

        self.assertEqual("passed", report["status"], report)
        evidence = {
            record["session_id"]: record["activity_evidence"]
            for record in report["context"]["cycle_sessions"]
        }
        # Closest planned-vs-actual duration wins the attachment; the loser reports why
        # it has none rather than claiming the day was empty.
        self.assertEqual(
            {"strength-mon-01": "other_activity_same_day", "strength-mon-02": "attached"},
            evidence,
        )

    def test_a_session_older_than_the_activities_read_is_not_a_missed_session(self):
        # The provider read 14 days; this session is 20 days old. "Nothing attached"
        # here says nothing about the athlete -- the day was never fetched.
        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(),
            cycle_sessions=[self._elapsed_session(scheduled_date="2025-12-19")],
        )

        self.assertEqual("passed", report["status"], report)
        record = report["context"]["cycle_sessions"][0]
        self.assertIsNone(record["activity"])
        self.assertEqual("outside_evidence_window", record["activity_evidence"])

    def test_an_overrunning_cycle_never_names_a_horizon_nobody_read(self):
        """A cycle is allowed to run past its declared length, and often has.

        ``cycle_day`` is uncapped for that reason, so a cycle two months overdue
        declares a start before the six weeks the provider was read on. Reporting that
        day as ``detail_horizon_start`` would say the per-session rows begin where
        nothing was looked at, which is the one thing a stated window must not do
        (issue #233, AGENTS.md 3).
        """
        plan = _make_plan()
        plan["cycle"]["start"] = "2025-09-01"
        domain = self._empty_domain()

        report = context_core.assemble_context(
            self._request(), plan, self._window(), domain
        )

        self.assertEqual("passed", report["status"], report)
        frame = report["context"]["review_frame"]
        self.assertEqual("2025-09-01", frame["cycle_start"])
        self.assertEqual(
            domain.actuals_window_start.isoformat(), frame["detail_horizon_start"]
        )
        # And the week review still reads the week it is about.
        self.assertLessEqual(
            frame["detail_horizon_start"], frame["previous_week_start"]
        )

    def test_the_review_frame_is_the_athletes_calendar_week_not_a_rolling_seven_days(self):
        # The frame a review is read on (archived issue #89). Every other window in the context ends
        # at as_of and counts backwards; the athlete's week ends on Sunday. Both weeks are
        # stated because a review run on Monday is about the one that just ended.
        window = self._window()

        report = context_core.assemble_context(
            self._request(), _make_plan(), window, self._empty_domain()
        )

        self.assertEqual("passed", report["status"], report)
        self.assertEqual(
            {
                # as_of is Thursday 2026-01-08.
                "week_start": "2026-01-05",
                "week_end": "2026-01-11",
                "previous_week_start": "2025-12-29",
                "previous_week_end": "2026-01-04",
                "cycle_start": "2026-01-05",
                "cycle_end": "2026-02-01",
                "cycle_day": 4,
                # The earliest of the three starts under review -- here the previous
                # Monday, since the cycle and the plan's week both begin later. This is
                # the day recent_actuals and reported_activities are both cut to.
                "detail_horizon_start": "2025-12-29",
            },
            report["context"]["review_frame"],
        )
        # The rolling coverage window starts two days earlier and ends today: reading a
        # week off that would answer about the last seven days, not about this week.
        self.assertEqual(dt.date(2026, 1, 2), window.window_start)
        self.assertEqual(dt.date(2026, 1, 8), window.window_end)

    def test_a_cycle_day_is_unknown_before_the_cycle_opens_and_uncapped_after_it_closes(self):
        # Null rather than zero or one: a day that has not arrived is unknown (AGENTS.md 3).
        # Past the end it keeps counting, because "day 34 of a 28-day cycle" is exactly the
        # fact that says the declared window ran out and the measurement is overdue.
        not_started = _make_plan()
        not_started["cycle"]["start"] = "2026-02-02"
        not_started["cycle"]["end"] = "2026-03-01"
        overrun = _make_plan()
        overrun["cycle"]["start"] = "2025-12-06"
        overrun["cycle"]["end"] = "2026-01-02"

        for plan, expected in ((not_started, None), (overrun, 34)):
            with self.subTest(cycle_start=plan["cycle"]["start"]):
                report = context_core.assemble_context(
                    self._request(), plan, self._window(), self._empty_domain()
                )
                self.assertEqual("passed", report["status"], report)
                self.assertEqual(expected, report["context"]["review_frame"]["cycle_day"])

    def test_the_measurement_protocol_travels_with_the_goal_it_belongs_to(self):
        # Outcome is judged against the protocol the cycle declared, so the protocol has to
        # be in the same reading as the goal -- not left in a file the review may not open.
        report = context_core.assemble_context(
            self._request(), _make_plan(), self._window(), self._empty_domain()
        )

        self.assertEqual("passed", report["status"], report)
        self.assertEqual(
            PLAN_FIXTURE["goal"]["measurement_protocol"],
            report["context"]["goal_context"]["measurement_protocol"],
        )

    def test_a_session_still_in_the_week_does_not_compete_with_its_own_chain_copy(self):
        # store.cycle_sessions rebuilds from the commit chain, so a session whose day has
        # passed but which is still in the current week arrives twice. Left undeduped it
        # would put two candidates on that day, ownership would refuse the ambiguity, and
        # a delivered session the product already knows about would drop to "probable" --
        # putting the athlete back in front of a question the plan answers (#22).
        plan = _make_plan()
        week_session = next(
            session for session in plan["week"]["sessions"]
            if session["session_id"] == "strength-full-01"
        )
        week_session["execution"] = {
            "publish_supported": True,
            "external_id": "evt-1",
            "delivery_state": "intervals_accepted",
        }
        domain = self._empty_domain()
        domain.recent_actuals.append(
            self._actual(activity_id="act-week", date="2026-01-05", duration_minutes=55)
        )

        report = context_core.assemble_context(
            self._request(),
            plan,
            self._window(),
            domain,
            cycle_sessions=[
                {
                    "session_id": "strength-full-01",
                    "scheduled_date": "2026-01-05",
                    "sport": "strength",
                    "adaptation": "strength",
                    "body_stress": "full",
                    "cost": "moderate",
                    "match_status": "completed",
                    "planned_minutes": 55,
                    "prescription": "Back squat 4x6 @70kg",
                }
            ],
        )

        self.assertEqual("passed", report["status"], report)
        self.assertEqual(
            ["owned"], [a["match_confidence"] for a in report["context"]["recent_actuals"]]
        )
        self.assertEqual(1, len(report["context"]["cycle_sessions"]))
        self.assertEqual("owned", report["context"]["cycle_sessions"][0]["activity"]["match_confidence"])

    def test_present_athlete_baseline_is_copied_through_unchanged(self):
        plan = _make_plan()
        request = context_core.ContextRequest(
            as_of_raw=AS_OF_RAW,
            timezone_name=DEFAULT_TIMEZONE,
            available_days=list(ALL_DAYS),
            session_minutes=DEFAULT_SESSION_MINUTES,
            unfit_today=False,
            leg_fatigue="unknown",
            soreness="unknown",
            schedule_changed=None,
            equipment_changed=None,
            extra_unknowns=[],
        )

        report = context_core.assemble_context(request, plan, self._window(), self._empty_domain())

        self.assertEqual("passed", report["status"], report)
        self.assertEqual(ATHLETE_BASELINE_FIXTURE, report["context"]["athlete_baseline"])
        self.assertNotIn("athlete_baseline_unavailable", report["context"]["unknowns"])

    def _max_hr_unknowns(self, sport_settings_max_hr):
        """Build a context whose athlete_baseline.max_hr is the fixture's 188 and whose
        provider domain reports ``sport_settings_max_hr``, and return ``unknowns``."""
        report = context_core.assemble_context(
            self._request(),
            _make_plan(),
            self._window(),
            self._empty_domain(sport_settings_max_hr=sport_settings_max_hr),
        )
        self.assertEqual("passed", report["status"], report)
        return report["context"]["unknowns"]

    def test_two_disagreeing_max_hr_sources_are_reported_with_both_values(self):
        """The exact case from the report: Intervals sport settings read 180, the
        written baseline says 188. Report it; do not pick one."""
        unknowns = self._max_hr_unknowns(180)

        matching = [note for note in unknowns if "max_hr" in note and "diverges" in note]
        self.assertEqual(1, len(matching), unknowns)
        self.assertIn("188", matching[0])
        self.assertIn("180", matching[0])
        self.assertIn("athlete_baseline", matching[0])
        self.assertIn("Intervals", matching[0])

    def test_agreeing_max_hr_sources_produce_no_divergence_note(self):
        unknowns = self._max_hr_unknowns(188)

        self.assertFalse(any("diverges" in note for note in unknowns))

    def test_only_one_max_hr_source_is_not_a_divergence(self):
        """A single reachable source is an ordinary known fact, not a disagreement --
        the false-positive control (AGENTS.md 6): nothing here is worth warning about
        just because the provider side was never read or has no Run entry."""
        unknowns = self._max_hr_unknowns(None)

        self.assertFalse(any("diverges" in note for note in unknowns))

    def test_an_unwritten_baseline_max_hr_alone_is_also_not_a_divergence(self):
        """The single-source control from the other direction: the provider answers
        but PlanState has never had a max_hr written in yet."""
        plan = _make_plan()
        plan["athlete_baseline"]["max_hr"] = None

        report = context_core.assemble_context(
            self._request(), plan, self._window(), self._empty_domain(sport_settings_max_hr=180)
        )

        self.assertEqual("passed", report["status"], report)
        self.assertFalse(any("diverges" in note for note in report["context"]["unknowns"]))


def _strength_window(window42_start: dt.date, window42_end: dt.date) -> context_core.BuildWindow:
    """Minimal BuildWindow for exercising fetch_strength_execution directly --  it
    only reads window42_start/window42_end; the other fields are plausible
    placeholders mirroring build_window's own derivation, unused by that function."""
    return context_core.BuildWindow(
        as_of=dt.datetime(window42_end.year, window42_end.month, window42_end.day, 20, 0, tzinfo=dt.timezone.utc),
        resolved_now=NOW,
        now_iso=NOW.isoformat(),
        window_start=window42_end - dt.timedelta(days=6),
        window_end=window42_end,
        window14_start=window42_end - dt.timedelta(days=13),
        window14_end=window42_end,
        window28_start=window42_end - dt.timedelta(days=27),
        window28_end=window42_end,
        window42_start=window42_start,
        window42_end=window42_end,
    )


def _recovery_window(window_start: dt.date, window_end: dt.date) -> context_core.BuildWindow:
    """Minimal BuildWindow for exercising fetch_recovery_signals directly -- it only
    reads window.window_start/window.window_end (the 7-day trends window); the other
    fields are plausible placeholders mirroring build_window's own derivation, unused
    by that function."""
    return context_core.BuildWindow(
        as_of=dt.datetime(window_end.year, window_end.month, window_end.day, 20, 0, tzinfo=dt.timezone.utc),
        resolved_now=NOW,
        now_iso=NOW.isoformat(),
        window_start=window_start,
        window_end=window_end,
        window14_start=window_end - dt.timedelta(days=13),
        window14_end=window_end,
        window28_start=window_end - dt.timedelta(days=27),
        window28_end=window_end,
        window42_start=window_end - dt.timedelta(days=41),
        window42_end=window_end,
    )


class ActualsWindowStartTests(unittest.TestCase):
    """What each provider says about the span its recent_actuals could hold. A cycle
    session older than it was never searched for an attachment, and assemble_context
    reports that as `outside_evidence_window` instead of "nothing came back"."""

    def test_a_day_the_twenty_cap_cut_in_half_is_not_reported_as_fully_read(self):
        # This source keeps the 20 most recent activities inside 14 days, ranked by
        # (date, activity_id) -- so a day with two sessions can have one kept and one
        # dropped. Calling that day fully read turns the dropped one's planned session
        # into "nothing came back", which the coach reads as a session not trained. An
        # athlete training twice most days passes 20 activities inside 14 days as a
        # matter of course.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            # 21 activities over 7 days: the cap keeps 20, so the oldest day loses one
            # of its three and is read only in part.
            workouts = []
            for offset in range(7):
                day = (NOW.date() - dt.timedelta(days=offset)).isoformat()
                for slot in ("a", "b", "c"):
                    workouts.append(
                        {
                            "id": f"w-{day}-{slot}",
                            "start_time": f"{day}T07:00:00+00:00",
                            "activity_type": "running",
                            "duration_sec": 1800,
                            "avg_speed_mps": 2.7,
                            "ingested_at": (NOW - dt.timedelta(hours=1)).isoformat(),
                        }
                    )
            _create_health_db(db_path, workouts=workouts)
            request = ContextRequest(
                as_of_raw=AS_OF_RAW,
                timezone_name=DEFAULT_TIMEZONE,
                available_days=list(ALL_DAYS),
                session_minutes=DEFAULT_SESSION_MINUTES,
                unfit_today=False,
                leg_fatigue="unknown",
                soreness="unknown",
                schedule_changed=None,
                equipment_changed=None,
                extra_unknowns=[],
            )
            window = context_core.build_window(request, NOW)

            domain = source_personal_os.fetch_domain(db_path, window)

            kept = [actual["date"] for actual in domain.recent_actuals]
            oldest_day = min(kept)
            self.assertEqual(20, len(kept))
            # The oldest day it kept is the day it also dropped from, so the edge of
            # what was fully read is the day after it -- never that day itself.
            self.assertEqual(2, kept.count(oldest_day))
            self.assertEqual(
                dt.date.fromisoformat(oldest_day) + dt.timedelta(days=1),
                domain.actuals_window_start,
            )

    def test_an_uncapped_read_reports_its_whole_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            _create_health_db(
                db_path,
                workouts=[
                    {
                        "id": "w-1",
                        "start_time": f"{NOW.date().isoformat()}T07:00:00+00:00",
                        "activity_type": "running",
                        "duration_sec": 1800,
                        "avg_speed_mps": 2.7,
                        "ingested_at": (NOW - dt.timedelta(hours=1)).isoformat(),
                    }
                ],
            )
            request = ContextRequest(
                as_of_raw=AS_OF_RAW,
                timezone_name=DEFAULT_TIMEZONE,
                available_days=list(ALL_DAYS),
                session_minutes=DEFAULT_SESSION_MINUTES,
                unfit_today=False,
                leg_fatigue="unknown",
                soreness="unknown",
                schedule_changed=None,
                equipment_changed=None,
                extra_unknowns=[],
            )
            window = context_core.build_window(request, NOW)

            domain = source_personal_os.fetch_domain(db_path, window)

            self.assertEqual(window.window14_start, domain.actuals_window_start)


class HevySnapshotTests(unittest.TestCase):
    def setUp(self):
        self.workout = {
            "id": "sample",
            "start_time": "2026-01-07T23:00:00Z",
            "end_time": "2026-01-07T23:45:00Z",
            "exercises": [
                {"title": "Row", "load_basis": "per_hand", "rep_basis": "per_side",
                 "sets": [{"weight_kg": 12.5, "reps": 9}, {"weight_kg": None, "reps": 7}]},
                {"title": "Pull Up (Assisted)", "sets": [{"weight_kg": 15, "reps": 6}]},
            ],
        }
        fixture = ContextCoreAssemblyTests()
        self.window = fixture._window()
        self.domain = fixture._empty_domain()

    def read(self, *workouts):
        from garmin_coach_loop.source_hevy import read_snapshot

        return read_snapshot({"workouts": list(workouts)}, self.window, self.domain)

    def test_dumbbell_history_does_not_assume_how_the_athlete_logged(self):
        row = {"exercise_template_id": "press", "title": "Press (Dumbbell)",
               "sets": [{"weight_kg": 30, "reps": 6}]}
        self.workout["exercises"] = [row]
        session = self.read(self.workout)[0][0]
        self.assertEqual(row["title"], session["exercise"])
        self.assertEqual(["Hevy sample, exercise 1"], session["notes"])
        self.assertEqual(30, session["sets"][0]["weight_kg"])
        self.assertEqual(6, session["sets"][0]["reps"])

    def test_updated_preferences_and_one_off_correction_are_scoped(self):
        from garmin_coach_loop.source_hevy import read_snapshot

        row = {"exercise_template_id": "press", "title": "Press (Dumbbell)",
               "sets": [{"weight_kg": 30, "reps": 6}]}
        older = dict(self.workout, id="older", exercises=[row],
                     start_time="2026-01-06T23:00:00Z", end_time="2026-01-06T23:45:00Z")
        newer = dict(self.workout, exercises=[row, dict(row, load_basis="as_logged"),
                                              dict(row, exercise_template_id="other")])
        prefs = [
            {"exercise_template_id": "press", "from": "2026-01-08", "load_basis": "combined"},
            {"exercise_template_id": "press", "from": "2026-01-07",
             "load_basis": "per_hand", "rep_basis": "per_side"},
        ]
        snapshot = {"workouts": [older, newer], "conventions": prefs}
        rows, _ = read_snapshot(snapshot, self.window, self.domain)
        self.assertEqual([row["title"] + suffix for suffix in
                          (" [per_hand, reps per_side]", " [combined]", "", "")],
                         [r["exercise"] for r in rows])
        self.assertTrue(all(r["sets"][0]["weight_kg"] == 30 for r in rows))
        self.assertEqual(row["title"], self.read(older)[0][0]["exercise"])
        with self.assertRaises(ValueError):
            read_snapshot(dict(snapshot, conventions=prefs * 2), self.window, self.domain)

    def test_read_only_cli_build(self):
        import contextlib
        import io
        import json
        from garmin_coach_loop import cli

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            state, db = base / "state", base / "db"
            init_store(state, _make_plan())
            _create_health_db(db)
            prefs = base / "prefs.json"
            prefs.write_text(json.dumps({"conventions": [
                {"exercise_template_id": "row", "from": "2026-01-01", "load_basis": "combined"}
            ]}), encoding="utf-8")
            row = self.workout["exercises"][0]
            row["exercise_template_id"] = "row"
            del row["load_basis"]
            path, out = base / "workouts.json", base / "context.json"
            path.write_text(json.dumps({"workouts": [self.workout]}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as log:
                code = cli.main([
                    "build-context", "--state-dir", str(state), "--source", "personal-os",
                    "--db", str(db), "--health-db", str(db), "--as-of", AS_OF_RAW,
                    "--timezone", DEFAULT_TIMEZONE, "--hevy-json", str(path), "--out", str(out),
                    "--hevy-conventions", str(prefs),
                ])
            self.assertEqual(0, code, log.getvalue()[:500])
            group = json.loads(out.read_text(encoding="utf-8"))["strength_execution"]
            self.assertEqual("hevy", group["source"])
            self.assertIn("Athlete load: combined", group["sessions"][0]["notes"])
            self.assertEqual(2, len(group["sessions"]))

    def test_context_uses_logged_values_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            init_store(state, _make_plan())
            report = _build(state_dir=state, domain=self.domain, use_local_health_db=False,
                            hevy_snapshot={"workouts": [self.workout, self.workout]})
        self.assertEqual("passed", report["status"], report.get("errors"))
        context = report["context"]
        row, assisted = context["strength_execution"]["sessions"]
        self.assertEqual({("2026-01-08", "strength")},
                         context_core._reported_training_days(context["strength_execution"]))
        self.assertEqual("hevy", row["source"])
        self.assertEqual("2026-01-08", row["date"])
        self.assertEqual(12.5, row["sets"][0]["weight_kg"])
        self.assertEqual(9, row["sets"][0]["reps"])
        self.assertIsNone(row["sets"][1]["weight_kg"])
        self.assertIn("Athlete reps: per_side", row["notes"])
        self.assertIn("Athlete load: per_hand", row["notes"])
        self.assertEqual(15, assisted["sets"][0]["assist_kg"])
        self.assertIsNone(assisted["sets"][0]["weight_kg"])
        self.assertEqual(2, len(context["movement_history"]["movements"]))

    def test_only_explicit_links_suppress_device_sets_and_test_events(self):
        from dataclasses import replace

        events = [dict(activity_id=k, date="2026-01-08", sport="strength")
                  for k in ("test", "main", "other")]
        self.domain = replace(self.domain, recent_actuals=events, set_structure={"activities": events})
        self.assertEqual(self.domain, self.read(self.workout)[1])
        linked = dict(self.workout, activity_id="main", test_activity_ids=["test"])
        rows, result = self.read(linked)
        self.assertEqual(events[1:], result.recent_actuals)
        self.assertEqual(events[2:], result.set_structure["activities"])
        self.assertEqual(3, len(self.domain.recent_actuals))
        self.assertEqual(2, len(rows))
        padded = dict(linked, activity_id=" main ", test_activity_ids=[" test "])
        self.assertEqual((rows, result), self.read(padded))
        with self.assertRaisesRegex(ValueError, "unique same-day"):
            self.read(dict(linked, test_activity_ids=[" main "]))
        with self.assertRaises(ValueError):
            self.read(linked, dict(linked, id="another"))
        self.domain = replace(self.domain, recent_actuals=[dict(events[1], date="2026-01-07")])
        with self.assertRaisesRegex(ValueError, "unique same-day"):
            self.read(dict(self.workout, activity_id="main"))

    def test_hevy_does_not_duplicate_a_local_strength_report(self):
        report = {"date": "2026-01-08", "exercise": "Row", "sets": []}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            init_store(state, _make_plan())
            with mock.patch("garmin_coach_loop.athlete_evidence.reported_strength_sessions",
                            return_value=[report]):
                with self.assertRaisesRegex(ContextBuildError, "overlapping local and Hevy"):
                    _build(state_dir=state, domain=self.domain, use_local_health_db=False,
                           hevy_snapshot={"workouts": [self.workout]})

    def test_reject_conflicting_records_and_invalid_inputs(self):
        with self.assertRaises(ValueError):
            self.read(self.workout, dict(self.workout, exercises=[]))
        for changes in (dict(activity_id="absent"), dict(start_time="2026-01-08"),
                        dict(end_time="2026-01-09T12:00:00Z"), dict(exercises=[])):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.read(dict(self.workout, **changes))

    def test_distinct_same_day_workouts_survive(self):
        rows, _ = self.read(self.workout, dict(self.workout, id="another"))
        self.assertEqual(4, len(rows))


class StrengthExecutionEvidenceGroupTests(unittest.TestCase):
    """source_personal_os.fetch_strength_execution and its build_context wiring
    (archived issue #37): a standalone optional evidence group, never attached to
    recent_actuals and never compared against athlete_baseline.strength_loads."""

    def test_fixture_a_regression_carries_every_session_with_per_set_truth(self):
        # #39: a hand-written 62.5kg bench baseline the athlete had never completed
        # for five sets, and nothing could contradict it. Anonymized-in-shape replay
        # of the real incident data -- this is the deterministic precondition for the
        # coach to see the baseline was never earned: every session's actually
        # completed sets must survive verbatim, never a rollup or a "completed" flag.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            rows: list[dict[str, Any]] = []
            for set_number in range(1, 6):
                rows.append(
                    {
                        "date": "2026-08-01", "category": "chest", "exercise": "bench_press",
                        "set_number": set_number, "weight_kg": 60.0, "reps": 5,
                        "created_at": "2026-08-01T19:00:00",
                    }
                )
            for set_number in range(1, 4):
                rows.append(
                    {
                        "date": "2026-08-08", "category": "chest", "exercise": "bench_press",
                        "set_number": set_number, "weight_kg": 62.5, "reps": 5,
                        "notes": "沒做完，後面減重了", "created_at": "2026-08-08T19:00:00",
                    }
                )
            for set_number, weight in enumerate([65.0, 65.0, 65.0, 65.0, 60.0], start=1):
                rows.append(
                    {
                        "date": "2026-08-11", "category": "chest", "exercise": "bench_press",
                        "set_number": set_number, "weight_kg": weight, "reps": 5,
                        "notes": "做不完五組65kg，第五組 60kg 5下", "created_at": "2026-08-11T19:00:00",
                    }
                )
            _create_health_db(db_path, strength_log=rows)
            window = _strength_window(dt.date(2026, 7, 2), dt.date(2026, 8, 12))

            group = source_personal_os.fetch_strength_execution(db_path, window)

            self.assertEqual("personal-os:strength_log", group["source"])
            self.assertEqual(["2026-08-11", "2026-08-08", "2026-08-01"], [s["date"] for s in group["sessions"]])

            by_date = {session["date"]: session for session in group["sessions"]}
            self.assertEqual(3, len(by_date["2026-08-08"]["sets"]))
            self.assertEqual([62.5, 62.5, 62.5], [s["weight_kg"] for s in by_date["2026-08-08"]["sets"]])
            self.assertEqual(["沒做完，後面減重了"], by_date["2026-08-08"]["notes"])

            fifth_set = by_date["2026-08-11"]["sets"][4]
            self.assertEqual(5, fifth_set["set"])
            self.assertEqual(60.0, fifth_set["weight_kg"])
            self.assertEqual(["做不完五組65kg，第五組 60kg 5下"], by_date["2026-08-11"]["notes"])

            self.assertEqual(5, len(by_date["2026-08-01"]["sets"]))
            self.assertEqual([], by_date["2026-08-01"]["notes"])

    def test_multiple_exercises_same_day_are_separate_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            rows = [
                {"date": "2026-08-05", "category": "chest", "exercise": "bench_press",
                 "set_number": 1, "weight_kg": 60.0, "reps": 5, "created_at": "2026-08-05T19:00:00"},
                {"date": "2026-08-05", "category": "back", "exercise": "pull_up_assisted",
                 "set_number": 1, "weight_kg": None, "assist_kg": 15.0, "reps": 6,
                 "created_at": "2026-08-05T19:10:00"},
            ]
            _create_health_db(db_path, strength_log=rows)
            window = _strength_window(dt.date(2026, 7, 1), dt.date(2026, 8, 12))

            group = source_personal_os.fetch_strength_execution(db_path, window)

            self.assertEqual(2, len(group["sessions"]))
            exercises = {session["exercise"] for session in group["sessions"]}
            self.assertEqual({"bench_press", "pull_up_assisted"}, exercises)

    def test_sets_sorted_by_set_number_notes_deduplicated_assisted_load_verbatim(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            rows = [
                # Inserted out of set_number order on purpose -- output must still be
                # set_number-ascending regardless of insertion/row order.
                {"date": "2026-08-05", "category": "chest", "exercise": "bench_press",
                 "set_number": 3, "weight_kg": 60.0, "reps": 5, "notes": "steady",
                 "created_at": "2026-08-05T19:00:02"},
                {"date": "2026-08-05", "category": "chest", "exercise": "bench_press",
                 "set_number": 1, "weight_kg": 60.0, "reps": 5, "notes": "steady",
                 "created_at": "2026-08-05T19:00:00"},
                {"date": "2026-08-05", "category": "chest", "exercise": "bench_press",
                 "set_number": 2, "weight_kg": 60.0, "reps": 5, "notes": "grinding",
                 "created_at": "2026-08-05T19:00:01"},
            ]
            _create_health_db(db_path, strength_log=rows)
            window = _strength_window(dt.date(2026, 7, 1), dt.date(2026, 8, 12))

            group = source_personal_os.fetch_strength_execution(db_path, window)

            bench = next(s for s in group["sessions"] if s["exercise"] == "bench_press")
            self.assertEqual([1, 2, 3], [s["set"] for s in bench["sets"]])
            # "steady" appears on sets 1 and 3 -- deduplicated but order-preserving:
            # first occurrence (set 1) wins the position, "grinding" (set 2) follows.
            self.assertEqual(["steady", "grinding"], bench["notes"])

    def test_assisted_movement_keeps_weight_and_assist_kg_verbatim(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            rows = [
                {"date": "2026-08-05", "category": "back", "exercise": "pull_up_assisted",
                 "set_number": 1, "weight_kg": None, "assist_kg": 15.0, "reps": 6,
                 "created_at": "2026-08-05T19:10:00"},
                {"date": "2026-08-05", "category": "back", "exercise": "pull_up_assisted",
                 "set_number": 2, "weight_kg": None, "assist_kg": 18.0, "reps": 5,
                 "created_at": "2026-08-05T19:11:00"},
            ]
            _create_health_db(db_path, strength_log=rows)
            window = _strength_window(dt.date(2026, 7, 1), dt.date(2026, 8, 12))

            group = source_personal_os.fetch_strength_execution(db_path, window)

            pull_up = group["sessions"][0]
            self.assertEqual("pull_up_assisted", pull_up["exercise"])
            self.assertIsNone(pull_up["sets"][0]["weight_kg"])
            self.assertEqual(15.0, pull_up["sets"][0]["assist_kg"])
            self.assertEqual(18.0, pull_up["sets"][1]["assist_kg"])

    def test_row_before_window42_start_is_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            rows = [
                {"date": "2026-06-01", "category": "chest", "exercise": "bench_press",
                 "set_number": 1, "weight_kg": 60.0, "reps": 5, "created_at": "2026-06-01T19:00:00"},
            ]
            _create_health_db(db_path, strength_log=rows)
            window = _strength_window(dt.date(2026, 7, 2), dt.date(2026, 8, 12))

            group = source_personal_os.fetch_strength_execution(db_path, window)

            self.assertEqual([], group["sessions"])

    def test_empty_window_yields_empty_sessions_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            _create_health_db(db_path)  # strength_log table exists; zero rows

            window = _strength_window(dt.date(2026, 7, 2), dt.date(2026, 8, 12))
            group = source_personal_os.fetch_strength_execution(db_path, window)

            self.assertEqual([], group["sessions"])
            self.assertEqual("2026-07-02", group["window_start"])
            self.assertEqual("2026-08-12", group["window_end"])

    def test_missing_file_raises_context_build_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.db"
            window = _strength_window(dt.date(2026, 7, 2), dt.date(2026, 8, 12))
            with self.assertRaisesRegex(ContextBuildError, "not found"):
                source_personal_os.fetch_strength_execution(missing, window)

    def test_db_without_strength_log_table_raises_context_build_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "no-strength-log.db"
            connection = sqlite3.connect(db_path)
            connection.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            connection.commit()
            connection.close()

            window = _strength_window(dt.date(2026, 7, 2), dt.date(2026, 8, 12))
            with self.assertRaisesRegex(ContextBuildError, "missing required table"):
                source_personal_os.fetch_strength_execution(db_path, window)

    def test_unconfigured_leaves_rest_of_context_unchanged_vs_a_build_without_the_feature(self):
        """Control: with no --health-db and no env var, BOTH standalone groups --
        strength_execution and recovery_signals (archived issue #37 slice 2), since they now
        share one resolved path -- must degrade to their own explicit unknown without
        perturbing any other field. Proven by comparing the full build_context
        pipeline (which now always resolves both groups, regardless of --source)
        against a direct context_core.assemble_context call over the same
        plan/window/domain -- the pre-issue-#37 call shape, which defaults both
        groups to None and appends no extra unknown.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            _create_health_db(
                db_path,
                workouts=[
                    {
                        "id": "fx-control-01",
                        "start_time": "2026-01-08T06:00:00",
                        "activity_type": "strength_training",
                        "duration_sec": 3300,
                        "avg_speed_mps": None,
                        "ingested_at": (NOW - dt.timedelta(hours=1)).isoformat(),
                    }
                ],
            )

            with mock.patch.dict(os.environ, {}, clear=False):
                for name in source_personal_os.HEALTH_DB_ENV_VARS:
                    os.environ.pop(name, None)
                new_report = _build(db_path=db_path, state_dir=state_dir)

            self.assertEqual("passed", new_report["status"], new_report)
            new_context = dict(new_report["context"])
            self.assertIsNone(new_context.pop("strength_execution"))
            self.assertIsNone(new_context.pop("recovery_signals"))
            new_unknowns = list(new_context.pop("unknowns"))
            expected_strength_unknown = (
                "strength_execution: no local strength log configured; recent lift "
                "execution unverified"
            )
            expected_recovery_unknown = (
                "recovery_signals: no local health db configured and no device recovery "
                "readings available for this window"
            )
            self.assertIn(expected_strength_unknown, new_unknowns)
            self.assertIn(expected_recovery_unknown, new_unknowns)
            new_unknowns.remove(expected_strength_unknown)
            new_unknowns.remove(expected_recovery_unknown)

            request = ContextRequest(
                as_of_raw=AS_OF_RAW,
                timezone_name=DEFAULT_TIMEZONE,
                available_days=list(ALL_DAYS),
                session_minutes=DEFAULT_SESSION_MINUTES,
                unfit_today=False,
                leg_fatigue="unknown",
                soreness="unknown",
                schedule_changed=None,
                equipment_changed=None,
                extra_unknowns=[],
            )
            plan = status_store(state_dir)["current_plan"]
            window = context_core.build_window(request, NOW)
            domain = source_personal_os.fetch_domain(db_path, window)
            old_report = context_core.assemble_context(
                request,
                plan,
                window,
                domain,
                # The control differs from the real build in exactly one thing -- the two
                # optional evidence groups -- so it reads the same cycle record the
                # dispatch layer does rather than an empty one.
                cycle_sessions=store_cycle_sessions(
                    state_dir,
                    since=plan["cycle"]["start"],
                    before=window.as_of.date().isoformat(),
                ),
            )

            self.assertEqual("passed", old_report["status"], old_report)
            old_context = dict(old_report["context"])
            self.assertIsNone(old_context.pop("strength_execution"))
            self.assertIsNone(old_context.pop("recovery_signals"))
            old_unknowns = list(old_context.pop("unknowns"))

            self.assertEqual(old_unknowns, new_unknowns)
            self.assertEqual(old_context, new_context)


class RecoverySignalsEvidenceGroupTests(unittest.TestCase):
    """source_personal_os.fetch_recovery_signals (archived issue #37 slice 2): a second
    standalone optional evidence group sharing --health-db with strength_execution,
    merging recovery_daily + daily_metrics per date. See
    StrengthExecutionEvidenceGroupTests.test_unconfigured_leaves_rest_of_context_unchanged_vs_a_build_without_the_feature
    for the shared unconfigured-control coverage spanning both groups."""

    def test_fixture_b_regression_carries_per_day_readiness_and_load_truth(self):
        # #39 Fixture B: 2026-08-08 dogfood -- a bench-press session failed (3 of 5
        # sets) on the week's Body Battery low and stress high, readiness 56, the day
        # after acute_load peaked at 478 on 2026-08-07. Anonymized-in-shape replay of
        # the real incident data -- this is the deterministic precondition for the
        # coach to read that failure against recovery state instead of capacity.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            _create_health_db(
                db_path,
                recovery_daily_garmin=[
                    {"date": "2026-08-05", "hrv_status": "NONE", "acute_load": 300.0},
                    {"date": "2026-08-06", "hrv_status": "NONE", "acute_load": 350.0},
                    {
                        "date": "2026-08-07", "readiness_score": 50.0, "readiness_level": "LOW",
                        "hrv_status": "NONE", "hrv_7d_avg_ms": 78.0, "acute_load": 478.0,
                        "recovery_time_sec": 720.0,
                    },
                    {
                        "date": "2026-08-08", "readiness_score": 56.0, "readiness_level": "MODERATE",
                        "hrv_status": "NONE", "hrv_7d_avg_ms": 80.0, "acute_load": 409.0,
                        "recovery_time_sec": 682.0,
                    },
                ],
                daily_metrics_garmin=[
                    {"date": "2026-08-07", "metric": "body_battery_high", "value": 92.0},
                    {"date": "2026-08-07", "metric": "body_battery_low", "value": 71.0},
                    {"date": "2026-08-07", "metric": "avg_stress", "value": 15.0},
                    {"date": "2026-08-08", "metric": "body_battery_high", "value": 100.0},
                    {"date": "2026-08-08", "metric": "body_battery_low", "value": 55.0},
                    {"date": "2026-08-08", "metric": "avg_stress", "value": 18.0},
                ],
            )
            window = _recovery_window(dt.date(2026, 8, 2), dt.date(2026, 8, 8))

            group = source_personal_os.fetch_recovery_signals(db_path, window)

            self.assertEqual("personal-os:recovery_daily+daily_metrics", group["source"])
            self.assertEqual(
                ["2026-08-08", "2026-08-07", "2026-08-06", "2026-08-05"],
                [day["date"] for day in group["days"]],
            )
            by_date = {day["date"]: day for day in group["days"]}
            # The 2026-08-08 failed lift: readiness, Body Battery low, and stress all
            # land on the same day row as the session that failed.
            self.assertEqual(56.0, by_date["2026-08-08"]["readiness_score"])
            self.assertEqual(55.0, by_date["2026-08-08"]["body_battery_low"])
            self.assertEqual(18.0, by_date["2026-08-08"]["avg_stress"])
            # The day before: acute_load at its week peak.
            self.assertEqual(478.0, by_date["2026-08-07"]["acute_load"])

    def test_date_present_in_only_one_table_still_yields_a_day_with_nulls_for_the_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            _create_health_db(
                db_path,
                recovery_daily_garmin=[
                    {"date": "2026-08-03", "readiness_score": 60.0, "readiness_level": "HIGH"},
                ],
                daily_metrics_garmin=[
                    {"date": "2026-08-05", "metric": "avg_stress", "value": 20.0},
                ],
            )
            window = _recovery_window(dt.date(2026, 8, 1), dt.date(2026, 8, 7))

            group = source_personal_os.fetch_recovery_signals(db_path, window)

            self.assertEqual(["2026-08-05", "2026-08-03"], [day["date"] for day in group["days"]])
            by_date = {day["date"]: day for day in group["days"]}

            recovery_only = by_date["2026-08-03"]
            self.assertEqual(60.0, recovery_only["readiness_score"])
            self.assertIsNone(recovery_only["avg_stress"])
            self.assertIsNone(recovery_only["body_battery_high"])
            self.assertIsNone(recovery_only["body_battery_low"])

            metrics_only = by_date["2026-08-05"]
            self.assertEqual(20.0, metrics_only["avg_stress"])
            self.assertIsNone(metrics_only["readiness_score"])
            self.assertIsNone(metrics_only["acute_load"])

    def test_null_columns_stay_null_and_hrv_status_none_string_is_verbatim(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            _create_health_db(
                db_path,
                recovery_daily_garmin=[{"date": "2026-08-04", "hrv_status": "NONE"}],
            )
            window = _recovery_window(dt.date(2026, 8, 1), dt.date(2026, 8, 7))

            group = source_personal_os.fetch_recovery_signals(db_path, window)

            self.assertEqual(1, len(group["days"]))
            day = group["days"][0]
            # 'NONE' is Garmin's own "still learning this athlete's baseline" reading
            # -- real information, never coerced to null.
            self.assertEqual("NONE", day["hrv_status"])
            self.assertIsNone(day["readiness_score"])
            self.assertIsNone(day["readiness_level"])
            self.assertIsNone(day["hrv_7d_avg_ms"])
            self.assertIsNone(day["acute_load"])
            self.assertIsNone(day["recovery_time_sec"])
            self.assertIsNone(day["body_battery_high"])
            self.assertIsNone(day["body_battery_low"])
            self.assertIsNone(day["avg_stress"])

    def test_row_before_window_start_is_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            _create_health_db(
                db_path,
                # window_start below is 2026-08-02, so this row sits one day earlier.
                recovery_daily_garmin=[{"date": "2026-08-01", "readiness_score": 70.0}],
            )
            window = _recovery_window(dt.date(2026, 8, 2), dt.date(2026, 8, 8))

            group = source_personal_os.fetch_recovery_signals(db_path, window)

            self.assertEqual([], group["days"])

    def test_empty_window_yields_empty_days_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            _create_health_db(db_path)  # recovery_daily/daily_metrics exist; zero matching rows

            window = _recovery_window(dt.date(2026, 8, 2), dt.date(2026, 8, 8))
            group = source_personal_os.fetch_recovery_signals(db_path, window)

            self.assertEqual([], group["days"])
            self.assertEqual("2026-08-02", group["window_start"])
            self.assertEqual("2026-08-08", group["window_end"])

    def test_all_null_database_row_is_not_presented_as_an_observed_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "health.db"
            _create_health_db(
                db_path,
                recovery_daily_garmin=[{"date": "2026-08-04"}],
            )
            window = _recovery_window(dt.date(2026, 8, 1), dt.date(2026, 8, 7))

            group = source_personal_os.fetch_recovery_signals(db_path, window)

            self.assertEqual([], group["days"])

    def test_missing_file_raises_context_build_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.db"
            window = _recovery_window(dt.date(2026, 8, 2), dt.date(2026, 8, 8))
            with self.assertRaisesRegex(ContextBuildError, "not found"):
                source_personal_os.fetch_recovery_signals(missing, window)

    def test_configured_but_recovery_daily_table_missing_raises_context_build_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "no-recovery-daily.db"
            connection = sqlite3.connect(db_path)
            # daily_metrics alone exists -- recovery_daily is the one missing table,
            # proving the "OR" in "missing recovery_daily OR daily_metrics" fails loud
            # on either table alone, not only when both are absent.
            connection.execute(
                "CREATE TABLE daily_metrics (date TEXT, source TEXT, metric TEXT, "
                "value REAL, unit TEXT, ingested_at TEXT)"
            )
            connection.commit()
            connection.close()

            window = _recovery_window(dt.date(2026, 8, 2), dt.date(2026, 8, 8))
            with self.assertRaisesRegex(ContextBuildError, "missing required tables"):
                source_personal_os.fetch_recovery_signals(db_path, window)


def _plan_session(
    session_id: str,
    *,
    sport: str = "running",
    scheduled_date: str = "2026-08-10",
    adaptation: str = "threshold",
    body_stress: str = "lower",
    cost: str = "hard",
    planned_minutes: int | None = 42,
    external_id: str | None = None,
    delivery_state: str = "not_published",
) -> dict[str, Any]:
    """The subset of a PlanState session's fields that ``_match_actuals_to_plan``
    actually reads (session_id, scheduled_date, sport, planned_minutes, adaptation,
    body_stress, cost, execution) -- deliberately not a full
    contracts/plan-state.schema.json session, since these fixtures exercise the matcher
    directly rather than round-tripping through ``validate_plan_state``."""
    return {
        "session_id": session_id,
        "sport": sport,
        "scheduled_date": scheduled_date,
        "adaptation": adaptation,
        "body_stress": body_stress,
        "cost": cost,
        "planned_minutes": planned_minutes,
        "execution": {"external_id": external_id, "delivery_state": delivery_state},
    }


def _delivered_session(session_id: str, **kwargs: Any) -> dict[str, Any]:
    """A session the product itself delivered: the ownership evidence the "owned"
    attachment tier rests on."""
    kwargs.setdefault("external_id", f"event-{session_id}")
    return _plan_session(session_id, delivery_state="intervals_accepted", **kwargs)


def _actual_fixture(
    activity_id: str,
    *,
    date: str = "2026-08-10",
    sport: str = "running",
    duration_minutes: int | None = 30,
    adaptation: str = "aerobic_base",
    body_stress: str | None = "lower",
    cost: str | None = "easy",
    paired_event_id: str | None = None,
) -> dict[str, Any]:
    """The subset of a ``recent_actuals`` entry that ``_match_actuals_to_plan`` reads or
    overwrites, in the exact pre-matching shape a source module hands to
    ``assemble_context``: unmatched, carrying whatever classification the domain already
    derived from average pace (see ``context_core._classify_running``)."""
    return {
        "activity_id": activity_id,
        "date": date,
        "sport": sport,
        "paired_event_id": paired_event_id,
        "planned_session_id": None,
        "match_confidence": "unmatched",
        "adaptation": adaptation,
        "body_stress": body_stress,
        "cost": cost,
        "duration_minutes": duration_minutes,
        "completion": "completed",
    }


class PlannedActualMatchingTests(unittest.TestCase):
    """Provider identity and unambiguous calendar evidence are distinct."""

    def test_unique_same_day_candidate_attaches_without_provider_pairing(self):
        plan_sessions = [
            _plan_session(
                "run-test-01",
                scheduled_date="2026-08-10",
                sport="running",
                adaptation="threshold",
                body_stress="lower",
                cost="hard",
                planned_minutes=42,
            )
        ]
        actuals = [
            _actual_fixture(
                "act-1",
                date="2026-08-10",
                sport="running",
                duration_minutes=42,
                adaptation="aerobic_base",
                body_stress="lower",
                cost="easy",
            )
        ]
        result = context_core._match_actuals_to_plan(actuals, plan_sessions)

        self.assertEqual(1, len(result))
        matched = result[0]
        self.assertEqual("run-test-01", matched["planned_session_id"])
        self.assertEqual("same_day", matched["match_confidence"])
        self.assertEqual("aerobic_base", matched["adaptation"])
        self.assertEqual("easy", matched["cost"])
        self.assertEqual("lower", matched["body_stress"])
        # The input list itself must never be mutated in place.
        self.assertEqual("unmatched", actuals[0]["match_confidence"])
        self.assertIsNone(actuals[0]["planned_session_id"])

    def test_paired_event_identity_matches_even_on_a_moved_date(self):
        plan_sessions = [
            _plan_session(
                "run-test-01",
                scheduled_date="2026-08-10",
                adaptation="threshold",
                cost="hard",
                external_id="event-123",
            )
        ]
        actuals = [
            _actual_fixture(
                "act-1",
                date="2026-08-11",
                paired_event_id="event-123",
            )
        ]

        matched = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("run-test-01", matched["planned_session_id"])
        self.assertEqual("matched", matched["match_confidence"])
        self.assertEqual("threshold", matched["adaptation"])
        self.assertEqual("hard", matched["cost"])

    def test_moved_identity_claim_resolves_before_same_day_probable_candidate(self):
        plan_sessions = [
            _plan_session(
                "run-test-01",
                scheduled_date="2026-08-10",
                external_id="event-123",
            )
        ]
        actuals = [
            _actual_fixture("calendar-only", date="2026-08-10", duration_minutes=42),
            _actual_fixture(
                "identity",
                date="2026-08-11",
                duration_minutes=60,
                paired_event_id="event-123",
            ),
        ]

        result = context_core._match_actuals_to_plan(actuals, plan_sessions)
        by_id = {actual["activity_id"]: actual for actual in result}

        self.assertEqual("matched", by_id["identity"]["match_confidence"])
        self.assertEqual("run-test-01", by_id["identity"]["planned_session_id"])
        self.assertEqual("unmatched", by_id["calendar-only"]["match_confidence"])

    def test_duplicate_provider_identity_is_never_auto_matched(self):
        plan_sessions = [
            _plan_session(
                "run-test-01",
                scheduled_date="2026-08-10",
                external_id="event-123",
            )
        ]
        actuals = [
            _actual_fixture("identity-a", date="2026-08-11", paired_event_id="event-123"),
            _actual_fixture("identity-b", date="2026-08-12", paired_event_id="event-123"),
        ]

        result = context_core._match_actuals_to_plan(actuals, plan_sessions)

        self.assertTrue(all(actual["match_confidence"] != "matched" for actual in result))

    def test_multiple_candidates_pick_closest_duration_as_probable(self):
        plan_sessions = [
            _plan_session(
                "run-a", scheduled_date="2026-08-10", planned_minutes=30, adaptation="aerobic_base", cost="easy"
            ),
            _plan_session(
                "run-b", scheduled_date="2026-08-10", planned_minutes=50, adaptation="threshold", cost="hard"
            ),
        ]
        # 48 minutes is 18 away from run-a's 30 but only 2 away from run-b's 50.
        actuals = [_actual_fixture("act-1", date="2026-08-10", duration_minutes=48)]
        result = context_core._match_actuals_to_plan(actuals, plan_sessions)

        matched = result[0]
        self.assertEqual("run-b", matched["planned_session_id"])
        self.assertEqual("probable", matched["match_confidence"])
        self.assertEqual("aerobic_base", matched["adaptation"])
        self.assertEqual("easy", matched["cost"])

    def test_no_candidate_stays_unmatched_and_keeps_derived_classification(self):
        # Only a strength session exists that day -- the running actual has zero
        # same-date/same-sport candidates.
        plan_sessions = [_plan_session("strength-x", scheduled_date="2026-08-10", sport="strength", planned_minutes=60)]
        actuals = [
            _actual_fixture(
                "act-1",
                date="2026-08-10",
                sport="running",
                duration_minutes=30,
                adaptation="aerobic_base",
                body_stress="lower",
                cost="easy",
            )
        ]
        result = context_core._match_actuals_to_plan(actuals, plan_sessions)

        unmatched = result[0]
        self.assertIsNone(unmatched["planned_session_id"])
        self.assertEqual("unmatched", unmatched["match_confidence"])
        # Never overwritten -- with no plan session to link to, the only classification
        # left is the speed-derived guess the domain already computed.
        self.assertEqual("aerobic_base", unmatched["adaptation"])
        self.assertEqual("easy", unmatched["cost"])

    def test_planned_session_claimed_by_at_most_one_actual(self):
        plan_sessions = [
            _plan_session("run-only", scheduled_date="2026-08-10", planned_minutes=40, adaptation="threshold", cost="hard")
        ]
        # Listed farther-duration-match first on purpose: the winner must be decided by
        # duration closeness, never by input-list order.
        actuals = [
            _actual_fixture("act-far", date="2026-08-10", duration_minutes=70, adaptation="aerobic_base", cost="easy"),
            _actual_fixture("act-close", date="2026-08-10", duration_minutes=42, adaptation="aerobic_base", cost="easy"),
        ]
        result = context_core._match_actuals_to_plan(actuals, plan_sessions)
        by_id = {a["activity_id"]: a for a in result}

        self.assertEqual("run-only", by_id["act-close"]["planned_session_id"])
        self.assertEqual("probable", by_id["act-close"]["match_confidence"])
        self.assertEqual("aerobic_base", by_id["act-close"]["adaptation"])

        self.assertIsNone(by_id["act-far"]["planned_session_id"])
        self.assertEqual("unmatched", by_id["act-far"]["match_confidence"])
        self.assertEqual("aerobic_base", by_id["act-far"]["adaptation"])  # untouched, never double-claimed

        # Output order must still mirror input (oldest-to-newest) regardless of which
        # one won the claim.
        self.assertEqual(["act-far", "act-close"], [a["activity_id"] for a in result])

    def test_large_duration_gap_does_not_become_an_identity_claim(self):
        plan_sessions = [
            _plan_session("run-test-01", scheduled_date="2026-08-10", planned_minutes=42, adaptation="threshold", cost="hard")
        ]
        # 150 actual minutes against a 42-minute plan is a 3.6x ratio -- past anything a
        # warmup/cooldown or a cut-short session could explain.
        actuals = [
            _actual_fixture("act-1", date="2026-08-10", duration_minutes=150, adaptation="aerobic_base", cost="easy")
        ]
        result = context_core._match_actuals_to_plan(actuals, plan_sessions)

        attached = result[0]
        self.assertEqual("run-test-01", attached["planned_session_id"])
        self.assertEqual("same_day", attached["match_confidence"])
        self.assertIsNone(attached["paired_event_id"])
        self.assertEqual("aerobic_base", attached["adaptation"])

    def test_large_duration_gap_among_many_still_only_selects_a_probable_candidate(self):
        plan_sessions = [
            _plan_session("run-a", scheduled_date="2026-08-10", planned_minutes=20),
            _plan_session("run-b", scheduled_date="2026-08-10", planned_minutes=25),
        ]
        # Duration chooses which candidate to show a human; it never upgrades identity.
        actuals = [
            _actual_fixture("act-1", date="2026-08-10", duration_minutes=120, adaptation="aerobic_base", cost="easy")
        ]
        result = context_core._match_actuals_to_plan(actuals, plan_sessions)

        probable = result[0]
        self.assertEqual("run-b", probable["planned_session_id"])
        self.assertEqual("probable", probable["match_confidence"])


class OwnershipBackedAttachmentTests(unittest.TestCase):
    """The "owned" tier: the athlete trained the session the product delivered, without
    entering it from the calendar item.

    Every case here is one the provider left unpaired. What the tier may conclude is
    exactly "this session was trained, and this is the activity" -- never how well, which
    the coach reads from the activity's own numbers.
    """

    def test_delivered_session_on_an_unambiguous_day_is_attached(self):
        # The real 2026-08-10 case: the product delivered the test, the watch executed
        # it, and Intervals recorded no pairing at all.
        plan_sessions = [
            _delivered_session(
                "run-test-01",
                scheduled_date="2026-08-10",
                adaptation="threshold",
                cost="hard",
                planned_minutes=42,
            )
        ]
        actuals = [
            _actual_fixture(
                "act-1",
                date="2026-08-10",
                duration_minutes=42,
                adaptation="aerobic_base",
                cost="easy",
            )
        ]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("run-test-01", attached["planned_session_id"])
        self.assertEqual("owned", attached["match_confidence"])
        # Attachment carries the plan's own classification for the same reason a provider
        # identity does: average pace mislabels a test whose warmup and cooldown drag it
        # toward "easy", and that mislabel is what the coach would otherwise read.
        self.assertEqual("threshold", attached["adaptation"])
        self.assertEqual("hard", attached["cost"])

    def test_strength_session_started_outside_the_calendar_item_is_attached(self):
        # The real 2026-08-12 case: strength reaches the calendar as a description, so
        # there is no structured workout for the watch to pair against, ever.
        plan_sessions = [
            _delivered_session(
                "strength-wed-01",
                sport="strength",
                scheduled_date="2026-08-12",
                adaptation="strength",
                body_stress="full",
                cost="hard",
                planned_minutes=60,
            )
        ]
        actuals = [
            # The shape a source module now hands over for a lift: sport and adaptation
            # stated, region and cost left null because the activity record says neither
            # (issue #256).
            _actual_fixture(
                "act-1",
                date="2026-08-12",
                sport="strength",
                duration_minutes=55,
                adaptation="strength",
                body_stress=None,
                cost=None,
            )
        ]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("strength-wed-01", attached["planned_session_id"])
        self.assertEqual("owned", attached["match_confidence"])
        # Nulling the unmatched case must not reach the matched one: once a lift is
        # linked to a session the coach authored, that session already says what it was
        # for and what it should cost, and those are the values the row carries.
        self.assertEqual("full", attached["body_stress"])
        self.assertEqual("hard", attached["cost"])
        self.assertEqual("strength", attached["adaptation"])

    def test_training_past_the_prescription_is_still_that_session(self):
        plan_sessions = [_delivered_session("run-easy-01", planned_minutes=30, adaptation="aerobic_base", cost="easy")]
        actuals = [_actual_fixture("act-1", duration_minutes=44, adaptation="aerobic_base", cost="easy")]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("owned", attached["match_confidence"])

    def test_second_activity_of_that_sport_that_day_keeps_both_probable(self):
        # The harmful case this tier must refuse: an extra run on the day of a planned
        # run makes "which one was the session" a question ownership cannot answer.
        plan_sessions = [_delivered_session("run-quality-01", planned_minutes=55)]
        actuals = [
            _actual_fixture("planned-ish", duration_minutes=52),
            _actual_fixture("commute", duration_minutes=25),
        ]

        result = context_core._match_actuals_to_plan(actuals, plan_sessions)

        self.assertTrue(all(actual["match_confidence"] != "owned" for actual in result))
        self.assertEqual({"probable", "unmatched"}, {actual["match_confidence"] for actual in result})

    def test_second_planned_session_of_that_sport_that_day_stays_probable(self):
        plan_sessions = [
            _delivered_session("run-am-01", planned_minutes=40),
            _delivered_session("run-pm-01", planned_minutes=40),
        ]
        actuals = [_actual_fixture("act-1", duration_minutes=40)]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("probable", attached["match_confidence"])

    def test_session_the_product_never_delivered_still_matches_on_a_unique_day(self):
        plan_sessions = [
            _plan_session("strength-tue-01", sport="strength", planned_minutes=65, adaptation="strength")
        ]
        actuals = [_actual_fixture("act-1", sport="strength", duration_minutes=60, adaptation="strength")]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("same_day", attached["match_confidence"])

    def test_duration_far_short_of_the_prescription_still_matches_on_a_unique_day(self):
        plan_sessions = [_delivered_session("run-quality-01", planned_minutes=55)]
        actuals = [_actual_fixture("act-1", duration_minutes=15)]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("same_day", attached["match_confidence"])

    def test_duration_far_beyond_the_prescription_still_matches_on_a_unique_day(self):
        plan_sessions = [_delivered_session("run-easy-01", planned_minutes=30)]
        actuals = [_actual_fixture("act-1", duration_minutes=130)]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("same_day", attached["match_confidence"])

    def test_unreported_duration_stays_unknown_on_a_unique_match(self):
        plan_sessions = [_delivered_session("run-easy-01", planned_minutes=30)]
        actuals = [_actual_fixture("act-1", duration_minutes=None)]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("same_day", attached["match_confidence"])
        self.assertIsNone(attached["duration_minutes"])

    def test_activity_the_provider_paired_elsewhere_stays_probable(self):
        # A pairing that does not name our event is contrary evidence, not silence.
        plan_sessions = [_delivered_session("run-easy-01", planned_minutes=30)]
        actuals = [_actual_fixture("act-1", duration_minutes=30, paired_event_id="event-someone-elses")]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("probable", attached["match_confidence"])

    def test_a_different_sport_never_attaches_to_the_planned_session(self):
        # Planned a run, lifted instead: a plan conflict the coach resolves, not a match.
        plan_sessions = [_delivered_session("run-easy-01", planned_minutes=30)]
        actuals = [_actual_fixture("act-1", sport="strength", duration_minutes=30, adaptation="strength")]

        attached = context_core._match_actuals_to_plan(actuals, plan_sessions)[0]

        self.assertEqual("unmatched", attached["match_confidence"])
        self.assertIsNone(attached["planned_session_id"])
        self.assertEqual("strength", attached["adaptation"])

    def test_provider_identity_still_wins_over_ownership(self):
        plan_sessions = [
            _delivered_session("run-a", scheduled_date="2026-08-10", external_id="event-123", planned_minutes=40),
            _delivered_session("run-b", scheduled_date="2026-08-11", external_id="event-456", planned_minutes=40),
        ]
        actuals = [
            _actual_fixture("act-1", date="2026-08-10", duration_minutes=40),
            _actual_fixture("act-2", date="2026-08-11", duration_minutes=40, paired_event_id="event-456"),
        ]

        by_id = {
            actual["activity_id"]: actual
            for actual in context_core._match_actuals_to_plan(actuals, plan_sessions)
        }

        self.assertEqual("matched", by_id["act-2"]["match_confidence"])
        self.assertEqual("run-b", by_id["act-2"]["planned_session_id"])
        self.assertEqual("owned", by_id["act-1"]["match_confidence"])
        self.assertEqual("run-a", by_id["act-1"]["planned_session_id"])


class AthleteEvidenceInContextTests(unittest.TestCase):
    """Stored athlete statements reaching the context they were made for (#28, #47).

    Two separate wirings share this class because they share a file and a read: what the
    athlete said about their week reaches ``constraints``, and what they said they lifted
    reaches ``strength_execution`` -- but only where no local strength log exists at all.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.state_dir = self.tmp_path / "state"
        init_store(self.state_dir, _make_plan())
        self.db_path = self.tmp_path / "health.db"
        _create_health_db(self.db_path)

    def _build_without_local_health_db(self, **overrides: Any) -> dict[str, Any]:
        """A build where the two optional local groups do not apply -- the hosted shape."""
        with mock.patch.dict(os.environ, {}, clear=False):
            for name in source_personal_os.HEALTH_DB_ENV_VARS:
                os.environ.pop(name, None)
            return _build(db_path=self.db_path, state_dir=self.state_dir, **overrides)

    def _record_availability(self, **kwargs: Any) -> None:
        athlete_evidence.record_availability(
            self.state_dir, timezone_name=DEFAULT_TIMEZONE, now=NOW, **kwargs
        )

    # -- profile -----------------------------------------------------------------------

    def test_a_stated_profile_is_visible_in_the_context_it_was_stated_for(self):
        athlete_evidence.record_profile(
            self.state_dir, timezone="Europe/Berlin", language="en", now=NOW
        )

        report = self._build_without_local_health_db()

        self.assertEqual("passed", report["status"], report)
        self.assertEqual(
            {"timezone": "Europe/Berlin", "language": "en"},
            {
                key: report["context"]["athlete_profile"][key]
                for key in ("timezone", "language")
            },
        )

    def test_an_athlete_who_stated_no_profile_is_visibly_the_one_to_ask(self):
        report = self._build_without_local_health_db()

        # Null rather than the defaults standing in for it: the coach has to be able to
        # tell "they said Asia/Taipei" from "nobody ever said".
        self.assertIsNone(report["context"]["athlete_profile"])
        self.assertEqual(DEFAULT_TIMEZONE, report["context"]["timezone"])

    def test_half_a_profile_reads_as_half_a_profile(self):
        athlete_evidence.record_profile(self.state_dir, language="en", now=NOW)

        report = self._build_without_local_health_db()

        profile = report["context"]["athlete_profile"]
        self.assertEqual("en", profile["language"])
        self.assertIsNone(profile["timezone"])

    # -- availability ------------------------------------------------------------------

    def test_a_stored_week_answers_a_request_that_states_no_days(self):
        self._record_availability(
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            week={"week_start": "2026-01-05", "only_days": ["tue", "thu", "sat"]},
        )

        report = self._build_without_local_health_db(available_days=[])

        self.assertEqual("passed", report["status"], report)
        constraints = report["context"]["constraints"]
        self.assertEqual(["tue", "thu", "sat"], constraints["available_days"])
        # "Only Tue/Thu/Sat" is also a statement about the normal days it leaves out.
        self.assertEqual(["mon", "wed", "fri"], constraints["unavailable_days"])
        self.assertEqual("athlete_evidence", constraints["availability_source"])
        # Availability is confirmed -- by a statement made in an earlier conversation,
        # which is the entire point of storing it.
        self.assertNotIn("available_days_not_confirmed", report["context"]["unknowns"])

    def test_one_lost_day_leaves_the_rest_of_the_normal_week_standing(self):
        """The sentence this whole design exists for: "Wednesday's gone this week".

        With Mon/Wed/Fri standing, it has to reach the coach as Mon/Fri -- not as an
        empty week that sends the coach back to ask about days the athlete never raised.
        """
        self._record_availability(recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]})
        self._record_availability(week={"unavailable_days": ["wed"]})

        report = self._build_without_local_health_db(available_days=[])

        constraints = report["context"]["constraints"]
        self.assertEqual(["mon", "fri"], constraints["available_days"])
        self.assertEqual(["wed"], constraints["unavailable_days"])
        self.assertEqual("athlete_evidence", constraints["availability_source"])
        self.assertNotIn("available_days_not_confirmed", report["context"]["unknowns"])

    def test_this_turns_request_outranks_the_stored_statement(self):
        self._record_availability(recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]})

        report = self._build_without_local_health_db(available_days=["tue", "sat"])

        constraints = report["context"]["constraints"]
        self.assertEqual(["tue", "sat"], constraints["available_days"])
        self.assertEqual("request", constraints["availability_source"])

    def test_a_lost_day_is_carried_without_confirming_the_others(self):
        # No recurring week on record, so "not Wednesday" is genuinely all that is known.
        self._record_availability(week={"week_start": "2026-01-05", "unavailable_days": ["wed"]})

        report = self._build_without_local_health_db(available_days=[])

        constraints = report["context"]["constraints"]
        self.assertEqual(["wed"], constraints["unavailable_days"])
        self.assertEqual([], constraints["available_days"])
        self.assertEqual("athlete_evidence", constraints["availability_source"])
        # "Not Wednesday" says nothing about Monday, so availability is still unconfirmed.
        self.assertIn("available_days_not_confirmed", report["context"]["unknowns"])

    def test_an_athlete_who_stated_nothing_reads_exactly_as_before(self):
        report = self._build_without_local_health_db(available_days=[])

        constraints = report["context"]["constraints"]
        self.assertEqual([], constraints["available_days"])
        self.assertEqual([], constraints["unavailable_days"])
        self.assertIsNone(constraints["availability_source"])
        self.assertIn("available_days_not_confirmed", report["context"]["unknowns"])

    # -- athlete-reported strength -----------------------------------------------------

    def _record_lift(self, **overrides: Any) -> None:
        payload: dict[str, Any] = {
            "date": "2026-01-07",
            "exercise": "bench press",
            "category": "chest",
            "sets": [{"set": 1, "weight_kg": 65, "reps": 4}],
        }
        payload.update(overrides)
        athlete_evidence.record_strength_report(
            self.state_dir, timezone_name=DEFAULT_TIMEZONE, now=NOW, **payload
        )

    def test_reported_lifts_fill_the_group_when_no_local_strength_log_exists(self):
        self._record_lift()

        report = self._build_without_local_health_db(use_local_health_db=False)

        self.assertEqual("passed", report["status"], report)
        context = report["context"]
        group = context["strength_execution"]
        self.assertEqual("athlete_reported", group["source"])
        self.assertEqual(
            [("2026-01-07", "bench press")],
            [(item["date"], item["exercise"]) for item in group["sessions"]],
        )
        self.assertEqual(
            {"set": 1, "weight_kg": 65, "assist_kg": None, "reps": 4, "rpe": None},
            group["sessions"][0]["sets"][0],
        )
        # The group is present, so the note saying it is not is gone.
        self.assertFalse(
            [note for note in context["unknowns"] if note.startswith("strength_execution:")],
            context["unknowns"],
        )
        self.assertEqual("passed", validate_coach_context(context)["status"])

    def test_nothing_reported_still_reads_as_the_ordinary_unknown(self):
        report = self._build_without_local_health_db(use_local_health_db=False)

        self.assertIsNone(report["context"]["strength_execution"])
        self.assertIn(
            "strength_execution: no local strength log configured; recent lift "
            "execution unverified",
            report["context"]["unknowns"],
        )

    def test_a_word_no_baseline_names_is_said_beside_the_unobserved_baselines(self):
        """Issue #238's second layer: the report sits under 輔助引體, the baseline under
        pull-up, and no alias joins them. The context states both lists -- the names
        that met nothing and the baselines nothing met -- and pairs none of them;
        otherwise the movement reads as baseline-less and the baseline as never
        trained, in the same response."""
        self._record_lift(
            exercise="輔助引體",
            category=None,
            sets=[{"set": 1, "assist_kg": 20, "reps": 8}],
        )

        report = self._build_without_local_health_db(use_local_health_db=False)

        self.assertIn(
            "movement_history: 輔助引體 matched no baseline entry by name; baselines "
            "with no observations in this window: back squat, pull-up -- if any pair "
            "names one lift, only the athlete can join them",
            report["context"]["unknowns"],
        )

    def test_two_unanchored_movements_and_a_rotated_out_lift_share_one_line(self):
        """The ordinary week, not a naming problem: back squat trained, pull-up simply
        not this window, plus two accessory movements no baseline names. One line
        states both lists; nothing pairs 側平舉 with pull-up -- that reading, and its
        rejection, belong to the athlete and coach."""
        self._record_lift(exercise="back squat", sets=[{"set": 1, "weight_kg": 70, "reps": 6}])
        self._record_lift(
            exercise="側平舉",
            category=None,
            sets=[{"set": 1, "weight_kg": 8, "reps": 12}],
        )
        self._record_lift(
            exercise="農夫走路",
            category=None,
            sets=[{"set": 1, "weight_kg": 24, "reps": 1}],
        )

        report = self._build_without_local_health_db(use_local_health_db=False)

        notes = [
            note
            for note in report["context"]["unknowns"]
            if note.startswith("movement_history:") and "matched no baseline" in note
        ]
        self.assertEqual(1, len(notes), report["context"]["unknowns"])
        self.assertIn("側平舉, 農夫走路 matched no baseline entry by name", notes[0])
        self.assertIn("baselines with no observations in this window: pull-up", notes[0])

    def test_accessory_work_beside_fully_observed_baselines_is_not_noise(self):
        """The same unanchored movement stays unsaid when every baseline already has
        evidence anchored to it: there is no zero-observation row it could be, and a
        line on every accessory movement would be paid for on every turn."""
        self._record_lift(exercise="back squat", sets=[{"set": 1, "weight_kg": 70, "reps": 6}])
        self._record_lift(
            exercise="pull-up",
            category=None,
            sets=[{"set": 1, "assist_kg": 15, "reps": 8}],
        )
        self._record_lift(
            exercise="側平舉",
            category=None,
            sets=[{"set": 1, "weight_kg": 8, "reps": 12}],
        )

        report = self._build_without_local_health_db(use_local_health_db=False)

        context = report["context"]
        self.assertIn(
            "側平舉", [m["exercise"] for m in context["movement_history"]["movements"]]
        )
        self.assertFalse(
            [
                note
                for note in context["unknowns"]
                if note.startswith("movement_history:") and "matched no baseline" in note
            ],
            context["unknowns"],
        )

    def test_hosted_builder_accepts_validated_request_scoped_recovery_values(self):
        group = {
            "source": "client-uploaded:test-adapter",
            "window_start": "2026-01-02",
            "window_end": "2026-01-08",
            "days": [
                {
                    "date": "2026-01-08",
                    "readiness_score": 60.0,
                    "readiness_level": "MODERATE",
                    "hrv_status": "BALANCED",
                    "hrv_7d_avg_ms": 70.0,
                    "acute_load": 300.0,
                    "recovery_time_sec": 0.0,
                    "body_battery_high": 80.0,
                    "body_battery_low": 30.0,
                    "avg_stress": 20.0,
                }
            ],
        }

        report = self._build_without_local_health_db(
            use_local_health_db=False,
            provided_recovery_signals=group,
        )

        self.assertEqual("passed", report["status"], report)
        # The rows arrive untouched; the envelope names the cycle window rather than the
        # upload's own seven days, because since issue #364 this group can hold both
        # origins at once and the span it names has to be the one that was read over.
        carried = report["context"]["recovery_signals"]
        self.assertEqual(group["days"], carried["days"])
        self.assertEqual(group["source"], carried["source"])
        self.assertEqual("2026-01-08", carried["window_end"])
        self.assertFalse(
            [
                note
                for note in report["context"]["unknowns"]
                if note.startswith("recovery_signals:")
            ]
        )

    def test_provided_recovery_and_local_health_db_mode_fail_closed(self):
        with self.assertRaisesRegex(ContextBuildError, "contradict"):
            self._build_without_local_health_db(
                provided_recovery_signals={
                    "source": "client-uploaded:test",
                    "window_start": "2026-01-02",
                    "window_end": "2026-01-08",
                    "days": [],
                }
            )

    def test_a_configured_health_db_is_never_displaced_by_a_recollection(self):
        self._record_lift()
        logged_db = self.tmp_path / "health-with-strength.db"
        _create_health_db(
            logged_db,
            strength_log=[
                {
                    "date": "2026-01-07",
                    "category": "chest",
                    "exercise": "bench_press",
                    "set_number": 1,
                    "weight_kg": 60.0,
                    "reps": 5,
                    "created_at": "2026-01-07T19:00:00",
                }
            ],
        )

        report = self._build_without_local_health_db(health_db=logged_db)

        group = report["context"]["strength_execution"]
        # Measured per-set truth wins outright for that movement, and the group says so:
        # a report the log displaced is not in the sessions, so it is not in the source
        # line either.
        self.assertEqual("personal-os:strength_log", group["source"])
        self.assertEqual(1, len(group["sessions"]))
        self.assertEqual([60.0], [item["weight_kg"] for item in group["sessions"][0]["sets"]])
        self.assertEqual("personal-os:strength_log", group["sessions"][0]["source"])

    def _confirm_prescribed(self, **overrides: Any) -> None:
        session: dict[str, Any] = {
            "session_id": "strength-wed-01",
            "sport": "strength",
            "scheduled_date": "2026-01-07",
            "purpose": "胸日",
            "plan": {
                "kind": "movement_list",
                "movements": [
                    {
                        "exercise": "bench press",
                        "display_name": "臥推",
                        "sets": 2,
                        "reps": 5,
                        "load_kg": 65,
                        "assist_kg": None,
                        "load_basis": "measured_baseline",
                    }
                ],
            },
        }
        session.update(overrides)
        athlete_evidence.confirm_prescribed_strength(
            self.state_dir, session=session, timezone_name=DEFAULT_TIMEZONE, now=NOW
        )

    def test_a_confirmed_prescription_reaches_the_group_naming_itself_as_one(self):
        """Issue #76: the athlete's confirmation is evidence, and says which kind it is.

        A coach reading a progression has to be able to tell "I lifted 65" from "I did
        what the plan said", because the second one tells them nothing the plan did not
        already say. Both are the athlete's word; neither is a measurement.
        """
        self._confirm_prescribed()

        report = self._build_without_local_health_db(use_local_health_db=False)

        group = report["context"]["strength_execution"]
        self.assertEqual("prescribed_confirmed", group["source"])
        self.assertEqual("prescribed_confirmed", group["sessions"][0]["source"])
        self.assertEqual(
            [65, 65], [item["weight_kg"] for item in group["sessions"][0]["sets"]]
        )
        self.assertEqual("passed", validate_coach_context(report["context"])["status"])

    def test_a_configured_health_db_is_never_displaced_by_a_confirmation_either(self):
        """The precedence rule does not weaken for the cheaper way of stating a session.

        Confirming a prescription is the least costly evidence to produce, so it is
        exactly the one that must not be able to overwrite a measured record.
        """
        self._confirm_prescribed()
        logged_db = self.tmp_path / "health-with-strength.db"
        _create_health_db(
            logged_db,
            strength_log=[
                {
                    "date": "2026-01-07",
                    "category": "chest",
                    "exercise": "bench_press",
                    "set_number": 1,
                    "weight_kg": 60.0,
                    "reps": 5,
                    "created_at": "2026-01-07T19:00:00",
                }
            ],
        )

        report = self._build_without_local_health_db(health_db=logged_db)

        group = report["context"]["strength_execution"]
        self.assertEqual("personal-os:strength_log", group["source"])
        self.assertEqual(1, len(group["sessions"]))
        # Not merged, not averaged: the measured row stands alone at its own weight.
        self.assertEqual([60.0], [item["weight_kg"] for item in group["sessions"][0]["sets"]])
        self.assertEqual("personal-os:strength_log", group["sessions"][0]["source"])

    def test_both_kinds_of_statement_are_named_when_both_survive_the_merge(self):
        self._record_lift(date="2026-01-06", exercise="squat")
        self._confirm_prescribed()

        report = self._build_without_local_health_db(use_local_health_db=False)

        group = report["context"]["strength_execution"]
        self.assertEqual("athlete_reported+prescribed_confirmed", group["source"])
        self.assertEqual(
            {"bench press": "prescribed_confirmed", "squat": "athlete_reported"},
            {item["exercise"]: item["source"] for item in group["sessions"]},
        )

    def test_a_confirmation_and_the_athletes_word_read_back_as_one_movement(self):
        """The live-account shape issue #238 was filed from, end to end through the
        stored records: confirmPrescribedStrength writes the plan's canonical key,
        the athlete's own report writes their word, and the baseline's display_name
        is what joins them. Anything subtly different about the confirmation's stored
        shape versus a hand-built fixture dict would surface here, not in the unit
        tests that never touch the store."""
        state_dir = self.tmp_path / "state-alias"
        plan = _make_plan()
        plan["athlete_baseline"]["strength_loads"] = [
            {"exercise": "bench press", "display_name": "臥推", "load_kg": 65.0,
             "assist_kg": None, "scheme": "2x5"},
        ]
        init_store(state_dir, plan)
        session: dict[str, Any] = {
            "session_id": "strength-wed-01",
            "sport": "strength",
            "scheduled_date": "2026-01-07",
            "purpose": "胸日",
            "plan": {
                "kind": "movement_list",
                "movements": [
                    {"exercise": "bench press", "display_name": "臥推", "sets": 2,
                     "reps": 5, "load_kg": 65, "assist_kg": None,
                     "load_basis": "measured_baseline"},
                ],
            },
        }
        athlete_evidence.confirm_prescribed_strength(
            state_dir, session=session, timezone_name=DEFAULT_TIMEZONE, now=NOW
        )
        athlete_evidence.record_strength_report(
            state_dir, timezone_name=DEFAULT_TIMEZONE, now=NOW,
            date="2026-01-06", exercise="臥推", category=None,
            sets=[{"set": 1, "weight_kg": 65, "reps": 5}],
        )

        self.state_dir = state_dir
        report = self._build_without_local_health_db(use_local_health_db=False)

        self.assertEqual("passed", report["status"], report)
        movements = report["context"]["movement_history"]["movements"]
        self.assertEqual(1, len(movements))
        movement = movements[0]
        self.assertEqual("bench press", movement["exercise"])
        self.assertEqual("臥推", movement["display_name"])
        self.assertEqual(
            [("2026-01-06", "athlete_reported"), ("2026-01-07", "prescribed_confirmed")],
            [(item["date"], item["source"]) for item in movement["occurrences"]],
        )

    def test_a_movement_the_log_never_saw_is_added_beside_the_ones_it_did(self):
        """The half of the merge a configured health.db used to swallow.

        Before this, a reported lift was read only when no local strength log resolved at
        all -- so on the one machine that has one, the same sentence to the same coach
        vanished. A log holding Monday's squat says nothing about Wednesday's bench, and
        the coach should see both, each labelled with where it came from.
        """
        self._record_lift()
        logged_db = self.tmp_path / "health-partial.db"
        _create_health_db(
            logged_db,
            strength_log=[
                {
                    "date": "2026-01-05",
                    "category": "legs",
                    "exercise": "back_squat",
                    "set_number": 1,
                    "weight_kg": 80.0,
                    "reps": 5,
                    "created_at": "2026-01-05T19:00:00",
                }
            ],
        )

        report = self._build_without_local_health_db(health_db=logged_db)

        group = report["context"]["strength_execution"]
        self.assertEqual("personal-os:strength_log+athlete_reported", group["source"])
        self.assertEqual(
            [("2026-01-07", "bench press", "athlete_reported"),
             ("2026-01-05", "back_squat", "personal-os:strength_log")],
            [(item["date"], item["exercise"], item["source"]) for item in group["sessions"]],
        )
        self.assertEqual("passed", validate_coach_context(report["context"])["status"])

    def test_a_reported_movement_needs_no_category_to_reach_the_coach(self):
        """A null category is the ordinary case, not a damaged record.

        The report used to be dropped on the floor without one, which meant the product
        had to ask the athlete which body part bench press trains before it would keep
        what they said about it.
        """
        self._record_lift(category=None)

        group = self._build_without_local_health_db()["context"]["strength_execution"]

        self.assertEqual(1, len(group["sessions"]))
        self.assertIsNone(group["sessions"][0]["category"])


class ActualSportMappingTests(unittest.TestCase):
    """source_personal_os reads Apple/Garmin prose, so its mapping is substring-based.

    Direct cases for every family the mapping knows, the real provider spellings the
    tokens were chosen for, and the two refusals: a type naming more than one family,
    and a multisport session whose classification as any single leg would silently drop
    the others -- the same silent-drop class the intervals adapter's exact-membership
    vocabulary was built to prevent.
    """

    def _map(self, activity_type):
        return source_personal_os._actual_sport(activity_type)

    def test_each_family_maps_through_its_real_provider_spellings(self):
        for raw, sport in (
            ("running", "running"),
            ("TraditionalStrengthTraining", "strength"),
            ("FunctionalStrengthTraining", "strength"),
            ("IndoorCycling", "cycling"),
            ("Cycling", "cycling"),
            ("Swimming", "swimming"),
            ("PoolSwim", "swimming"),
            ("Hiking", "hiking"),
            ("IndoorRowing", "rowing"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(sport, self._map(raw))

    def test_a_multisport_session_is_unrecognized_not_its_first_leg(self):
        for raw in ("SwimBikeRun", "Triathlon", "Duathlon"):
            with self.subTest(raw=raw):
                self.assertIsNone(self._map(raw))

    def test_a_type_naming_two_families_is_refused_not_resolved_by_order(self):
        self.assertIsNone(self._map("SwimmingAndRunning"))

    def test_unknown_or_missing_types_stay_unrecognized(self):
        self.assertIsNone(self._map("Yoga"))
        self.assertIsNone(self._map(None))
        self.assertIsNone(self._map(123))


class FlagProviderOverlapTests(unittest.TestCase):
    """The overlap flag is computed at assembly, on the reported rows, and nowhere else.

    Unit-level cases for the identity rule and the damaged-row stance; the end-to-end
    behaviour -- a gateway session whose report and provider actual share a day -- is
    pinned in test_gateway's AthleteEvidenceRouteTests.
    """

    def _group(self, rows):
        return {
            "source": "athlete_reported",
            "window_start": "2026-07-01",
            "window_end": "2026-08-11",
            "activities": rows,
        }

    def test_no_group_stays_no_group(self):
        self.assertIsNone(context_core.flag_provider_overlap(None, []))

    def test_every_row_carries_the_flag_false_included(self):
        actuals = [{"date": "2026-08-11", "sport": "running"}]
        flagged = context_core.flag_provider_overlap(
            self._group(
                [
                    {"date": "2026-08-11", "sport": "running"},
                    {"date": "2026-08-11", "sport": "swimming"},
                    {"date": "2026-08-10", "sport": "running"},
                ]
            ),
            actuals,
        )

        self.assertEqual(
            [True, False, False],
            [row["provider_actual_same_day"] for row in flagged["activities"]],
        )

    def test_the_original_group_is_not_mutated(self):
        group = self._group([{"date": "2026-08-11", "sport": "running"}])
        context_core.flag_provider_overlap(group, [{"date": "2026-08-11", "sport": "running"}])

        self.assertNotIn("provider_actual_same_day", group["activities"][0])

    def test_a_row_with_no_date_or_sport_reads_false_not_crash(self):
        flagged = context_core.flag_provider_overlap(
            self._group([{"duration_minutes": 30}]),
            [{"date": "2026-08-11", "sport": "running"}],
        )

        self.assertIs(False, flagged["activities"][0]["provider_actual_same_day"])


if __name__ == "__main__":
    unittest.main()


class StandingStatementContextTests(unittest.TestCase):
    """Issue #164: what the athlete states outlives the cycle, and only they state it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        self.state_dir = self.tmp_path / "state"
        init_store(self.state_dir, _make_plan())
        self.db_path = self.tmp_path / "health.db"
        self._health_db()

    def _health_db(self, workouts: list[dict[str, Any]] = ()) -> None:
        self.db_path.unlink(missing_ok=True)
        _create_health_db(self.db_path, workouts=list(workouts))

    def _context(self) -> dict[str, Any]:
        report = _build(db_path=self.db_path, state_dir=self.state_dir)
        self.assertEqual("passed", report["status"], report["validation"])
        return report["context"]

    def test_nothing_stated_reads_as_null_rather_than_an_empty_answer(self):
        context = self._context()

        # An athlete who has said nothing is the ordinary starting state, and the one to
        # ask -- which an empty group beside a source would read as having been answered.
        self.assertIsNone(context["long_term_goals"])
        self.assertEqual(
            {"days": None, "weekly_hours": None, "sports": None}, context["training_habits"]
        )
        self.assertIsNone(context["athlete_notes"])
        self.assertEqual([], context["constraints"]["week_constraints"])

    def test_a_stated_goal_and_note_reach_the_coach_verbatim(self):
        athlete_evidence.record_long_term_goal(
            self.state_dir, metric="VO2max", target="50", target_date="2027-06-30", now=NOW
        )
        athlete_evidence.record_long_term_goal(
            self.state_dir, metric="體重", target="80 kg", now=NOW
        )
        recorded = athlete_evidence.record_athlete_note(
            self.state_dir, statement="這陣子少練一點，跑量慢慢加", now=NOW
        )["note"]

        context = self._context()

        self.assertEqual(
            {"VO2max": "50", "體重": "80 kg"},
            {goal["metric"]: goal["target"] for goal in context["long_term_goals"]["goals"]},
        )
        self.assertEqual(
            [{"note_id": recorded["note_id"], "statement": "這陣子少練一點，跑量慢慢加",
              "date": "2026-01-08"}],
            context["athlete_notes"]["notes"],
        )
        self.assertIs(False, context["constraints"]["unfit_today"])

    def test_the_habit_slots_reach_the_coach_with_their_basis(self):
        athlete_evidence.record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri", "sat"], "sports": ["running", "strength"]},
            now=NOW,
        )
        athlete_evidence.record_availability(
            self.state_dir,
            recurring={"weekly_hours": {"low": 5, "high": 6}, "basis": "observed_from_training"},
            now=NOW,
        )

        habits = self._context()["training_habits"]

        self.assertEqual(
            {"available_days": ["mon", "wed", "fri", "sat"], "unavailable_days": []},
            habits["days"]["value"],
        )
        self.assertEqual("athlete_stated", habits["days"]["basis"])
        self.assertEqual(["running", "strength"], habits["sports"]["value"])
        self.assertEqual({"low": 5, "high": 6}, habits["weekly_hours"]["value"])
        self.assertEqual("observed_from_training", habits["weekly_hours"]["basis"])

    def test_days_read_from_training_are_not_shown_as_the_athletes_word(self):
        athlete_evidence.record_availability(
            self.state_dir,
            recurring={"basis": "observed_from_training", "available_days": ["tue", "sat"]},
            now=NOW,
        )

        context = _build(
            db_path=self.db_path, state_dir=self.state_dir, available_days=[]
        )["context"]

        self.assertEqual(["tue", "sat"], context["constraints"]["available_days"])
        self.assertEqual(
            "observed_from_training", context["constraints"]["availability_source"]
        )
        self.assertEqual(
            "observed_from_training", context["training_habits"]["days"]["basis"]
        )

    def test_a_note_is_due_for_review_on_its_own_day_only(self):
        """A review day reached, a review day ahead, and no review day at all.

        The read is 2026-01-08. A note with no review day is never due; it is read for
        the fortnight after it was said.
        """
        before_cycle = dt.datetime(2026, 1, 1, 12, 0, tzinfo=dt.timezone.utc)
        for statement, review_on, now in (
            ("一月中出差一週", "2026-01-08", NOW),
            ("這陣子少練一點", "2026-01-20", NOW),
            ("重訓只記部位，不記重量", None, before_cycle),
            ("這陣子加班", None, NOW),
        ):
            athlete_evidence.record_athlete_note(
                self.state_dir, statement=statement, review_on=review_on, now=now
            )

        due = {
            note["statement"]: note.get("review_due")
            for note in self._context()["athlete_notes"]["notes"]
        }

        self.assertEqual(
            {"一月中出差一週": True, "這陣子少練一點": False,
             "重訓只記部位，不記重量": None, "這陣子加班": None},
            due,
        )

    def test_notes_stored_before_athlete_notes_existed_are_read_as_notes(self):
        """The two containers notes replaced are read into one, from an existing file.

        A preference with no review day stood until removed, which a note does not: it
        reads as due, so the coach asks once whether it still holds. A preference that
        named a symptom becomes unfit_today, which limits only the day it was said. A
        day's note on how the athlete felt is a note about that day.
        """
        evidence = athlete_evidence.load_evidence(self.state_dir)
        evidence["training_preferences"] = [
            {"topic": "長跑日", "statement": "習慣週日長跑",
             "recorded_at": "2025-12-20T21:00:00Z", "source": "athlete_reported"},
            {"topic": "膝蓋", "statement": "膝蓋外側有點痛", "starts_on": "2026-01-02",
             "review_on": "2026-01-15", "symptom": "pain",
             "recorded_at": "2026-01-02T01:00:00Z", "source": "athlete_reported"},
        ]
        evidence["subjective_states"] = [
            {"date": "2026-01-07", "note": "睡不好",
             "recorded_at": "2026-01-07T01:00:00Z", "source": "athlete_reported"},
        ]
        evidence_path = athlete_evidence.evidence_path(self.state_dir)
        evidence_path.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")

        context = self._context()
        notes = {note["statement"]: note for note in context["athlete_notes"]["notes"]}

        self.assertEqual(
            {"長跑日: 習慣週日長跑", "膝蓋: 膝蓋外側有點痛", "睡不好"}, set(notes)
        )
        standing = notes["長跑日: 習慣週日長跑"]
        self.assertEqual(standing["date"], standing["review_on"])
        self.assertTrue(standing["review_due"])
        knee = notes["膝蓋: 膝蓋外側有點痛"]
        self.assertEqual(("2026-01-02", "2026-01-15", False),
                         (knee["date"], knee["review_on"], knee["review_due"]))
        # Said on the 2nd: a limit then, context on the 8th.
        self.assertNotIn("unfit_today", knee)
        self.assertIs(False, context["constraints"]["unfit_today"])
        self.assertEqual("2026-01-07", notes["睡不好"]["date"])
        self.assertNotIn("review_on", notes["睡不好"])

    def test_this_weeks_constraint_reaches_constraints_and_not_the_notes(self):
        athlete_evidence.record_athlete_note(
            self.state_dir, statement="這陣子少練一點，跑量慢慢加", now=NOW
        )
        athlete_evidence.record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri", "sun"]},
            now=NOW,
        )
        athlete_evidence.record_availability(
            self.state_dir,
            week={"unavailable_days": ["fri"], "note": "出差，只有飯店啞鈴"},
            now=NOW,
        )

        context = self._context()

        self.assertEqual(["出差，只有飯店啞鈴"], context["constraints"]["week_constraints"])
        # The standing note and the standing days are untouched by the week.
        self.assertEqual(
            "這陣子少練一點，跑量慢慢加", context["athlete_notes"]["notes"][0]["statement"]
        )
        self.assertEqual(
            ["mon", "wed", "fri", "sun"],
            context["training_habits"]["days"]["value"]["available_days"],
        )

    def test_building_a_context_writes_no_habit_and_no_note(self):
        """A read is not a write: a refresh from training is the coach's call, said aloud.

        A week of Sunday long runs is exactly the pattern a coach might record as a
        habit. Building the context reads all of it and writes none of it.
        """
        self._health_db(
            [
                {
                    "id": f"fx-run-{index}",
                    "start_time": f"2026-01-0{day}T07:00:00",
                    "activity_type": "running",
                    "duration_sec": 4800,
                    "avg_speed_mps": 2.6,
                    "ingested_at": (NOW - dt.timedelta(hours=1)).isoformat(),
                }
                for index, day in enumerate((4, 5, 6), start=1)
            ]
        )

        context = self._context()

        self.assertIsNone(context["athlete_notes"])
        self.assertIsNone(context["training_habits"]["sports"])
        self.assertEqual([], load_evidence(self.state_dir)["athlete_notes"])
        self.assertIsNone(load_evidence(self.state_dir)["availability"]["recurring"])
        self.assertEqual([], load_evidence(self.state_dir)["long_term_goals"])

    def test_a_habit_and_the_weeks_beside_it_carry_no_verdict(self):
        """Weekly sessions sit beside the habit; which side is right is the coach's."""
        athlete_evidence.record_availability(
            self.state_dir, recurring={"basis": "athlete_stated", "weekly_hours": {"low": 6}}, now=NOW
        )
        self._health_db(
            [
                {
                    "id": f"fx-strength-{index}",
                    "start_time": f"2026-01-0{day}T06:00:00",
                    "activity_type": "strength_training",
                    "duration_sec": 3300,
                    "avg_speed_mps": None,
                    "ingested_at": (NOW - dt.timedelta(hours=1)).isoformat(),
                }
                for index, day in enumerate((5, 7), start=1)
            ]
        )

        context = self._context()

        self.assertEqual({"low": 6, "high": None}, context["training_habits"]["weekly_hours"]["value"])
        self.assertIsNotNone(context["weekly_training"])
        rendered = json.dumps(context, ensure_ascii=False)
        for verdict in ("divergence", "adherence", "compliance", "preference_met"):
            with self.subTest(verdict=verdict):
                self.assertNotIn(verdict, rendered)


class EvidenceExpectationsTests(unittest.TestCase):
    """Issue #28's derived half: a supply that worked and stopped, told apart from one
    that was never there.

    The two facts under test are the group's whole reason to exist. A stream that has
    produced a dated observation gets a row saying when it started, when it last produced
    and how long the silence since has run -- and a stream that never produced anything
    gets no row at all, which is the false-positive control this product cannot do
    without: an athlete who never claimed a recovery device must never be told one is
    missing.
    """

    def _request(self) -> context_core.ContextRequest:
        return context_core.ContextRequest(
            as_of_raw=AS_OF_RAW,
            timezone_name=DEFAULT_TIMEZONE,
            available_days=list(ALL_DAYS),
            session_minutes=DEFAULT_SESSION_MINUTES,
            unfit_today=False,
            leg_fatigue="unknown",
            soreness="unknown",
            schedule_changed=None,
            equipment_changed=None,
            extra_unknowns=[],
        )

    def _window(self) -> context_core.BuildWindow:
        return context_core.build_window(self._request(), NOW)

    @staticmethod
    def _day(days_ago: int) -> str:
        return (NOW.date() - dt.timedelta(days=days_ago)).isoformat()

    def _actual(self, days_ago: int, *, activity_id: str = "intervals:i1") -> dict[str, Any]:
        return {
            "activity_id": activity_id,
            "date": self._day(days_ago),
            "sport": "running",
            "paired_event_id": None,
            "planned_session_id": None,
            "match_confidence": "unmatched",
            "adaptation": "aerobic_base",
            "body_stress": "lower",
            "cost": "easy",
            "duration_minutes": 40,
            "distance_km": 8.0,
            "average_pace_sec_per_km": 300,
            "average_hr": 140,
            "session_label": None,
            "completion": "completed",
            "elevation_gain_m": 12.0,
            "subjective_feel": None,
        }

    def _domain(
        self,
        *,
        actuals: list[dict[str, Any]] | None = None,
        freshness_recovery: str = "fresh",
        coverage_recovery: dict[str, Any] | None = None,
        extra_unknowns: list[str] | None = None,
    ) -> context_core.SourceDomain:
        coverage = coverage_recovery or context_core.coverage_entry(7)
        trend = {"status": "within_baseline", "observed_days": 7, "expected_days": 7}
        return context_core.SourceDomain(
            sources=[{
                "source": "fixture-source",
                "mode": "offline",
                "doctor_status": "passed",
                "observed_at": "2026-01-08T12:00:00+00:00",
                "data_through": None,
                "sanitized": True,
            }],
            freshness_activities="fresh",
            freshness_recovery=freshness_recovery,
            actuals_window_start=NOW.date() - dt.timedelta(days=41),
            activity_days=frozenset(),
            coverage_sleep=coverage,
            coverage_hrv=coverage,
            coverage_resting_hr=coverage,
            recovery_trends={"sleep": trend, "hrv": trend, "resting_hr": trend},
            recent_actuals=list(actuals or []),
            segment_execution=None,
            run_drift=None,
            set_structure=None,
            sport_settings_max_hr=None,
            extra_unknowns=list(extra_unknowns or []),
        )

    def _context(self, **kwargs: Any) -> dict[str, Any]:
        domain = kwargs.pop("domain", None) or self._domain()
        report = context_core.assemble_context(
            self._request(), _make_plan(), self._window(), domain, **kwargs
        )
        self.assertEqual("passed", report["status"], report)
        return report["context"]

    def _streams(self, **kwargs: Any) -> dict[str, dict[str, Any]]:
        group = self._context(**kwargs)["evidence_expectations"]
        self.assertIsNotNone(group)
        return {row["stream"]: row for row in group["streams"]}

    @staticmethod
    def _strength_report(days_ago_date: str, **overrides: Any) -> dict[str, Any]:
        report = {
            "date": days_ago_date,
            "exercise": "bench_press",
            "category": "upper",
            "sets": [{"set": 1, "weight_kg": 60.0, "assist_kg": None, "reps": 5, "rpe": None}],
            "notes": [],
            "source": "athlete_reported",
        }
        report.update(overrides)
        return report

    @staticmethod
    def _reported_activity(date: str, **overrides: Any) -> dict[str, Any]:
        row = {
            "date": date,
            "sport": "swimming",
            "duration_minutes": 40,
            "distance_km": None,
            "subjective_feel": None,
            "note": None,
            "source": "athlete_reported",
            "imported_from": None,
        }
        row.update(overrides)
        return row

    def test_a_stream_that_never_produced_anything_has_no_row_at_all(self):
        """The control that decides whether this group is worth having.

        An athlete connected to a provider and nothing else has one row. The three
        streams they have never used are not reported as absent, degraded or in need of
        setting up -- they are simply not in the list, which is the only shape that
        cannot nag somebody about equipment they do not own.
        """
        context = self._context(domain=self._domain(actuals=[self._actual(1)]))

        self.assertEqual(
            ["provider_activities"],
            [row["stream"] for row in context["evidence_expectations"]["streams"]],
        )
        # Named nowhere in the whole context, not merely absent from the list: a stream
        # this athlete has never used is not a thing the coach is told about at all.
        rendered = json.dumps(context)
        for absent in (
            "athlete_reported_activities",
            "athlete_reported_strength",
            "athlete_body_measurements",
        ):
            with self.subTest(stream=absent):
                self.assertNotIn(absent, rendered)

    def test_no_stream_has_ever_produced_anything_reads_as_null_and_says_nothing_more(self):
        """Null, and silent. Every group this athlete has is already null and already
        says so; a line here would spend budget restating them (AGENTS.md 13)."""
        context = self._context()

        self.assertIsNone(context["evidence_expectations"])
        self.assertEqual(
            [], [line for line in context["unknowns"] if "evidence_expectation" in line]
        )

    def test_one_observation_is_a_stream_of_one(self):
        row = self._streams(
            training_history_strength_reports=[self._strength_report(self._day(3))]
        )["athlete_reported_strength"]

        self.assertEqual(1, row["observations"])
        self.assertEqual(row["first_observed"], row["last_observed"])
        self.assertEqual(3, row["days_since_last"])

    def test_a_stream_that_produced_today_has_no_silence_behind_it(self):
        row = self._streams(
            training_history_strength_reports=[self._strength_report(self._day(0))]
        )["athlete_reported_strength"]

        self.assertEqual(0, row["days_since_last"])
        self.assertEqual(self._day(0), row["last_observed"])

    def test_a_supply_that_worked_for_months_and_stopped_says_both(self):
        """The whole point, in one row: four months of reports, then 35 days of nothing.

        Neither half is a verdict. Whether the athlete stopped lifting or stopped saying
        so is not answerable from here and is not answered here -- what the row carries
        is that the record went quiet, and when.
        """
        row = self._streams(
            training_history_strength_reports=[
                self._strength_report(self._day(days_ago))
                for days_ago in range(35, 155, 3)
            ]
        )["athlete_reported_strength"]

        self.assertEqual(self._day(152), row["first_observed"])
        self.assertEqual(self._day(35), row["last_observed"])
        self.assertEqual(40, row["observations"])
        self.assertEqual(35, row["days_since_last"])
        # Dates and counts. There is nowhere on the row for a status, and nothing added
        # one on the way out (AGENTS.md 5).
        self.assertEqual(
            ["stream", "basis", "first_observed", "last_observed", "observations",
             "days_since_last"],
            list(row),
        )

    def test_a_provider_row_states_the_window_and_a_stored_row_has_none_to_state(self):
        """Without the window, a provider row's first_observed reads as the athlete's
        first ever session -- when it is only the first one inside the span this build
        asked about, and a longer span could hold an earlier one."""
        domain = self._domain(actuals=[self._actual(1), self._actual(20, activity_id="i2")])
        streams = self._streams(
            domain=domain,
            training_history_strength_reports=[self._strength_report(self._day(2))],
        )

        provider = streams["provider_activities"]
        self.assertEqual("read_window", provider["basis"])
        self.assertEqual(domain.actuals_window_start.isoformat(), provider["window_start"])
        stored = streams["athlete_reported_strength"]
        self.assertEqual("stored_record", stored["basis"])
        self.assertNotIn("window_start", stored)

    def test_an_upload_neither_creates_a_spoken_row_nor_moves_one(self):
        """An upload is an event, not a supply.

        A year of imported training arrives on one day. Letting it set these dates would
        report a stream that ran for a year and stopped -- when what actually happened is
        that somebody sent a file once, and the spoken stream is exactly where it was.
        """
        spoken = [self._reported_activity(self._day(10))]
        imported = [
            self._reported_activity(
                self._day(days_ago), source="athlete_imported", imported_from="Garmin 2025"
            )
            for days_ago in range(60, 400, 2)
        ]

        without_upload = self._streams(training_history_activities=spoken)
        with_upload = self._streams(training_history_activities=spoken + imported)

        self.assertEqual(without_upload, with_upload)
        self.assertEqual(1, with_upload["athlete_reported_activities"]["observations"])
        self.assertEqual(
            self._day(10), with_upload["athlete_reported_activities"]["first_observed"]
        )

    def test_an_imported_weigh_in_neither_creates_a_stated_row_nor_moves_one(self):
        """The same rule as the upload test above, on the other athlete-written stream.

        An Apple Health export carries a weight for every day it covers. Those days are
        real, and they are still one upload -- so a scale nobody has stood on since
        January must not read as a scale that was used daily and then stopped.
        """
        stated = [
            {"date": self._day(6), "weight_kg": 72.5, "body_fat_pct": None,
             "source": "athlete_reported"}
        ]
        imported = [
            {"date": self._day(days_ago), "weight_kg": 73.0, "body_fat_pct": 18.0,
             "source": "athlete_imported"}
            for days_ago in range(40, 400)
        ]

        without_upload = self._streams(body_measurement_history=stated)
        with_upload = self._streams(body_measurement_history=stated + imported)

        self.assertEqual(without_upload, with_upload)
        row = with_upload["athlete_body_measurements"]
        self.assertEqual(1, row["observations"])
        self.assertEqual(self._day(6), row["first_observed"])
        self.assertEqual(6, row["days_since_last"])

    def test_an_upload_alone_produces_no_athlete_written_stream_at_all(self):
        """A file, and nothing else: both athlete-written streams stay absent.

        An upload is evidence -- `training_history` reads every row of it -- but it is
        not a supply that can go quiet, so there is nothing here for a later silence to
        be measured against.
        """
        streams = self._streams(
            domain=self._domain(actuals=[self._actual(1)]),
            training_history_activities=[
                self._reported_activity(
                    self._day(days_ago), source="athlete_imported",
                    imported_from="Apple Health 2025",
                )
                for days_ago in range(30, 300, 3)
            ],
            body_measurement_history=[
                {"date": self._day(days_ago), "weight_kg": 73.0, "body_fat_pct": None,
                 "source": "athlete_imported"}
                for days_ago in range(30, 300)
            ],
        )

        self.assertEqual(["provider_activities"], list(streams))

    def test_the_group_is_about_the_record_and_never_about_the_read(self):
        """freshness answers how this turn's read went; this answers what the record
        holds, and the two must not learn to move together.

        Two builds differing only in a failed recovery read: the group is byte-identical
        across them, while the context around it is not -- which is what makes this a
        boundary rather than a coincidence.
        """
        evidence = {
            "training_history_strength_reports": [self._strength_report(self._day(4))],
            "body_measurement_history": [
                {"date": self._day(9), "weight_kg": 72.5, "body_fat_pct": None,
                 "source": "athlete_reported"}
            ],
        }
        healthy = self._context(domain=self._domain(actuals=[self._actual(1)]), **evidence)
        failed = self._context(
            domain=self._domain(
                actuals=[self._actual(1)],
                freshness_recovery="unknown",
                coverage_recovery=context_core.coverage_entry(0),
                extra_unknowns=["intervals_wellness_read_failed"],
            ),
            **evidence,
        )

        self.assertEqual(
            healthy["evidence_expectations"], failed["evidence_expectations"]
        )
        self.assertNotEqual(healthy["freshness"], failed["freshness"])

    def test_the_new_group_is_the_only_thing_the_new_reader_moves(self):
        """`body_measurement_history` feeds this group and nothing else, which makes it
        the probe for whether the group moved anything: nothing in freshness, coverage,
        unknowns, activity_evidence or any other group may differ because of it."""
        base = {"training_history_strength_reports": [self._strength_report(self._day(4))]}
        without = self._context(**base)
        with_history = self._context(
            body_measurement_history=[
                {"date": self._day(30), "weight_kg": 72.5, "body_fat_pct": None,
                 "source": "athlete_reported"}
            ],
            **base,
        )

        self.assertEqual(
            {"evidence_expectations"},
            {key for key in without if without[key] != with_history[key]},
        )

    def test_a_series_that_stopped_before_the_window_is_still_a_dated_stream(self):
        """Why the unwindowed reader exists, through the real builder.

        A weigh-in a hundred days ago is outside every window this context reads, so the
        `body_measurements` group is null -- the same shape as an athlete who has never
        stood on a scale. The stream row is what separates them.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            state_dir = tmp_path / "state"
            init_store(state_dir, _make_plan())
            db_path = tmp_path / "health.db"
            _create_health_db(db_path)
            athlete_evidence.record_body_measurement(
                state_dir, weight_kg=72.5, date=self._day(100), now=NOW
            )

            report = _build(db_path=db_path, state_dir=state_dir)

            self.assertEqual("passed", report["status"], report)
            context = report["context"]
            self.assertIsNone(context["body_measurements"])
            row = next(
                item
                for item in context["evidence_expectations"]["streams"]
                if item["stream"] == "athlete_body_measurements"
            )
            self.assertEqual(self._day(100), row["first_observed"])
            self.assertEqual(self._day(100), row["last_observed"])
            self.assertEqual(100, row["days_since_last"])
            self.assertEqual(1, row["observations"])
