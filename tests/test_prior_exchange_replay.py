import json
import unittest
from argparse import Namespace
from pathlib import Path
from tempfile import TemporaryDirectory

from evals.ab import prior_exchange as replay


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
