#!/usr/bin/env python3
"""Build the Coach data field: sideload binaries, the Connect IQ Store package, a beta, or tests.

Nothing secret goes into a build. The field pairs with an account by showing a code that
the athlete says in their Coach conversation, so a build carries only the server's public
address, which ``--server`` replaces for a test deployment.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
NAMESPACE = {"iq": "http://www.garmin.com/xml/connectiq"}
# Watches only: bike computers and handhelds also run data fields, but not a run.
NOT_WATCHES = ("edge", "etrextouch", "gpsmap")
MIN_API = (5, 0, 0)
# The field uses about 52 KB while running; the watches below this give a data field 32 KB.
MIN_MEMORY = 65536
DEFAULT_DEVICES = ("fr57042mm", "fr57047mm")
DEFAULT_SERVER = '"https://mcp.paceandstaystrong.com"'
DEFAULT_PLUGIN_SERVER = '"https://oai-plugin.paceandstaystrong.com"'
# The connector URL the settings show, read-only, in resources/settings/properties.xml.
DEFAULT_CONNECTOR = ">https://mcp.paceandstaystrong.com/mcp<"
# Written by check_devices.py after every class of listed watch passed in the simulator.
DEVICE_CHECK = Path.home() / "Library" / "Caches" / "CoachFieldBuilds" / "device-check.json"
SOURCE_SUFFIXES = (".mc", ".xml", ".png", ".svg", ".fnt", ".json")
STORE_APP_ID = "40c537f34f334f3d96e93f27624a390e"
# A Connect IQ beta is a separate store entry that only the developer's account sees, so it
# needs an app id of its own. It is fixed here because every beta update must reuse it.
BETA_APP_ID = "19895969ce1a4652a9bdf2a71e82c0f6"


def beta_manifest(text: str, devices: list[str]) -> str:
    """The store manifest under the beta app id, listing only the given watches."""
    if text.count(f'id="{STORE_APP_ID}"') != 1:
        raise ValueError("manifest.xml no longer names the store app id once")
    start, end = text.find("<iq:products>"), text.find("</iq:products>")
    if start < 0 or end < start:
        raise ValueError("manifest.xml has no products list")
    products = "".join(f'\n            <iq:product id="{device}"/>' for device in devices)
    text = text[:start] + "<iq:products>" + products + "\n        " + text[end:]
    return text.replace(f'id="{STORE_APP_ID}"', f'id="{BETA_APP_ID}"')


def with_version(text: str, version: str) -> str:
    """The manifest with its app version replaced; the store takes each upload only once."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Use a version such as 1.0.3")
    found = re.findall(r'version="\d+\.\d+\.\d+">', text)
    if len(found) != 1:
        raise ValueError("manifest.xml no longer names the app version once")
    return text.replace(found[0], f'version="{version}">')


APP_VERSION = re.compile(r'const NAME = "(\d+\.\d+\.\d+)";')


def with_app_version(text: str, version: str) -> str:
    """source/AppVersion.mc naming the package's version, which the settings show as the
    version on the watch."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError("Use a version such as 1.0.3")
    if len(APP_VERSION.findall(text)) != 1:
        raise ValueError("source/AppVersion.mc no longer names the version once")
    return APP_VERSION.sub(f'const NAME = "{version}";', text)


def beta_name(text: str) -> str:
    """App names that say Beta, so the watch's list tells the two apps apart."""
    marker = '<string id="AppName">'
    start = text.find(marker)
    end = text.find("</string>", start)
    if start < 0 or end < 0:
        raise ValueError("strings.xml has no AppName")
    return text[:end] + " Beta" + text[end:]


def with_connector(text: str, server: str) -> str:
    """The settings' connector URL on a test deployment's origin, so they name the server
    the build pairs with."""
    if text.count(DEFAULT_CONNECTOR) != 1:
        raise ValueError("properties.xml no longer names the default connector URL once")
    return text.replace(DEFAULT_CONNECTOR, f">{server}/mcp<")


