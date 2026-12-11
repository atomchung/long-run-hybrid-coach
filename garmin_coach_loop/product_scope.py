"""Whether a deployment reads health data, and what it hands the model when it does not.

``product_identity`` decides whose records a deployment holds. This module decides one
capability on top of that: whether the deployment reads and keeps the categories a
directory review named as health information -- sleep, HRV, resting heart rate, body
measurements and reported symptoms. Exercise heart rate, pace, load and how the athlete
says they feel are training evidence and stay either way.

The two are separate settings so the capability can move without moving anybody's plan:
``GARMIN_COACH_LOOP_HEALTH_DATA`` is ``on`` or ``off`` per deployment, and unset it follows
the product (on for hybrid, off for training). ``GatewayConfig.intervals_oauth_scopes``
owns the requested permissions: a training deployment with health data off omits wellness
access, while the full product keeps its existing scopes. The switch itself neither
expands an existing grant nor asks the athlete to authorize a new capability.

With health data off the exclusion is made at every layer that could otherwise reach the
data, because a field missing from a schema is only a suggestion to a client:

- The wellness endpoint is never requested -- not read and then dropped.
- The catalogue omits the tool, the input fields and the reason codes that carry them,
  and ``refusal`` refuses them on a direct call as well.
- An upload keeps its sessions and counts its body and recovery records as not kept.
- The instructions and coaching guidance the model is handed do not ask for them.

The full surface's served bytes are the reviewed ones and are not touched. The surface
without health data is derived from them by named edits, each required to match the full
text exactly once: when that text changes, building it fails at startup rather than
serving a sentence nobody re-read.
"""

from __future__ import annotations

import copy
import dataclasses
import functools
from collections.abc import Callable
from typing import Any

from . import mcp_transport, orchestration
from .product_identity import DEFAULT_PRODUCT, validate_product


HEALTH_DATA_ENV_VAR = "GARMIN_COACH_LOOP_HEALTH_DATA"
_HEALTH_DATA_VALUES = {"on": True, "off": False}


class ProductScopeError(RuntimeError):
    """A health data setting is unknown, or the derived surface no longer matches."""


def health_data_default(product: str) -> bool:
    """What a deployment of ``product`` does when the switch is not set."""
    from .product_profiles import get_profile
    return get_profile(product).health_data


def health_data_setting(value: str | None) -> bool | None:
    """The switch as configured: ``True``/``False``, or ``None`` when it is not set."""
    text = str(value or "").strip().lower()
    if not text:
        return None
    if text not in _HEALTH_DATA_VALUES:
        raise ProductScopeError(f"{HEALTH_DATA_ENV_VAR} must be on or off")
    return _HEALTH_DATA_VALUES[text]


# --------------------------------------------------------------------------------------
# Watch pairing
# --------------------------------------------------------------------------------------

WATCH_TOOLS = frozenset({"connectWatch"})


def watch_pairing(product: str, health_data: bool) -> bool:
    """Training accepts exercise uploads; hybrid preserves its health-on pairing boundary."""
    return validate_product(product) == "training" or health_data is True


# What a deployment without health data never reaches
# --------------------------------------------------------------------------------------

_EXCLUDED_TOOLS = frozenset({"recordBodyMeasurement"})
_EXCLUDED_KINDS = frozenset({"body_measurement_record"})
# Route kind -> top-level request fields that carry an excluded category.
_EXCLUDED_FIELDS: dict[str, tuple[str, ...]] = {
    "session": ("red_flags", "all_clear", "recovery_signals"),
    "decision_prepare": ("red_flags",),
    "training_preference_record": ("symptom",),
}
# The part of those the full schema still declares, and so the part dropped from it.
# ``red_flags`` is refused by name above for a client holding an older catalogue.
_DROPPED_FIELDS: dict[str, tuple[str, ...]] = {
    "session": ("all_clear", "recovery_signals"),
    "training_preference_record": ("symptom",),
}
_EXCLUDED_REASON_CODES = frozenset(
    {"multi_signal_recovery_down", "recovery_signal_mixed", "pain_or_illness_flag"}
)
_EXCLUDED_RETRACT_KINDS = frozenset({"body_measurement", "recovery_reading"})

OUTSIDE_SCOPE_ERROR = "outside_product_scope"
_NOT_COLLECTED = (
    "This coach does not collect sleep, HRV, resting heart rate, body measurements or "
    "symptoms."
)

