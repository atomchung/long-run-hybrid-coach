"""What a client is handed per coaching read, measured whole (issue #654).

The context budgets (`test_context_budget.py`, `test_context_view.py`) bound one part of
a result: the `context` object. They kept passing while the result a client receives --
the plan, the delivery view, the evidence index, a second copy of `unknowns`, and ten
thousand characters of training judgment -- grew to 60,337 characters for one `week`
read on a real account, and a three-group read crossed the 66,000-character ceiling a
client accepts. Nothing measured the whole thing, so nothing noticed.

So this measures what `session_response` returns, which is what both reads hand back
once a plan exists, on the heavy fixture the field budgets already use. That fixture is
the right size: a `today` read on it measures within two percent of the same read on the
owner's own account on 2026-12-10.

Two shapes per read, because a conversation pays two prices:

``first``  the opening read of a conversation: the training judgment and the plan in
           full.
``held``   a later read that names both as already held -- what the descriptions ask a
           client to send once it has them.

And one journey: "what should I do today", then "I slept badly, should I still train",
then "how should the rest of the week go", in one conversation. On this fixture it was
135,990 characters before issue #654 and is 88,465 after it.

A ceiling here is a total, not a field's allowance. Raising one means saying what the
extra characters buy, in the comment beside it -- and then checking whether something
already in the response can make room instead. The per-field budgets were raised one
reasoned step at a time; this is the number those steps add up to.
"""

from __future__ import annotations

import json
import unittest
from typing import Any

from garmin_coach_loop import context_view, orchestration
from garmin_coach_loop.gateway import guidance_digest, session_response
from garmin_coach_loop.mcp_transport import MAX_CLIENT_RESULT_CHARACTERS
from tests.test_context_budget import _heavy_context, _plan


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


# A real account with nothing limiting today validates with no warning.
_VALIDATION = {"status": "passed", "errors": [], "warnings": []}
_RECONCILIATION = {"status": "read_only", "applied": [], "ambiguous": [], "unmatched_planned": []}

# Measured on this fixture, plus about two percent. What the athlete said is one
# `athlete_notes` list in the core every read carries (a fortnight of daily notes and a
# standing one: 1,271 on this fixture), where a day's note used to ride only `today` and
# `recovery`. So those two reads and the default read are a little smaller than before
# and the other groups a little larger. The default first read measures
# 64,907 including dated weekly maxima and partial weeks (+1,597).
# Keep the default below the client limit; single-group reads retain about 2% margin.
FIRST_READ_CEILINGS: dict[tuple[str, ...], int] = {
    ("today",): 47_500,
    ("week",): 49_300,
    ("cycle",): 53_800,
    ("strength",): 37_600,
    ("session_detail",): 33_300,
    ("recovery",): 32_500,
    ("history",): 37_700,
    ("records",): 29_500,
    context_view.DEFAULT_READ: 65_600,
}
HELD_READ_CEILINGS: dict[tuple[str, ...], int] = {
    ("today",): 28_600,
    ("week",): 30_500,
    ("cycle",): 35_000,
    ("strength",): 18_700,
    ("session_detail",): 14_500,
    ("recovery",): 13_600,
    ("history",): 26_200,
    ("records",): 17_900,
    context_view.DEFAULT_READ: 47_500,
}
# 87,984 measured (88,465 after issue #654).
JOURNEY_CEILING = 90_000


class ResponseBudgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.context = _heavy_context()
        cls.plan = _plan()
        cls.judgment = orchestration.training_judgment()

    def response(self, groups: tuple[str, ...], *, held: bool) -> dict[str, Any]:
        return session_response(
            context=self.context,
            groups=groups,
            plan=self.plan,
            plan_id=self.plan["plan_id"],
            plan_version=self.plan["version"],
            validation=_VALIDATION,
            today=None,
            unresolved=None,
            reconciliation=_RECONCILIATION,
            judgment=self.judgment,
            guidance_received=held,
            held_digest=guidance_digest(self.judgment) if held else None,
            plan_version_held=self.plan["version"] if held else None,
        )

    def test_every_first_read_fits_its_ceiling(self):
        for groups, ceiling in FIRST_READ_CEILINGS.items():
            with self.subTest(read=groups):
                self.assertLessEqual(_size(self.response(groups, held=False)), ceiling)

    def test_every_later_read_fits_its_ceiling(self):
        for groups, ceiling in HELD_READ_CEILINGS.items():
            with self.subTest(read=groups):
                self.assertLessEqual(_size(self.response(groups, held=True)), ceiling)

    def test_a_day_question_then_recovery_then_the_week_fits_one_budget(self):
        journey = (
            _size(self.response(("today",), held=False))
            + _size(self.response(("recovery",), held=True))
            + _size(self.response(("week",), held=True))
        )
        self.assertLessEqual(journey, JOURNEY_CEILING)

    def test_the_read_a_client_gets_by_naming_nothing_fits_what_it_accepts(self):
        """A client that sends no read gets today and week; that must still arrive.

        Every group at once does not, and is refused with directions instead -- that is
        `read: ["all"]`'s documented cost. The default read has no such escape.
        """
        default = _size(self.response(context_view.DEFAULT_READ, held=False))
        self.assertLess(default, MAX_CLIENT_RESULT_CHARACTERS)

    def test_a_held_read_carries_neither_the_judgment_nor_the_plan_again(self):
        first = self.response(("recovery",), held=False)
        later = self.response(("recovery",), held=True)
        self.assertEqual(self.judgment, first["coaching_guidance"])
        self.assertIn("current_plan", first["plan_state"])
        self.assertNotIn("current_plan", later["plan_state"])
        self.assertLess(len(later["coaching_guidance"]) * 20, len(self.judgment))
        # Everything else is the same evidence, byte for byte.
        self.assertEqual(first["context"], later["context"])
        self.assertEqual(first["evidence_index"], later["evidence_index"])


if __name__ == "__main__":
    unittest.main()
