#!/usr/bin/env python3
"""Run the data field in the Connect IQ simulator on one watch of every class it is listed for.

Compiling for a watch does not show that the field runs on it: a call the watch's firmware
lacks, or a heap too small, ends the app only when it runs. This groups the manifest's
watches by what can make the field behave differently (screen size, screen type and colours,
vector fonts, data field memory) and, on one watch per class, runs the unit tests and the
scripted demo run from start to end. A class fails when a test fails, the app crashes, the
demo stops early, or less than MIN_LEFT bytes of memory stay free.

A full passing run writes the record that ``build.py --package`` and ``--beta`` require.
Screenshots of the demo go to the output directory, for a look at every screen size.

The simulator is shared by every session on this Mac: ciq-sim waits in line for it and opens it
behind the window in use. One that stays silent or runs another watch is replaced, once per binary.
It is held for one watch at a time, and not while the screen is locked: no picture can be taken then.

--device NAME --shots 146,154 only photographs those seconds of the demo, to look at a screen.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import contextlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build  # noqa: E402

DEVICES_DIR = Path.home() / "Library" / "Application Support" / "Garmin" / "ConnectIQ" / "Devices"
CIQ_SIM = Path.home() / ".local" / "bin" / "ciq-sim"
SILENT = 30  # seconds without any output after which a simulator is stuck
MIN_LEFT = 4096
DEMO_LAST = 226  # the run without a workout is back on the trail here
STRIDE = 4  # the most seconds of the script the demo plays and draws in one update (DemoField.mc)
LOOK_STRIDE = 20  # the same, when only photographing
SHOTS = (3, 8, 25, 60, 80, 122, 146, 154, 162, 170, 190, 204, 217)
# Preferred representatives: the watch tested for real, and the common model of its class.
PREFERRED = ("fr57047mm", "fr57042mm", "fr255", "fr955", "fr265", "fenix8solar51mm", "vivoactive5")
SAMPLE = re.compile(r"DEMO s=(\d+) used=(\d+) total=(\d+)")
WATCH = re.compile(r"(?:watch=|^WATCH )(\S+)", re.MULTILINE)
CRASH = re.compile(r"app crash|^Error:|Out Of Memory", re.MULTILINE)
# A simulator that has not had the field before prints this first, with no stack, after onAppInstall
# has finished. Any field with an onAppInstall gets it, even an empty one.
INSTALL_NOTICE = "Error: Symbol Not Found Error\nDetails: Failed invoking <symbol>\nStack:"


def crashed(output: str) -> bool:
    """Whether the program broke. The install notice alone does not count; with a stack under it, or
    anywhere but at the start, it does."""
    start = output.lstrip()
    if start.startswith(INSTALL_NOTICE):
        rest = start[len(INSTALL_NOTICE):]
        if not re.match(r"\s*(- |at )", rest):
            output = rest
    return bool(CRASH.search(output))


def device_class(devices_dir: Path, device: str) -> tuple:
    """What can make the field behave differently on this watch."""
    folder = devices_dir / device
    data = json.loads((folder / "compiler.json").read_text(encoding="utf-8"))
    symbols = (folder / f"{device}.api.debug.xml").read_text(encoding="utf-8", errors="replace")
    memory = {kind["type"]: kind["memoryLimit"] for kind in data["appTypes"]}["datafield"]
    return (data["resolution"]["width"], data["resolution"]["height"], data.get("displayType"),
            data.get("bitsPerPixel"), "getVectorFont" in symbols, memory)


def classes(devices_dir: Path, devices: list[str]) -> dict[str, list[str]]:
    """Each class's representative, with every watch it stands for."""
    grouped = defaultdict(list)
    for device in devices:
        grouped[device_class(devices_dir, device)].append(device)
    return {next((name for name in PREFERRED if name in members), sorted(members)[0]): sorted(members)
            for members in grouped.values()}


def part_numbers(devices_dir: Path, device: str) -> set[str]:
    data = json.loads((devices_dir / device / "compiler.json").read_text(encoding="utf-8"))
    return {part["number"] for part in data["partNumbers"]}


def watch_problem(output: str, expected: set[str]) -> str | None:
    """Why this output is not from the watch under test, or None. The simulator can keep the last one."""
    seen = set(WATCH.findall(output))
    if not seen:
        return "the run never named its watch"
    return f"the simulator ran {', '.join(sorted(seen - expected))} instead" if seen - expected else None


def test_problem(output: str) -> str | None:
    """Why a unit-test run did not pass, or None."""
    if crashed(output) and re.search(r"^PASSED \(", output, re.MULTILINE) or "app crash" in output:
        return "the app crashed during the unit tests"
    if re.search(r"^PASSED \(", output, re.MULTILINE):
        return None
    failed = re.findall(r"^(\S+)\s+(?:FAIL|ERROR)\s*$", output, re.MULTILINE)
    return f"unit tests failed: {', '.join(failed)}" if failed else "unit tests did not finish"