def refusal(health_data: bool, kind: str, body: dict[str, Any]) -> str | None:
    """Why this deployment will not accept one call, or ``None`` when it will.

    Checked by the gateway before any handler runs, so a client holding a cached full
    catalogue, or calling the route directly, reaches the same boundary the catalogue
    without health data describes. A null field is an omitted one; anything else is a
    statement.
    """
    if health_data:
        return None
    if kind in _EXCLUDED_KINDS:
        return f"{_NOT_COLLECTED} Nothing was stored."
    present = [name for name in _EXCLUDED_FIELDS.get(kind, ()) if body.get(name) is not None]
    if present:
        return f"{', '.join(present)} is not accepted. {_NOT_COLLECTED}"
    if kind == "decision_prepare":
        change = body.get("change_request")
        codes = change.get("reason_codes") if isinstance(change, dict) else None
        if isinstance(codes, list):
            excluded = sorted(str(code) for code in codes if code in _EXCLUDED_REASON_CODES)
            if excluded:
                return (
                    f"reason_codes {', '.join(excluded)} are not accepted. {_NOT_COLLECTED}"
                )
    if kind == "athlete_record_retract" and body.get("kind") in _EXCLUDED_RETRACT_KINDS:
        return f"kind {body.get('kind')} is not a record this coach holds. {_NOT_COLLECTED}"
    return None


# What the model is not shown of a context when health data is off. The held context keeps the
# contract's required recovery keys -- unknown, empty or null, since nothing filled them --
# because validation and the decision record are shared code; an empty sleep row is still
# an invitation to ask about sleep, so the model is handed the context without them.
_HIDDEN_CONTEXT_FIELDS = (
    "coverage",
    "recovery_trends",
    "recovery_signals",
    "reported_recovery",
    "body_measurements",
)
_HIDDEN_UNKNOWNS = frozenset(
    {
        "red_flags_not_confirmed",
        "sleep_data_unavailable",
        "hrv_data_unavailable",
        "resting_hr_unavailable",
    }
)


def visible_context(health_data: bool, context: dict[str, Any]) -> dict[str, Any]:
    """The part of one validated context this deployment shows the model."""
    if health_data:
        return context
    shown = {key: value for key, value in context.items() if key not in _HIDDEN_CONTEXT_FIELDS}
    for key, hidden in (("freshness", "recovery"), ("constraints", "red_flags")):
        if isinstance(shown.get(key), dict):
            shown[key] = {name: value for name, value in shown[key].items() if name != hidden}
    if isinstance(shown.get("unknowns"), list):
        shown["unknowns"] = [entry for entry in shown["unknowns"] if entry not in _HIDDEN_UNKNOWNS]
    return shown


# Keys and notes stripped from every answer, wherever they sit in it. `visible_context`
# shapes the context; this is the last pass over the whole answer, for the parts built
# beside it -- validation warnings, top-level unknowns, pre-plan observations, a record
# kept while the switch was on -- and for any path added after it.
_HIDDEN_ANSWER_KEYS = frozenset(
    {
        "body_measurements",
        "reported_recovery",
        "recovery_trends",
        "recovery_signals",
        "recovery_recording",
        # A note's symptom; this deployment refuses one, and a row never shows one.
        "symptom",
    }
)
_NOTE_KEYS = frozenset({"unknowns", "warnings"})
# Matched anywhere in a note: validation prefixes its messages ("context: red flag ...").
_HIDDEN_NOTE_MARKERS = ("red flag ", "recovery freshness ", *sorted(_HIDDEN_UNKNOWNS))


def visible_answer(health_data: bool, answer: dict[str, Any]) -> dict[str, Any]:
    """One tool result as this deployment hands it to the model."""
    if health_data:
        return answer
    return _strip(answer)


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _notes(item) if key in _NOTE_KEYS else _strip(item)
            for key, item in value.items()
            if key not in _HIDDEN_ANSWER_KEYS
        }
    if isinstance(value, list):
        return [_strip(item) for item in value]
    return value


def _notes(value: Any) -> Any:
    if not isinstance(value, list):
        return _strip(value)
    return [
        item
        for item in value
        if not (isinstance(item, str) and any(marker in item for marker in _HIDDEN_NOTE_MARKERS))
    ]


def state_read_unknowns(health_data: bool, unknowns: tuple[str, ...]) -> tuple[str, ...]:
    """``getCoachState``'s standing unknowns, without asking for symptoms it cannot take."""
    if health_data:
        return unknowns
    edited = tuple(
        entry.replace("(red flags, soreness, availability)", "(soreness, availability)")
        for entry in unknowns
    )
    if edited == unknowns:
        raise ProductScopeError("getCoachState unknowns no longer name red flags")
    return edited


