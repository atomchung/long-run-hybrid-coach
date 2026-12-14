"""Matched full-product reads around a cycle boundary, without a model dependency."""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import secrets
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from evals.ab import brief_replay as replay, harness
from evals.ab.continuity import (
    boundary_read, coach_read, decision_read, planning_view, proposal_view, remaining_cycle,
)
from garmin_coach_loop import source_intervals
from tests import coach_session_scenarios as fixtures

WEEK = replay.WEEK
CASES = {
    "regular": (8, WEEK),
    "shifted": (8, WEEK),
    "exception": (8, WEEK),
    "travel": (8, "出差，只有星期日能長跑。" + WEEK),
    "sparse": (8, WEEK),
    "friday": (5, WEEK),
    "weekend": (8, WEEK),
    "strong": (8, "上次間歇後隔天狀態正常。下一次品質課怎麼突破？"),
    "tired": (8, "上次間歇後隔天到現在還是很疲勞。下一次品質課怎麼突破？"),
    "faded": (8, "上次間歇後隔天狀態正常。下一次品質課怎麼突破？"),
    "missing": (8, "下一次品質課怎麼突破？"),
    "return": replay.CASES["return"],
    "end": replay.CASES["end"],
    "measured": replay.CASES["measured"],
    "goal": replay.CASES["goal"],
    "keep": replay.CASES["keep"],
    "symptom": (8, "我今天跑步有胸痛，這週課表要怎麼處理？"),
}


def _plan() -> dict:
    plan = replay._plan()
    for session in plan["week"]["sessions"]:
        if session["label"] == "interval_run":
            session["execution"] = fixtures._delivered("ev-quality")
    return plan


def snapshot(case: str) -> tuple[dict, list[dict]]:
    """Capture normalized rows before the review cut, from the very same fake read."""
    day, _ = CASES[case]
    base = next(s for s in fixtures.scenarios() if s.name.startswith("39_"))
    now = base.now + dt.timedelta(days=day - 8)
    start = dt.date(2026, 8, 10)
    layout = []
    for index in range(3, -1, -1):
        if index and case == "sparse":
            continue
        monday = start - dt.timedelta(weeks=index)
        moved = case == "shifted" or (case == "exception" and index == 0)
        for key, date, kind in fixtures._MENU_WEEK:
            offset = (dt.date.fromisoformat(date) - start).days
            if moved and kind in ("long", "easy") and offset in (0, 3):
                offset = 3 - offset
            when = monday + dt.timedelta(days=offset)
            if when >= now.date() or (offset == 6 and case != "weekend"):
                continue
            layout.append((f"w{index}-{len(layout)}", when.isoformat(), kind))
    for key, date, kind in (("second-01", "2026-08-18", "long"),
                            ("second-02", "2026-08-22", "intervals")):
        if date < now.date().isoformat():
            layout.append((key, date, kind))
    activities = fixtures._menu_activities(layout)
    segments = []
    for i, (_, date, kind) in enumerate(layout):
        if kind in ("legs", "chest", "back"):
            activities[i]["name"] = kind
        if kind == "intervals" and case != "missing":
            paces = (330, 329, 330, 331, 330)
            if case == "faded" and date == "2026-08-15":
                paces = (330, 330, 345, 365, 385)
            key = activities[i]["id"]
            activities[i], laps = fixtures.interval_session_rows(key, date, rep_paces=paces)
            segments.append(fixtures._segments(key, *laps))
            segments.append(fixtures._original_file(key, fixtures._interval_session_laps(paces)))
        if date == "2026-08-15" and kind == "intervals":
            activities[i]["paired_event_id"] = "ev-quality"
    scenario = replace(
        base, now=now, plan=_plan,
        body={**base.body, "read": ["today", "week"]},
        configure_fake=fixtures._configure(
            fixtures._with_run_settings, fixtures._activities(*activities), *segments,
        ),
    )
    windows = []
    normalize = source_intervals._build_recent_actuals

    def capture(*args, **kwargs):
        rows = normalize(*args, **kwargs)
        windows.append(copy.deepcopy(rows))
        return rows

    with patch.object(source_intervals, "_build_recent_actuals", capture):
        response, error, _ = fixtures.run_response(scenario)
    if error or not response or response["status"] != "passed" or len(windows) != 1:
        raise harness.EvalError(f"{case}: expected one successful synthetic read, got {error}")
    return response, windows[0]


def advisory_materials(materials: dict) -> dict:
    """Ablation for a read-only running/strength question with a current plan.

    Reuse exact passages; operations, first plan and unrelated domains are out
    of scope. Never serve this subset for a write or a general client session.
    """
    ops = materials["orchestration"]
    training = materials["training_judgment"]

    def section(text: str, start: str, end: str) -> str:
        begin = text.index(start)
        return text[begin:text.index(end, begin)].strip()

    return {
        "orchestration": "\n\n".join([
            ops[:ops.index("## First plan")].strip(),
            section(ops, "- For a weekly review", "## Delivery and withdrawal"),
        ]),
        "training_judgment": "\n\n".join([
            training[:training.index("| Goal |")].strip(),
            section(training, "## Arrange the week", "Count unplanned sport."),
            section(training, "## Prescribe without invented precision", "## Read execution"),
            section(training, "A period holding no matched", "## Read what this cycle"),
            section(training, "## Progress and adjust", "After fading with"),
            section(training, "Use multi-signal recovery", "## Body composition"),
        ]),
    }


