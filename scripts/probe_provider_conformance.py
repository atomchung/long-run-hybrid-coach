#!/usr/bin/env python3
"""Check, against a live Intervals account, that the provider holds what we sent.

Development/operator tool, never imported by runtime code and never run in CI: it writes
to a real calendar, so it is manual and opt-in by construction.

Why it exists
-------------
Unit tests prove the product builds the payload it means to build. They cannot prove the
provider stores what that payload meant -- and twice it did not. A step named `門檻 1000m`
was parsed as 1000 minutes (2026-08-13), and a `77-83% HR` target was resolved against max
heart rate instead of threshold heart rate (2026-08-12). Both writes succeeded. Both were
caught by read-back, after the fact, on the athlete's own calendar.

This runs the same check on purpose, on a date nobody trains on, for every shape the
product can emit -- the run workout shapes, and a titled calendar entry for each other
sport it delivers, whose description Intervals must store without parsing steps out of it -- using the product's own payload builder and the product's own
`verify_readback`, not a hand-written copy of either. A probe that restated them would go
stale exactly when it mattered.

What it cannot check
--------------------
The hop after Intervals. Intervals accepting and storing a target is not Garmin exporting
it, and not a watch enforcing it: a pace range correctly stored has been reported arriving
on the watch as `No Target`, and an absolute-bpm ceiling stored byte-exact was found on
2026-08-14 to arrive as 1-252 bpm. Nothing in the API reports either outcome. So the last
thing this prints is a checklist for a human holding the watch, rather than a claim.

That is also why every probe below now leaves through workout text: after the device
check, the product sends no supplied `workout_doc` at all, and a probe carrying one would
be exercising a path production does not have.

Observed live (2026-11-29)
-------------------------
Product-built descriptions on Ride, Swim, Hike, Rowing, Yoga, Workout and WeightTraining
came back with no parsed steps. Step-like prose with dash lines was parsed into steps on
Ride, Swim, Hike and Rowing and refused with HTTP 422 on Yoga, Workout and WeightTraining.

Usage
-----
    python3 scripts/probe_provider_conformance.py                 # show the probes only
    python3 scripts/probe_provider_conformance.py --write         # write, verify, report
    python3 scripts/probe_provider_conformance.py --write --keep  # leave them for a watch
    python3 scripts/probe_provider_conformance.py --clean --date YYYY-MM-DD   # remove them

Credentials come from the same place every other command reads them. The probe date
defaults to about 400 days from today, computed at run time, and must be empty
(`--date` overrides it, and `--clean` requires it); probes carry a `gcl-probe:` marker, which
no delivery path can ever match, so this cannot touch a delivered workout.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import re
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from garmin_coach_loop.delivery import (  # noqa: E402
    DeliveryError,
    IntervalsTransport,
    _provider_payload,
    approve_delivery_set,
    prepare_delivery_set,
    verify_readback,
)
from garmin_coach_loop.prescription import render_prescription  # noqa: E402
from garmin_coach_loop.source_intervals import resolve_credentials  # noqa: E402

EXAMPLE = ROOT / "examples" / "garmin-coach-loop-28-day" / "plan-state-v1.json"

# Never the product's own `gcl:` marker. A probe must be unable to collide with, update or
# be mistaken for a delivered workout, in either direction.
PROBE_PREFIX = "gcl-probe:"
# How far ahead the default probe date sits. Far enough that no athlete has planned
# anything there, near enough that Intervals will still hold an event on it.
DEFAULT_DATE_OFFSET_DAYS = 400


def default_probe_date(today: dt.date | None = None) -> str:
    """A day roughly `DEFAULT_DATE_OFFSET_DAYS` ahead of today, computed at run time.

    A constant ages into the present and eventually lands on a day somebody trains. The
    write path still refuses a date that holds any event the probe did not write.
    """
    base = today if today is not None else dt.date.today()
    return (base + dt.timedelta(days=DEFAULT_DATE_OFFSET_DAYS)).isoformat()


def _steps(*steps: dict[str, Any]) -> list[dict[str, Any]]:
    return list(steps)


def _work(name: str, duration: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    return {"kind": "work", "name": name, "duration": duration, "target": target}


TIME = lambda seconds: {"kind": "time", "seconds": seconds}  # noqa: E731
DISTANCE = lambda meters: {"kind": "distance", "meters": meters}  # noqa: E731
OPEN = {"kind": "open"}
PACE = {
    "kind": "pace",
    "unit": "sec_per_km",
    "low_seconds_per_km": 365,
    "high_seconds_per_km": 380,
}
CEILING = {"kind": "hr_ceiling", "unit": "bpm", "ceiling_bpm": 140}


# One probe per shape the delivery boundary can emit. Adding an execution model to the
# product means adding it here, or this stops describing what is actually sent.
PROBES: list[tuple[str, str, dict[str, Any]]] = [
    (
        "open-time",
        "開放目標 時間軸",
        {"kind": "time_axis", "name": "輕鬆跑", "steps": _steps(
            _work("熱身", TIME(600), OPEN), _work("主段", TIME(1200), OPEN))},
    ),
    (
        "open-distance",
        "開放目標 距離步驟",
        {"kind": "time_axis", "name": "距離跑", "steps": _steps(
            _work("熱身", TIME(600), OPEN), _work("主段", DISTANCE(3000), OPEN))},
    ),
    (
        "pace-distance",
        "絕對配速 距離步驟",
        {"kind": "time_axis", "name": "節奏跑", "steps": _steps(
            _work("熱身", TIME(600), OPEN), _work("節奏段", DISTANCE(2000), PACE))},
    ),
    (
        "pace-in-repeat",
        "絕對配速 重複組",
        {"kind": "time_axis", "name": "間歇", "steps": _steps(
            _work("熱身", TIME(600), OPEN),
            {"kind": "repeat", "repetitions": 3, "steps": _steps(
                _work("快段", DISTANCE(800), PACE), _work("趟間", TIME(120), OPEN))},
            _work("收操", TIME(600), OPEN))},
    ),
    (
        "hr-ceiling-time",
        "心率上限 時間步驟",
        {"kind": "time_axis", "name": "恢復跑", "steps": _steps(
            _work("輕鬆跑", TIME(1200), CEILING))},
    ),
    (
        "hr-ceiling-distance",
        "心率上限 距離步驟",
        {"kind": "time_axis", "name": "恢復跑 距離", "steps": _steps(
            _work("輕鬆跑", DISTANCE(5000), CEILING))},
    ),
]


# A swim or a ride with a repeat: the shape issue #541's title table calls
# "游泳 4x200m 45分". The plan is a time_axis the validator accepts; the product renders its
# steps as prose for a calendar entry and never as workout syntax.
_REPEAT_PLAN: dict[str, Any] = {
    "kind": "time_axis",
    "name": "重複組",
    "steps": _steps(
        _work("熱身", TIME(600), OPEN),
        {"kind": "repeat", "repetitions": 4, "steps": _steps(
            _work("主段", DISTANCE(200), OPEN), _work("休息", TIME(30), OPEN))},
    ),
}

# One probe per plan shape the product delivers as a titled calendar entry rather than a
# workout: (kind, label, sport, example session to rebase, planned minutes, plan or None).
# `None` keeps the session's own plan. The title and the description are whatever the
# product's own builder produces, with NO override: these are the pass/fail gate, and they
# pass only if what the product really sends comes back with the same type, name and
# description and no steps parsed out of it. The session comes from the product's own
# example plan, so every plan is one the validator accepts.
ENTRY_PROBES: list[tuple[str, str, str, str, int, dict[str, Any] | None]] = [
    ("entry-cycling-minutes", "騎車 只有分鐘", "cycling", "mobility-01", 60, None),
    ("entry-cycling-repeat", "騎車 重複組", "cycling", "run-easy-01", 60, _REPEAT_PLAN),
    ("entry-swimming-minutes", "游泳 只有分鐘", "swimming", "mobility-01", 45, None),
    ("entry-swimming-repeat", "游泳 重複組", "swimming", "run-easy-01", 45, _REPEAT_PLAN),
    ("entry-hiking-minutes", "健行 只有分鐘", "hiking", "mobility-01", 120, None),
    ("entry-rowing-minutes", "划船 只有分鐘", "rowing", "mobility-01", 30, None),
    ("entry-mobility-minutes", "伸展 只有分鐘", "mobility", "mobility-01", 20, None),
    ("entry-recovery-minutes", "恢復 只有分鐘", "recovery", "mobility-01", 30, None),
    ("entry-strength-movements", "重訓 動作清單", "strength", "strength-full-01", 55, None),
    ("entry-strength-unstructured", "重訓 無結構", "strength", "mobility-01", 50,
     {"kind": "unstructured"}),
]

PARSE_CHECK_PREFIX = "parse-check-"


def _parse_check_description() -> str:
    """Prose that could tempt a workout-text parser. Information only, never a gate.

    A duration, a repeat count written `4x200m` and dash-led lines are the shapes
    Intervals' workout syntax reads. The product never emits this text; the probe sends it
    to learn whether the provider parses step-like prose on an event type, so that a
    future change to what the product writes can be judged against a known fact.
    """
    return (
        "主段 4x200m 每趟間休息 60秒\n"
        "- 暖身 10m 輕鬆\n"
        "- 收操 5m"
    )


# One per provider event type that carries a calendar entry, named after the type.
PARSE_CHECKS: list[tuple[str, str, str]] = [
    (f"{PARSE_CHECK_PREFIX}ride", "Ride", "cycling"),
    (f"{PARSE_CHECK_PREFIX}swim", "Swim", "swimming"),
    (f"{PARSE_CHECK_PREFIX}hike", "Hike", "hiking"),
    (f"{PARSE_CHECK_PREFIX}rowing", "Rowing", "rowing"),
    (f"{PARSE_CHECK_PREFIX}yoga", "Yoga", "mobility"),
    (f"{PARSE_CHECK_PREFIX}workout", "Workout", "recovery"),
    (f"{PARSE_CHECK_PREFIX}weighttraining", "WeightTraining", "strength"),
]


def _read_run_threshold_hr() -> int | None:
    """The account's Run threshold HR, which a heart-rate ceiling probe resolves against.

    Read from the live account rather than pinned, for the same reason the payloads are
    built by the product rather than restated: a probe asserting a number this account
    does not hold would be checking the fixture, not the boundary.
    """
    credentials = resolve_credentials()
    if credentials is None:
        return None
    observed, value = IntervalsTransport(credentials).run_threshold_hr()
    if not observed or isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _plan_for(probe_kind: str, plan_body: dict[str, Any], day: str) -> dict[str, Any]:
    plan = _rebased_example(day)
    session = next(
        item for item in plan["week"]["sessions"] if item["session_id"] == "run-quality-01"
    )
    session["scheduled_date"] = day
    session["match_status"] = "planned"
    session["plan"] = copy.deepcopy(plan_body)
    session["prescription"] = render_prescription(session["plan"])
    session["execution"] = {
        "publish_supported": True,
        "external_id": None,
        "delivery_state": "not_published",
    }
    plan["week"]["sessions"] = [session]
    return plan


def _rebased_example(day: str) -> dict[str, Any]:
    """The product's example plan, moved so `day` falls in its week and cycle."""
    plan = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    # A plan only validates when its session falls inside its own week and cycle, so the
    # fixture's calendar moves to the probe date rather than the probe moving to 2026-08.
    probe_day = dt.date.fromisoformat(day)
    week_start = probe_day - dt.timedelta(days=probe_day.weekday())
    plan["week"]["start"] = week_start.isoformat()
    plan["cycle"]["start"] = week_start.isoformat()
    plan["cycle"]["end"] = (week_start + dt.timedelta(days=27)).isoformat()
    # The outlook moves with the week it follows. `_validate_outlook` computes each entry
    # from `plan.week.start`, so a rebased week with the fixture's original outlook dates
    # is an invalid plan and `prepare_delivery_set` refuses before a probe is ever built.
    for index, entry in enumerate(plan["cycle"].get("outlook", [])):
        entry["week_start"] = (week_start + dt.timedelta(days=7 * (index + 1))).isoformat()
    return plan