# --------------------------------------------------------------------------------------
# Deriving the surface without health data from the full one
# --------------------------------------------------------------------------------------


def _once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise ProductScopeError(
            f"health-data edit no longer matches the full text exactly once: {old[:80]!r}"
        )
    return text.replace(old, new)


def _drop(mapping: dict[str, Any], *names: str) -> None:
    for name in names:
        if name not in mapping:
            raise ProductScopeError(f"health-data edit names a field the full surface lacks: {name}")
        del mapping[name]


def _without(values: list[Any], excluded: frozenset[str]) -> list[Any]:
    if not excluded <= set(values):
        raise ProductScopeError(f"health-data edit names values the full surface lacks: {sorted(excluded)}")
    return [value for value in values if value not in excluded]


def _session(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    schema = copy.deepcopy(tool.input_schema)
    properties = schema["properties"]
    _drop(properties, *_DROPPED_FIELDS["session"])
    properties["read"]["description"] = _once(
        properties["read"]["description"],
        "recovery: sleep, HRV, resting heart rate. ",
        "recovery: how the athlete said they felt. ",
    )
    output = copy.deepcopy(tool.output_schema)
    _drop(output["properties"], "recovery_recording")
    # The full tool is destructive only because a recovery upload overwrites a stated
    # reading; without one, reconciliation is the append-only plan chain it always was.
    annotations = {**tool.annotations, "destructiveHint": False}
    description = _once(
        tool.description,
        "Use for recording supplied recovery evidence while refreshing the session. ",
        "Use to refresh the session and reconcile verified activity links. ",
    )
    return dataclasses.replace(
        tool, input_schema=schema, output_schema=output, annotations=annotations, description=description
    )


def _prepare_decision(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    schema = copy.deepcopy(tool.input_schema)
    properties = schema["properties"]
    change = properties["change_request"]["properties"]
    codes = change["reason_codes"]["items"]
    codes["enum"] = _without(codes["enum"], _EXCLUDED_REASON_CODES)
    field = change["evidence"]["items"]["properties"]["field"]
    field["description"] = _once(
        field["description"], "recovery_trends.hrv or recent_actuals", "recent_actuals"
    )
    # The week-intent description (issue #602) reaches the full product only. The Plugin's
    # catalogue is the reviewed one and moves with a Plugin release, not with the full
    # product's (AGENTS.md "Version numbers").
    _drop(change["week"]["properties"]["intent"], "description")
    return dataclasses.replace(tool, input_schema=schema)


def _subjective_state(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    text = _once(tool.description, "我覺得很累, 最近睡不好, 腿還是很沉", "我覺得很累, 腿還是很沉")
    text = _once(text, "not scored, not turned into a recovery number, and", "not scored, and")
    text = _once(
        text,
        "Symptoms do not come here: pain, illness, chest pain, dizziness or unusual "
        "symptoms are a note on recordTrainingPreference, which limits the day they "
        "are stated.",
        "Symptoms are not stored here.",
    )
    return dataclasses.replace(tool, description=text)


def _retract(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    text = _once(
        tool.description,
        "re-send the matching record tool, or startCoachSession's recovery_signals for a "
        "recovery correction. recovery_reading removes all stored self-reported readings "
        "for the date and leaves provider readings untouched; session_not_trained",
        "re-send the matching record tool. session_not_trained",
    )
    schema = copy.deepcopy(tool.input_schema)
    kind = schema["properties"]["kind"]
    kind["enum"] = _without(kind["enum"], _EXCLUDED_RETRACT_KINDS)
    return dataclasses.replace(tool, description=text, input_schema=schema)


def _history_import(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    schema = copy.deepcopy(tool.input_schema)
    content = schema["properties"]["content"]
    content["description"] = _once(
        content["description"],
        "the <Workout> and body-mass <Record> elements",
        "the <Workout> elements",
    )
    output = copy.deepcopy(tool.output_schema)
    _drop(
        output["properties"],
        "measurements_added",
        "measurements_skipped",
        "recovery_added",
        "recovery_skipped",
    )
    return dataclasses.replace(tool, input_schema=schema, output_schema=output)


def _apply_decision(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    # The full product records a symptom first; without one a change made because the
    # athlete feels unwell is applied like any other.
    text = _once(
        tool.description,
        " Record a new symptom with recordTrainingPreference before applying.",
        "",
    )
    return dataclasses.replace(tool, description=text)


def _long_term_goal(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    # A weight goal is still the athlete's to state; it is just not an example this
    # coach offers, since it keeps no body measurement to read progress against.
    text = _once(tool.description, "-- a body weight, a VO2max,", "-- a VO2max,")
    schema = copy.deepcopy(tool.input_schema)
    metric = schema["properties"]["metric"]
    metric["description"] = _once(metric["description"], "體重, VO2max, 5K", "VO2max, 5K, 深蹲")
    return dataclasses.replace(tool, description=text, input_schema=schema)


def _training_note(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    # No symptom and no body here: a note is an arrangement the athlete plans around.
    text = _once(tool.description, "states something to plan around", "states an arrangement to plan around")
    text = _once(
        text,
        ", a standing instruction about how they train or record, or their body -- a knee "
        "that hurts, a cold, a surgery.",
        ", or a standing instruction about how they train or record.",
    )
    text = _once(
        text,
        "For their body, confirm what you will record before recording it. Set symptom "
        "only for one they have now: the day it is stated it limits that day to rest or a "
        "human decision, and from the next day the note is context to train around and "
        "ask about. On its review day ask whether it has resolved, and remove it with "
        "retractAthleteRecord when it has. Tiredness or poor sleep is recordSubjectiveState.",
        "A note holds an arrangement the athlete plans around.",
    )
    schema = copy.deepcopy(tool.input_schema)
    _drop(schema["properties"], *_DROPPED_FIELDS["training_preference_record"])
    return dataclasses.replace(tool, description=text, input_schema=schema)


_TOOL_EDITS: dict[str, Callable[[mcp_transport.Tool], mcp_transport.Tool]] = {
    "recordTrainingPreference": _training_note,
    "startCoachSession": _session,
    "prepareCoachDecision": _prepare_decision,
    "applyCoachDecision": _apply_decision,
    "recordLongTermGoal": _long_term_goal,
    "recordSubjectiveState": _subjective_state,
    "retractAthleteRecord": _retract,
    "importAthleteHistory": _history_import,
}


def tools_without_watch(tools: tuple[mcp_transport.Tool, ...]) -> tuple[mcp_transport.Tool, ...]:
    """The full tools less the ones that pair a watch, otherwise byte for byte."""
    missing = WATCH_TOOLS - {tool.name for tool in tools}
    if missing:
        raise ProductScopeError(f"watch tools the full surface lacks: {sorted(missing)}")
    return tuple(tool for tool in tools if tool.name not in WATCH_TOOLS)


def tools_without_health(tools: tuple[mcp_transport.Tool, ...]) -> tuple[mcp_transport.Tool, ...]:
    """Filter health evidence independently of a product's watch-pairing routes."""
    names = {tool.name for tool in tools}
    missing = (_EXCLUDED_TOOLS | set(_TOOL_EDITS)) - names
    if missing:
        raise ProductScopeError(f"health-data edits name tools the full surface lacks: {sorted(missing)}")
    return tuple(
        _TOOL_EDITS.get(tool.name, lambda unchanged: unchanged)(tool)
        for tool in tools
        if tool.name not in _EXCLUDED_TOOLS
    )


def instructions_without_health(text: str) -> str:
    """The orchestration prompt without the routes this deployment does not have."""
    text = _once(
        text,
        "- A stated weight or body fat goes to `recordBodyMeasurement`; a session no device\n"
        "  recorded to `recordActivitySummary`; an uploaded export -- CSV, Apple Health, `.fit`\n"
        "  -- to `importAthleteHistory`.",
        "- A session no device recorded goes to `recordActivitySummary`; an uploaded export\n"
        "  -- CSV, Apple Health, `.fit` -- to `importAthleteHistory`.",
    )
    text = _once(
        text,
        "a note for a period, their body\n  included, is `recordTrainingPreference`.",
        "a note for a period is\n  `recordTrainingPreference`.",
    )
    text = _once(
        text,
        " Use `startCoachSession` to\n"
        "  record recovery readings.", "",
    )
    return _once(
        text,
        "- Use volunteered execution details in the assessment. `recordSubjectiveState` saves\n"
        "  a separate note when asked. A symptom is recorded before apply.",
        "- Use volunteered execution details in the assessment. `recordSubjectiveState` saves\n"
        "  a separate note when asked.\n"
        "  Sleep, HRV, resting heart rate, body measurements and symptoms are not stored\n"
        "  here.",
    )


_BODY_COMPOSITION_HEADING = "\n\n## Body composition goals and trends\n"


def judgment_without_health(text: str) -> str:
    """The coaching guidance without the readings this deployment does not take."""
    head, found, tail = text.partition(_BODY_COMPOSITION_HEADING)
    if not found or "\n## " in tail or _BODY_COMPOSITION_HEADING in tail:
        raise ProductScopeError("body composition is no longer the last guidance section")
    text = _once(
        head,
        "read it\nagainst that day's recovery state. Where the recovery reading is "
        "unavailable, that\nis unknown",
        "read it\nagainst what the athlete said about how they felt that day. Where they said\n"
        "nothing, that is unknown",
    )
    text = _once(
        text,
        "Use multi-signal recovery trends in context. One wearable value should not flip\n"
        "the plan, while a current red flag remains important regardless of wearable\n"
        "scores. Respect",
        "Respect",
    )
    return _once(
        text,
        "such as sleep,\navailable time, or nutrition",
        "such as\navailable time or nutrition",
    )


# --------------------------------------------------------------------------------------
# One surface per health data setting
# --------------------------------------------------------------------------------------


def _prompt_messages(description: str, text: str) -> dict[str, Any]:
    return {
        "description": description,
        "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
    }


@dataclasses.dataclass(frozen=True)
class Surface:
    """Everything a client of one deployment is handed: tools, prompts and instructions."""

    health_data: bool
    tools: tuple[mcp_transport.Tool, ...]
    instructions: Callable[[], str]
    training_judgment: Callable[[], str]

    @functools.cached_property
    def tools_by_name(self) -> dict[str, mcp_transport.Tool]:
        return {tool.name: tool for tool in self.tools}

    @functools.cached_property
    def prompts(self) -> dict[str, tuple[Callable[[], Any], Callable[[], Any]]]:
        if self.health_data:
            return orchestration.PROMPTS
        return {
            orchestration.PROMPT_NAME: (
                orchestration.prompt_descriptor,
                lambda: _prompt_messages(orchestration.PROMPT_DESCRIPTION, self.instructions()),
            ),
            orchestration.TRAINING_PROMPT_NAME: (
                orchestration.training_prompt_descriptor,
                lambda: _prompt_messages(
                    orchestration.TRAINING_PROMPT_DESCRIPTION, self.training_judgment()
                ),
            ),
        }

    def tool_catalogue_sha256(self) -> str:
        return mcp_transport.tool_catalogue_sha256(self.tools)


# Looked up at call time rather than bound here, so the full surface is exactly
# whatever `orchestration` answers -- the module the release binds and the tests patch.
FULL_SURFACE = Surface(
    health_data=True,
    tools=mcp_transport.TOOLS,
    instructions=lambda: orchestration.instructions(),
    training_judgment=lambda: orchestration.training_judgment(),
)


def _training_watch_tool(tool: mcp_transport.Tool) -> mcp_transport.Tool:
    if tool.name == "connectWatch":
        output = copy.deepcopy(tool.output_schema)
        props = output["properties"]
        props["status"] = {"type": "string", "enum": ["code_issued"]}
        props["code"]["description"] = "Give the entire P-prefixed Plugin code to the athlete."
        del props["detail"]
        return dataclasses.replace(
            tool,
            description=(
                "When the athlete asks to connect PacePal Run to this coach, issue a code "
                "for the field's settings in the Connect IQ app. Call with no arguments. "
                "Relay the full code, what the field sends, retention, and how to stop. "
                "Codes displayed on the watch belong to the full Coach."
            ),
            annotations={**tool.annotations, "destructiveHint": False},
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            output_schema=output,
        )
    if tool.name in {"startCoachSession", "getCoachState"}:
        output = copy.deepcopy(tool.output_schema)
        output["properties"]["watch_run"] = {
            "type": ["object", "null"],
            "description": "Latest run from this coach's paired field; in_intervals identifies a synced match.",
        }
        return dataclasses.replace(tool, output_schema=output)
    return tool


@functools.cache
def _surface_without_health() -> Surface:
    surface = Surface(
        health_data=False,
        tools=tools_without_health(mcp_transport.TOOLS),
        instructions=lambda: instructions_without_health(orchestration.instructions()),
        training_judgment=lambda: judgment_without_health(orchestration.training_judgment()),
    )
    # Derived once here so a full text change fails the deployment's startup, not the
    # first athlete's turn.
    surface.instructions()
    surface.training_judgment()
    return surface


@functools.cache
def surface(health_data: bool, *, product: str) -> Surface:
    """Combine the deployment's data setting with its supported pairing directions."""
    validate_product(product)
    base = FULL_SURFACE if health_data else _surface_without_health()
    if product == "training":
        return dataclasses.replace(base, tools=tuple(_training_watch_tool(tool) for tool in base.tools))
    if not health_data:
        return dataclasses.replace(base, tools=tools_without_watch(base.tools))
    return base