def demo_seconds(output: str) -> list[int]:
    """The demo's seconds in the order they were drawn, without one drawn before the script began,
    which reads as its last second."""
    seconds = [int(second) for second, _, _ in SAMPLE.findall(output)]
    return seconds[1:] if seconds and seconds[0] >= DEMO_LAST else seconds


def demo_problem(output: str) -> str | None:
    """Why a demo run did not pass, or None."""
    samples = [tuple(map(int, found)) for found in SAMPLE.findall(output)]
    seconds = demo_seconds(output)
    reached = max(seconds, default=-1)
    if crashed(output):
        return f"the app crashed after second {reached} of the demo"
    if reached < DEMO_LAST:
        return f"the demo stopped at second {reached} of {DEMO_LAST}"
    drawn = [-1, *sorted(set(seconds))]
    skipped = max(after - before for before, after in zip(drawn, drawn[1:]))
    if skipped > 1:
        return f"the demo skipped {skipped - 1} seconds without drawing"
    left = min(total - used for _, used, total in samples)
    return f"only {left} bytes of memory left, under {MIN_LEFT}" if left < MIN_LEFT else None


def shared_simulator():
    """ciq-sim, the tool every project on this Mac uses the simulator through."""
    if not CIQ_SIM.exists():
        raise SystemExit(f"{CIQ_SIM} is missing; it lines up and opens the simulator (ai_harness/scripts/ciq_sim.py).")
    loader = importlib.machinery.SourceFileLoader("ciq_sim", str(CIQ_SIM.resolve()))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("ciq_sim", loader))
    loader.exec_module(module)
    return module


def screen_locked() -> bool:
    """macOS gives no picture of a window while the screen is locked."""
    shown = subprocess.run(["ioreg", "-n", "Root", "-d1"], capture_output=True, text=True).stdout
    return '"CGSSessionScreenIsLocked"=Yes' in shown


def wait_for_screen() -> None:
    if screen_locked():
        print("the screen is locked; waiting until it is unlocked", flush=True)
        while screen_locked():
            time.sleep(10)


def window_id() -> str | None:
    """The window of the simulator this check holds: another one can be open beside it."""
    return shared_simulator().window_id()


