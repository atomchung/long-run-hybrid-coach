"""Read a structured run's repetitions out of the watch's original FIT file.

A watch running a delivered workout writes every lap under the workout step it was
in: lap field 71, ``wkt_step_index``. The provider's own lap grouping
(``segment_execution``) does not keep that index, and neither does the FIT file
intervals.icu generates on download; only the original upload does. Probed live on
2026-11-29 against the real account: four interval sessions recorded every lap under
the step it belonged to, the generated file had the field empty on every lap, and the
activity file carried no workout or step messages of its own. So which prescribed
step a lap was comes from two halves: the index from the file, and the step list from
the product's own plan.

The index follows the FIT workout convention. The plan's steps are flattened in
order; a repeat block's children each take one index, and the repeat itself takes
one more after them and records no lap. A workout of warm-up, ``5x(work, recovery)``
and cool-down is 0, 1, 2, 3 (the repeat) and 4. Laps written after the workout ended
carry 65535.

What this module returns is arithmetic over laps, grouped by step occurrence: the
watch splits a long step into several laps (a 1 km auto-lap inside a 3 km
repetition), and those laps are one repetition. It carries no verdict. That the last
repetition was the fastest is a fact in the rows; whether that was a surge against
the session's intent is the coach's reading (AGENTS.md 4).

Only the steps inside repeat blocks are reported. Recoveries are reported beside the
work, because which child of a repeat is "the work" is a reading of the plan's
intent, not something this module may decide. The bytes are parsed and dropped
(AGENTS.md 2): a run's file carries GPS records, and nothing here reads them.
"""

from __future__ import annotations

from typing import Any

from .fit_sets import FitParseError, iter_messages

LAP_MESSAGE = 19

# Field numbers within a lap message (FIT Profile).
_FIELD_TIMER_TIME = 8  # uint32, milliseconds
_FIELD_DISTANCE = 9  # uint32, centimetres
_FIELD_AVG_SPEED = 13  # uint16, mm/s
_FIELD_ENHANCED_AVG_SPEED = 110  # uint32, mm/s
_FIELD_AVG_HR = 15  # uint8, bpm
_FIELD_MAX_HR = 16  # uint8, bpm
_FIELD_STEP_INDEX = 71  # uint16, the workout step the lap was recorded under

# The step index a watch writes on a lap recorded after the workout ended.
WORKOUT_ENDED_STEP_INDEX = 0xFFFF

_INVALID = {1: 0xFF, 2: 0xFFFF, 4: 0xFFFFFFFF}

# The order every repetition row is read in. One row per occurrence of a step inside
# a repeat block; ``rep`` is which pass through the block it was.
REPETITION_ROW_FIELDS = (
    "rep", "timer_sec", "distance_m", "pace_sec_per_km", "average_hr", "max_hr",
)


class StepIndexMismatch(ValueError):
    """The file's step indices do not fit the plan's steps.

    A lap recorded under an index the flattened plan has no work step for means the
    watch ran a different workout from the one this plan delivered. Reporting its
    laps under the plan's step names would be inventing which step each one was.
    """


def _valid(value: Any, width: int) -> int | None:
    if not isinstance(value, int) or value == _INVALID[width]:
        return None
    return value


def _flatten(steps: list[dict[str, Any]]) -> list[tuple[int, int] | None]:
    """One entry per FIT step index: ``(repeat block, child)`` or ``None``.

    ``None`` stands for an index this module does not report -- a top-level work step
    or a repeat's own control step. Which of the two it is matters only to
    ``_step_kinds``.
    """
    flat: list[tuple[int, int] | None] = []
    block = 0
    for step in steps:
        if step.get("kind") == "repeat":
            for child in range(len(step.get("steps") or [])):
                flat.append((block, child))
            flat.append(None)
            block += 1
        else:
            flat.append(None)
    return flat


def _step_kinds(steps: list[dict[str, Any]]) -> list[str]:
    """``work`` or ``repeat`` for each FIT step index, in the same order as ``_flatten``."""
    kinds: list[str] = []
    for step in steps:
        if step.get("kind") == "repeat":
            kinds.extend("work" for _ in step.get("steps") or [])
            kinds.append("repeat")
        else:
            kinds.append("work")
    return kinds