def with_test_servers(text: str, full: str, plugin: str | None) -> str:
    """Route only to explicit test origins; disable Plugin pairing without a second origin."""
    full = validate_server(full)
    plugin = validate_server(plugin) if plugin else None
    hosts = {urlsplit(url).hostname.rstrip(".") for url in (full, plugin) if url}
    production = {urlsplit(url.strip('"')).hostname for url in (DEFAULT_SERVER, DEFAULT_PLUGIN_SERVER)}
    if hosts & production or (plugin and len(hosts) == 1):
        raise ValueError("Use separate test hosts outside the production services")
    replacements = {
        DEFAULT_SERVER: f'"{full}"',
        DEFAULT_PLUGIN_SERVER: f'"{plugin or ""}"',
        "ALLOW_LEGACY_FULL = true": "ALLOW_LEGACY_FULL = false",
    }
    for old, new in replacements.items():
        if text.count(old) != 1:
            raise ValueError("Server.mc no longer declares each pairing destination once")
        text = text.replace(old, new)
    return text


def manifest_products(manifest: Path = ROOT / "manifest.xml") -> list[str]:
    tree = ET.parse(manifest)
    return [node.get("id") for node in tree.findall(".//iq:products/iq:product", NAMESPACE)]


def qualifying_devices(devices_dir: Path) -> dict[str, int]:
    """Watch profiles that run data fields at API 5.0+ with enough memory, and that memory."""
    found = {}
    for profile in sorted(devices_dir.glob("*/compiler.json")):
        device = profile.parent.name
        if device.startswith(NOT_WATCHES):
            continue
        data = json.loads(profile.read_text(encoding="utf-8"))
        levels = [tuple(int(part) for part in number["connectIQVersion"].split("."))
                  for number in data.get("partNumbers", []) if number.get("connectIQVersion")]
        memory = {kind["type"]: kind["memoryLimit"] for kind in data.get("appTypes", [])}.get("datafield")
        if levels and min(levels) >= MIN_API and memory and memory >= MIN_MEMORY:
            found[device] = memory
    return found


def check_devices(devices_dir: Path) -> list[str]:
    """Differences between the manifest's products and the SDK's qualifying watches."""
    listed = set(manifest_products())
    qualifying = qualifying_devices(devices_dir)
    problems = [f"listed but not an API 5.0+ watch profile with enough memory here: {name}" for name in sorted(listed - set(qualifying))]
    problems += [f"qualifies but is not listed: {name}" for name in sorted(set(qualifying) - listed)]
    return problems


def source_digest(root: Path = ROOT) -> str:
    """One sha256 over everything that decides how the field runs on a watch."""
    digest = hashlib.sha256()
    files = [root / "manifest.xml", root / "monkey.jungle"]
    for name in ("source", "resources", "resources-zht", "demo", "tests"):
        files += sorted(path for path in (root / name).rglob("*") if path.suffix in SOURCE_SUFFIXES)
    for path in files:
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def snapshot(target: Path, root: Path = ROOT) -> Path:
    """Copy the field's whole source to target, so what is checked or built cannot change under way."""
    shutil.copytree(root, target, ignore=shutil.ignore_patterns("__pycache__", ".*"))
    return target


def device_check_problem(record: Path = DEVICE_CHECK, root: Path = ROOT) -> str | None:
    """Why check_devices.py has not passed on this source, or None when it has."""
    try:
        data = json.loads(record.read_text(encoding="utf-8"))
        passed = data["source_sha256"], set(data["devices"])
    except (OSError, ValueError, KeyError, TypeError):
        return "check_devices.py has no passing run recorded on this Mac"
    if passed[0] != source_digest(root):
        return "the field changed since check_devices.py last passed"
    missing = sorted(set(manifest_products(root / "manifest.xml")) - passed[1])
    return f"check_devices.py did not cover {', '.join(missing)}" if missing else None


def validate_server(server: str) -> str:
    """An https origin with nothing after it, which the field appends its paths to."""
    try:
        url = urlsplit(server)
        url.port
    except ValueError:
        raise ValueError("Invalid server URL") from None
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.path not in ("", "/") or url.query or url.fragment
            or any(ord(c) <= 32 or ord(c) == 127 or c in '\\<>"' for c in server)):
        raise ValueError("Use an https origin such as https://mcp.example.com, with no path, query or credentials")
    return f"https://{url.netloc}"


def under_git_directory(path: Path) -> bool:
    return any((directory / ".git").exists() for directory in (path, *path.parents))


