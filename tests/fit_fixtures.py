"""Synthetic FIT payloads for tests that must not commit a real activity file.

AGENTS.md 2 keeps FIT activities out of this repository, so a test that needs the
set reader to be exercised builds its bytes here instead of loading a fixture.
"""

from __future__ import annotations

import struct


def fit_file_without_sets() -> bytes:
    """A structurally valid FIT file carrying no records at all.

    What a strength activity started but never stepped through produces: the reader
    walks it, finds no set messages, and answers "no sets" rather than raising. That
    is a different fact from a file that could not be parsed, and the two must stay
    distinguishable (AGENTS.md 3). The trailing two bytes are the file CRC slot; the
    reader bounds its walk by the header's declared data size and never reads them.
    """
    header = struct.pack("<BBHI4sH", 14, 0x20, 2140, 0, b".FIT", 0)
    return header + struct.pack("<H", 0)


# A heart-rate series far shorter than the reader's fifteen-minute floor, so drift
# reports nothing for it. A test that is actually about drift supplies its own.
STREAMS_TOO_SHORT_FOR_DRIFT = [{"type": "heartrate", "data": [130, 131, 132]}]


def fit_file_with_sets(sets: list[tuple[int, int]]) -> bytes:
    """A FIT file carrying one ``set`` message per ``(duration_ms, set_type)`` pair.

    ``set_type`` is 1 for a working set and 0 for the rest after it, which is how the
    device tells them apart. Built here rather than committed as a captured file for
    the reason at the top of this module.
    """
    # One definition message declaring the two fields the reader looks at, then one
    # data message per set. Field 0 is duration (uint32), field 5 is set_type (enum).
    definition = (
        bytes([0x40, 0x00, 0x00])
        + struct.pack("<H", 225)
        + bytes([2, 0, 4, 0x86, 5, 1, 0x00])
    )
    records = b"".join(
        bytes([0x00]) + struct.pack("<I", duration) + bytes([set_type])
        for duration, set_type in sets
    )
    body = definition + records
    header = struct.pack("<BBHI4sH", 14, 0x20, 2140, len(body), b".FIT", 0)
    return header + body + struct.pack("<H", 0)


# A lap recorded after the workout ended, or under no workout step at all.
NO_STEP = 0xFFFF


def fit_file_with_laps(laps: list[tuple], *, speed_field: int = 110) -> bytes:
    """A FIT file carrying one ``lap`` message per ``(step, seconds, metres, hr, max_hr[, speed])``.

    ``step`` is the workout step index the watch recorded the lap under (field 71), or
    ``NO_STEP``. ``speed`` is the lap's average speed in mm/s; left out, it is written from
    the lap's distance and time, and ``None`` writes the field's invalid marker. It goes
    in ``enhanced_avg_speed`` (110) or, with ``speed_field=13``, the older ``avg_speed``.
    ``None`` seconds, metres or heart rates are written as the field's invalid marker.
    Built here rather than committed as a captured file, because a run's file carries
    GPS (AGENTS.md 2).
    """
    speed_size, speed_base, speed_format, speed_invalid = (
        (4, 0x86, "I", 0xFFFFFFFF) if speed_field == 110 else (2, 0x84, "H", 0xFFFF)
    )
    # Fields: 71 wkt_step_index (uint16), 8 total_timer_time (uint32 ms), 9 total_distance
    # (uint32 cm), the speed field (mm/s), 15 avg_heart_rate (uint8), 16 max_heart_rate
    # (uint8).
    definition = (
        bytes([0x40, 0x00, 0x00])
        + struct.pack("<H", 19)
        + bytes([6, 71, 2, 0x84, 8, 4, 0x86, 9, 4, 0x86, speed_field, speed_size, speed_base,
                 15, 1, 0x02, 16, 1, 0x02])
    )

    def record(lap: tuple) -> bytes:
        step, seconds, metres, hr, max_hr = lap[:5]
        if len(lap) > 5:
            speed = lap[5]
        elif seconds and metres is not None:
            speed = round(metres / seconds * 1000)
        else:
            speed = None
        return (
            bytes([0x00])
            + struct.pack(
                "<HII",
                step,
                0xFFFFFFFF if seconds is None else seconds * 1000,
                0xFFFFFFFF if metres is None else metres * 100,
            )
            + struct.pack(f"<{speed_format}", speed_invalid if speed is None else speed)
            + bytes([0xFF if hr is None else hr, 0xFF if max_hr is None else max_hr])
        )

    body = definition + b"".join(record(lap) for lap in laps)
    header = struct.pack("<BBHI4sH", 14, 0x20, 2140, len(body), b".FIT", 0)
    return header + body + struct.pack("<H", 0)


def hr_stream(samples: list[int]) -> list[dict]:
    return [{"type": "heartrate", "data": samples}]


def drift_streams(**series: list[float]) -> list[dict]:
    """Streams keyed the way the provider returns them, for a drift test."""
    return [{"type": name, "data": data} for name, data in series.items()]