class _Occurrence:
    """Laps recorded under one step, back to back, summed."""

    def __init__(self, rep: int) -> None:
        self.rep = rep
        self.timer_ms = 0
        self.distance_cm = 0
        # Distance as the watch's own average speed puts it, in mm. The lap distance
        # field is rounded to 10 m on some watches -- 360 m for a 120 s repetition
        # whose speed says 357 m -- and a pace divided out of a rounded distance is
        # off by seconds per kilometre; the speed is what the watch showed as lap pace.
        self.speed_mm = 0
        self.speed_complete = True
        self.hr_weighted = 0
        self.hr_ms = 0
        self.max_hr: int | None = None

    def add(self, lap: dict[int, Any]) -> None:
        timer = _valid(lap.get(_FIELD_TIMER_TIME), 4)
        distance = _valid(lap.get(_FIELD_DISTANCE), 4)
        average = _valid(lap.get(_FIELD_AVG_HR), 1)
        peak = _valid(lap.get(_FIELD_MAX_HR), 1)
        if timer is not None:
            self.timer_ms += timer
            if average is not None:
                self.hr_weighted += average * timer
                self.hr_ms += timer
        if distance is not None:
            self.distance_cm += distance
        speed = _valid(lap.get(_FIELD_ENHANCED_AVG_SPEED), 4)
        if speed is None:
            speed = _valid(lap.get(_FIELD_AVG_SPEED), 2)
        if speed is None or timer is None:
            self.speed_complete = False
        else:
            self.speed_mm += speed * timer / 1000
        if peak is not None:
            self.max_hr = peak if self.max_hr is None else max(self.max_hr, peak)

    def row(self) -> list[int | None]:
        timer_sec = round(self.timer_ms / 1000)
        distance_m = round(self.distance_cm / 100)
        if self.speed_complete and self.speed_mm:
            pace = round(self.timer_ms * 1000 / self.speed_mm)
        elif self.distance_cm:
            pace = round(self.timer_ms / self.distance_cm * 100)
        else:
            pace = None
        average = round(self.hr_weighted / self.hr_ms) if self.hr_ms else None
        return [self.rep, timer_sec, distance_m, pace, average, self.max_hr]


def repetition_execution(payload: bytes, steps: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Each repeat block's steps with one row per repetition, or ``None``.

    ``None`` means no lap carries a step index: the run was not recorded against a
    delivered workout. That is a different fact from a file that cannot be read,
    which raises ``FitParseError``, and from one recorded against a different workout,
    which raises ``StepIndexMismatch`` (AGENTS.md 3).

    A block the run never reached keeps its steps with no rows, and a block stopped
    early has fewer rows than ``repetitions``. Both are what happened, so neither is
    filled in.
    """
    flat = _flatten(steps)
    kinds = _step_kinds(steps)
    laps = iter_messages(payload, LAP_MESSAGE)

    blocks = [
        {
            "repetitions": step.get("repetitions"),
            "steps": [
                {
                    "name": child.get("name"),
                    "duration": child.get("duration"),
                    "target": child.get("target"),
                    "reps": [],
                }
                for child in step.get("steps") or []
            ],
        }
        for step in steps
        if step.get("kind") == "repeat"
    ]

    indexed = False
    iteration = [0] * len(blocks)
    previous_child: list[int | None] = [None] * len(blocks)
    last_key: tuple[int, int] | None = None
    current: _Occurrence | None = None
    occurrences: dict[tuple[int, int], list[_Occurrence]] = {}

    for lap in laps:
        index = _valid(lap.get(_FIELD_STEP_INDEX), 2)
        if index is None:
            # 65535 is the same marker as the field's invalid value: a lap after the
            # workout ended, or a lap the watch did not tie to any step.
            last_key = None
            continue
        indexed = True
        if index >= len(flat) or kinds[index] == "repeat":
            raise StepIndexMismatch(
                f"lap recorded under step {index}, which this plan's "
                f"{len(flat)} flattened steps do not hold as a work step"
            )
        key = flat[index]
        if key is None:
            last_key = None
            continue
        block, child = key
        if key == last_key and current is not None:
            current.add(lap)
            continue
        if previous_child[block] is None or child <= previous_child[block]:
            iteration[block] += 1
        previous_child[block] = child
        current = _Occurrence(iteration[block])
        current.add(lap)
        occurrences.setdefault(key, []).append(current)
        last_key = key

    if not indexed:
        return None
    for (block, child), found in occurrences.items():
        blocks[block]["steps"][child]["reps"] = [occurrence.row() for occurrence in found]
    return blocks


__all__ = [
    "FitParseError",
    "REPETITION_ROW_FIELDS",
    "StepIndexMismatch",
    "WORKOUT_ENDED_STEP_INDEX",
    "repetition_execution",
]
