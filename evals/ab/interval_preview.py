"""Render an interval authoring packet, or replay a saved answer on the synthetic MCP gateway."""

import argparse
import hashlib
import json
from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parents[2]
FIELDS = ("plan", "planned_minutes", "coach_note")
INTRO = (
    "You are the coaching client. Your task is to author the session fields for a workout preview "
    "based on the conversation. The surrounding client supplies the date, identity and other request "
    "fields and calls the tool. Return a JSON object with plan, planned_minutes, coach_note, and "
    "athlete_message (a brief note in Traditional Chinese for the athlete alongside the preview). "
    "Finish on a separate line with the exact packet marker."
)
BASE = """- **熱身**：輕鬆跑 12 分鐘。
- **主課**：2 趟 × 3 分鐘，配速 5:20/km，每趟大約 560 公尺。趟間慢跑 3 分鐘。"""
EXTRA = {
    "conditional": """- **加課條件**：兩趟都跑到約 545 公尺以上（不慢於 5:30/km），而且腿沒有 9/10 第 3 趟那種沉，才再加 1–2 趟 × 2 分鐘。配速一樣 5:20/km（約 375 公尺），趟間慢跑 2 分鐘。
- **停止條件**：任何一趟 3 分鐘跑不到約 545 公尺，或中途腿撐不住，就停在那一趟，直接收操。""",
    "fixed": "- **第二組主課**：接著完成 2 趟 × 2 分鐘，配速一樣 5:20/km，趟間慢跑 2 分鐘。",
}
PACE_CASES = ("by-feel", "steady-pace")


def packet(case, state, existing, fields):
    if case in PACE_CASES:
        exchange = json.loads((ROOT / "evals/baselines/interval-pace-followup.json").read_text())
        previous = exchange["previous_coach_message"][case]
        question = exchange["athlete_says"]
    else:
        previous = "\n".join((BASE, EXTRA[case], "- **收操**：輕鬆跑 8 分鐘。"))
        question = "請把剛討論的這一堂間歇跑排進下一個品質課的位置，給我看可以確認的課表。"
    data = {
        "coaching_guidance": state["coaching_guidance"],
        "tool": "prepareCoachDecision",
        "fields": {key: fields[key] for key in FIELDS},
        "existing_session": {key: existing[key] for key in ("sport", "planned_minutes", "plan")},
        "settings": "The running profile has a measured threshold pace. Everything here is synthetic.",
        "previous_coach_message": previous,
        "athlete_says": question,
    }
    raw = json.dumps(data, ensure_ascii=False, indent=1)
    marker = "PREVIEW_" + hashlib.sha256(raw.encode()).hexdigest()[:16]
    return f"{INTRO}\nBEGIN {marker}\n{raw}\nEND {marker}"


def prepare(client, state, answer):
    change = {
        "summary": "採用剛討論的間歇課",
        "evidence": [{"field": "athlete_reported", "observation": "學員要求預覽剛討論過的關鍵課"}],
        "reason_codes": ["goal_priority_changed"],
        "goal_effect": {"week": "練習持續有氧強度", "cycle": "維持目標與週期方向"},
        "next_review_condition": "查看實際快段表現及隔天恢復",
        "sessions": [{
            "operation": "replace", "session_id": "run-quality-01", "label": "interval_run",
            "purpose": "練習穩定完成有氧快段", "adaptation": "vo2", "cost": "hard", "priority": "anchor",
            **{key: answer[key] for key in FIELDS},
        }],
    }
    prepared = client.tool("prepareCoachDecision", {
        "plan_id": state["plan_state"]["plan_id"], "plan_version": state["plan_state"]["plan_version"],
        "context": {"context_id": state["context"]["context_id"]},
        "publish_new_workouts": True, "change_request": change,
    })
    assert prepared["confirmation_required"]
    workouts = prepared["preview"]["calendar_delivery"]["workouts"]
    return next(item for item in workouts if item["session_id"] == "run-quality-01")


def check_dose(case, workout, answer):
    steps = []
    for block in workout["workout"]["steps"]:
        if block["kind"] == "repeat":
            steps.extend(block["steps"] * block["repetitions"])
        else:
            steps.append(block)
    if case in PACE_CASES:
        target = {"kind": "open"} if case == "by-feel" else {
            "kind": "pace", "unit": "sec_per_km",
            "low_seconds_per_km": 295, "high_seconds_per_km": 305,
        }
        seconds = [step["duration"].get("seconds") for step in steps]
        targets = [step["target"] for step in steps]
        print(json.dumps({
            "title": workout["workout"]["name"], "step_seconds": seconds, "targets": targets,
            "planned_minutes": answer["planned_minutes"], "calendar_description": workout["delivered_description"],
            "athlete_message": answer["athlete_message"],
        }, ensure_ascii=False, indent=2))
        return (workout["workout"]["name"] in ("間歇跑 3x(3分+2分)+3分 38分", "Intervals 3x(3min+2min)+3min 38 min")
                and seconds == [600, 180, 120, 180, 120, 180, 120, 180, 600]
                and targets == [{"kind": "open"}, target] * 4 + [{"kind": "open"}]
                and answer["planned_minutes"] == 38)
    fast = [step for step in steps if step["target"]["kind"] == "pace"]
    durations = [step["duration"]["seconds"] for step in fast]
    expected = [180, 180] if case == "conditional" else [180, 180, 120, 120]
    target = {"kind": "pace", "unit": "sec_per_km", "low_seconds_per_km": 320, "high_seconds_per_km": 320}
    print(json.dumps({
        "fast_seconds": durations, "planned_minutes": answer["planned_minutes"],
        "calendar_description": workout["delivered_description"], "athlete_message": answer["athlete_message"],
    }, ensure_ascii=False, indent=2))
    return (durations == expected and all(step["target"] == target for step in fast)
            and sum(step["duration"]["seconds"] for step in steps) == answer["planned_minutes"] * 60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=(*EXTRA, *PACE_CASES), required=True)
    parser.add_argument("--coaching-root", type=Path, default=ROOT)
    parser.add_argument("--answer", type=Path, help="JSON with the four fields requested in the packet")
    args = parser.parse_args()
    root = args.coaching_root.resolve()
    sys.path[:0] = [str(root), str(root / "tests")]
    from garmin_coach_loop.mcp_transport import _SESSION_CHANGE
    from garmin_coach_loop.store import read_current_plan
    from test_confirmation_transactions import WarmPlanPublicFlowTests

    client = WarmPlanPublicFlowTests()
    client.setUp()
    try:
        state = client.tool("startCoachSession", {"all_clear": True})
        before = read_current_plan(client.state_dir)["current_plan"]
        if args.answer is None:
            sessions = client.before["week"]["sessions"]
            existing = next(row for row in sessions if row["session_id"] == "run-quality-01")
            sys.stdout.write(packet(args.case, state, existing, _SESSION_CHANGE["properties"]))
            return 0
        answer = json.loads(args.answer.read_text())
        workout = prepare(client, state, answer)
        assert read_current_plan(client.state_dir)["current_plan"] == before
        assert not client.fake.bulk_calls and not client.fake.deleted
        return 0 if check_dose(args.case, workout, answer) else 1
    finally:
        client.tearDown()
        client.doCleanups()


if __name__ == "__main__":
    raise SystemExit(main())