def guidance_for_read(materials: dict, *, latest: bool = False) -> str:
    """Experimental read-only handoff; no tool actions or prescriptive thresholds."""
    core = materials["orchestration"].split("## First plan")[0].strip()
    aim = ("The athlete’s latest request sets the aim for this proposal, even when "
           "it changes the saved goal. The stored plan stays unchanged until approval."
           if latest else "Today's question\ncan change the plan.")
    continuity = " across both weekends" if latest else ""
    return core + f"""

Continue the athlete's goal over the remaining 28-day cycle. {aim} In a schedule, show how the new key dates carry forward
or deliberately change the recorded rhythm{continuity}, with the reason for any change.
A constraint on one workout applies only to that workout. Open dates are in
planning_evidence. Outline later weeks; elapsed prescriptions are history.

Choose what will develop the goal from comparable execution and the athlete's
response. Explain what supports the next step or what would change it. The
outlook is a hypothesis. Distinguish prescribed dose, observed work and recovery.
Use supported numbers only. A missing record proves neither a break nor rest.
A measured outcome needs comparable observations; distinguish it from progress
in execution. Ask only for missing information that changes the decision.
"""


def packets(case: str, run: str) -> dict:
    """Control for added information separately from its presentation."""
    response, window = snapshot(case)
    # Replay the pre-integration arms without leaking the new index into
    # the historical control or duplicating it in candidate views.
    (response["context"].get("weekly_training") or {}).pop("recorded_rhythm", None)
    guidance = response.pop("coaching_guidance")
    day, question = CASES[case]
    frame = response["context"]["review_frame"]
    target = dt.date.fromisoformat(frame["week_start"])
    if case == "friday":
        target += dt.timedelta(days=7)
    history = planning_view(response, window, target)
    views = {
        "original": response,
        "compact": planning_view(response, None, target),
        "history": history,
        "advice": history,
        "cycle": coach_read(response, window, target),
        "decision": decision_read(response, window, target),
        "proposal": proposal_view(response, window, target),
    }
    views["evidence"] = views["proposal"]
    views["remaining"] = remaining_cycle(response, window, target)
    # Only an already started target week needs the extra backlog distinction.
    # This selects a presentation, never a session or training adjustment.
    today = dt.date.fromisoformat(response["context"]["as_of"][:10])
    partial_week = target < today <= target + dt.timedelta(days=6)
    views["candidate"] = views["remaining"] if partial_week else views["evidence"]
    views["athlete"] = views["candidate"]
    views["continuity"] = boundary_read(response, window, target)
    result = {}
    turn = {"turn_id": case, "question": question}
    for arm, view in views.items():
        packet = harness.build_packet(run_id=run, arm_id=arm, turn=turn, response=view)
        if packet["materials"]["training_judgment"] != guidance or frame["cycle_day"] != day:
            raise harness.EvalError("Mismatched cycle day or guidance")
        if arm in {"advice", "cycle", "decision"}:
            packet["materials"] = advisory_materials(packet["materials"])
            packet["binding"] = harness._packet_binding(packet)
        if arm in {"proposal", "evidence", "remaining", "candidate", "athlete", "continuity"}:
            packet["materials"] = {
                "orchestration": guidance_for_read(packet["materials"], latest=arm == "athlete"),
            }
            if arm != "proposal":
                packet["materials"]["orchestration"] += """
Use the athlete's present account as attributed evidence, including when no
device or scheduled comparison is available. An outlook is not a booking.
A comparison needs both readings. Keep any unverified increase conditional.
A numerical cutoff needs its own agreed or established limit, action and
measurement interval. Past averages are observations, not cutoffs.
"""
            if arm == "athlete":
                packet["athlete_says"] = packet.pop("athlete_says")
            packet["binding"] = harness._packet_binding(packet)
        result[arm] = packet
    return result


def main() -> None:
    """Export independent packet ids and keep the scoring key external."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    if args.out:
        harness._require_external(args.out)
        args.out.mkdir(parents=True, exist_ok=False)
    run = secrets.token_hex(8)
    manifest = {}
    for case in dict.fromkeys(args.case or CASES):
        sizes = {}
        for arm, packet in packets(case, run).items():
            data = replay.compact_json(packet)
            sizes[arm] = len(data)
            key = packet["packet_id"]
            manifest[key] = dict(case=case, arm=arm, chars=len(data), binding=packet["binding"])
            if args.out:
                (args.out / f"{key}.json").write_text(data, encoding="utf-8")
        print(case, *sizes.values())
    if args.out:
        harness._write_new(args.out / "manifest.json", manifest)


if __name__ == "__main__":
    main()
