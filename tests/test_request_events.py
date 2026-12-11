"""The full product's 90-day tool-call record (issue #556), as a store on its own."""

from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from garmin_coach_loop import request_events
from garmin_coach_loop.request_events import RequestEvents, read_rows, refused_field

NOW = dt.datetime(2026, 11, 28, 12, 0, tzinfo=dt.timezone.utc)


class RefusedFieldTests(unittest.TestCase):
    def test_a_request_refusal_yields_its_field_path_and_not_the_sentence(self):
        self.assertEqual(
            "initialization_request.availability",
            refused_field(
                "invalid_request", "initialization_request.availability does not accept note"
            ),
        )

    def test_a_validation_refusal_yields_the_path_it_names(self):
        self.assertEqual(
            "sessions[0].time_window",
            refused_field("invalid_request", "sessions[0].time_window must be an object"),
        )

    def test_a_validation_report_yields_its_first_field_path(self):
        self.assertEqual(
            "week.sessions[2].plan.steps[0].duration_minutes",
            refused_field(
                "validation_failed",
                None,
                [
                    "week.sessions[2].plan.steps[0].duration_minutes must be >= 1",
                    "goal.outcome is required",
                ],
            ),
        )

    def test_a_collected_refusal_yields_the_path_its_first_problem_names(self):
        """Both refused first plans in the first claude.ai run on 1.4.16 recorded no field:
        a refusal that collects several problems opens with their count, not a path."""
        self.assertEqual(
            "initialization_request.cycle",
            refused_field(
                "invalid_request",
                "2 problems: (1) initialization_request.cycle is missing outlook | "
                "(2) initialization_request.week_start must be 2026-12-02 -- a first week "
                "starts when its cycle does",
            ),
        )
        # The false-positive control: a first problem with no path still yields none, and
        # a later problem's path is not taken in its place.
        self.assertIsNone(
            refused_field("invalid_request", "2 problems: (1) 週二晚上 跟同事跑 | (2) goal.outcome is required")
        )

    def test_free_text_around_a_path_never_comes_through(self):
        # The harmful case: an athlete's words inside a refusal sentence. Only the path,
        # which this product's own validators spell, survives.
        field = refused_field(
            "invalid_request", "week.sessions[0].label 週二晚上 跟同事跑 is too long"
        )
        self.assertEqual("week.sessions[0].label", field)
        self.assertIsNone(refused_field("invalid_request", "週二晚上 跟同事跑"))
        self.assertIsNone(refused_field("invalid_request", "A plan needs a goal"))
        self.assertIsNone(refused_field("invalid_request", None))

    def test_a_provider_failure_stores_no_field_even_though_its_detail_opens_with_a_dotted_name(self):
        # Every provider failure detail starts with the provider's hostname, which looks
        # exactly like a path of lowercase identifiers.
        for detail in (
            "intervals.icu returned invalid JSON",
            "intervals.icu rejected the credential",
        ):
            with self.subTest(detail=detail):
                self.assertIsNone(refused_field("provider_error", detail))
        # Not even a real path is kept for a refusal that is not about the request: the
        # code decides, not the text.
        self.assertIsNone(refused_field("provider_error", "week.sessions[0].label is bad"))
        self.assertIsNone(refused_field("delivery_blocked", "week.sessions[0].label is bad"))

    def test_a_dotted_word_that_is_not_a_field_stores_nothing(self):
        for detail in (
            "unknown timezone: 'mars.olympus'",
            "see docs.example about this value",
            "the value 3.5 is too high",
            "send it to coach.example.org please",
        ):
            with self.subTest(detail=detail):
                self.assertIsNone(refused_field("invalid_request", detail))

    def test_a_top_level_field_is_kept_when_the_validator_names_it(self):
        """Issue #622: preparing before reading recorded no field at all."""
        self.assertEqual(
            "context",
            refused_field("invalid_request", "context is required: call getCoachState with read first"),
        )
        self.assertEqual(
            "available_days",
            refused_field("invalid_request", "available_days must be an array of weekday names"),
        )
        # The false-positive control: one lowercase word that is not followed by the
        # validator's verb is a sentence, not a field.
        for detail in ("the value 3.5 is too high", "no CoachContext with that id is held",
                       "context was not sent"):
            with self.subTest(detail=detail):
                self.assertIsNone(refused_field("invalid_request", detail))

    def test_a_long_path_is_cut_rather_than_kept_whole(self):
        path = "a." + ".".join(["segment"] * 40)
        self.assertLessEqual(len(refused_field("invalid_request", path)), 160)


