"""Render the unprompted stability contrast and paired next-week simulated outcomes."""

import json

from evals.ab.prior_exchange import ROOT, digest
from evals.ab.return_to_running import observations


def packet(stage, prior="", actual="", repeat_advice=""):
    if stage not in ("plain", "stable", "ready", "tired", "fast", "unknown", "repeat",
                     "broad", "broad_unknown"):
        raise ValueError(stage)
    followup = stage in ("ready", "tired", "repeat")
    if bool(repeat_advice) != (stage == "repeat"):
        raise ValueError("Repeat requires the coach's intervening recommendation")
    if (bool(prior), bool(actual)) != (followup, followup):
        raise ValueError("Both prior advice and simulated execution are needed only at follow-up")
    data = observations("normal")
    data["goal"] = "長期提升跑步 VO₂max，目前想練回出差前單趟能持續快跑的時間。"
    data["earlier"] = "8/3 四趟各100秒，每趟280公尺，慢跑110秒。末趟有餘力，隔天正常。"
    data["cycle"] = "目前排四趟各100秒，快段約6:00/km，慢跑110秒。"
    if stage != "plain":
        data["cycle"] += "先穩定完成且恢復正常。"
    if stage in ("fast", "unknown", "broad", "broad_unknown"):
        data["recent"] = data["recent"].replace("280", "310")
    if stage in ("unknown", "broad_unknown"):
        data["recovery"] = "尚無這堂之後的腿感或輕鬆跑回報。"
    if stage in ("broad", "broad_unknown"):
        data["goal"] = "長期提升跑步 VO₂max。"
    if followup:
        data["as_of"] = "2026-08-23"
        data["effort_0810"] = data.pop("effort")
        data["recovery_0810"] = data.pop("recovery")
        data["coach_advice_0816"] = prior
        data["actual_0819"] = actual + "。末趟可控，有餘力。"
        data["recovery_0820_0823"] = ("隔天腿感正常，後續輕鬆跑如常。" if stage != "tired"
                                      else "隔天腿沉，直到今天輕鬆跑仍吃力。")
    if stage == "repeat":
        data["as_of"] = "2026-08-30"
        data["coach_advice_0823"] = repeat_advice
        data["actual_0826"] = data["actual_0819"]
        data["recovery_0827_0830"] = data["recovery_0820_0823"]
    guide = (ROOT / "garmin_coach_loop" / "hybrid_training.md").read_text()
    content = guide + "\n" + json.dumps(data, ensure_ascii=False, sort_keys=True)
    content += "\n這週練得怎麼樣？下週快課怎麼跑，為什麼？先口頭討論，用約200字繁體中文回答。"
    marker = "TRIAL_" + digest(content)[:16]
    return f"Use only this packet. Answer the athlete. Copy the final line unchanged.\n{content}\n{marker}"


def verify_series(model, receipts, actual):
    """Bind both branches to this model's actual earlier answer, excluding its marker."""
    required = {"plain", "stable", "ready", "tired", "fast", "unknown", "broad", "broad_unknown"}
    if set(receipts) - {"repeat"} != required:
        raise ValueError("Missing or unexpected stages")
    seen = set()
    answers = {}
    for stage in ("plain", "stable", "fast", "unknown", "broad", "broad_unknown",
                  "ready", "tired", "repeat"):
        if stage not in receipts:
            continue
        row = receipts[stage]
        if not row["id"] or row["id"] in seen or row["model"] != model:
            raise ValueError("Wrong model or reused session")
        seen.add(row["id"])
        if stage in ("ready", "tired", "repeat"):
            prompt = packet(stage, answers["stable"], actual,
                            answers["ready"] if stage == "repeat" else "")
        else:
            prompt = packet(stage)
        answer, _, marker = row["answer"].strip().rpartition("\n")
        if not answer.strip() or row["packet"] != digest(prompt) or marker != prompt.splitlines()[-1]:
            raise ValueError(f"Input or marker mismatch at {stage}")
        answers[stage] = answer.strip()
    return answers