def run(monkeydo: str, prg: Path, device: str, log: Path, seconds: int, finished, tests=False, shots=None) -> str:
    """Load a binary and return what it printed, until finished(output) or the time is up.

    shots is a folder and the list of the demo's seconds still to photograph. A second leaves the
    list once its picture was taken while the demo held it; one missed is taken on the next lap."""
    folder, pending = shots or (None, [])
    window = None
    with log.open("w", encoding="utf-8") as sink:
        process = subprocess.Popen([monkeydo, str(prg), device] + (["-t"] if tests else []), stdout=sink,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        started = time.monotonic()
        output = ""

        def read() -> str:
            # Whole lines only: half of a watch's number reads as another watch.
            return "".join(log.read_text(encoding="utf-8", errors="replace").rpartition("\n")[:2])

        def held(second: int) -> bool:
            return demo_seconds(read())[-1:] == [second]

        try:
            while time.monotonic() - started < seconds and not finished(output):
                time.sleep(0.2)
                output = read()
                window = window or (window_id() if pending and output else None)
                for second in [second for second in pending if window and held(second)]:
                    picture = folder / f"{device}-{second:03d}.png"
                    taken = subprocess.run(["screencapture", "-x", "-o", "-l", window, str(picture)], check=False)
                    if taken.returncode == 0 and picture.is_file() and held(second):
                        pending.remove(second)
                    else:
                        window = None  # the window was replaced, or the demo moved on
                        picture.unlink(missing_ok=True)
                if process.poll() is not None and tests:
                    break
                if not output.strip() and time.monotonic() - started > SILENT:
                    break
        finally:
            # Also when this is interrupted: a monkeydo left behind would disturb the next user's run.
            # macOS answers PermissionError for a group whose processes have all ended already.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGTERM)
                time.sleep(1)
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    return log.read_text(encoding="utf-8", errors="replace")


def check(monkeydo: str, simulator, device: str, output_dir: Path, devices_dir: Path,
          shots: tuple = SHOTS, look: bool = False) -> str | None:
    """Run one watch's tests and demo in the open simulator, or with look only photograph the demo.
    A run that stalls or ran another watch gets one more in a new simulator; one that crashed does not."""
    folder, expected = output_dir / device, part_numbers(devices_dir, device)
    pending = list(shots)

    def attempt(name: str, seconds: int, finished, **options) -> str:
        def enough(text: str) -> bool:
            # The notice may be half written when this looks.
            broke = crashed(text) and not INSTALL_NOTICE.startswith(text.strip())
            return broke and not options.get("tests") or finished(text) \
                or bool(set(WATCH.findall(text)) - expected)

        for renew in (False, True):
            simulator.open_simulator(restart=renew)
            printed = run(monkeydo, folder / f"{name}.prg", device, folder / f"{name}.log", seconds, enough, **options)
            if crashed(printed) or (finished(printed) and not watch_problem(printed, expected)):
                break
            if not renew:
                print(f"{device} {name}: {'did not finish' if printed.strip() else 'no output'}; "
                      "opening a new simulator", flush=True)
        return printed

    def played_through(text: str) -> bool:
        return not pending and (look or max(demo_seconds(text), default=-1) >= DEMO_LAST)

    problems = []
    if not look:
        tested = attempt("CoachTest", 120, lambda text: bool(re.search(r"^(PASSED|FAILED) \(", text, re.MULTILINE)),
                         tests=True)
        problems.append(test_problem(tested) or watch_problem(tested, expected))
    played = attempt("CoachDemo", 240, played_through, shots=(folder, pending))
    problems.append((crashed(played) and "the app crashed" if look else demo_problem(played))
                    or watch_problem(played, expected))
    if pending:
        problems.append(f"no screenshot of second {', '.join(map(str, pending))}; the screen has to be unlocked")
    problems = [problem for problem in problems if problem]
    samples = [int(used) for _, used, _ in SAMPLE.findall(played)]
    total = next((int(value) for _, _, value in SAMPLE.findall(played)), 0)
    print(f"{'FAILED' if problems else 'ok    '} {device}: memory {max(samples, default=0)}/{total}"
          + "".join(f"; {problem}" for problem in problems), flush=True)
    return "; ".join(problems) or None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output-dir", required=True, type=Path, help="private directory outside a Git checkout")
    parser.add_argument("--device", action="append", help="check only these watches; writes no record")
    parser.add_argument("--devices-dir", type=Path, default=DEVICES_DIR)
    parser.add_argument("--developer-key", type=Path, default=os.environ.get("CIQ_SIGNING_KEY"))
    parser.add_argument("--jobs", type=int, default=4, help="watches compiled at the same time")
    parser.add_argument("--shots", type=lambda text: tuple(map(int, text.split(","))),
                        help="with --device: only photograph these seconds of the demo, such as 146,170")
    parser.add_argument("--list", action="store_true", help="print the classes and exit")
    args = parser.parse_args()

    products = build.manifest_products()
    groups = classes(args.devices_dir, products)
    if args.list:
        for device, members in groups.items():
            print(f"{device}: {', '.join(members)}")
        return 0
    if args.shots and not args.device:
        parser.error("--shots looks at the watches named with --device")
    if not args.developer_key:
        parser.error("Set --developer-key or CIQ_SIGNING_KEY")
    monkeydo, monkeyc = shutil.which("monkeydo"), shutil.which("monkeyc")
    if not monkeydo or not monkeyc:
        parser.error("Add the Connect IQ SDK's bin directory to PATH")
    chosen = args.device or list(groups)
    parent = args.output_dir.expanduser().resolve()
    if build.under_git_directory(parent):
        parser.error("Choose an output directory outside a Git checkout")
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # A directory of this run's own, and a copy of the source to build from: neither another run
    # nor an edit made meanwhile can change what is checked.
    output = Path(tempfile.mkdtemp(prefix=time.strftime("%Y%m%d-%H%M%S-"), dir=parent))
    source = build.snapshot(output / "source")
    digest = build.source_digest(source)
    print(f"Logs and screenshots: {output}", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

    def compile_for(device: str) -> str | None:
        demo = ("--demo", "--stops", ",".join(map(str, args.shots or SHOTS)),
                "--stride", str(LOOK_STRIDE if args.shots else STRIDE),
                *(["--no-type-check"] if args.shots else []))
        for mode in [demo] if args.shots else [("--test",), demo]:
            done = subprocess.run([sys.executable, "-B", str(source / "build.py"), *mode, "--device", device,
                                   "--developer-key", str(args.developer_key), "--output-dir", str(output)],
                                  capture_output=True, text=True)
            if done.returncode:
                errors = [line for line in (done.stdout + done.stderr).splitlines() if "ERROR" in line]
                return f"{mode[0]} build failed: {(errors or ['see build.py'])[0]}"
        return None

    with ThreadPoolExecutor(args.jobs) as pool:
        problems = dict(zip(chosen, pool.map(compile_for, chosen)))
    simulator = shared_simulator()
    # Keeps the display on while this runs, so that the screen does not lock by itself.
    subprocess.Popen(["caffeinate", "-d", "-i", "-w", str(os.getpid())])
    for device in chosen:
        if problems[device]:
            print(f"FAILED {device}: {problems[device]}", flush=True)
            continue
        wait_for_screen()
        with simulator.lock(f"PacePal Run check_devices.py {device}"):
            problems[device] = check(monkeydo, simulator, device, output, args.devices_dir,
                                     args.shots or SHOTS, look=bool(args.shots))
    failed = [device for device, problem in problems.items() if problem]
    print(f"{len(chosen) - len(failed)} of {len(chosen)} watches passed")
    if failed:
        return 1
    if not args.device:
        build.DEVICE_CHECK.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        build.DEVICE_CHECK.write_text(json.dumps({"source_sha256": digest, "devices": sorted(products),
                                                  "representatives": chosen}, indent=2) + "\n", encoding="utf-8")
        print(f"Recorded in {build.DEVICE_CHECK}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