class ClientClassTests(unittest.TestCase):
    def test_the_column_holds_one_word_or_null_and_never_the_origin(self):
        # The harmful case: a registrant-chosen origin, which could be any string.
        for origin in ("https://new-agent.example", "https://claude.ai.attacker.example", "x" * 500):
            with self.subTest(origin=origin[:40]):
                self.assertEqual("unverified", request_events.client_class(origin))
        # The control: a call whose bearer names no origin is not labelled unverified.
        self.assertIsNone(request_events.client_class(None))
        self.assertIsNone(request_events.client_class(""))

    def test_the_word_is_the_one_the_registry_uses_for_an_unverified_entry(self):
        from garmin_coach_loop.gateway import ENTRY_ORIGIN_UNVERIFIED

        self.assertEqual(ENTRY_ORIGIN_UNVERIFIED, request_events.CLIENT_UNVERIFIED)


class RequestEventsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / request_events.FILE_NAME

    def tearDown(self):
        self._tmp.cleanup()

    def test_a_row_holds_only_the_closed_fields(self):
        events = RequestEvents(self.path, retention_days=90)

        self.assertTrue(
            events.record(
                at=NOW,
                account="0123456789abcdef",
                tool="prepareCoachDecision",
                outcome="blocked:invalid_request",
                field="change_request.week.intent",
                client=request_events.CLIENT_UNVERIFIED,
                protocol="2026-07-28",
                intervals_calls=None,
                duration_ms=42,
            )
        )

        (row,) = read_rows(self.path)
        self.assertEqual(
            {
                "at": "2026-11-28T12:00:00+00:00",
                "account": "0123456789abcdef",
                "tool": "prepareCoachDecision",
                "outcome": "blocked:invalid_request",
                "field": "change_request.week.intent",
                "client": "unverified",
                "protocol": "2026-07-28",
                "intervals_calls": None,
                "duration_ms": 42,
            },
            row,
        )

    def test_rows_older_than_the_retention_are_pruned(self):
        events = RequestEvents(self.path, retention_days=90)
        events.record(at=NOW - dt.timedelta(days=91), account="a" * 16, tool="getCoachState", outcome="passed")
        events.record(at=NOW - dt.timedelta(days=89), account="b" * 16, tool="getCoachState", outcome="passed")
        # A later instance, as after a restart, prunes on its first write.
        RequestEvents(self.path, retention_days=90).record(
            at=NOW, account="c" * 16, tool="startCoachSession", outcome="no_plan_state"
        )

        self.assertEqual(["b" * 16, "c" * 16], [row["account"] for row in read_rows(self.path)])

    def test_a_failed_write_is_reported_and_never_raised(self):
        # The file's directory does not exist, so sqlite cannot open it.
        events = RequestEvents(Path(self._tmp.name) / "missing" / request_events.FILE_NAME, retention_days=90)
        with self.assertLogs("garmin_coach_loop.request_events", level="WARNING"):
            self.assertFalse(
                events.record(at=NOW, account="a" * 16, tool="getCoachState", outcome="passed")
            )

    def test_a_record_kept_for_no_days_is_refused_at_construction(self):
        with self.assertRaises(ValueError):
            RequestEvents(self.path, retention_days=0)

    def test_reading_never_creates_the_file(self):
        self.assertEqual([], read_rows(self.path))
        self.assertFalse(self.path.exists())


class RequestEventScopeTests(unittest.TestCase):
    def test_only_the_full_product_keeps_a_record(self):
        self.assertEqual(90, request_events.retention_days("hybrid"))
        # The Plugin entry: held to a reviewer's read-only reading of its tools (#408).
        self.assertEqual(0, request_events.retention_days("training"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
