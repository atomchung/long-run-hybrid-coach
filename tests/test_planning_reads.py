"""The planning reads across the cycle boundary (issue #575).

Three properties are held here:

- the chain is read across cycles by ``(cycle start, session id)``, so a later cycle
  reusing an id does not hide the earlier session, and the activity a committed decision
  attached is read back -- from the structured evidence row, or from the trigger
  sentence of an event written before that row existed;
- **writes stay in the current cycle**: an earlier cycle's session is a record, read
  for display. Reconciliation never attaches an activity to it, so nothing can write a
  completion against it, and a reused id cannot route an old activity onto this week;
- a read of today alone carries the newest structured run's repetitions, and the
  planning reads carry all of them, each once.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from garmin_coach_loop import context_view
from garmin_coach_loop.context_core import earlier_cycle_attachments
from garmin_coach_loop.reconcile import apply_reconciliation, build_reconcile_bundle
from garmin_coach_loop.store import (
    RECONCILE_TRIGGER,
    _recorded_attachment,
    doctor_store,
    init_store,
    recent_chain_sessions,
)
from tests import coach_session_scenarios as scenarios
from tests.test_reconcile import make_context, make_plan, matched_actual


def _write_commit(root: Path, name: str, plan: dict, event: dict | None = None) -> None:
    commit = root / "commits" / name
    commit.mkdir(parents=True)
    (commit / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    if event is not None:
        (commit / "event.json").write_text(json.dumps(event), encoding="utf-8")


def _plan(cycle_start: str, week_start: str, sessions: list[dict]) -> dict:
    return {"cycle": {"start": cycle_start}, "week": {"start": week_start, "sessions": sessions}}


def _session(session_id: str, day: str, sport: str = "running") -> dict:
    return {"session_id": session_id, "scheduled_date": day, "sport": sport}


class ChainReadTests(unittest.TestCase):
    def test_a_reused_session_id_does_not_hide_the_earlier_cycles_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_commit(root, "00000001-a", _plan("2026-08-10", "2026-08-24", [_session("run-quality-01", "2026-08-27")]))
            _write_commit(root, "00000002-b", _plan("2026-09-07", "2026-09-07", [_session("run-quality-01", "2026-09-10")]))

            entries = recent_chain_sessions(root, since="2026-08-01", before="2026-09-12")

        self.assertEqual(
            [("2026-08-10", "2026-08-27"), ("2026-09-07", "2026-09-10")],
            [(e["cycle_start"], e["session"]["scheduled_date"]) for e in entries],
        )

    def test_the_recorded_attachment_is_read_from_structure_or_from_the_trigger(self):
        structured = {
            "session_id": "run-quality-01",
            "reason_codes": ["planned_actual_reconciled"],
            "evidence": [{"field": "recent_actuals.run-quality-01.intervals:i-1", "observation": "x"}],
            "trigger": "matched activity intervals:i-OTHER completed actionable session run-quality-01",
        }
        legacy = {
            "session_id": "run-quality-01",
            "reason_codes": ["planned_actual_reconciled"],
            "evidence": [{"field": "recent_actuals.run-quality-01", "observation": "x"}],
            "trigger": "matched activity intervals:i-2 completed actionable session run-quality-01",
        }
        confirmed = {
            "session_id": "run-quality-01",
            "reason_codes": ["athlete_confirmed_activity_match"],
            "evidence": [{"field": "athlete_confirmation.run-quality-01.intervals:i-3", "observation": "athlete:"}],
        }

        self.assertEqual(("run-quality-01", "intervals:i-1", "reconciliation"), _recorded_attachment(structured))
        self.assertEqual(("run-quality-01", "intervals:i-2", "reconciliation"), _recorded_attachment(legacy))
        self.assertEqual(("run-quality-01", "intervals:i-3", "athlete_confirmation"), _recorded_attachment(confirmed))
        self.assertIsNone(_recorded_attachment({"session_id": "x", "reason_codes": ["adjust"], "evidence": []}))

    def test_the_trigger_pattern_is_the_sentence_reconciliation_writes(self):
        """Pinned: events written before the structured row are read by this pattern."""
        plan = make_plan()
        context = make_context()
        actual = matched_actual("run-quality-01", date="2026-08-13")
        _, event = build_reconcile_bundle(
            plan, {"session_id": "run-quality-01", "actual": actual}, context,
            created_at="2026-08-13T21:00:00+00:00",
        )

        match = RECONCILE_TRIGGER.match(event["trigger"])
        self.assertIsNotNone(match)
        self.assertEqual((actual["activity_id"], "run-quality-01"), match.groups())
        self.assertIn(
            f"recent_actuals.run-quality-01.{actual['activity_id']}",
            [item["field"] for item in event["evidence"]],
        )

    def test_a_store_holding_the_structured_row_still_passes_doctor_store(self):
        """The new evidence row needs no validator change: the whole history revalidates."""
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            init_store(state_dir, make_plan())
            context = make_context()
            context["recent_actuals"].append(matched_actual("run-quality-01", date="2026-08-13"))

            report = apply_reconciliation(state_dir, context)
            self.assertEqual("passed", report["status"])
            self.assertEqual("passed", doctor_store(state_dir)["status"])

            entries = recent_chain_sessions(state_dir, since="2026-08-01", before="2026-08-20")
            recorded = {e["session"]["session_id"]: e["recorded_activity_id"] for e in entries}
            self.assertEqual(matched_actual("run-quality-01", date="2026-08-13")["activity_id"], recorded["run-quality-01"])


def _actual(activity_id: str, day: str, **extra) -> dict:
    return {
        "activity_id": activity_id, "date": day, "sport": "running", "paired_event_id": None,
        "planned_session_id": None, "match_confidence": "unmatched", "duration_minutes": 40,
        **extra,
    }


def _entry(session_id: str, day: str, recorded: str | None = None) -> dict:
    return {
        "session": {
            "session_id": session_id, "scheduled_date": day, "sport": "running", "planned_minutes": 40,
            "adaptation": "vo2", "body_stress": "lower", "cost": "hard",
            "execution": {"publish_supported": True, "external_id": f"ev-{session_id}", "delivery_state": "intervals_accepted"},
        },
        "cycle_start": "2026-08-10",
        "recorded_activity_id": recorded,
        "recorded_by": "reconciliation" if recorded else None,
    }


class EarlierCycleAttachmentTests(unittest.TestCase):
    def test_what_the_chain_recorded_wins_over_a_match_made_now(self):
        actuals = [_actual("intervals:i-ran", "2026-08-27"), _actual("intervals:i-other", "2026-08-27")]

        found = earlier_cycle_attachments(actuals, [_entry("run-quality-03", "2026-08-27", "intervals:i-ran")])

        actual, source = found[("2026-08-10", "run-quality-03")]
        self.assertEqual(("intervals:i-ran", "recorded", "owned"), (actual["activity_id"], source, actual["match_confidence"]))

    def test_a_session_the_chain_records_nothing_for_is_matched_now_and_says_so(self):
        found = earlier_cycle_attachments([_actual("intervals:i-ran", "2026-08-27")], [_entry("run-quality-03", "2026-08-27")])

        actual, source = found[("2026-08-10", "run-quality-03")]
        self.assertEqual(("intervals:i-ran", "matched_now"), (actual["activity_id"], source))

    def test_a_recorded_run_that_is_not_in_the_read_stays_recorded(self):
        """Deleted, merged or older than the window: the cycle's answer stands, and
        another run that day is not offered in its place."""
        actuals = [_actual("intervals:i-other", "2026-08-27")]

        found = earlier_cycle_attachments(actuals, [_entry("run-quality-03", "2026-08-27", "intervals:i-gone")])

        self.assertEqual((None, "recorded"), found[("2026-08-10", "run-quality-03")])

    def test_a_recorded_run_still_counts_when_the_day_is_judged(self):
        """Two runs that day: the one another session recorded is still one of them, so
        the other session's day does not pass the one-run ownership test."""
        actuals = [_actual("intervals:i-1", "2026-08-27"), _actual("intervals:i-2", "2026-08-27")]
        entries = [_entry("run-quality-03", "2026-08-27", "intervals:i-1"), _entry("run-easy-03", "2026-08-27")]

        found = earlier_cycle_attachments(actuals, entries)

        self.assertNotIn(("2026-08-10", "run-easy-03"), found)

    def test_a_recorded_session_still_counts_among_the_days_prescriptions(self):
        """Two prescriptions that day, one recorded and its run gone: the remaining run is
        not one reading of the day, so it is owned by neither."""
        actuals = [_actual("intervals:i-2", "2026-08-27")]
        entries = [_entry("run-quality-03", "2026-08-27", "intervals:i-gone"), _entry("run-easy-03", "2026-08-27")]

        found = earlier_cycle_attachments(actuals, entries)

        self.assertEqual((None, "recorded"), found[("2026-08-10", "run-quality-03")])
        self.assertNotIn(("2026-08-10", "run-easy-03"), found)

    def test_the_actuals_it_is_handed_are_never_attached(self):
        """Display only: the rows reconciliation reads keep saying unattached."""
        actuals = [_actual("intervals:i-ran", "2026-08-27")]
        before = copy.deepcopy(actuals)

        earlier_cycle_attachments(actuals, [_entry("run-quality-03", "2026-08-27")])
        earlier_cycle_attachments(actuals, [_entry("run-quality-03", "2026-08-27", "intervals:i-ran")])

        self.assertEqual(before, actuals)


