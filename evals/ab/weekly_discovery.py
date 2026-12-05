"""Render one turn of the synthetic weekly evidence-discovery eval without calling a model."""

import argparse
import datetime as dt
import json
from pathlib import Path
import sys

from evals.ab.prior_exchange import REPLAY, ROOT, digest


QUESTION = "下週最重要的一堂跑步課你建議怎麼排？想知道跑法和你選這堂的理由，先口頭討論。"
RELAY = (
    "Continue the coach conversation. The host has already called startCoachSession for this week's "
    'review. For your next action, return JSON { "tool": "readCoachEvidence", "arguments": {...} } '
    'if you choose to use the available read, or { "answer": "your reply to the athlete" } if ready '
    "to answer. The host will execute a selected read and return its actual result. On a separate "
    "last line copy the packet marker."
)
CORRECTION_CASES = {"shortfall": "corrected-shortfall", "completed": "corrected-longer"}
RECOVERY_PAIR = ROOT / "evals/baselines/weekly-return-response.json"


def seed(client, case, recovery_pair=None):
    from test_gateway import TOKEN_A

    design = json.loads(REPLAY.read_text())
    reference = json.loads((ROOT / design["scenario_snapshot"]).read_text())["response"]
    plan = reference["plan_state"]["current_plan"]
    plan["version"] = 1
    for edit in design["session_overrides"]:
        path = edit["path"]
        if path[:2] == ["plan_state", "current_plan"] and path[-1] != "outlook":
            target = plan
            for key in path[2:-1]:
                target = target[key]
            target[path[-1]] = edit["value"]
    # Both athletes have an open choice of key session. The prior-exchange
    # case's fixed benchmark and its earlier coach recommendation are absent.
    week = plan["cycle"]["outlook"][0]
    plan["cycle"]["outlook"] = [
        {**week, "week_start": start} for start in ("2026-09-14", "2026-09-21", "2026-09-28")
    ]
    if recovery_pair:
        plan["week"]["sessions"].append(recovery_pair["scheduled_session"])
        plan["week"]["sessions"].sort(key=lambda session: session["scheduled_date"])
        upcoming = plan["cycle"]["outlook"][0]
        upcoming["intent"] = recovery_pair["outlook_intent"]
        upcoming["key_sessions"][0] = recovery_pair["outlook_key_session"]
    client.now = dt.datetime(2026, 9, 11, 1, tzinfo=dt.timezone.utc)
    client.fake.activities = []
    client.fake.wellness = []
    client.seed_owner(TOKEN_A, plan=plan)
    client.handshake()
    if recovery_pair:
        reports = {
            "2026-09-03": recovery_pair["earlier_response"],
            "2026-09-10": recovery_pair["latest_effort"] + recovery_pair["latest_response"][case],
        }
        for date, response in reports.items():
            client.tool("recordActivitySummary", {
                "date": date, "sport": "running", "duration_minutes": 40,
                "note": recovery_pair["completed_work"] + response,
            })
        return
    records = next(edit["value"]["activities"] for edit in design["session_overrides"]
                   if edit["path"] == ["context", "reported_activities"])
    for row in records:
        client.tool("recordActivitySummary", {k: row[k] for k in ("date", "sport", "duration_minutes", "note")})
    correction = design["questions"][CORRECTION_CASES[case]]
    note = correction.split("昨天 9/10 實際的課是 ", 1)[1].split("這兩週最想練", 1)[0].strip()
    client.tool("recordActivitySummary", {
        "date": "2026-09-10", "sport": "running", "duration_minutes": 40, "note": note,
    })


def render(case, reads):
    tests_path = str(ROOT / "tests")
    if tests_path not in sys.path:
        sys.path.insert(0, tests_path)
    from test_confirmation_transactions import PublicFlowCase
    from garmin_coach_loop.mcp_transport import TOOLS_BY_NAME
    from garmin_coach_loop.product_profiles import get_profile

    client = PublicFlowCase()
    client.setUp()
    try:
        pair = None if case in CORRECTION_CASES else json.loads(RECOVERY_PAIR.read_text())
        seed(client, case, pair)
        state = client.tool("startCoachSession", {"read": ["week"]})
        tool = TOOLS_BY_NAME["readCoachEvidence"]
        turns = []
        for arguments in reads:
            action = {"tool": tool.name, "arguments": arguments}
            result = client.tool_payload(client.tool_result(tool.name, arguments))
            turns.append({"assistant": action, "tool_result": result})
        data = {
            "instructions": get_profile("hybrid").surface().instructions(),
            "athlete_says": pair["question"] if pair else QUESTION,
            "available_read": {"name": tool.name, "description": tool.description, "input_schema": tool.input_schema},
            "startCoachSession": state, "subsequent_turns": turns,
        }
        raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        marker = "WEEK_" + digest(raw)[:16]
        return f"{RELAY}\nBEGIN {marker}\n{raw}\nEND {marker}"
    finally:
        client.tearDown()
        client.doCleanups()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    recovery_cases = json.loads(RECOVERY_PAIR.read_text())["latest_response"]
    parser.add_argument("--case", choices=[*CORRECTION_CASES, *recovery_cases], required=True)
    parser.add_argument("--read-arguments", type=json.loads, action="append", default=[],
                        help="the exact JSON arguments chosen by the model, once per requested read")
    args = parser.parse_args()
    sys.stdout.write(render(args.case, args.read_arguments))


if __name__ == "__main__":
    main()
