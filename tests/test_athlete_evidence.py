"""The two athlete-reported facts no device holds (issues #28 and #47).

Everything here runs against a temporary directory. A state root inside the repository is
refused by ``store._state_root``, and none of these tests may ever touch the machine's own
state directory -- the whole point of the file being owner-scoped is that one athlete's
statements never reach another's.
"""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from typing import Any

from garmin_coach_loop.athlete_evidence import (
    ATHLETE_EVIDENCE_VERSION,
    ATHLETE_REPORTED_SOURCE,
    PRESCRIBED_CONFIRMED_SOURCE,
    REPORTABLE_SPORTS,
    NOTE_MAX_CHARS,
    NOTE_WINDOW_DAYS,
    AthleteEvidenceError,
    all_reported_activity_summaries,
    athlete_notes,
    all_reported_strength_sessions,
    availability_fingerprint,
    body_measurement_series,
    confirm_prescribed_strength,
    effective_availability,
    empty_availability_fingerprint,
    evidence_path,
    exercise_key,
    load_evidence,
    normalize_weekday,
    profile_language,
    profile_timezone,
    record_activity_summary,
    record_availability,
    record_body_measurement,
    record_profile,
    record_long_term_goal,
    record_strength_report,
    record_athlete_note,
    reported_activity_summaries,
    reported_strength_sessions,
    resolve_settings,
    retract_activity_summary,
    retract_body_measurement,
    retract_long_term_goal,
    retract_strength_report,
    retract_athlete_note,
    settle_initialization_availability,
    stated_long_term_goals,
    training_habits,
    unfit_stated_on,
    statement_key,
    stored_profile,
    week_start_for,
)
from garmin_coach_loop.context_core import ContextRequest, build_window
from garmin_coach_loop.store import StateStoreError, doctor_store, init_store


# A Thursday, so "this week" (Monday 2026-08-10) has already begun and next week has not.
NOW = dt.datetime(2026, 8, 13, 4, 0, 0, tzinfo=dt.timezone.utc)
TODAY = "2026-08-13"  # NOW's date in the athlete's own timezone (Asia/Taipei, UTC+8).
THIS_WEEK = "2026-08-10"
NEXT_WEEK = "2026-08-17"
LAST_WEEK = "2026-08-03"
TIMEZONE = "Asia/Taipei"


def _window(as_of: str = "2026-08-13T12:00:00+08:00"):
    request = ContextRequest(
        as_of_raw=as_of,
        timezone_name=TIMEZONE,
        available_days=[],
        session_minutes=None,
        unfit_today=False,
        leg_fatigue="unknown",
        soreness="unknown",
        schedule_changed=None,
        equipment_changed=None,
        extra_unknowns=[],
    )
    return build_window(request, NOW)


class EvidenceFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def test_an_athlete_who_reported_nothing_reads_as_empty_without_creating_a_file(self):
        evidence = load_evidence(self.state_dir)

        self.assertIsNone(evidence["availability"]["recurring"])
        self.assertEqual([], evidence["availability"]["week_overrides"])
        self.assertIsNone(evidence["initialization_availability"])
        self.assertEqual([], evidence["strength_reports"])
        self.assertEqual([], evidence["body_measurements"])
        self.assertEqual([], evidence["reported_activities"])
        # A read must never bring an account into being; the first-use session route
        # depends on exactly this.
        self.assertFalse(self.state_dir.exists())

    def test_a_file_written_before_the_new_groups_existed_still_opens(self):
        """The compatibility property, checked against a real pre-existing file.

        Absent and empty are the same fact -- nothing reported -- so an evidence file from
        a checkout that had never heard of measurements or reported sessions reads as an
        athlete who has stated none of either. Moving the version number instead would
        refuse that whole file, taking the athlete's availability, profile and every
        reported lift with it, for the sake of two keys nobody had written yet.
        """
        self.state_dir.mkdir(parents=True)
        evidence_path(self.state_dir).write_text(
            json.dumps(
                {
                    "athlete_evidence_version": ATHLETE_EVIDENCE_VERSION,
                    "profile": {
                        "timezone": TIMEZONE,
                        "language": "zh-Hant",
                        "recorded_at": "2026-08-01T00:00:00Z",
                        "source": ATHLETE_REPORTED_SOURCE,
                    },
                    "availability": {
                        "recurring": {"basis": "athlete_stated",
                            "available_days": ["mon", "wed", "fri"],
                            "unavailable_days": [],
                            "recorded_at": "2026-08-01T00:00:00Z",
                            "source": ATHLETE_REPORTED_SOURCE,
                        },
                        "week_overrides": [],
                    },
                    "strength_reports": [
                        {
                            "report_id": "r1",
                            "date": TODAY,
                            "exercise": "bench press",
                            "category": None,
                            "sets": [
                                {
                                    "set": 1,
                                    "weight_kg": 65,
                                    "assist_kg": None,
                                    "reps": 4,
                                    "rpe": None,
                                }
                            ],
                            "notes": [],
                            "recorded_at": "2026-08-01T00:00:00Z",
                            "source": ATHLETE_REPORTED_SOURCE,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        evidence = load_evidence(self.state_dir)

        self.assertEqual([], evidence["body_measurements"])
        self.assertEqual([], evidence["reported_activities"])
        self.assertIsNone(evidence["initialization_availability"])
        # And nothing that was already in the file was lost on the way through.
        self.assertEqual(TIMEZONE, evidence["profile"]["timezone"])
        self.assertEqual(1, len(evidence["strength_reports"]))
        self.assertEqual(
            ["mon", "wed", "fri"], evidence["availability"]["recurring"]["available_days"]
        )

        # A write lands beside them rather than rewriting the file into a new shape.
        record_body_measurement(self.state_dir, weight_kg=72.5, timezone_name=TIMEZONE, now=NOW)
        reloaded = load_evidence(self.state_dir)
        self.assertEqual(1, len(reloaded["body_measurements"]))
        self.assertEqual(1, len(reloaded["strength_reports"]))
        self.assertEqual(ATHLETE_EVIDENCE_VERSION, reloaded["athlete_evidence_version"])

    def test_a_new_group_that_is_not_an_array_is_refused_like_every_other_container(self):
        self.state_dir.mkdir(parents=True)
        evidence_path(self.state_dir).write_text(
            json.dumps(
                {
                    "athlete_evidence_version": ATHLETE_EVIDENCE_VERSION,
                    "availability": {"recurring": None, "week_overrides": []},
                    "strength_reports": [],
                    "body_measurements": {"2026-08-13": 72.5},
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(StateStoreError) as caught:
            load_evidence(self.state_dir)
        self.assertIn("body_measurements", str(caught.exception))

    def test_one_recurring_statement_round_trips_with_its_provenance(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        evidence = load_evidence(self.state_dir)
        recurring = evidence["availability"]["recurring"]
        self.assertEqual(["mon", "wed", "fri"], recurring["available_days"])
        self.assertEqual([], recurring["unavailable_days"])
        self.assertEqual(ATHLETE_REPORTED_SOURCE, recurring["source"])
        self.assertEqual("2026-08-13T04:00:00Z", recurring["recorded_at"])
        self.assertEqual(ATHLETE_EVIDENCE_VERSION, evidence["athlete_evidence_version"])

    def test_a_file_that_cannot_be_parsed_is_an_error_not_an_empty_athlete(self):
        self.state_dir.mkdir(parents=True)
        evidence_path(self.state_dir).write_text("{ not json", encoding="utf-8")

        with self.assertRaises(StateStoreError) as caught:
            load_evidence(self.state_dir)

        self.assertIn("athlete-evidence.json", str(caught.exception))

    def test_a_file_from_a_version_this_code_does_not_write_is_refused(self):
        self.state_dir.mkdir(parents=True)
        evidence_path(self.state_dir).write_text(
            json.dumps({"athlete_evidence_version": 99}), encoding="utf-8"
        )

        with self.assertRaises(StateStoreError):
            load_evidence(self.state_dir)

    def test_a_structurally_wrong_file_is_refused_rather_than_read_around(self):
        self.state_dir.mkdir(parents=True)
        evidence_path(self.state_dir).write_text(
            json.dumps(
                {
                    "athlete_evidence_version": ATHLETE_EVIDENCE_VERSION,
                    "availability": {"recurring": None, "week_overrides": "mon"},
                    "strength_reports": [],
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(StateStoreError):
            load_evidence(self.state_dir)


class ProfileTests(unittest.TestCase):
    """Where the athlete is and what they read, said once and standing until restated."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def test_an_athlete_who_said_nothing_has_no_profile_and_gets_the_documented_defaults(self):
        self.assertIsNone(stored_profile(load_evidence(self.state_dir)))
        self.assertEqual(("Asia/Taipei", "zh-Hant"), resolve_settings(self.state_dir))
        self.assertFalse(self.state_dir.exists())

    def test_a_stated_timezone_is_what_every_later_call_reads(self):
        record_profile(self.state_dir, timezone="Europe/Berlin", now=NOW)

        # A second, entirely separate read -- the next conversation -- sees it without
        # anybody restating it.
        self.assertEqual(("Europe/Berlin", "zh-Hant"), resolve_settings(self.state_dir))
        profile = stored_profile(load_evidence(self.state_dir))
        self.assertEqual("Europe/Berlin", profile["timezone"])
        self.assertEqual(ATHLETE_REPORTED_SOURCE, profile["source"])
        self.assertEqual("2026-08-13T04:00:00Z", profile["recorded_at"])

    def test_stating_one_field_leaves_the_other_exactly_where_it_was(self):
        record_profile(self.state_dir, timezone="Europe/Berlin", now=NOW)
        record_profile(self.state_dir, language="en", now=NOW)

        self.assertEqual(("Europe/Berlin", "en"), resolve_settings(self.state_dir))

    def test_a_later_statement_replaces_the_earlier_one(self):
        record_profile(self.state_dir, timezone="Europe/Berlin", now=NOW)
        record_profile(self.state_dir, timezone="America/New_York", now=NOW)

        self.assertEqual("America/New_York", resolve_settings(self.state_dir)[0])

    def test_a_request_timezone_stands_in_front_of_the_stored_one_for_that_call_only(self):
        record_profile(self.state_dir, timezone="Europe/Berlin", language="en", now=NOW)

        self.assertEqual(
            ("Asia/Tokyo", "en"),
            resolve_settings(self.state_dir, timezone_override="Asia/Tokyo"),
        )
        # And the next call, which states nothing, is back where the athlete lives.
        self.assertEqual("Europe/Berlin", resolve_settings(self.state_dir)[0])

    def test_a_timezone_that_is_not_an_iana_zone_is_refused_before_anything_is_written(self):
        with self.assertRaises(AthleteEvidenceError) as raised:
            record_profile(self.state_dir, timezone="Nowhere/Nothing", now=NOW)

        self.assertIn("Nowhere/Nothing", str(raised.exception))
        self.assertFalse(evidence_path(self.state_dir).exists())

    def test_an_override_that_is_not_an_iana_zone_is_refused_rather_than_ignored(self):
        record_profile(self.state_dir, timezone="Europe/Berlin", now=NOW)

        # Falling through to the stored value would answer about the wrong day while
        # looking like it had honoured the request.
        with self.assertRaises(AthleteEvidenceError):
            resolve_settings(self.state_dir, timezone_override="Nowhere/Nothing")

    def test_a_language_nothing_can_render_is_refused(self):
        with self.assertRaises(AthleteEvidenceError) as raised:
            record_profile(self.state_dir, language="fr", now=NOW)

        self.assertIn("fr", str(raised.exception))

    def test_a_call_stating_neither_field_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            record_profile(self.state_dir, now=NOW)

    def test_the_profile_sits_beside_the_other_statements_without_disturbing_them(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        record_profile(self.state_dir, timezone="Europe/Berlin", language="en", now=NOW)

        evidence = load_evidence(self.state_dir)
        self.assertEqual(
            ["mon", "wed", "fri"], evidence["availability"]["recurring"]["available_days"]
        )
        self.assertEqual("Europe/Berlin", evidence["profile"]["timezone"])
        # The file version does not move for an additive container.
        self.assertEqual(
            ATHLETE_EVIDENCE_VERSION, evidence["athlete_evidence_version"]
        )

    def test_a_profile_that_is_not_an_object_makes_the_whole_file_unreadable(self):
        record_profile(self.state_dir, timezone="Europe/Berlin", now=NOW)
        path = evidence_path(self.state_dir)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["profile"] = "Europe/Berlin"
        path.write_text(json.dumps(raw), encoding="utf-8")

        with self.assertRaises(StateStoreError):
            load_evidence(self.state_dir)

    def test_a_field_that_cannot_be_read_degrades_to_unstated_not_to_no_profile(self):
        record_profile(self.state_dir, timezone="Europe/Berlin", language="en", now=NOW)
        path = evidence_path(self.state_dir)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["profile"]["language"] = "klingon"
        path.write_text(json.dumps(raw), encoding="utf-8")

        profile = stored_profile(load_evidence(self.state_dir))
        self.assertEqual("Europe/Berlin", profile_timezone(profile))
        self.assertEqual("zh-Hant", profile_language(profile))

    def test_a_plan_still_initializes_after_a_profile_was_stated(self):
        # The same guarantee availability has: an athlete says where they are in the
        # first message, before there is anything to train.
        plan = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "examples"
                / "garmin-coach-loop-28-day"
                / "plan-state-v1.json"
            ).read_text(encoding="utf-8")
        )
        record_profile(self.state_dir, timezone="Europe/Berlin", now=NOW)

        self.assertEqual("initialized", init_store(self.state_dir, plan)["status"])
        self.assertEqual("passed", doctor_store(self.state_dir)["status"])
        self.assertEqual("Europe/Berlin", resolve_settings(self.state_dir)[0])


class RecurringAvailabilityTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def test_the_latest_recurring_statement_replaces_the_previous_one(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        later = NOW + dt.timedelta(days=1)

        result = record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["tue", "thu"]},
            timezone_name=TIMEZONE,
            now=later,
        )

        # One value, not two: an athlete who moved their days has one schedule, and the
        # provenance of the surviving one says when they said so.
        self.assertEqual(["tue", "thu"], result["recurring"]["available_days"])
        self.assertEqual("2026-08-14T04:00:00Z", result["recurring"]["recorded_at"])
        stored = load_evidence(self.state_dir)["availability"]
        self.assertEqual(["tue", "thu"], stored["recurring"]["available_days"])
        self.assertEqual([], stored["week_overrides"])

    def test_the_same_recurring_week_sent_twice_leaves_the_file_untouched(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        before = evidence_path(self.state_dir).read_bytes()

        result = record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(days=1),
        )

        # Latest-wins would have re-stamped the record here. A retried call is not a
        # later statement, though: it moves no day, and re-dating the schedule would tell
        # a reader the athlete said this on the retry's clock. So the whole call is a
        # no-op down to the byte -- which is the claim the tool's idempotent hint makes.
        self.assertTrue(result["idempotent_replay"])
        self.assertEqual(before, evidence_path(self.state_dir).read_bytes())
        self.assertEqual("2026-08-13T04:00:00Z", result["recurring"]["recorded_at"])

    def test_a_changed_recurring_week_still_overwrites_after_a_replay(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(days=1),
        )

        result = record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["tue", "thu"]},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(days=2),
        )

        # Recognising a replay must not freeze the record: the days the athlete actually
        # moved to replace the ones on file, and the week they moved off is not kept
        # anywhere, which is why this half is annotated destructive.
        self.assertFalse(result["idempotent_replay"])
        self.assertEqual(["tue", "thu"], result["recurring"]["available_days"])
        self.assertEqual("2026-08-15T04:00:00Z", result["recurring"]["recorded_at"])
        stored = load_evidence(self.state_dir)["availability"]
        self.assertEqual(["tue", "thu"], stored["recurring"]["available_days"])

    def test_unavailable_days_are_stored_beside_available_ones(self):
        result = record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "tue"], "unavailable_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        self.assertEqual(["mon", "tue"], result["recurring"]["available_days"])
        self.assertEqual(["wed"], result["recurring"]["unavailable_days"])

    def test_full_weekday_names_are_accepted_and_normalized(self):
        result = record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["Monday", " THURSDAY "]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        self.assertEqual(["mon", "thu"], result["recurring"]["available_days"])

    def test_a_day_named_as_both_available_and_unavailable_is_refused(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            record_availability(
                self.state_dir,
                recurring={"basis": "athlete_stated", "available_days": ["mon", "wed"], "unavailable_days": ["wed"]},
                timezone_name=TIMEZONE,
                now=NOW,
            )

        self.assertIn("wed", str(caught.exception))
        self.assertFalse(evidence_path(self.state_dir).exists())

    def test_a_statement_naming_no_day_at_all_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            record_availability(
                self.state_dir,
                recurring={"basis": "athlete_stated", "available_days": [], "unavailable_days": []},
                timezone_name=TIMEZONE,
                now=NOW,
            )

    def test_a_weekday_outside_the_seven_is_refused(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            record_availability(
                self.state_dir,
                recurring={"basis": "athlete_stated", "available_days": ["mon", "someday"]},
                timezone_name=TIMEZONE,
                now=NOW,
            )

        self.assertIn("someday", str(caught.exception))

    def test_a_call_stating_neither_kind_of_availability_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            record_availability(self.state_dir, timezone_name=TIMEZONE, now=NOW)

    def test_an_unknown_timezone_is_named_rather_than_silently_defaulted(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            record_availability(
                self.state_dir,
                recurring={"basis": "athlete_stated", "available_days": ["mon"]},
                timezone_name="Mars/Olympus",
                now=NOW,
            )

        self.assertIn("Mars/Olympus", str(caught.exception))

    def test_normalize_weekday_reports_rather_than_guesses(self):
        self.assertEqual("sat", normalize_weekday("Saturday"))
        self.assertEqual("sat", normalize_weekday("SAT"))
        self.assertIsNone(normalize_weekday("週六"))
        self.assertIsNone(normalize_weekday(6))


class InitializationAvailabilitySettlementTests(unittest.TestCase):
    """The first-plan availability receipt, independent of the public apply path."""

    PLAN_HASH = "initial-plan-hash"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def settle(self, *, days=None, before_hash=None, plan_hash=None, now=NOW):
        return settle_initialization_availability(
            self.state_dir,
            plan_hash=plan_hash or self.PLAN_HASH,
            days=days or ["mon", "wed", "sat"],
            before_hash=before_hash or availability_fingerprint(self.state_dir),
            now=now,
        )

    def test_a_missing_file_fingerprints_as_empty(self):
        self.assertEqual(empty_availability_fingerprint(), availability_fingerprint(self.state_dir))

    def test_unset_days_are_written_exactly_once(self):
        first = self.settle()
        self.assertTrue(first["applied"])
        self.assertFalse(first["idempotent_replay"])
        stored = load_evidence(self.state_dir)
        self.assertEqual(["mon", "wed", "sat"], stored["availability"]["recurring"]["available_days"])
        self.assertEqual(
            {"plan_hash": self.PLAN_HASH, "settled": True},
            stored["initialization_availability"],
        )
        before = evidence_path(self.state_dir).read_bytes()

        second = self.settle(days=["tue", "thu"], now=NOW + dt.timedelta(days=1))
        self.assertTrue(second["idempotent_replay"])
        self.assertFalse(second["applied"])
        self.assertEqual(before, evidence_path(self.state_dir).read_bytes())

    def test_a_moved_container_is_settled_without_overwriting(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["tue", "thu"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        empty_before = empty_availability_fingerprint()
        result = self.settle(before_hash=empty_before, now=NOW + dt.timedelta(hours=1))
        self.assertTrue(result["superseded"])
        self.assertFalse(result["applied"])
        self.assertEqual(
            ["tue", "thu"],
            load_evidence(self.state_dir)["availability"]["recurring"]["available_days"],
        )
        self.assertEqual(
            {"plan_hash": self.PLAN_HASH, "settled": True},
            load_evidence(self.state_dir)["initialization_availability"],
        )

    def test_a_week_override_counts_as_newer_athlete_evidence(self):
        before_hash = availability_fingerprint(self.state_dir)
        record_availability(
            self.state_dir,
            week={"unavailable_days": ["wed"], "note": "something came up"},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        result = self.settle(before_hash=before_hash, now=NOW + dt.timedelta(hours=1))
        self.assertTrue(result["superseded"])
        self.assertIsNone(load_evidence(self.state_dir)["availability"]["recurring"])
        self.assertEqual(1, len(load_evidence(self.state_dir)["availability"]["week_overrides"]))

    def test_later_athlete_updates_keep_the_marker_and_their_own_days(self):
        self.settle()
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["tue", "thu"]},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(days=1),
        )
        stored = load_evidence(self.state_dir)
        self.assertEqual(["tue", "thu"], stored["availability"]["recurring"]["available_days"])
        self.assertEqual(
            {"plan_hash": self.PLAN_HASH, "settled": True},
            stored["initialization_availability"],
        )
        replay = self.settle(days=["mon", "wed", "sat"], now=NOW + dt.timedelta(days=2))
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(
            ["tue", "thu"],
            load_evidence(self.state_dir)["availability"]["recurring"]["available_days"],
        )


class WeekStatementTests(unittest.TestCase):
    """A week statement layers onto the recurring default; it never replaces it.

    Every test starts from the same recurring Mon/Wed/Fri default, set once here, so each
    one exercises a different way a week statement then alters it for its own week.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

    def _effective(self, week_start: str) -> dict[str, Any] | None:
        return effective_availability(
            load_evidence(self.state_dir), week_start=dt.date.fromisoformat(week_start)
        )

    def test_an_unavailable_day_this_week_is_subtracted_from_the_recurring_default(self):
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        effective = self._effective(THIS_WEEK)
        self.assertEqual(["mon", "fri"], effective["available_days"])
        self.assertEqual(["wed"], effective["unavailable_days"])
        self.assertEqual("recurring_adjusted", effective["basis"])
        # The recurring default itself, and any week with no statement, is untouched.
        next_week = self._effective(NEXT_WEEK)
        self.assertEqual(["mon", "wed", "fri"], next_week["available_days"])
        self.assertEqual("recurring", next_week["basis"])

    def test_an_available_day_this_week_is_added_to_the_recurring_default(self):
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "available_days": ["sat"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        effective = self._effective(THIS_WEEK)
        self.assertEqual(["mon", "wed", "fri", "sat"], effective["available_days"])
        self.assertEqual([], effective["unavailable_days"])
        self.assertEqual("recurring_adjusted", effective["basis"])

    def test_only_days_restates_the_week_in_full(self):
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "only_days": ["tue", "thu"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        # "Only" Tue/Thu means the rest of the recurring default -- Mon/Wed/Fri, which
        # the athlete never mentioned -- is out for this week too, not merely unlisted.
        effective = self._effective(THIS_WEEK)
        self.assertEqual(["tue", "thu"], effective["available_days"])
        self.assertEqual(["mon", "wed", "fri"], effective["unavailable_days"])
        self.assertEqual("recurring_adjusted", effective["basis"])

    def test_only_days_combined_with_a_day_list_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            record_availability(
                self.state_dir,
                week={"week_start": THIS_WEEK, "only_days": ["tue"], "available_days": ["sat"]},
                timezone_name=TIMEZONE,
                now=NOW,
            )

    def test_two_week_statements_about_one_week_compose_in_order(self):
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["fri"]},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(hours=2),
        )

        # "Wednesday's out" then "Friday too": Monday is what's left of Mon/Wed/Fri.
        effective = self._effective(THIS_WEEK)
        self.assertEqual(["mon"], effective["available_days"])
        self.assertEqual(["wed", "fri"], effective["unavailable_days"])
        # Both statements are on record; composing at read time is not the same as
        # collapsing them into one on write.
        self.assertEqual(2, len(load_evidence(self.state_dir)["availability"]["week_overrides"]))

    def test_the_same_week_statement_sent_twice_is_stored_once_and_says_so(self):
        first = record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "only_days": ["mon", "wed"], "note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        second = record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "only_days": ["mon", "wed"], "note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(minutes=5),
        )

        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        # The answer is the statement already standing, original recorded_at included.
        self.assertEqual(first["week"], second["week"])
        stored = load_evidence(self.state_dir)["availability"]["week_overrides"]
        self.assertEqual(1, len(stored))
        # This was the bug: a retried statement must reach the coach as one note, not
        # as ["出差", "出差"].
        self.assertEqual(["出差"], self._effective(THIS_WEEK)["week_constraints"])

    def test_repeating_an_earlier_statement_after_a_change_still_composes(self):
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "only_days": ["mon", "wed"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(hours=1),
        )
        result = record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "only_days": ["mon", "wed"]},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(hours=2),
        )

        # Identical to the first statement, but not to the one standing -- so it is a
        # real restatement that must bring Wednesday back, not be skipped as a replay.
        self.assertFalse(result["idempotent_replay"])
        self.assertEqual(["mon", "wed"], result["effective_this_week"]["available_days"])
        self.assertEqual(
            3, len(load_evidence(self.state_dir)["availability"]["week_overrides"])
        )

    def test_the_replay_check_is_scoped_to_the_statement_week(self):
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["wed"], "note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        record_availability(
            self.state_dir,
            week={"week_start": NEXT_WEEK, "unavailable_days": ["wed"], "note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(hours=1),
        )
        replay = record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["wed"], "note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(hours=2),
        )

        # The same constraint stated about another week is a new statement, and it
        # does not hide this week's statement from its own replay.
        self.assertTrue(replay["idempotent_replay"])
        stored = load_evidence(self.state_dir)["availability"]["week_overrides"]
        self.assertEqual([THIS_WEEK, NEXT_WEEK], [item["week_start"] for item in stored])

    def test_a_week_replay_beside_a_recurring_update_still_writes_the_recurring(self):
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        result = record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["tue", "thu"]},
            week={"week_start": THIS_WEEK, "note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(minutes=5),
        )

        # The recurring half wrote, so the call was not a no-op -- but the week half
        # still recognised its replay and left the statement stored once.
        self.assertFalse(result["idempotent_replay"])
        stored = load_evidence(self.state_dir)["availability"]
        self.assertEqual(["tue", "thu"], stored["recurring"]["available_days"])
        self.assertEqual(1, len(stored["week_overrides"]))

    def test_a_recurring_replay_beside_a_new_week_statement_still_writes_the_week(self):
        result = record_availability(
            self.state_dir,
            # The same Mon/Wed/Fri setUp already stored, so this half is a replay.
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            week={"week_start": THIS_WEEK, "unavailable_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW + dt.timedelta(minutes=5),
        )

        # The mirror of the case above, and the one a skipped write could swallow: the
        # half with something new to say is the week, and it has to land.
        self.assertFalse(result["idempotent_replay"])
        self.assertEqual(["mon", "fri"], result["effective_this_week"]["available_days"])
        stored = load_evidence(self.state_dir)["availability"]
        self.assertEqual(1, len(stored["week_overrides"]))
        # The replayed half kept the recorded_at it was first stored with.
        self.assertEqual("2026-08-13T04:00:00Z", stored["recurring"]["recorded_at"])

    def test_a_week_statement_can_take_back_a_day_it_previously_removed(self):
        # Both calls share one instant: recorded_at alone cannot order them, so this also
        # exercises the list-position tie-break that keeps composition deterministic.
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "available_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        effective = self._effective(THIS_WEEK)
        self.assertEqual(["mon", "wed", "fri"], effective["available_days"])
        self.assertEqual([], effective["unavailable_days"])

    def test_a_week_statement_with_no_week_start_targets_the_current_week(self):
        result = record_availability(
            self.state_dir,
            week={"unavailable_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        self.assertEqual(THIS_WEEK, result["week"]["week_start"])
        self.assertEqual(["mon", "fri"], result["effective_this_week"]["available_days"])

    def test_a_week_start_naming_any_day_in_the_week_resolves_to_its_monday(self):
        # 2026-08-19 is NEXT_WEEK's Wednesday, not its Monday -- the athlete says "next
        # Wednesday" and means the week it falls in.
        result = record_availability(
            self.state_dir,
            week={"week_start": "2026-08-19", "available_days": ["sat"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        self.assertEqual(NEXT_WEEK, result["week"]["week_start"])

    def test_a_week_statement_expires_by_the_calendar_moving_not_by_being_deleted(self):
        record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["wed"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        self.assertEqual(["wed"], self._effective(THIS_WEEK)["unavailable_days"])
        self.assertEqual("recurring", self._effective(NEXT_WEEK)["basis"])
        # Still on record: it is what the athlete said about that week, and nothing about
        # the week ending makes it untrue.
        stored = load_evidence(self.state_dir)["availability"]["week_overrides"]
        self.assertEqual([THIS_WEEK], [item["week_start"] for item in stored])

    def test_a_week_that_has_already_passed_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            record_availability(
                self.state_dir,
                week={"week_start": LAST_WEEK, "available_days": ["tue"]},
                timezone_name=TIMEZONE,
                now=NOW,
            )

    def test_the_current_week_is_still_writable_mid_week(self):
        # NOW is a Thursday: the week has begun but has days left in it, which is exactly
        # when "Wednesday is gone this week" gets said.
        result = record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "unavailable_days": ["fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        self.assertEqual(THIS_WEEK, result["week"]["week_start"])
        self.assertEqual(THIS_WEEK, result["effective_this_week"]["week_start"])
        self.assertEqual("recurring_adjusted", result["effective_this_week"]["basis"])

    def test_a_week_statement_naming_no_day_at_all_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            record_availability(
                self.state_dir,
                week={"week_start": NEXT_WEEK},
                timezone_name=TIMEZONE,
                now=NOW,
            )

    def test_week_start_for_names_the_monday_of_the_natural_week(self):
        self.assertEqual(dt.date(2026, 8, 10), week_start_for(dt.date(2026, 8, 13)))
        self.assertEqual(dt.date(2026, 8, 10), week_start_for(dt.date(2026, 8, 10)))
        self.assertEqual(dt.date(2026, 8, 10), week_start_for(dt.date(2026, 8, 16)))


class EffectiveAvailabilityWithoutRecurringTests(unittest.TestCase):
    """A week statement can stand on its own, and silence is not the same as "no days"."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def test_nothing_stated_for_the_week_returns_none(self):
        self.assertIsNone(
            effective_availability(
                load_evidence(self.state_dir), week_start=dt.date.fromisoformat(THIS_WEEK)
            )
        )

    def test_a_week_statement_with_no_recurring_default_answers_on_its_own(self):
        result = record_availability(
            self.state_dir,
            week={"week_start": THIS_WEEK, "available_days": ["tue", "thu"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        self.assertEqual(["tue", "thu"], result["effective_this_week"]["available_days"])
        self.assertEqual("week", result["effective_this_week"]["basis"])


class ExerciseKeyTests(unittest.TestCase):
    """The identity a correction has to match, independent of ``record_strength_report``."""

    def test_case_and_separators_fold_to_the_same_key(self):
        self.assertEqual(exercise_key("bench press"), exercise_key("Bench Press"))
        self.assertEqual(exercise_key("bench press"), exercise_key("bench_press"))
        self.assertEqual(exercise_key("bench press"), exercise_key("bench-press"))
        self.assertEqual(exercise_key("bench press"), exercise_key("  BENCH   press "))

    def test_different_movements_keep_different_keys(self):
        # Nothing wider than case/separator folding: "bench" is not "bench press".
        self.assertNotEqual(exercise_key("bench press"), exercise_key("bench"))


class StrengthReportTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _report(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "date": TODAY,
            "exercise": "bench press",
            "category": "chest",
            "sets": [{"set": 1, "weight_kg": 65, "reps": 4}],
        }
        payload.update(overrides)
        return record_strength_report(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def test_one_report_is_stored_verbatim_with_every_set_field_present(self):
        result = self._report()

        self.assertFalse(result["idempotent_replay"])
        self.assertIsNone(result["replaced"])
        self.assertEqual(1, result["report_count"])
        report = result["report"]
        self.assertEqual(ATHLETE_REPORTED_SOURCE, report["source"])
        self.assertEqual("2026-08-13T04:00:00Z", report["recorded_at"])
        # Omitted measurements become explicit nulls; nothing is estimated into them.
        self.assertEqual(
            {"set": 1, "weight_kg": 65, "assist_kg": None, "reps": 4, "rpe": None},
            report["sets"][0],
        )

    def test_only_exercise_and_sets_are_required(self):
        result = record_strength_report(
            self.state_dir,
            exercise="deadlift",
            sets=[{"weight_kg": 100, "reps": 3}],
            timezone_name=TIMEZONE,
            now=NOW,
        )

        report = result["report"]
        self.assertEqual(TODAY, report["date"])
        self.assertIsNone(report["category"])
        self.assertEqual(1, len(report["sets"]))
        self.assertEqual(1, report["sets"][0]["set"])

    def test_a_non_string_category_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            self._report(category=123)

    def test_the_same_report_sent_twice_is_stored_once_and_says_so(self):
        first = self._report()
        second = self._report()

        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertIsNone(second["replaced"])
        self.assertEqual(first["report_id"], second["report_id"])
        self.assertEqual(1, second["report_count"])
        self.assertEqual(1, len(load_evidence(self.state_dir)["strength_reports"]))

    def test_correcting_a_lift_replaces_the_report_instead_of_doubling_it(self):
        first = self._report(sets=[{"weight_kg": 65, "reps": 4}])
        second = self._report(sets=[{"weight_kg": 70, "reps": 4}])

        self.assertFalse(second["idempotent_replay"])
        self.assertEqual(first["report"], second["replaced"])
        self.assertEqual(1, second["report_count"])
        stored = load_evidence(self.state_dir)["strength_reports"]
        # This was the bug: a correction must leave exactly one report holding the
        # corrected weight, never two reports the coach would read as double the volume.
        self.assertEqual(1, len(stored))
        self.assertEqual(
            [{"set": 1, "weight_kg": 70, "assist_kg": None, "reps": 4, "rpe": None}],
            stored[0]["sets"],
        )

    def test_different_spellings_of_one_movement_correct_each_other(self):
        first = self._report(exercise="bench press", sets=[{"weight_kg": 65, "reps": 4}])
        second = self._report(exercise="Bench Press", sets=[{"weight_kg": 70, "reps": 4}])
        third = self._report(exercise="bench_press", sets=[{"weight_kg": 72, "reps": 4}])

        self.assertEqual(first["report"], second["replaced"])
        self.assertEqual(second["report"], third["replaced"])
        self.assertEqual(1, third["report_count"])
        stored = load_evidence(self.state_dir)["strength_reports"]
        self.assertEqual(1, len(stored))
        self.assertEqual(72, stored[0]["sets"][0]["weight_kg"])

    def test_a_different_exercise_or_day_is_a_new_report_not_a_replacement(self):
        self._report(exercise="bench press", sets=[{"weight_kg": 65, "reps": 4}])
        different_exercise = self._report(exercise="squat", sets=[{"weight_kg": 100, "reps": 5}])
        different_day = self._report(
            date="2026-08-12", exercise="bench press", sets=[{"weight_kg": 65, "reps": 4}]
        )

        self.assertIsNone(different_exercise["replaced"])
        self.assertIsNone(different_day["replaced"])
        self.assertEqual(3, len(load_evidence(self.state_dir)["strength_reports"]))

    def test_a_date_in_the_athletes_future_is_refused(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            self._report(date="2026-08-14")

        self.assertIn("future", str(caught.exception))
        self.assertFalse(evidence_path(self.state_dir).exists())

    def test_today_in_the_athletes_own_timezone_is_not_the_future(self):
        # NOW is 2026-08-13T04:00Z, which is midday on the 13th in Taipei (UTC+8) and
        # still the evening of the 12th in Honolulu (UTC-10). The athlete's own zone
        # decides which of the two "today" is, never the server's.
        self._report(date=TODAY)
        with self.assertRaises(AthleteEvidenceError):
            record_strength_report(
                Path(self._tmp.name) / "other-owner",
                date=TODAY,
                exercise="bench press",
                category="chest",
                sets=[{"set": 1, "weight_kg": 65, "reps": 4}],
                timezone_name="Pacific/Honolulu",
                now=NOW,
            )

    def test_a_set_field_this_shape_never_had_is_refused(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            self._report(sets=[{"set": 1, "weigth_kg": 65}])

        self.assertIn("weigth_kg", str(caught.exception))

    def test_a_set_without_a_number_is_numbered_by_its_position(self):
        result = self._report(
            sets=[{"weight_kg": 65, "reps": 4}, {"weight_kg": 60, "reps": 6}]
        )

        self.assertEqual([1, 2], [item["set"] for item in result["report"]["sets"]])

    def test_set_values_must_hold_the_types_strength_execution_already_uses(self):
        for sets in (
            [{"set": 0, "reps": 4}],
            [{"set": 1, "reps": 4.5}],
            [{"set": 1, "weight_kg": "65"}],
            [{"set": 1, "rpe": True}],
        ):
            with self.subTest(sets=sets):
                with self.assertRaises(AthleteEvidenceError):
                    self._report(sets=sets)

    def test_an_empty_or_missing_exercise_is_refused(self):
        for overrides in ({"exercise": ""}, {"category": "  "}, {"sets": []}):
            with self.subTest(**overrides):
                with self.assertRaises(AthleteEvidenceError):
                    self._report(**overrides)


class ReportedStrengthSessionsTests(unittest.TestCase):
    """Reported lifts, shaped for the group ``context_builder`` assembles (issue #47)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _record(self, **payload: Any) -> None:
        record_strength_report(
            self.state_dir,
            timezone_name=TIMEZONE,
            now=payload.pop("now", NOW),
            **payload,
        )

    def test_nothing_reported_returns_an_empty_list(self):
        self.assertEqual(
            [], reported_strength_sessions(load_evidence(self.state_dir), _window())
        )

    def test_sessions_are_ordered_dates_newest_first_then_exercise_alphabetically(self):
        self._record(
            date="2026-08-11",
            exercise="squat",
            category="legs",
            sets=[{"set": 1, "weight_kg": 80, "reps": 5}],
        )
        self._record(
            date=TODAY,
            exercise="bench press",
            category="chest",
            sets=[{"set": 1, "weight_kg": 65, "reps": 4}],
        )
        self._record(
            date=TODAY,
            exercise="pull-up",
            category="back",
            sets=[{"set": 1, "assist_kg": 15, "reps": 8}],
        )

        sessions = reported_strength_sessions(load_evidence(self.state_dir), _window())

        # Dates newest first, exercises alphabetical within a date.
        self.assertEqual(
            [(TODAY, "bench press"), (TODAY, "pull-up"), ("2026-08-11", "squat")],
            [(item["date"], item["exercise"]) for item in sessions],
        )
        self.assertTrue(all(item["source"] == ATHLETE_REPORTED_SOURCE for item in sessions))

    def test_two_different_movements_on_the_same_day_both_survive_as_separate_sessions(self):
        self._record(date=TODAY, exercise="bench press", sets=[{"weight_kg": 65, "reps": 4}])
        self._record(date=TODAY, exercise="squat", sets=[{"weight_kg": 100, "reps": 5}])

        sessions = reported_strength_sessions(load_evidence(self.state_dir), _window())

        self.assertEqual(
            [(TODAY, "bench press"), (TODAY, "squat")],
            [(item["date"], item["exercise"]) for item in sessions],
        )

    def test_a_category_less_report_still_reaches_the_sessions_list(self):
        # A missing category used to be treated as damage and dropped; it is the ordinary
        # case now, since a plan or the provider's own session label usually implies it.
        self._record(date=TODAY, exercise="farmer carry", sets=[{"weight_kg": 24, "reps": 20}])

        sessions = reported_strength_sessions(load_evidence(self.state_dir), _window())

        self.assertEqual(1, len(sessions))
        self.assertIsNone(sessions[0]["category"])

    def test_a_correction_reaches_the_sessions_list_as_one_session_not_two(self):
        self._record(date=TODAY, exercise="bench press", sets=[{"weight_kg": 65, "reps": 4}])
        self._record(
            date=TODAY,
            exercise="bench press",
            sets=[{"weight_kg": 70, "reps": 4}],
            now=NOW + dt.timedelta(minutes=20),
        )

        sessions = reported_strength_sessions(load_evidence(self.state_dir), _window())

        self.assertEqual(1, len(sessions))
        self.assertEqual(
            [{"set": 1, "weight_kg": 70, "assist_kg": None, "reps": 4, "rpe": None}],
            sessions[0]["sets"],
        )

    def test_a_report_outside_the_window_is_not_in_the_list(self):
        self._record(
            date="2026-06-01",
            exercise="squat",
            category="legs",
            sets=[{"set": 1, "weight_kg": 80, "reps": 5}],
        )

        self.assertEqual(
            [], reported_strength_sessions(load_evidence(self.state_dir), _window())
        )

    def test_the_unwindowed_reader_still_holds_a_report_the_windowed_one_drops(self):
        """issue #101: the 42-day cycle-planning slice must stay exactly as narrow as it
        always was -- the complete history lives only behind the unwindowed reader."""
        self._record(
            date="2026-06-01",
            exercise="squat",
            category="legs",
            sets=[{"set": 1, "weight_kg": 80, "reps": 5}],
        )

        self.assertEqual(
            [], reported_strength_sessions(load_evidence(self.state_dir), _window())
        )
        unwindowed = all_reported_strength_sessions(load_evidence(self.state_dir))
        self.assertEqual(1, len(unwindowed))
        self.assertEqual("2026-06-01", unwindowed[0]["date"])

    def test_the_unwindowed_reader_matches_the_windowed_one_inside_the_window(self):
        """Same normalizer either way -- shape, sort order, and damaged-row handling
        must never come to disagree between the two readers."""
        self._record(
            date="2026-08-11",
            exercise="squat",
            category="legs",
            sets=[{"set": 1, "weight_kg": 80, "reps": 5}],
        )
        self._record(
            date=TODAY,
            exercise="bench press",
            category="chest",
            sets=[{"set": 1, "weight_kg": 65, "reps": 4}],
        )

        evidence = load_evidence(self.state_dir)
        self.assertEqual(
            reported_strength_sessions(evidence, _window()),
            all_reported_strength_sessions(evidence),
        )


class BeforeAnyPlanTests(unittest.TestCase):
    """Stating availability before deciding what to train is the ordinary first use.

    ``init_store`` refuses a directory that is already in use, and a stored statement made
    before the plan existed would otherwise read as exactly that -- an athlete who
    answered "which days can you train" in the first message would be unable to
    initialize at all.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"
        self.plan = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "examples"
                / "garmin-coach-loop-28-day"
                / "plan-state-v1.json"
            ).read_text(encoding="utf-8")
        )

    def test_a_plan_still_initializes_after_availability_was_stated(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        result = init_store(self.state_dir, self.plan)

        self.assertEqual("initialized", result["status"])
        self.assertEqual("passed", doctor_store(self.state_dir)["status"])
        # And the statement survives the initialization that followed it.
        self.assertEqual(
            ["mon", "wed", "fri"],
            load_evidence(self.state_dir)["availability"]["recurring"]["available_days"],
        )

    def test_anything_else_in_the_directory_still_refuses_initialization(self):
        self.state_dir.mkdir(parents=True)
        (self.state_dir / "something-else.json").write_text("{}", encoding="utf-8")

        with self.assertRaises(StateStoreError):
            init_store(self.state_dir, self.plan)


class OwnerIsolationTests(unittest.TestCase):
    def test_one_athletes_statements_never_reach_another_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "owner-a"
            second = Path(tmp) / "owner-b"

            record_availability(
                first,
                recurring={"basis": "athlete_stated", "available_days": ["mon", "wed"]},
                timezone_name=TIMEZONE,
                now=NOW,
            )
            record_strength_report(
                first,
                date=TODAY,
                exercise="bench press",
                category="chest",
                sets=[{"set": 1, "weight_kg": 65, "reps": 4}],
                timezone_name=TIMEZONE,
                now=NOW,
            )
            record_availability(
                second,
                recurring={"basis": "athlete_stated", "available_days": ["tue", "thu"]},
                timezone_name=TIMEZONE,
                now=NOW,
            )

            first_evidence = load_evidence(first)
            second_evidence = load_evidence(second)
            self.assertEqual(
                ["mon", "wed"], first_evidence["availability"]["recurring"]["available_days"]
            )
            self.assertEqual(
                ["tue", "thu"], second_evidence["availability"]["recurring"]["available_days"]
            )
            self.assertEqual(1, len(first_evidence["strength_reports"]))
            self.assertEqual([], second_evidence["strength_reports"])


if __name__ == "__main__":
    unittest.main()


def _strength_session(**overrides: Any) -> dict[str, Any]:
    """A prescribed strength session, in the shape PlanState actually stores one."""
    session: dict[str, Any] = {
        "session_id": "strength-thu-01",
        "sport": "strength",
        "scheduled_date": TODAY,
        "purpose": "胸日",
        "plan": {
            "kind": "movement_list",
            "movements": [
                {
                    "exercise": "bench press",
                    "display_name": "臥推",
                    "sets": 4,
                    "reps": 5,
                    "load_kg": 65,
                    "assist_kg": None,
                    "load_basis": "measured_baseline",
                },
                {
                    "exercise": "pull up",
                    "display_name": "引體向上",
                    "sets": 3,
                    "reps": 8,
                    "load_kg": None,
                    "assist_kg": 15,
                    "load_basis": "measured_baseline",
                },
            ],
        },
    }
    session.update(overrides)
    return session


class PrescribedStrengthConfirmationTests(unittest.TestCase):
    """Issue #76: the plan already holds the sets, so confirming is one sentence.

    Running closes its own loop -- delivered, executed, returned, reconciled. Lifting has
    no return path a device can supply, so the athlete's word is the evidence, and making
    them dictate a prescription back is the friction that produced a phantom baseline.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _confirm(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"session": _strength_session()}
        payload.update(overrides)
        return confirm_prescribed_strength(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def test_confirming_records_every_prescribed_set_without_dictating_them(self):
        result = self._confirm()

        self.assertEqual(PRESCRIBED_CONFIRMED_SOURCE, result["source"])
        self.assertEqual(TODAY, result["date"])
        self.assertEqual(2, result["report_count"])
        bench = result["movements"][0]["report"]
        self.assertEqual("bench press", bench["exercise"])
        # The session's own purpose becomes the category: the athlete's label for the
        # session, never a question put to them about which body part a lift trains.
        self.assertEqual("胸日", bench["category"])
        self.assertEqual(PRESCRIBED_CONFIRMED_SOURCE, bench["source"])
        self.assertEqual(
            [
                {"set": number, "weight_kg": 65, "assist_kg": None, "reps": 5, "rpe": None}
                for number in (1, 2, 3, 4)
            ],
            bench["sets"],
        )
        # An assisted movement keeps its assistance and stays weightless, rather than
        # having a load invented for it.
        pull_up = result["movements"][1]["report"]
        self.assertEqual(3, len(pull_up["sets"]))
        self.assertEqual(
            {"set": 1, "weight_kg": None, "assist_kg": 15, "reps": 8, "rpe": None},
            pull_up["sets"][0],
        )

    def test_a_deviation_overwrites_only_the_set_it_names(self):
        result = self._confirm(
            deviations=[{"exercise": "bench press", "set": 4, "reps": 3}]
        )

        bench = result["movements"][0]["report"]
        self.assertEqual([5, 5, 5, 3], [item["reps"] for item in bench["sets"]])
        # The load was not mentioned, so it stays exactly as prescribed.
        self.assertEqual([65, 65, 65, 65], [item["weight_kg"] for item in bench["sets"]])
        # And the movement nobody mentioned is untouched.
        self.assertEqual(
            [8, 8, 8], [item["reps"] for item in result["movements"][1]["report"]["sets"]]
        )

    def test_confirming_twice_is_a_replay_and_stores_nothing_twice(self):
        first = self._confirm()
        again = self._confirm()

        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(2, again["report_count"])
        self.assertEqual(
            [item["report_id"] for item in first["movements"]],
            [item["report_id"] for item in again["movements"]],
        )

    def test_a_correction_after_confirming_replaces_rather_than_appends(self):
        self._confirm()
        corrected = record_strength_report(
            self.state_dir,
            timezone_name=TIMEZONE,
            now=NOW,
            date=TODAY,
            exercise="bench press",
            sets=[{"set": number, "weight_kg": 70, "reps": 5} for number in (1, 2, 3, 4)],
        )

        # One record per movement per day still holds across the two ways of writing one,
        # and the later statement wins: a measured recollection displaces a confirmation.
        self.assertEqual(2, corrected["report_count"])
        self.assertEqual(PRESCRIBED_CONFIRMED_SOURCE, corrected["replaced"]["source"])
        self.assertEqual(ATHLETE_REPORTED_SOURCE, corrected["report"]["source"])

    def test_the_context_group_keeps_the_two_kinds_of_statement_apart(self):
        self._confirm()
        record_strength_report(
            self.state_dir,
            timezone_name=TIMEZONE,
            now=NOW,
            date="2026-08-11",
            exercise="squat",
            sets=[{"set": 1, "weight_kg": 80, "reps": 5}],
        )

        by_exercise = {
            session["exercise"]: session["source"]
            for session in reported_strength_sessions(load_evidence(self.state_dir), _window())
        }
        self.assertEqual(
            {
                "bench press": PRESCRIBED_CONFIRMED_SOURCE,
                "pull up": PRESCRIBED_CONFIRMED_SOURCE,
                "squat": ATHLETE_REPORTED_SOURCE,
            },
            by_exercise,
        )

    def test_a_session_still_in_the_future_cannot_have_been_done(self):
        with self.assertRaisesRegex(AthleteEvidenceError, "still in the future"):
            self._confirm(session=_strength_session(scheduled_date=NEXT_WEEK))

    def test_a_session_with_nothing_prescribed_says_so_instead_of_recording_nothing(self):
        with self.assertRaisesRegex(AthleteEvidenceError, "prescribes no movements"):
            self._confirm(
                session=_strength_session(plan={"kind": "unstructured"})
            )

    def test_a_running_session_is_not_confirmable_this_way(self):
        with self.assertRaisesRegex(AthleteEvidenceError, "only a strength session"):
            self._confirm(session=_strength_session(sport="running"))

    def test_a_deviation_naming_a_movement_the_session_does_not_hold_is_refused(self):
        # Naming the wrong movement means the athlete and the coach are talking about
        # different sessions; recording the prescription as if they agreed would bury it.
        with self.assertRaisesRegex(AthleteEvidenceError, "is not in this session"):
            self._confirm(deviations=[{"exercise": "deadlift", "set": 1, "reps": 3}])

    def test_a_deviation_beyond_the_prescribed_sets_is_refused(self):
        with self.assertRaisesRegex(AthleteEvidenceError, "beyond the 4 set"):
            self._confirm(deviations=[{"exercise": "bench press", "set": 5, "reps": 3}])

    def test_a_deviation_that_names_nothing_that_differed_is_refused(self):
        with self.assertRaisesRegex(AthleteEvidenceError, "names no measurement"):
            self._confirm(deviations=[{"exercise": "bench press", "set": 4}])

    def test_nothing_is_written_when_a_deviation_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            self._confirm(deviations=[{"exercise": "deadlift", "set": 1, "reps": 3}])

        # One statement, one outcome: a refused confirmation leaves no half-written
        # session behind for the next context to read as evidence.
        self.assertEqual([], load_evidence(self.state_dir)["strength_reports"])

    def test_a_movement_prescribed_twice_joins_into_one_continuous_run_of_sets(self):
        """Top sets and a back-off set are two rows for one movement, not a broken plan.

        The owner's own plan does exactly this -- `臥推 4x5 65公斤` then `臥推 1x5 60公斤` --
        and evidence holds one record per movement per day, so the rows join. Numbering
        continuously is also what makes "the last set" mean the last set of the movement.
        """
        bench = _strength_session()["plan"]["movements"][0]
        result = self._confirm(
            session=_strength_session(
                plan={
                    "kind": "movement_list",
                    "movements": [bench, {**bench, "sets": 1, "load_kg": 60}],
                }
            )
        )

        self.assertEqual(1, result["report_count"])
        sets = result["movements"][0]["report"]["sets"]
        self.assertEqual([1, 2, 3, 4, 5], [item["set"] for item in sets])
        self.assertEqual([65, 65, 65, 65, 60], [item["weight_kg"] for item in sets])

    def test_a_deviation_addresses_the_joined_numbering(self):
        bench = _strength_session()["plan"]["movements"][0]
        result = self._confirm(
            session=_strength_session(
                plan={
                    "kind": "movement_list",
                    "movements": [bench, {**bench, "sets": 1, "load_kg": 60}],
                }
            ),
            deviations=[{"exercise": "bench press", "set": 5, "reps": 3}],
        )

        sets = result["movements"][0]["report"]["sets"]
        self.assertEqual([5, 5, 5, 5, 3], [item["reps"] for item in sets])
        self.assertEqual(60, sets[4]["weight_kg"])


class RetractStrengthReportTests(unittest.TestCase):
    """Taking a lift back rather than correcting it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _report(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "date": TODAY,
            "exercise": "bench press",
            "category": "chest",
            "sets": [{"set": 1, "weight_kg": 65, "reps": 4}],
        }
        payload.update(overrides)
        return record_strength_report(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def _retract(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"exercise": "bench press"}
        payload.update(overrides)
        return retract_strength_report(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def test_record_and_retraction_share_one_identity_rule(self):
        """The retraction finds what the report wrote, through any spelling of it.

        Both paths now locate a record through the same helper, so the normalization
        that lets "Bench  Press" correct "bench press" is also what lets it be taken
        back -- a fix to record identity cannot land on one side only.
        """
        self._report(exercise="bench press")

        result = self._retract(exercise="  Bench  Press ")

        self.assertIsNotNone(result["removed"])
        self.assertEqual(0, result["report_count"])

    def test_retracting_removes_the_record_and_echoes_it_in_full(self):
        stored = self._report()["report"]

        result = self._retract()

        self.assertTrue(result["retracted"])
        self.assertEqual(stored, result["removed"])
        self.assertEqual(0, result["report_count"])
        self.assertIsNone(result["note"])
        self.assertIsNone(result["on_record_that_day"])
        self.assertEqual([], load_evidence(self.state_dir)["strength_reports"])

    def test_only_the_named_movement_on_the_named_day_is_removed(self):
        self._report(exercise="bench press", sets=[{"weight_kg": 65, "reps": 4}])
        self._report(exercise="squat", sets=[{"weight_kg": 100, "reps": 5}])
        self._report(
            date="2026-08-12", exercise="bench press", sets=[{"weight_kg": 60, "reps": 5}]
        )

        result = self._retract()

        self.assertEqual(2, result["report_count"])
        stored = load_evidence(self.state_dir)["strength_reports"]
        self.assertEqual(
            {("2026-08-13", "squat"), ("2026-08-12", "bench press")},
            {(item["date"], item["exercise"]) for item in stored},
        )

    def test_retracting_a_prescribed_confirmation_works(self):
        """A confirmed session is removed the same way a described one is (source is not a key)."""
        confirmed = confirm_prescribed_strength(
            self.state_dir, session=_strength_session(), timezone_name=TIMEZONE, now=NOW
        )
        bench = confirmed["movements"][0]["report"]
        self.assertEqual(PRESCRIBED_CONFIRMED_SOURCE, bench["source"])

        result = self._retract(exercise="bench press", date=TODAY)

        self.assertEqual(bench, result["removed"])
        self.assertEqual(PRESCRIBED_CONFIRMED_SOURCE, result["removed"]["source"])
        remaining = load_evidence(self.state_dir)["strength_reports"]
        self.assertEqual(1, len(remaining))
        self.assertEqual("pull up", remaining[0]["exercise"])

    def test_a_second_retraction_is_an_idempotent_no_op(self):
        self._report()
        first = self._retract()
        second = self._retract()

        self.assertTrue(first["retracted"])
        self.assertIsNotNone(first["removed"])
        self.assertTrue(second["retracted"])
        self.assertIsNone(second["removed"])
        self.assertEqual(0, second["report_count"])
        self.assertIn("bench press", second["note"])

    def test_sets_category_or_notes_alongside_a_retraction_are_refused(self):
        self._report()
        for overrides in (
            {"sets": [{"weight_kg": 65, "reps": 4}]},
            {"category": "chest"},
            {"notes": ["最後一組沒做完"]},
        ):
            with self.subTest(**overrides):
                with self.assertRaises(AthleteEvidenceError):
                    self._retract(**overrides)
        # Refused before anything was touched: the report is still there.
        self.assertEqual(1, len(load_evidence(self.state_dir)["strength_reports"]))

    def test_a_future_date_is_refused(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            self._retract(date="2026-08-14")
        self.assertIn("future", str(caught.exception))

    def test_an_empty_exercise_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            self._retract(exercise="")

    def test_on_record_that_day_names_what_is_there_instead(self):
        self._report(exercise="squat", sets=[{"weight_kg": 100, "reps": 5}])
        self._report(exercise="deadlift", sets=[{"weight_kg": 120, "reps": 3}])

        result = self._retract(exercise="bench press")

        self.assertIsNone(result["removed"])
        self.assertEqual(["deadlift", "squat"], result["on_record_that_day"])
        self.assertIn("bench press", result["note"])
        self.assertIn("deadlift", result["note"])
        self.assertIn("squat", result["note"])

    def test_on_record_that_day_is_empty_when_nothing_is_there(self):
        result = self._retract()

        self.assertEqual([], result["on_record_that_day"])
        self.assertNotIn("on record for that day", result["note"])


class BodyMeasurementTests(unittest.TestCase):
    """A number the athlete read off a scale, stored raw and corrected by restating."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _record(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"weight_kg": 72.5}
        payload.update(overrides)
        return record_body_measurement(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def test_one_measurement_is_stored_verbatim_with_its_provenance(self):
        result = self._record()

        self.assertFalse(result["idempotent_replay"])
        self.assertIsNone(result["replaced"])
        self.assertEqual(1, result["measurement_count"])
        measurement = result["measurement"]
        self.assertEqual(TODAY, measurement["date"])
        self.assertEqual(72.5, measurement["weight_kg"])
        # A figure the athlete did not state is an explicit null, never an estimate.
        self.assertIsNone(measurement["body_fat_pct"])
        self.assertEqual(ATHLETE_REPORTED_SOURCE, measurement["source"])
        self.assertEqual("2026-08-13T04:00:00Z", measurement["recorded_at"])

    def test_either_figure_alone_is_a_complete_statement(self):
        result = self._record(weight_kg=None, body_fat_pct=18.4)

        self.assertEqual(18.4, result["measurement"]["body_fat_pct"])
        self.assertIsNone(result["measurement"]["weight_kg"])

    def test_stating_neither_figure_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            self._record(weight_kg=None)

    def test_correcting_a_weight_replaces_the_day_instead_of_doubling_it(self):
        first = self._record(weight_kg=72.5)
        second = self._record(weight_kg=72.3)

        self.assertFalse(second["idempotent_replay"])
        self.assertEqual(first["measurement"], second["replaced"])
        self.assertEqual(1, second["measurement_count"])
        stored = load_evidence(self.state_dir)["body_measurements"]
        # The whole point: "72.5, sorry, 72.3" is one weigh-in, and two rows would show
        # the coach 200 grams of movement that never happened.
        self.assertEqual(1, len(stored))
        self.assertEqual(72.3, stored[0]["weight_kg"])

    def test_stating_the_second_figure_later_keeps_the_first(self):
        self._record(weight_kg=72.5)
        result = self._record(weight_kg=None, body_fat_pct=18.4)

        self.assertEqual(72.5, result["measurement"]["weight_kg"])
        self.assertEqual(18.4, result["measurement"]["body_fat_pct"])
        self.assertEqual(1, result["measurement_count"])

    def test_the_same_measurement_sent_twice_is_stored_once_and_says_so(self):
        first = self._record()
        second = self._record()

        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(second["idempotent_replay"])
        self.assertIsNone(second["replaced"])
        self.assertEqual(first["measurement_id"], second["measurement_id"])
        self.assertEqual(1, len(load_evidence(self.state_dir)["body_measurements"]))

    def test_another_day_is_a_new_record_not_a_replacement(self):
        self._record()
        other = self._record(date="2026-08-12", weight_kg=73.0)

        self.assertIsNone(other["replaced"])
        self.assertEqual(2, other["measurement_count"])

    def test_a_figure_no_scale_could_produce_is_refused_by_name(self):
        for field, value in (
            ("weight_kg", 7.23),
            ("weight_kg", 401),
            ("body_fat_pct", 0.4),
            ("body_fat_pct", 90),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(AthleteEvidenceError) as caught:
                    self._record(**{"weight_kg": None, field: value})
                self.assertIn(field, str(caught.exception))
                self.assertIn(repr(value), str(caught.exception))
        self.assertEqual([], load_evidence(self.state_dir)["body_measurements"])

    def test_a_non_numeric_figure_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            self._record(weight_kg="72.5")
        # bool is an int subclass, and True is not a weight.
        with self.assertRaises(AthleteEvidenceError):
            self._record(weight_kg=True)

    def test_a_future_date_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            self._record(date="2026-08-14")

    def test_the_series_reads_newest_first_and_carries_no_derived_figure(self):
        self._record(date="2026-08-11", weight_kg=73.0)
        self._record(date="2026-08-13", weight_kg=72.5, body_fat_pct=18.4)

        series = body_measurement_series(load_evidence(self.state_dir), _window())

        self.assertEqual(["2026-08-13", "2026-08-11"], [row["date"] for row in series])
        # Exactly the stated numbers plus their provenance. No delta, no rate, no
        # direction: what half a kilogram means is the coach's reading.
        self.assertEqual({"date", "weight_kg", "body_fat_pct", "source"}, set(series[0]))
        self.assertEqual(ATHLETE_REPORTED_SOURCE, series[0]["source"])

    def test_a_measurement_outside_the_window_is_not_in_the_series(self):
        self._record(date="2026-05-01", weight_kg=73.0)

        self.assertEqual(
            [], body_measurement_series(load_evidence(self.state_dir), _window())
        )


class RetractBodyMeasurementTests(unittest.TestCase):
    """Taking a day's measurement back rather than correcting it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _record(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"weight_kg": 72.5}
        payload.update(overrides)
        return record_body_measurement(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def _retract(self, **overrides: Any) -> dict[str, Any]:
        return retract_body_measurement(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **overrides
        )

    def test_retracting_removes_the_record_and_echoes_it_in_full(self):
        stored = self._record(weight_kg=72.5, body_fat_pct=18.4)["measurement"]

        result = self._retract()

        self.assertTrue(result["retracted"])
        self.assertEqual(stored, result["removed"])
        self.assertEqual(0, result["measurement_count"])
        self.assertIsNone(result["note"])
        self.assertEqual([], load_evidence(self.state_dir)["body_measurements"])

    def test_only_the_named_day_is_removed(self):
        self._record(date="2026-08-11", weight_kg=73.0)
        self._record(date=TODAY, weight_kg=72.5)

        result = self._retract(date=TODAY)

        self.assertEqual(1, result["measurement_count"])
        remaining = load_evidence(self.state_dir)["body_measurements"]
        self.assertEqual(["2026-08-11"], [item["date"] for item in remaining])

    def test_a_second_retraction_is_an_idempotent_no_op(self):
        self._record()
        first = self._retract()
        second = self._retract()

        self.assertIsNotNone(first["removed"])
        self.assertIsNone(second["removed"])
        self.assertEqual(0, second["measurement_count"])
        self.assertIn(TODAY, second["note"])

    def test_a_figure_alongside_a_retraction_is_refused(self):
        self._record()
        for overrides in ({"weight_kg": 72.5}, {"body_fat_pct": 18.4}):
            with self.subTest(**overrides):
                with self.assertRaises(AthleteEvidenceError):
                    self._retract(**overrides)
        self.assertEqual(1, len(load_evidence(self.state_dir)["body_measurements"]))

    def test_a_future_date_is_refused(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            self._retract(date="2026-08-14")
        self.assertIn("future", str(caught.exception))

    def test_a_miss_names_the_day_and_stores_nothing(self):
        result = self._retract()

        self.assertTrue(result["retracted"])
        self.assertIsNone(result["removed"])
        self.assertIn(TODAY, result["note"])
        self.assertEqual(0, result["measurement_count"])


class ActivitySummaryTests(unittest.TestCase):
    """A session the athlete trained that no device recorded -- evidence, never an actual."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _record(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"sport": "running", "duration_minutes": 40}
        payload.update(overrides)
        return record_activity_summary(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def test_sport_and_duration_are_the_whole_required_statement(self):
        result = self._record()

        self.assertFalse(result["idempotent_replay"])
        summary = result["activity"]
        self.assertEqual(TODAY, summary["date"])
        self.assertEqual("running", summary["sport"])
        self.assertEqual(40, summary["duration_minutes"])
        # Everything not stated is an explicit null; nothing is derived from duration.
        self.assertIsNone(summary["distance_km"])
        self.assertIsNone(summary["subjective_feel"])
        self.assertIsNone(summary["note"])
        self.assertEqual(ATHLETE_REPORTED_SOURCE, summary["source"])

    def test_the_optional_figures_are_carried_exactly_as_stated(self):
        summary = self._record(distance_km=8.2, subjective_feel=4, note="飯店跑步機")["activity"]

        self.assertEqual(8.2, summary["distance_km"])
        self.assertEqual(4, summary["subjective_feel"])
        self.assertEqual("飯店跑步機", summary["note"])

    def test_the_sport_vocabulary_is_the_plans_own_minus_rest(self):
        self.assertEqual(
            (
                "cycling",
                "hiking",
                "mobility",
                "recovery",
                "rowing",
                "running",
                "strength",
                "swimming",
            ),
            REPORTABLE_SPORTS,
        )
        for sport in REPORTABLE_SPORTS:
            with self.subTest(sport=sport):
                self.assertEqual(sport, self._record(sport=sport)["activity"]["sport"])
        # Rest is not a session to report, and neither is a sport this product's plans
        # cannot express -- both refusals name what is accepted.
        for sport in ("rest", "climbing"):
            with self.subTest(sport=sport):
                with self.assertRaises(AthleteEvidenceError) as caught:
                    self._record(sport=sport)
                self.assertIn("running", str(caught.exception))

    def test_restating_the_same_sport_and_day_corrects_rather_than_duplicates(self):
        first = self._record(duration_minutes=40)
        second = self._record(duration_minutes=45)

        self.assertFalse(second["idempotent_replay"])
        self.assertEqual(first["activity"], second["replaced"])
        self.assertEqual(1, second["activity_count"])
        stored = load_evidence(self.state_dir)["reported_activities"]
        self.assertEqual(1, len(stored))
        self.assertEqual(45, stored[0]["duration_minutes"])

    def test_a_displaced_summary_is_named_with_the_version_one_limitation(self):
        """The rare case the key cannot express, said out loud rather than swallowed.

        Two genuinely distinct running sessions on one day cannot both be held, so the
        second write says what it displaced and what to do instead. Losing a session
        quietly is the failure this exists to prevent.
        """
        self._record(duration_minutes=40)
        second = self._record(duration_minutes=25)

        self.assertIsNotNone(second["replaced_note"])
        self.assertIn("running", second["replaced_note"])
        self.assertIn(TODAY, second["replaced_note"])
        self.assertIn("combined summary", second["replaced_note"])
        # And nothing is said when nothing was displaced.
        self.assertIsNone(
            self._record(sport="strength", duration_minutes=50)["replaced_note"]
        )

    def test_the_same_summary_sent_twice_is_stored_once_and_says_so(self):
        first = self._record()
        second = self._record()

        self.assertTrue(second["idempotent_replay"])
        self.assertIsNone(second["replaced"])
        self.assertEqual(first["summary_id"], second["summary_id"])
        self.assertEqual(1, len(load_evidence(self.state_dir)["reported_activities"]))

    def test_a_different_sport_or_day_is_a_new_summary(self):
        self._record()
        other_sport = self._record(sport="mobility", duration_minutes=20)
        other_day = self._record(date="2026-08-12")

        self.assertIsNone(other_sport["replaced"])
        self.assertIsNone(other_day["replaced"])
        self.assertEqual(3, other_day["activity_count"])

    def test_a_malformed_figure_is_refused_and_stores_nothing(self):
        cases: tuple[dict[str, Any], ...] = (
            {"duration_minutes": None},
            {"duration_minutes": 0},
            {"duration_minutes": 40.5},
            {"duration_minutes": True},
            {"distance_km": -1},
            {"distance_km": "8"},
            {"subjective_feel": 0},
            {"subjective_feel": 6},
            {"subjective_feel": 3.5},
            {"note": "   "},
            {"date": "2026-08-14"},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(AthleteEvidenceError):
                    self._record(**overrides)
        self.assertEqual([], load_evidence(self.state_dir)["reported_activities"])

    def test_the_summaries_read_newest_first_and_carry_nothing_to_attach_with(self):
        self._record(date="2026-08-11", sport="mobility", duration_minutes=20)
        self._record(date="2026-08-13", distance_km=8.2, subjective_feel=4)

        summaries = reported_activity_summaries(load_evidence(self.state_dir), _window())

        self.assertEqual(["2026-08-13", "2026-08-11"], [row["date"] for row in summaries])
        # The absent keys are the contract: nothing here can be read as a provider
        # activity, because there is no id, no confidence and no completion to read.
        self.assertEqual(
            {
                "date",
                "sport",
                "duration_minutes",
                "distance_km",
                "subjective_feel",
                "note",
                "source",
                "imported_from",
            },
            set(summaries[0]),
        )
        self.assertEqual(ATHLETE_REPORTED_SOURCE, summaries[0]["source"])
        # Null rather than absent: a spoken session states that no upload supplied it,
        # the same way every other unstated field here states its own absence.
        self.assertIsNone(summaries[0]["imported_from"])

    def test_a_summary_outside_the_window_is_not_in_the_series(self):
        self._record(date="2026-05-01")

        self.assertEqual(
            [], reported_activity_summaries(load_evidence(self.state_dir), _window())
        )

    def test_the_unwindowed_reader_still_holds_a_summary_the_windowed_one_drops(self):
        """issue #101: the 42-day cycle-planning slice must stay exactly as narrow as it
        always was -- the complete history lives only behind the unwindowed reader."""
        self._record(date="2026-05-01")

        self.assertEqual(
            [], reported_activity_summaries(load_evidence(self.state_dir), _window())
        )
        unwindowed = all_reported_activity_summaries(load_evidence(self.state_dir))
        self.assertEqual(1, len(unwindowed))
        self.assertEqual("2026-05-01", unwindowed[0]["date"])

    def test_the_unwindowed_reader_matches_the_windowed_one_inside_the_window(self):
        """Same normalizer either way -- shape, sort order, and damaged-row handling
        must never come to disagree between the two readers."""
        self._record(date="2026-08-11", sport="mobility", duration_minutes=20)
        self._record(date=TODAY, distance_km=8.2, subjective_feel=4)

        evidence = load_evidence(self.state_dir)
        self.assertEqual(
            reported_activity_summaries(evidence, _window()),
            all_reported_activity_summaries(evidence),
        )


class RetractActivitySummaryTests(unittest.TestCase):
    """Taking a reported session back rather than correcting it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _record(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"sport": "running", "duration_minutes": 40}
        payload.update(overrides)
        return record_activity_summary(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def _retract(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"sport": "running"}
        payload.update(overrides)
        return retract_activity_summary(
            self.state_dir, timezone_name=TIMEZONE, now=NOW, **payload
        )

    def test_retracting_removes_the_record_and_echoes_it_in_full(self):
        stored = self._record()["activity"]

        result = self._retract()

        self.assertTrue(result["retracted"])
        self.assertEqual(stored, result["removed"])
        self.assertEqual(0, result["activity_count"])
        self.assertIsNone(result["note"])
        self.assertIsNone(result["on_record_that_day"])
        self.assertEqual([], load_evidence(self.state_dir)["reported_activities"])

    def test_only_the_named_sport_on_the_named_day_is_removed(self):
        self._record(sport="running", duration_minutes=40)
        self._record(sport="mobility", duration_minutes=20)
        self._record(date="2026-08-12", sport="running", duration_minutes=35)

        result = self._retract()

        self.assertEqual(2, result["activity_count"])
        remaining = load_evidence(self.state_dir)["reported_activities"]
        self.assertEqual(
            {("2026-08-13", "mobility"), ("2026-08-12", "running")},
            {(item["date"], item["sport"]) for item in remaining},
        )

    def test_a_second_retraction_is_an_idempotent_no_op(self):
        self._record()
        first = self._retract()
        second = self._retract()

        self.assertIsNotNone(first["removed"])
        self.assertIsNone(second["removed"])
        self.assertEqual(0, second["activity_count"])
        self.assertIn("running", second["note"])

    def test_duration_distance_feel_or_note_alongside_a_retraction_are_refused(self):
        self._record()
        for overrides in (
            {"duration_minutes": 40},
            {"distance_km": 8.0},
            {"subjective_feel": 4},
            {"note": "沒帶錶"},
        ):
            with self.subTest(**overrides):
                with self.assertRaises(AthleteEvidenceError):
                    self._retract(**overrides)
        self.assertEqual(1, len(load_evidence(self.state_dir)["reported_activities"]))

    def test_an_unknown_sport_names_the_accepted_vocabulary(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            self._retract(sport="climbing")
        self.assertIn("running", str(caught.exception))

    def test_a_future_date_is_refused(self):
        with self.assertRaises(AthleteEvidenceError) as caught:
            self._retract(date="2026-08-14")
        self.assertIn("future", str(caught.exception))

    def test_on_record_that_day_names_what_is_there_instead(self):
        self._record(sport="mobility", duration_minutes=20)
        self._record(sport="strength", duration_minutes=50)

        result = self._retract(sport="running")

        self.assertIsNone(result["removed"])
        self.assertEqual(["mobility", "strength"], result["on_record_that_day"])
        self.assertIn("running", result["note"])

    def test_on_record_that_day_is_empty_when_nothing_is_there(self):
        result = self._retract()

        self.assertEqual([], result["on_record_that_day"])
        self.assertNotIn("on record for that day", result["note"])


class LongTermGoalTests(unittest.TestCase):
    """Issue #164: what the athlete is training for outlives the cycle they train in."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def test_a_stated_goal_comes_back_exactly_as_it_was_said(self):
        result = record_long_term_goal(
            self.state_dir,
            metric="VO2max",
            target="50",
            target_date="2027-06-30",
            now=NOW,
        )

        goal = result["goal"]
        self.assertEqual("VO2max", goal["metric"])
        # Text, not a number: converting "50" into a float here would be the first step
        # toward computing progress against it, which is the coach's reading.
        self.assertEqual("50", goal["target"])
        self.assertEqual("2027-06-30", goal["target_date"])
        self.assertIsNone(goal["note"])
        self.assertEqual(ATHLETE_REPORTED_SOURCE, goal["source"])
        self.assertEqual("2026-08-13T04:00:00Z", goal["recorded_at"])
        self.assertIsNone(result["replaced"])

    def test_a_goal_has_no_field_for_where_the_athlete_is_now(self):
        """Issue #163: a target is intent; the current value belongs to the evidence."""
        record_long_term_goal(self.state_dir, metric="體重", target="80 kg", now=NOW)

        stored = load_evidence(self.state_dir)["long_term_goals"][0]
        self.assertEqual(
            {"metric", "target", "target_date", "note", "recorded_at", "source"},
            set(stored),
        )

    def test_restating_a_metric_replaces_it_rather_than_stacking_a_second(self):
        record_long_term_goal(self.state_dir, metric="VO2max", target="50", now=NOW)

        result = record_long_term_goal(
            self.state_dir, metric="vo2MAX", target="52", now=NOW + dt.timedelta(days=30)
        )

        # One target, and the reader is told which one it displaced -- an athlete who
        # moved a goal has one goal, and holding both would hand the coach two.
        self.assertEqual(1, len(result["long_term_goals"]))
        self.assertEqual("52", result["long_term_goals"][0]["target"])
        self.assertEqual("50", result["replaced"]["target"])

    def test_the_same_metric_spelled_loosely_is_still_one_goal(self):
        """Whitespace folds here, unlike in a movement name -- see ``statement_key``."""
        record_long_term_goal(self.state_dir, metric="VO2max", target="50", now=NOW)

        result = record_long_term_goal(self.state_dir, metric="VO2 Max", target="52", now=NOW)

        self.assertEqual(1, len(result["long_term_goals"]))
        self.assertEqual("50", result["replaced"]["target"])

    def test_two_genuinely_different_metrics_stay_two_records(self):
        """The key stops at spelling. Deciding two words mean one thing is judgment."""
        record_long_term_goal(self.state_dir, metric="體重", target="80 kg", now=NOW)

        result = record_long_term_goal(
            self.state_dir, metric="body weight", target="78 kg", now=NOW
        )

        self.assertIsNone(result["replaced"])
        # Both come back in the same response, so a near-duplicate is in front of whoever
        # is about to read it aloud rather than merged on a guess.
        self.assertEqual(
            {"80 kg", "78 kg"}, {goal["target"] for goal in result["long_term_goals"]}
        )

    def test_a_goal_stated_before_any_plan_survives_the_plan_being_created(self):
        """The whole point: nothing about a plan or its cycle reaches this file.

        A cycle is where a long-term goal would have been lost had it lived in
        PlanState -- so it is stated first here, and the plan that follows neither
        refuses it nor touches it.
        """
        record_long_term_goal(self.state_dir, metric="VO2max", target="50", now=NOW)
        plan = json.loads(
            (
                Path(__file__).resolve().parents[1]
                / "examples"
                / "garmin-coach-loop-28-day"
                / "plan-state-v1.json"
            ).read_text(encoding="utf-8")
        )

        self.assertEqual("initialized", init_store(self.state_dir, plan)["status"])
        self.assertEqual(
            "50", load_evidence(self.state_dir)["long_term_goals"][0]["target"]
        )

    # -- correcting one goal without restating the rest of it (issue #383) ------------

    def test_correcting_the_target_keeps_the_deadline_and_the_note_it_never_mentioned(self):
        """The case the issue is named for: 55 minutes becomes 53, and nothing else moves.

        A correction arrives as metric plus the new target, because that is all the
        athlete said. Writing the omitted fields null would delete a deadline they still
        hold and a note about how they train toward it -- neither of which they touched.
        """
        record_long_term_goal(
            self.state_dir,
            metric="10K",
            target="55:00",
            target_date="2027-03-14",
            note="每週兩次重訓照排",
            now=NOW,
        )

        result = record_long_term_goal(self.state_dir, metric="10K", target="53:00", now=NOW)

        goal = result["goal"]
        self.assertEqual("53:00", goal["target"])
        self.assertEqual("2027-03-14", goal["target_date"])
        self.assertEqual("每週兩次重訓照排", goal["note"])
        # The whole corrected record comes back, so what was kept is readable rather
        # than something the caller has to infer from what it sent.
        self.assertEqual("55:00", result["replaced"]["target"])
        self.assertEqual(1, len(result["long_term_goals"]))

    def test_naming_a_field_in_clear_is_the_only_thing_that_empties_one(self):
        record_long_term_goal(
            self.state_dir,
            metric="10K",
            target="55:00",
            target_date="2027-03-14",
            note="每週兩次重訓照排",
            now=NOW,
        )

        result = record_long_term_goal(
            self.state_dir, metric="10K", target="55:00", clear=["target_date"], now=NOW
        )

        goal = result["goal"]
        self.assertIsNone(goal["target_date"])
        # Dropping the deadline is not dropping the note beside it.
        self.assertEqual("每週兩次重訓照排", goal["note"])

    def test_a_null_optional_field_is_silence_rather_than_an_instruction_to_empty(self):
        """The false-positive control for a client that fills every optional property.

        ChatGPT and Gemini both send ``null`` for properties they have nothing to put in.
        If null meant "empty this", a correction typed by the athlete would silently drop
        their deadline because of how their client serializes an absent string.
        """
        record_long_term_goal(
            self.state_dir, metric="10K", target="55:00", target_date="2027-03-14", now=NOW
        )

        result = record_long_term_goal(
            self.state_dir, metric="10K", target="53:00", target_date=None, note=None, now=NOW
        )

        self.assertEqual("2027-03-14", result["goal"]["target_date"])

    def test_stating_every_field_again_still_replaces_every_one_of_them(self):
        """Preserving what was omitted must not stop an athlete starting the goal over."""
        record_long_term_goal(
            self.state_dir,
            metric="10K",
            target="55:00",
            target_date="2027-03-14",
            note="每週兩次重訓照排",
            now=NOW,
        )

        result = record_long_term_goal(
            self.state_dir,
            metric="10K",
            target="50:00",
            target_date="2028-01-01",
            note="改成只跑",
            now=NOW,
        )

        self.assertEqual(
            ("50:00", "2028-01-01", "改成只跑"),
            (result["goal"]["target"], result["goal"]["target_date"], result["goal"]["note"]),
        )

    def test_a_field_both_given_and_cleared_is_refused_rather_than_guessed(self):
        with self.assertRaises(AthleteEvidenceError) as raised:
            record_long_term_goal(
                self.state_dir,
                metric="10K",
                target="53:00",
                target_date="2027-03-14",
                clear=["target_date"],
                now=NOW,
            )

        self.assertIn("both given and named in clear", str(raised.exception))

    def test_clear_naming_something_that_is_not_a_field_says_what_it_takes(self):
        for value in (["deadline"], "target_date", [7]):
            with self.subTest(value=value):
                with self.assertRaises(AthleteEvidenceError):
                    record_long_term_goal(
                        self.state_dir, metric="10K", target="53:00", clear=value, now=NOW
                    )

    def test_a_correction_carries_over_from_its_own_goal_and_no_other(self):
        """The control on the carry-over: it reads the row being replaced, not the file."""
        record_long_term_goal(
            self.state_dir, metric="體重", target="72 kg", target_date="2027-01-01", now=NOW
        )

        result = record_long_term_goal(self.state_dir, metric="10K", target="53:00", now=NOW)

        self.assertIsNone(result["goal"]["target_date"])
        self.assertIsNone(result["replaced"])
        self.assertEqual(2, len(result["long_term_goals"]))

    def test_a_target_date_already_past_is_kept_rather_than_refused(self):
        """A goal that came due unmet is a real state, and one worth raising."""
        result = record_long_term_goal(
            self.state_dir, metric="5K", target="sub-25:00", target_date="2026-01-01", now=NOW
        )

        self.assertEqual("2026-01-01", result["goal"]["target_date"])

    def test_a_goal_needs_both_what_and_where(self):
        for kwargs in ({"metric": "", "target": "50"}, {"metric": "VO2max", "target": " "}):
            with self.subTest(**kwargs):
                with self.assertRaises(AthleteEvidenceError):
                    record_long_term_goal(self.state_dir, now=NOW, **kwargs)

    def test_a_target_date_that_is_not_a_date_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            record_long_term_goal(
                self.state_dir, metric="5K", target="sub-25:00", target_date="next June", now=NOW
            )

    def test_dropping_a_goal_removes_it_and_leaves_the_others(self):
        record_long_term_goal(self.state_dir, metric="VO2max", target="50", now=NOW)
        record_long_term_goal(self.state_dir, metric="體重", target="80 kg", now=NOW)

        result = retract_long_term_goal(self.state_dir, metric="vo2max")

        self.assertEqual("50", result["removed"]["target"])
        self.assertEqual(["體重"], [g["metric"] for g in result["long_term_goals"]])

    def test_dropping_a_goal_that_is_not_there_names_what_is(self):
        record_long_term_goal(self.state_dir, metric="VO2max", target="50", now=NOW)

        result = retract_long_term_goal(self.state_dir, metric="體脂")

        self.assertTrue(result["retracted"])
        self.assertIsNone(result["removed"])
        self.assertEqual(["VO2max"], result["on_record"])
        self.assertIn("VO2max", result["note"])

    def test_the_context_group_is_none_until_something_is_stated(self):
        self.assertIsNone(stated_long_term_goals(load_evidence(self.state_dir)))

        record_long_term_goal(self.state_dir, metric="VO2max", target="50", now=NOW)

        group = stated_long_term_goals(load_evidence(self.state_dir))
        self.assertEqual(ATHLETE_REPORTED_SOURCE, group["source"])
        self.assertEqual(
            [{"metric": "VO2max", "target": "50", "target_date": None, "note": None,
              "recorded_at": "2026-08-13T04:00:00Z"}],
            group["goals"],
        )


def _write_evidence(state_dir: Path, extra: dict[str, Any]) -> None:
    """An evidence file holding ``extra`` on top of the empty shape, written by hand."""
    evidence = load_evidence(state_dir)
    evidence.update(extra)
    state_dir.mkdir(parents=True, exist_ok=True)
    evidence_path(state_dir).write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")


def _production_effective_days(evidence: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    """The 1.4.14 build's reading of the standing week (55a253d, effective_availability).

    It treats any recurring object as a standing week and reads its day lists from it.
    Kept as the earlier build's own two lines so a rollback is tested against what that
    build actually does.
    """
    recurring = (evidence.get("availability") or {}).get("recurring")
    has_recurring = isinstance(recurring, dict)
    available = list(recurring.get("available_days") or []) if has_recurring else []
    unavailable = list(recurring.get("unavailable_days") or []) if has_recurring else []
    return has_recurring, available, unavailable


class HabitSlotTests(unittest.TestCase):
    """Issue #575: three habit slots that overwrite one at a time, each with its basis."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _record(self, recurring, now=NOW):
        return record_availability(
            self.state_dir, recurring=recurring, timezone_name=TIMEZONE, now=now
        )

    def test_nothing_stated_is_three_empty_slots(self):
        self.assertEqual(
            {"days": None, "weekly_hours": None, "sports": None},
            training_habits(load_evidence(self.state_dir)),
        )

    def test_one_slot_sent_leaves_the_other_two_untouched(self):
        self._record({
            "basis": "athlete_stated",
            "available_days": ["mon", "wed", "fri"],
            "weekly_hours": {"low": 5, "high": 7},
            "sports": ["running", "strength"],
        })
        before = training_habits(load_evidence(self.state_dir))

        later = NOW + dt.timedelta(days=3)
        result = self._record(
            {"basis": "athlete_stated", "sports": ["running", "strength", "swimming"]},
            now=later,
        )

        habits = result["training_habits"]
        self.assertEqual(before["days"], habits["days"])
        self.assertEqual(before["weekly_hours"], habits["weekly_hours"])
        self.assertEqual(["running", "strength", "swimming"], habits["sports"]["value"])
        self.assertEqual("2026-08-16T04:00:00Z", habits["sports"]["recorded_at"])
        # The standing week the context and constraints read did not move.
        self.assertEqual(["mon", "wed", "fri"], result["recurring"]["available_days"])

    def test_basis_is_required_and_stored_per_slot(self):
        with self.assertRaises(AthleteEvidenceError):
            self._record({"available_days": ["mon", "thu"]})
        self.assertIsNone(load_evidence(self.state_dir)["availability"]["recurring"])

        self._record({"basis": "athlete_stated", "available_days": ["mon", "thu"]})
        result = self._record(
            {"weekly_hours": {"low": 4}, "basis": "observed_from_training"}
        )

        habits = result["training_habits"]
        self.assertEqual("athlete_stated", habits["days"]["basis"])
        self.assertEqual("observed_from_training", habits["weekly_hours"]["basis"])
        self.assertEqual({"low": 4, "high": None}, habits["weekly_hours"]["value"])
        self.assertIsNone(habits["sports"])

    def test_days_read_from_training_never_carry_the_athletes_provenance(self):
        result = self._record(
            {"basis": "observed_from_training", "available_days": ["tue", "sat"]}
        )

        self.assertEqual("observed_from_training", result["recurring"]["source"])
        self.assertEqual("observed_from_training", result["effective_this_week"]["source"])
        stored = load_evidence(self.state_dir)["availability"]["recurring"]
        self.assertNotEqual(ATHLETE_REPORTED_SOURCE, stored["source"])

    def test_the_same_slot_restated_keeps_its_date_and_a_new_basis_moves_it(self):
        self._record({"basis": "athlete_stated", "weekly_hours": {"low": 4, "high": 5}})
        later = NOW + dt.timedelta(days=1)

        replay = self._record(
            {"basis": "athlete_stated", "weekly_hours": {"low": 4, "high": 5}}, now=later
        )
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(
            "2026-08-13T04:00:00Z", replay["training_habits"]["weekly_hours"]["recorded_at"]
        )

        moved = self._record(
            {"weekly_hours": {"low": 4, "high": 5}, "basis": "observed_from_training"},
            now=later,
        )
        self.assertFalse(moved["idempotent_replay"])
        self.assertEqual(
            "observed_from_training", moved["training_habits"]["weekly_hours"]["basis"]
        )

    def test_a_slot_is_cleared_by_naming_it(self):
        self._record({
            "basis": "athlete_stated",
            "available_days": ["mon", "thu"],
            "weekly_hours": {"low": 4},
            "sports": ["running"],
        })

        result = self._record({"basis": "athlete_stated", "clear": ["sports", "days"]})

        habits = result["training_habits"]
        self.assertIsNone(habits["sports"])
        self.assertIsNone(habits["days"])
        self.assertEqual({"low": 4, "high": None}, habits["weekly_hours"]["value"])
        self.assertIsNone(load_evidence(self.state_dir)["availability"]["recurring"])
        with self.assertRaises(AthleteEvidenceError):
            self._record(
                {"basis": "athlete_stated", "sports": ["running"], "clear": ["sports"]}
            )

    def test_weekly_time_and_sports_are_stored_outside_the_standing_week(self):
        """A rollback to the earlier build must never read a standing week with no days.

        That build reads any recurring object as the standing week (``has_recurring =
        isinstance(recurring, dict)``), so a weekly time or a sports slot stored inside
        it would read there as a week with no training day.
        """
        self._record({
            "basis": "athlete_stated", "weekly_hours": {"low": 6}, "sports": ["running"],
        })
        evidence = json.loads(evidence_path(self.state_dir).read_text(encoding="utf-8"))

        self.assertIsNone(evidence["availability"]["recurring"])
        self.assertEqual((False, [], []), _production_effective_days(evidence))
        self.assertIsNone(
            effective_availability(evidence, week_start=week_start_for(NOW.date()))
        )

        self._record({"basis": "athlete_stated", "available_days": ["mon", "thu"]})
        evidence = json.loads(evidence_path(self.state_dir).read_text(encoding="utf-8"))
        self.assertEqual((True, ["mon", "thu"], []), _production_effective_days(evidence))
        self.assertEqual(
            {"available_days", "unavailable_days", "recorded_at", "source", "basis"},
            set(evidence["availability"]["recurring"]),
        )

    def test_a_record_from_before_bases_reads_as_the_athletes_word(self):
        evidence = load_evidence(self.state_dir)
        evidence["availability"]["recurring"] = {
            "available_days": ["tue"], "unavailable_days": [],
            "recorded_at": "2026-08-01T00:00:00Z", "source": ATHLETE_REPORTED_SOURCE,
        }

        self.assertEqual("athlete_stated", training_habits(evidence)["days"]["basis"])

    def test_a_slot_that_cannot_be_a_habit_is_refused_and_nothing_is_written(self):
        for recurring in (
            {},
            {"basis": "observed_from_training"},
            {"basis": "athlete_stated", "weekly_hours": {"low": 0}},
            {"basis": "athlete_stated", "weekly_hours": {"low": 6, "high": 4}},
            {"basis": "athlete_stated", "weekly_hours": {"low": 200}},
            {"basis": "athlete_stated", "weekly_hours": {"low": "five"}},
            {"basis": "athlete_stated", "sports": []},
            {"basis": "athlete_stated", "sports": ["rest"]},
            {"sports": ["running"], "basis": "guessed"},
            {"basis": "athlete_stated", "sports": ["running"], "frequency": 3},
            {"basis": "athlete_stated", "clear": ["frequency"]},
        ):
            with self.subTest(recurring=recurring):
                with self.assertRaises(AthleteEvidenceError):
                    self._record(recurring)
        evidence = load_evidence(self.state_dir)
        self.assertIsNone(evidence["availability"]["recurring"])
        self.assertEqual({}, evidence["training_habits"])

    def test_the_first_plan_days_keep_the_other_slots(self):
        """Settling a first plan's days writes the days slot and nothing else."""
        self._record({"basis": "athlete_stated", "weekly_hours": {"low": 5}, "sports": ["running"]})
        before = availability_fingerprint(self.state_dir)
        result = settle_initialization_availability(
            self.state_dir, plan_hash="sha256:plan", days=["mon", "thu"],
            before_hash=before, now=NOW,
        )

        habits = training_habits(load_evidence(self.state_dir))
        self.assertTrue(result["applied"])
        self.assertEqual(["mon", "thu"], habits["days"]["value"]["available_days"])
        self.assertEqual({"low": 5, "high": None}, habits["weekly_hours"]["value"])
        self.assertEqual(["running"], habits["sports"]["value"])

    def test_a_sports_or_hours_write_before_settlement_does_not_supersede_the_days(self):
        """The fingerprint is the days and the week statements, nothing else."""
        before = availability_fingerprint(self.state_dir)
        self._record({"basis": "athlete_stated", "sports": ["running", "strength"]})
        self._record({"basis": "observed_from_training", "weekly_hours": {"low": 6}})

        result = settle_initialization_availability(
            self.state_dir, plan_hash="sha256:plan", days=["tue", "sat"],
            before_hash=before, now=NOW,
        )

        self.assertTrue(result["applied"])
        self.assertFalse(result["superseded"])
        self.assertEqual(
            ["tue", "sat"],
            training_habits(load_evidence(self.state_dir))["days"]["value"]["available_days"],
        )


class AthleteNoteTests(unittest.TestCase):
    """One record for everything the athlete says about themselves or their training."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _record(self, now: dt.datetime = NOW, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"statement": "下週出差，只有飯店健身房"}
        payload.update(overrides)
        return record_athlete_note(
            self.state_dir, timezone_name=TIMEZONE, now=now, **payload
        )

    def test_a_note_is_stored_in_the_athletes_own_words_about_today(self):
        result = self._record()

        note = result["note"]
        self.assertEqual("下週出差，只有飯店健身房", note["statement"])
        self.assertEqual(ATHLETE_REPORTED_SOURCE, note["source"])
        # Today in the athlete's timezone, and no review day unless one was given.
        self.assertEqual(TODAY, note["date"])
        self.assertIsNone(note["review_on"])
        self.assertEqual("2026-08-13T04:00:00Z", note["recorded_at"])
        # Nothing scored, ranked or categorised on the way in, and no unfit_today
        # unless the coach recorded it.
        self.assertEqual(
            {"note_id", "statement", "date", "review_on", "recorded_at", "source"},
            set(note),
        )
        self.assertFalse(result["idempotent_replay"])
        # The record tool answers with every note in the shape a read carries them.
        [row] = result["athlete_notes"]["notes"]
        self.assertEqual(note["note_id"], row["note_id"])
        # Lean row: no review day on this note, so neither review key is carried.
        self.assertEqual({"note_id", "statement", "date"}, set(row))

    def test_the_answer_is_the_snapshot_the_write_held(self):
        """`note` and `athlete_notes` come from one snapshot, taken under the lock.

        A retraction landing between the write and a second read would otherwise leave
        `athlete_notes` null beside the note just written. Every read after the first one
        here sees the note gone.
        """
        from garmin_coach_loop import athlete_evidence as module

        real = module.load_evidence
        calls = {"count": 0}

        def first_read_only(state_dir):
            calls["count"] += 1
            if calls["count"] == 1:
                return real(state_dir)
            return module.empty_evidence()

        with mock.patch.object(module, "load_evidence", side_effect=first_read_only):
            result = self._record(statement="出差一週")

        self.assertEqual(
            ["出差一週"], [row["statement"] for row in result["athlete_notes"]["notes"]]
        )
        self.assertEqual("出差一週", result["note"]["statement"])

    def test_a_note_carries_the_days_it_was_given_past_or_future(self):
        ahead = self._record(date="2026-08-17", review_on="2026-08-23")["note"]
        past = self._record(statement="昨天很累", date="2026-08-12")["note"]

        self.assertEqual(("2026-08-17", "2026-08-23"), (ahead["date"], ahead["review_on"]))
        self.assertEqual(("2026-08-12", None), (past["date"], past["review_on"]))

    def test_unfit_today_is_stored_only_when_true(self):
        tired = self._record(statement="很累", unfit_today=False)["note"]
        knee = self._record(statement="膝蓋外側很痛，今天不想跑", unfit_today=True)["note"]

        self.assertNotIn("unfit_today", tired)
        self.assertIs(True, knee["unfit_today"])

    def test_the_same_note_said_again_the_same_day_is_one_record(self):
        first = self._record(statement="很累")
        # Later the same local day: 17:00 in Taipei.
        again = self._record(statement="很累", now=NOW + dt.timedelta(hours=5))

        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(first["note"], again["note"])
        self.assertEqual(1, len(load_evidence(self.state_dir)["athlete_notes"]))

    def test_the_same_statement_the_next_day_is_a_second_note(self):
        """A run of the same sentence is what makes a pattern visible."""
        first = self._record(statement="很累")["note"]
        # 01:00 the next day in Taipei: the athlete's midnight decides, not UTC's.
        next_day = self._record(statement="很累", now=NOW + dt.timedelta(hours=13))

        self.assertFalse(next_day["idempotent_replay"])
        self.assertNotEqual(first["note_id"], next_day["note"]["note_id"])
        self.assertEqual("2026-08-14", next_day["note"]["date"])
        self.assertEqual(2, len(load_evidence(self.state_dir)["athlete_notes"]))

    def test_a_statement_that_is_not_one_is_refused(self):
        for statement in ("", "   ", None, 5, ["累"]):
            with self.subTest(statement=statement):
                with self.assertRaises(AthleteEvidenceError):
                    self._record(statement=statement)
        self.assertEqual([], load_evidence(self.state_dir)["athlete_notes"])

    def test_a_statement_past_the_length_cap_is_refused_rather_than_truncated(self):
        """Half a sentence read as the whole of one is worse than a refusal."""
        with self.assertRaises(AthleteEvidenceError) as caught:
            self._record(statement="累" * (NOTE_MAX_CHARS + 1))

        self.assertIn(str(NOTE_MAX_CHARS), str(caught.exception))
        self.assertEqual([], load_evidence(self.state_dir)["athlete_notes"])
        # The boundary itself stores.
        self._record(statement="累" * NOTE_MAX_CHARS)
        self.assertEqual(1, len(load_evidence(self.state_dir)["athlete_notes"]))

    def test_a_date_that_is_not_one_is_refused(self):
        for kwargs in (
            {"date": "next week"},
            {"date": 20260813},
            {"review_on": "2026-13-01"},
            {"review_on": "in two weeks"},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(AthleteEvidenceError):
                    self._record(**kwargs)
        self.assertEqual([], load_evidence(self.state_dir)["athlete_notes"])

    def test_unfit_today_must_be_a_boolean(self):
        for value in ("yes", 1, "true"):
            with self.subTest(value=value):
                with self.assertRaises(AthleteEvidenceError):
                    self._record(unfit_today=value)
        self.assertEqual([], load_evidence(self.state_dir)["athlete_notes"])

    def test_nothing_in_this_module_edits_a_note_from_what_was_trained(self):
        self._record(statement="重訓只記部位")
        for day, exercise in (("2026-08-10", "bench press"), ("2026-08-12", "squat")):
            record_strength_report(
                self.state_dir,
                date=day,
                exercise=exercise,
                sets=[{"weight_kg": 60, "reps": 5}],
                timezone_name=TIMEZONE,
                now=NOW,
            )

        notes = load_evidence(self.state_dir)["athlete_notes"]
        self.assertEqual(["重訓只記部位"], [note["statement"] for note in notes])

    def test_an_evidence_file_written_before_the_container_existed_still_opens(self):
        """The precedent every optional container here set: absent reads as empty."""
        self._record()
        path = evidence_path(self.state_dir)
        stored = json.loads(path.read_text(encoding="utf-8"))
        del stored["athlete_notes"]
        path.write_text(json.dumps(stored), encoding="utf-8")

        self.assertEqual([], load_evidence(self.state_dir)["athlete_notes"])

    def test_a_container_of_the_wrong_shape_is_an_error_not_an_empty_athlete(self):
        self._record()
        path = evidence_path(self.state_dir)
        stored = json.loads(path.read_text(encoding="utf-8"))
        stored["athlete_notes"] = "very tired"
        path.write_text(json.dumps(stored), encoding="utf-8")

        with self.assertRaises(StateStoreError):
            load_evidence(self.state_dir)


class AthleteNoteReadTests(unittest.TestCase):
    """Which notes a read on a given day carries, and what each row says."""

    AS_OF = dt.date(2026, 8, 13)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _said_on(self, day: str, statement: str, **kwargs: Any) -> dict[str, Any]:
        """A note said at noon in Taipei on ``day``."""
        return record_athlete_note(
            self.state_dir,
            statement=statement,
            timezone_name=TIMEZONE,
            now=dt.datetime.fromisoformat(f"{day}T04:00:00+00:00"),
            **kwargs,
        )["note"]

    def _read(self, as_of: dt.date | None = None) -> dict[str, Any] | None:
        return athlete_notes(
            load_evidence(self.state_dir),
            as_of=as_of or self.AS_OF,
            timezone_name=TIMEZONE,
        )

    def test_the_group_is_none_until_something_is_stated(self):
        self.assertIsNone(self._read())

    def test_a_note_without_a_review_day_is_read_for_the_window_and_no_longer(self):
        """The edges of NOTE_WINDOW_DAYS: as_of - 13 is in, as_of - 14 is out."""
        self.assertEqual(14, NOTE_WINDOW_DAYS)
        self._said_on("2026-07-30", "十四天前")
        self._said_on("2026-07-31", "十三天前")
        self._said_on("2026-08-13", "今天")

        notes = self._read()["notes"]

        self.assertEqual(["今天", "十三天前"], [row["statement"] for row in notes])
        # Out of the read is not out of the store.
        self.assertEqual(3, len(load_evidence(self.state_dir)["athlete_notes"]))

    def test_a_note_about_an_old_day_said_inside_the_window_is_read(self):
        """The later of the day it is about and the day it was said keeps it read."""
        self._said_on("2026-08-10", "六月那次受傷之後就沒恢復", date="2026-06-01")
        self._said_on("2026-07-20", "八月二十號要出差", date="2026-08-20")

        notes = self._read()["notes"]

        self.assertEqual(
            {"六月那次受傷之後就沒恢復", "八月二十號要出差"},
            {row["statement"] for row in notes},
        )

    def test_a_note_with_a_review_day_stays_read_past_the_window(self):
        self._said_on("2026-06-01", "重訓只記部位，不記重量", review_on="2026-09-01")
        self._said_on("2026-06-02", "這陣子少練一點", review_on="2026-08-01")

        rows = {row["statement"]: row for row in self._read()["notes"]}

        self.assertFalse(rows["重訓只記部位，不記重量"]["review_due"])
        self.assertTrue(rows["這陣子少練一點"]["review_due"])

    def test_review_due_is_its_own_review_day_and_nothing_else(self):
        self._said_on("2026-08-01", "a", review_on="2026-08-13")
        self._said_on("2026-08-02", "b", review_on="2026-08-14")
        self._said_on("2026-08-11", "c")

        rows = self._read()["notes"]

        self.assertEqual(
            {"a": True, "b": False, "c": None},
            {row["statement"]: row.get("review_due") for row in rows},
        )
        # A note without a review day carries neither review key.
        c_row = next(row for row in rows if row["statement"] == "c")
        self.assertNotIn("review_due", c_row)
        self.assertNotIn("review_on", c_row)
        # Newest first, by when each was said.
        self.assertEqual(["c", "b", "a"], [row["statement"] for row in rows])
        # And the day before the review day it is not due yet.
        before = self._read(dt.date(2026, 8, 12))["notes"]
        self.assertFalse(next(row for row in before if row["statement"] == "a")["review_due"])

    def test_a_row_is_the_note_and_nothing_derived(self):
        stored = self._said_on("2026-08-13", "很累")

        [row] = self._read()["notes"]

        self.assertEqual(
            {"note_id", "statement", "date"},
            set(row),
        )
        self.assertEqual(stored["note_id"], row["note_id"])
        self.assertEqual(ATHLETE_REPORTED_SOURCE, self._read()["source"])

    def test_unfit_today_appears_only_on_the_day_the_note_was_said(self):
        self._said_on("2026-08-13", "膝蓋外側很痛，今天不想跑", unfit_today=True,
                      review_on="2026-08-20")

        [today] = self._read()["notes"]
        [tomorrow] = self._read(dt.date(2026, 8, 14))["notes"]

        self.assertIs(True, today["unfit_today"])
        self.assertNotIn("unfit_today", tomorrow)

    def test_unfit_today_is_true_only_on_the_day_said_in_the_athletes_timezone(self):
        # 01:30 on 2026-08-13 in Taipei, still 2026-08-12 in UTC.
        record_athlete_note(
            self.state_dir,
            statement="胸口悶，今天不練",
            date="2026-08-11",
            unfit_today=True,
            timezone_name=TIMEZONE,
            now=dt.datetime(2026, 8, 12, 17, 30, tzinfo=dt.timezone.utc),
        )
        evidence = load_evidence(self.state_dir)

        # Said today limits today, though the note is about an earlier day.
        self.assertTrue(unfit_stated_on(evidence, day=dt.date(2026, 8, 13), timezone_name=TIMEZONE))
        self.assertFalse(unfit_stated_on(evidence, day=dt.date(2026, 8, 12), timezone_name=TIMEZONE))
        self.assertFalse(unfit_stated_on(evidence, day=dt.date(2026, 8, 11), timezone_name=TIMEZONE))
        self.assertFalse(unfit_stated_on(evidence, day=dt.date(2026, 8, 14), timezone_name=TIMEZONE))
        # The same instant read in another timezone falls on that zone's day.
        self.assertTrue(unfit_stated_on(evidence, day=dt.date(2026, 8, 12), timezone_name="UTC"))

    def test_a_note_without_unfit_today_never_limits_a_day(self):
        for statement in ("上個月做了半月板手術", "很累", "膝蓋外側有點痛"):
            self._said_on("2026-08-13", statement)
        evidence = load_evidence(self.state_dir)

        self.assertFalse(unfit_stated_on(evidence, day=self.AS_OF, timezone_name=TIMEZONE))
        for row in self._read()["notes"]:
            self.assertNotIn("unfit_today", row)

    def test_a_damaged_row_is_skipped_rather_than_failing_the_whole_read(self):
        self._said_on("2026-08-13", "很累")
        evidence = load_evidence(self.state_dir)
        evidence["athlete_notes"].extend(
            [{"statement": "沒有 id"}, {"note_id": "x", "statement": 5}]
        )

        rows = athlete_notes(evidence, as_of=self.AS_OF, timezone_name=TIMEZONE)["notes"]

        self.assertEqual(["很累"], [row["statement"] for row in rows])


class LegacyNoteTests(unittest.TestCase):
    """The two containers notes replaced, read as notes from a file already on disk."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _legacy_file(self) -> None:
        _write_evidence(self.state_dir, {
            "training_preferences": [
                {"topic": "減量", "statement": "這陣子少練一點", "starts_on": "2026-08-03",
                 "review_on": "2026-08-24", "recorded_at": "2026-08-03T04:00:00Z",
                 "source": ATHLETE_REPORTED_SOURCE},
                # Written before notes carried days at all: no start and no review day.
                {"topic": "長跑日", "statement": "習慣週日長跑",
                 "recorded_at": "2026-07-01T04:00:00Z", "source": ATHLETE_REPORTED_SOURCE},
                {"topic": "膝蓋", "statement": "膝蓋外側有點痛", "starts_on": "2026-08-13",
                 "review_on": None, "symptom": "pain",
                 "recorded_at": "2026-08-13T02:00:00Z", "source": ATHLETE_REPORTED_SOURCE},
                # Too damaged to carry a topic: skipped, the stance every reader takes.
                {"statement": "沒有主題", "recorded_at": "2026-08-01T04:00:00Z"},
            ],
            "subjective_states": [
                {"state_id": "s1", "date": "2026-08-12", "note": "睡滿八小時還是很累",
                 "recorded_at": "2026-08-12T13:00:00Z", "source": ATHLETE_REPORTED_SOURCE},
                {"state_id": "s2", "date": "not-a-date", "note": "x",
                 "recorded_at": "2026-08-12T13:00:00Z"},
            ],
        })

    def test_legacy_records_are_read_as_notes_on_load(self):
        self._legacy_file()

        notes = {
            note["statement"]: note
            for note in load_evidence(self.state_dir)["athlete_notes"]
        }

        self.assertEqual(
            {"減量: 這陣子少練一點", "長跑日: 習慣週日長跑", "膝蓋: 膝蓋外側有點痛",
             "睡滿八小時還是很累"},
            set(notes),
        )
        lighter = notes["減量: 這陣子少練一點"]
        self.assertEqual(("2026-08-03", "2026-08-24"), (lighter["date"], lighter["review_on"]))
        self.assertEqual("2026-08-03T04:00:00Z", lighter["recorded_at"])
        self.assertNotIn("unfit_today", lighter)
        # A preference with no review day is due on its own day, so it is asked about once.
        habit = notes["長跑日: 習慣週日長跑"]
        self.assertEqual(("2026-07-01", "2026-07-01"), (habit["date"], habit["review_on"]))
        # A named symptom becomes unfit_today.
        self.assertIs(True, notes["膝蓋: 膝蓋外側有點痛"]["unfit_today"])
        # A day's note on how they felt is a note about that day, with no review.
        felt = notes["睡滿八小時還是很累"]
        self.assertEqual(("2026-08-12", None), (felt["date"], felt["review_on"]))
        for note in notes.values():
            self.assertIsInstance(note["note_id"], str)
            self.assertEqual(ATHLETE_REPORTED_SOURCE, note["source"])

    def test_a_legacy_note_reads_like_any_other(self):
        self._legacy_file()
        evidence = load_evidence(self.state_dir)

        rows = {
            row["statement"]: row
            for row in athlete_notes(evidence, as_of=dt.date(2026, 8, 13), timezone_name=TIMEZONE)["notes"]
        }

        self.assertTrue(rows["長跑日: 習慣週日長跑"]["review_due"])
        self.assertFalse(rows["減量: 這陣子少練一點"]["review_due"])
        self.assertNotIn("review_due", rows["睡滿八小時還是很累"])
        # The symptom was said on 2026-08-13 in Taipei, so it limits that day only.
        self.assertIs(True, rows["膝蓋: 膝蓋外側有點痛"]["unfit_today"])
        self.assertTrue(unfit_stated_on(evidence, day=dt.date(2026, 8, 13), timezone_name=TIMEZONE))
        self.assertFalse(unfit_stated_on(evidence, day=dt.date(2026, 8, 14), timezone_name=TIMEZONE))

    def test_the_legacy_ids_are_stable_and_the_next_write_moves_them(self):
        self._legacy_file()
        before = load_evidence(self.state_dir)["athlete_notes"]
        self.assertEqual(before, load_evidence(self.state_dir)["athlete_notes"])

        record_athlete_note(self.state_dir, statement="今天", timezone_name=TIMEZONE, now=NOW)

        stored = json.loads(evidence_path(self.state_dir).read_text(encoding="utf-8"))
        self.assertNotIn("training_preferences", stored)
        self.assertNotIn("subjective_states", stored)
        self.assertEqual(before, stored["athlete_notes"][: len(before)])
        self.assertEqual(len(before) + 1, len(stored["athlete_notes"]))

    def test_a_retracted_legacy_note_does_not_come_back(self):
        self._legacy_file()
        knee = next(
            note for note in load_evidence(self.state_dir)["athlete_notes"]
            if note["statement"].startswith("膝蓋")
        )

        result = retract_athlete_note(self.state_dir, note_id=knee["note_id"])

        self.assertEqual(knee, result["removed"])
        remaining = load_evidence(self.state_dir)["athlete_notes"]
        self.assertNotIn(knee["note_id"], [note["note_id"] for note in remaining])
        self.assertEqual(3, len(remaining))


class RetractAthleteNoteTests(unittest.TestCase):
    """Taking a note back: it no longer holds, or was never meant."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def _record(self, statement: str = "很累", **kwargs: Any) -> dict[str, Any]:
        return record_athlete_note(
            self.state_dir, statement=statement, timezone_name=TIMEZONE, now=NOW, **kwargs
        )["note"]

    def test_the_note_is_removed_and_echoed_back(self):
        stored = self._record()

        result = retract_athlete_note(self.state_dir, note_id=stored["note_id"])

        self.assertTrue(result["retracted"])
        self.assertEqual(stored, result["removed"])
        self.assertEqual(0, result["note_count"])
        self.assertIsNone(result["note"])
        self.assertEqual([], load_evidence(self.state_dir)["athlete_notes"])

    def test_only_the_named_note_goes(self):
        keep = self._record("膝蓋外側有點痛")
        drop = self._record("很累")

        retract_athlete_note(self.state_dir, note_id=drop["note_id"])

        stored = load_evidence(self.state_dir)["athlete_notes"]
        self.assertEqual([keep["note_id"]], [note["note_id"] for note in stored])

    def test_removing_the_note_lifts_the_day_it_limited(self):
        stored = self._record("胸口悶", unfit_today=True)
        today = dt.date(2026, 8, 13)
        self.assertTrue(unfit_stated_on(load_evidence(self.state_dir), day=today, timezone_name=TIMEZONE))

        retract_athlete_note(self.state_dir, note_id=stored["note_id"])

        self.assertFalse(unfit_stated_on(load_evidence(self.state_dir), day=today, timezone_name=TIMEZONE))

    def test_retracting_nothing_is_a_miss_rather_than_an_error(self):
        self._record()

        result = retract_athlete_note(self.state_dir, note_id="not-a-note")

        self.assertTrue(result["retracted"])
        self.assertIsNone(result["removed"])
        self.assertEqual(1, result["note_count"])
        self.assertIn("not-a-note", result["note"])

    def test_a_second_retraction_converges_on_that_same_miss(self):
        stored = self._record()
        retract_athlete_note(self.state_dir, note_id=stored["note_id"])

        again = retract_athlete_note(self.state_dir, note_id=stored["note_id"])

        self.assertTrue(again["retracted"])
        self.assertIsNone(again["removed"])

    def test_a_note_id_that_is_not_one_is_refused(self):
        for note_id in ("", "   ", None, 5):
            with self.subTest(note_id=note_id):
                with self.assertRaises(AthleteEvidenceError):
                    retract_athlete_note(self.state_dir, note_id=note_id)


class StatementKeyTests(unittest.TestCase):
    def test_case_punctuation_and_whitespace_all_fold(self):
        for left, right in (
            ("VO2max", "vo2MAX"),
            ("VO2max", "VO2 max"),
            ("VO2max", "vo2-max"),
            ("body fat", "Body-Fat"),
            ("體重", "體 重"),
        ):
            with self.subTest(left=left, right=right):
                self.assertEqual(statement_key(left), statement_key(right))

    def test_it_folds_spelling_and_never_meaning(self):
        """A looser key than exercise_key; still not a synonym table."""
        self.assertNotEqual(statement_key("體重"), statement_key("body weight"))
        self.assertNotEqual(statement_key("5K"), statement_key("5K time"))
        self.assertNotEqual(statement_key("重訓次數"), statement_key("每週重訓頻率"))

    def test_a_movement_name_keeps_the_stricter_key_it_always_had(self):
        """The two normalizers differ on purpose, so neither drifts onto the other."""
        self.assertNotEqual(exercise_key("bench press"), exercise_key("benchpress"))
        self.assertEqual(statement_key("bench press"), statement_key("benchpress"))


class WeekNoteTests(unittest.TestCase):
    """Issue #164: a constraint that lasts one week, and expires with it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state_dir = Path(self._tmp.name) / "owner"

    def test_a_note_rides_a_lost_day_and_reaches_this_week(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri", "sun"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        result = record_availability(
            self.state_dir,
            week={"unavailable_days": ["fri"], "note": "出差，只有飯店啞鈴"},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        effective = result["effective_this_week"]
        self.assertEqual(["mon", "wed", "sun"], effective["available_days"])
        self.assertEqual(["出差，只有飯店啞鈴"], effective["week_constraints"])

    def test_a_note_can_stand_alone_without_costing_a_day(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        result = record_availability(
            self.state_dir,
            week={"note": "這週工作會拖到很晚"},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        effective = result["effective_this_week"]
        # It moved no day, so it must not read as an adjustment to one.
        self.assertEqual(["mon", "wed", "fri"], effective["available_days"])
        self.assertEqual("recurring", effective["basis"])
        self.assertEqual(["這週工作會拖到很晚"], effective["week_constraints"])

    def test_next_week_is_back_to_the_standing_days_with_no_constraint_left(self):
        record_availability(
            self.state_dir,
            recurring={"basis": "athlete_stated", "available_days": ["mon", "wed", "fri", "sun"]},
            timezone_name=TIMEZONE,
            now=NOW,
        )
        record_availability(
            self.state_dir,
            week={"unavailable_days": ["fri"], "note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        evidence = load_evidence(self.state_dir)
        next_week = effective_availability(
            evidence, week_start=dt.date.fromisoformat(NEXT_WEEK)
        )

        # The standing statement was never touched, so Friday is simply back.
        self.assertEqual(["mon", "wed", "fri", "sun"], next_week["available_days"])
        self.assertEqual([], next_week["week_constraints"])
        self.assertEqual("recurring", next_week["basis"])

    def test_a_week_statement_that_says_nothing_at_all_is_refused(self):
        with self.assertRaises(AthleteEvidenceError):
            record_availability(
                self.state_dir, week={}, timezone_name=TIMEZONE, now=NOW
            )

    def test_a_blank_note_is_refused_rather_than_stored_as_a_constraint(self):
        with self.assertRaises(AthleteEvidenceError):
            record_availability(
                self.state_dir,
                week={"unavailable_days": ["fri"], "note": "   "},
                timezone_name=TIMEZONE,
                now=NOW,
            )

    def test_a_note_alone_leaves_availability_unstated_rather_than_empty(self):
        """Nobody named a training day, and a note about travel does not name one."""
        record_availability(
            self.state_dir,
            week={"note": "出差"},
            timezone_name=TIMEZONE,
            now=NOW,
        )

        effective = effective_availability(
            load_evidence(self.state_dir), week_start=dt.date.fromisoformat(THIS_WEEK)
        )
        self.assertIsNone(effective["basis"])
        self.assertEqual([], effective["available_days"])
        self.assertEqual(["出差"], effective["week_constraints"])