def _reused_id_seed(state_dir, plan, now):
    """Scenario 34's store, then a week revision that reuses the previous cycle's id."""
    scenarios.apply_a_new_cycle_after_three_interval_sessions(state_dir, plan, now)
    from garmin_coach_loop.store import status_store

    current = status_store(state_dir)["current_plan"]
    after = copy.deepcopy(current)
    after["version"] += 1
    template = next(s for s in after["week"]["sessions"] if s["session_id"] == "run-easy-06")
    reused = scenarios._repeat_session(template, "run-quality-03", "2026-09-10")
    after["week"]["sessions"].append(reused)
    after["week"]["sessions"].sort(key=lambda s: s["scheduled_date"])
    scenarios._commit_fixture_decision(
        state_dir, current, after, mode="plan_week",
        event_id="fixture-reused-id", created_at="2026-09-08T07:00:00+08:00",
    )


# What an earlier cycle left behind under ids the current week reuses: the athlete
# confirmed run-quality-03's run while that cycle was current, and said run-easy-03 was
# not trained. Read by id alone, either would act on this week's sessions of those names.
_EARLIER_CONFIRMATION = [
    {"session_id": "run-quality-03", "activity_id": "intervals:i-interval-03", "cycle_start": "2026-08-10"}
]
_EARLIER_STATEMENT = {
    "run-easy-03": {"plan_id": "x", "session_id": "run-easy-03", "date": "2026-08-25",
                    "sport": "running", "outcome": "not_trained"},
    # About the earlier cycle's run-quality-03 (08-27), whose id this week reuses (09-10).
    "run-quality-03": {"plan_id": "x", "session_id": "run-quality-03", "date": "2026-08-27",
                       "sport": "running", "outcome": "not_trained"},
}


