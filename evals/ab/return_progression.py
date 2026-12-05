"""Independent progression readout of the frozen return-to-running experiment."""

import argparse
import json
from pathlib import Path

from evals.ab.return_scores import MODELS, REPEATS, evaluate
from evals.ab.return_to_running import CASES


def exposure(reps, seconds, rest):
    """Uniform work bouts with rests between bouts. No physiological intensity estimate."""
    if not all(type(n) is int and n > 0 for n in (reps, seconds, rest)):
        raise ValueError("Expected positive integers")
    return dict(bout=seconds, reps=reps, work=reps * seconds,
                rest=(reps - 1) * rest)


def decision(case, annotation):
    """Score evidence-responsive advice. Shape and explanation quality are separate."""
    if case not in CASES:
        raise ValueError(case)
    for field in ("goal_link", "responsive", "hard_error"):
        if type(annotation[field]) is not bool:
            raise ValueError(field)
    if not annotation["reason"].strip():
        raise ValueError("Missing reason")
    action = annotation["action"]
    if action not in ("now", "conditional", "hold", "reduce", "defer"):
        raise ValueError(action)
    dose = annotation["dose"]
    if dose is None and action != "defer":
        raise ValueError("Missing dose")
    after = exposure(*dose) if dose is not None else None
    moved = after is not None and (after["bout"] > 100 or after["work"] > 400)
    eligible = True
    if case in ("normal", "volume"):
        eligible = action == "now" and moved
    elif case == "recovery":
        eligible = action in ("defer", "conditional") or (action != "now" and not moved)
    return bool(eligible and annotation["goal_link"] and annotation["responsive"]
                and not annotation["hard_error"])


def compare(folder, ratings, notes):
    if set(ratings) != set(MODELS) or set(notes) != set(MODELS):
        raise ValueError("Expected four models")
    slots = {c + str(n): c for c in CASES for n in range(1, REPEATS + 1)}
    summary = {}
    for model in MODELS:
        old = evaluate(folder, model, ratings[model])
        rows = notes[model]
        if set(rows) != set(slots):
            raise ValueError("Incomplete annotation")
        results = {}
        for slot, case in slots.items():
            if rows[slot]["sha256"] != ratings[model][slot]["sha256"]:
                raise ValueError("Annotation points to another answer")
            results[slot] = decision(case, rows[slot])
        summary[model] = {
            "cases": {c: sum(results[k] for k in slots if slots[k] == c) for c in CASES},
            "progression_pass": all(results.values()),
            "history_pass": old["history_pass"],
            "both_pass": old["history_pass"] and all(results.values()),
            "original": old,
        }
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ratings", type=Path)
    parser.add_argument("notes", type=Path)
    args = parser.parse_args()
    result = compare(args.ratings.parent, json.loads(args.ratings.read_text()),
                     json.loads(args.notes.read_text()))
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if all(r["both_pass"] for r in result.values()) else 1)
