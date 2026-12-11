"""Disposable MCP fixture for testing retrieval separately from coaching judgment.

The experimental reader changes only the fixture response. It receives a known
interruption date and looks up observed work in a bounded window before it.
"""

import datetime as dt
import json
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

from evals.ab.return_to_running import EFFORT, GOAL, QUESTION, RECOVERY
from garmin_coach_loop import source_intervals as intervals
from garmin_coach_loop.context_core import ContextRequest, build_window


HISTORY_QUESTION = QUESTION.replace("下週快課", "我練回多少了？下週快課")
ARMS = ("released", "lookup", "plan_only")
BREAK = dt.date(2026, 6, 8)


def _add_run(provider, date, activity_id, seconds, metres):
    segments = []
    for index in range(4):
        if index:
            segments.append(dict(type="RECOVERY", moving_time=110, distance=200,
                                 average_speed=200 / 110, average_heartrate=137))
        segments.append(dict(type="WORK", moving_time=seconds, distance=metres,
                             average_speed=metres / seconds, average_heartrate=154))
    distance = sum(row["distance"] for row in segments)
    duration = sum(row["moving_time"] for row in segments)
    provider.activities.append({
        "id": activity_id, "type": "Run", "start_date_local": date + "T07:00:00",
        "moving_time": duration, "distance": distance, "average_speed": distance / duration,
        "average_heartrate": 148, "icu_hr_zones": [137, 145, 153, 162, 166, 171, 180],
        "interval_summary": [f"4x {seconds // 60}m{seconds % 60}s 154bpm"],
    })
    provider.segments_by_activity[activity_id] = segments


def _bound_activity_list(provider):
    # The shared fake returns every activity regardless of the requested window.
    original = provider._answer

    def answer(request):
        body = original(request)
        url = urlsplit(request.full_url)
        if not url.path.endswith("/activities"):
            return body
        bounds = parse_qs(url.query)
        start, end = bounds["oldest"][0], bounds["newest"][0]
        return json.dumps([row for row in json.loads(body)
                           if start <= row["start_date_local"][:10] <= end]).encode()

    provider._answer = answer


def _lookup(client, token):
    until = (BREAK - dt.timedelta(days=1)).isoformat()
    window = build_window(ContextRequest(until, "UTC", [], None, {}, "unknown",
                                         "unknown", None, None, []), client.now)
    credentials = intervals.IntervalsCredentials(token, "0", "bearer")
    activities, _ = intervals._fetch_activities(credentials, window, fetch=client.fake)
    candidates = intervals._segment_candidates(activities, window, frozenset())
    notes = []
    rows = []
    if candidates:
        latest, _ = max(candidates, key=lambda pair: pair[0]["start_date_local"])
        execution = intervals._build_segment_execution(
            [latest], window, credentials, notes, fetch=client.fake, structured_dates=frozenset()
        )
        rows = (execution or {}).get("activities", [])
    return {"source": "observed_provider_segments", "since": window.window28_start.isoformat(),
            "through": until, "activities": rows, "unknowns": notes}


def _instrument(client, arm, trace):
    prior = None

    def wrap(operation, key):
        def observed(owner, token, body):
            nonlocal prior
            response = operation(owner, token, body)
            data = response[key]
            groups = body.get("read") or []
            before = len(client.fake.calls)
            if arm != "released" and not body.get("focus"):
                if "history" in groups or "all" in groups:
                    if prior is None:
                        prior = _lookup(client, token)
                    data["pre_break_execution"] = prior
                elif key == "context":
                    data["history_available"] = (
                        "history includes a bounded search for observed interval runs "
                        "before the reported interruption, via readCoachEvidence."
                    )
            dates = []
            for field in ("pre_break_execution", "segment_execution", "step_execution"):
                for row in (data.get(field) or {}).get("activities", []):
                    if row.get("segments") or row.get("segment_rows"):
                        dates.append(row["date"])
            trace.append({"read": groups, "segment_dates": dates,
                          "extra_requests": len(client.fake.calls) - before,
                          "searched": "pre_break_execution" in data})
            return response
        return observed

    client.gateway.start_session = wrap(client.gateway.start_session, "context")
    client.gateway.read_evidence = wrap(client.gateway.read_evidence, "evidence")


@contextmanager
def session(arm):
    """Yield an isolated gateway and observable source reads. Put tests on PYTHONPATH."""
    from test_confirmation_transactions import PublicFlowCase
    from test_gateway import TOKEN_A, publishable_plan

    if arm not in ARMS:
        raise ValueError(arm)
    client = PublicFlowCase()
    client.setUp()
    try:
        client.now = dt.datetime(2026, 8, 16, 12, tzinfo=dt.timezone.utc)
        plan = publishable_plan()
        plan["goal"].update(outcome=GOAL, measurement_protocol="同路線、相近用力比較快段與恢復。")
        plan["week"]["intent"] = "恢復規律訓練"
        plan["week"]["sessions"] = [s for s in plan["week"]["sessions"]
                                    if s["session_id"] != "run-quality-01"]
        for week in plan["cycle"]["outlook"]:
            week.update(intent="依近期表現調整快段", key_sessions=["一堂快課", "兩次力量訓練"],
                        relation_to_primary="恢復可持續的快跑")
        client.seed_owner(TOKEN_A, plan=plan)
        client.tool("recordAthleteNote", {
            "timezone": "UTC", "date": "2026-08-16",
            "statement": "6/8 起出差停跑，七月底恢復。出差前原排六趟各三分鐘。最近一堂" + EFFORT + RECOVERY,
        })
        client.fake.activities = []
        _add_run(client.fake, "2026-08-10", "i93002", 100, 280)
        if arm != "plan_only":
            _add_run(client.fake, "2026-06-01", "i93001", 210, 600)
        _bound_activity_list(client.fake)
        trace = []
        _instrument(client, arm, trace)
        yield client, trace
    finally:
        client.tearDown()
        client.doCleanups()
