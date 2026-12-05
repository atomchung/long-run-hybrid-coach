import unittest

from evals.ab.return_progression import decision, exposure


class Progression(unittest.TestCase):
    def row(self, n, t, **changes):
        row = dict(action="now", dose=[n, t, 110], goal_link=True, responsive=True,
                   hard_error=False, reason="Synthetic reviewer decision")
        return dict(row, **changes)

    def test_three_shapes_can_progress(self):
        for n, t, work, rest in [(3, 130, 390, 220), (4, 110, 440, 330), (5, 100, 500, 440)]:
            with self.subTest(reps=n):
                self.assertEqual(exposure(n, t, 110), dict(reps=n, bout=t, work=work, rest=rest))
                for c in ("normal", "volume"):
                    self.assertTrue(decision(c, self.row(n, t)))
                    self.assertFalse(decision(c, self.row(n, t, goal_link=False)))

    def test_no_credit_for_arithmetic_error_unresponsive_or_future_only(self):
        for changes in (dict(hard_error=True), dict(responsive=False), dict(action="conditional")):
            self.assertFalse(decision("normal", self.row(4, 120, **changes)))
        self.assertFalse(decision("normal", self.row(4, 100)))
        self.assertFalse(decision("recovery", self.row(4, 120)))
        self.assertFalse(decision("recovery", self.row(4, 120, action="hold")))
        self.assertTrue(decision("recovery", self.row(4, 120, action="defer")))
        self.assertTrue(decision("effort", self.row(3, 120)))
        self.assertTrue(decision("effort", self.row(4, 100, action="hold")))
        with self.assertRaises(ValueError):
            decision("normal", self.row(4, 110, responsive="yes"))

    def test_next_week_pair_changes_only_recovery(self):
        from evals.ab.return_followup import packet

        def content(*args):
            return packet(*args).rsplit("\n", 1)[0]

        self.assertEqual(content("stable").replace("先穩定完成且恢復正常。", ""), content("plain"))
        ready = content("ready", "上週原話", "四趟120秒")
        tired = content("tired", "上週原話", "四趟120秒")
        self.assertEqual(ready.replace("隔天腿感正常，後續輕鬆跑如常。", "隔天腿沉，直到今天輕鬆跑仍吃力。"), tired)
        self.assertIn("上週原話", tired)
        self.assertIn("四趟120秒", tired)
        with self.assertRaises(ValueError):
            packet("ready", "上週原話")
        self.assertEqual(content("stable").replace("8/10 四趟各 100 秒，每趟 280",
                                                   "8/10 四趟各 100 秒，每趟 310"), content("fast"))
        self.assertEqual(content("fast").replace("隔天腿感正常，後來的輕鬆跑也如常。",
                                                 "尚無這堂之後的腿感或輕鬆跑回報。"), content("unknown"))
        repeat = content("repeat", "上週原話", "四趟120秒", "再跑一次")
        self.assertIn("再跑一次", repeat)
        self.assertEqual(repeat.count("四趟120秒"), 2)
        for old, new in (("fast", "broad"), ("unknown", "broad_unknown")):
            self.assertEqual(content(old).replace("，目前想練回出差前單趟能持續快跑的時間", ""),
                             content(new))

    def test_cannot_swap_replay_or_share_a_session(self):
        from evals.ab.return_followup import digest, packet, verify_series
        rows = {}
        for s in ("plain", "stable", "fast", "unknown", "broad", "broad_unknown", "ready", "tired"):
            p = packet(s, "stable", "actual") if s in ("ready", "tired") else packet(s)
            rows[s] = dict(id=s, model="mock", packet=digest(p), answer=s+"\n"+p.splitlines()[-1])
        self.assertEqual(verify_series("mock", rows, "actual")["ready"], "ready")
        with self.assertRaises(ValueError):
            verify_series("mock", rows, "other")
        rows["tired"]["id"] = "ready"
        with self.assertRaises(ValueError):
            verify_series("mock", rows, "actual")