def with_stops(source: str, stops: list[int], stride: int) -> str:
    """The demo's source, holding these seconds of its script; none leaves it in real time."""
    for name, value in (("STOPS", sorted(stops)), ("STRIDE", stride)):
        source, count = re.subn(rf"static const {name} = [^;]+;", f"static const {name} = {value};", source)
        if count != 1:
            raise ValueError(f"demo/DemoField.mc no longer declares {name}")
    return source


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--device", action="append", help=f"device id, repeatable; default: {' and '.join(DEFAULT_DEVICES)}")
    parser.add_argument("--output-dir", required=True, type=Path, help="private output directory outside a Git checkout")
    parser.add_argument("--developer-key", type=Path, default=os.environ.get("CIQ_SIGNING_KEY"),
                        help="path to a Garmin DER signing key outside any Git checkout, or set CIQ_SIGNING_KEY")
    parser.add_argument("--monkeyc", default="monkeyc", help="Connect IQ compiler path")
    parser.add_argument("--server", help="https origin of a test deployment; default: the one in source/Server.mc")
    parser.add_argument("--plugin-server", help="separate Plugin test origin; with --server only")
    parser.add_argument("--test", action="store_true", help="compile the on-device unit tests")
    parser.add_argument("--demo", action="store_true",
                        help="compile a scripted run for the simulator and store screenshots; it never uses the network")
    parser.add_argument("--stops", type=lambda text: [int(second) for second in text.split(",")], default=[],
                        help="with --demo: hurry from one of these seconds of the script to the next, such as "
                             "146,170, and hold each for a screenshot")
    parser.add_argument("--no-type-check", action="store_true",
                        help="with --demo: compile in half a minute, to look at a screen")
    parser.add_argument("--stride", type=int, default=4,
                        help="with --stops: the most seconds of the script to play between two drawings")
    parser.add_argument("--package", action="store_true",
                        help="build the Connect IQ Store package (.iq) for every listed watch")
    parser.add_argument("--beta", action="store_true",
                        help="build a Connect IQ beta package (.iq) under its own app id, for --device "
                             f"(default: {' and '.join(DEFAULT_DEVICES)})")
    parser.add_argument("--version", help="app version for a store or beta package, such as 1.0.3; "
                                              "each upload needs a higher one than the last")
    parser.add_argument("--check-devices", type=Path, metavar="DEVICES_DIR",
                        help="compare the manifest with the SDK's device profiles and exit")
    args = parser.parse_args()

    if args.check_devices:
        problems = check_devices(args.check_devices)
        for problem in problems:
            print(problem)
        print(f"{len(manifest_products())} listed; {'differences above' if problems else 'matches the SDK profiles'}")
        raise SystemExit(1 if problems else 0)
    if args.demo and (args.test or args.package):
        parser.error("--demo builds a sideload binary on its own")
    if (args.stops or args.no_type_check) and not args.demo:
        parser.error("--stops and --no-type-check apply to --demo")
    if args.beta and (args.test or args.demo or args.package):
        parser.error("--beta builds a beta package on its own")
    if args.beta:
        unknown = sorted(set(args.device or DEFAULT_DEVICES) - set(manifest_products()))
        if unknown:
            parser.error(f"not a watch in manifest.xml: {', '.join(unknown)}")
    if args.version and not (args.beta or args.package):
        parser.error("--version applies to a store or beta package")
    if args.package and (args.test or args.device):
        parser.error("--package builds every listed watch, without tests")
    if args.package and args.server:
        parser.error("--package builds the store app, which pairs with production only; use --beta for a test server")
    if args.package or args.beta:
        problem = device_check_problem()
        if problem:
            parser.error(f"{problem}; run check_devices.py before building an upload")
    signer = args.developer_key.expanduser().resolve() if args.developer_key else None
    if not signer or not signer.is_file() or under_git_directory(signer):
        parser.error("An existing DER signing key outside a Git checkout is required")
    compiler = shutil.which(args.monkeyc)
    if not compiler:
        parser.error("Connect IQ compiler unavailable; set --monkeyc or add monkeyc to PATH")
    output = args.output_dir.expanduser().resolve()
    if under_git_directory(output):
        parser.error("Choose an output directory outside a Git checkout")
    server = None
    plugin_server = None
    if args.plugin_server and not args.server:
        parser.error("--plugin-server requires --server")
    if args.server:
        try:
            server = validate_server(args.server)
            plugin_server = validate_server(args.plugin_server) if args.plugin_server else None
        except ValueError as error:
            parser.error(str(error))
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    if output.stat().st_mode & 0o077:
        parser.error("Use a private output directory (mode 0700)")

    with tempfile.TemporaryDirectory(prefix="coach-ciq-") as tmp:
        # Everything below reads this copy, so an edit made meanwhile cannot reach the build.
        checked = snapshot(Path(tmp) / "checked")
        if args.package or args.beta:
            problem = device_check_problem(root=checked)
            if problem:
                raise SystemExit(f"{problem}; run check_devices.py before building an upload")
        project = Path(tmp) / "project"
        for name in ("source", "resources", "resources-zht"):
            shutil.copytree(checked / name, project / name)
        for name in ("manifest.xml", "monkey.jungle"):
            shutil.copyfile(checked / name, project / name)
        if args.demo:
            shutil.copytree(checked / "demo", project / "demo")
            script = project / "demo" / "DemoField.mc"
            script.write_text(with_stops(script.read_text(encoding="utf-8"), args.stops, args.stride), encoding="utf-8")
            with (project / "monkey.jungle").open("a", encoding="utf-8") as jungle:
                jungle.write("base.sourcePath = source;demo\nbase.excludeAnnotations = live\n")
        if args.test:
            shutil.copytree(checked / "tests", project / "tests")
            with (project / "monkey.jungle").open("a", encoding="utf-8") as jungle:
                jungle.write("base.sourcePath = source;tests\n")
        if args.beta:
            manifest = project / "manifest.xml"
            manifest.write_text(beta_manifest(manifest.read_text(encoding="utf-8"),
                                              list(dict.fromkeys(args.device or DEFAULT_DEVICES))), encoding="utf-8")
            for strings in project.glob("resources*/strings/strings.xml"):
                strings.write_text(beta_name(strings.read_text(encoding="utf-8")), encoding="utf-8")
        if args.version:
            manifest = project / "manifest.xml"
            try:
                manifest.write_text(with_version(manifest.read_text(encoding="utf-8"), args.version), encoding="utf-8")
                stamp = project / "source" / "AppVersion.mc"
                stamp.write_text(with_app_version(stamp.read_text(encoding="utf-8"), args.version), encoding="utf-8")
            except ValueError as error:
                parser.error(str(error))
        if server:
            constant = project / "source" / "Server.mc"
            text = constant.read_text(encoding="utf-8")
            properties = project / "resources" / "settings" / "properties.xml"
            try:
                constant.write_text(with_test_servers(text, server, plugin_server), encoding="utf-8")
                properties.write_text(with_connector(properties.read_text(encoding="utf-8"), server),
                                      encoding="utf-8")
            except ValueError as error:
                raise SystemExit(str(error)) from None
        # The type check takes about five minutes a watch, the rest of the compiler half a minute. It
        # also changes the code a little, so what is uploaded, and the demo that checks it, keep it.
        level = "0" if args.test or args.no_type_check else "1"
        base = [str(Path(compiler).resolve()), "-f", "monkey.jungle", "-y", str(signer), "-l", level, "-w"]
        if args.package or args.beta:
            built = project / ("CoachBeta.iq" if args.beta else "Coach.iq")
            builds = [("beta" if args.beta else "store", base + ["-e", "-r", "-o", str(built)], built)]
        else:
            name = "CoachTest.prg" if args.test else ("CoachDemo.prg" if args.demo else "Coach.prg")
            builds = [(device, base + ["-d", device, "-o", str(project / device / name), "-t" if args.test else "-r"],
                       project / device / name)
                      for device in dict.fromkeys(args.device or DEFAULT_DEVICES)]
        for label, command, built in builds:
            built.parent.mkdir(exist_ok=True)
            if subprocess.run(command, cwd=project).returncode or not built.is_file():
                raise SystemExit(f"Build failed for {label}.")
            target = output / label
            target.mkdir(exist_ok=True, mode=0o700)
            shutil.copyfile(built, target / built.name)
            print(f"Built {target / built.name}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
