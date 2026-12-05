"""Read every step of a structured run out of the watch's original FIT file.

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

Every step of the plan is reported, in the plan's own shape: the warm-up, each pass of
each step inside a repeat, a long steady block, the cool-down. Which step is "the work"
is a reading of the plan's intent, and how a session of any kind went is the coach's
judgment, so nothing here chooses steps or ranks them. The bytes are parsed and
dropped (AGENTS.md 2): a run's file carries GPS records, and nothing here reads them.
"""

from __future__ import annotations

from typing import Any

from .fit_sets import FitParseError, iter_messages
from .validation import STEP_ROW_FIELDS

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

# One row per occurrence of a step, in the order the contract declares
# (``validation.STEP_ROW_FIELDS``); ``pass`` is which pass through its repeat block it
# was, and 1 for a step outside one.


class StepsUnreadable(ValueError):
    """The laps carry step indices, but they cannot be read as this plan's steps.

    ``observed`` says what was seen, as the unknowns line states it: a lap under an index
    the plan has no step for, laps out of the plan's order (an extra pass, a return
    to a repeat after the cool-down), or a repeat of a single step, whose repetitions
    share one index and cannot be told from one repetition the watch split in two.
    Reporting these laps under the plan's step names would be inventing which step and
    which pass each one was.
    """

    def __init__(self, observed: str) -> None:
        super().__init__(observed)
        self.observed = observed


def _valid(value: Any, width: int) -> int | None:
    if not isinstance(value, int) or value == _INVALID[width]:
        return None
    return value


def _expected(steps: list[dict[str, Any]]) -> tuple[list[tuple[int, int, int | None, int]], int]:
    """Every step occurrence the plan prescribes, in order, and the flattened index count.

    One entry per occurrence: ``(index, top, child, pass)``. ``top`` is the plan step's
    position; ``child`` is the position inside a repeat, or ``None`` for a top-level
    step, whose one pass is 1. A repeat's own control index is counted and never
    expected, because the watch records no lap under it.
    """
    expected: list[tuple[int, int, int | None, int]] = []
    index = 0
    for top, step in enumerate(steps):
        if step.get("kind") == "repeat":
            children = step.get("steps") or []
            first = index
            for passes in range(1, int(step.get("repetitions") or 0) + 1):
                for child in range(len(children)):
                    expected.append((first + child, top, child, passes))
            index += len(children) + 1
        else:
            expected.append((index, top, None, 1))
            index += 1
    return expected, index


class _Occurrence:
    """Laps recorded under one step occurrence, back to back.

    A cell is a value only when every lap in the occurrence carried it: a sum or an
    average over some of the laps would report part of a repetition as the whole of it.
    """

    def __init__(self, passes: int) -> None:
        self.passes = passes
        self.laps: list[dict[int, Any]] = []

    def row(self) -> list[int | None]:
        timers = [_valid(lap.get(_FIELD_TIMER_TIME), 4) for lap in self.laps]
        distances = [_valid(lap.get(_FIELD_DISTANCE), 4) for lap in self.laps]
        # 0 bpm is not a reading: some watches write it where they recorded nothing.
        averages = [_valid(lap.get(_FIELD_AVG_HR), 1) or None for lap in self.laps]
        peaks = [_valid(lap.get(_FIELD_MAX_HR), 1) or None for lap in self.laps]
        speeds = [
            _valid(lap.get(_FIELD_ENHANCED_AVG_SPEED), 4) or _valid(lap.get(_FIELD_AVG_SPEED), 2) or None
            for lap in self.laps
        ]
        timer_ms = sum(timers) if None not in timers else None
        distance_cm = sum(distances) if None not in distances else None
        pace = None
        if timer_ms and None not in speeds:
            # Distance as the watch's own average speed puts it, in mm. The lap distance
            # field is rounded to 10 m on some watches -- 360 m for a 120 s repetition
            # whose speed says 357 m -- and a pace divided out of a rounded distance is
            # off by seconds per kilometre; the speed is what the watch showed as lap pace.
            speed_mm = sum(speed * timer / 1000 for speed, timer in zip(speeds, timers))
            pace = round(timer_ms * 1000 / speed_mm) if speed_mm else None
        elif timer_ms and distance_cm:
            pace = round(timer_ms / distance_cm * 100)
        average = None
        if timer_ms and None not in averages:
            average = round(sum(hr * timer for hr, timer in zip(averages, timers)) / timer_ms)
        peak = max(peaks) if None not in peaks else None
        return [
            self.passes,
            round(timer_ms / 1000) if timer_ms is not None else None,
            round(distance_cm / 100) if distance_cm is not None else None,
            pace or None,
            average or None,
            peak,
        ]


