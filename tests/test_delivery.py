from __future__ import annotations

import copy
import datetime as dt
import io
import json
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from failure_injection import (
    assert_unreconciled_delivery_fences,
    fail_nth_calendar_write,
    isolated_product_home,
)
from garmin_coach_loop.cli import main as cli_main
from garmin_coach_loop.delivery import (
    DeliveryBudgetExhaustedError,
    DeliveryError,
    IntervalsTransport,
    _calendar_entry_from_session,
    _provider_payload,
    _resolved_ceiling_bpm,
    _workout_from_session,
    approve_delivery_proposal,
    approve_delivery_set,
    approve_withdrawal_set,
    deliver_approved_set,
    hr_ceiling_percent_lthr,
    intervals_description,
    prepare_delivery_proposal,
    prepare_delivery_set,
    prepare_withdrawal_set,
    publish_delivery,
    publish_delivery_set,
    withdraw_approved_set,
)
from garmin_coach_loop.delivery import (
    _reconcile_attempt,
    record_delivery_attempt_operation,
)
from garmin_coach_loop.plan_change import project_change_request
from garmin_coach_loop.validation import (
    SPORTS as VALIDATION_SPORTS,
    validate_plan_state,
    _expected_context_baseline,
    _expected_current_calendar,
    _expected_goal_context,
)
from garmin_coach_loop.delivery_content import delivery_session_content
from garmin_coach_loop.plan_change import _publish_supported
from garmin_coach_loop.prescription import (
    _WORDS,
    DELIVERED_SPORTS,
    LANGUAGES,
    SESSION_LABELS,
    render_prescription,
    session_title,
    strength_title_suffix,
)
from garmin_coach_loop.source_intervals import (
    IntervalsCredentials,
    ProviderAuthError,
    ProviderBudgetExhaustedError,
    ProviderResponse,
)
from garmin_coach_loop.store import (
    DELIVERY_ATTEMPT_FILE,
    WRITER_CONTRACT_VERSION,
    adopt_store,
    close_delivery_attempt,
    open_delivery_attempt,
    restore_snapshot,
    snapshot_store,
    unresolved_delivery_operations,
    StateStoreError,
    apply_decision,
    apply_delivery_observations,
    canonical_hash,
    doctor_store,
    init_store,
    pending_delivery_attempt,
    read_current_plan,
    status_store,
)

try:
    from jsonschema import Draft202012Validator, FormatChecker
except ImportError:  # The runtime validators remain dependency-free.
    Draft202012Validator = None
    FormatChecker = None


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "garmin-coach-loop-28-day"


def load(name: str) -> dict[str, Any]:
    return json.loads((EXAMPLE / name).read_text(encoding="utf-8"))


def plan_fixture() -> dict[str, Any]:
    plan = load("plan-state-v1.json")
    for session in plan["week"]["sessions"]:
        if session["session_id"] in {"run-quality-01", "run-long-01"}:
            session["execution"]["publish_supported"] = True
    return plan


def four_by_800_steps() -> list[dict[str, Any]]:
    return [
        {
            "kind": "work",
            "name": "Warm-up",
            "duration": {"kind": "time", "seconds": 600},
            "target": {"kind": "open"},
        },
        {
            "kind": "repeat",
            "repetitions": 4,
            "steps": [
                {
                    "kind": "work",
                    "name": "800 m interval",
                    "duration": {"kind": "distance", "meters": 800},
                    "target": {
                        "kind": "pace",
                        "unit": "sec_per_km",
                        "low_seconds_per_km": 320,
                        "high_seconds_per_km": 335,
                    },
                },
                {
                    "kind": "work",
                    "name": "400 m recovery",
                    "duration": {"kind": "distance", "meters": 400},
                    "target": {"kind": "open"},
                },
            ],
        },
        {
            "kind": "work",
            "name": "Cool-down",
            "duration": {"kind": "time", "seconds": 600},
            "target": {"kind": "open"},
        },
    ]


# The Run threshold HR of the fixture account, matching the live account the `% LTHR`
# encoding was verified against on 2026-08-14: `50-86% LTHR` reached the watch as
# `81-140 bpm`, so a 140 bpm plan ceiling resolves to exactly 86%.
FIXTURE_RUN_THRESHOLD_HR = 163


def provider_step(
    step: dict[str, Any], resolution: dict[str, Any] | None = None
) -> dict[str, Any]:
    """What Intervals echoes for one step it parsed out of the delivered workout text."""
    if step["kind"] == "repeat":
        return {
            "reps": step["repetitions"],
            "steps": [provider_step(child, resolution) for child in step["steps"]],
        }
    result: dict[str, Any] = {"text": step["name"]}
    duration = step["duration"]
    if duration["kind"] == "time":
        result["duration"] = duration["seconds"]
    else:
        result["distance"] = duration["meters"]
    target = step["target"]
    if target["kind"] == "pace":
        result["pace"] = {
            "start": target["low_seconds_per_km"],
            "end": target["high_seconds_per_km"],
            "units": "secs/km",
        }
    elif target["kind"] == "hr_ceiling":
        assert resolution is not None, "an hr_ceiling read-back needs the confirmed resolution"
        result["hr"] = {
            "start": resolution["percent_lthr_low"],
            "end": resolution["percent_lthr_high"],
            "units": "%lthr",
        }
    return result


def hr_ceiling_steps(ceiling_bpm: int = 140) -> list[dict[str, Any]]:
    return [
        {
            "kind": "work",
            "name": "Easy run",
            "duration": {"kind": "time", "seconds": 1800},
            "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": ceiling_bpm},
        },
    ]


def hr_ceiling_plan_fixture(ceiling_bpm: int = 140) -> dict[str, Any]:
    plan = plan_fixture()
    session = next(
        item for item in plan["week"]["sessions"] if item["session_id"] == "run-quality-01"
    )
    session["plan"] = {
        "kind": "time_axis",
        "name": "Easy recovery run",
        "steps": hr_ceiling_steps(ceiling_bpm),
    }
    session["prescription"] = render_prescription(session["plan"])
    return plan


def rerendered(session: dict[str, Any]) -> dict[str, Any]:
    """Keep a hand-edited session's prescription the rendering of its own plan.

    Every production write path renders it; a test that edits a plan directly has to do
    the same, or the plan it built is refused for describing itself as what it used to be.
    """
    session["prescription"] = render_prescription(session["plan"])
    return session


