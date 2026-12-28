"""Every class of listed watch runs the PacePal Run field in the simulator before an upload is built."""

import importlib.util
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1] / "entrypoints" / "garmin-live"


def _load(name):
    spec = importlib.util.spec_from_file_location(f"garmin_live_{name}", ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with unittest.mock.patch.object(sys, "path", [str(ROOT), *sys.path]):
        spec.loader.exec_module(module)
    return module


check = _load("check_devices")
build = check.build


def _profile(folder, device, width=390, vector=True, memory=262144, display="amoled"):
    (folder / device).mkdir()
    (folder / device / "compiler.json").write_text(json.dumps({
        "resolution": {"width": width, "height": width}, "displayType": display, "bitsPerPixel": 16,
        "appTypes": [{"type": "datafield", "memoryLimit": memory}]}))
    (folder / device / f"{device}.api.debug.xml").write_text("getVectorFont" if vector else "drawText")


def _demo(last, used=50000, total=127424):
    return "\n".join(f"DEMO s={second} used={used} total={total}" for second in range(last + 1))


class DeviceClassTest(unittest.TestCase):
    def test_a_watch_that_can_behave_differently_gets_its_own_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            _profile(folder, "fr57042mm")
            _profile(folder, "fr165")
            _profile(folder, "vivoactive5", vector=False)
            _profile(folder, "small", memory=32768)
            _profile(folder, "mip", display="mip")
            groups = check.classes(folder, ["fr165", "fr57042mm", "vivoactive5", "small", "mip"])
        self.assertEqual(groups, {"fr57042mm": ["fr165", "fr57042mm"], "vivoactive5": ["vivoactive5"],
                                  "small": ["small"], "mip": ["mip"]})


    def test_a_watch_without_enough_memory_does_not_qualify(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for device, memory in (("enough", 131072), ("small", 32768)):
                _profile(folder, device, memory=memory)
                profile = folder / device / "compiler.json"
                profile.write_text(json.dumps({**json.loads(profile.read_text()),
                                               "partNumbers": [{"connectIQVersion": "5.2.0"}]}))
            self.assertEqual(build.qualifying_devices(folder), {"enough": 131072})


class VerdictTest(unittest.TestCase):
    def test_a_demo_that_runs_to_its_last_scene_passes(self):
        self.assertIsNone(check.demo_problem(_demo(check.DEMO_LAST)))

    def test_a_crash_fails_even_after_the_last_scene(self):
        self.assertIn("crashed", check.demo_problem(_demo(check.DEMO_LAST) + "\nEncountered an app crash.\n"))
        self.assertIn("crashed", check.demo_problem("Error: Symbol Not Found Error\n"))

    def test_the_notice_of_a_first_install_is_not_a_crash(self):
        notice = "\n" + check.INSTALL_NOTICE + " \n"
        passed = "PASSED (passed=51, failed=0, errors=0)"
        self.assertIsNone(check.demo_problem(notice + _demo(check.DEMO_LAST)))
        self.assertIsNone(check.test_problem(notice + passed))
        self.assertIn("stopped", check.demo_problem(notice))
        self.assertIn("stopped", check.demo_problem(notice + _demo(60)))
        for real in (notice + "  - compute() at Field.mc:9\n", _demo(9) + notice, notice + notice,
                     notice + "Error: Unhandled Exception\n", notice.replace("Symbol Not Found", "Unexpected Type")):
            with self.subTest(real):
                self.assertIn("crashed", check.demo_problem(real + _demo(check.DEMO_LAST)))
                self.assertIn("crashed", check.test_problem(real + passed))

    def test_silence_and_an_early_stop_are_not_a_pass(self):
        self.assertIn("stopped", check.demo_problem(""))
        self.assertIn("stopped", check.demo_problem(_demo(60)))

    def test_a_draw_before_the_script_begins_is_not_its_end(self):
        early = "DEMO s=139 used=50000 total=127424"
        self.assertIn("stopped", check.demo_problem(early))
        self.assertIsNone(check.demo_problem(early + "\n" + _demo(check.DEMO_LAST)))
        self.assertIn(f"skipped {check.DEMO_LAST - 1}", check.demo_problem("\n".join(
            f"DEMO s={second} used=50000 total=127424" for second in (0, check.DEMO_LAST))))

    def test_a_nearly_full_heap_fails(self):
        self.assertIn("memory", check.demo_problem(_demo(check.DEMO_LAST, used=127000)))

    def test_unit_tests_must_finish_and_pass(self):
        self.assertIsNone(check.test_problem("PASSED (passed=51, failed=0, errors=0)"))
        self.assertIn("drawsARow", check.test_problem("drawsARow    ERROR\nFAILED (passed=50, failed=0, errors=1)"))
        self.assertIn("did not finish", check.test_problem(""))
        self.assertIn("crashed", check.test_problem("Error: Out Of Memory\nPASSED (passed=51, failed=0, errors=0)"))
        self.assertIn("crashed", check.test_problem("Encountered an app crash.\nPASSED (passed=51, failed=0, errors=0)"))


    def test_output_from_another_watch_is_not_a_pass(self):
        """The simulator can keep running the previous watch, whose output then looks like this one's."""
        expected = {"006-B4426-00"}
        self.assertIsNone(check.watch_problem("DEMO s=1 used=1 total=9 watch=006-B4426-00", expected))
        self.assertIsNone(check.watch_problem("WATCH 006-B4426-00\n", expected))
        self.assertIn("006-B3992-00", check.watch_problem("DEMO s=1 used=1 total=9 watch=006-B3992-00", expected))
        self.assertIn("never named", check.watch_problem("PASSED (passed=51, failed=0, errors=0)", expected))


class OpenSimulatorTest(unittest.TestCase):
    """The open simulator is used again. The tests here count the new ones."""

    WATCH = "006-B4426-00"
    TESTS = f"WATCH {WATCH}\nPASSED (passed=51, failed=0, errors=0)\n"
    DEMO = f"watch={WATCH}\n" + _demo(check.DEMO_LAST)

    def _check(self, outputs, photographed=True, **options):
        said = iter(outputs)

        def run(_monkeydo, _prg, _device, _log, _seconds, enough, shots=None, **_options):
            text = next(said)
            if shots and photographed and text:
                shots[1].clear()
            if "crash" not in text and photographed:
                self.assertEqual(enough(text), bool(text), "an answer, or another watch, ends the wait")
            return text
        simulator = unittest.mock.Mock()
        with unittest.mock.patch.multiple(check, run=run, part_numbers=lambda *_: {self.WATCH}), \
                unittest.mock.patch("builtins.print"):
            problem = check.check("monkeydo", simulator, "fr57047mm", Path("/out"), Path("/devices"), **options)
        return problem, sum(call.kwargs["restart"] for call in simulator.open_simulator.call_args_list)

    def test_a_simulator_that_answers_is_never_replaced(self):
        self.assertEqual(self._check([self.TESTS, self.DEMO]), (None, 0))

    def test_a_silent_one_or_another_watch_is_replaced_once(self):
        self.assertEqual(self._check(["", self.TESTS, self.DEMO]), (None, 1))
        self.assertEqual(self._check(["WATCH 006-B3992-00\n", self.TESTS, self.DEMO]), (None, 1))
        problem, replaced = self._check(["", "", self.DEMO])
        self.assertIn("did not finish", problem)
        self.assertEqual(replaced, 1)

    def test_the_notice_of_a_first_install_neither_ends_nor_repeats_a_run(self):
        notice = "\n" + check.INSTALL_NOTICE + " \n"
        self.assertEqual(self._check([notice + self.TESTS, notice + self.DEMO]), (None, 0))

    def test_a_crash_is_reported_and_not_retried(self):
        problem, replaced = self._check(["Encountered an app crash.\n", self.DEMO])
        self.assertIn("crashed", problem)
        self.assertEqual(replaced, 0)

    def test_a_watch_without_its_pictures_does_not_pass(self):
        problem, _ = self._check([self.TESTS, self.DEMO, self.DEMO], photographed=False)
        self.assertIn("no screenshot of second 3", problem)

    def test_looking_at_a_screen_runs_only_the_demo(self):
        shown = f"DEMO s=146 used=50000 total=127424 watch={self.WATCH}\n"
        self.assertEqual(self._check([shown], shots=(146,), look=True), (None, 0))


class RunTest(unittest.TestCase):
    def _run(self, script, enough=lambda _: False, seconds=8, **options):
        with tempfile.TemporaryDirectory() as tmp:
            monkeydo = Path(tmp) / "monkeydo"
            monkeydo.write_text("#!/bin/sh\n" + script)
            monkeydo.chmod(0o755)
            self.log = Path(tmp) / "log"
            began = check.time.monotonic()
            check.run(str(monkeydo), Path("x.prg"), "fr57047mm", self.log, seconds, enough, **options)
            return check.time.monotonic() - began

    def test_a_silent_run_ends_long_before_its_time_limit(self):
        with unittest.mock.patch.object(check, "SILENT", 0.1):
            self.assertLess(self._run("exec sleep 60\n"), 6)

    def test_a_line_still_being_written_is_not_read(self):
        """Half of a watch's number would look like another watch."""
        seen = []
        self._run("printf 'watch=006-B4570-00\\nwatch=006-B45'; exec sleep 60\n",
                  lambda text: seen.append(text) or bool(text))
        self.assertEqual(set(seen) - {""}, {"watch=006-B4570-00\n"})

    def test_a_picture_counts_only_while_the_demo_holds_its_second(self):
        lines = "echo 'DEMO s=2 used=1 total=9'; sleep 1; echo 'DEMO s=146 used=1 total=9'; exec sleep 60\n"
        for moved_on in (False, True):
            with self.subTest(moved_on=moved_on), tempfile.TemporaryDirectory() as shots:
                real, taken = check.subprocess.run, []

                def screencapture(command, **options):
                    if command[0] != "screencapture":
                        return real(command, **options)
                    taken.append(command)
                    Path(command[-1]).write_bytes(b"png")
                    if moved_on:
                        with self.log.open("a") as log:
                            log.write("DEMO s=150 used=1 total=9\n")
                    return unittest.mock.Mock(returncode=0)
                pending = [146]
                with unittest.mock.patch.object(check, "window_id", return_value="7"), \
                        unittest.mock.patch.object(check.subprocess, "run", screencapture):
                    self._run(lines, lambda _: not pending, seconds=3, shots=(Path(shots), pending))
                self.assertTrue(taken)
                self.assertEqual((pending, len(list(Path(shots).iterdir()))), ([146], 0) if moved_on else ([], 1))

    def test_the_demo_holds_the_seconds_it_is_told_to(self):
        source = (ROOT / "demo" / "DemoField.mc").read_text(encoding="utf-8")
        held = build.with_stops(source, [170, 146], 20)
        self.assertIn("STOPS = [146, 170];", held)
        self.assertIn("STRIDE = 20;", held)
        self.assertEqual(build.with_stops(source, [], check.STRIDE), source, "real time and stride 4 are the defaults")

    def test_nothing_is_photographed_until_the_screen_is_unlocked(self):
        with unittest.mock.patch.object(check, "screen_locked", side_effect=[True, True, False]) as locked, \
                unittest.mock.patch.object(check.time, "sleep"), unittest.mock.patch("builtins.print"):
            check.wait_for_screen()
        self.assertEqual(locked.call_count, 3)


class UploadGateTest(unittest.TestCase):
    def _problem(self, **record):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "device-check.json"
            if record:
                path.write_text(json.dumps(record))
            return build.device_check_problem(path)

    def test_only_a_run_on_this_source_covering_every_watch_opens_the_gate(self):
        digest, devices = build.source_digest(), build.manifest_products()
        self.assertIsNone(self._problem(source_sha256=digest, devices=devices))
        self.assertIn("no passing run", self._problem())
        self.assertIn("changed", self._problem(source_sha256="0" * 64, devices=devices))
        self.assertIn(devices[-1], self._problem(source_sha256=digest, devices=devices[:-1]))

    def test_uploads_stop_at_the_gate(self):
        for mode in ("--package", "--beta"):
            with self.subTest(mode), unittest.mock.patch.object(build, "device_check_problem", return_value="not checked"), \
                    unittest.mock.patch("sys.argv", ["build.py", mode, "--output-dir", "/tmp/x"]), \
                    unittest.mock.patch("sys.stderr") as errors, self.assertRaises(SystemExit):
                build.main()
            self.assertIn("run check_devices.py", "".join(str(call) for call in errors.write.call_args_list))


    def test_the_store_package_cannot_point_at_a_test_server(self):
        with unittest.mock.patch.object(build, "device_check_problem", return_value=None), \
                unittest.mock.patch("sys.argv", ["build.py", "--package", "--server", "https://staging.example.com",
                                                 "--output-dir", "/tmp/x"]), \
                unittest.mock.patch("sys.stderr") as errors, self.assertRaises(SystemExit):
            build.main()
        self.assertIn("production only", "".join(str(call) for call in errors.write.call_args_list))

    def test_a_snapshot_has_the_digest_of_its_source_and_not_of_a_later_edit(self):
        with tempfile.TemporaryDirectory() as tmp:
            copy = build.snapshot(Path(tmp) / "copy")
            self.assertEqual(build.source_digest(copy), build.source_digest())
            (copy / "source" / "Face.mc").write_text("changed")
            self.assertNotEqual(build.source_digest(copy), build.source_digest())


class MissingSymbolTest(unittest.TestCase):
    def test_vector_fonts_are_asked_for_only_where_the_watch_has_them(self):
        """try/catch does not catch a missing symbol, so the call needs a `has` check before it."""
        for path in (ROOT / "source").glob("*.mc"):
            text = path.read_text(encoding="utf-8")
            for call in re.finditer(r"Graphics\.getVectorFont\(", text):
                body = text[text.rfind("function ", 0, call.start()):call.start()]
                self.assertIn("Graphics has :getVectorFont", body, path.name)


if __name__ == "__main__":
    unittest.main()
