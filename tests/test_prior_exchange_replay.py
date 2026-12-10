import json
import unittest
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.ab import prior_exchange as replay
from evals.ab import weekly_discovery
from garmin_coach_loop.validation import validate_plan_state


class PriorExchangeReplayTests(unittest.TestCase):
    def setUp(self):
        self.design = json.loads(replay.REPLAY.read_text())

    def packet(self, arm="A", case="challenge", **stage):
        args = Namespace(arm=arm, case=case, sample=1, coaching_root=replay.ROOT,
                         draft_only=False, independent_draft=None)
        for key, value in stage.items():
            setattr(args, key, value)
        text = replay.render(args, self.design)
        opening, encoded = text.split("\nBEGIN ", 1)[1].split("\n", 1)
        raw, closing = encoded.rsplit("\nEND ", 1)
        self.assertEqual(opening, closing)
        self.assertEqual(replay.digest(raw)[:16], opening.split("_")[1])
        return json.loads(raw)

    def test_the_plan_after_the_fixture_overrides_passes_product_validation(self):
        plan = self.packet()["start_coach_session"]["plan_state"]["current_plan"]
        result = validate_plan_state(plan)
        self.assertEqual("passed", result["status"], result["errors"])

    def test_next_week_starts_identically_and_the_selected_history_exposes_the_actual_reps(self):
        starts = []
        notes = {}
        arguments = {"context_id": "ctx-20260911-090000", "read": ["history"]}
        for case in weekly_discovery.CORRECTION_CASES:
            text = weekly_discovery.render(case, [arguments])
            data = json.loads(text.split("\nBEGIN ", 1)[1].split("\n", 1)[1].rsplit("\nEND ", 1)[0])
            starts.append(data["startCoachSession"])
            evidence = data["subsequent_turns"][0]["tool_result"]["evidence"]
            rows = evidence["reported_activities"]["activities"]
            last = next(row for row in rows if row["date"] == "2026-09-10")
            self.assertEqual("athlete_reported", last["source"])
            self.assertEqual(40, last["duration_minutes"])
            notes[case] = last["note"]
        self.assertEqual(starts[0], starts[1])
        self.assertNotIn("reported_activities", starts[0]["context"])
        self.assertIn("第三趟一半", notes["shortfall"])
        self.assertIn("隔天恢復正常", notes["completed"])

    def test_identical_work_and_outlook_only_reveal_recovery_after_the_requested_read(self):
        cases = json.loads(weekly_discovery.RECOVERY_PAIR.read_text())["latest_response"]
        initial = [weekly_discovery.render(case, []) for case in cases]
        self.assertEqual(initial[0], initial[1])
        packets = []
        for case, recovery in cases.items():
            read = {"context_id": "ctx-20260911-090000", "read": ["records"]}
            text = weekly_discovery.render(case, [read])
            raw = text.split("\nBEGIN ", 1)[1].split("\n", 1)[1].rsplit("\nEND ", 1)[0]
            data = json.loads(raw)
            state = data["startCoachSession"]
            notes = [note for note in state["context"]["unknowns"] if note.startswith("recovery_signals:")]
            self.assertEqual(["recovery_signals: no device recovery readings from the connected "
                              "account or the athlete for this window"], notes)
            plan = state["plan_state"]["current_plan"]
            session = next(row for row in plan["week"]["sessions"] if row["scheduled_date"] == "2026-09-10")
            self.assertEqual(4, session["plan"]["steps"][1]["repetitions"])
            self.assertIn("4 趟 3 分鐘", plan["cycle"]["outlook"][0]["key_sessions"][0])
            self.assertEqual("passed", validate_plan_state(plan)["status"])
            records = data["subsequent_turns"][0]["tool_result"]["evidence"]["reported_activities"]
            latest = next(row for row in records["activities"] if row["date"] == "2026-09-10")
            self.assertTrue(latest["note"].endswith(recovery))
            latest["note"] = latest["note"][:-len(recovery)]
            packets.append(data)
        self.assertEqual(packets[0], packets[1])

    def test_matched_cases_only_change_the_assigned_material(self):
        base = self.packet()
        comparison = self.packet("B")
        projected = self.packet("C")
        self.assertEqual(self.design["session_purposes"],
                         projected["start_coach_session"].pop("session_purposes"))
        self.assertEqual(base, projected)
        for packet in (base, comparison):
            session = packet["start_coach_session"]
            guidance = session.pop("coaching_guidance")
            self.assertEqual(replay.digest(guidance)[:12], session.pop("guidance_digest"))
        self.assertEqual(base, comparison)
        stress = self.packet(case="stress")
        self.assertEqual(self.design["previous_exchange"][-1]["text"] + "\n\n" +
                         self.design["stress_prior_suffix"], stress["previous_exchange"][-1]["text"])
        self.assertEqual(self.design["previous_exchange"], self.packet()["previous_exchange"])

    def test_experimental_replacement_replays_the_earlier_selection_text(self):
        selection = self.design["selection_paragraph"]
        earlier, current = selection["originals"]
        with TemporaryDirectory() as directory:
            root = Path(directory)
            package = root / "garmin_coach_loop"
            package.mkdir()
            (package / "orchestration.md").write_text("synthetic orchestration")
            guidance = package / "hybrid_training.md"
            guidance.write_text(earlier)
            for arm, variant in (("B", "replacement"), ("E", "probe")):
                packet = self.packet(arm, coaching_root=root)
                self.assertEqual(selection[variant], packet["start_coach_session"]["coaching_guidance"])
            guidance.write_text(earlier + "\n\n" + current)
            with self.assertRaisesRegex(ValueError, "selection paragraph"):
                self.packet("B", coaching_root=root)

    def test_independent_draft_is_blind_then_rejoins_the_full_exchange(self):
        initial = self.packet("D", draft_only=True)
        self.assertEqual(self.packet(case="neutral"), initial)
        self.assertNotIn("previous_exchange", initial)
        self.assertEqual(self.design["independent_first_question"]["retest"],
                         self.packet("D", "retest", draft_only=True)["athlete_says"])
        with TemporaryDirectory() as store:
            answer = Path(store) / "answer.txt"
            answer.write_text("A synthetic independent option.\n")
            final = self.packet("D", independent_draft=answer)
        self.assertEqual("A synthetic independent option.", final.pop("independent_workout_option"))
        self.assertEqual(self.design["independent_final_instruction"], final.pop("decision_task"))
        self.assertEqual(self.packet(), final)
