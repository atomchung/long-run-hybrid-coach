"""Model-facing planning reads through both products, including sparse returns."""

import copy
import datetime as dt
import json
import unittest
from dataclasses import replace

from evals.ab import continuity_replay as trial
from garmin_coach_loop.context_core import _recorded_rhythm
from garmin_coach_loop.context_view import _column_rows, _rhythm_facts
from garmin_coach_loop.mcp_transport import client_result_characters, model_facing_read_payload
from garmin_coach_loop.store import read_current_plan
from tests import coach_session_scenarios as fixtures
from test_gateway import TOKEN_A
import test_mcp_sdk_transport as wire


class PlanningEvidenceTests(unittest.TestCase):
    def test_disjoint_weekdays_survive_the_detail_cut_and_read_only_projection(self):
        for case, weekday in (("regular", "Mon"), ("shifted", "Thu")):
            source, _ = trial.snapshot(case)
            before = copy.deepcopy(source)
            public = model_facing_read_payload("state", source)
            self.assertEqual(before, source)
            self.assertEqual(public, model_facing_read_payload("session", source))
            self.assertEqual(source["plan_state"], public["plan_state"])
            self.assertEqual(source["context"]["unknowns"], public["context"]["unknowns"])
            context = public["context"]
            rhythm = context["weekly_training"]["recorded_rhythm"]
            maxima = rhythm["weekly_longest_recorded_runs"]["rows"]
            self.assertEqual([weekday] * 4, [row[1] for row in maxima])
            self.assertIn("13 days" if case == "regular" else "10 days",
                          context["observed_rhythm"][-1])
            self.assertLess(maxima[0][0], context["review_frame"]["detail_horizon_start"])
            self.assertEqual(4, len(rhythm["strength_dates_by_recorded_title"]["legs"]))
            # Compare with the same public envelope and facts before the index.
            del before["context"]["weekly_training"]["recorded_rhythm"]
            for key in ("api_version", "generated_at", "context_id"):
                before.pop(key, None)
            baseline = len(json.dumps(before, ensure_ascii=False))
            self.assertLess(client_result_characters(public), baseline - 3000)

    def test_ties_missing_time_partial_window_and_consecutive_days(self):
        today = dt.date(2026, 8, 17)
        rows = [dict(date=(today - dt.timedelta(days=i)).isoformat(), sport="running",
                     activity_id=str(i), duration_minutes=minutes)
                for i, minutes in ((-1, 99), (1, 40), (2, 40), (3, None), (5, 90))]
        rhythm = _recorded_rhythm(rows, today - dt.timedelta(days=4), today)
        self.assertEqual([2, 1], [r[-1] for r in rhythm["weekly_longest_recorded_runs"]["rows"]])
        self.assertEqual(["2026-08-14"], rhythm["run_dates_without_duration"])
        self.assertEqual(3, rhythm["consecutive_recorded_run_days_before_today"])
        self.assertEqual({}, _recorded_rhythm([], today, today))

    def test_gaps_cover_this_week_and_early_planning_inside_the_cycle_only(self):
        for key, dates in (
            ("friday", ("today 2026-08-14", "this week through 2026-08-16", "next Mon 2026-08-17")),
            ("return", ("today 2026-08-27", "this week through 2026-08-30", "next Mon 2026-08-31")),
            ("end", ("today 2026-09-06",)),
        ):
            public = model_facing_read_payload("state", trial.snapshot(key)[0])
            gaps = public["context"]["observed_rhythm"][-1]
            for label in dates:
                self.assertIn(label, gaps)
            self.assertNotIn("2026-09-07", gaps)
            self.assertNotIn("2026-09-13", gaps)

    def test_untimed_week_and_conditional_streak_do_not_claim_a_run_today(self):
        today = dt.date(2026, 8, 17)
        for ran_today in (False, True):
            rows = [dict(date=(today - dt.timedelta(days=i)).isoformat(), sport="running",
                         activity_id=str(i), duration_minutes=40 if i == 8 else None)
                    for i in ([8, 1, 0] if ran_today else [8, 1])]
            rhythm = _recorded_rhythm(rows, today - dt.timedelta(days=14), today)
            facts = _rhythm_facts({"weekly_training": {"recorded_rhythm": rhythm},
                                   "review_frame": {"week_end": "2026-08-23"}}, today)
            self.assertIn("If today is also a running day", facts[0])
            self.assertIn("1 of 1 full calendar weeks with timed runs", facts[1])
            self.assertIn("timed", facts[-1])
            self.assertIn("2026-08-16", facts[-1])
            self.assertIn("unknown duration", facts[-1])
            self.assertIn("2026-08-09, 40 min", facts[-1])
            self.assertEqual(ran_today, today.isoformat() in rhythm["run_dates_without_duration"])

    def test_partial_week_does_not_replace_last_full_week_maximum(self):
        today = dt.date(2026, 8, 19)
        rows = [dict(date=day, activity_id=day, sport="running", duration_minutes=minutes)
                for day, minutes in (("2026-08-09", 72), ("2026-08-16", 90), ("2026-08-18", 30))]
        rhythm = _recorded_rhythm(rows, dt.date(2026, 8, 8), today)
        facts = _rhythm_facts({"weekly_training": {"recorded_rhythm": rhythm},
                               "review_frame": {"week_end": "2026-08-23"}}, today)
        self.assertIn("2026-08-09, 2026-08-18", " ".join(facts))
        self.assertIn("2026-08-16, 90 min", facts[-1])
        self.assertIn("today 2026-08-19 = 3 days", facts[-1])

    def test_full_read_and_non_planning_reads_keep_their_shape(self):
        before, _ = trial.snapshot("regular")
        before.pop("evidence_index")
        self.assertEqual(before["context"], model_facing_read_payload("state", before)["context"])
        for groups in ([], ["today"], ["strength"]):
            before["evidence_index"] = {"loaded": groups}
            projected = model_facing_read_payload("state", before)
            self.assertEqual(before["context"], projected["context"])

    def test_sources_before_the_first_weekly_total_survive_planning_reads(self):
        scenario = next(s for s in fixtures.scenarios() if s.name.startswith("17_"))

        def configure(fake):
            scenario.configure_fake(fake)
            for key, day, source in [
                ("early", "2026-07-22", {"source": "GARMIN_CONNECT"}),
                ("tie", "2026-07-22", {"source": "UPLOAD", "device_name": "Polar"}),
                ("unknown", "2026-07-23", {}),
                ("covered", "2026-07-29", {"device_name": "Garmin test"}),
            ]:
                run = fixtures.activity_row(key, day, minutes=60, distance_m=7200, avg_speed=2, hr=138)
                fake.activities.append({**run, **source})

        for group in ("week", "cycle"):
            response, error, _ = fixtures.run_response(replace(
                scenario, configure_fake=configure, body={**scenario.body, "read": [group]},
            ))
            self.assertIsNone(error)
            for kind in ("state", "session"):
                ctx = model_facing_read_payload(kind, response)["context"]
                weekly = ctx["weekly_training"]
                self.assertEqual("2026-07-27", weekly["window_start"])
                self.assertEqual([["2026-07-27", "running", 1]], weekly["garmin_rows"])
                sources = weekly["recorded_rhythm"]["unaggregated_sources"]
                self.assertEqual({
                    "intervals:early": {"source": "GARMIN_CONNECT"},
                    "intervals:tie": {"source": "UPLOAD", "device": "Polar"},
                }, {r["activity_id"]: r["recorded_by"] for r in sources})

    def test_partial_sources_cover_untimed_runs_and_named_strength_only(self):
        today = dt.date(2026, 8, 17)
        rows = [dict(date="2026-08-06", sport=sport, activity_id=key, duration_minutes=minutes,
                     session_label=label, recorded_by={"device": "Garmin test"})
                for key, sport, minutes, label in (
                    ("untimed", "running", None, None), ("long", "running", 60, None),
                    ("short", "running", 20, None), ("lift", "strength", 30, "Legs"),
                    ("unnamed", "strength", 30, None), ("swim", "swimming", 30, None))]
        rhythm = _recorded_rhythm(rows, dt.date(2026, 8, 5), today,
                                  totals_from="2026-08-10")
        by_id = {r["activity_id"]: r for r in rhythm["unaggregated_sources"]}
        self.assertEqual({"untimed", "long", "lift"}, set(by_id))
        self.assertEqual("Legs", by_id["lift"]["session_label"])
        self.assertEqual("2026-08-06", by_id["untimed"]["date"])
        self.assertEqual({"device": "Garmin test"}, by_id["lift"]["recorded_by"])

    def test_streak_source_survives_even_for_a_shorter_run(self):
        today = dt.date(2026, 8, 10)
        rows = [dict(date=f"2026-08-0{i}", sport="running", activity_id=str(i),
                     duration_minutes=60 if i == 8 else 20, recorded_by={"source": "GARMIN_CONNECT"})
                for i in (6, 8, 9)]
        rhythm = _recorded_rhythm(rows, dt.date(2026, 8, 6), today, totals_from="2026-08-10")
        self.assertEqual(2, rhythm["consecutive_recorded_run_days_before_today"])
        self.assertEqual(["8", "9"], [row["activity_id"] for row in rhythm["unaggregated_sources"]])

    def test_untimed_runs_are_visible_even_without_a_comparison(self):
        today = dt.date(2026, 8, 17)
        for rows in (["2026-08-15"], ["2026-08-15", "2026-08-15"]):
            facts = _rhythm_facts({"weekly_training": {"recorded_rhythm": {
                "run_dates_without_duration": rows,
            }}}, today)
            self.assertEqual(1, facts[0].count("2026-08-15"))
            self.assertNotIn("Calendar gaps", facts[0])

    def test_table_preserves_missing_null_and_literal_values(self):
        rows = [{"a": 1, "long_field_name": None} for _ in range(8)] + [{"a": 2}]
        table = _column_rows(rows)
        self.assertEqual([1, None], table["rows"][0])
        self.assertEqual([2, "<absent>"], table["rows"][-1])
        rows.append({"a": "<absent>"})
        self.assertEqual(rows, _column_rows(rows))

    def test_reference_requires_unique_identity_and_equal_evidence(self):
        original, _ = trial.snapshot("regular")
        first = original["context"]["cycle_sessions"][0]

        def projected():
            rows = model_facing_read_payload("state", original)["context"]["cycle_sessions"]
            return rows["rows"][0][rows["row_fields"].index("activity")]

        identity = first["activity"]["activity_id"]
        self.assertEqual({"ref_activity_id": identity}, projected())
        recent = original["context"]["recent_actuals"]
        row = next(a for a in recent if a["activity_id"] == identity)
        recent.append(row)
        self.assertEqual(first["activity"], projected())
        recent.pop()
        first["activity"]["average_hr"] = 111
        self.assertEqual(first["activity"], projected())