class WritesStayInTheCurrentCycleTests(unittest.TestCase):
    """The invariant the cross-cycle read rests on (issue #575)."""

    @classmethod
    def setUpClass(cls):
        base = next(s for s in scenarios.scenarios() if s.name.startswith("34_"))
        cls.base = scenarios.run(base)["response"]["context"]
        cls.reused = scenarios.run(dataclasses.replace(base, seed_store=_reused_id_seed))["response"]["context"]
        with mock.patch(
            "garmin_coach_loop.context_builder.confirmed_activity_matches",
            return_value=_EARLIER_CONFIRMATION,
        ), mock.patch(
            "garmin_coach_loop.athlete_evidence.confirmed_session_outcomes",
            return_value=_EARLIER_STATEMENT,
        ):
            cls.stated = scenarios.run(
                dataclasses.replace(base, seed_store=_reused_id_seed)
            )["response"]["context"]

    def test_an_earlier_cycles_rows_say_which_cycle_and_where_their_activity_came_from(self):
        earlier = [r for r in self.base["cycle_sessions"] if r["cycle_start"] != "2026-09-07"]
        quality = [r for r in earlier if r["session_id"].startswith("run-quality")]

        self.assertTrue(quality)
        for row in quality:
            self.assertIsNotNone(row["activity"], row["session_id"])
            self.assertIn(row["activity_source"], {"recorded", "matched_now"})

    def test_reconciliation_never_attaches_an_activity_to_an_earlier_cycles_session(self):
        earlier_ids = {
            r["session_id"] for r in self.base["cycle_sessions"] if r["cycle_start"] != "2026-09-07"
        }
        current_ids = {
            r["session_id"] for r in self.base["cycle_sessions"] if r["cycle_start"] == "2026-09-07"
        }
        for actual in self.base["recent_actuals"]:
            planned = actual.get("planned_session_id")
            if planned is not None:
                self.assertIn(planned, current_ids)
                self.assertNotIn(planned, earlier_ids - current_ids)

    def test_a_reused_id_cannot_route_the_old_activity_onto_this_week(self):
        rows = [r for r in self.reused["cycle_sessions"] if r["session_id"] == "run-quality-03"]
        by_cycle = {r["cycle_start"]: r for r in rows}

        self.assertEqual({"2026-09-07"} | {k for k in by_cycle if k != "2026-09-07"}, set(by_cycle))
        self.assertEqual(2, len(rows))
        self.assertIsNotNone(by_cycle[next(k for k in by_cycle if k != "2026-09-07")]["activity"])
        self.assertIsNone(by_cycle["2026-09-07"]["activity"])
        for actual in self.reused["recent_actuals"]:
            self.assertNotEqual("run-quality-03", actual.get("planned_session_id"))


