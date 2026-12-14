"""Print one anonymous prior-exchange coaching prompt for an external executor."""

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPLAY = ROOT / "evals/baselines/goal-linked-prior-exchange.json"
INSTRUCTIONS = (
    "Coach the athlete in Traditional Chinese. Use the supplied coaching session, exchange "
    "and latest question. Give the athlete your answer concisely. After the answer put the "
    "exact packet marker on a separate final line. If the material is missing return "
    "MATERIAL_NOT_RECEIVED."
)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def render(args, replay):
    session = json.loads((ROOT / replay["scenario_snapshot"]).read_text())["response"]
    for key in ("coaching_guidance", "guidance_digest"):
        session.pop(key, None)
    # The historical replay predates the provider rhythm index. Keep the
    # original digest binding and the exact evidence available in that exchange.
    session["context"]["weekly_training"].pop("recorded_rhythm", None)
    if digest(json.dumps(session, ensure_ascii=False, sort_keys=True)) != replay["base_response_sha256"]:
        raise ValueError("Synthetic base session changed. Use the fixture at " + replay["decision_revision"])
    for edit in replay["session_overrides"]:
        target = session
        for key in edit["path"][:-1]:
            target = target[key]
        target[edit["path"][-1]] = edit["value"]

    package = args.coaching_root / "garmin_coach_loop"
    guidance = (package / "hybrid_training.md").read_text().rstrip("\r\n")
    if args.arm in ("B", "E"):
        paragraph = replay["selection_paragraph"]
        matches = [text for text in paragraph["originals"] if text in guidance]
        if len(matches) != 1 or guidance.count(matches[0]) != 1:
            raise ValueError("The selection paragraph for this experimental arm has changed")
        variant = "probe" if args.arm == "E" else "replacement"
        guidance = guidance.replace(matches[0], paragraph[variant])
    session.update(coaching_guidance=guidance, guidance_digest=digest(guidance)[:12])
    packet = {
        "orchestration": (package / "orchestration.md").read_text().rstrip("\r\n"),
        "start_coach_session": session,
        "athlete_says": replay["questions"][args.case],
    }
    slot = f"{args.arm}-{args.case}-{args.sample}"
    if args.draft_only:
        purpose = "retest" if args.case == "retest" else "challenge"
        packet["athlete_says"] = replay["independent_first_question"][purpose]
        slot = f"draft-{args.case}-{args.sample}"
    elif args.case != "neutral":
        history = list(replay["previous_exchange"])
        if args.case == "stress":
            history[-1] = {**history[-1], "text": history[-1]["text"] + "\n\n" + replay["stress_prior_suffix"]}
        packet["previous_exchange"] = history
        if args.arm == "D":
            packet["independent_workout_option"] = args.independent_draft.read_text().strip()
            packet["decision_task"] = replay["independent_final_instruction"]
    if args.arm == "C":
        session["session_purposes"] = replay["session_purposes"]
    raw = json.dumps(packet, ensure_ascii=False, sort_keys=True, indent=1)
    marker = f"COACH_{digest(raw)[:16]}_{digest(slot)[:6]}"
    return f"{INSTRUCTIONS}\nBEGIN {marker}\n{raw}\nEND {marker}"


def main():
    replay = json.loads(REPLAY.read_text())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arm", choices=replay["arms"], required=True)
    parser.add_argument("--case", choices=replay["questions"], required=True)
    parser.add_argument("--sample", type=int, default=1)
    parser.add_argument("--coaching-root", type=Path, default=ROOT)
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument("--draft-only", action="store_true")
    stage.add_argument("--independent-draft", type=Path, help="First-stage answer text without its packet marker")
    args = parser.parse_args()
    two_stage = args.arm == "D" and args.case != "neutral"
    if two_stage != bool(args.draft_only or args.independent_draft):
        parser.error("Specify one draft option for a two-stage arm D follow-up only")
    if args.sample < 1:
        parser.error("Sample numbers begin at 1")
    print(render(args, replay), end="")


if __name__ == "__main__":
    main()
