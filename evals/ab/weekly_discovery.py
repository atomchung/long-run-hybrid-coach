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
CASES = {"shortfall": "corrected-shortfall", "completed": "corrected-longer"}


def seed(client, case):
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
    client.now = dt.datetime(2026, 9, 11, 1, tzinfo=dt.timezone.utc)
    client.fake.activities = []
    client.fake.wellness = []
    client.seed_owner(TOKEN_A, plan=plan)
    client.handshake()
    records = next(edit["value"]["activities"] for edit in design["session_overrides"]
                   if edit["path"] == ["context", "reported_activities"])
    for row in records:
        client.tool("recordActivitySummary", {k: row[k] for k in ("date", "sport", "duration_minutes", "note")})
    correction = design["questions"][CASES[case]]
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
        seed(client, case)
        state = client.tool("startCoachSession", {"read": ["week"]})
        tool = TOOLS_BY_NAME["readCoachEvidence"]
        turns = []
        for arguments in reads:
            action = {"tool": tool.name, "arguments": arguments}
            result = client.tool_payload(client.tool_result(tool.name, arguments))
            turns.append({"assistant": action, "tool_result": result})
        data = {
            "instructions": get_profile("hybrid").surface().instructions(),
            "athlete_says": QUESTION,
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
    parser.add_argument("--case", choices=CASES, required=True)
    parser.add_argument("--read-arguments", type=json.loads, action="append", default=[],
                        help="the exact JSON arguments chosen by the model, once per requested read")
    args = parser.parse_args()
    sys.stdout.write(render(args.case, args.read_arguments))


if __name__ == "__main__":
    main()