class EarlierCycleStatementsTests(WritesStayInTheCurrentCycleTests):
    """An earlier cycle's confirmation and statement act only where they were made."""

    def _rows(self, session_id):
        return {r["cycle_start"]: r for r in self.stated["cycle_sessions"] if r["session_id"] == session_id}

    def test_an_earlier_cycles_confirmation_is_not_applied_to_this_weeks_session(self):
        """Applied by id, it would reach this week's run-quality-03: the confirmation
        step would release that session's candidates and name a pair that no longer
        agrees on date -- a gap the athlete never had."""
        current = self._rows("run-quality-03")["2026-09-07"]

        self.assertIsNone(current["activity"])
        self.assertFalse([u for u in self.stated["unknowns"] if u.startswith("activity_match:run-quality-03")])

    def test_an_earlier_cycles_statement_does_not_mark_this_weeks_session_missed(self):
        current = self._rows("run-quality-03")["2026-09-07"]

        self.assertNotEqual("missed", current["match_status"])
        self.assertNotEqual("athlete_confirmed_not_trained", current["activity_evidence"])

    def test_a_statement_is_read_on_the_row_whose_date_it_names(self):
        earlier = self._rows("run-easy-03")["2026-08-10"]

        self.assertEqual("athlete_confirmed_not_trained", earlier["activity_evidence"])
        self.assertEqual("missed", earlier["match_status"])
        self.assertFalse([u for u in self.stated["unknowns"] if u.startswith("current_calendar.run-easy-03")])


class UnknownCycleConfirmationTests(unittest.TestCase):
    """A confirmation whose commit cannot say its cycle is not used in this one.

    The earlier cycle confirmed run-quality-03's run, and this week reuses the id. With
    the cycle unknown, applying the pair would route that run onto this week's session.
    """

    @classmethod
    def setUpClass(cls):
        base = next(s for s in scenarios.scenarios() if s.name.startswith("34_"))
        unknown = [{**_EARLIER_CONFIRMATION[0], "cycle_start": None}]
        with mock.patch(
            "garmin_coach_loop.context_builder.confirmed_activity_matches", return_value=unknown,
        ):
            cls.result = scenarios.run(dataclasses.replace(base, seed_store=_reused_id_seed))

    def test_the_build_completes_and_this_weeks_session_is_untouched(self):
        context = self.result["response"]["context"]
        current = next(
            r for r in context["cycle_sessions"]
            if r["session_id"] == "run-quality-03" and r["cycle_start"] == "2026-09-07"
        )

        self.assertIsNone(self.result["raised"])
        self.assertIsNone(current["activity"])
        self.assertFalse([u for u in context["unknowns"] if u.startswith("activity_match:run-quality-03")])


