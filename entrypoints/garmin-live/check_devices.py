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

The simulator is shared by every session on this Mac. This holds the same lock as the PacePal
watch face's tools (~/Library/Caches/connectiq-sim.lock) and waits for its turn.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build  # noqa: E402

DEVICES_DIR = Path.home() / "Library" / "Application Support" / "Garmin" / "ConnectIQ" / "Devices"
LOCK = Path.home() / "Library" / "Caches" / "connectiq-sim.lock"
SIM_PID = Path.home() / "Library" / "Caches" / "journey-sim-build" / "simulator.pid"
MIN_LEFT = 4096
DEMO_LAST = 170  # the last recap page is complete here
DEMO_DRAWN = 150  # of the seconds up to it, how many must have been drawn
SHOTS = (3, 8, 25, 60, 80, 122, 146, 154, 162, 170)
# Preferred representatives: the watch tested for real, and the common model of its class.
PREFERRED = ("fr57047mm", "fr57042mm", "fr255", "fr955", "fr265", "fenix8solar51mm", "vivoactive5")
SAMPLE = re.compile(r"DEMO s=(\d+) used=(\d+) total=(\d+)")
WATCH = re.compile(r"(?:watch=|^WATCH )(\S+)", re.MULTILINE)
CRASH = re.compile(r"app crash|^Error:|Out Of Memory", re.MULTILINE)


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
    if CRASH.search(output) and re.search(r"^PASSED \(", output, re.MULTILINE) or "app crash" in output:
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
    if CRASH.search(output):
        return f"the app crashed after second {reached} of the demo"
    if reached < DEMO_LAST:
        return f"the demo stopped at second {reached} of {DEMO_LAST}"
    if len(set(seconds)) < DEMO_DRAWN:
        return f"the demo drew only {len(set(seconds))} of its seconds"
    left = min(total - used for _, used, total in samples)
    return f"only {left} bytes of memory left, under {MIN_LEFT}" if left < MIN_LEFT else None


@contextlib.contextmanager
def simulator_lock(wait_minutes: int = 60):
    """Hold the lock every simulator user on this Mac takes, waiting in line for it."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        deadline, said = time.monotonic() + wait_minutes * 60, False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not said:
                    print(f"waiting for the simulator: {LOCK.read_text()}", flush=True)
                    said = True
                if time.monotonic() > deadline:
                    raise SystemExit("The simulator is still in use; try again later.") from None
                time.sleep(5)
        holder = {"token": secrets.token_hex(8), "tool": "PacePal Run check_devices.py", "cwd": os.getcwd(),
                  "pid": os.getpid(), "since": time.strftime("%Y-%m-%d %H:%M:%S")}
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps(holder).encode(), 0)
        yield
    finally:
        os.close(fd)


def simulator_listening() -> bool:
    with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", 1234), timeout=1):
        return True
    return False


def simulator_pids() -> list[int]:
    """Every Connect IQ simulator process on this Mac."""
    listed = subprocess.run(["ps", "-axo", "pid=,comm="], capture_output=True, text=True, check=True).stdout
    return [int(line.split(None, 1)[0]) for line in listed.splitlines()
            if line.rstrip().endswith("ConnectIQ.app/Contents/MacOS/simulator")]


def stop_simulator() -> bool:
    """End the simulator if it is the one these tools started; False leaves someone else's alone."""
    with contextlib.suppress(OSError, ValueError):
        pid = int(SIM_PID.read_text())
        # Only the recorded simulator, and only while no other one runs beside it.
        if simulator_pids() == [pid]:
            os.kill(pid, signal.SIGTERM)
            deadline = time.monotonic() + 10
            while simulator_pids() and time.monotonic() < deadline:
                time.sleep(0.5)
            return not simulator_pids()
    return False


