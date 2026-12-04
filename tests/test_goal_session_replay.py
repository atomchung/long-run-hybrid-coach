import json
import re
import unittest

from evals.ab import goal_session


class GoalSessionReplayTests(unittest.TestCase):
    def unpack(self, case):
        text = goal_session.render("goal-gap-and-next-dose", case, goal_session.ROOT)
        marker, body = text.split("\nBEGIN ", 1)[1].split("\n", 1)
        raw, end = body.rsplit("\nEND ", 1)
        self.assertEqual(marker, f"GOAL_{goal_session.digest(raw)[:16]}")
        self.assertEqual(end, marker)
        return json.loads(raw)

    def test_fatigue_control_binds_the_same_material_as_success_except_the_report(self):
        ready = self.unpack("vo2-next")
        tired = self.unpack("vo2-fatigue")
        self.assertNotEqual(ready.pop("athlete_says"), tired.pop("athlete_says"))
        self.assertEqual(ready, tired)
        self.assertEqual(set(ready), {"orchestration", "training_judgment", "start_coach_session"})
        self.assertEqual(ready["start_coach_session"]["status"], "no_plan_state")

    def test_stop_controls_differ_only_by_the_runner_supplied_limit(self):
        target = self.unpack("pace-target-only")
        explicit = self.unpack("numeric-stop-owned")
        target_question = target.pop("athlete_says")
        explicit_question = explicit.pop("athlete_says")
        self.assertEqual(target, explicit)
        agreement = (
            "跑道上我自己訂了一個收操條件：如果有一個完整快段的平均配速慢於 5:30/km，"
            "就結束當天快跑。這個約定我想保留。"
        )
        self.assertIn(agreement, explicit_question)
        self.assertEqual(explicit_question.replace(agreement, ""), target_question)

    def test_pace_control_changes_rep_distribution_at_the_same_total_distance(self):
        packets = [self.unpack(case) for case in ("mixed-short-reps", "even-short-reps")]
        distances = []
        for packet in packets:
            question = packet["athlete_says"]
            match = re.search(r"\d+(?:、\d+){4}(?= 公尺)", question)
            self.assertIsNotNone(match)
            reps = [int(value) for value in match.group().split("、")]
            self.assertEqual(sum(reps), 2000)
            distances.append(reps)
            packet["athlete_says"] = question[:match.start()] + question[match.end():]
        self.assertEqual(packets[0], packets[1])
        # At the prescribed 4:55–5:05/km, two minutes covers 393.4–406.8 m.
        self.assertFalse(any(394 <= metres <= 406 for metres in distances[0]))
        self.assertTrue(all(394 <= metres <= 406 for metres in distances[1]))