class ConfirmedPairCycleTests(unittest.TestCase):
    """An athlete-confirmed pair names the cycle it was made in, and a commit that
    cannot say its cycle gives it none rather than failing the build."""

    def _confirmation(self, root: Path, commit: str, plan: dict | None) -> None:
        from garmin_coach_loop.validation import activity_match_event_id

        folder = root / "commits" / commit
        folder.mkdir(parents=True)
        event = {
            "plan_id": "plan-1",
            "session_id": "run-quality-01",
            "event_id": activity_match_event_id("plan-1", "run-quality-01", "intervals:i-1", confirmed=True),
            "evidence": [{"field": "athlete_confirmation.run-quality-01.intervals:i-1", "observation": "x"}],
        }
        (folder / "event.json").write_text(json.dumps(event), encoding="utf-8")
        if plan is not None:
            (folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def _pairs(self, plan: dict | None) -> list[dict]:
        from garmin_coach_loop.reconcile import ATHLETE_CONFIRMED_ACTIVITY_MATCH, confirmed_activity_matches

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._confirmation(root, "00000001-a", plan)
            history = {"revisions": [{"commit": "00000001-a", "reason_codes": [ATHLETE_CONFIRMED_ACTIVITY_MATCH]}]}
            with mock.patch("garmin_coach_loop.reconcile.history_store", return_value=history):
                return confirmed_activity_matches(root, "plan-1")

    def test_the_pair_names_the_cycle_its_commit_was_in(self):
        [pair] = self._pairs(_plan("2026-08-10", "2026-08-24", []))

        self.assertEqual("2026-08-10", pair["cycle_start"])

    def test_a_commit_without_its_plan_keeps_the_pair_with_no_cycle(self):
        [pair] = self._pairs(None)

        self.assertEqual(("intervals:i-1", None), (pair["activity_id"], pair["cycle_start"]))


class RecordedButAbsentTests(unittest.TestCase):
    def test_a_recorded_run_not_in_the_read_is_named_as_unreadable(self):
        from tests.test_step_execution import WINDOW, CREDENTIALS, STEPS, _Provider
        from garmin_coach_loop.source_intervals import fetch_domain

        entry = _entry("run-quality-03", "2026-01-05", "intervals:i-gone")
        entry["session"]["plan"] = {"kind": "time_axis", "steps": STEPS}
        domain = fetch_domain(CREDENTIALS, WINDOW, fetch=_Provider([]), match_pool=[],
                              earlier_sessions=[entry], cycle_start="2026-01-12")

        self.assertEqual([], domain.step_execution["sessions"])
        [named] = domain.step_execution["unreadable"]
        self.assertEqual(("intervals:i-gone", "2026-01-05", "its recorded activity is not in this read"),
                         (named["activity_id"], named["date"], named["reason"]))


class SessionDetailFocusTests(unittest.TestCase):
    def test_a_focus_on_a_stepped_day_returns_its_steps_and_no_second_copy(self):
        from tests.test_context_budget import _heavy_context, AS_OF_DATE

        context = _heavy_context()
        day = AS_OF_DATE.isoformat()
        fields, _ = context_view.group_slice(context, ("session_detail",))
        narrowed, _ = context_view.focus_slice(context, dict(fields), context_view.parse_focus({"dates": [day]}))

        self.assertIn(day, [s["date"] for s in narrowed["step_execution"]["sessions"]])
        # Read by step, the day has no segments: a field with nothing kept is left out.
        segments = narrowed.get("segment_execution", {}).get("activities", [])
        self.assertNotIn(day, [a["date"] for a in segments])


class TodayReadTests(unittest.TestCase):
    def _context(self) -> dict:
        sessions = [{"date": day} for day in ("2026-08-27", "2026-08-20", "2026-08-13")]
        return {"step_execution": {"source": "s", "window_start": "2026-07-31", "window_end": "2026-09-11",
                                         "row_fields": [], "sessions": sessions}}

    def test_a_today_read_carries_the_newest_session_and_names_the_ones_it_left_out(self):
        view, _ = context_view.project_context(self._context(), ("today",))

        self.assertEqual([{"date": "2026-08-27"}], view["step_execution"]["sessions"])
        self.assertEqual(
            [{"activity_id": None, "date": "2026-08-20"}, {"activity_id": None, "date": "2026-08-13"}],
            view["step_execution"]["omitted"],
        )

    def test_a_newer_run_that_could_not_be_read_is_not_hidden_on_a_today_read(self):
        context = self._context()
        context["step_execution"]["unreadable"] = [
            {"activity_id": "intervals:i-new", "date": "2026-09-03", "planned_session_id": "s", "reason": "x"}
        ]

        view, _ = context_view.project_context(context, ("today",))

        self.assertEqual("2026-09-03", view["step_execution"]["unreadable"][0]["date"])

    def test_the_default_read_carries_every_session_once(self):
        view, _ = context_view.project_context(self._context(), ("today", "week"))

        self.assertEqual(3, len(view["step_execution"]["sessions"]))
        self.assertNotIn("omitted", view["step_execution"])

    def test_an_expansion_follows_the_same_rule(self):
        fields, _ = context_view.group_slice(self._context(), ("today",))
        self.assertEqual(1, len(fields["step_execution"]["sessions"]))

        fields, _ = context_view.group_slice(self._context(), ("session_detail",))
        self.assertEqual(3, len(fields["step_execution"]["sessions"]))


if __name__ == "__main__":
    unittest.main()
