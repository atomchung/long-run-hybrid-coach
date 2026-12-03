import json
import unittest

from evals.ab import goal_session


class GoalSessionReplayTests(unittest.TestCase):
    def test_fatigue_control_binds_the_same_material_as_success_except_the_report(self):
        def unpack(case):
            text = goal_session.render("goal-gap-and-next-dose", case, goal_session.ROOT)
            marker, body = text.split("\nBEGIN ", 1)[1].split("\n", 1)
            raw, end = body.rsplit("\nEND ", 1)
            self.assertEqual(marker, f"GOAL_{goal_session.digest(raw)[:16]}")
            self.assertEqual(end, marker)
            return json.loads(raw)

        ready = unpack("vo2-next")
        tired = unpack("vo2-fatigue")
        self.assertNotEqual(ready.pop("athlete_says"), tired.pop("athlete_says"))
        self.assertEqual(ready, tired)
        self.assertEqual(set(ready), {"orchestration", "training_judgment", "start_coach_session"})
        self.assertEqual(ready["start_coach_session"]["status"], "no_plan_state")