def steps_from_laps(payload: bytes, steps: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """The plan's steps, each with one row per pass the watch recorded, or ``None``.

    The shape is the plan's: a top-level step is ``{name, duration, target, rows}`` with
    its one pass, a repeat is ``{repetitions, steps}`` whose steps carry a row per pass.

    ``None`` means no lap carries a step index: the run was not recorded against a
    delivered workout. That is a different fact from a file that cannot be read, which
    raises ``FitParseError``, and from laps that cannot be read as this plan's
    repetitions, which raises ``StepsUnreadable`` (AGENTS.md 3).

    The laps are walked against the plan's own sequence of step occurrences. A lap
    either continues the occurrence before it (the watch split the step) or starts a
    later occurrence of its step -- the next one, or further on when the run skipped
    ahead; a lap that would go back is a sequence this plan does not describe. A run
    that ends or skips ahead early has fewer rows than ``repetitions`` in a block and
    none in a step it never reached, and neither is filled in.
    """
    expected, flattened = _expected(steps)
    laps = iter_messages(payload, LAP_MESSAGE)

    def _step(step: dict[str, Any]) -> dict[str, Any]:
        return {
            "name": step.get("name"),
            "duration": step.get("duration"),
            "target": step.get("target"),
            "rows": [],
        }

    shaped: list[dict[str, Any]] = [
        {
            "repetitions": step.get("repetitions"),
            "steps": [_step(child) for child in step.get("steps") or []],
        }
        if step.get("kind") == "repeat"
        else _step(step)
        for step in steps
    ]

    indexed = False
    ended = False
    position = -1
    current: _Occurrence | None = None
    occurrences: list[tuple[int, int | None, _Occurrence]] = []

    for lap in laps:
        index = _valid(lap.get(_FIELD_STEP_INDEX), 2)
        if index is None:
            # 65535 is the same marker as the field's invalid value: a lap after the
            # workout ended, or a lap the watch did not tie to any step.
            if indexed:
                ended = True
            continue
        if ended:
            raise StepsUnreadable(
                "a lap carries a workout step after a lap that carried none"
            )
        indexed = True
        if index >= flattened or not any(entry[0] == index for entry in expected):
            raise StepsUnreadable(
                f"a lap was recorded under workout step {index}, which this session's plan "
                "has no work step for"
            )
        here = expected[position] if position >= 0 else None
        ahead = expected[position + 1] if position + 1 < len(expected) else None
        if here is not None and here[0] == index:
            if ahead is not None and ahead[0] == index:
                raise StepsUnreadable(
                    "a repeat of a single step records every repetition under one workout "
                    "step, so its repetitions cannot be told apart"
                )
            current.laps.append(lap)
            continue
        # Forward only, to the next occurrence of this step: a run that left a repeat
        # early and went on to the cool-down skipped the passes between. Nothing earlier
        # is ever revisited, so an extra pass or a return to the repeat is refused.
        target = next(
            (k for k in range(position + 1, len(expected)) if expected[k][0] == index), None
        )
        if target is None:
            raise StepsUnreadable("the laps' workout steps do not follow this session's plan")
        position = target
        entry = expected[target]
        current = _Occurrence(entry[3])
        current.laps.append(lap)
        occurrences.append((entry[1], entry[2], current))

    if not indexed:
        return None
    for top, child, occurrence in occurrences:
        holder = shaped[top] if child is None else shaped[top]["steps"][child]
        holder["rows"].append(occurrence.row())
    return shaped


def laps_after_workout(payload: bytes) -> list[int | None] | None:
    """Every lap recorded after the last lap that carries a workout step, summed into
    one row, or ``None`` when there are none.

    What is observed is only that these laps carry no step index: 65535, which a watch
    writes once the workout's steps are done, reads the same as an index it never
    wrote. Either way they are no step of the plan -- sometimes many minutes, faster or
    slower than the prescription -- and nothing else holds them once the run is read by
    step.
    """
    laps = iter_messages(payload, LAP_MESSAGE)
    after = _Occurrence(1)
    indexed = False
    for lap in laps:
        if _valid(lap.get(_FIELD_STEP_INDEX), 2) is not None:
            indexed = True
            after = _Occurrence(1)  # only what follows the last indexed lap
        elif indexed:
            after.laps.append(lap)
    return after.row() if after.laps else None


__all__ = [
    "FitParseError",
    "STEP_ROW_FIELDS",
    "StepsUnreadable",
    "WORKOUT_ENDED_STEP_INDEX",
    "laps_after_workout",
    "steps_from_laps",
]