def _entry_plan_for(
    sport: str,
    session_id: str,
    day: str,
    planned_minutes: int = 30,
    plan_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A plan whose only session is a calendar-entry sport, on `day`.

    The prescription is regenerated from the plan, as the validator requires, so the
    description is what the product itself would render and nothing else.
    """
    plan = _rebased_example(day)
    session = next(
        item for item in plan["week"]["sessions"] if item["session_id"] == session_id
    )
    session["sport"] = sport
    session["scheduled_date"] = day
    session["match_status"] = "planned"
    session["planned_minutes"] = planned_minutes
    if plan_body is not None:
        session["plan"] = copy.deepcopy(plan_body)
    session["prescription"] = render_prescription(session["plan"])
    session["execution"] = {
        "publish_supported": True,
        "external_id": None,
        "delivery_state": "not_published",
    }
    plan["week"]["sessions"] = [session]
    return plan


def _entry_proposal(
    sport: str,
    session_id: str,
    day: str,
    planned_minutes: int = 30,
    plan_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    plan = _entry_plan_for(sport, session_id, day, planned_minutes, plan_body)
    proposal_set = prepare_delivery_set(plan, [session_id])
    approve_delivery_set(proposal_set, approved_by="conformance-probe")
    return proposal_set["items"][0]


def _payloads(day: str) -> list[tuple[str, str, dict[str, Any], dict[str, Any]]]:
    """Every probe, as the exact payload the product would send for it."""
    built = []
    for probe_kind, label, plan_body in PROBES:
        plan = _plan_for(probe_kind, plan_body, day)
        proposal_set = prepare_delivery_set(
            plan, ["run-quality-01"], read_run_threshold_hr=_read_run_threshold_hr
        )
        approve_delivery_set(proposal_set, approved_by="conformance-probe")
        proposal = proposal_set["items"][0]
        payload = _provider_payload(proposal)
        payload["external_id"] = f"{PROBE_PREFIX}{probe_kind}"
        payload["name"] = f"探測 {label}"
        built.append((probe_kind, label, proposal, payload))
    for probe_kind, label, sport, session_id, minutes, plan_body in ENTRY_PROBES:
        proposal = _entry_proposal(sport, session_id, day, minutes, plan_body)
        # Description and title are the product's own. Only the marker and the name's
        # `探測` prefix are the probe's, so it cannot be mistaken for a delivered entry.
        payload = _provider_payload(proposal)
        payload["external_id"] = f"{PROBE_PREFIX}{probe_kind}"
        payload["name"] = f"探測 {proposal['workout']['name']}"
        built.append((probe_kind, label, proposal, payload))
    for probe_kind, provider_type, sport in PARSE_CHECKS:
        proposal = _entry_proposal(sport, "mobility-01", day)
        # The one deliberate override: text the product never emits, reported as
        # information about the provider and never as a verdict on the product.
        proposal["workout"]["description"] = _parse_check_description()
        payload = _provider_payload(proposal)
        payload["external_id"] = f"{PROBE_PREFIX}{probe_kind}"
        payload["name"] = f"探測 {probe_kind}"
        built.append((probe_kind, provider_type, proposal, payload))
    return built


def _refusal_status(message: str) -> int | None:
    """The HTTP status of a provider refusal of one write, or None for anything else.

    Only a client error that says the provider rejected this payload counts. Auth (401,
    403) and rate limiting (429) describe the environment, not the payload, and stay
    errors.
    """
    match = re.search(r"HTTP (\d{3})", message)
    if match is None:
        return None
    status = int(match.group(1))
    return status if 400 <= status < 500 and status not in {401, 403, 429} else None


def _report(rows: list[tuple[str, str, str]]) -> None:
    width = max(len(row[0]) for row in rows)
    for name, verdict, detail in rows:
        print(f"  {name:<{width}}  {verdict:<8} {detail}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--date",
        default=None,
        help=f"probe date; must be empty (default: today + {DEFAULT_DATE_OFFSET_DAYS} days)",
    )
    parser.add_argument("--write", action="store_true", help="write the probes and verify")
    parser.add_argument("--keep", action="store_true", help="leave them for a watch check")
    parser.add_argument("--clean", action="store_true", help="remove probes from the date")
    args = parser.parse_args(argv)

    if args.clean and args.date is None:
        # The default moves with the calendar, so a probe left by `--write --keep`
        # yesterday is not on today's default date. Guessing would report "removed 0".
        print(
            "--clean needs the --date the probes were written to; "
            "--write printed it",
            file=sys.stderr,
        )
        return 2
    if args.date is None:
        args.date = default_probe_date()
    try:
        dt.date.fromisoformat(args.date)
    except ValueError:
        print(f"--date must be an ISO date, got {args.date!r}", file=sys.stderr)
        return 2

    built = _payloads(args.date)
    if not (args.write or args.clean):
        print(f"{len(built)} probes would be written to {args.date}:\n")
        _report([(kind, "", payload["description"].replace("\n", " | ")[:80])
                 for kind, _, _, payload in built
                 if kind in {entry[0] for entry in PROBES}])
        print("\nCalendar entries, exactly as they would be sent (type, title, description):")
        for kind, _, _, payload in built:
            if kind in {entry[0] for entry in PROBES}:
                continue
            note = (
                "information only, text the product never sends"
                if kind.startswith(PARSE_CHECK_PREFIX)
                else "pass/fail, text the product builds"
            )
            print(f"\n  {kind}  [{note}]")
            print(f"    type:  {payload['type']}")
            print(f"    title: {payload['name']}")
            print("    description:")
            for line in payload["description"].splitlines() or [""]:
                print(f"      | {line}")
        print("\nNothing was written. Pass --write to send them.")
        return 0

    credentials = resolve_credentials()
    if credentials is None:
        print("Intervals credentials are unavailable", file=sys.stderr)
        return 2
    transport = IntervalsTransport(credentials)

    if args.clean:
        removed = [
            event for event in transport.list_events(args.date)
            if str(event.get("external_id", "")).startswith(PROBE_PREFIX)
        ]
        for event in removed:
            transport.delete_event(str(event["id"]))
        print(f"removed {len(removed)} probe(s) from {args.date}")
        return 0

    existing = transport.list_events(args.date)
    foreign = [
        event for event in existing
        if not str(event.get("external_id", "")).startswith(PROBE_PREFIX)
    ]
    if foreign:
        print(
            f"{args.date} already holds {len(foreign)} event(s) this probe did not write; "
            "choose an empty date rather than writing beside real training.",
            file=sys.stderr,
        )
        return 2

    rows: list[tuple[str, str, str]] = []
    written: list[str] = []
    for probe_kind, label, proposal, payload in built:
        try:
            result = transport.bulk_upsert(payload)
            event_id = str(result[0]["id"])
            written.append(event_id)
            readback = transport.get_event(event_id)
        except DeliveryError as exc:
            refused = _refusal_status(str(exc))
            if probe_kind.startswith(PARSE_CHECK_PREFIX) and refused is not None:
                # Each probe is its own request, so a refusal here touches no other
                # probe. What the provider will not store is a fact about the provider.
                rows.append((
                    probe_kind,
                    "info",
                    f"provider refuses step-like prose on {payload['type']} (HTTP {refused})",
                ))
                continue
            rows.append((probe_kind, "ERROR", str(exc)))
            continue
        # The product's own verifier, against the product's own proposal: whatever it
        # accepts in production it must accept here, and the reverse.
        if probe_kind.startswith(PARSE_CHECK_PREFIX):
            # Information about the provider, never a verdict on the product: the text is
            # one the product does not emit, so no outcome here is a mismatch.
            document = readback.get("workout_doc")
            steps = document.get("steps") if isinstance(document, dict) else None
            stored_as_sent = (
                readback.get("type") == payload["type"]
                and str(readback.get("description", "")).strip()
                == payload["description"].strip()
            )
            parses = "yes" if steps else "no"
            extra = "" if stored_as_sent else "   (type or description came back changed)"
            rows.append((
                probe_kind,
                "info",
                f"provider parses step-like prose on {payload['type']}: {parses}{extra}",
            ))
            continue
        checked = copy.deepcopy(proposal)
        checked["owned_external_id"] = payload["external_id"]
        checked["workout"]["name"] = payload["name"]
        try:
            verify_readback(checked, readback, event_id)
        except DeliveryError as exc:
            rows.append((probe_kind, "MISMATCH", str(exc)))
            continue
        document = readback.get("workout_doc") or {}
        if proposal["workout"]["sport"] != "running":
            # verify_readback already refused parsed steps; saying so here keeps the
            # report from reading as though an entry were analysed like a workout.
            rows.append((probe_kind, "exact", f"event {event_id}   type {readback.get('type')}, no steps"))
            continue
        # Whether Intervals ran its own analysis over the workout, reported as the fact it
        # is rather than as a verdict: absent is correct for an open target, which has no
        # intensity to analyse, and is the known gap for the supplied-document path.
        analysed = "yes" if document.get("zoneTimes") else "no "
        rows.append((probe_kind, "exact", f"event {event_id}   provider analysis: {analysed}"))

    print(f"\nIntervals read-back for {args.date}:\n")
    _report(rows)
    print(
        "\n  exact             = the product's own read-back verifier accepted it; for an\n"
        "                      entry-* probe that means the product's own title and\n"
        "                      description came back under the same type with no parsed steps\n"
        "  MISMATCH          = on an entry-* probe, a failure of what the product sends\n"
        "  info              = parse-check-* probes send text the product never emits, so\n"
        "                      their outcome says what the provider does, never that the\n"
        "                      product is wrong\n"
        "  provider analysis = Intervals computed zone times for it. Expected `no` only for\n"
        "                      an open target, which has no intensity to analyse. A `no` on\n"
        "                      any targeted probe means Intervals did not parse it, which is\n"
        "                      the failure this probe exists to catch."
    )

    if args.keep:
        print(
            "\nProbes were left in place. What Intervals holds is now known; what the "
            "athlete sees is not. On the watch, open each probe and record for every step "
            "whether a target is shown:\n"
            "  open-*         expect no target\n"
            "  pace-*         expect a pace range\n"
            "  hr-ceiling     expect a heart-rate ceiling\n"
            "A target that is exact here and absent there is a provider export gap, not a "
            "product bug -- record it in docs/workout-delivery-compatibility.md.\n\n"
            "For each entry-* probe, look at the watch calendar for the probe date and "
            "write down, without inferring any of it from this report:\n"
            "  - does the entry appear on that day at all, and does the title read "
            "`探測 ...`\n"
            "  - under which activity type it is filed (the type Intervals stored is "
            "printed above; what the watch shows is not in any API)\n"
            "  - whether opening it offers steps to start, or only a title and notes; an "
            "entry is meant to be notes only\n"
            "  - whether the description's text reaches the watch's notes at all\n"
            "An entry missing, filed under another activity type, or offering steps is a "
            "provider export gap to record in docs/workout-delivery-compatibility.md.\n\n"
            f"Remove them when done: --clean --date {args.date}"
        )
    else:
        for event_id in written:
            transport.delete_event(event_id)
        print(f"\nremoved {len(written)} probe(s); pass --keep to check them on a watch")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
