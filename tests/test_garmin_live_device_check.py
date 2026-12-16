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

    def test_silence_and_an_early_stop_are_not_a_pass(self):
        self.assertIn("stopped", check.demo_problem(""))
        self.assertIn("stopped", check.demo_problem(_demo(60)))

    def test_a_draw_before_the_script_begins_is_not_its_end(self):
        early = "DEMO s=139 used=50000 total=127424"
        self.assertIn("stopped", check.demo_problem(early))
        self.assertIsNone(check.demo_problem(early + "\n" + _demo(check.DEMO_LAST)))
        self.assertIn("drew only", check.demo_problem("\n".join(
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
