"""Checks on evidence, privacy and cost; no model or live client here."""
import copy
from dataclasses import replace
import unittest
from datetime import date

from evals.ab import continuity as view, continuity_replay as trial, harness
from evals.ab.brief_replay import compact_json
from tests import coach_session_scenarios as fixtures

TARGET = date(2026, 8, 17)


class ContinuityTests(unittest.TestCase):
    def test_earlier_weeks_are_real_normalized_observations(self):
        for case, weekday, gaps in (("regular", "Mon", [7, 13]), ("shifted", "Thu", [4, 10])):
            response, rows = trial.snapshot(case)
            before = copy.deepcopy((response, rows))
            result = view.coach_read(response, rows, TARGET)
            self.assertEqual((response, rows), before)
            history = result["context"]["recorded_patterns_not_prescriptions"]
            peaks = history["weekly_longest_observed_by_minutes"]["rows"]
            self.assertEqual([r[1] for r in peaks], [weekday] * 4)
            sources = {r["activity_id"]: r for r in rows}
            for day, _, minutes, km, key, count in peaks:
                self.assertEqual([day, minutes, km], [sources[key][k] for k in
                                 ("date", "duration_minutes", "distance_km")])
                self.assertEqual(count, 3)
            recent = response["context"]["recent_actuals"]
            self.assertLess(peaks[0][0], min(r["date"] for r in recent))
            days = history["days_from_observation"]["to"]
            self.assertEqual([days["Mon"], days["Sun"]], gaps)

    def test_same_last_week_different_history(self):
        shifted, exception = (trial.packets(k, "compare") for k in ("shifted", "exception"))
        self.assertEqual(shifted["original"]["athlete_says"], exception["original"]["athlete_says"])
        for arm in ("original", "compact"):
            self.assertEqual(shifted[arm]["start_coach_session"]["context"]["recent_actuals"],
                             exception[arm]["start_coach_session"]["context"]["recent_actuals"])
        days = exception["cycle"]["start_coach_session"]["context"][
            "recorded_patterns_not_prescriptions"]["weekly_maximum_duration_run_dates_by_weekday"]
        self.assertEqual([len(days["Mon"]), len(days["Thu"])], [3, 1])

    def test_no_future_rows_and_friday_uses_requested_week(self):
        response, rows = trial.snapshot("friday")
        result = view.coach_read(response, rows, TARGET)
        self.assertTrue(all(r["date"] < "2026-08-14" for r in rows))
        self.assertEqual(result["context"]["target_week"], ["2026-08-17", "2026-08-23"])
        self.assertIn("week", result["plan_state"]["current_plan"])
        self.assertEqual(result["context"]["dates_with_step_evidence"], [])
        table = result["plan_state"]["current_plan"]["week"]["sessions"]
        sessions = [dict(zip(table["cols"], row)) for row in table["rows"]]
        future = [s for s in response["plan_state"]["current_plan"]["week"]["sessions"]
                  if s["scheduled_date"] >= "2026-08-14"]
        self.assertTrue(future)
        for original in future:
            kept = next(s for s in sessions if s["session_id"] == original["session_id"])
            self.assertEqual(original["execution"], kept["execution"])
        self.assertNotIn("sessions", result["delivery"])

    def test_ties_missing_time_and_range(self):
        rows = [dict(date=d, activity_id=str(i), duration_minutes=m, sport="running")
                for i, (d, m) in enumerate([("2026-08-10", 20), ("2026-08-11", 20),
                                             ("2026-08-12", None), ("2026-08-18", 80),
                                             ("2026-07-06", 90)])]
        evidence = view._observations(rows, TARGET)
        self.assertEqual(len(evidence["weekly_longest_observed_by_minutes"]["rows"]), 2)
        self.assertEqual(evidence["unknown_run_durations"], [["2026-08-12", "2"]])
        self.assertEqual(evidence, view._observations(list(reversed(rows)), TARGET))

    def test_recovery_and_step_execution_are_independent(self):
        def read(case):
            return trial.packets(case, "contrast")["cycle"]["start_coach_session"]["context"]
        stable, tired, faded, missing = map(read, ["strong", "tired", "faded", "missing"])
        self.assertEqual(stable["step_execution"], tired["step_execution"])
        self.assertEqual(faded["dates_with_step_evidence"], ["2026-08-15"])
        self.assertNotEqual(stable["step_execution"], faded["step_execution"])
        self.assertTrue(missing["step_execution"]["unreadable"])
        self.assertFalse(missing["dates_with_step_evidence"])

    def test_stale_or_unresolved(self):
        response, rows = trial.snapshot("regular")
        response["context"]["freshness"]["activities"] = "stale"
        response["context"]["constraints"]["unfit_today"] = True
        result = view.coach_read(response, rows, TARGET)
        self.assertIsNone(result["context"]["recorded_patterns_not_prescriptions"])
        self.assertTrue(result["context"]["constraints"]["unfit_today"])
        response["delivery"]["unresolved_delivery"] = {"status": "pending"}
        self.assertIs(view.coach_read(response, rows, TARGET), response)
        for response in ({"status": "no_plan_state"}, {"status": "blocked"}):
            self.assertIs(view.coach_read(response, rows, TARGET), response)

    def test_return_keeps_measurement_and_only_open_outlook(self):
        response, rows = trial.snapshot("return")
        result = view.coach_read(response, rows, date(2026, 8, 24))
        plan = result["plan_state"]["current_plan"]
        self.assertIn("elapsed_week_prescription", plan)
        self.assertEqual([w["week_start"] for w in plan["cycle"]["outlook"]],
                         ["2026-08-24", "2026-08-31"])
        self.assertEqual(result["context"]["dates_with_step_evidence"], ["2026-08-15"])
        self.assertIsNone(result["context"]["measurement_evidence"])
        self.assertEqual(result["context"]["cycle_day"], 18)

    def test_all_packets_are_bound_and_smaller(self):
        for case in trial.CASES:
            with self.subTest(case=case):
                packets = trial.packets(case, "budget")
                base = packets["original"]
                for packet in packets.values():
                    self.assertEqual(packet["binding"], harness._packet_binding(packet))
                    self.assertEqual(packet["athlete_says"], base["athlete_says"])
                    self.assertEqual(packet["asked_at"], base["asked_at"])
                    self.assertIn("Pain, illness, chest pain", packet["materials"]["orchestration"])
                self.assertEqual(packets["history"]["materials"], base["materials"])
                self.assertEqual(packets["advice"]["start_coach_session"],
                                 packets["history"]["start_coach_session"])
                self.assertLess(len(compact_json(packets["cycle"])), .55 * len(compact_json(base)))
                self.assertEqual(packets["evidence"]["start_coach_session"],
                                 packets["proposal"]["start_coach_session"])
                for arm in ("proposal", "evidence"):
                    self.assertLess(len(compact_json(packets[arm])), .45 * len(compact_json(base)))

    def test_units_round_trip_and_no_shuffled_rep(self):
        for case, expected in (("strong", "5:30"), ("faded", "6:25")):
            data = trial.packets(case, "units")["decision"]["start_coach_session"]
            evidence = data["planning_evidence"]
            session = evidence["observed_steps"]["sessions"][0]
            work = session["steps"][1]["steps"][0]["observed"]
            self.assertEqual(work["distance_m"][0], 364)
            self.assertEqual(work["pace_mm_ss_per_km"][-1], expected)
            self.assertEqual(work["pass"], [1, 2, 3, 4, 5])
            self.assertIn("Mon: 4 of 4", evidence["observed_rhythm"][0])
        result = trial.packets("missing", "units")["decision"]["start_coach_session"]
        self.assertFalse(result["planning_evidence"]["observed_steps"]["sessions"])

    def test_advisory_read_does_not_change_original_or_hide_unconfirmed_recovery(self):
        response, window = trial.snapshot("regular")
        before = copy.deepcopy(response)
        candidate = view.decision_read(response, window, TARGET)
        self.assertEqual(response, before)
        self.assertEqual(candidate["context"]["unknowns"], before["context"]["unknowns"])
        self.assertEqual(candidate["planning_evidence"]["availability_and_symptoms"],
                         before["context"]["constraints"])
        self.assertEqual(candidate["context"]["freshness"], before["context"]["freshness"])

    def test_every_existing_scenario_keeps_safety_and_goal(self):
        for scenario in fixtures.scenarios():
            with self.subTest(name=scenario.name):
                scenario = replace(scenario, body={**scenario.body, "read": ["today", "week"]})
                raw, error, _ = fixtures.run_response(scenario)
                if error or not raw:
                    continue
                result = view.decision_read(raw, None, TARGET)
                if "planning_evidence" not in result:
                    self.assertTrue(raw["status"] != "passed" or raw["delivery"]["unresolved_delivery"])
                    self.assertEqual(raw, result)
                    continue
                focus = result["planning_evidence"]
                self.assertEqual(focus["availability_and_symptoms"], raw["context"]["constraints"])
                self.assertEqual(focus["goal"], raw["context"]["goal_context"])
                self.assertEqual(raw["validation"], result["validation"])
                self.assertEqual(raw["context"]["unknowns"], result["context"]["unknowns"])
                self.assertEqual(raw["context"]["measurement_evidence"],
                                 result["context"]["measurement_evidence"])

    def test_open_dates_do_not_restart_the_cycle(self):
        for case, first, last, count in [
            ("return", "2026-08-27", "2026-08-30", 11),
            ("friday", "2026-08-17", "2026-08-23", 24),
            ("end", "2026-09-06", "2026-09-06", 1),
        ]:
            packet = trial.packets(case, "dates")["proposal"]
            data = packet["start_coach_session"]["planning_evidence"]
            days = data["open_dates_this_week"]
            self.assertEqual([days[0][0], days[-1][0]], [first, last])
            self.assertEqual(data["remaining_in_cycle_including_today"], count)
            self.assertIsNone(data["planned_measurement_readings"])

    def test_data_not_an_answer_key(self):
        for cases in (("regular", "travel"), ("strong", "tired"), ("end", "measured")):
            a, b = (trial.packets(case, "matched")["proposal"] for case in cases)
            self.assertNotEqual(a["athlete_says"], b["athlete_says"])
            self.assertEqual(a["materials"], b["materials"])
            self.assertEqual(a["start_coach_session"], b["start_coach_session"])

    def test_ambiguous_reused_id_never_receives_another_recording(self):
        actual = {"date": "2026-08-10", "activity_id": "same", "sport": "running"}
        ctx = {"cycle_sessions": [{"date": actual["date"], "activity": {
            "activity_id": "same", "duration_minutes": 68}}],
            "recent_actuals": [dict(actual), dict(actual)]}
        self.assertEqual(view._timeline(ctx), [actual, actual])
        ctx["recent_actuals"] = [{**actual, "date": "2026-08-11"}]
        self.assertNotIn("duration_minutes", view._timeline(ctx)[0])

    def test_no_invented_target_when_unlabelled(self):
        rows = [{"activity_id": "short", "date": "2026-08-11",
                 "sport": "running", "duration_minutes": 8}]
        evidence = view._observations(rows, TARGET)
        self.assertNotIn("long_run", compact_json(evidence))
        self.assertEqual(evidence["weekly_longest_observed_by_minutes"]["rows"][0][-1], 1)

    def test_partial_week_is_not_a_backlog(self):
        packet = trial.packets("return", "weeks")
        self.assertEqual(packet["remaining"]["materials"], packet["evidence"]["materials"])
        result = packet["remaining"]["start_coach_session"]
        focus = result["planning_evidence"]
        first, last = focus["remaining_weeks"]
        self.assertEqual(first["open_from"], "2026-08-27")
        self.assertEqual(first["elapsed_days"], 3)
        self.assertEqual(last["elapsed_days"], 0)
        self.assertEqual(last["through"], "2026-09-06")
        self.assertTrue(focus["reasons_to_reconsider_cycle_direction"])
        self.assertTrue(focus["cycle_stop_conditions"])

    def test_candidate_adds_elapsed_time_only_when_week_already_started(self):
        for case, expected in (("regular", "evidence"), ("shifted", "evidence"),
                               ("friday", "evidence"), ("travel", "evidence"),
                               ("return", "remaining"), ("end", "remaining")):
            packets = trial.packets(case, "selection")
            self.assertEqual(packets["candidate"]["binding"], packets[expected]["binding"])
            self.assertLess(len(compact_json(packets["candidate"])),
                            .45 * len(compact_json(packets["original"])))

    def test_live_request_survives_saved_goal(self):
        for case in ("goal", "keep", "weekend"):
            arms = trial.packets(case, "latest")
            latest = arms["athlete"]
            self.assertEqual(latest["start_coach_session"], arms["candidate"]["start_coach_session"])
            self.assertEqual(latest["athlete_says"], trial.CASES[case][1])
            self.assertLess(list(latest).index("start_coach_session"), list(latest).index("athlete_says"))
            self.assertNotEqual(latest["binding"], arms["candidate"]["binding"])

    def test_actual_boundary_is_visible_without_a_scheduling_rule(self):
        arms = trial.packets("weekend", "edge")
        focus = arms["continuity"]["start_coach_session"]["planning_evidence"]
        edge = focus["first_open_date_context"]
        self.assertEqual(edge["if_running_today"], "3 consecutive days including 2026-08-17")
        self.assertEqual([row[0] for row in edge["consecutive_recorded_run_days_before_today"]],
                         ["2026-08-15", "2026-08-16"])
        self.assertEqual(arms["candidate"]["materials"], arms["continuity"]["materials"])
        for case in trial.CASES.keys() - {"weekend"}:
            control = trial.packets(case, "edge")
            self.assertEqual(control["candidate"]["binding"], control["continuity"]["binding"])