class FakeTransport:
    def __init__(self, *, events: list[dict[str, Any]] | None = None):
        self.events = list(events or [])
        self.bulk_calls: list[dict[str, Any]] = []
        self.get_calls: list[str] = []
        self.deleted: list[str] = []
        self.readbacks: dict[str, dict[str, Any]] = {}
        # The healthy provider state: settings readable, Run threshold pace configured
        # (m/s, the unit Intervals stores). Tests that need the other two answers set
        # `threshold_pace = None` (readable and unset) or `settings_readable = False`
        # (the hosted OAuth path, which may not read athlete settings at all).
        self.threshold_pace: Any = 2.7027
        self.threshold_hr: Any = FIXTURE_RUN_THRESHOLD_HR
        self.settings_readable = True
        self.threshold_pace_reads = 0
        self.threshold_hr_reads = 0
        self.settings_updates: list[dict[str, Any]] = []

    def require_run_sport_settings(self) -> dict[str, Any] | None:
        self.threshold_pace_reads += 1
        if not self.settings_readable:
            raise DeliveryError("Intervals GET failed with HTTP 403")
        return {
            "types": ["Run"],
            "threshold_pace": self.threshold_pace,
            "lthr": self.threshold_hr,
        }

    def update_run_sport_settings(self, patch: dict[str, Any]) -> dict[str, Any] | None:
        self.settings_updates.append(copy.deepcopy(patch))
        self.threshold_pace = patch["threshold_pace"]
        return self.require_run_sport_settings()

    def run_threshold_pace(self) -> tuple[bool, Any]:
        self.threshold_pace_reads += 1
        if not self.settings_readable:
            return (False, None)
        return (True, self.threshold_pace)

    def run_threshold_hr(self) -> tuple[bool, Any]:
        self.threshold_hr_reads += 1
        if not self.settings_readable:
            return (False, None)
        return (True, self.threshold_hr)

    def list_events(self, day: str) -> list[dict[str, Any]]:
        return copy.deepcopy([
            event for event in self.events
            if str(event.get("start_date_local", ""))[:10] == day
        ])

    def list_events_range(self, oldest: str, newest: str) -> list[dict[str, Any]]:
        return copy.deepcopy([
            event for event in self.events
            if oldest <= str(event.get("start_date_local", ""))[:10] <= newest
        ])

    def find_event(self, event_id: str) -> dict[str, Any] | None:
        stored = next(
            (event for event in self.events if str(event.get("id")) == str(event_id)), None
        )
        return copy.deepcopy(stored) if stored is not None else None

    def delete_event(self, event_id: str) -> None:
        self.deleted.append(str(event_id))
        self.events = [
            event for event in self.events if str(event.get("id")) != str(event_id)
        ]

    def bulk_upsert(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        self.bulk_calls.append(copy.deepcopy(event))
        existing = next(
            (item for item in self.events if item.get("external_id") == event["external_id"]),
            None,
        )
        event_id = str(existing["id"]) if existing else str(9000 + len(self.bulk_calls))
        self.events = [item for item in self.events if item.get("external_id") != event["external_id"]]
        self.events.append({"id": event_id, **event})
        self.readbacks[event_id] = self._readback(event_id, event)
        return [{"id": event_id, **event}]

    def get_event(self, event_id: str) -> dict[str, Any]:
        self.get_calls.append(event_id)
        return copy.deepcopy(self.readbacks[event_id])

    def _readback(self, event_id: str, event: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("tests must install a proposal-aware readback")


def install_readback_builder(
    transport: FakeTransport,
    proposal: dict[str, Any] | list[dict[str, Any]],
) -> None:
    proposals = proposal if isinstance(proposal, list) else [proposal]
    by_external_id = {item["owned_external_id"]: item for item in proposals}

    def build(event_id: str, event: dict[str, Any]) -> dict[str, Any]:
        selected = by_external_id[event["external_id"]]
        resolution = (selected.get("preview") or {}).get("hr_ceiling_resolution")
        return {
            "id": int(event_id),
            **event,
            "workout_doc": {
                "steps": [
                    provider_step(step, resolution) for step in selected["workout"]["steps"]
                ]
            },
        }

    transport._readback = build  # type: ignore[method-assign]


class DeliveryFlowTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan_fixture()
        self.now = dt.datetime(2026, 8, 12, 10, 0, tzinfo=dt.timezone.utc)
        self.proposal = prepare_delivery_proposal(
            self.plan, "run-quality-01", now=self.now
        )
        self.approval = approve_delivery_proposal(
            self.proposal,
            approved_by="fixture-athlete",
            approved_at=self.now,
        )

    def test_create_then_readback_returns_observation_with_internal_event_id(self):
        transport = FakeTransport()
        install_readback_builder(transport, self.proposal)

        receipt = publish_delivery(
            self.proposal,
            self.approval,
            load_current_plan=lambda: self.plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        self.assertEqual("upserted", receipt["operation"])
        self.assertEqual("9001", receipt["observation"]["external_id"])
        self.assertEqual(self.plan["version"], receipt["observation"]["plan_version"])
        self.assertEqual(
            self.proposal["session_content_hash"],
            receipt["observation"]["session_content_hash"],
        )
        self.assertEqual(
            self.proposal["proposal_hash"], receipt["observation"]["proposal_hash"]
        )
        self.assertNotEqual(receipt["owned_external_id"], receipt["observation"]["external_id"])
        self.assertEqual(1, len(transport.bulk_calls))
        self.assertNotIn("workout_doc", transport.bulk_calls[0])
        self.assertEqual(["9001"], transport.get_calls)

    def test_existing_exact_owned_event_is_deduplicated_without_a_write(self):
        event = {
            "id": 8123,
            "external_id": self.proposal["owned_external_id"],
            "category": "WORKOUT",
            "type": "Run",
            "name": self.proposal["workout"]["name"],
            "start_date_local": "2026-08-13T00:00:00",
            "description": self.proposal["workout"]["description"],
            "workout_doc": {
                "steps": [provider_step(step) for step in self.proposal["workout"]["steps"]]
            },
        }
        transport = FakeTransport(events=[event])
        transport.readbacks["8123"] = event

        receipt = publish_delivery(
            self.proposal,
            self.approval,
            load_current_plan=lambda: self.plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("deduplicated_existing", receipt["operation"])
        self.assertEqual("8123", receipt["observation"]["external_id"])
        self.assertEqual([], transport.bulk_calls)

    def test_other_workouts_on_the_same_day_are_not_a_universal_collision(self):
        transport = FakeTransport(
            events=[{"id": 10, "external_id": "gcl:another-session", "category": "WORKOUT"}]
        )
        install_readback_builder(transport, self.proposal)

        receipt = publish_delivery(
            self.proposal,
            self.approval,
            load_current_plan=lambda: self.plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("upserted", receipt["operation"])
        self.assertEqual(1, len(transport.bulk_calls))

    def test_readback_mismatch_returns_no_accepted_receipt(self):
        transport = FakeTransport()
        install_readback_builder(transport, self.proposal)
        original = transport._readback

        def mismatch(event_id: str, event: dict[str, Any]) -> dict[str, Any]:
            readback = original(event_id, event)
            readback["workout_doc"]["steps"][1]["steps"][0]["pace"]["start"] += 30
            return readback

        transport._readback = mismatch  # type: ignore[method-assign]
        with self.assertRaisesRegex(DeliveryError, "pace target mismatch"):
            publish_delivery(
                self.proposal,
                self.approval,
                load_current_plan=lambda: self.plan,
                transport=transport,
                now=self.now,
            )

    def test_a_running_session_with_an_unstructured_plan_cannot_reach_delivery_at_all(self):
        """A prose running workout is unrepresentable, not merely undelivered (#158).

        The 2026-08-18 dogfood round asked where "runs are always delivered
        structured" should live. The answer is already two layers deep: the
        PlanState schema refuses a running session whose plan is not time_axis
        steps, so the prose workout that silently reaches the watch with no
        step guidance cannot even be stored, let alone prepared for delivery.
        """
        for label, mutate in (
            ("non-time_axis kind", lambda s: s.__setitem__("plan", {"kind": "outline", "name": "easy run"})),
            ("plan missing", lambda s: s.pop("plan")),
        ):
            with self.subTest(label):
                plan = copy.deepcopy(self.plan)
                session = next(
                    item for item in plan["week"]["sessions"]
                    if item["session_id"] == "run-quality-01"
                )
                mutate(session)
                with self.assertRaisesRegex(DeliveryError, "current PlanState is invalid"):
                    prepare_delivery_proposal(plan, "run-quality-01", now=self.now)

    def test_readback_with_no_parsed_steps_fails_closed(self):
        """Provider acceptance without parsed steps is a failed delivery (#158).

        Intervals can accept an event whose workout_doc carries no steps -- on
        the watch that is a title with no phase-by-phase guidance. The read-back
        treats that as a step-count mismatch, never as a success with a hint.
        """
        transport = FakeTransport()
        install_readback_builder(transport, self.proposal)
        original = transport._readback

        def unparsed(event_id: str, event: dict[str, Any]) -> dict[str, Any]:
            readback = original(event_id, event)
            readback["workout_doc"]["steps"] = []
            return readback

        transport._readback = unparsed  # type: ignore[method-assign]
        with self.assertRaisesRegex(DeliveryError, "step count mismatch"):
            publish_delivery(
                self.proposal,
                self.approval,
                load_current_plan=lambda: self.plan,
                transport=transport,
                now=self.now,
            )

    def test_noncanonical_targets_fail_closed_before_preview(self):
        for mutation in ("percent", "unknown"):
            with self.subTest(mutation=mutation):
                plan = copy.deepcopy(self.plan)
                target = next(
                    item for item in plan["week"]["sessions"]
                    if item["session_id"] == "run-quality-01"
                )["plan"]["steps"][1]["steps"][0]["target"]
                if mutation == "percent":
                    target["percent_of"] = "threshold_pace"
                else:
                    target["unit"] = "%pace"
                with self.assertRaisesRegex(DeliveryError, "current PlanState is invalid"):
                    prepare_delivery_proposal(plan, "run-quality-01", now=self.now)

    def test_non_positive_or_reversed_absolute_pace_is_blocked(self):
        for low, high in ((0, 320), (340, 320)):
            with self.subTest(low=low, high=high):
                plan = copy.deepcopy(self.plan)
                target = next(
                    item for item in plan["week"]["sessions"]
                    if item["session_id"] == "run-quality-01"
                )["plan"]["steps"][1]["steps"][0]["target"]
                target["low_seconds_per_km"] = low
                target["high_seconds_per_km"] = high
                with self.assertRaisesRegex(DeliveryError, "current PlanState is invalid"):
                    prepare_delivery_proposal(plan, "run-quality-01", now=self.now)

    def test_absolute_pace_requires_measured_threshold_anchor_at_prepare_boundary(self):
        unknown = copy.deepcopy(self.plan)
        unknown["athlete_baseline"]["threshold_pace_sec_per_km"] = None
        with self.assertRaisesRegex(DeliveryError, "requires measured.*threshold_pace"):
            prepare_delivery_proposal(unknown, "run-quality-01", now=self.now)

        measured = prepare_delivery_proposal(self.plan, "run-quality-01", now=self.now)
        self.assertEqual("AWAITING_CONFIRMATION", measured["state"])

    def test_moved_and_replaced_running_sessions_remain_deliverable(self):
        for status in ("moved", "replaced"):
            with self.subTest(status=status):
                plan = copy.deepcopy(self.plan)
                next(
                    item for item in plan["week"]["sessions"]
                    if item["session_id"] == "run-quality-01"
                )["match_status"] = status
                proposal = prepare_delivery_proposal(plan, "run-quality-01", now=self.now)
                self.assertEqual("run-quality-01", proposal["session_id"])

    def _strength_plan(self) -> dict[str, Any]:
        plan = copy.deepcopy(self.plan)
        next(
            item for item in plan["week"]["sessions"]
            if item["session_id"] == "strength-upper-01"
        )["execution"]["publish_supported"] = True
        return plan

    def test_strength_publishes_a_titled_calendar_entry_carrying_no_structure(self):
        plan = self._strength_plan()
        proposal = prepare_delivery_proposal(plan, "strength-upper-01", now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        # Intervals echoes a workout_doc container with no steps for a calendar entry.
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {"steps": [], "description": event["description"]},
        }

        receipt = publish_delivery(
            proposal,
            approval,
            load_current_plan=lambda: plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        written = transport.bulk_calls[0]
        self.assertEqual("WeightTraining", written["type"])
        # A session with no label is titled with the sport's word, then the primary lift:
        # 臥推 is movements[0], and its pending load stays in the description.
        self.assertEqual("重訓 臥推5x5", written["name"])
        # The calendar description is the session's own prescription, which is now the
        # rendering of its movement list rather than a sentence written beside it.
        self.assertEqual("臥推 5x5 待確認\n伏地挺身 3x12 自重", written["description"])
        self.assertNotIn("workout_doc", written)
        self.assertNotIn("steps", proposal["workout"])

    def test_an_intent_line_that_counts_still_reaches_an_unstructured_day(self):
        """The false-positive control for archived issue #99, end to end rather than in isolation.

        Refusing a prescribed number in `purpose` is only worth having if the field still
        does its job, and on a strength day with no movement list its job is titling the
        calendar entry -- the only place that says what the day holds. The title here
        carries a digit on purpose: it is the shape the athlete's own naming convention
        produces, it passes the refusal, and it survives validation, approval, the
        provider write and read-back unchanged.
        """
        plan = self._strength_plan()
        session = next(
            item for item in plan["week"]["sessions"]
            if item["session_id"] == "strength-upper-01"
        )
        session["purpose"] = "本週第 2 次上肢，維持 Zone 2 以外的刺激"
        session["plan"] = {"kind": "unstructured"}
        rerendered(session)
        proposal = prepare_delivery_proposal(plan, "strength-upper-01", now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {"steps": [], "description": event["description"]},
        }

        receipt = publish_delivery(
            proposal,
            approval,
            load_current_plan=lambda: plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        self.assertEqual(
            "本週第 2 次上肢，維持 Zone 2 以外的刺激", transport.bulk_calls[0]["name"]
        )
        self.assertEqual("不設定量化目標", transport.bulk_calls[0]["description"])

    def test_a_prescribed_pace_in_the_intent_line_never_reaches_the_calendar(self):
        # The harmful case at the delivery boundary: `_current_plan_is_valid` runs the
        # same validator, so a title carrying a number no baseline vouches for stops
        # before anything is written to the provider.
        plan = self._strength_plan()
        next(
            item for item in plan["week"]["sessions"]
            if item["session_id"] == "strength-upper-01"
        )["purpose"] = "臥推推到 80kg"
        with self.assertRaisesRegex(DeliveryError, "current PlanState is invalid"):
            prepare_delivery_proposal(plan, "strength-upper-01", now=self.now)

    def test_strength_readback_carrying_workout_steps_fails_closed(self):
        plan = self._strength_plan()
        proposal = prepare_delivery_proposal(plan, "strength-upper-01", now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {"steps": [{"duration": 600}]},
        }

        with self.assertRaisesRegex(DeliveryError, "unexpectedly carries workout steps"):
            publish_delivery(
                proposal,
                approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )

    def test_strength_without_a_purpose_cannot_title_a_calendar_entry(self):
        plan = self._strength_plan()
        next(
            item for item in plan["week"]["sessions"]
            if item["session_id"] == "strength-upper-01"
        )["purpose"] = "   "
        with self.assertRaisesRegex(DeliveryError, "current PlanState is invalid"):
            prepare_delivery_proposal(plan, "strength-upper-01", now=self.now)

    def test_strength_with_an_unstructured_plan_keeps_its_purpose_as_title(self):
        """The athlete's own decision to decline quantification (2026-08-14) still delivers.

        An unstructured strength plan has no primary movement to compose, so the title is
        the purpose, where the coach wrote the movements down; the description is the
        prescription, as on every strength entry.
        """
        plan = self._strength_plan()
        session = next(
            item for item in plan["week"]["sessions"]
            if item["session_id"] == "strength-upper-01"
        )
        session["plan"] = {"kind": "unstructured"}
        rerendered(session)
        proposal = prepare_delivery_proposal(plan, "strength-upper-01", now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {"steps": [], "description": event["description"]},
        }

        receipt = publish_delivery(
            proposal,
            approval,
            load_current_plan=lambda: plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        self.assertEqual(
            "Maintain upper-body strength with low-volume lower accessory work",
            transport.bulk_calls[0]["name"],
        )
        self.assertEqual("不設定量化目標", transport.bulk_calls[0]["description"])

    def test_strength_readback_name_mismatch_fails_closed(self):
        plan = self._strength_plan()
        proposal = prepare_delivery_proposal(plan, "strength-upper-01", now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            # The provider echoes back a name other than the composed title this delivery
            # approved -- the shape an event written before titles were composed carries.
            "name": "胸日",
            "workout_doc": {"steps": [], "description": event["description"]},
        }

        with self.assertRaisesRegex(DeliveryError, "read-back workout name mismatch"):
            publish_delivery(
                proposal,
                approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )

    def test_absolute_heart_rate_is_blocked_instead_of_converted_to_percent_hr(self):
        plan = copy.deepcopy(self.plan)
        next(
            item for item in plan["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )["plan"]["steps"][0]["target"] = {
            "kind": "heart_rate",
            "unit": "bpm",
            "low_bpm": None,
            "high_bpm": 140,
        }
        with self.assertRaisesRegex(DeliveryError, "current PlanState is invalid"):
            prepare_delivery_proposal(plan, "run-quality-01", now=self.now)

    def test_hr_ceiling_is_delivered_as_percent_lthr_workout_text(self):
        # Issue #22, device-verified 2026-08-14: an absolute-bpm ceiling supplied through
        # `workout_doc` reached the watch as 1-252 bpm -- a target that displays and
        # constrains nothing. `% LTHR` is the encoding the provider parses and exports, so
        # the ceiling now ships as ordinary workout text and no `workout_doc` is sent.
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        install_readback_builder(transport, proposal)

        receipt = publish_delivery(
            proposal,
            approval,
            load_current_plan=lambda: plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        written = transport.bulk_calls[0]
        self.assertNotIn("workout_doc", written)
        self.assertEqual("- Easy run 30m 50-86% LTHR", written["description"])

    def test_the_preview_states_the_bpm_the_confirmed_percentage_resolves_to(self):
        # The athlete confirms a ceiling in bpm; `86% LTHR` is one provider's way of
        # saying it. Both are bound by the proposal hash, so the number shown is the
        # number delivered -- and 86% of 163 is 140.18, which resolves to the 140 the
        # plan asked for and never above it.
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )

        self.assertEqual(
            {
                "run_threshold_hr": 163,
                "percent_lthr_low": 50,
                "percent_lthr_high": 86,
                "resolved_ceiling_bpm": 140,
                "plan_ceiling_bpm": 140,
            },
            proposal["preview"]["hr_ceiling_resolution"],
        )

    def test_the_resolved_ceiling_never_rounds_up_past_the_plan_ceiling(self):
        # The one guarantee this encoding has to keep, over the whole range of ceilings a
        # recovery run can carry: a percentage that resolved even one bpm above the plan
        # would be the silent loosening the absolute-bpm path was removed for.
        for ceiling in range(90, 164):
            with self.subTest(ceiling=ceiling):
                low, high = hr_ceiling_percent_lthr(ceiling, FIXTURE_RUN_THRESHOLD_HR)
                resolved = _resolved_ceiling_bpm(high, FIXTURE_RUN_THRESHOLD_HR)
                self.assertLessEqual(resolved, ceiling)
                self.assertEqual(50, low)
                # ...and it is the tightest such percentage, not an over-cautious one.
                self.assertGreater(
                    _resolved_ceiling_bpm(high + 1, FIXTURE_RUN_THRESHOLD_HR), ceiling
                )

    def test_a_ceiling_with_no_readable_threshold_hr_blocks_at_preview(self):
        # Fail closed before the athlete confirms anything, not at publish and never by
        # silently downgrading to an open target.
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        with self.assertRaisesRegex(DeliveryError, "Run threshold HR could not be read"):
            prepare_delivery_proposal(plan, "run-quality-01", now=self.now)

    def test_a_workout_with_no_ceiling_never_reads_the_threshold_hr(self):
        # The block is narrow by construction: only a ceiling needs the account's
        # threshold, so every other workout previews without touching the provider.
        reads: list[int] = []

        def reader() -> int | None:
            reads.append(1)
            return FIXTURE_RUN_THRESHOLD_HR

        prepare_delivery_proposal(
            self.plan, "run-quality-01", now=self.now, read_run_threshold_hr=reader
        )
        self.assertEqual([], reads)

    def test_a_ceiling_below_every_usable_percentage_blocks_rather_than_guesses(self):
        # 50% of threshold is the floor the grammar requires. A ceiling under it cannot be
        # expressed at all, and the message names both numbers that could be wrong.
        with self.assertRaisesRegex(DeliveryError, "cannot be delivered against"):
            hr_ceiling_percent_lthr(70, FIXTURE_RUN_THRESHOLD_HR)

    def test_readback_percent_of_max_hr_instead_of_threshold_fails_closed(self):
        # The original dogfood failure (#38): `77-83% HR` was resolved against max HR
        # rather than threshold, so a recovery run meant to stay under 140 enforced a
        # 139-149 bpm floor. A percentage is not enough; it has to be `%lthr`.
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {
                "steps": [
                    {"text": "Easy run", "duration": 1800,
                     "hr": {"units": "%hr", "start": 77, "end": 83}}
                ]
            },
        }
        with self.assertRaisesRegex(DeliveryError, "must be resolved against threshold HR"):
            publish_delivery(
                proposal, approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )

    def test_readback_absolute_bpm_fails_closed(self):
        # The shape this product used to send. It is now a failure, so the removed escape
        # hatch cannot come back through the provider either.
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {
                "steps": [
                    {"text": "Easy run", "duration": 1800,
                     "hr": {"units": "bpm", "start": 0, "end": 140}}
                ]
            },
        }
        with self.assertRaisesRegex(DeliveryError, "must be resolved against threshold HR"):
            publish_delivery(
                proposal, approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )

    def test_readback_ceiling_resolving_above_the_plan_ceiling_fails_closed(self):
        # The check that carries the safety claim: whatever percentage the provider says
        # it parsed is resolved back into bpm and must land under the plan's ceiling. 87%
        # of 163 is 142, so this is the one-percent slip that would matter on the watch.
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {
                "steps": [
                    {"text": "Easy run", "duration": 1800,
                     "hr": {"units": "%lthr", "start": 50, "end": 87}}
                ]
            },
        }
        with self.assertRaisesRegex(DeliveryError, "is not the confirmed ceiling"):
            publish_delivery(
                proposal, approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )

    def test_readback_provider_added_floor_fails_closed(self):
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {
                "steps": [
                    {"text": "Easy run", "duration": 1800,
                     "hr": {"units": "%lthr", "start": 70, "end": 86}}
                ]
            },
        }
        with self.assertRaisesRegex(DeliveryError, "is not the confirmed floor"):
            publish_delivery(
                proposal, approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )

    def test_readback_hr_step_carrying_a_pace_target_fails_closed(self):
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {
                "steps": [
                    {
                        "text": "Easy run", "duration": 1800,
                        "hr": {"units": "%lthr", "start": 50, "end": 86},
                        "pace": {"start": 300, "end": 320, "units": "secs/km"},
                    }
                ]
            },
        }
        with self.assertRaisesRegex(DeliveryError, "unsupported target"):
            publish_delivery(
                proposal, approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )

    def test_a_threshold_hr_that_moved_after_confirmation_blocks_the_publish(self):
        # The athlete confirmed 140 bpm. The same `86% LTHR` against a changed threshold
        # is a different ceiling, so the confirmation no longer describes the delivery.
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        install_readback_builder(transport, proposal)
        transport.threshold_hr = 171

        with self.assertRaisesRegex(DeliveryError, "changed from 163 to 171"):
            publish_delivery(
                proposal, approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )
        self.assertEqual([], transport.bulk_calls)

    def test_a_ceiling_on_a_distance_step_delivers_as_workout_text(self):
        # The old prose path could not carry a distance step or a repeat, because the
        # doc-JSON shape it used was only verified for time-based single steps. Workout
        # text has no such limit -- it renders a heart-rate target exactly as it renders
        # a pace one -- so the restriction goes with the path that needed it.
        plan = hr_ceiling_plan_fixture(ceiling_bpm=140)
        session = next(
            item for item in plan["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        session["plan"]["steps"] = [
            {
                "kind": "work", "name": "Easy run",
                "duration": {"kind": "distance", "meters": 5000},
                "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 140},
            },
        ]
        rerendered(session)

        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )

        self.assertEqual("- Easy run 5km 50-86% LTHR", proposal["workout"]["description"])

    def test_4x800_cannot_be_bound_to_the_current_5x1000_session(self):
        forged = copy.deepcopy(self.proposal)
        forged["workout"]["name"] = "4x800 pace reps"
        forged["workout"]["steps"] = four_by_800_steps()
        forged["workout"]["description"] = "forged 4x800"
        material = {key: value for key, value in forged.items() if key != "proposal_hash"}
        forged["proposal_hash"] = canonical_hash(material)
        approval = approve_delivery_proposal(
            forged, approved_by="fixture-athlete", approved_at=self.now
        )
        with self.assertRaisesRegex(DeliveryError, "not the selected current PlanState workout"):
            publish_delivery(
                forged,
                approval,
                load_current_plan=lambda: self.plan,
                transport=FakeTransport(),
                now=self.now,
            )

    def test_4x800_cannot_be_reidentified_as_the_12km_easy_session(self):
        long_proposal = prepare_delivery_proposal(
            self.plan, "run-long-01", now=self.now
        )
        forged = copy.deepcopy(long_proposal)
        forged["workout"]["steps"] = four_by_800_steps()
        forged["workout"]["description"] = "forged 4x800"
        material = {key: value for key, value in forged.items() if key != "proposal_hash"}
        forged["proposal_hash"] = canonical_hash(material)
        approval = approve_delivery_proposal(
            forged, approved_by="fixture-athlete", approved_at=self.now
        )
        with self.assertRaisesRegex(DeliveryError, "not the selected current PlanState workout"):
            publish_delivery(
                forged,
                approval,
                load_current_plan=lambda: self.plan,
                transport=FakeTransport(),
                now=self.now,
            )

    def test_approval_and_current_plan_are_revalidated_at_write_boundary(self):
        changed_approval = copy.deepcopy(self.approval)
        changed_approval["proposal_hash"] = "wrong"
        with self.assertRaisesRegex(DeliveryError, "approval proposal_hash"):
            publish_delivery(
                self.proposal,
                changed_approval,
                load_current_plan=lambda: self.plan,
                transport=FakeTransport(),
                now=self.now,
            )

        changed_plan = copy.deepcopy(self.plan)
        changed_plan["version"] += 1
        with self.assertRaisesRegex(DeliveryError, "version changed"):
            publish_delivery(
                self.proposal,
                self.approval,
                load_current_plan=lambda: changed_plan,
                transport=FakeTransport(),
                now=self.now,
            )

        changed_session_plan = copy.deepcopy(self.plan)
        session = next(
            item for item in changed_session_plan["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        session["label"] = "tempo_run"  # changed without a version bump
        with self.assertRaisesRegex(DeliveryError, "session changed"):
            publish_delivery(
                self.proposal,
                self.approval,
                load_current_plan=lambda: changed_session_plan,
                transport=FakeTransport(),
                now=self.now,
            )

        changed_workout_plan = copy.deepcopy(self.plan)
        changed_workout = next(
            item for item in changed_workout_plan["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        changed_workout["plan"]["steps"][1]["repetitions"] = 4
        rerendered(changed_workout)
        with self.assertRaisesRegex(DeliveryError, "session changed"):
            publish_delivery(
                self.proposal,
                self.approval,
                load_current_plan=lambda: changed_workout_plan,
                transport=FakeTransport(),
                now=self.now,
            )

    def test_a_plan_predating_session_plans_does_not_open_at_all(self):
        """No compatibility layer, deliberately (archived issue #93).

        A session that carried its structure in `structured_workout` used to keep
        validating, and delivery refused it one step later. That "optional because
        history lacks it" reasoning is what kept the free-text path alive through five
        repairs, so a plan without `plan` is now refused where it is read, not where it
        is sent: the store will not take it, and the athlete regenerates once.
        """
        historical = copy.deepcopy(self.plan)
        for session in historical["week"]["sessions"]:
            session["structured_workout"] = session.pop("plan")
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary) / "state"
            with self.assertRaises(Exception) as raised:
                init_store(state_dir, historical)
            self.assertIn("initial PlanState is invalid", str(raised.exception))
            self.assertFalse(state_dir.exists())
        with self.assertRaisesRegex(DeliveryError, "current PlanState is invalid"):
            prepare_delivery_proposal(historical, "run-quality-01", now=self.now)

    def test_reused_session_id_in_a_later_week_creates_a_distinct_owned_event(self):
        old_event = {
            "id": 8123,
            "external_id": self.proposal["owned_external_id"],
            "category": "WORKOUT",
            "type": "Run",
            "name": self.proposal["workout"]["name"],
            "start_date_local": "2026-08-13T00:00:00",
            "description": self.proposal["workout"]["description"],
        }
        later_plan = copy.deepcopy(self.plan)
        later_plan["version"] = 2
        later_plan["week"]["start"] = "2026-08-17"
        later_plan["cycle"]["outlook"] = later_plan["cycle"]["outlook"][1:]
        for candidate in later_plan["week"]["sessions"]:
            candidate["scheduled_date"] = (
                dt.date.fromisoformat(candidate["scheduled_date"]) + dt.timedelta(days=7)
            ).isoformat()
        later_session = next(
            item for item in later_plan["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        later_proposal = prepare_delivery_proposal(
            later_plan, "run-quality-01", now=self.now
        )

        self.assertNotEqual(
            self.proposal["owned_external_id"], later_proposal["owned_external_id"]
        )
        transport = FakeTransport(events=[old_event])
        install_readback_builder(transport, later_proposal)
        later_approval = approve_delivery_proposal(
            later_proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        receipt = publish_delivery(
            later_proposal,
            later_approval,
            load_current_plan=lambda: later_plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("upserted", receipt["operation"])
        self.assertEqual(1, len(transport.bulk_calls))
        self.assertEqual("8123", str(transport.events[0]["id"]))
        self.assertEqual("2026-08-13", transport.events[0]["start_date_local"][:10])
        self.assertEqual(2, len(transport.events))

    def test_same_week_move_updates_the_owned_event_without_changing_provider_id(self):
        old_event = {
            "id": 8123,
            "external_id": self.proposal["owned_external_id"],
            "category": "WORKOUT",
            "type": "Run",
            "name": self.proposal["workout"]["name"],
            "start_date_local": "2026-08-13T00:00:00",
            "description": self.proposal["workout"]["description"],
            "workout_doc": {
                "steps": [provider_step(step) for step in self.proposal["workout"]["steps"]]
            },
        }
        moved_plan = copy.deepcopy(self.plan)
        moved_plan["version"] = 2
        moved_session = next(
            item for item in moved_plan["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        moved_session["scheduled_date"] = "2026-08-14"
        moved_session["match_status"] = "moved"
        moved_session["label"] = "tempo_run"
        moved_proposal = prepare_delivery_proposal(
            moved_plan, "run-quality-01", now=self.now
        )
        self.assertEqual(self.proposal["owned_external_id"], moved_proposal["owned_external_id"])

        transport = FakeTransport(events=[old_event])
        transport.readbacks["8123"] = copy.deepcopy(old_event)
        install_readback_builder(transport, moved_proposal)
        moved_approval = approve_delivery_proposal(
            moved_proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        receipt = publish_delivery(
            moved_proposal,
            moved_approval,
            load_current_plan=lambda: moved_plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("upserted", receipt["operation"])
        self.assertEqual("8123", receipt["observation"]["external_id"])
        self.assertEqual(1, len(transport.bulk_calls))
        self.assertEqual(1, len(transport.events))
        self.assertEqual("2026-08-14", transport.events[0]["start_date_local"][:10])
        self.assertEqual("節奏跑 5x1km 60分", transport.events[0]["name"])

    def test_verified_receipt_advances_the_same_append_only_current_state(self):
        transport = FakeTransport()
        install_readback_builder(transport, self.proposal)
        receipt = publish_delivery(
            self.proposal,
            self.approval,
            load_current_plan=lambda: self.plan,
            transport=transport,
            now=self.now,
        )
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary) / "state"
            init_store(state_dir, self.plan)
            result = apply_delivery_observations(
                state_dir,
                observations=[receipt["observation"]],
            )
            self.assertEqual("passed", result["status"])
            current = status_store(state_dir)["current_plan"]
            session = next(
                item for item in current["week"]["sessions"]
                if item["session_id"] == "run-quality-01"
            )
            self.assertEqual("intervals_accepted", session["execution"]["delivery_state"])
            self.assertEqual("9001", session["execution"]["external_id"])


class StrengthTitleSuffixTests(unittest.TestCase):
    """The primary-lift-and-load rendering in isolation, one plan shape per case.

    `DeliveryFlowTests` already covers this wired into a real delivery end to end; these
    cases are the movement shapes `_validate_strength_movement` allows (see
    `validation.STRENGTH_LOAD_BASES` and its bodyweight/pending_confirmation/
    measured_baseline coherence rule), checked directly against the pure renderer so each
    is one assertion rather than a full plan built to reach it.
    """

    @staticmethod
    def _movement(**fields: Any) -> dict[str, Any]:
        movement = {
            "exercise": "bench-press",
            "display_name": "臥推",
            "sets": 5,
            "reps": 5,
            "load_kg": None,
            "assist_kg": None,
            "load_basis": "pending_confirmation",
        }
        movement.update(fields)
        return movement

    def test_load_kg_renders_kg_not_the_chinese_unit_prescription_uses(self):
        plan = {
            "kind": "movement_list",
            "movements": [self._movement(load_kg=65, load_basis="measured_baseline")],
        }
        self.assertEqual("臥推5x5 65kg", strength_title_suffix(plan))

    def test_load_kg_keeps_a_fraction_and_drops_a_whole_numbers_point(self):
        plan = {
            "kind": "movement_list",
            "movements": [self._movement(load_kg=62.5, load_basis="measured_baseline")],
        }
        self.assertEqual("臥推5x5 62.5kg", strength_title_suffix(plan))

    def test_assist_kg_renders_the_assisted_load(self):
        plan = {
            "kind": "movement_list",
            "movements": [self._movement(assist_kg=24, load_basis="measured_baseline")],
        }
        self.assertEqual("臥推5x5 輔助24kg", strength_title_suffix(plan))

    def test_bodyweight_basis_adds_nothing_to_the_title(self):
        plan = {
            "kind": "movement_list",
            "movements": [self._movement(load_basis="bodyweight")],
        }
        self.assertEqual("臥推5x5", strength_title_suffix(plan))
        # The word stays in the description, which carries the full prescription.
        self.assertEqual("臥推 5x5 自重", render_prescription(plan))

    def test_pending_confirmation_basis_adds_nothing_to_the_title(self):
        plan = {
            "kind": "movement_list",
            "movements": [self._movement(load_basis="pending_confirmation")],
        }
        self.assertEqual("臥推5x5", strength_title_suffix(plan))
        self.assertEqual("臥推 5x5 待確認", render_prescription(plan))

    def test_a_set_taken_to_failure_puts_no_scheme_in_the_title(self):
        plan = {
            "kind": "movement_list",
            "movements": [
                self._movement(reps=None, load_kg=40, load_basis="measured_baseline")
            ],
        }
        self.assertEqual("臥推 40kg", strength_title_suffix(plan))
        self.assertEqual("臥推 5組力竭 40公斤", render_prescription(plan))

    def test_the_first_movement_is_the_primary_lift(self):
        plan = {
            "kind": "movement_list",
            "movements": [
                self._movement(
                    display_name="臥推", load_kg=65, load_basis="measured_baseline"
                ),
                self._movement(
                    display_name="肩推", sets=3, reps=10, load_kg=30,
                    load_basis="measured_baseline",
                ),
            ],
        }
        self.assertEqual("臥推5x5 65kg", strength_title_suffix(plan))

    def test_an_unstructured_plan_has_no_suffix(self):
        self.assertIsNone(strength_title_suffix({"kind": "unstructured"}))

    def test_a_time_axis_plan_has_no_suffix(self):
        # A running plan reaching this function would be a caller bug, not a strength
        # session -- checked because `None` leaves the title its first word alone, and a
        # wrong branch here would silently mistitle a run.
        plan = {"kind": "time_axis", "name": "輕鬆跑 30分", "steps": []}
        self.assertIsNone(strength_title_suffix(plan))

    def test_the_title_is_written_in_the_language_the_session_was_written_in(self):
        """The title and the description ride on one calendar entry, so they are one
        language -- read off the session's own sentence rather than passed in beside it.
        """
        plan = {
            "kind": "movement_list",
            "movements": [self._movement(reps=None, load_basis="bodyweight")],
        }
        session = {
            "session_id": "strength-upper-01",
            "sport": "strength",
            "scheduled_date": "2026-08-14",
            "purpose": "Upper body",
            "plan": plan,
            "prescription": render_prescription(plan, "en"),
        }

        entry = _calendar_entry_from_session(session)

        # The sport's word in the sentence's language; the failure set and the
        # bodyweight word stay in the description, and purpose is in neither.
        self.assertEqual("Strength 臥推", entry["name"])
        self.assertEqual(entry["description"], session["prescription"])

    def test_a_chinese_session_with_no_label_starts_with_the_sports_word(self):
        plan = {
            "kind": "movement_list",
            "movements": [self._movement(load_kg=65, load_basis="measured_baseline")],
        }
        session = {
            "session_id": "strength-upper-01",
            "sport": "strength",
            "scheduled_date": "2026-08-14",
            "purpose": "上肢",
            "plan": plan,
            "prescription": render_prescription(plan),
        }

        self.assertEqual(
            "重訓 臥推5x5 65kg", _calendar_entry_from_session(session)["name"]
        )


def _lift(
    name: str,
    *,
    sets: int = 5,
    reps: int | None = 5,
    load_kg: float | None = None,
    assist_kg: float | None = None,
    basis: str = "pending_confirmation",
) -> dict[str, Any]:
    return {
        "exercise": "x", "display_name": name, "sets": sets, "reps": reps,
        "load_kg": load_kg, "assist_kg": assist_kg, "load_basis": basis,
    }


def _strength_day(label: str | None, plan: dict[str, Any], purpose: str = "x") -> dict[str, Any]:
    session = {"sport": "strength", "purpose": purpose, "plan": plan}
    if label is not None:
        session["label"] = label
    return session


def _lifts(*movements: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "movement_list", "movements": list(movements)}


def _step(*, seconds: int | None = None, meters: int | None = None) -> dict[str, Any]:
    duration = (
        {"kind": "time", "seconds": seconds}
        if seconds is not None
        else {"kind": "distance", "meters": meters}
    )
    return {"kind": "work", "name": "Run", "duration": duration, "target": {"kind": "open"}}


def _repeat(count: int, *children: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "repeat", "repetitions": count, "steps": list(children)}


def _run(label: str | None, minutes: int | None, *steps: dict[str, Any], name: str | None = None):
    plan: dict[str, Any] = {"kind": "time_axis", "steps": list(steps) or [_step(seconds=600)]}
    if name is not None:
        plan["name"] = name
    session: dict[str, Any] = {"sport": "running", "planned_minutes": minutes, "plan": plan}
    if label is not None:
        session["label"] = label
    return session


def _cross_training(sport: str, minutes: int | None) -> dict[str, Any]:
    return {"sport": sport, "purpose": "x", "planned_minutes": minutes,
            "plan": {"kind": "unstructured"}}


class ComposedSessionTitleTests(unittest.TestCase):
    """Issue #540: every delivered title is the label's word plus numbers the plan holds.

    One space between tokens and no colon, in the athlete's language; the words a lift's
    load stands in for (bodyweight, pending) and a set with no rep count stay in the
    description.
    """

    def assertTitles(self, session_by_language: dict[str, dict[str, Any]], expected: dict[str, str]):
        for language, session in session_by_language.items():
            with self.subTest(language=language):
                self.assertEqual(expected[language], session_title(session, language))

    def test_every_row_the_owner_decided_reads_as_written(self):
        rows = (
            (
                {"zh-Hant": _strength_day("chest", _lifts(_lift("臥推", load_kg=60, basis="measured_baseline"))),
                 "en": _strength_day("chest", _lifts(_lift("Bench press", load_kg=60, basis="measured_baseline")))},
                {"zh-Hant": "胸 臥推5x5 60kg", "en": "Chest Bench press 5x5 60kg"},
            ),
            (
                {"zh-Hant": _strength_day("shoulders_arms", _lifts(_lift("啞鈴肩推", sets=3, reps=10))),
                 "en": _strength_day("shoulders_arms", _lifts(_lift("Dumbbell press", sets=3, reps=10)))},
                {"zh-Hant": "肩臂 啞鈴肩推3x10", "en": "Shoulders and arms Dumbbell press 3x10"},
            ),
            (
                {"zh-Hant": _strength_day("core", _lifts(_lift("棒式", sets=3, reps=None, basis="bodyweight"))),
                 "en": _strength_day("core", _lifts(_lift("Plank", sets=3, reps=None, basis="bodyweight")))},
                {"zh-Hant": "核心 棒式", "en": "Core Plank"},
            ),
            (
                # No movement list: the coach's own sentence is the title, untranslated.
                {language: _strength_day(
                    "back", {"kind": "unstructured"}, purpose="背日：反向划船與蹲姿單槓"
                ) for language in ("zh-Hant", "en")},
                {"zh-Hant": "背日：反向划船與蹲姿單槓", "en": "背日：反向划船與蹲姿單槓"},
            ),
            (
                {"zh-Hant": _run("easy_run", 35), "en": _run("easy_run", 35)},
                {"zh-Hant": "輕鬆跑 35分", "en": "Easy run 35 min"},
            ),
            (
                {"zh-Hant": _run("long_run", 70), "en": _run("long_run", 70)},
                {"zh-Hant": "長跑 70分", "en": "Long run 70 min"},
            ),
            (
                {
                    language: _run(
                        "interval_run", 40, _step(seconds=600),
                        _repeat(4, _step(seconds=120), _step(seconds=60)), _step(seconds=600),
                    )
                    for language in ("zh-Hant", "en")
                },
                {"zh-Hant": "間歇跑 4x2分 40分", "en": "Intervals 4x2min 40 min"},
            ),
        )
        for sessions, expected in rows:
            self.assertTitles(sessions, expected)

    def test_an_assisted_load_is_a_number_and_bodyweight_is_not(self):
        self.assertTitles(
            {"zh-Hant": _strength_day("back", _lifts(_lift("引體向上", sets=3, reps=8, assist_kg=15, basis="measured_baseline"))),
             "en": _strength_day("back", _lifts(_lift("Pull-up", sets=3, reps=8, assist_kg=15, basis="measured_baseline")))},
            {"zh-Hant": "背 引體向上3x8 輔助15kg", "en": "Back Pull-up 3x8 assist 15kg"},
        )
        self.assertTitles(
            {"zh-Hant": _strength_day("upper_body", _lifts(_lift("伏地挺身", sets=3, reps=12, basis="bodyweight"))),
             "en": _strength_day("upper_body", _lifts(_lift("Push-up", sets=3, reps=12, basis="bodyweight")))},
            {"zh-Hant": "上肢 伏地挺身3x12", "en": "Upper body Push-up 3x12"},
        )

    def test_a_failure_set_with_a_load_keeps_the_load(self):
        self.assertTitles(
            {language: _strength_day("legs", _lifts(_lift("Squat", sets=3, reps=None, load_kg=40, basis="measured_baseline")))
             for language in ("zh-Hant", "en")},
            {"zh-Hant": "腿 Squat 40kg", "en": "Legs Squat 40kg"},
        )

    def test_the_first_movement_is_the_one_in_the_title(self):
        session = _strength_day("full_body", _lifts(
            _lift("深蹲", sets=4, reps=6, load_kg=70, basis="measured_baseline"),
            _lift("臥推", load_kg=60, basis="measured_baseline"),
        ))
        self.assertEqual("全身 深蹲4x6 70kg", session_title(session, "zh-Hant"))

    def test_a_rep_is_one_number_and_one_unit(self):
        for duration, zh, en in (
            ({"seconds": 120}, "2分", "2min"),
            ({"seconds": 90}, "90秒", "90s"),
            ({"seconds": 45}, "45秒", "45s"),
            ({"meters": 800}, "800m", "800m"),
            ({"meters": 1000}, "1km", "1km"),
            ({"meters": 1500}, "1500m", "1500m"),
        ):
            with self.subTest(duration=duration):
                session = _run("interval_run", 45, _repeat(6, _step(**duration)))
                self.assertEqual(f"間歇跑 6x{zh} 45分", session_title(session, "zh-Hant"))
                self.assertEqual(f"Intervals 6x{en} 45 min", session_title(session, "en"))

    def test_only_the_first_top_level_repeat_is_in_the_title(self):
        session = _run(
            "hill_run", 50, _step(seconds=900),
            _repeat(8, _step(seconds=60), _step(seconds=90)),
            _repeat(3, _step(meters=400)),
        )
        self.assertEqual("爬坡跑 8x1分 50分", session_title(session, "zh-Hant"))
        self.assertEqual("Hills 8x1min 50 min", session_title(session, "en"))

    def test_four_bouts_with_only_three_recoveries_count_as_four(self):
        jog = dict(_step(seconds=120), name="Jog")
        for target in (
            {"kind": "open"},
            {"kind": "pace", "unit": "sec_per_km",
             "low_seconds_per_km": 295, "high_seconds_per_km": 305},
        ):
            fast = dict(_step(seconds=180), name="Controlled effort", target=target)
            for main_set in (
                [_repeat(3, fast, jog), fast],
                [fast, _repeat(3, jog, fast)],
            ):
                with self.subTest(target=target, main_set=main_set):
                    session = _run("interval_run", 38, _step(seconds=600),
                                   *main_set, _step(seconds=600))
                    self.assertEqual("間歇跑 4x3分 38分", session_title(session, "zh-Hant"))
                    self.assertEqual("Intervals 4x3min 38 min", session_title(session, "en"))

    def test_an_adjacent_bout_with_another_target_stays_separate(self):
        fast = _step(seconds=180)
        jog = _step(seconds=120)
        other = dict(fast, target={"kind": "hr_ceiling", "ceiling_bpm": 140})
        session = _run("interval_run", 22, _repeat(3, fast, jog), other)
        self.assertEqual("Intervals 3x3min 22 min", session_title(session, "en"))

    def test_an_explicit_bout_number_can_identify_the_standalone_bout(self):
        jog = dict(_step(seconds=120), name="Jog")
        for name, numbered, leading in (
            ("快跑（看體感）", "第4趟快跑（看體感）", False),
            ("快跑", "快跑（第 4 趟）", False),
            ("Fast", "Rep 1: Fast", True),
            ("Fast", "Fast (rep 4)", False),
        ):
            with self.subTest(numbered=numbered):
                bout = dict(_step(seconds=180), name=name)
                standalone = dict(bout, name=numbered)
                main = ([standalone, _repeat(3, jog, bout)] if leading
                        else [_repeat(3, bout, jog), standalone])
                session = _run("interval_run", 38, _step(seconds=600), *main, _step(seconds=600))
                self.assertEqual("Intervals 4x3min 38 min", session_title(session, "en"))

    def test_same_duration_and_target_do_not_merge_a_different_or_misnumbered_bout(self):
        fast = dict(_step(seconds=180), name="快跑")
        jog = _step(seconds=120)
        for name in ("第4趟慢跑", "第3趟快跑", "快跑後放鬆"):
            with self.subTest(name=name):
                session = _run("interval_run", 38, _repeat(3, fast, jog), dict(fast, name=name))
                self.assertEqual("Intervals 3x3min 38 min", session_title(session, "en"))

    def test_a_run_with_no_repeat_states_only_its_minutes(self):
        session = _run("tempo_run", 30, _step(seconds=600), _step(seconds=1200))
        self.assertEqual("節奏跑 30分", session_title(session, "zh-Hant"))
        self.assertEqual("Tempo run 30 min", session_title(session, "en"))

    def test_neither_a_plan_name_nor_a_purpose_is_ever_in_a_title(self):
        run = _run("recovery_run", 25, name="恢復慢跑 有氧 25分")
        self.assertEqual("恢復跑 25分", session_title(run, "zh-Hant"))
        lift = _strength_day("chest", _lifts(_lift("臥推")), purpose="胸日：臥推")
        self.assertEqual("胸 臥推5x5", session_title(lift, "zh-Hant"))

    def test_a_run_with_no_label_starts_with_the_sports_word(self):
        # Including one whose stored plan.name has gone stale since it was written.
        run = _run(None, 60, _repeat(4, _step(seconds=120)), name="輕鬆長跑 有氧 70分")
        self.assertEqual("跑步 4x2分 60分", session_title(run, "zh-Hant"))
        self.assertEqual("Run 4x2min 60 min", session_title(run, "en"))
        self.assertEqual("跑步 60分", session_title(_run(None, 60), "zh-Hant"))
        self.assertEqual("Run 60 min", session_title(_run(None, 60), "en"))

    def test_a_strength_day_with_no_label_starts_with_the_sports_word(self):
        for plan, zh, en in (
            (_lifts(_lift("臥推", load_kg=60, basis="measured_baseline")),
             "重訓 臥推5x5 60kg", "Strength 臥推 5x5 60kg"),
            (_lifts(_lift("臥推")), "重訓 臥推5x5", "Strength 臥推 5x5"),
            (_lifts(_lift("臥推", reps=None, basis="bodyweight")), "重訓 臥推", "Strength 臥推"),
            ({"kind": "unstructured"}, "背日：反向划船與蹲姿單槓", "背日：反向划船與蹲姿單槓"),
        ):
            with self.subTest(plan=plan):
                session = _strength_day(None, plan, purpose="背日：反向划船與蹲姿單槓")
                self.assertEqual(zh, session_title(session, "zh-Hant"))
                self.assertEqual(en, session_title(session, "en"))

    def test_a_strength_day_with_no_movement_list_is_titled_by_its_purpose_despite_a_label(self):
        session = _strength_day("back", {"kind": "unstructured"}, purpose="  背日：反向划船與蹲姿單槓 ")
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.assertEqual("背日：反向划船與蹲姿單槓", session_title(session, language))
        # Only a blank sentence falls back: to the label's word, then to the sport's.
        blank = _strength_day("back", {"kind": "unstructured"}, purpose=" ")
        self.assertEqual("背", session_title(blank, "zh-Hant"))
        self.assertEqual("Back", session_title(blank, "en"))
        unlabelled = _strength_day(None, {"kind": "unstructured"}, purpose=" ")
        self.assertEqual("重訓", session_title(unlabelled, "zh-Hant"))
        self.assertEqual("Strength", session_title(unlabelled, "en"))
        # A movement list is composed as before, whatever the purpose says.
        listed = _strength_day("back", _lifts(_lift("划船")), purpose="背日：反向划船與蹲姿單槓")
        self.assertEqual("背 划船5x5", session_title(listed, "zh-Hant"))

    def test_every_other_sport_is_its_word_then_its_first_repeat_then_its_minutes(self):
        # Issue #541's table. The sport carries no label, so its own word is the first one,
        # and a time_axis plan contributes its first repeat exactly as a run's does.
        swim = {"sport": "swimming", "planned_minutes": 45, "plan": {
            "kind": "time_axis", "name": "游泳技術課",
            "steps": [_step(seconds=600), _repeat(4, _step(meters=200), _step(seconds=30))],
        }}
        rows = (
            (_cross_training("cycling", 60), "騎車 60分", "Ride 60 min"),
            (swim, "游泳 4x200m 45分", "Swim 4x200m 45 min"),
            (_cross_training("hiking", 120), "健行 120分", "Hike 120 min"),
            (_cross_training("rowing", 30), "划船 30分", "Row 30 min"),
            (_cross_training("mobility", 20), "伸展 20分", "Mobility 20 min"),
            (_cross_training("recovery", 30), "恢復 30分", "Recovery 30 min"),
            (_cross_training("mobility", None), "伸展", "Mobility"),
        )
        for session, zh, en in rows:
            with self.subTest(sport=session["sport"]):
                self.assertEqual(zh, session_title(session, "zh-Hant"))
                self.assertEqual(en, session_title(session, "en"))

    def test_rest_is_the_one_sport_with_no_title(self):
        self.assertIsNone(session_title(_cross_training("rest", 0)))
        self.assertEqual(
            {"rest"},
            set(VALIDATION_SPORTS) - set(DELIVERED_SPORTS),
            "every sport but rest delivers",
        )


class SessionLabelVocabularyTests(unittest.TestCase):
    def test_both_languages_carry_the_same_words(self):
        self.assertEqual(set(LANGUAGES), set(_WORDS))
        reference = set(_WORDS[LANGUAGES[0]])
        for language in LANGUAGES:
            with self.subTest(language=language):
                self.assertEqual(reference, set(_WORDS[language]))

    def test_every_label_has_its_own_word_in_every_language(self):
        keys = [key for labels in SESSION_LABELS.values() for key in labels]
        self.assertEqual(len(keys), len(set(keys)), "a key belongs to one sport")
        for language in LANGUAGES:
            with self.subTest(language=language):
                words = [_WORDS[language][key] for key in keys]
                self.assertTrue(all(word.strip() for word in words))
                self.assertEqual(len(words), len(set(words)), "two labels share a word")

    def test_the_contract_and_the_tool_schema_list_exactly_these_keys(self):
        from garmin_coach_loop.mcp_transport import TOOLS_BY_NAME

        keys = [key for labels in SESSION_LABELS.values() for key in labels]
        contract = json.loads(
            (Path(__file__).resolve().parents[1] / "contracts" / "plan-state.schema.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(keys, contract["$defs"]["session"]["properties"]["label"]["enum"])
        tool = TOOLS_BY_NAME["prepareCoachDecision"]
        schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema")
        session = schema["properties"]["change_request"]["properties"]["sessions"]["items"]
        self.assertEqual(keys, session["properties"]["label"]["enum"])
        # The running plan the tool describes no longer asks for the name that titled it.
        time_axis = next(
            branch for branch in session["properties"]["plan"]["oneOf"]
            if branch["properties"]["kind"]["enum"] == ["time_axis"]
        )
        self.assertNotIn("name", time_axis["properties"])
        self.assertNotIn("name", time_axis["required"])


class LabelledSessionDeliveryTests(unittest.TestCase):
    """The name Intervals stores is the composed title, and read-back holds it."""

    def setUp(self):
        self.now = dt.datetime(2026, 8, 12, 10, 0, tzinfo=dt.timezone.utc)

    def _publish(self, plan: dict[str, Any], session_id: str, readback=None):
        proposal = prepare_delivery_proposal(plan, session_id, now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        if readback is None:
            install_readback_builder(transport, proposal)
        else:
            transport._readback = readback  # type: ignore[method-assign]
        receipt = publish_delivery(
            proposal, approval, load_current_plan=lambda: plan, transport=transport, now=self.now,
        )
        return receipt, transport.bulk_calls[0]

    def test_a_labelled_run_is_delivered_under_its_composed_title(self):
        plan = plan_fixture()
        session = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == "run-quality-01"
        )
        session["label"] = "interval_run"
        self.assertEqual("passed", validate_plan_state(plan)["status"])

        receipt, written = self._publish(plan, "run-quality-01")

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        # Not the plan.name the session still carries: the label decides the title.
        self.assertEqual("5x1000m threshold", session["plan"]["name"])
        self.assertEqual("間歇跑 5x1km 60分", written["name"])

    def test_a_labelled_run_in_english_is_titled_in_english(self):
        plan = plan_fixture()
        session = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == "run-quality-01"
        )
        session["label"] = "interval_run"
        session["prescription"] = render_prescription(session["plan"], "en")

        self.assertEqual("Intervals 5x1km 60 min", _workout_from_session(session)["name"])

    def test_a_run_with_no_label_is_delivered_under_its_sports_word(self):
        plan = plan_fixture()

        receipt, written = self._publish(plan, "run-quality-01")

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        # Never the plan.name ("5x1000m threshold") the stored session still carries.
        self.assertEqual("跑步 5x1km 60分", written["name"])

    def test_a_labelled_strength_day_is_delivered_under_its_composed_title(self):
        plan = plan_fixture()
        session = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == "strength-upper-01"
        )
        session["label"] = "upper_body"
        session["execution"]["publish_supported"] = True

        receipt, written = self._publish(
            plan,
            "strength-upper-01",
            readback=lambda event_id, event: {
                "id": int(event_id), **event,
                "workout_doc": {"steps": [], "description": event["description"]},
            },
        )

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        self.assertEqual("上肢 臥推5x5", written["name"])
        # The pending load and the bodyweight word are still on the calendar, in the
        # description under the title; a movement list's description carries no purpose.
        self.assertEqual("臥推 5x5 待確認\n伏地挺身 3x12 自重", written["description"])

    def test_an_unstructured_strength_day_is_titled_by_its_purpose_even_with_a_label(self):
        # With no movement list, purpose is the only place the movements are written
        # down, so it is the whole title; the description is the prescription and note.
        session = {
            "session_id": "strength-back-01",
            "sport": "strength",
            "scheduled_date": "2026-08-14",
            "purpose": "背日：反向划船與蹲姿單槓",
            "plan": {"kind": "unstructured"},
            "prescription": render_prescription({"kind": "unstructured"}),
            "coach_note": "最後一組留兩下",
        }
        for label in ("back", None):
            with self.subTest(label=label):
                if label is not None:
                    session["label"] = label
                else:
                    session.pop("label", None)
                entry = _calendar_entry_from_session(session)
                self.assertEqual("背日：反向划船與蹲姿單槓", entry["name"])
                self.assertEqual("不設定量化目標\n\n最後一組留兩下", entry["description"])


class PublishSupportMatchesWhatDeliveryCanBuildTests(unittest.TestCase):
    """The writers' flag and this boundary have to answer the same question.

    They are two expressions of one rule -- what delivery could send -- and they have
    already drifted apart twice. Both times the flag narrowed to running while
    `_workout_from_session` kept building strength calendar entries, and both times the
    result was a session the product refused to deliver at all rather than a session it
    delivered wrongly, which is why no other test noticed. Reading the flag off the plan
    is what the delivery boundary does, so a flag that is wrong is not a flag anybody can
    override.
    """

    CASES = (
        ("running planned along a time axis", {
            "sport": "running", "purpose": "輕鬆跑",
            "plan": {"kind": "time_axis", "name": "輕鬆跑 30分", "steps": [
                {"kind": "work", "name": "輕鬆跑",
                 "duration": {"kind": "time", "seconds": 1800},
                 "target": {"kind": "open"}},
            ]},
        }),
        ("running with no time axis to send", {
            "sport": "running", "purpose": "輕鬆跑", "plan": {"kind": "unstructured"},
        }),
        ("strength with a purpose to title the entry", {
            "sport": "strength", "purpose": "胸日",
            "plan": {"kind": "movement_list", "movements": []},
        }),
        ("strength with no purpose to title the entry", {
            "sport": "strength", "purpose": "   ",
            "plan": {"kind": "movement_list", "movements": []},
        }),
        ("a rest day", {"sport": "rest", "purpose": "休息", "plan": {"kind": "unstructured"}}),
        ("mobility", {"sport": "mobility", "purpose": "活動度", "plan": {"kind": "unstructured"}}),
        ("recovery", {"sport": "recovery", "purpose": "放鬆", "plan": {"kind": "unstructured"}}),
        # A cross-training session with an executable time axis still publishes as a
        # titled entry rather than as a workout, and the builder has to agree by building
        # that entry rather than by quietly labelling the payload a run -- which is
        # exactly how these two once drifted for strength.
        ("cycling planned along a time axis", {
            "sport": "cycling", "purpose": "有氧替代",
            "plan": {"kind": "time_axis", "name": "輕鬆騎 60分", "steps": [
                {"kind": "work", "name": "輕鬆騎",
                 "duration": {"kind": "time", "seconds": 3600},
                 "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 145}},
            ]},
        }),
    )

    def test_the_flag_is_true_exactly_when_a_payload_can_be_built(self):
        for label, session in self.CASES:
            with self.subTest(label):
                session = {**session, "scheduled_date": "2026-08-20", "prescription": "x"}
                try:
                    _workout_from_session(session)
                except DeliveryError:
                    buildable = False
                else:
                    buildable = True
                self.assertEqual(buildable, _publish_supported(session), label)


class EverySportButRestDeliversAsAnEntryTests(unittest.TestCase):
    """Issue #541: every planned sport except rest reaches the calendar as strength does.

    A titled entry whose description is the prescription and the coach's note, with no
    executable structure, under an event type the provider's own activities read back as
    the same sport. Rest is never sent, because an empty day is the rest day.
    """

    RIDE = {
        "kind": "time_axis",
        "steps": [
            {"kind": "work", "name": "暖身", "duration": {"kind": "time", "seconds": 600},
             "target": {"kind": "open"}},
            {"kind": "repeat", "repetitions": 4, "steps": [
                {"kind": "work", "name": "爬坡", "duration": {"kind": "time", "seconds": 300},
                 "target": {"kind": "open"}},
                {"kind": "work", "name": "輕鬆騎", "duration": {"kind": "time", "seconds": 120},
                 "target": {"kind": "open"}},
            ]},
            {"kind": "work", "name": "有氧", "duration": {"kind": "time", "seconds": 900},
             "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 150}},
        ],
    }

    def setUp(self):
        self.now = dt.datetime(2026, 8, 12, 10, 0, tzinfo=dt.timezone.utc)

    def _plan_with(self, sport: str, session_plan: dict[str, Any], **fields: Any):
        plan = plan_fixture()
        session = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == "run-quality-01"
        )
        session["sport"] = sport
        session["plan"] = copy.deepcopy(session_plan)
        session.update(fields)
        rerendered(session)
        session["execution"]["publish_supported"] = _publish_supported(session)
        self.assertEqual("passed", validate_plan_state(plan)["status"])
        return plan, session

    def _publish(self, plan: dict[str, Any], readback_steps: list[Any] | None = None):
        proposal = prepare_delivery_proposal(plan, "run-quality-01", now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        # Intervals echoes a workout_doc container with no steps for a calendar entry.
        transport._readback = lambda event_id, event: {
            "id": int(event_id),
            **event,
            "workout_doc": {"steps": readback_steps or [], "description": event["description"]},
        }
        receipt = publish_delivery(
            proposal, approval, load_current_plan=lambda: plan, transport=transport, now=self.now,
        )
        return proposal, receipt, transport

    def test_a_ride_along_a_time_axis_reaches_the_calendar_as_a_titled_entry(self):
        plan, session = self._plan_with(
            "cycling", self.RIDE, planned_minutes=45, coach_note="坡上別站起來"
        )

        proposal, receipt, transport = self._publish(plan)

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        written = transport.bulk_calls[0]
        self.assertEqual("Ride", written["type"])
        self.assertEqual("騎車 4x5分 45分", written["name"])
        # The prescription and the note, as prose: no line is a step Intervals would parse,
        # and the ceiling is a sentence the athlete reads rather than a target sent.
        self.assertEqual(f"{session['prescription']}\n\n坡上別站起來", written["description"])
        self.assertIn("心率上限 150 bpm", written["description"])
        self.assertFalse(
            [line for line in written["description"].splitlines() if line.lstrip().startswith("-")]
        )
        self.assertNotIn("steps", proposal["workout"])
        self.assertNotIn("workout_doc", written)
        # A ceiling on a ride is not resolved against the Run threshold: nothing is sent
        # for it to resolve, and the Run threshold is not the ride's.
        self.assertIsNone(proposal["preview"]["hr_ceiling_resolution"])
        self.assertEqual(0, transport.threshold_hr_reads)

    def test_every_sport_but_rest_is_written_under_its_own_event_type(self):
        for sport, provider_type, title in (
            ("swimming", "Swim", "游泳 30分"),
            ("hiking", "Hike", "健行 30分"),
            ("rowing", "Rowing", "划船 30分"),
            ("mobility", "Yoga", "伸展 30分"),
            ("recovery", "Workout", "恢復 30分"),
        ):
            with self.subTest(sport=sport):
                plan, _ = self._plan_with(sport, {"kind": "unstructured"}, planned_minutes=30)
                _, receipt, transport = self._publish(plan)
                self.assertEqual("intervals_accepted", receipt["delivery_state"])
                self.assertEqual(provider_type, transport.bulk_calls[0]["type"])
                self.assertEqual(title, transport.bulk_calls[0]["name"])
                self.assertEqual("不設定量化目標", transport.bulk_calls[0]["description"])

    def test_each_event_type_reads_back_as_the_sport_it_was_planned_as(self):
        # So the activity the watch records reconciles with the planned session. Recovery's
        # generic `Workout` is the deliberate exception: it is too broad to read as recovery.
        from garmin_coach_loop.delivery import _PROVIDER_TYPES
        from garmin_coach_loop.source_intervals import _map_activity_sport

        self.assertEqual(set(DELIVERED_SPORTS), set(_PROVIDER_TYPES))
        for sport, provider_type in _PROVIDER_TYPES.items():
            with self.subTest(sport=sport):
                expected = None if sport == "recovery" else sport
                self.assertEqual(expected, _map_activity_sport(provider_type))

    def test_an_entry_whose_read_back_carries_steps_fails_closed(self):
        plan, _ = self._plan_with("cycling", self.RIDE, planned_minutes=45)
        with self.assertRaisesRegex(DeliveryError, "cycling entry unexpectedly carries workout steps"):
            self._publish(plan, readback_steps=[{"duration": 600}])

    def test_a_session_stored_as_unsupported_before_its_sport_delivered_is_refused_as_that(self):
        # A plan stored under an earlier rule records a ride as unsupported although the
        # ride has a title to send. The state store refuses to record a delivery from such
        # a record, after the provider write, so the refusal is here, before any write --
        # and it names the stale record rather than claiming the session cannot publish.
        plan, session = self._plan_with("cycling", {"kind": "unstructured"}, planned_minutes=45)
        session["execution"]["publish_supported"] = False

        with self.assertRaises(DeliveryError) as caught:
            prepare_delivery_proposal(plan, "run-quality-01", now=self.now)

        message = str(caught.exception)
        self.assertIn("stored it before its sport could be", message)
        self.assertNotIn("does not support structured publishing", message)

    def test_a_session_with_nothing_to_send_keeps_its_unsupported_refusal(self):
        # False-positive control: a run that carries no time axis has no workout to build,
        # so its flag is false by the rule and not by age.
        plan, session = self._plan_with("running", {"kind": "unstructured"}, planned_minutes=45)
        self.assertFalse(session["execution"]["publish_supported"])

        with self.assertRaises(DeliveryError) as caught:
            prepare_delivery_proposal(plan, "run-quality-01", now=self.now)

        self.assertIn("does not support structured publishing", str(caught.exception))
        self.assertNotIn("stored it before", str(caught.exception))

    def test_a_rest_day_is_refused_by_name_and_never_written(self):
        plan, session = self._plan_with("rest", {"kind": "unstructured"}, planned_minutes=0)
        self.assertFalse(session["execution"]["publish_supported"])

        with self.assertRaises(DeliveryError) as caught:
            prepare_delivery_proposal(plan, "run-quality-01", now=self.now)

        self.assertIn("rest session is never delivered", str(caught.exception))
        with self.assertRaises(DeliveryError):
            _workout_from_session(session)


class ProjectionWithdrawsWhateverChangesThePayloadTests(unittest.TestCase):
    """A receipt may survive a change only while the payload it was written from does.

    `delivery_session_content` decides that, and it is read from three places that never
    see the payload: the writers' stale-delivery reset, validation's refusal to carry a
    receipt across a content change, and the store's compare-and-commit hash. A field the
    payload is built from and the projection does not list is a delivered entry that goes
    stale in silence -- Intervals keeps what it was sent, the plan keeps calling it
    delivered, and `not_published` is the only state redelivery accepts, so the wrong entry
    is the one the athlete keeps.

    `purpose` was that field until #105, found by reading rather than by any test: the two
    are enumerated separately, so a payload gaining an input is a green build. This asserts
    the relation instead. It says nothing about which sport reads which field -- only that
    a change the provider would see is a change the projection reports -- so the third
    execution model is covered by the case it adds here, not by a rule remembered later.
    """

    @staticmethod
    def _session(**fields: Any) -> dict[str, Any]:
        session = {
            "session_id": "session-01",
            "scheduled_date": "2026-08-20",
            "adaptation": "aerobic_base",
            "planned_minutes": 45,
            "hard": False,
            "execution": {
                "publish_supported": True,
                "external_id": None,
                "delivery_state": "not_published",
            },
            **fields,
        }
        # Rendered rather than written, exactly as the writers leave it: a prescription
        # free to differ from its plan would be a second thing to project.
        session["prescription"] = render_prescription(session["plan"])
        return session

    RUN = {
        "sport": "running",
        "purpose": "輕鬆跑",
        "plan": {
            "kind": "time_axis",
            "name": "輕鬆跑 30分",
            "steps": [
                {
                    "kind": "work",
                    "name": "輕鬆跑",
                    "duration": {"kind": "time", "seconds": 1800},
                    "target": {"kind": "open"},
                }
            ],
        },
    }
    STRENGTH = {
        "sport": "strength",
        "purpose": "背日",
        "plan": {
            "kind": "movement_list",
            "movements": [
                {
                    "name": "引體向上",
                    "sets": 3,
                    "reps": "8",
                    "load": {"kind": "assisted_kg", "kg": 15},
                }
            ],
        },
    }

    UNSTRUCTURED_STRENGTH = {
        "sport": "strength",
        "purpose": "背日：反向划船與蹲姿單槓",
        "plan": {"kind": "unstructured"},
    }

    CHANGES = (
        ("a run moved to another day", RUN, {"scheduled_date": "2026-08-21"}),
        (
            "a run given different work",
            RUN,
            {"plan": {**RUN["plan"], "steps": [
                {**RUN["plan"]["steps"][0], "duration": {"kind": "time", "seconds": 2400}}
            ]}},
        ),
        ("a run given a label", RUN, {"label": "tempo_run"}),
        ("a strength day given a label", STRENGTH, {"label": "back"}),
        (
            "an unstructured strength day's purpose reworded",
            UNSTRUCTURED_STRENGTH,
            {"purpose": "背日：引體向上"},
        ),
        ("a strength day moved", STRENGTH, {"scheduled_date": "2026-08-21"}),
        (
            "a strength day given different movements",
            STRENGTH,
            {"plan": {**STRENGTH["plan"], "movements": [{"name": "臥推", "sets": 5, "reps": "5"}]}},
        ),
        # Issue #56: the note is delivered content, so the same relation has to hold for
        # it -- on both execution models, and in both directions.
        ("a run given a note", RUN, {"coach_note": "這週故意排短，不要自己加量"}),
        ("a strength day given a note", STRENGTH, {"coach_note": "肩膀不穩就停"}),
    )

    NOTE_CHANGES = (
        ("a run's note reworded", RUN, "前面寧可慢", "最後撐住就好"),
        ("a strength day's note reworded", STRENGTH, "肩膀不穩就停", "手腕不舒服就換握"),
    )

    def test_every_change_the_provider_would_see_withdraws_the_delivery(self):
        for label, base, change in self.CHANGES:
            with self.subTest(label):
                before = self._session(**base)
                after = self._session(**{**base, **change})
                self.assertNotEqual(
                    _workout_from_session(before),
                    _workout_from_session(after),
                    f"{label}: the payload has to differ for this case to mean anything",
                )
                self.assertNotEqual(
                    delivery_session_content(before), delivery_session_content(after), label
                )

    def test_a_purpose_the_provider_never_sees_keeps_the_delivery(self):
        """The relation in the other direction: purpose reaches neither a run's payload
        nor a movement list's, so rewording it there moves neither the payload nor the
        projection, and nothing already on the calendar is resent."""
        for label, base in (
            ("a run", self.RUN),
            ("a labelled run", {**self.RUN, "label": "easy_run"}),
            ("a strength day with movements", self.STRENGTH),
        ):
            with self.subTest(label):
                before = self._session(**base)
                after = self._session(**{**base, "purpose": "換個說法"})
                self.assertEqual(_workout_from_session(before), _workout_from_session(after))
                self.assertEqual(
                    delivery_session_content(before), delivery_session_content(after), label
                )

    def test_rewording_or_clearing_a_note_withdraws_the_delivery_too(self):
        """The two moves a note makes after it exists, on both execution models."""
        for label, base, first, second in self.NOTE_CHANGES:
            with self.subTest(label):
                noted = self._session(**{**base, "coach_note": first})
                reworded = self._session(**{**base, "coach_note": second})
                cleared = self._session(**base)
                for other, case in ((reworded, "reworded"), (cleared, "cleared")):
                    self.assertNotEqual(
                        _workout_from_session(noted),
                        _workout_from_session(other),
                        f"{label} ({case}): the payload has to differ to mean anything",
                    )
                    self.assertNotEqual(
                        delivery_session_content(noted),
                        delivery_session_content(other),
                        f"{label} ({case})",
                    )


class CoachNoteTravelsWithTheDeliveryTests(unittest.TestCase):
    """Issue #56: the coach's sentence reaches the athlete's calendar, and comes back.

    The plan already said what to execute; what it could not carry was one line of *why*.
    That line only counts if it survives the whole hop -- into the exact preview the
    athlete confirms, into the provider payload, and back through the byte-exact read-back
    that decides whether a delivery may be reported at all.

    The delivered running text is the property this class exists to protect: a note is
    appended past every step, never above one, because "any text before the first duration
    becomes the cue text" (issue #21) and the workout the watch enforces must stay exactly
    the workout that was approved.
    """

    NOTE = "這週的長跑故意排短，是為了下週的測試——不要自己加量"

    def setUp(self):
        self.now = dt.datetime(2026, 8, 12, 10, 0, tzinfo=dt.timezone.utc)

    def _plan(self, session_id: str, note: str | None = None) -> dict[str, Any]:
        plan = plan_fixture()
        session = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == session_id
        )
        if note is not None:
            session["coach_note"] = note
        return plan

    def _strength_plan(self, note: str | None = None) -> dict[str, Any]:
        plan = plan_fixture()
        session = next(
            item for item in plan["week"]["sessions"] if item["sport"] == "strength"
        )
        session["execution"]["publish_supported"] = True
        if note is not None:
            session["coach_note"] = note
        return plan, session["session_id"]

    def test_a_run_carries_the_note_after_every_step_and_still_parses(self):
        """The hard constraint: the workout the provider parses is unchanged by the note.

        Byte-for-byte, the delivered text is the workout text it always was plus one
        trailing paragraph -- so every step line, and the order the parser reads them in,
        is identical. The read-back below is what actually proves the provider still
        returned the same parsed steps.
        """
        without = prepare_delivery_proposal(self._plan("run-quality-01"), "run-quality-01", now=self.now)
        with_note = prepare_delivery_proposal(
            self._plan("run-quality-01", self.NOTE), "run-quality-01", now=self.now
        )

        plain = without["workout"]["description"]
        noted = with_note["workout"]["description"]
        self.assertEqual(f"{plain}\n\n{self.NOTE}", noted)
        # Above the steps is the one dangerous position, and the note is nowhere near it.
        self.assertTrue(noted.startswith(plain))
        self.assertEqual(without["workout"]["steps"], with_note["workout"]["steps"])
        # The exact preview the athlete confirms shows the sentence they are confirming.
        self.assertIn(self.NOTE, with_note["preview"]["delivered_description"])

    def test_the_delivered_run_reads_back_with_its_note_and_its_parsed_steps(self):
        plan = self._plan("run-quality-01", self.NOTE)
        proposal = prepare_delivery_proposal(plan, "run-quality-01", now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        install_readback_builder(transport, proposal)

        receipt = publish_delivery(
            proposal,
            approval,
            load_current_plan=lambda: plan,
            transport=transport,
            now=self.now,
        )

        self.assertEqual("intervals_accepted", receipt["delivery_state"])
        # What actually went to Intervals carried the sentence...
        self.assertIn(self.NOTE, transport.bulk_calls[0]["description"])
        # ...and the provider still returned every step it parsed out of the text above it.
        parsed = transport.readbacks["9001"]["workout_doc"]["steps"]
        self.assertEqual(len(proposal["workout"]["steps"]), len(parsed))

    def test_a_read_back_whose_note_was_edited_fails_closed(self):
        """Byte-exact, like `purpose`: what the calendar holds is not what was approved."""
        plan = self._plan("run-quality-01", self.NOTE)
        proposal = prepare_delivery_proposal(plan, "run-quality-01", now=self.now)
        approval = approve_delivery_proposal(
            proposal, approved_by="fixture-athlete", approved_at=self.now
        )
        transport = FakeTransport()
        install_readback_builder(transport, proposal)
        inner = transport._readback

        def tampered(event_id: str, event: dict[str, Any]) -> dict[str, Any]:
            echo = inner(event_id, event)
            echo["description"] = echo["description"].replace(self.NOTE, "不要自己加量")
            return echo

        transport._readback = tampered  # type: ignore[method-assign]

        with self.assertRaises(DeliveryError) as caught:
            publish_delivery(
                proposal,
                approval,
                load_current_plan=lambda: plan,
                transport=transport,
                now=self.now,
            )

        self.assertIn("description mismatch", str(caught.exception))

    def test_a_strength_entry_carries_the_note_below_its_prescription(self):
        note = "臥推最後一組如果覺得肩膀不穩就停，不用硬做完"
        plan, session_id = self._strength_plan(note)
        plain_plan, _ = self._strength_plan()

        entry = _calendar_entry_from_session(
            next(s for s in plan["week"]["sessions"] if s["session_id"] == session_id)
        )
        plain = _calendar_entry_from_session(
            next(s for s in plain_plan["week"]["sessions"] if s["session_id"] == session_id)
        )

        self.assertEqual(f"{plain['description']}\n\n{note}", entry["description"])
        # The title is untouched: a note is what the entry says, not what it is called.
        self.assertEqual(plain["name"], entry["name"])

    def test_a_session_with_no_note_delivers_exactly_what_it_always_did(self):
        """The acceptance criterion issue #56 states last, checked on both sports."""
        run = prepare_delivery_proposal(self._plan("run-quality-01"), "run-quality-01", now=self.now)
        plan, session_id = self._strength_plan()

        # The workout text and nothing appended to it: repeat blocks already separate
        # themselves with blank lines, so the check is the text itself rather than a
        # search for one.
        self.assertEqual(
            intervals_description(run["workout"]["steps"]),
            run["workout"]["description"],
        )
        entry = _calendar_entry_from_session(
            next(s for s in plan["week"]["sessions"] if s["session_id"] == session_id)
        )
        self.assertEqual(
            next(s for s in plan["week"]["sessions"] if s["session_id"] == session_id)[
                "prescription"
            ].strip(),
            entry["description"],
        )

    # -- the grammar guard (AGENTS.md 6) ----------------------------------------------

    def test_a_note_the_provider_would_read_as_a_step_is_refused_before_the_write(self):
        """Harmful case: a token the workout grammar defines, inside the workout text.

        Read-back would catch this, but only after the provider write has landed. The
        step-name guard exists because that is one boundary too late (archived issue #75), and a
        whole sentence is a wider surface than a two-word step name, not a narrower one.
        """
        for note, token in (
            ("熱身完再加 30s 的快步", "30s"),
            ("如果狀況好可以多做 2x", "2x"),
            ("維持在 Z2 就好", "Z2"),
            ("最後那段 5' 不要衝", "5'"),
        ):
            with self.subTest(note=note):
                plan = self._plan("run-quality-01", note)
                with self.assertRaises(DeliveryError) as caught:
                    prepare_delivery_proposal(plan, "run-quality-01", now=self.now)
                self.assertIn(repr(token), str(caught.exception))
                self.assertIn("coach_note", str(caught.exception))

    def test_the_sentences_a_coach_actually_writes_are_not_refused(self):
        """False-positive control: the guard costs the field nothing it exists for."""
        for note in (
            "這週的長跑故意排短，是為了下週的測試——不要自己加量",
            "臥推最後一組如果覺得肩膀不穩就停，不用硬做完",
            "前面寧可慢，最後撐住就好",
            "本週第 3 次長跑",
            "跑 30 分鐘就好",
            "Keep it relaxed and stop if the knee complains",
        ):
            with self.subTest(note=note):
                proposal = prepare_delivery_proposal(
                    self._plan("run-quality-01", note), "run-quality-01", now=self.now
                )
                self.assertIn(note, proposal["workout"]["description"])

    def test_the_grammar_guard_does_not_reach_a_strength_entry(self):
        """Nothing parses that description, so refusing a token there would cost prose."""
        plan, session_id = self._strength_plan("最後那段 5' 不要衝")

        entry = _calendar_entry_from_session(
            next(s for s in plan["week"]["sessions"] if s["session_id"] == session_id)
        )

        self.assertIn("最後那段 5' 不要衝", entry["description"])


class IntervalsTransportTests(unittest.TestCase):
    def test_concrete_transport_uses_get_post_get_and_never_logs_credentials(self):
        seen: list[tuple[str, str, Any]] = []
        responses = [[], [{"id": 44}], {"id": 44}]

        def fetch(request):
            body = json.loads(request.data) if request.data else None
            seen.append((request.get_method(), request.full_url, body))
            return ProviderResponse(json.dumps(responses.pop(0)).encode("utf-8"))

        transport = IntervalsTransport(
            IntervalsCredentials(api_key="fake", athlete_id="i42"),
            fetch=fetch,
        )
        self.assertEqual([], transport.list_events("2026-08-13"))
        self.assertEqual([{"id": 44}], transport.bulk_upsert({"name": "Workout"}))
        self.assertEqual({"id": 44}, transport.get_event("44"))
        self.assertEqual(["GET", "POST", "GET"], [item[0] for item in seen])
        self.assertTrue(all("fake" not in item[1] for item in seen))

    def test_a_rate_limited_delivery_names_the_shared_budget_not_a_permission(self):
        """Issue #260: a 429 and a 403 read identically to an athlete and want opposite
        advice, so the 429 gets its own class and its own sentence -- and stays a
        DeliveryError, so the reservation semantics around it are unchanged."""

        def fetch(request):
            raise urllib.error.HTTPError(request.full_url, 429, "too many", None, None)

        transport = IntervalsTransport(
            IntervalsCredentials(api_key="fake", athlete_id="i42"),
            fetch=fetch,
        )
        with self.assertRaises(DeliveryBudgetExhaustedError) as caught:
            transport.list_events("2026-08-13")
        message = str(caught.exception)
        self.assertIn("shared", message)
        self.assertIn("not a permission problem", message)
        self.assertIsInstance(caught.exception, DeliveryError)

    def test_a_refused_calendar_names_the_permission_and_the_fix(self):
        """What the first hosted delivery said, and what it should have said (issue #162).

        `Intervals GET failed with HTTP 403` is true and unusable: it sent a day of
        diagnosis after a scope registration that was never wrong. Every path this
        transport calls is a calendar path, so a 403 has exactly one meaning, and the
        athlete can act on it -- intervals.icu lets them tick calendar access separately,
        and a connection made without it fails here and nowhere else.
        """

        def fetch(request):
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", None, None)

        transport = IntervalsTransport(
            IntervalsCredentials(api_key="fake", athlete_id="i42"), fetch=fetch
        )
        with self.assertRaises(DeliveryError) as refused:
            transport.list_events("2026-08-13")

        message = str(refused.exception)
        self.assertIn("403", message)
        self.assertIn("calendar", message)
        self.assertIn("Reconnect Intervals and grant calendar access", message)
        self.assertNotIn("fake", message)

    def test_other_provider_failures_keep_the_bare_status(self):
        """A 500 is not a permission, and a message that says it is would be a guess."""

        def fetch(request):
            raise urllib.error.HTTPError(request.full_url, 500, "Server Error", None, None)

        transport = IntervalsTransport(
            IntervalsCredentials(api_key="fake", athlete_id="i42"), fetch=fetch
        )
        with self.assertRaises(DeliveryError) as refused:
            transport.list_events("2026-08-13")

        self.assertEqual("Intervals GET failed with HTTP 500", str(refused.exception))

    def test_a_401_is_auth_failure_not_a_generic_delivery_error(self):
        """Issue #278: a revoked credential must not read as a plan/delivery conflict."""

        def fetch(request):
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", None, None)

        transport = IntervalsTransport(
            IntervalsCredentials(api_key="fake", athlete_id="i42"), fetch=fetch
        )
        with self.assertRaises(ProviderAuthError) as refused:
            transport.list_events("2026-08-13")

        self.assertEqual(401, refused.exception.upstream_status)
        self.assertNotIsInstance(refused.exception, DeliveryError)
        self.assertIn("credential is no longer accepted", str(refused.exception))
        self.assertNotIn("fake", str(refused.exception))

    def test_a_429_preserves_retry_after_on_the_shared_class(self):
        def fetch(request):
            raise urllib.error.HTTPError(
                request.full_url, 429, "too many", {"Retry-After": "7"}, None
            )

        transport = IntervalsTransport(
            IntervalsCredentials(api_key="fake", athlete_id="i42"), fetch=fetch
        )
        with self.assertRaises(DeliveryBudgetExhaustedError) as caught:
            transport.list_events("2026-08-13")
        self.assertIsInstance(caught.exception, ProviderBudgetExhaustedError)
        self.assertEqual("7", caught.exception.retry_after_raw)
        self.assertEqual(7, caught.exception.retry_after_seconds)


class ProviderBoundaryTests(unittest.TestCase):
    """Issue #131: one target vocabulary, and one documented provider input.

    PlanState is the canonical executable workout and Intervals workout text is a
    rendering of it. There is no longer a second outbound representation: the
    `workout_doc` escape hatch that carried an absolute-bpm ceiling was removed in
    issue #22 after the device showed it arriving as 1-252 bpm. Each of those sentences
    is asserted here, because each has already drifted once.
    """

    def setUp(self):
        self.now = dt.datetime(2026, 8, 12, 10, 0, tzinfo=dt.timezone.utc)

    def _payload(self, plan: dict[str, Any]) -> dict[str, Any]:
        proposal = prepare_delivery_proposal(
            plan, "run-quality-01", now=self.now,
            run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR,
        )
        return _provider_payload(proposal)

    def test_the_published_schema_and_the_runtime_accept_the_same_targets(self):
        # The drift this closes: runtime delivery understood hr_ceiling while the
        # published contract could only express open and pace, so a legal plan could not
        # describe a workout the product delivers live.
        if Draft202012Validator is None:
            self.skipTest("jsonschema is not installed")
        schema = json.loads((ROOT / "contracts" / "plan-state.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema, format_checker=FormatChecker())
        for label, plan in (
            ("pace", plan_fixture()),
            ("hr_ceiling", hr_ceiling_plan_fixture(140)),
        ):
            with self.subTest(target=label):
                self.assertEqual([], [error.message for error in validator.iter_errors(plan)])
                self.assertEqual("passed", validate_plan_state(plan)["status"])

    def test_both_layers_refuse_an_hr_ceiling_inside_a_repeat(self):
        if Draft202012Validator is None:
            self.skipTest("jsonschema is not installed")
        plan = hr_ceiling_plan_fixture(140)
        session = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == "run-quality-01"
        )
        session["plan"]["steps"] = [
            {
                "kind": "repeat",
                "repetitions": 2,
                "steps": [
                    {
                        "kind": "work",
                        "name": "區段",
                        "duration": {"kind": "time", "seconds": 600},
                        "target": {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 140},
                    }
                ],
            }
        ]
        rerendered(session)
        schema = json.loads((ROOT / "contracts" / "plan-state.schema.json").read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema, format_checker=FormatChecker())

        self.assertNotEqual([], [error.message for error in validator.iter_errors(plan)])
        self.assertEqual("blocked", validate_plan_state(plan)["status"])

    def test_an_hr_ceiling_plan_reaches_intervals_through_the_real_delivery_path(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        state_dir = Path(temporary.name) / "state"
        plan = hr_ceiling_plan_fixture(140)
        init_store(state_dir, plan)
        proposal_set, approval = _confirmed_set(plan, ["run-quality-01"])
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])

        result = deliver_approved_set(
            state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        self.assertEqual("passed", result["status"])
        self.assertNotIn("workout_doc", transport.bulk_calls[0])
        self.assertEqual(
            "- Easy run 30m 50-86% LTHR", transport.bulk_calls[0]["description"]
        )

    def test_no_outbound_payload_ever_carries_a_supplied_workout_doc(self):
        # Issue #22's first acceptance line. A supplied `workout_doc` is not a documented
        # provider input, and the one path that used it delivered a ceiling the watch did
        # not enforce. Every execution model now leaves through workout text alone.
        self.assertNotIn("workout_doc", self._payload(plan_fixture()))
        self.assertNotIn("workout_doc", self._payload(hr_ceiling_plan_fixture(140)))

        strength = plan_fixture()
        session = next(
            item for item in strength["week"]["sessions"]
            if item["session_id"] == "strength-full-01"
        )
        session["match_status"] = "planned"
        session["execution"]["publish_supported"] = True
        proposal = prepare_delivery_proposal(strength, "strength-full-01", now=self.now)
        payload = _provider_payload(proposal)
        self.assertNotIn("workout_doc", payload)
        self.assertEqual("WeightTraining", payload["type"])

    def test_no_provider_representation_leaks_back_into_planstate(self):
        # A provider payload must never become a second source of workout truth: the plan
        # that produced it carries none of its fields.
        plan = hr_ceiling_plan_fixture(140)
        payload = self._payload(plan)
        session = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == "run-quality-01"
        )
        for provider_field in ("external_id", "category", "start_date_local"):
            self.assertIn(provider_field, payload)
            self.assertNotIn(provider_field, session)
            self.assertNotIn(provider_field, session["plan"])
        self.assertEqual({"kind", "name", "steps"}, set(session["plan"]))


class PaceExportPrerequisiteTests(unittest.TestCase):
    """Issues #131/#179: preserve pace through a confirmed provider prerequisite."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state_dir = Path(self.temporary.name) / "state"
        self.plan = plan_fixture()
        init_store(self.state_dir, self.plan)
        self.proposal_set, self.approval = _confirmed_set(self.plan, ["run-quality-01"])
        self.transport = FakeTransport()
        install_readback_builder(self.transport, self.proposal_set["items"])

    def _deliver(self) -> dict[str, Any]:
        return deliver_approved_set(
            self.state_dir, self.proposal_set, self.approval,
            transport=self.transport, now=BOUNDARY_NOW,
        )

    def test_a_configured_threshold_pace_delivers_normally(self):
        result = self._deliver()

        self.assertEqual("passed", result["status"])
        self.assertEqual(1, len(self.transport.bulk_calls))

    def test_an_observed_missing_threshold_pace_blocks_before_any_write(self):
        # A legacy set has no confirmed setting change, so the final guard still blocks.
        self.transport.threshold_pace = None

        with self.assertRaises(DeliveryError) as blocked:
            self._deliver()

        message = str(blocked.exception)
        self.assertIn("Run threshold pace", message)
        self.assertIn("Preview again", message)
        self.assertEqual([], self.transport.bulk_calls)
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_an_unreadable_setting_blocks_without_becoming_evidence_it_is_missing(self):
        self.transport.settings_readable = False

        with self.assertRaises(DeliveryError) as blocked:
            self._deliver()

        self.assertIn("could not be read", str(blocked.exception))
        self.assertEqual([], self.transport.bulk_calls)

    def test_a_missing_setting_is_in_the_hash_then_written_and_verified(self):
        proposal_set = prepare_delivery_set(
            self.plan,
            ["run-quality-01"],
            now=BOUNDARY_NOW,
            read_run_sport_settings=lambda: {"types": ["Run"], "threshold_pace": None},
        )
        approval = approve_delivery_set(
            proposal_set, approved_by="fixture-athlete", approved_at=BOUNDARY_NOW
        )
        self.transport.threshold_pace = None
        install_readback_builder(self.transport, proposal_set["items"])

        result = deliver_approved_set(
            self.state_dir, proposal_set, approval,
            transport=self.transport, now=BOUNDARY_NOW,
        )

        self.assertEqual([{"threshold_pace": 2.702703}], self.transport.settings_updates)
        self.assertEqual("updated", result["settings_changes"][0]["operation"])
        self.assertEqual(1, len(self.transport.bulk_calls))

    def test_the_settings_change_is_bound_to_the_same_proposal_hash(self):
        proposal_set = prepare_delivery_set(
            self.plan,
            ["run-quality-01"],
            now=BOUNDARY_NOW,
            read_run_sport_settings=lambda: {"types": ["Run"], "threshold_pace": None},
        )
        proposal_set["settings_changes"][0]["reason"] = "content changed after preview"

        with self.assertRaises(DeliveryError) as blocked:
            approve_delivery_set(proposal_set, approved_by="fixture-athlete")

        self.assertIn("changed after hashing", str(blocked.exception))

    def test_a_setting_readback_mismatch_stops_before_any_workout_write(self):
        proposal_set = prepare_delivery_set(
            self.plan,
            ["run-quality-01"],
            now=BOUNDARY_NOW,
            read_run_sport_settings=lambda: {"types": ["Run"], "threshold_pace": None},
        )
        approval = approve_delivery_set(
            proposal_set, approved_by="fixture-athlete", approved_at=BOUNDARY_NOW
        )
        self.transport.threshold_pace = None
        self.transport.update_run_sport_settings = (  # type: ignore[method-assign]
            lambda patch: {"types": ["Run"], "threshold_pace": 3.1}
        )

        with self.assertRaises(DeliveryError) as blocked:
            deliver_approved_set(
                self.state_dir, proposal_set, approval,
                transport=self.transport, now=BOUNDARY_NOW,
            )

        self.assertIn("did not retain", str(blocked.exception))
        self.assertEqual([], self.transport.bulk_calls)
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_the_prerequisite_is_only_read_when_a_pace_target_is_delivered(self):
        state_dir = Path(self.temporary.name) / "hr-state"
        plan = hr_ceiling_plan_fixture(140)
        init_store(state_dir, plan)
        proposal_set, approval = _confirmed_set(plan, ["run-quality-01"])
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])
        transport.threshold_pace = None

        result = deliver_approved_set(
            state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        self.assertEqual("passed", result["status"])
        self.assertEqual(0, transport.threshold_pace_reads)

    def test_an_event_already_correct_still_verifies_while_the_setting_is_missing(self):
        # Convergence must not be held hostage by the guard: the provider already holds
        # this workout, so nothing new is being written and nothing new can be stripped.
        self._deliver()
        self.transport.threshold_pace = None
        writes = len(self.transport.bulk_calls)
        state_dir = Path(self.temporary.name) / "second"
        init_store(state_dir, self.plan)
        proposal_set, approval = _confirmed_set(self.plan, ["run-quality-01"])

        result = deliver_approved_set(
            state_dir, proposal_set, approval, transport=self.transport, now=BOUNDARY_NOW
        )

        self.assertEqual("passed", result["status"])
        self.assertEqual("deduplicated_existing", result["item_receipts"][0]["operation"])
        self.assertEqual(writes, len(self.transport.bulk_calls))


class DeliveryCliTests(unittest.TestCase):
    def test_one_cli_path_prepares_approves_publishes_and_updates_current_state(self):
        plan = plan_fixture()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_dir = root / "state"
            proposal_path = root / "proposal.json"
            approval_path = root / "approval.json"
            receipt_path = root / "receipt.json"
            init_store(state_dir, plan)
            transport = FakeTransport()
            credentials = IntervalsCredentials(api_key="fake", athlete_id="i42")

            with (
                mock.patch("garmin_coach_loop.cli.resolve_credentials", return_value=credentials),
                mock.patch("garmin_coach_loop.cli.IntervalsTransport", return_value=transport),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(
                    0,
                    cli_main([
                        "prepare-delivery", "--state-dir", str(state_dir),
                        "--session", "run-quality-01", "--out", str(proposal_path),
                        "--session", "run-long-01",
                    ]),
                )
                self.assertEqual(
                    0,
                    cli_main([
                        "approve-delivery", "--proposal", str(proposal_path),
                        "--approved-by", "fixture-athlete", "--out", str(approval_path),
                    ]),
                )

            proposal_set = json.loads(proposal_path.read_text(encoding="utf-8"))
            install_readback_builder(transport, proposal_set["items"])
            with (
                mock.patch("garmin_coach_loop.cli.resolve_credentials", return_value=credentials),
                mock.patch("garmin_coach_loop.cli.IntervalsTransport", return_value=transport),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(
                    0,
                    cli_main([
                        "publish-delivery", "--state-dir", str(state_dir),
                        "--proposal", str(proposal_path), "--approval", str(approval_path),
                        "--receipt-out", str(receipt_path),
                    ]),
                )

            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            self.assertEqual("intervals_accepted", receipt["delivery_state"])
            self.assertEqual(2, len(receipt["item_receipts"]))
            self.assertEqual(2, len(transport.bulk_calls))
            current = status_store(state_dir)["current_plan"]
            delivered = [
                item for item in current["week"]["sessions"]
                if item["session_id"] in {"run-quality-01", "run-long-01"}
            ]
            self.assertTrue(all(
                item["execution"]["delivery_state"] == "intervals_accepted"
                for item in delivered
            ))
            self.assertEqual(2, current["version"])

    def test_the_cli_reports_and_clears_the_same_recovery_state_the_gateway_sees(self):
        # Both entry points run the one delivery boundary, so an unresolved provider write
        # has to be as visible and as clearable from a terminal as it is over HTTP.
        plan = plan_fixture()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_dir = root / "state"
            proposal_path = root / "proposal.json"
            approval_path = root / "approval.json"
            init_store(state_dir, plan)
            proposal_set, approval = _confirmed_set(plan, ["run-quality-01"])
            for path, value in ((proposal_path, proposal_set), (approval_path, approval)):
                path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            transport = BreakOneReadbackTransport(
                corrupt_external_id=proposal_set["items"][0]["owned_external_id"]
            )
            transport.install(proposal_set["items"])
            credentials = IntervalsCredentials(api_key="fake", athlete_id="i42")

            with (
                mock.patch("garmin_coach_loop.cli.resolve_credentials", return_value=credentials),
                mock.patch("garmin_coach_loop.cli.IntervalsTransport", return_value=transport),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(
                    2,
                    cli_main([
                        "publish-delivery", "--state-dir", str(state_dir),
                        "--proposal", str(proposal_path), "--approval", str(approval_path),
                        "--receipt-out", str(root / "receipt.json"),
                    ]),
                )

            # An in-flight delivery is not a broken store, so doctor still opens it -- and
            # says, in its own output, which operation is unreconciled and under which id.
            printed = io.StringIO()
            with redirect_stdout(printed):
                self.assertEqual(
                    0, cli_main(["doctor-store", "--state-dir", str(state_dir)])
                )
            reported = json.loads(printed.getvalue())["unresolved_delivery_operations"]
            self.assertEqual(
                ["run-quality-01"], [item["session_id"] for item in reported]
            )
            self.assertEqual(str(transport.events[0]["id"]), reported[0]["external_id"])

            cleared = io.StringIO()
            with redirect_stdout(cleared):
                self.assertEqual(
                    0,
                    cli_main([
                        "clear-delivery-attempt", "--state-dir", str(state_dir), "--confirm",
                    ]),
                )
            self.assertIn("run-quality-01", cleared.getvalue())
            self.assertIsNone(pending_delivery_attempt(state_dir))


BOUNDARY_NOW = dt.datetime(2026, 8, 12, 10, 0, tzinfo=dt.timezone.utc)
BOTH_SESSIONS = ["run-quality-01", "run-long-01"]


class BreakOneReadbackTransport(FakeTransport):
    """A provider that accepts every write but returns a corrupted doc for one event.

    The shape of the real 2026-08-13 failure: the write lands, the read-back does not
    match, and the event stays on the calendar. ``heal`` is the operator fixing whatever
    made it fail; the events already written stay where they are.
    """

    def __init__(self, *, corrupt_external_id: str | None = None):
        super().__init__()
        self.corrupt_external_id = corrupt_external_id
        self._honest: Any = None

    def install(self, proposals: list[dict[str, Any]]) -> None:
        install_readback_builder(self, proposals)
        self._honest = self._readback

        def build(event_id: str, event: dict[str, Any]) -> dict[str, Any]:
            readback = self._honest(event_id, event)
            if event["external_id"] == self.corrupt_external_id:
                readback["workout_doc"]["steps"] = []
            return readback

        self._readback = build  # type: ignore[method-assign]

    def heal(self, proposals: list[dict[str, Any]]) -> None:
        # Already-written events keep the body the provider last returned for them --
        # including the corrupted one, until something rewrites it.
        self.corrupt_external_id = None
        self.install(proposals)


def _confirmed_set(plan: dict[str, Any], session_ids: list[str]) -> tuple[dict, dict]:
    proposal_set = prepare_delivery_set(
        plan, session_ids, now=BOUNDARY_NOW, run_threshold_hr=FIXTURE_RUN_THRESHOLD_HR
    )
    approval = approve_delivery_set(
        proposal_set, approved_by="fixture-athlete", approved_at=BOUNDARY_NOW
    )
    return proposal_set, approval


class AmbiguousStepNameTests(unittest.TestCase):
    """archived issue #75: the provider grammar must never read a name as executable meaning."""

    def _plan_with_step_name(self, name: str) -> dict[str, Any]:
        plan = plan_fixture()
        session = next(
            item
            for item in plan["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        session["plan"]["steps"][0]["name"] = name
        session["prescription"] = render_prescription(session["plan"])
        return plan

    def test_a_name_the_provider_reads_as_a_duration_is_refused_before_any_write(self):
        # The harmful case, exactly as it happened live: `1000m` in the name was read as
        # 1000 minutes and replaced the real distance.
        plan = self._plan_with_step_name("門檻 1000m")
        with self.assertRaises(DeliveryError) as blocked:
            prepare_delivery_proposal(plan, "run-quality-01", now=BOUNDARY_NOW)
        message = str(blocked.exception)
        self.assertIn("門檻 1000m", message)
        self.assertIn("1000m", message)
        self.assertIn("rename", message)

    def test_every_grammar_token_class_is_refused(self):
        # One case per token class the provider's published syntax guide defines. The
        # short forms below are the class the guide named and this guard did not: `5'` is
        # five minutes and `30"` is thirty seconds, exactly as `5m` and `30s` are.
        for name in (
            "門檻 5km", "間歇 400mtr", "恢復 30s", "巡航 1h",
            "節奏 5'", "衝刺 30\"", "組合 1'30\"",
            "節奏 5x", "強度 85%", "有氧 Z2", "區段 5:30",
        ):
            with self.subTest(name=name):
                plan = self._plan_with_step_name(name)
                with self.assertRaises(DeliveryError):
                    prepare_delivery_proposal(plan, "run-quality-01", now=BOUNDARY_NOW)

    def test_names_the_published_grammar_leaves_alone_still_pass(self):
        # The false-positive control: none of these carries a token the guide defines,
        # and every one is a name this product actually produces.
        for name in ("門檻節奏", "熱身輕鬆跑", "第 3 趟", "收操慢跑", "5 minutes easy"):
            with self.subTest(name=name):
                plan = self._plan_with_step_name(name)
                proposal = prepare_delivery_proposal(plan, "run-quality-01", now=BOUNDARY_NOW)
                self.assertIn(name, proposal["workout"]["description"])

    def test_the_names_the_athlete_actually_uses_still_publish(self):
        # False-positive control: purpose-first Chinese names, including one carrying a
        # digit with no unit, prepare, publish and read back clean. This is the live v27
        # workaround the issue records, kept as the control it was.
        plan = self._plan_with_step_name("門檻節奏")
        session = next(
            item
            for item in plan["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        session["plan"]["steps"][1]["steps"][0]["name"] = "第 3 趟"
        session["prescription"] = render_prescription(session["plan"])
        proposal = prepare_delivery_proposal(plan, "run-quality-01", now=BOUNDARY_NOW)
        self.assertIn("門檻節奏", proposal["workout"]["description"])
        self.assertIn("第 3 趟", proposal["workout"]["description"])

    def test_a_name_added_after_the_preview_still_cannot_reach_the_provider(self):
        plan = plan_fixture()
        with tempfile.TemporaryDirectory() as temporary:
            state_dir = Path(temporary) / "state"
            init_store(state_dir, plan)
            proposal_set, approval = _confirmed_set(plan, ["run-quality-01"])

            edited = copy.deepcopy(plan)
            session = next(
                item
                for item in edited["week"]["sessions"]
                if item["session_id"] == "run-quality-01"
            )
            session["plan"]["steps"][0]["name"] = "門檻 1000m"
            session["prescription"] = render_prescription(session["plan"])
            transport = FakeTransport()
            install_readback_builder(transport, proposal_set["items"])

            # The store still holds the previewed plan, so only the derivation performed
            # at write time can catch this.
            with self.assertRaises(DeliveryError):
                publish_delivery_set(
                    proposal_set,
                    approval,
                    load_current_plan=lambda: edited,
                    transport=transport,
                    now=BOUNDARY_NOW,
                )
            self.assertEqual([], transport.bulk_calls)


class PartialDeliveryTests(unittest.TestCase):
    """archived issue #110: what Intervals already accepted must never be reported as unpublished."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state_dir = Path(self.temporary.name) / "state"
        self.plan = plan_fixture()
        init_store(self.state_dir, self.plan)

    def _current(self) -> dict[str, Any]:
        return read_current_plan(self.state_dir)["current_plan"]

    def _delivery_states(self) -> dict[str, str]:
        return {
            session["session_id"]: session["execution"]["delivery_state"]
            for session in self._current()["week"]["sessions"]
        }

    def test_a_verified_item_survives_a_later_item_failing(self):
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        second = proposal_set["items"][1]
        transport = BreakOneReadbackTransport(
            corrupt_external_id=second["owned_external_id"]
        )
        transport.install(proposal_set["items"])

        result = deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        self.assertEqual("partial", result["status"])
        self.assertEqual(1, len(result["item_receipts"]))
        first_session = proposal_set["items"][0]["session_id"]
        self.assertEqual(
            "intervals_accepted", self._delivery_states()[first_session]
        )
        self.assertEqual(
            "not_published", self._delivery_states()[second["session_id"]]
        )
        self.assertEqual([second["session_id"]], [
            item["session_id"] for item in result["unresolved"]
        ])
        # The failure names the event that exists but does not match (#75), so the
        # divergence is cleanable rather than invisible.
        self.assertIn("Intervals event", result["unresolved"][0]["error"])

        # archived issue #121: the item that was written and failed its read-back is a provider
        # effect nothing has reconciled, so the reservation stays -- naming the session,
        # the operation and the exact event id it left on the calendar.
        self.assertTrue(result["attempt_open"])
        attempt = pending_delivery_attempt(self.state_dir)
        self.assertIsNotNone(attempt)
        outstanding = unresolved_delivery_operations(attempt)
        self.assertEqual([second["session_id"]], [item["session_id"] for item in outstanding])
        self.assertEqual("mutated_unverified", outstanding[0]["state"])
        self.assertEqual("upsert", outstanding[0]["operation"])
        self.assertEqual(second["owned_external_id"], outstanding[0]["owned_external_id"])
        self.assertEqual(
            str(transport.events[1]["id"]), outstanding[0]["external_id"]
        )
        # And it keeps fencing the plan, so nothing can move underneath the event.
        with self.assertRaises(StateStoreError):
            apply_decision(
                self.state_dir,
                context=load("coach-context-day-4.json"),
                after=load("plan-state-v2-day-4.json"),
                event=load("decision-event-day-4.json"),
            )

    def test_a_failure_that_never_reached_the_provider_releases_the_reservation(self):
        # The other half of the same rule: a reservation exists to protect a provider
        # effect. When the provider was never even read, holding it would fence the
        # athlete's next plan change behind a delivery that did not happen.
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])

        def refuse_to_read(day: str) -> list[dict[str, Any]]:
            raise DeliveryError("Intervals GET failed: connection refused")

        transport.list_events = refuse_to_read  # type: ignore[method-assign]
        with self.assertRaises(DeliveryError):
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        self.assertEqual([], transport.bulk_calls)
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_a_401_before_any_provider_write_releases_the_reservation(self):
        """Auth failure before an Intervals effect is connection repair, not a fence."""
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])

        def refuse_auth(day: str) -> list[dict[str, Any]]:
            raise ProviderAuthError(
                "Intervals GET failed with HTTP 401: this credential is no longer accepted",
                upstream_status=401,
            )

        transport.list_events = refuse_auth  # type: ignore[method-assign]
        with self.assertRaises(ProviderAuthError):
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        self.assertEqual([], transport.bulk_calls)
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_a_401_after_a_verified_write_keeps_the_reservation_for_the_same_set(self):
        """Reconnect must resume this approved set; a fresh set would duplicate it."""
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])
        original_upsert = transport.bulk_upsert

        def fail_after_first(event: dict[str, Any]) -> list[dict[str, Any]]:
            if transport.bulk_calls:
                raise ProviderAuthError(
                    "Intervals POST failed with HTTP 401: this credential is no longer accepted",
                    upstream_status=401,
                )
            return original_upsert(event)

        transport.bulk_upsert = fail_after_first  # type: ignore[method-assign]
        with self.assertRaises(ProviderAuthError) as refused:
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        self.assertEqual(401, refused.exception.upstream_status)
        self.assertIn("retry this same approved set", str(refused.exception))
        # And the half of that sentence only a refused credential earns. "Retry this
        # same approved set" is in the generic suffix too, so asserting it alone let the
        # auth branch be deleted without a single test noticing -- and the athlete was
        # told to retry a delivery that cannot succeed until Intervals is reconnected,
        # with no word about reconnecting it.
        self.assertIn("reconnect Intervals", str(refused.exception))
        self.assertIn("do not prepare a new delivery set", str(refused.exception))
        attempt = pending_delivery_attempt(self.state_dir)
        self.assertIsNotNone(attempt)
        first_session = proposal_set["items"][0]["session_id"]
        second_session = proposal_set["items"][1]["session_id"]
        self.assertEqual("intervals_accepted", self._delivery_states()[first_session])
        self.assertEqual("not_published", self._delivery_states()[second_session])
        events_after_auth = list(transport.events)

        transport.bulk_upsert = original_upsert  # type: ignore[method-assign]
        result = deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        self.assertEqual("passed", result["status"])
        self.assertFalse(result["attempt_open"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))
        first_owned = proposal_set["items"][0]["owned_external_id"]
        self.assertEqual(
            1,
            len([event for event in transport.events if event.get("external_id") == first_owned]),
        )
        self.assertEqual(2, len(transport.events))
        self.assertEqual(
            {event["id"] for event in events_after_auth},
            {event["id"] for event in transport.events if event.get("external_id") == first_owned},
        )

    def test_an_unexpected_crash_that_touched_nothing_also_releases_it(self):
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])

        def crash(day: str) -> list[dict[str, Any]]:
            raise RuntimeError("the transport died")

        transport.list_events = crash  # type: ignore[method-assign]
        with self.assertRaises(RuntimeError):
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_the_unresolved_item_survives_the_process_that_found_it(self):
        # The response is lost and a new process arrives with no memory of the run.
        # Everything it needs to act is on disk.
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        second = proposal_set["items"][1]
        transport = BreakOneReadbackTransport(
            corrupt_external_id=second["owned_external_id"]
        )
        transport.install(proposal_set["items"])
        deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        reported = doctor_store(self.state_dir)["unresolved_delivery_operations"]

        self.assertEqual([second["session_id"]], [item["session_id"] for item in reported])
        self.assertEqual(
            reported, status_store(self.state_dir)["unresolved_delivery_operations"]
        )

    def test_the_retry_converges_the_unresolved_item_without_a_second_event(self):
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        first, second = proposal_set["items"]
        transport = BreakOneReadbackTransport(
            corrupt_external_id=second["owned_external_id"]
        )
        transport.install(proposal_set["items"])
        deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )
        self.assertEqual(2, len(transport.bulk_calls))

        # A retry is the same approved set. A freshly bound one is refused: the
        # reservation does not accept a second binding while this one is unreconciled.
        rebound_set, rebound_approval = _confirmed_set(
            self._current(), [second["session_id"]]
        )
        with self.assertRaises(StateStoreError) as fenced:
            deliver_approved_set(
                self.state_dir, rebound_set, rebound_approval,
                transport=transport, now=BOUNDARY_NOW,
            )
        self.assertIn("in flight", str(fenced.exception))

        transport.heal(proposal_set["items"])
        result = deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        self.assertEqual("passed", result["status"])
        self.assertFalse(result["attempt_open"])
        # The session that already landed is never rewritten; the unresolved one is
        # corrected in place, so Intervals still holds exactly two events.
        self.assertEqual(
            1,
            len([call for call in transport.bulk_calls
                 if call["external_id"] == first["owned_external_id"]]),
        )
        self.assertEqual(2, len(transport.events))
        self.assertEqual(
            {"intervals_accepted", "intervals_accepted"},
            {self._delivery_states()[session_id] for session_id in BOTH_SESSIONS},
        )
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_a_single_item_written_but_unverified_keeps_its_event_id(self):
        # archived issue #121's first case: the only item's write lands and its read-back does not
        # match. There is no receipt to return, so the reservation is the only place the
        # event id can survive -- and releasing it here is what lost it.
        proposal_set, approval = _confirmed_set(self.plan, ["run-quality-01"])
        only = proposal_set["items"][0]
        transport = BreakOneReadbackTransport(
            corrupt_external_id=only["owned_external_id"]
        )
        transport.install(proposal_set["items"])

        with self.assertRaises(DeliveryError) as blocked:
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        self.assertIn("stays open", str(blocked.exception))
        attempt = pending_delivery_attempt(self.state_dir)
        outstanding = unresolved_delivery_operations(attempt)
        self.assertEqual("mutated_unverified", outstanding[0]["state"])
        self.assertEqual(str(transport.events[0]["id"]), outstanding[0]["external_id"])
        # PlanState stays honest about what it can observe.
        self.assertEqual("not_published", self._delivery_states()["run-quality-01"])

        # The same approved set converges it, rewriting that one event rather than adding
        # another.
        transport.heal(proposal_set["items"])
        result = deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        self.assertEqual("passed", result["status"])
        self.assertEqual(1, len(transport.events))
        self.assertEqual("intervals_accepted", self._delivery_states()["run-quality-01"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_a_retry_refuses_when_the_marker_now_names_a_different_event(self):
        # Only the journal can see this: the id this attempt wrote is not the id the day
        # now carries under the same marker, so two events exist and the list shows one.
        proposal_set, approval = _confirmed_set(self.plan, ["run-quality-01"])
        only = proposal_set["items"][0]
        transport = BreakOneReadbackTransport(
            corrupt_external_id=only["owned_external_id"]
        )
        transport.install(proposal_set["items"])
        with self.assertRaises(DeliveryError):
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )
        transport.heal(proposal_set["items"])
        transport.events[0]["id"] = "7777"

        with self.assertRaises(DeliveryError) as blocked:
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        self.assertIn("7777", str(blocked.exception))
        self.assertIn("same product-owned marker", str(blocked.exception))
        self.assertEqual(1, len(transport.bulk_calls))
        self.assertIsNotNone(pending_delivery_attempt(self.state_dir))

    def test_a_retry_after_the_commit_but_before_the_release_reports_the_success(self):
        # archived issue #121's follow-up: state and provider are already correct, and only the
        # reservation outlived the run. The retry must not re-write, and must not report
        # a stale plan version as a failed delivery.
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])
        with mock.patch(
            "garmin_coach_loop.delivery.close_delivery_attempt",
            side_effect=RuntimeError("the process died before the release"),
        ):
            with self.assertRaises(RuntimeError):
                deliver_approved_set(
                    self.state_dir, proposal_set, approval,
                    transport=transport, now=BOUNDARY_NOW,
                )
        self.assertIsNotNone(pending_delivery_attempt(self.state_dir))
        writes = len(transport.bulk_calls)

        result = deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        self.assertEqual("passed", result["status"])
        self.assertFalse(result["attempt_open"])
        self.assertEqual(writes, len(transport.bulk_calls))
        self.assertEqual(sorted(BOTH_SESSIONS), sorted(result["state_update"]["session_ids"]))
        self.assertTrue(result["state_update"]["idempotent_replay"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_an_interruption_leaves_the_accepted_event_ids_on_disk(self):
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])

        class Interrupted(RuntimeError):
            pass

        original = transport.bulk_upsert
        state = {"writes": 0}

        def interrupt_after_the_first(event: dict[str, Any]) -> list[dict[str, Any]]:
            state["writes"] += 1
            if state["writes"] > 1:
                raise Interrupted("the process died between two items")
            return original(event)

        transport.bulk_upsert = interrupt_after_the_first  # type: ignore[method-assign]
        with self.assertRaises(Interrupted):
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        attempt = pending_delivery_attempt(self.state_dir)
        self.assertIsNotNone(attempt)
        recovered = {item["session_id"]: item for item in attempt["operations"]}
        first, second = (item["session_id"] for item in proposal_set["items"])
        self.assertEqual("verified", recovered[first]["state"])
        self.assertTrue(recovered[first]["external_id"])
        # The item the process died inside is journalled as a mutation that started and
        # was never answered -- not as an item nothing was said about.
        self.assertEqual("mutation_started", recovered[second]["state"])
        # doctor and status report it, so the interruption is visible without reading
        # the store's files by hand.
        self.assertEqual(attempt, status_store(self.state_dir)["pending_delivery_attempt"])

        # The retry writes nothing new for the item Intervals already holds.
        transport.bulk_upsert = original  # type: ignore[method-assign]
        writes_before = len(transport.bulk_calls)
        result = deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )
        self.assertEqual("passed", result["status"])
        self.assertEqual(writes_before + 1, len(transport.bulk_calls))
        self.assertEqual("deduplicated_existing", result["item_receipts"][0]["operation"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))


    def test_a_reservation_is_kept_when_the_journal_write_itself_fails(self):
        # Intervals accepted the item; only recording that it verified failed. Releasing
        # the reservation here would let the next plan change race an event nothing
        # recorded, so the mutation this run already journalled is what holds it.
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])

        class JournalFailure(RuntimeError):
            pass

        original = record_delivery_attempt_operation

        def refuse_the_verification(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("state") == "verified":
                raise JournalFailure("the store could not be written")
            return original(*args, **kwargs)

        with mock.patch(
            "garmin_coach_loop.delivery.record_delivery_attempt_operation",
            refuse_the_verification,
        ):
            with self.assertRaises(JournalFailure):
                deliver_approved_set(
                    self.state_dir,
                    proposal_set,
                    approval,
                    transport=transport,
                    now=BOUNDARY_NOW,
                )

        self.assertEqual(1, len(transport.bulk_calls))
        attempt = pending_delivery_attempt(self.state_dir)
        self.assertIsNotNone(attempt)
        self.assertEqual(
            ["mutated_unverified"],
            [item["state"] for item in unresolved_delivery_operations(attempt)],
        )
        with self.assertRaises(StateStoreError):
            apply_decision(
                self.state_dir,
                context=load("coach-context-day-4.json"),
                after=load("plan-state-v2-day-4.json"),
                event=load("decision-event-day-4.json"),
            )


class DeliveryFencesStoreMaintenanceTests(unittest.TestCase):
    """archived issue #122: nothing may fork, replace or advertise state across a provider write."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.state_dir = self.root / "state"
        self.plan = plan_fixture()
        init_store(self.state_dir, self.plan)
        self.proposal_set, _ = _confirmed_set(self.plan, ["run-quality-01"])
        home = isolated_product_home(self.root)
        home.__enter__()
        self.addCleanup(home.__exit__, None, None, None)

    def _open(self) -> dict[str, Any]:
        return open_delivery_attempt(
            self.state_dir,
            kind="delivery",
            plan_id=self.proposal_set["plan_id"],
            plan_version=self.proposal_set["plan_version"],
            proposal_hash=self.proposal_set["proposal_hash"],
            operations=[
                {
                    "session_id": "run-quality-01",
                    "operation": "upsert",
                    "owned_external_id": self.proposal_set["items"][0]["owned_external_id"],
                    "scheduled_date": "2026-08-13",
                }
            ],
        )

    def test_a_partial_provider_write_refuses_apply_snapshot_restore_and_copy_adopt(self):
        """The four AGENTS.md fences, after the first calendar write actually landed."""
        snapshot = snapshot_store(self.state_dir, reason="before-partial")
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])
        restore = fail_nth_calendar_write(transport, 2)
        result = deliver_approved_set(
            self.state_dir,
            proposal_set,
            approval,
            transport=transport,
            now=BOUNDARY_NOW,
        )
        restore()
        self.assertTrue(result["attempt_open"], result)
        self.assertIsNotNone(pending_delivery_attempt(self.state_dir))
        assert_unreconciled_delivery_fences(
            self,
            self.state_dir,
            snapshot_dir=Path(snapshot["snapshot_dir"]),
            copy_destination=self.root / "owners" / "copied-after-partial",
        )

    def test_a_snapshot_is_refused_while_a_delivery_is_in_flight(self):
        attempt = self._open()

        with self.assertRaises(StateStoreError) as blocked:
            snapshot_store(self.state_dir, reason="test")

        self.assertIn(attempt["attempt_id"], str(blocked.exception))
        self.assertIn("run-quality-01", str(blocked.exception))
        self.assertFalse((self.root / "state.snapshots").exists())

    def test_a_confirmed_restore_is_refused_before_either_directory_moves(self):
        snapshot = snapshot_store(self.state_dir, reason="before")
        attempt = self._open()
        before = sorted(path.name for path in self.root.iterdir())

        with self.assertRaises(StateStoreError) as blocked:
            restore_snapshot(snapshot["snapshot_dir"], self.state_dir, confirm=True)

        self.assertIn(attempt["attempt_id"], str(blocked.exception))
        self.assertEqual(before, sorted(path.name for path in self.root.iterdir()))
        self.assertEqual(attempt, pending_delivery_attempt(self.state_dir))

    def test_copy_adoption_is_refused_and_creates_no_destination(self):
        attempt = self._open()
        destination = self.root / "owners" / "copied"

        with self.assertRaises(StateStoreError) as blocked:
            adopt_store(self.state_dir, destination, mode="copy", confirm=True)

        self.assertIn(attempt["attempt_id"], str(blocked.exception))
        self.assertFalse(destination.exists())

    def test_link_adoption_keeps_referring_to_the_same_reservation(self):
        attempt = self._open()
        destination = self.root / "owners" / "linked"

        adopted = adopt_store(self.state_dir, destination, mode="link", confirm=True)

        self.assertEqual(attempt["attempt_id"], adopted["pending_delivery_attempt"])
        # One reservation, not two: releasing it through the adopted path releases it.
        self.assertEqual(attempt, pending_delivery_attempt(destination))
        close_delivery_attempt(destination, attempt_id=attempt["attempt_id"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_maintenance_resumes_once_the_reservation_is_settled(self):
        self._open()
        close_delivery_attempt(self.state_dir)

        snapshot = snapshot_store(self.state_dir, reason="test")
        restored = restore_snapshot(snapshot["snapshot_dir"], self.state_dir, confirm=True)
        adopted = adopt_store(
            self.state_dir, self.root / "owners" / "copied", mode="copy", confirm=True
        )

        self.assertEqual("restored", restored["status"])
        self.assertEqual("adopted", adopted["status"])
        self.assertIsNone(pending_delivery_attempt(Path(snapshot["snapshot_dir"])))

    def test_a_snapshot_does_not_carry_this_machine_s_delivery_reservation(self):
        # A restored store must not arrive fenced behind a delivery that is not happening.
        snapshot = snapshot_store(self.state_dir, reason="test")

        self.assertIsNone(pending_delivery_attempt(Path(snapshot["snapshot_dir"])))

    def test_an_unreadable_reservation_blocks_doctor_with_a_way_out(self):
        self._open()
        (self.state_dir / DELIVERY_ATTEMPT_FILE).write_text("{oh no", encoding="utf-8")

        report = doctor_store(self.state_dir)

        self.assertEqual("blocked", report["status"])
        self.assertIn("clear-delivery-attempt", report["delivery_attempt_error"])
        # It fences every maintenance command too, rather than reading as "no delivery".
        for operation in (
            lambda: snapshot_store(self.state_dir, reason="test"),
            lambda: adopt_store(
                self.state_dir, self.root / "owners" / "copied", mode="copy", confirm=True
            ),
        ):
            with self.assertRaises(StateStoreError):
                operation()

        cleared = close_delivery_attempt(self.state_dir)

        self.assertTrue(cleared["cleared"])
        self.assertIn("unreadable", cleared)
        self.assertEqual("passed", doctor_store(self.state_dir)["status"])

    def test_a_reservation_written_under_the_old_schema_is_refused_not_guessed(self):
        self._open()
        (self.state_dir / DELIVERY_ATTEMPT_FILE).write_text(
            json.dumps({"schema_version": "1.0", "attempt_id": "old", "verified": []}),
            encoding="utf-8",
        )

        with self.assertRaises(StateStoreError) as blocked:
            pending_delivery_attempt(self.state_dir)

        self.assertIn("schema_version", str(blocked.exception))

    def test_clearing_a_reservation_reports_what_it_abandoned(self):
        attempt = self._open()
        record_delivery_attempt_operation(
            self.state_dir,
            attempt_id=attempt["attempt_id"],
            session_id="run-quality-01",
            state="mutated_unverified",
            external_id="9001",
        )

        cleared = close_delivery_attempt(self.state_dir)

        self.assertEqual(
            [
                {
                    "session_id": "run-quality-01",
                    "operation": "upsert",
                    "state": "mutated_unverified",
                    "external_id": "9001",
                    "owned_external_id": self.proposal_set["items"][0]["owned_external_id"],
                }
            ],
            cleared["abandoned"],
        )
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_abandoning_unresolved_operations_has_to_name_the_reservation(self):
        """Issue #16: the same recovery, from a caller with no filesystem to point at.

        A delivery closing its own reservation still may not abandon anything, so the
        flag exists to let a person do it -- and a person who cannot say which reservation
        they were looking at has not identified one.
        """
        attempt = self._open()
        record_delivery_attempt_operation(
            self.state_dir,
            attempt_id=attempt["attempt_id"],
            session_id="run-quality-01",
            state="mutated_unverified",
            external_id="9001",
        )

        with self.assertRaises(StateStoreError):
            close_delivery_attempt(self.state_dir, abandon_unresolved=True)
        with self.assertRaises(StateStoreError):
            close_delivery_attempt(
                self.state_dir, attempt_id="delivery-attempt-other", abandon_unresolved=True
            )
        # And without the flag the delivery's own close is still refused, unchanged.
        with self.assertRaises(StateStoreError):
            close_delivery_attempt(self.state_dir, attempt_id=attempt["attempt_id"])
        self.assertEqual(attempt["attempt_id"], pending_delivery_attempt(self.state_dir)["attempt_id"])

        cleared = close_delivery_attempt(
            self.state_dir, attempt_id=attempt["attempt_id"], abandon_unresolved=True
        )

        self.assertTrue(cleared["cleared"])
        self.assertEqual(
            ["run-quality-01"], [item["session_id"] for item in cleared["abandoned"]]
        )
        self.assertIsNone(pending_delivery_attempt(self.state_dir))


class DeliveryFencesPlanWritesTests(unittest.TestCase):
    """A plan revision may not land in the middle of a provider write, and vice versa."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state_dir = Path(self.temporary.name) / "state"
        self.plan = plan_fixture()
        init_store(self.state_dir, self.plan)

    def _apply_a_real_decision(self) -> None:
        after = load("plan-state-v2-day-4.json")
        for session in after["week"]["sessions"]:
            if session["session_id"] in BOTH_SESSIONS:
                session["execution"]["publish_supported"] = True
        apply_decision(
            self.state_dir,
            context=load("coach-context-day-4.json"),
            after=after,
            event=load("decision-event-day-4.json"),
        )

    def test_a_plan_change_before_the_first_write_produces_zero_provider_writes(self):
        proposal_set, approval = _confirmed_set(self.plan, ["run-quality-01"])
        self._apply_a_real_decision()
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])

        with self.assertRaises(DeliveryError) as blocked:
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        self.assertIn("version changed", str(blocked.exception))
        self.assertEqual([], transport.bulk_calls)
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_a_plan_change_is_refused_while_a_delivery_is_in_flight(self):
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])
        original = transport.bulk_upsert
        blocked_change: dict[str, Any] = {}

        def change_the_plan_mid_set(event: dict[str, Any]) -> list[dict[str, Any]]:
            if not blocked_change:
                try:
                    self._apply_a_real_decision()
                except StateStoreError as exc:
                    blocked_change["error"] = str(exc)
            return original(event)

        transport.bulk_upsert = change_the_plan_mid_set  # type: ignore[method-assign]
        result = deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )

        self.assertEqual("passed", result["status"])
        self.assertIn("in flight", blocked_change.get("error", ""))

    def test_reads_continue_while_a_delivery_is_in_flight(self):
        proposal_set, approval = _confirmed_set(self.plan, BOTH_SESSIONS)
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])
        original = transport.bulk_upsert
        seen: list[int] = []

        def read_mid_set(event: dict[str, Any]) -> list[dict[str, Any]]:
            seen.append(read_current_plan(self.state_dir)["current_version"])
            return original(event)

        transport.bulk_upsert = read_mid_set  # type: ignore[method-assign]
        deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )
        self.assertEqual([1, 1], seen)

    def test_an_older_checkout_meeting_a_newer_contract_writes_nothing(self):
        proposal_set, approval = _confirmed_set(self.plan, ["run-quality-01"])
        manifest_path = self.state_dir / "store.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["writer_contract_version"] = WRITER_CONTRACT_VERSION + 1
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        transport = FakeTransport()
        install_readback_builder(transport, proposal_set["items"])

        with self.assertRaises(StateStoreError) as blocked:
            deliver_approved_set(
                self.state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
            )

        self.assertIn("writer-contract", str(blocked.exception))
        self.assertEqual([], transport.bulk_calls)


# --------------------------------------------------------------------------------------
# archived issue #113: a confirmed change must not leave the superseded workout live on Intervals
# --------------------------------------------------------------------------------------


def coaching_request(**overrides: Any) -> dict[str, Any]:
    request: dict[str, Any] = {
        "summary": "調整本週安排",
        "reason_codes": ["schedule_or_equipment_changed"],
        "evidence": [{"field": "constraints", "observation": "本週行程改變"}],
        "goal_effect": {"week": "本週安排調整", "cycle": "28 天方向不變"},
        "next_review_condition": "下一次 anchor 前重新評估",
        "sessions": [],
    }
    request.update(overrides)
    return request


class WithdrawalCliTests(unittest.TestCase):
    """The same withdrawal boundary, reached the way a terminal reaches it."""

    def test_one_cli_path_prepares_approves_withdraws_and_updates_current_state(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        state_dir = root / "state"
        plan = plan_fixture()
        init_store(state_dir, plan)

        transport = FakeTransport()
        proposal_set, approval = _confirmed_set(plan, ["run-quality-01"])
        install_readback_builder(transport, proposal_set["items"])
        deliver_approved_set(
            state_dir, proposal_set, approval, transport=transport, now=BOUNDARY_NOW
        )
        delivered_id = str(transport.events[0]["id"])

        # A confirmed change replaces the delivered run with something unpublishable.
        current = read_current_plan(state_dir)["current_plan"]
        context = load("coach-context-day-4.json")
        context["goal_context"] = _expected_goal_context(current)
        context["athlete_baseline"] = _expected_context_baseline(current)
        context["current_calendar"] = _expected_current_calendar(current)
        projection = project_change_request(
            current,
            coaching_request(sessions=[{
                "operation": "replace",
                "session_id": "run-quality-01",
                "sport": "rest",
                "purpose": "完全休息",
                "adaptation": "recovery",
                "cost": "easy",
                "planned_minutes": 0,
                "plan": {"kind": "unstructured"},
            }]),
            context=context,
            issued_at=dt.datetime(2026, 8, 13, 0, 0, tzinfo=dt.timezone.utc),
        )
        apply_decision(
            state_dir,
            context=context,
            after=projection["after_plan"],
            event=projection["decision_event"],
        )

        proposal_path = root / "withdrawal.json"
        approval_path = root / "withdrawal-approval.json"
        receipt_path = root / "withdrawal-receipt.json"
        credentials = IntervalsCredentials(api_key="fake", athlete_id="i42")
        with (
            mock.patch("garmin_coach_loop.cli.resolve_credentials", return_value=credentials),
            mock.patch("garmin_coach_loop.cli.IntervalsTransport", return_value=transport),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(0, cli_main([
                "prepare-withdrawal", "--state-dir", str(state_dir),
                "--session", "run-quality-01", "--out", str(proposal_path),
            ]))
            self.assertEqual(0, cli_main([
                "approve-withdrawal", "--proposal", str(proposal_path),
                "--approved-by", "fixture-athlete", "--out", str(approval_path),
            ]))
            self.assertEqual(0, cli_main([
                "withdraw-delivery", "--state-dir", str(state_dir),
                "--proposal", str(proposal_path), "--approval", str(approval_path),
                "--receipt-out", str(receipt_path), "--today", "2026-08-13",
            ]))

        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual("passed", receipt["status"])
        self.assertEqual([delivered_id], transport.deleted)
        self.assertEqual([], transport.events)
        session = next(
            item
            for item in read_current_plan(state_dir)["current_plan"]["week"]["sessions"]
            if item["session_id"] == "run-quality-01"
        )
        self.assertNotIn("superseded_external_id", session["execution"])


class SupersededDeliveryTests(unittest.TestCase):
    """The calendar and the plan may diverge, but never silently."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state_dir = Path(self.temporary.name) / "state"
        self.plan = plan_fixture()
        init_store(self.state_dir, self.plan)
        self.transport = FakeTransport()
        self.session_id = "run-quality-01"
        proposal_set, approval = _confirmed_set(self.plan, [self.session_id])
        install_readback_builder(self.transport, proposal_set["items"])
        deliver_approved_set(
            self.state_dir,
            proposal_set,
            approval,
            transport=self.transport,
            now=BOUNDARY_NOW,
        )
        self.owned_external_id = proposal_set["items"][0]["owned_external_id"]

    def current(self) -> dict[str, Any]:
        return read_current_plan(self.state_dir)["current_plan"]

    def session(self, plan: dict[str, Any] | None = None) -> dict[str, Any]:
        sessions = (plan or self.current())["week"]["sessions"]
        return next(item for item in sessions if item["session_id"] == self.session_id)

    def change(self, operation: dict[str, Any]) -> dict[str, Any]:
        """Run one real coaching change through the same path the gateway uses."""
        before = self.current()
        context = load("coach-context-day-4.json")
        # The context has to project the plan the change is made against, which by now
        # carries the recorded delivery.
        context["goal_context"] = _expected_goal_context(before)
        context["athlete_baseline"] = _expected_context_baseline(before)
        context["current_calendar"] = _expected_current_calendar(before)
        projection = project_change_request(
            before,
            coaching_request(sessions=[operation]),
            context=context,
            issued_at=dt.datetime(2026, 8, 13, 0, 0, tzinfo=dt.timezone.utc),
        )
        apply_decision(
            self.state_dir,
            context=context,
            after=projection["after_plan"],
            event=projection["decision_event"],
        )
        return self.current()

    def test_a_change_records_the_event_it_superseded(self):
        delivered_event_id = self.session()["execution"]["external_id"]
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        execution = self.session()["execution"]
        self.assertEqual("not_published", execution["delivery_state"])
        self.assertIsNone(execution["external_id"])
        # The event still exists on Intervals, so the plan says so.
        self.assertEqual(delivered_event_id, execution["superseded_external_id"])
        self.assertEqual(1, len(self.transport.events))

    def test_republishing_a_moved_session_leaves_exactly_one_event_on_the_new_date(self):
        delivered_event_id = self.session()["execution"]["external_id"]
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        proposal_set, approval = _confirmed_set(self.current(), [self.session_id])
        install_readback_builder(self.transport, proposal_set["items"])
        deliver_approved_set(
            self.state_dir, proposal_set, approval, transport=self.transport, now=BOUNDARY_NOW
        )

        owned = [
            event for event in self.transport.events
            if event.get("external_id") == self.owned_external_id
        ]
        self.assertEqual(1, len(owned))
        self.assertEqual("2026-08-15", str(owned[0]["start_date_local"])[:10])
        self.assertEqual(delivered_event_id, str(owned[0]["id"]))
        execution = self.session()["execution"]
        self.assertEqual("intervals_accepted", execution["delivery_state"])
        # The replacement overwrote the very event that was superseded, so nothing is
        # outstanding any more.
        self.assertNotIn("superseded_external_id", execution)

    def _withdraw(self, **kwargs: Any) -> dict[str, Any]:
        return self._bind_withdrawal(**kwargs)()

    def _bind_withdrawal(self, **kwargs: Any) -> Callable[[], dict[str, Any]]:
        """One confirmed withdrawal, callable more than once.

        A retry re-sends the set the athlete confirmed rather than preparing a new one --
        which is also the only way to retry, since a proposal carries its own creation
        time and a fresh one would not hash to what is bound.
        """
        proposal_set = prepare_withdrawal_set(
            self.current(), [self.session_id], read_event=self.transport.find_event
        )
        approval = approve_withdrawal_set(proposal_set, approved_by="fixture-athlete")
        today = kwargs.pop("today", "2026-08-13")
        return lambda: withdraw_approved_set(
            self.state_dir,
            proposal_set,
            approval,
            transport=self.transport,
            now=BOUNDARY_NOW,
            today=today,
            **kwargs,
        )

    def test_a_session_that_can_no_longer_be_published_is_withdrawn_after_confirmation(self):
        self.change({
            "operation": "replace",
            "session_id": self.session_id,
            "sport": "rest",
            "purpose": "完全休息",
            "adaptation": "recovery",
            "cost": "easy",
            "planned_minutes": 0,
            "plan": {"kind": "unstructured"},
        })
        # Nothing publishable can replace the old event, which is what made this
        # unrecoverable before: prepare-delivery refuses.
        with self.assertRaises(DeliveryError):
            prepare_delivery_set(self.current(), [self.session_id])

        superseded = self.session()["execution"]["superseded_external_id"]
        result = self._withdraw()

        self.assertEqual("passed", result["status"])
        self.assertEqual([superseded], self.transport.deleted)
        self.assertEqual([], self.transport.events)
        self.assertNotIn("superseded_external_id", self.session()["execution"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_a_delete_whose_confirmation_fails_stays_recoverable(self):
        # archived issue #121's third case: the event may be gone and the product cannot prove it.
        # The delete happened, so the reservation must survive the failure that follows.
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        superseded = self.session()["execution"]["superseded_external_id"]
        # One confirmed withdrawal, run twice: the retry is the same approved set, exactly
        # as it is for a delivery.
        retry = self._bind_withdrawal()
        confirmations = {"count": 0}
        original = self.transport.find_event

        def fail_the_confirmation(event_id: str) -> dict[str, Any] | None:
            confirmations["count"] += 1
            if confirmations["count"] == 2:
                raise DeliveryError("Intervals GET failed: connection reset")
            return original(event_id)

        self.transport.find_event = fail_the_confirmation  # type: ignore[method-assign]
        with self.assertRaises(DeliveryError) as blocked:
            retry()

        self.assertIn("stays open", str(blocked.exception))
        # The control for the auth sentence above: a provider that simply stopped
        # answering is not a credential to repair, and advice to reconnect would send the
        # athlete to re-consent a connection that is working.
        self.assertIn("retry this same approved set", str(blocked.exception))
        self.assertNotIn("reconnect Intervals", str(blocked.exception))
        self.assertNotIn("do not prepare a new delivery set", str(blocked.exception))
        self.assertEqual([superseded], self.transport.deleted)
        attempt = pending_delivery_attempt(self.state_dir)
        # What direction this reservation is, recorded by the run that opened it. A
        # withdrawal that says "delivery" is one a later conversation is invited to
        # resume by attempt id -- and resuming a withdrawal is the one thing the route
        # refuses, because recording one drops the superseded event id the set was
        # derived from. Nothing else in the store can tell the two apart afterwards.
        self.assertEqual("withdrawal", attempt["kind"])
        outstanding = unresolved_delivery_operations(attempt)
        self.assertEqual("delete", outstanding[0]["operation"])
        self.assertEqual("mutated_unverified", outstanding[0]["state"])
        self.assertEqual(superseded, outstanding[0]["external_id"])
        # The plan still says the event is outstanding, and stays fenced until it is not.
        self.assertEqual(superseded, self.session()["execution"]["superseded_external_id"])
        with self.assertRaises(StateStoreError):
            self.change({
                "operation": "move",
                "session_id": self.session_id,
                "scheduled_date": "2026-08-16",
            })

        # The retry asks Intervals again, finds the event already gone, and records it --
        # without a second delete.
        self.transport.find_event = original  # type: ignore[method-assign]
        result = retry()

        self.assertEqual("passed", result["status"])
        self.assertEqual([superseded], self.transport.deleted)
        self.assertNotIn("superseded_external_id", self.session()["execution"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_a_withdrawal_interrupted_after_recording_recovers_by_itself(self):
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        self._withdraw()
        # The reservation outlived the run that recorded its result -- the shape a crash
        # between the commit and the release leaves behind. The plan already says the
        # superseded event is gone, so reconciliation settles it without asking Intervals.
        proposal_set = prepare_delivery_set(self.current(), [self.session_id])
        attempt = open_delivery_attempt(
            self.state_dir,
            kind="withdrawal",
            plan_id=proposal_set["plan_id"],
            plan_version=proposal_set["plan_version"],
            proposal_hash="a-stale-withdrawal",
            operations=[
                {
                    "session_id": self.session_id,
                    "operation": "delete",
                    "owned_external_id": "gcl:stale",
                    "scheduled_date": "2026-08-15",
                }
            ],
        )
        record_delivery_attempt_operation(
            self.state_dir,
            attempt_id=attempt["attempt_id"],
            session_id=self.session_id,
            state="verified",
            external_id="129007775",
            result={"withdrawal": {"session_id": self.session_id}},
        )
        stale = pending_delivery_attempt(self.state_dir)

        settled = _reconcile_attempt(self.state_dir, stale)

        self.assertEqual(
            ["recorded"], [item["state"] for item in settled["operations"]]
        )

    def test_a_withdrawal_retried_after_its_commit_reports_the_success(self):
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        superseded = self.session()["execution"]["superseded_external_id"]
        # The retry is the same confirmed withdrawal. Re-preparing one is not possible:
        # the plan already stopped holding the superseded event when the commit landed.
        retry = self._bind_withdrawal()
        with mock.patch(
            "garmin_coach_loop.delivery.close_delivery_attempt",
            side_effect=RuntimeError("the process died before the release"),
        ):
            with self.assertRaises(RuntimeError):
                retry()
        self.assertIsNotNone(pending_delivery_attempt(self.state_dir))

        result = retry()

        self.assertEqual("passed", result["status"])
        self.assertFalse(result["attempt_open"])
        # One delete, not two, and the plan already agreed before the retry ran.
        self.assertEqual([superseded], self.transport.deleted)
        self.assertTrue(result["state_update"]["idempotent_replay"])
        self.assertIsNone(pending_delivery_attempt(self.state_dir))

    def test_a_withdrawal_never_touches_an_event_this_product_does_not_own(self):
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        someone_elses = {
            "id": "555001",
            "external_id": "strava:not-ours",
            "start_date_local": "2026-08-15T00:00:00",
            "category": "WORKOUT",
        }
        self.transport.events.append(someone_elses)
        self._withdraw()
        self.assertEqual([someone_elses], self.transport.events)

    def test_two_events_carrying_the_owned_marker_are_refused_rather_than_guessed_between(self):
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        duplicate = copy.deepcopy(self.transport.events[0])
        duplicate["id"] = "999999"
        duplicate["start_date_local"] = "2026-08-16T00:00:00"
        self.transport.events.append(duplicate)
        with self.assertRaises(DeliveryError) as blocked:
            self._withdraw()
        self.assertIn("multiple Intervals events", str(blocked.exception))
        self.assertEqual([], self.transport.deleted)

    def test_a_past_day_s_record_is_not_deleted_by_editing_a_future_plan(self):
        # The session moves forward; the event it superseded stays on the day it was
        # delivered for. What is being deleted is that event, so its date decides -- the
        # session's own date is the new one and would wave this through.
        delivered_day = self.session()["scheduled_date"]
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        self.assertEqual(
            delivered_day, str(self.transport.events[0]["start_date_local"])[:10]
        )

        with self.assertRaises(DeliveryError) as blocked:
            self._withdraw(today="2026-08-14")

        self.assertIn("has passed", str(blocked.exception))
        self.assertIn(delivered_day, str(blocked.exception))
        self.assertEqual([], self.transport.deleted)
        self.assertEqual(1, len(self.transport.events))

    def preview(self) -> dict[str, Any]:
        """The one item an athlete would be asked to confirm."""
        return prepare_withdrawal_set(
            self.current(), [self.session_id], read_event=self.transport.find_event
        )["items"][0]

    def test_the_preview_carries_the_event_being_removed_not_the_session_that_moved(self):
        """What the athlete is shown has to be the thing that disappears.

        After a move the session sits on its new day while the superseded event stays on
        the day it was delivered for. The preview used to put the session's date beside
        the event's id, so an athlete confirming the removal of "Saturday" was deleting
        Thursday's entry.
        """
        delivered_day = self.session()["scheduled_date"]
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })

        item = self.preview()

        self.assertEqual("2026-08-15", item["scheduled_date"])
        observed = item["observed_event"]
        self.assertTrue(observed["present"])
        self.assertEqual(delivered_day, observed["scheduled_date"])
        self.assertEqual(self.transport.events[0]["name"], observed["name"])
        self.assertEqual(str(self.transport.events[0]["id"]), observed["event_id"])

    def test_a_session_that_did_not_move_previews_the_day_it_is_still_on(self):
        """The control: the common case reads the same as it always did."""
        self.change({
            "operation": "replace",
            "session_id": self.session_id,
            "sport": "rest",
            "purpose": "完全休息",
            "adaptation": "recovery",
            "cost": "easy",
            "planned_minutes": 0,
            "plan": {"kind": "unstructured"},
        })

        item = self.preview()

        self.assertEqual(item["scheduled_date"], item["observed_event"]["scheduled_date"])
        self.assertTrue(item["observed_event"]["present"])

    def test_an_event_edited_between_the_preview_and_the_confirmation_is_not_deleted(self):
        """A yes covers the entry the athlete read, not whatever stands there later.

        Between preview and confirmation the entry can be renamed, moved or rewritten --
        in the Intervals UI, or by another client. Deleting on the strength of the older
        description would remove something nobody was shown.
        """
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        withdraw = self._bind_withdrawal()
        self.transport.events[0]["name"] = "改名之後的日曆項目"

        with self.assertRaises(DeliveryError) as refused:
            withdraw()

        self.assertIn("has changed since", str(refused.exception))
        self.assertEqual([], self.transport.deleted)
        self.assertEqual(1, len(self.transport.events))

    def test_an_event_that_disappeared_after_the_preview_still_converges(self):
        """The one difference that is not a refusal: it is the outcome, already true."""
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        withdraw = self._bind_withdrawal()
        self.transport.events = []

        receipt = withdraw()

        self.assertEqual("passed", receipt["status"])
        self.assertEqual([], self.transport.deleted)
        self.assertNotIn("superseded_external_id", self.session()["execution"])

    def test_an_id_that_now_names_an_event_this_product_does_not_own_is_never_previewed(self):
        """Refused at the preview, so no version of this confirmation can be given.

        The id is recorded in the athlete's own PlanState. One that now names somebody
        else's entry means the record and the calendar disagree about what it points at,
        which is not a thing to ask an athlete to approve the deletion of.
        """
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        self.transport.events[0]["external_id"] = "not-a-marker-this-product-wrote"

        with self.assertRaises(DeliveryError) as refused:
            self.preview()

        self.assertIn("not the product-owned event", str(refused.exception))
        self.assertEqual([], self.transport.deleted)

    def test_absence_is_only_ever_the_provider_saying_this_event_is_gone(self):
        # A list that comes back empty is also what a provider returns when it cannot
        # answer. Recording that as "withdrawn" would tell the athlete their calendar
        # matches the plan while the superseded workout is still on their watch.
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        superseded = self.session()["execution"]["superseded_external_id"]
        hidden = [event for event in self.transport.events]
        self.transport.events = []          # the range read answers nothing...
        self.transport.readbacks.pop(superseded, None)

        def still_there(event_id: str) -> dict[str, Any] | None:
            return next(
                (event for event in hidden if str(event.get("id")) == str(event_id)), None
            )

        self.transport.find_event = still_there  # type: ignore[method-assign]

        with self.assertRaises(DeliveryError) as blocked:
            self._withdraw()

        # The empty list decides nothing: the event id is looked up directly, and while
        # the provider still reports it, no withdrawal is recorded.
        self.assertIn("still holds", str(blocked.exception))
        self.assertEqual(
            superseded, self.session()["execution"].get("superseded_external_id")
        )

    def test_a_tampered_withdrawal_commit_is_caught_when_the_store_is_reopened(self):
        # The write path holds a withdrawal to one narrow mutation. Replay has to hold it
        # to the same one, or the fence only exists for as long as the process that wrote
        # the commit -- which is what `doctor-store` re-reading all of history is for.
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        self._withdraw()
        self.assertEqual("passed", doctor_store(self.state_dir)["status"])

        commits = sorted((self.state_dir / "commits").iterdir())
        withdrawal_commit = commits[-1]
        plan = json.loads((withdrawal_commit / "plan.json").read_text(encoding="utf-8"))
        session = next(
            item for item in plan["week"]["sessions"] if item["session_id"] == self.session_id
        )
        # A change no withdrawal may make, smuggled into a commit that claims to be one.
        session["planned_minutes"] = session["planned_minutes"] + 5
        (withdrawal_commit / "plan.json").write_text(
            json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        receipt = json.loads((withdrawal_commit / "receipt.json").read_text(encoding="utf-8"))
        receipt["plan_hash"] = canonical_hash(plan)
        receipt.pop("receipt_hash")
        receipt["receipt_hash"] = canonical_hash(receipt)
        (withdrawal_commit / "receipt.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        report = doctor_store(self.state_dir)

        self.assertEqual("blocked", report["status"])
        self.assertTrue(
            any("withdrawal event must not change session field" in error for error in report["errors"]),
            report["errors"],
        )

    def test_an_event_already_gone_from_the_calendar_still_records_cleanly(self):
        self.change({
            "operation": "move",
            "session_id": self.session_id,
            "scheduled_date": "2026-08-15",
        })
        # The athlete deleted it in Intervals themselves.
        self.transport.events = []
        result = self._withdraw()
        self.assertEqual("passed", result["status"])
        self.assertEqual([], self.transport.deleted)
        self.assertNotIn("superseded_external_id", self.session()["execution"])


if __name__ == "__main__":
    unittest.main()
