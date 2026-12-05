"""Render one anonymous goal question with the guidance from a chosen checkout."""

import argparse
import json
from pathlib import Path

from evals.ab.prior_exchange import INSTRUCTIONS, ROOT, digest


def render(suite_name: str, case: str, coaching_root: Path) -> str:
    suite = json.loads((ROOT / "evals/ab/suites" / f"{suite_name}.json").read_text())
    turns = {turn["turn_id"]: turn for turn in suite["turns"]}
    if case not in turns:
        raise ValueError(f"Unknown case {case!r} in {suite_name}")
    turn = turns[case]
    scenario = ROOT / "tests/fixtures/coach_session_scenarios" / f"{turn['scenario']}.json"
    package = coaching_root / "garmin_coach_loop"
    packet = {
        "athlete_says": turn["question"],
        "orchestration": (package / "orchestration.md").read_text().rstrip("\r\n"),
        "start_coach_session": json.loads(scenario.read_text())["response"],
        "training_judgment": (package / "hybrid_training.md").read_text().rstrip("\r\n"),
    }
    raw = json.dumps(packet, ensure_ascii=False, sort_keys=True, indent=1)
    marker = f"GOAL_{digest(raw)[:16]}"
    return f"{INSTRUCTIONS}\nBEGIN {marker}\n{raw}\nEND {marker}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True)
    parser.add_argument("--suite", choices=("goal-gap-and-next-dose", "goal-linked-sessions"),
                        default="goal-gap-and-next-dose")
    parser.add_argument("--coaching-root", type=Path, default=ROOT)
    args = parser.parse_args()
    try:
        packet = render(args.suite, args.case, args.coaching_root)
    except ValueError as error:
        parser.error(str(error))
    print(packet, end="")


if __name__ == "__main__":
    main()