class SparseReturns(wire.EraTestCase):
    def setUp(self):
        wire.McpTestCase.setUp(self)
        self.owner_id = self.seed_owner(TOKEN_A, plan=trial._plan())
        self.state_dir = self.owner_dir(self.owner_id)

    def test_same_owner_across_four_visits_and_a_cycle_boundary(self):
        stored = read_current_plan(self.state_dir)
        for day, era, remaining in ((1, "legacy", (7, 28)), (8, "modern", (7, 21)),
                                    (18, "legacy", (4, 11)), (28, "modern", (1, 1)),
                                    (29, "legacy", None)):
            self.now = dt.datetime(2026, 8, 10, 12, tzinfo=dt.timezone.utc) + dt.timedelta(days=day - 1)
            self.fake.activities = fixtures._menu_activities(tuple(
                row for row in fixtures._MENU_WEEK if row[1] < self.now.date().isoformat()
            ))
            result = self.call(era, "getCoachState", {"read": ["today", "week"]})
            payload = self.tool_payload(result)
            self.assertEqual(payload, result["structuredContent"])
            self.assertEqual(client_result_characters(payload), len(result["content"][0]["text"]))
            frame = payload["context"]["review_frame"]
            self.assertEqual(day, frame["cycle_day"])
            self.assertEqual(None if not remaining else {
                "this_week_in_cycle": remaining[0], "cycle": remaining[1],
            }, frame.get("calendar_days_left_including_today"))
            self.assertEqual(stored, read_current_plan(self.state_dir))
            self.assertEqual(3, len(payload["plan_state"]["current_plan"]["cycle"]["outlook"]))
            if day == 8:
                ctx = payload["context"]
                self.assertEqual(2, ctx["weekly_training"]["recorded_rhythm"][
                    "consecutive_recorded_run_days_before_today"])
                expanded = self.tool_payload(self.call(era, "readCoachEvidence", {
                    "context_id": ctx["context_id"], "read": ["week"],
                }))
                self.assertIsInstance(expanded["evidence"]["cycle_sessions"], list)


class TrainingSparseReturns(SparseReturns):
    deployment_product = "training"
