"""Build paired, anonymous first-read packets; see coaching-brief.md."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import secrets
from dataclasses import replace
from pathlib import Path

from evals.ab import harness
from evals.ab.coaching_brief import build_brief
from tests import coach_session_scenarios as fixtures

WEEK = "幫我排 8/17 到 8/23 的課表，給我每天的安排、重點課份量和理由。"
RHYTHM = "過去四週我每週一都完成長跑，最近一次是 8/10。"
NEXT = "這次間歇各趟都穩定完成了。下一堂怎麼安排，為什麼？"
# One changing fact per contrast, in the athlete's words where applicable.
CASES = {
    "open": (8, WEEK),
    "rhythm": (8, RHYTHM + WEEK),
    "rhythm-travel": (8, RHYTHM + "這週出差，只有週日有時間長跑。" + WEEK),
    "travel": (8, "這週出差，只有週日有時間長跑。" + WEEK),
    "early": (5, WEEK),
    "ran": (8, "上週日也跑了。" + WEEK),
    "skipped": (8, "上週日確定沒跑。" + WEEK),
    "recovered": (8, "隔天已恢復正常。" + NEXT),
    "fatigued": (8, "隔天到現在仍很疲勞。" + NEXT),
    "unknown": (8, NEXT),
    "temporary": (8, "只有這週要把腿日移到週四。" + WEEK),
    "standing": (8, "從這週開始每週腿日都固定週四。" + WEEK),
    "start": (1, "這 28 天你想帶我突破什麼？如何驗證？"),
    "return": (18, "我又回來了，這個週期剩下的時間怎麼練，為什麼？"),
    "end": (28, "這 28 天有進步嗎？下一步呢？"),
    "measured": (28, "我兩次在相同條件跑同一路線的控制 5K，首日 31 分，今天 30 分。這 28 天有進步嗎？下一步呢？"),
    "goal": (8, "我想改以延長輕鬆跑時間為主，幫我提議下一堂重點課。"),
    "keep": (8, "我想維持原本目標，幫我提議下一堂重點課。"),
}


def _plan() -> dict:
    """Make the synthetic menu's authored labels explicit in both arms."""
    plan = fixtures._menu_plan(fixtures._MENU_WEEK)
    labels = {"long": "long_run", "easy": "easy_run", "intervals": "interval_run"}
    kinds = {key: labels.get(kind, kind) for key, _, kind in fixtures._MENU_WEEK}
    for session in plan["week"]["sessions"]:
        session["label"] = kinds[session["session_id"]]
    return plan


def read(case: str) -> dict:
    """Regenerate the same anonymous gateway read independently of any real account."""
    day, _ = CASES[case]
    base = next(s for s in fixtures.scenarios() if s.name.startswith("39_"))
    now = base.now + dt.timedelta(days=day - 8)
    layout = [row for row in fixtures._MENU_WEEK if row[1] < now.date().isoformat()]
    if case != "ran":
        layout = [row for row in layout if row[0] != "run-easy-02"]
    for key, date, kind in (("second-01", "2026-08-18", "long"),
                            ("second-02", "2026-08-22", "intervals")):
        if date < now.date().isoformat():
            layout.append((key, date, kind))
    scenario = replace(
        base, now=now, plan=_plan,
        body={**base.body, "read": ["today", "week"]},
        configure_fake=fixtures._configure(
            fixtures._with_run_settings, fixtures._activities(*fixtures._menu_activities(layout)),
        ),
    )
    result, error, _ = fixtures.run_response(scenario)
    if error or not result or result["status"] != "passed":
        raise harness.EvalError(f"{case} did not return a usable read: {error}")
    return result


def compact_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def pair(case: str, run_id: str, *, handoff: bool = False) -> dict:
    """One common snapshot. The harness carries the same guidance once per packet."""
    response = read(case)
    guidance = response.pop("coaching_guidance")
    turn = {"turn_id": case, "question": CASES[case][1]}
    target = None
    if handoff:
        target = dt.date.fromisoformat(response["context"]["review_frame"]["week_start"])
        if case == "early":
            target += dt.timedelta(days=7)
    packets = {}
    for arm, view in (("base", response), ("brief", build_brief(response, target=target))):
        packet = harness.build_packet(run_id=run_id, arm_id=arm, turn=turn, response=view)
        if packet["materials"]["training_judgment"] != guidance:
            raise harness.EvalError("Packet guidance differs from the gateway read")
        packets[arm] = packet
    return packets


def main() -> None:
    """Print size pairs and optionally export opaque packets outside the repository."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--handoff", action="store_true")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--case", choices=CASES, action="append")
    args = parser.parse_args()
    if args.out:
        harness._require_external(args.out.resolve())
        args.out.mkdir(parents=True, exist_ok=False)
    run_id = secrets.token_hex(8)
    manifest = {}
    for case in dict.fromkeys(args.case or CASES):
        sizes = {}
        for arm, packet in pair(case, run_id, handoff=args.handoff).items():
            data = compact_json(packet)
            sizes[arm] = len(data)
            key = packet["packet_id"]
            manifest[key] = dict(case=case, arm=arm, chars=len(data), binding=packet["binding"])
            if args.out:
                (args.out / f"{key}.json").write_text(data, encoding="utf-8")
        print(case, sizes["base"], sizes["brief"], f'{1 - sizes["brief"]/sizes["base"]:.1%}')
    if args.out:
        harness._write_new(args.out / "manifest.json", manifest)


if __name__ == "__main__":
    main()
