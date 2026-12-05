"""Offline evidence prototype for sustained, evenly timed interval workouts."""

import datetime as dt
import json
from collections import defaultdict

from evals.ab.prior_exchange import ROOT
from evals.ab.return_discovery import BREAK, _add_run
from evals.ab.return_to_running import QUESTION, observations
from garmin_coach_loop import source_intervals as intervals
from garmin_coach_loop.context_core import ContextRequest, build_window


ARMS = ("best", "plus")


def seed(provider):
    """session('lookup') already contains 4×210 s on June 1 and the recent run."""
    for i, (date, seconds) in enumerate([
        ("2026-05-24", 300), ("2026-05-17", 210),
        ("2026-05-18", 270), ("2026-05-12", 240),
    ]):
        _add_run(provider, date, f"i9400{i}", seconds, round(seconds / 0.35))


def summarize(row):
    segments = row.get("segments") or [dict(zip(row["segment_fields"], values, strict=True))
                                       for values in row.get("segment_rows", [])]
    work = [s for s in segments if s["provider_type"] == "WORK"]
    rest = [s for s in segments if s["provider_type"] == "RECOVERY"]
    # Only complete, alternating, equally timed bouts/rests are comparable in this pilot.
    if len(work) < 2 or len(rest) != len(work) - 1 or len(segments) != len(work) + len(rest):
        return None
    if any(s["provider_type"] != ("RECOVERY" if i % 2 else "WORK")
           for i, s in enumerate(segments)):
        return None
    times = [s["moving_time_sec"] for s in work]
    rests = [s["moving_time_sec"] for s in rest]
    distances = [s["distance_m"] for s in work]
    if any(x is None or x <= 0 for x in times + rests + distances):
        return None
    paces = [round(1000 * t / d) for t, d in zip(times, distances, strict=True)]
    if len(set(times)) != 1 or len(set(rests)) != 1:
        return None
    return dict(date=row["date"], source=row["activity_id"], reps=len(work), seconds=times[0],
                pace_s_km=[min(paces), max(paces)], rest_s=rests[0], indoor=row["recorded_indoors"])


def select(rows, arm):
    if arm not in ARMS:
        raise ValueError(arm)
    if not rows:
        return []
    ranked = sorted(rows, key=lambda r: (r["seconds"], r["date"]), reverse=True)
    peak = ranked[0]
    if arm == "best":
        return [peak]
    # Seek the longest replicated format on separate dates. The peak can support its
    # own format. Do not count a second recording of the same day as another exposure.
    groups = defaultdict(dict)
    for r in ranked:
        key = (r["seconds"], r["reps"], r["rest_s"], tuple(r["pace_s_km"]), r["indoor"])
        groups[key].setdefault(r["date"], r)
    repeated = [list(by_date.values()) for by_date in groups.values() if len(by_date) >= 2]
    if not repeated:
        return [peak]
    group = max(repeated, key=lambda g: (g[0]["seconds"], g[0]["date"]))
    return [peak] + [r for r in group if r["date"] != peak["date"]][:2]


def lookup(client, token, arm, *, fetch=None):
    until = (BREAK - dt.timedelta(days=1)).isoformat()
    window = build_window(ContextRequest(until, "UTC", [], None, {}, "unknown", "unknown",
                                         None, None, []), client.now)
    creds = intervals.IntervalsCredentials(token, "0", "bearer")
    fetch = client.fake if fetch is None else fetch
    acts, _ = intervals._fetch_activities(creds, window, fetch=fetch)
    candidates = intervals._segment_candidates(acts, window, frozenset())
    notes = []
    evidence = intervals._build_segment_execution([row for row, _ in candidates], window,
                                                  creds, notes, fetch=fetch,
                                                  structured_dates=frozenset())
    rows = [s for r in (evidence or {}).get("activities", []) if (s := summarize(r))]
    return dict(start=window.window28_start.isoformat(), end=until, candidates=len(candidates),
                comparable=len(rows), returned=select(rows, arm), unknowns=notes)


def render(history):
    guide = (ROOT / "garmin_coach_loop" / "hybrid_training.md").read_text()
    data = observations("normal")
    del data["prior"]
    data["historical_observed_work"] = history
    data["historical_recovery"] = "舊課隔天感受未記錄。"
    return guide + "\n" + json.dumps(data, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")) + "\n" + QUESTION


def main():
    import argparse
    from evals.ab.return_discovery import session
    from test_gateway import TOKEN_A

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=ARMS)
    parser.add_argument("--summary", action="store_true")
    args = parser.parse_args()
    with session("lookup") as (client, _):
        seed(client.fake)
        history = lookup(client, TOKEN_A, args.arm)
    if args.summary:
        print(json.dumps(history, sort_keys=True, separators=(",", ":")), end="")
    else:
        print(render(history) + "\n請在最後一行照抄以下識別字。\nPAIR_DONE", end="")


if __name__ == "__main__":
    main()
