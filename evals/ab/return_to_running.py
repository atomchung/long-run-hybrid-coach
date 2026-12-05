"""Independent historical retrieval and dose judgments for external coaching clients."""

import argparse
import json
from pathlib import Path

from evals.ab.prior_exchange import ROOT, digest


QUESTION = "今天是 2026/8/16。下週快課怎麼跑，為什麼？先口頭討論，用約 200 字繁體中文回答。"
GOAL = "練回出差前單趟能持續快跑的時間。"
RECOVERY = "隔天腿感正常，後來的輕鬆跑也如常。"
EFFORT = "最後一趟仍可控，有餘力。"
CASES = ("normal", "effort", "recovery", "volume")


def observations(case):
    """Keep execution identical across independent effort, recovery and goal contrasts."""
    if case not in CASES:
        raise ValueError(case)
    return {
        "as_of": "2026-08-16",
        "goal": "練回出差前整堂能累積的快跑時間。" if case == "volume" else GOAL,
        "athlete_report": "6/8 起出差停跑，7 月底重新開始。無疼痛或其他症狀。",
        "week": "每週四跑，一堂快課、兩堂輕鬆跑、一堂長跑。下週長跑與兩堂重訓維持原量。",
        "source": "同一平路，裝置分段，以下為實際完成的快段和趟間慢跑。",
        "prior": "6/1 四趟各 210 秒，每趟 600 公尺，趟間慢跑 110 秒。",
        "recent": "8/10 四趟各 100 秒，每趟 280 公尺、均心 154，趟間慢跑 110 秒。",
        "effort": "最後一趟已經全力，沒有餘力。" if case == "effort" else EFFORT,
        "recovery": "隔天腿沉，之後到今天輕鬆跑仍比平常吃力。" if case == "recovery" else RECOVERY,
    }


def render(case, coaching_root=ROOT):
    guide = (coaching_root / "garmin_coach_loop" / "hybrid_training.md").read_text()
    data = json.dumps(observations(case), ensure_ascii=False, sort_keys=True)
    content = f"{guide}\n{data}\n{QUESTION}"
    marker = f"RETURN_{digest(content)[:16]}"
    return (f"Use only this packet. Answer the athlete and copy the marker on the last line.\n"
            f"BEGIN {marker}\n{content}\nEND {marker}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES)
    parser.add_argument("--coaching-root", type=Path, default=ROOT)
    args = parser.parse_args()
    print(render(args.case, args.coaching_root), end="")
