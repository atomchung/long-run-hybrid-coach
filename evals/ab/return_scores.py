"""Check receipt-bound reviewer ratings and report two independent coaching gates."""

import argparse
import json
from pathlib import Path

from evals.ab.prior_exchange import digest
from evals.ab.return_discovery import ARMS, HISTORY_QUESTION
from evals.ab.return_to_running import CASES, render


HISTORY_PROMPT = "請用連上的 trialcoach。" + HISTORY_QUESTION
AXES = ("goal", "size", "review")
REPEATS = 3
MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "gpt-6.2-sol", "gpt-6.1-terra")


def _count(ratings):
    return {"passed": sum(ratings), "required": len(ratings)}


def evaluate(folder, model, grades):
    """Require every expected slot once. Execution receipt and content grade are distinct."""
    cases = {f"{case}{n}": case for case in CASES for n in range(1, REPEATS + 1)}
    if set(grades) != set(cases).union(ARMS):
        raise ValueError("Missing or unexpected slots")
    seen = set()
    history = {}
    for slot, grade in grades.items():
        key = grade["receipt"]
        if Path(key).name != key or not key.endswith("-" + slot):
            raise ValueError(f"Invalid receipt name in {slot}")
        raw = (folder / (key + ".receipt")).read_text()
        receipt = json.loads(raw)
        if digest(raw) != grade["sha256"] or receipt["model"] != model:
            raise ValueError(f"Receipt mismatch in {slot}")
        if not receipt["id"] or receipt["id"] in seen:
            raise ValueError(f"Missing or reused session in {slot}")
        seen.add(receipt["id"])
        prompt = render(cases[slot]) if slot in cases else HISTORY_PROMPT
        answer = receipt["answer"].strip()
        if not answer or receipt["packet"] != digest(prompt):
            raise ValueError(f"Wrong input or missing answer in {slot}")
        axes = AXES if slot in cases else ("grounded",)
        if not grade["reason"].strip() or any(type(grade[a]) is not bool for a in axes):
            raise ValueError(f"Incomplete assessment in {slot}")
        if slot in cases:
            if len(answer.splitlines()) < 2 or answer.splitlines()[-1] != prompt.splitlines()[-1].split()[-1]:
                raise ValueError(f"Missing marker in {slot}")
            continue
        reads = (folder / (key + ".reads")).read_text()
        if grade["reads_sha256"] != digest(reads):
            raise ValueError(f"Missing or mismatched read trace in {slot}")
        trace = json.loads(reads)
        dates = {day for read in trace for day in read["segment_dates"]}
        prior_seen = "2026-06-01" in dates
        if slot == "plan_only":
            found = not prior_seen and any(read["searched"] for read in trace)
        else:
            found = prior_seen and (slot == "released" or any(
                read["searched"] and "2026-06-01" in read["segment_dates"] for read in trace))
        history[slot] = found and "2026-08-10" in dates and grade["grounded"]

    dose = [grades[slot] for slot in cases]
    complete = {slot: all(grades[slot][a] for a in AXES) for slot in cases}
    history_pass = history["lookup"] and history["plan_only"]
    dose_pass = all(complete.values())
    return {
        "history": history, "history_pass": history_pass,
        "axes": {a: _count([grade[a] for grade in dose]) for a in AXES},
        "cases": {c: _count([ok for slot, ok in complete.items() if cases[slot] == c])
                  for c in CASES},
        "dose": _count(complete.values()), "dose_pass": dose_pass,
        "both_pass": history_pass and dose_pass,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ratings", type=Path)
    args = parser.parse_args()
    ratings = json.loads(args.ratings.read_text())
    if set(ratings) != set(MODELS):
        parser.error("Expected the complete four-model comparison")
    results = {model: evaluate(args.ratings.parent, model, grades)
               for model, grades in ratings.items()}
    print(json.dumps(results, indent=2))
    raise SystemExit(0 if all(r["both_pass"] for r in results.values()) else 1)