def start_simulator(sdk_bin: Path) -> None:
    """Start the simulator unless one runs. Launched directly, it keeps drawing off-screen."""
    if simulator_listening():
        return
    binary = sdk_bin / "ConnectIQ.app" / "Contents" / "MacOS" / "simulator"
    process = subprocess.Popen([str(binary), "-NSAppSleepDisabled", "YES"], start_new_session=True,
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    SIM_PID.parent.mkdir(parents=True, exist_ok=True)
    SIM_PID.write_text(f"{process.pid}\n")
    deadline = time.monotonic() + 30
    while not simulator_listening():
        if time.monotonic() > deadline:
            raise SystemExit("The simulator did not start.")
        time.sleep(0.5)
    time.sleep(3)


def window_id() -> str | None:
    """The simulator window's id for screencapture, or None where it cannot be read."""
    script = ("import CoreGraphics; let l = CGWindowListCopyWindowInfo([.optionAll], kCGNullWindowID) "
              "as! [[String: Any]]; for w in l { if let o = w[\"kCGWindowOwnerName\"] as? String, "
              "o.lowercased().contains(\"simulator\"), let n = w[\"kCGWindowName\"] as? String, "
              "n.hasPrefix(\"CIQ Simulator\") { print(w[\"kCGWindowNumber\"]!) } }")
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        found = subprocess.run(["swift", "-e", script], capture_output=True, text=True, timeout=60).stdout.split()
        return found[0] if found else None
    return None


def run(monkeydo: str, prg: Path, device: str, log: Path, seconds: int, finished, tests=False, shots=None) -> str:
    """Load a binary and return what it printed, until finished(output) or the time is up."""
    window, pending = None, list(shots[1]) if shots else []
    with log.open("w", encoding="utf-8") as sink:
        process = subprocess.Popen([monkeydo, str(prg), device] + (["-t"] if tests else []), stdout=sink,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        deadline = time.monotonic() + seconds
        output = ""
        try:
            while time.monotonic() < deadline and not finished(output):
                time.sleep(0.5)
                output = log.read_text(encoding="utf-8", errors="replace")
                reached = max(demo_seconds(output), default=-1)
                if pending and reached >= pending[0]:
                    second = pending.pop(0)
                    window = window or window_id()
                    if window:
                        subprocess.run(["screencapture", "-x", "-o", "-l", window,
                                        str(shots[0] / f"{device}-{second:03d}.png")], check=False)
                if process.poll() is not None and tests:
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


def check(monkeydo: str, sdk_bin: Path, device: str, output_dir: Path, devices_dir: Path) -> str | None:
    """Run one watch's tests and demo, each in a fresh simulator. A run that stalls or ran another
    watch gets one more; one that crashed does not."""
    folder, expected = output_dir / device, part_numbers(devices_dir, device)

    def attempt(name: str, seconds: int, finished, **options) -> str:
        for _ in range(2):
            if (simulator_listening() or simulator_pids()) and not stop_simulator():
                raise SystemExit("A simulator these tools did not start is open; quit it and run this again.")
            start_simulator(sdk_bin)
            printed = run(monkeydo, folder / f"{name}.prg", device, folder / f"{name}.log", seconds, finished, **options)
            if CRASH.search(printed) or (finished(printed) and not watch_problem(printed, expected)):
                break
        return printed

    def played_through(text: str) -> bool:
        return bool(CRASH.search(text)) or max(demo_seconds(text), default=-1) >= DEMO_LAST

    tested = attempt("CoachTest", 120, lambda text: bool(re.search(r"^(PASSED|FAILED) \(", text, re.MULTILINE)),
                     tests=True)
    played = attempt("CoachDemo", 240, played_through, shots=(folder, SHOTS))
    samples = [int(used) for _, used, _ in SAMPLE.findall(played)]
    total = next((int(value) for _, _, value in SAMPLE.findall(played)), 0)
    problems = [problem for problem in (test_problem(tested) or watch_problem(tested, expected),
                                   demo_problem(played) or watch_problem(played, expected)) if problem]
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
    parser.add_argument("--list", action="store_true", help="print the classes and exit")
    args = parser.parse_args()

    products = build.manifest_products()
    groups = classes(args.devices_dir, products)
    if args.list:
        for device, members in groups.items():
            print(f"{device}: {', '.join(members)}")
        return 0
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
        for mode in ("--test", "--demo"):
            done = subprocess.run([sys.executable, "-B", str(source / "build.py"), mode, "--device", device,
                                   "--developer-key", str(args.developer_key), "--output-dir", str(output)],
                                  capture_output=True, text=True)
            if done.returncode:
                errors = [line for line in (done.stdout + done.stderr).splitlines() if "ERROR" in line]
                return f"{mode} build failed: {(errors or ['see build.py'])[0]}"
        return None

    with ThreadPoolExecutor(args.jobs) as pool:
        problems = dict(zip(chosen, pool.map(compile_for, chosen)))
    with simulator_lock():
        sdk_bin = Path(monkeyc).resolve().parent
        for device in chosen:
            if problems[device]:
                print(f"FAILED {device}: {problems[device]}", flush=True)
            else:
                problems[device] = check(monkeydo, sdk_bin, device, output, args.devices_dir)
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
