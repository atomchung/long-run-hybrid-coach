"""Private, append-only local state for continuous Coach Loop use.

The store keeps only PlanState versions, DecisionEvents, and integrity receipts. It
never persists CoachContext, provider credentials, raw payloads, GPS, FIT activities,
or connection state.
"""

from __future__ import annotations

import copy
import datetime as dt
import errno
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# The athlete's timezone is defined once, where the context window already resolves it.
from .context_core import DEFAULT_TIMEZONE

from .delivery_content import delivery_session_content
from .validation import (
    ACTIONABLE_MATCH_STATUSES,
    validate_bundle,
    validate_decision_event,
    validate_plan_state,
)


STORE_SCHEMA_VERSION = "1.0"

# The forward-only guard version (archived issue #88): what this checkout writes into a store's
# PlanState, DecisionEvent, and manifest shape. Deliberately independent of
# STORE_SCHEMA_VERSION above and the *_SCHEMA_VERSION constants in validation.py -- those
# have stayed at "1.0" through several additive field changes, so they are not the number
# AGENTS.md's "land the schema change on main" warning is actually about. This is: every
# write path compares it against the value recorded in the store before touching anything
# (see _inspect_store), and it is the one that must move in the same change that lands a
# PlanState/DecisionEvent shape change an older checkout could not safely open or extend.
# A purely additive, optional field does not need a bump.
#
# 2 (archived issue #93): `session.plan` became a required discriminated union and
# `session.prescription` a required rendering of it, while `structured_workout` and
# `strength_movements` stopped being accepted at all. Neither direction survives the
# change -- a store written under 1 has no `plan` for this code to read, and a store
# written under 2 carries a `plan` older code rejects as an unknown field -- so this is
# exactly the shape change the number exists to announce. Not a compatibility shim:
# stored plans under 1 still do not open, and the athlete regenerates once. What the bump
# buys is that the failure says so.
# 3 (archived issue #113): `session.execution` may carry `superseded_external_id`, the Intervals
# event a confirmed change left on the calendar. Optional and additive, which would not by
# itself need a bump -- except that `validate_plan_state` refuses an unexpected key inside
# `execution`, so a store where any session carries it does not open under a checkout that
# has not been taught the field. Not the new field failing: the whole store. That is the
# direction this number exists to announce.
# 4 (issue #61): `plan.cycle` carries `outlook`, the remaining weeks of the cycle as the
# athlete sees them. Required, but the reason for the bump is the same one as 3 and would
# apply even if it were optional: `validate_plan_state` refuses an unexpected key inside
# `cycle`, so a store whose plan carries it does not open under a checkout that has not
# been taught it -- not that field, the whole history.
# 5 (issues #13, #75): `plan.goal` may carry `measurement` -- the runnable half of the
# cycle's protocol -- and a session may carry `measures`, naming the session it repeats
# for it. Both optional, and both refused as unknown keys by a checkout that predates
# them, which is the same whole-store failure as 3 and 4.
# 6 (issue #56): a session may carry `coach_note`, the one sentence the coach wants beside
# it, which travels to Intervals inside the delivered description. Optional, and the bump
# is for the reason 3, 4 and 5 were: `validate_plan_state` refuses an unexpected key on a
# session, so one plan carrying a note is one store an older checkout cannot open at all.
# 7 (issue #575): `plan.goal` may carry `serves`, the metrics of the long-term goals the
# cycle serves, an empty list meaning none. Optional, and the bump is for the reason 3
# to 6 were: `validate_plan_state` refuses an unexpected key in `goal`, so one plan
# carrying it is one store an older checkout cannot open at all.
#
# Optional `initialization_availability` on the initial commit receipt (issue #281) is
# recovery bookkeeping for the post-commit availability write, the same way
# `confirmed_delivery` is bookkeeping for calendar effects. It is not a PlanState field
# and does not move this number.
# 8: decision events can carry the coach's session assessments.
# 9: a decision's context carries `constraints.unfit_today` instead of `red_flags`, and
# athlete evidence keeps every statement in `athlete_notes`. A checkout that predates
# them refuses the first and would drop the second on its next evidence write.
WRITER_CONTRACT_VERSION = 9

# One delivery may be writing to Intervals at a time, and while it is, the plan it was
# bound to may not change underneath it (archived issue #110). The reservation lives in a file
# beside the manifest rather than in memory: the boundary that has to hold is the store,
# not the process, and a delivery interrupted mid-set has to leave what Intervals already
# accepted somewhere a later run can read.
#
# Schema 2.0 (archived issue #121) turns the reservation into a journal of one operation per
# session. Version 1.0 recorded only `verified` items, which is one state too late: the
# external effect happens at the provider write, not at the read-back that follows it, so
# a write that landed and then failed verification left nothing on disk at all. Forward
# only, deliberately: a 1.0 file is refused rather than migrated (see
# `_read_delivery_attempt`), because guessing which operations a 1.0 file had already
# started is exactly the guess this schema exists to stop.
DELIVERY_ATTEMPT_FILE = "delivery-attempt.json"

# What the athlete said that no device holds -- availability and reported lifts (issues
# #28, #47). Owned by ``athlete_evidence``; named here because an owner directory's own
# contents are this module's business: ``init_store`` has to know which of them may
# legitimately predate a plan, and nothing else in the directory may.
ATHLETE_EVIDENCE_FILE = "athlete-evidence.json"
DELIVERY_ATTEMPT_SCHEMA_VERSION = "2.0"

# The one-line record that this store's history now lives somewhere else (issue #40).
# Written by `seal_store` at the end of a migration to the hosted owner store, and read
# by every write path in this module before it touches anything.
#
# It exists because a store cannot be made canonical by documentation. Two stores holding
# two different current plans for one Intervals account is not a hypothetical: it happened
# on 2026-08-17, local v7 against hosted v6, with three sessions on the calendar the hosted
# side had never heard of. What stopped it from being caught was that both stores were
# perfectly willing to be written to. This file is what makes the migrated one stop.
#
# A sealed store stays fully readable -- `status`, `history`, `doctor-store`, `export-store`
# and snapshots all work, because the history is exactly what a migration hands forward and
# a reader needs. What it may never be again is a *writer*: no decision, no delivery
# observation, no reported evidence, and no restore over the top of it. Releasing the seal
# is an explicit operator act (`seal_store(..., release=True)`), never a side effect.
HOSTED_HANDOFF_FILE = "hosted-handoff.json"
HOSTED_HANDOFF_SCHEMA_VERSION = "1.0"

# What a portable copy of one store is called on the wire, and the shape an import will
# open. A bundle is the append-only chain and nothing else: no lock, no delivery
# reservation, no snapshots, and no handoff marker -- see `export_bundle`.
STORE_BUNDLE_KIND = "garmin-coach-loop-store-bundle"
STORE_BUNDLE_SCHEMA_VERSION = "1.0"

# The life of one provider operation inside an attempt, in order.
#
#   not_started         nothing has been said to Intervals for this session yet.
#   mutation_started    the mutating call is about to be made, or was made and never
#                       answered. Intervals may or may not hold the effect.
#   mutated_unverified  Intervals answered the mutation -- an event id, or a delete
#                       acknowledgement -- and the effect is not yet verified.
#   verified            the exact provider read-back matched. PlanState does not say so.
#   recorded            PlanState records it. Nothing is outstanding for this operation.
#
# Everything between `not_started` and `recorded` is an external effect this store has not
# reconciled, so it is what keeps the reservation open (`unresolved_delivery_operations`).
DELIVERY_OPERATION_STATES = (
    "not_started",
    "mutation_started",
    "mutated_unverified",
    "verified",
    "recorded",
)
_UNRESOLVED_OPERATION_STATES = frozenset(
    {"mutation_started", "mutated_unverified", "verified"}
)
DELIVERY_OPERATION_KINDS = ("upsert", "delete")
DELIVERY_ATTEMPT_KINDS = ("delivery", "withdrawal")

REPO_ROOT = Path(__file__).resolve().parents[1]
COMMIT_PATTERN = re.compile(r"^(\d{8})-(.+)$")


class StateStoreError(RuntimeError):
    """A deterministic state-store operation was blocked."""

    def __init__(self, message: str, *, details: Any | None = None):
        super().__init__(message)
        self.details = details


def default_state_dir() -> Path:
    configured = os.environ.get("GARMIN_COACH_LOOP_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".local" / "share" / "garmin-coach-loop"


def resolve_state_root(state_root: Path | str) -> Path:
    """Resolve a root that holds one private state directory per owner.

    Same containment rule as any single-owner store -- state never lives inside the
    repository. Public so a multi-owner caller can fail at startup rather than on its
    first authenticated request.
    """
    return _state_root(state_root)


def resolve_state_dir(owner_id: str, *, state_root: Path | str) -> Path:
    """Map one owner id to the private state directory that owner alone may reach.

    ``owner_id`` must be the canonical string form of a UUID. Parsing it and then
    demanding ``str(parsed) == owner_id`` rejects path traversal, absolute paths, and
    every non-canonical spelling (braces, ``urn:uuid:``, upper case) in one check: the
    directory name can then only be one of the fixed-shape UUID strings, so no owner can
    ever be steered at another owner's state or outside the root.

    Deliberately unrelated to ``default_state_dir``. That one reads
    ``GARMIN_COACH_LOOP_HOME`` to answer "which store does this machine's CLI user own",
    which is not a question a multi-owner server is allowed to ask.
    """
    if not isinstance(owner_id, str) or not owner_id:
        raise StateStoreError("owner_id must be a non-empty string")
    try:
        parsed = uuid.UUID(owner_id)
    except ValueError as exc:
        raise StateStoreError("owner_id must be a canonical UUID string") from exc
    if str(parsed) != owner_id:
        raise StateStoreError("owner_id must be a canonical UUID string")
    return resolve_state_root(state_root) / "owners" / owner_id


def canonical_hash(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def delivery_session_content_hash(session: dict[str, Any]) -> str:
    """Hash the single delivery-relevant session projection."""
    return canonical_hash(delivery_session_content(session))


def _state_root(path: Path | str) -> Path:
    root = Path(path).expanduser().resolve()
    try:
        root.relative_to(REPO_ROOT)
    except ValueError:
        return root
    raise StateStoreError("state directory must be outside the repository")


def assert_outside_repository(path: Path | str, *, what: str) -> Path:
    """Refuse to write athlete state into the working tree, wherever it came from.

    The same containment rule every store path already obeys, exposed for the one output
    this product produces that is not a store: an exported bundle is the athlete's whole
    plan history in one file, and a file inside the repository is a file one `git add -A`
    away from being published (AGENTS.md invariant 2).
    """
    resolved = Path(path).expanduser().resolve()
    try:
        resolved.relative_to(REPO_ROOT)
    except ValueError:
        return resolved
    raise StateStoreError(f"{what} must be outside the repository")


# What a filesystem failure is allowed to say to whoever asked for the write. `str(exc)`
# is not on that list: an `OSError` interpolates the path it failed on, so a permission
# or space failure inside one owner's directory publishes the deployment's state root and
# that owner's opaque id straight into a client-visible `detail` (issue #282). `errno`
# already carries the part a caller can act on -- reconnect, free space, call the
# operator -- and the OS text stays on the chained cause, where a log and a debugger can
# reach it and a payload cannot.
_OS_FAILURE_DETAILS: tuple[tuple[tuple[int, ...], str], ...] = (
    ((errno.EACCES, errno.EPERM), "permission was refused"),
    (
        tuple(
            code
            for code in (errno.ENOSPC, getattr(errno, "EDQUOT", None))
            if code is not None
        ),
        "the state volume is out of space",
    ),
    ((errno.EROFS,), "the state volume is read only"),
    ((errno.ENOENT,), "it is missing"),
    ((errno.EISDIR, errno.ENOTDIR, errno.ENAMETOOLONG), "its path is not a usable file"),
)


def _os_failure_detail(exc: OSError) -> str:
    """One bounded sentence for one filesystem failure, chosen only by ``errno``."""
    for codes, detail in _OS_FAILURE_DETAILS:
        if exc.errno in codes:
            return detail
    return "the state volume did not answer"


def _reported_name(path: Path) -> str:
    """The filename a refusal may say out loud, which is not always ``path.name``.

    Almost every store file is product-owned -- `store.json`, `plan.json`,
    `athlete-evidence.json` -- so naming it says which fact is missing without saying
    where this deployment keeps it or whose directory it was in.

    The maintenance fence is the exception, and its layout is the reason rather than an
    oversight: it lives *beside* the owner directory so that it can outlive one, so it is
    named after that directory -- which on the hosted deployment is the opaque owner id
    (see ``maintenance_fence_path``). Every message below is one ``str(exc)`` away from a
    client-visible ``state_conflict`` detail, so the fence is named by what it *is*. Which
    owner it was holding was never the part a caller could act on (issue #282).

    A name is filtered here rather than at each message so that one rule covers all of
    them, including the ones a later change adds.
    """
    if path.name.endswith(MAINTENANCE_FENCE_SUFFIX):
        return MAINTENANCE_FENCE_REPORTED_NAME
    return path.name


def _unreadable_file(path: Path, exc: OSError) -> StateStoreError:
    """Refuse a read without repeating what the OS said about it."""
    return StateStoreError(f"cannot read {_reported_name(path)}: {_os_failure_detail(exc)}")


def _unwritable_file(path: Path, exc: OSError) -> StateStoreError:
    """The same rule for a write, including a write that failed on its temporary file."""
    return StateStoreError(f"cannot write {_reported_name(path)}: {_os_failure_detail(exc)}")


# How close to the bottom of the shared volume a write may take it. One volume holds
# every owner's store, so the athlete who fills it is not the athlete whose next write
# tears -- and a write refused a little early is recoverable in a way a half-written
# commit is not (issue #288 item 3). Sixteen mebibytes is orders of magnitude more than
# any single write needs, and small enough against the smallest volume this is deployed
# on to leave an operator room to snapshot, export or delete once it trips.
#
# Deliberately not a per-owner byte quota. Accounting bytes correctly across snapshots,
# archives, temporary files and crashes is far more machinery than this scale justifies;
# what a shared volume needs first is that no one account can reach the bottom of it.
VOLUME_LOW_WATER_BYTES = 16 * 1024 * 1024


def _refuse_when_volume_is_low(path: Path) -> None:
    """Refuse a write before the shared volume is full rather than after.

    One `statvfs` per write, not cached: what this guards against is precisely the case
    where the number is moving.

    A volume that cannot be measured is unknown, not full (AGENTS.md invariant 3).
    Reading an unanswerable `statvfs` as a refusal would take every store on the host
    offline at once, for a reason nobody could see.
    """
    measure = getattr(os, "statvfs", None)
    if measure is None:  # pragma: no cover - POSIX only, which is every host this runs on
        return
    try:
        stats = measure(path.parent)
    except OSError:
        return
    if stats.f_bavail * stats.f_frsize >= VOLUME_LOW_WATER_BYTES:
        return
    raise StateStoreError(
        "the state volume is nearly full, so nothing may be written to it right now"
    )


def _read_object(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise _unreadable_file(path, exc) from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        # Kept specific on purpose. This one describes the *contents* of the file -- a
        # line and a column -- which names a real repair and reveals nothing about where
        # the file lives.
        raise StateStoreError(f"cannot read {_reported_name(path)}: {exc}") from exc
    if not isinstance(value, dict):
        raise StateStoreError(f"{_reported_name(path)} must contain a JSON object")
    return value


def _write_new_json(path: Path, value: dict[str, Any]) -> None:
    _refuse_when_volume_is_low(path)
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise StateStoreError(
            f"refusing to overwrite append-only file {_reported_name(path)}"
        ) from exc
    except OSError as exc:
        raise _unwritable_file(path, exc) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise _unwritable_file(path, exc) from exc
    except Exception:
        path.unlink(missing_ok=True)
        raise


def _write_new_json_text(path: Path, payload: str) -> None:
    """Write one already-serialized store file, refusing anything that is not JSON.

    Verbatim rather than re-serialized, so what an import lands is byte-for-byte what the
    export read and the two ends can be compared directly. The parse is a gate rather than
    a transform: a bundle entry that is not a JSON object never reaches the disk, and the
    refusal names the file instead of surfacing later as a store that will not open.
    """
    _refuse_when_volume_is_low(path)
    try:
        value = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise StateStoreError(f"{_reported_name(path)} is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise StateStoreError(f"{_reported_name(path)} must contain a JSON object")
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        raise _unwritable_file(path, exc) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise _unwritable_file(path, exc) from exc
    except Exception:
        path.unlink(missing_ok=True)
        raise


def _atomic_json(path: Path, value: dict[str, Any], *, guard_volume: bool = True) -> None:
    """Replace one store file in one step, or leave the old one exactly as it was.

    Every step here can fail on the volume rather than on the value -- `mkstemp` on a
    full disk, `chmod`/`fsync` on a read-only mount, `replace` on a directory that lost
    its permissions -- and each of those `OSError`s names the temporary file's absolute
    path. They are converted here rather than at each caller so that one rule covers all
    of them (issue #282); the temporary name in particular never reaches anybody.

    ``guard_volume`` is on for every caller and off for exactly one -- see
    ``mark_owner_deleted``, which is the write that follows freeing space rather than one
    that consumes it.
    """
    if guard_volume:
        _refuse_when_volume_is_low(path)
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            dir=path.parent,
            text=True,
        )
    except OSError as exc:
        raise _unwritable_file(path, exc) from exc
    temporary = Path(temporary_name)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise _unwritable_file(path, exc) from exc
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _exclusive_lock(
    root: Path,
    *,
    operation: str = "changing stored state",
    fence_token: str | None = None,
) -> Iterator[None]:
    """One filesystem mutation's exclusive claim on one store.

    Also the single place every writer meets the owner maintenance fence. The check lives
    here rather than at each call site for the reason ``_refuse_when_handed_off`` gives
    about the CLI: a rule enforced per caller is a rule the next caller skips without
    noticing, and what this one prevents is a store moved out from under a write already
    in progress (issue #128).

    It runs *after* the lock is taken, which is what makes it a fence rather than advice.
    The fence holder takes this same lock before it moves anything, so exactly one of the
    two is ever inside it: a writer already holding it makes the fence acquisition fail,
    and a writer arriving after the fence exists finds it here.

    ``fence_token`` is the holder's own way through -- the live fence's ``fence_id``, so a
    stale or guessed token cannot open a fence somebody else is holding.
    """
    lock_path = root / ".lock"
    try:
        descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise StateStoreError("state store is locked by another operation") from exc
    except FileNotFoundError as exc:
        # The directory this lock belongs in is gone. Exactly one operation removes an
        # owner directory out from under a live writer -- deletion (issue #137) -- and a
        # writer that created the directory moments ago and finds it missing here has
        # lost that race. Reported as a refused write rather than as a bare OSError, so
        # the hosted caller meets the same conflict every other lost race produces
        # instead of an unhandled failure.
        raise StateStoreError(
            f"{operation} is refused: this owner's store no longer exists"
        ) from exc
    except OSError as exc:
        # Every other way a volume refuses the claim -- no space for the lock file, a
        # read-only mount, a directory this process cannot enter. Same bounded sentence
        # as any other write failure, for the same reason (issue #282).
        raise _unwritable_file(lock_path, exc) from exc
    try:
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(f"pid={os.getpid()}\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as exc:
            raise _unwritable_file(lock_path, exc) from exc
        _refuse_during_maintenance(root, operation, held=fence_token)
        yield
    finally:
        lock_path.unlink(missing_ok=True)


# --------------------------------------------------------------------------------------
# The owner maintenance fence: one owner's store held still while it is moved
# --------------------------------------------------------------------------------------
#
# ``.lock`` is a claim on one filesystem mutation: taken, a commit written, released. It
# cannot describe an operation that *renames the directory it lives in*, and
# ``archive_store`` said so before this existed -- it checked ``.lock`` without holding
# it, because holding it across the rename would carry it into the archive and leave a
# store ``doctor-store`` reads as permanently locked.
#
# What that left was a window (issue #128): a delivery reservation opened after the check
# was moved away with the store, and the delivery that alone could finish it could no
# longer find it. If the provider write then landed, Intervals held an effect the
# canonical PlanState could never record.
#
# The fence is the missing claim, and it lives *beside* the owner directory
# (``<name>.maintenance``), never inside it, for three reasons that all matter:
#
#   * the directory it fences is about to be renamed or replaced, so a file inside it
#     would either travel with it or be destroyed by it;
#   * ``_inspect_store`` walks the store's own contents and ``doctor-store`` revalidates
#     the entire commit history, so a transient coordination file in there would be a
#     stray file -- a doctor error, or a ``WRITER_CONTRACT_VERSION`` bump for something
#     that is not part of any history and never will be. It is neither: the fence never
#     enters the commit chain, never enters a bundle (``_bundle_relative_paths``), and a
#     checkout that has never heard of it opens the store exactly as it did before;
#   * the sibling shape is already how this module keeps per-store artefacts out of the
#     history -- ``<name>.snapshots``, ``<name>.archived-*``, ``<name>.pre-restore-*``.
#
# Why it is a fence and not advice. Two flags under one mutex:
#
#   the holder    takes ``.lock``, refuses if a delivery reservation is open, drops
#                 ``.lock``, and only then moves anything;
#   every writer  reads the fence while it holds ``.lock`` (see ``_exclusive_lock``).
#
# ``.lock`` is an ``O_EXCL`` create, so only one of the two is inside it at a time and
# neither can be halfway. The one writer that outlives ``.lock`` is a delivery: it spans
# network time under ``delivery-attempt.json`` rather than under the lock, which is
# exactly the reservation this refuses to be granted over.
#
# Owner-scoped and operation-agnostic on purpose. Archive, import and owner deletion are
# the callers today, and nothing here knows or cares which operation is holding it.
#
# One of them keeps its claim. A deletion seals the fence as a *tombstone*
# (``mark_owner_deleted``) once the store is gone, and that file is never released --
# see that function for why a released fence would move issue #137 a few milliseconds
# later rather than fix it. A tombstone is an ordinary fence in every other respect, so
# a checkout that has never heard of one refuses writes against it exactly as it refuses
# them during a cutover: the safe reading, and the reason ``tombstone`` is an additive
# field rather than a schema version.

MAINTENANCE_FENCE_SUFFIX = ".maintenance"
MAINTENANCE_FENCE_SCHEMA_VERSION = "1.0"

# What a refusal calls this file instead of naming it. The name on disk is the owner
# directory's name plus the suffix above, which makes the fence the one store file whose
# *filename* carries an owner id -- see ``_reported_name``, which is where that
# substitution happens and why.
MAINTENANCE_FENCE_REPORTED_NAME = "the maintenance fence"


def maintenance_fence_path(state_dir: Path | str) -> Path:
    """Where one owner's maintenance fence lives: beside the store, never inside it."""
    root = Path(state_dir)
    return root.parent / f"{root.name}{MAINTENANCE_FENCE_SUFFIX}"


def read_maintenance_fence(state_dir: Path | str) -> dict[str, Any] | None:
    """The maintenance operation holding this owner's store still, or ``None``.

    A fence this code cannot read raises rather than reading as absent -- the same rule
    the handoff marker and the delivery reservation follow, and for the same reason:
    "absent" is the one answer that would let a write through the gate that exists to
    stop it.
    """
    path = maintenance_fence_path(state_dir)
    if not path.exists():
        return None
    value = _read_object(path)
    if value.get("schema_version") != MAINTENANCE_FENCE_SCHEMA_VERSION:
        raise StateStoreError(
            f"{_reported_name(path)} schema_version must be "
            f"{MAINTENANCE_FENCE_SCHEMA_VERSION}"
        )
    for field in ("fence_id", "operation", "acquired_at"):
        if not isinstance(value.get(field), str) or not value[field]:
            raise StateStoreError(f"{_reported_name(path)} is missing {field}")
    return value


def _fence_holder_message(fence: dict[str, Any]) -> str:
    """The one wording for 'this owner's store is being held', wherever it surfaces.

    Two claims live in this file and they are not the same news. A maintenance fence is a
    window: something is moving the store, and writes resume when it finishes. A deletion
    tombstone is the end of the store, and saying "in progress" about one would send an
    operator away to wait for something that is never going to finish -- and would tell an
    athlete their data is busy when it is gone.
    """
    if fence.get("tombstone") is True:
        return (
            "this owner's data was deleted "
            f"({fence['operation']}, completed at {fence.get('deleted_at')}). The owner id "
            "is never reused, so nothing may be written to this store again."
        )
    return (
        "a maintenance operation is in progress for this owner's store "
        f"({fence['operation']}, held since {fence['acquired_at']} by pid "
        f"{fence.get('held_by_pid')}). It moves or removes the whole store, so nothing "
        "may be written to it until that finishes."
    )


def _refuse_during_maintenance(
    root: Path, operation: str, *, held: str | None = None
) -> None:
    fence = read_maintenance_fence(root)
    if fence is None:
        return
    if held is not None and fence.get("fence_id") == held:
        return
    raise StateStoreError(f"{operation} is refused: {_fence_holder_message(fence)}", details=fence)


def refuse_deletion_during_maintenance(state_dir: Path | str, operation: str) -> None:
    """Refuse a deletion that another maintenance operation is holding this owner still for.

    The store lock is where every *write* meets the fence, and a deletion preview takes no
    lock -- it reads. So without this, an athlete confirming an erasure during a cutover
    would be shown a preview that quietly queues behind an operation they cannot see, and
    the confirmation would then fail against a store the preview promised to remove.

    A tombstone is deliberately not refused. It is this deletion's own record of a
    previous attempt that did not finish, and refusing it would make the retry -- which
    goes through the preview to rebind its confirmation -- refuse itself, stranding an
    account half-erased with no way to ask again.
    """
    fence = read_maintenance_fence(_owner_path(state_dir))
    if fence is None or fence.get("tombstone") is True:
        return
    raise StateStoreError(f"{operation} is refused: {_fence_holder_message(fence)}", details=fence)


def _owner_path(state_dir: Path | str) -> Path:
    """One owner directory, parent resolved and its own name kept verbatim.

    The split ``adopt_store``, ``import_bundle``, ``archive_store`` and
    ``delete_owner_store`` already make: resolving the final component would follow a
    symlinked owner directory and answer about the store it points at rather than the
    entry itself.
    """
    raw = Path(state_dir).expanduser()
    if raw.parent == raw:
        raise StateStoreError("state directory must name a directory inside a state root")
    return _state_root(raw.parent) / raw.name


def _fence_file_is_tombstone(fence_path: Path) -> bool:
    """Whether the fence on disk is a deletion tombstone, read defensively.

    Read from the file rather than from the record the holder is carrying, because the
    retention decision has to follow what the next process will actually find there.
    Anything unreadable is not a tombstone: the same conservative answer the release path
    has always given, so a failed cutover still leaves no fence behind.
    """
    try:
        value = json.loads(fence_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(value, dict) and value.get("tombstone") is True


def mark_owner_deleted(state_dir: Path | str, fence: dict[str, Any]) -> dict[str, Any]:
    """Seal the fence this deletion is holding as a permanent deletion tombstone.

    Called at the point of no return -- the owner's store directory is gone -- and never
    before it. A fence that is released after a *failed* acquisition or a transient lock
    conflict must leave the owner exactly as writable as it was, and a tombstone written
    there would fence a live athlete's store forever.

    Why the file then stays behind, which is the one place in this module where a
    coordination file outlives the operation that took it (issue #137):

      * An evidence writer that authenticated before the deletion began, and reaches the
        store lock after it ended, meets no credential check -- it resolved its owner
        already. Release the fence with the receipt and that writer recreates the owner
        directory and writes into it, and no credential can ever reach that directory
        again to delete it. That is the same orphan the one-time sweep left, moved a few
        milliseconds later.
      * Nothing legitimate is blocked by keeping it. Owner ids are never reused: a
        deleted athlete who reconnects gets a fresh provider identity row and a fresh
        owner id (``tests/test_owner_lifecycle.py::test_repeating_it_is_safe``), so a
        permanent fence on a deleted id blocks exactly the writers that must be blocked
        and nobody else.
      * It is the deletion's own record of itself, and that is what makes the retry work.
        A second attempt re-enters this tombstone rather than refusing itself, so a
        failure between the store and the identity rows is still finished by asking again.

    The holder's own record is updated too, but the file is what decides: ``fence`` is a
    convenience for the caller, never the source of truth about what is on disk.
    """
    root = _owner_path(state_dir)
    held = read_maintenance_fence(root)
    if held is None or held.get("fence_id") != fence.get("fence_id"):
        raise StateStoreError(
            "only the operation holding this owner's maintenance fence may seal it as "
            "deleted",
            details=held,
        )
    record = {**held, "tombstone": True, "deleted_at": _utc_stamp()}
    # The one write the volume low-water guard does not apply to. This runs after the
    # store has been removed, at the point of no return, and it replaces a fence file
    # already on disk with one of the same shape -- so it consumes nothing. Refusing it
    # because *other* owners filled the volume would leave this account erased from disk
    # and not recorded as erased, which is the one state the fence exists to prevent.
    _atomic_json(maintenance_fence_path(root), record, guard_volume=False)
    fence.update(record)
    return record


@contextmanager
def owner_maintenance_fence(
    state_dir: Path | str,
    *,
    operation: str,
    reason: str | None = None,
    tombstone: bool = False,
) -> Iterator[dict[str, Any]]:
    """Hold one owner's store still, so it can be moved rather than written.

    Acquisition is three things, in this order, and all three have to hold:

      1. an ``O_EXCL`` create of the fence file, so two maintenance operations on one
         owner cannot both believe they have it;
      2. one pass through the store's own ``.lock``, which fails if a writer is inside it
         -- the cutover loses, before it has moved anything;
      3. a refusal while a delivery reservation is open. That is the writer ``.lock``
         cannot see: a delivery holds ``delivery-attempt.json`` across network time, and
         moving the store away from the reservation is the one thing that makes the
         provider write unfinishable (issue #128). Never resolved by relocating it --
         finish or clear the delivery where it already is.

    Steps 2 and 3 are skipped only when the directory does not exist yet, which is the
    import destination case: there is no store to lock and no reservation to strand, and
    the fence file itself is what stops one appearing (``init_store`` and ``adopt_store``
    take this same fence before they create anything).

    Released on the way out, whatever happened inside -- a failed cutover leaves no fence
    behind, and both the store and any bundle exactly as they were. The one exception is
    a fence that has been sealed as a deletion tombstone while it was held
    (``mark_owner_deleted``): that one is kept, because what it fences is not coming back.

    ``tombstone=True`` says the caller is a deletion, and buys exactly one thing at
    acquisition: an existing tombstone is *re-entered* rather than refused, so a deletion
    that failed between the store and the identity rows can be finished by asking again
    (issue #137). Any other fence still refuses it -- a deletion must not queue invisibly
    behind somebody else's cutover -- and every non-deletion caller still meets a
    tombstone as the refusal it is.

    The fence is deliberately generic: it names an owner's store and an operation, not a
    cutover.

    A symlinked owner directory is refused rather than fenced. Writers resolve through the
    link and would meet the fence belonging to the store it points at, so fencing the link
    would fence nothing; ``archive_store`` and ``import_bundle`` already refuse one for
    the same reason.
    """
    root = _owner_path(state_dir)
    if root.is_symlink():
        raise StateStoreError(
            "this path is a link to another store; fence the store it points at instead"
        )
    fence_path = maintenance_fence_path(root)
    fence_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    record = {
        "schema_version": MAINTENANCE_FENCE_SCHEMA_VERSION,
        "fence_id": "owner-maintenance-" + uuid.uuid4().hex[:24],
        "operation": operation,
        "reason": reason or operation,
        "state_dir": str(root),
        "held_by_pid": os.getpid(),
        "acquired_at": _utc_stamp(),
    }
    descriptor: int | None = None
    try:
        descriptor = os.open(fence_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        held = read_maintenance_fence(root)
        if tombstone and held is not None and held.get("tombstone") is True:
            # This owner's own deletion, arriving a second time. Re-entered under the
            # tombstone the first attempt left, which is what makes the retry the repair
            # rather than a refusal; the held record, so the store lock recognises the
            # token it already carries.
            record = held
        else:
            raise StateStoreError(
                f"{operation} is refused: "
                + (
                    _fence_holder_message(held)
                    if held is not None
                    else "another maintenance operation is already in progress for this "
                    "owner's store."
                ),
                details=held,
            ) from exc
    try:
        if descriptor is not None:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
                )
                handle.flush()
                os.fsync(handle.fileno())
        if root.is_dir():
            with _exclusive_lock(root, operation=operation, fence_token=record["fence_id"]):
                _refuse_while_delivery_in_flight(root, operation)
        yield record
    finally:
        # A tombstone is read back off the disk rather than trusted from the record: what
        # the next writer will meet is the file, and that is what decides whether this
        # claim was a window or the end of the store.
        if not _fence_file_is_tombstone(fence_path):
            fence_path.unlink(missing_ok=True)


# What never travels with a copy of a store: the process lock, and the reservation for a
# delivery that is in flight *here*. Both describe this machine's current operation, not
# the athlete's history, and a snapshot or an adopted copy carrying one would fence writes
# on a store where nothing is actually being delivered.
#
# This exclusion is only honest because the operations that make copies now refuse to run
# at all while a reservation exists (archived issue #122): dropping a reservation from a copy taken
# *during* a provider write would advertise a recovery point that omits the one record of
# that write. See `_refuse_while_delivery_in_flight`.
_COPY_IGNORE = shutil.ignore_patterns(".lock", DELIVERY_ATTEMPT_FILE)


def _attempt_path(root: Path) -> Path:
    return root / DELIVERY_ATTEMPT_FILE


_ATTEMPT_FIELDS = {
    "schema_version",
    "attempt_id",
    "kind",
    "plan_id",
    "plan_version",
    "proposal_hash",
    "session_ids",
    "writer_contract_version",
    "opened_at",
    "recorded_plan_version",
    "operations",
}
_OPERATION_FIELDS = {
    "session_id",
    "operation",
    "state",
    "owned_external_id",
    "external_id",
    "scheduled_date",
    "detail",
    "result",
    "updated_at",
}


def _unreadable_attempt(reason: str) -> StateStoreError:
    """Fail closed on a reservation this code cannot read, and say how to clear it.

    Previously this file could disappear through a swallowed parse error, which is the
    worst possible reading of it: the one thing a reservation means is that Intervals may
    hold an effect this store has not recorded, and a file that cannot be parsed cannot
    rule that out. So it fences the store instead, and only a human who has read the
    calendar removes it (archived issue #122).
    """
    return StateStoreError(
        f"{DELIVERY_ATTEMPT_FILE} is not a delivery reservation this code can read: "
        f"{reason}. A reservation means Intervals may hold a workout this store never "
        "recorded, so the store stays fenced until it is gone: read the Intervals "
        "calendar for the current week, then run clear-delivery-attempt --confirm to "
        "remove it and re-run doctor-store.",
        details={"kind": "unreadable_delivery_attempt", "reason": reason},
    )


def _validated_attempt(value: dict[str, Any]) -> dict[str, Any]:
    version = value.get("schema_version")
    if version != DELIVERY_ATTEMPT_SCHEMA_VERSION:
        raise _unreadable_attempt(
            f"it declares schema_version {version!r}, and this code writes "
            f"{DELIVERY_ATTEMPT_SCHEMA_VERSION}"
        )
    if set(value) != _ATTEMPT_FIELDS:
        raise _unreadable_attempt(
            f"its fields do not match the contract; missing="
            f"{sorted(_ATTEMPT_FIELDS - set(value))}; extra={sorted(set(value) - _ATTEMPT_FIELDS)}"
        )
    if value.get("kind") not in DELIVERY_ATTEMPT_KINDS:
        raise _unreadable_attempt(f"kind {value.get('kind')!r} is not a delivery kind")
    for field in ("attempt_id", "plan_id", "proposal_hash", "opened_at"):
        if not isinstance(value.get(field), str) or not value[field].strip():
            raise _unreadable_attempt(f"{field} must be a non-empty string")
    for field in ("plan_version", "writer_contract_version"):
        number = value.get(field)
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise _unreadable_attempt(f"{field} must be a positive integer")
    if value["writer_contract_version"] > WRITER_CONTRACT_VERSION:
        raise _unreadable_attempt(
            f"it was opened by writer-contract version {value['writer_contract_version']}, "
            f"newer than this code's {WRITER_CONTRACT_VERSION}"
        )
    recorded_version = value.get("recorded_plan_version")
    if recorded_version is not None and (
        isinstance(recorded_version, bool)
        or not isinstance(recorded_version, int)
        or recorded_version < 1
    ):
        raise _unreadable_attempt("recorded_plan_version must be null or a positive integer")
    operations = value.get("operations")
    if not isinstance(operations, list) or not operations:
        raise _unreadable_attempt("operations must be a non-empty array")
    for index, operation in enumerate(operations):
        if not isinstance(operation, dict) or set(operation) != _OPERATION_FIELDS:
            observed = set(operation) if isinstance(operation, dict) else set()
            raise _unreadable_attempt(
                f"operations[{index}] fields do not match the contract; missing="
                f"{sorted(_OPERATION_FIELDS - observed)}; extra={sorted(observed - _OPERATION_FIELDS)}"
            )
        if operation["state"] not in DELIVERY_OPERATION_STATES:
            raise _unreadable_attempt(
                f"operations[{index}] state {operation['state']!r} is not a known state"
            )
        if operation["operation"] not in DELIVERY_OPERATION_KINDS:
            raise _unreadable_attempt(
                f"operations[{index}] operation {operation['operation']!r} is not a known operation"
            )
        for field in ("session_id", "owned_external_id", "scheduled_date"):
            if not isinstance(operation.get(field), str) or not operation[field].strip():
                raise _unreadable_attempt(f"operations[{index}] {field} must be a non-empty string")
    session_ids = value.get("session_ids")
    if session_ids != sorted({operation["session_id"] for operation in operations}):
        raise _unreadable_attempt("session_ids does not match the journalled operations")
    return value


def _read_delivery_attempt(root: Path) -> dict[str, Any] | None:
    path = _attempt_path(root)
    if not path.exists():
        return None
    try:
        value = _read_object(path)
    except StateStoreError as exc:
        raise _unreadable_attempt(str(exc)) from exc
    return _validated_attempt(value)


def unresolved_delivery_operations(attempt: dict[str, Any]) -> list[dict[str, Any]]:
    """The operations of this attempt that Intervals may hold and this store has not recorded.

    `verified` counts: an exact read-back that no PlanState commit has recorded is still a
    calendar the plan does not describe. Only `not_started` (nothing was said to the
    provider) and `recorded` (the plan says it too) are settled.
    """
    return [
        operation
        for operation in attempt.get("operations") or []
        if operation.get("state") in _UNRESOLVED_OPERATION_STATES
    ]


def _operation_summary(operations: list[dict[str, Any]]) -> str:
    return ", ".join(
        f"{operation['session_id']} ({operation['operation']} {operation['state']}"
        + (f", Intervals event {operation['external_id']}" if operation.get("external_id") else "")
        + ")"
        for operation in operations
    )


def _delivery_attempt_conflict_message(attempt: dict[str, Any]) -> str:
    """The one wording for 'a provider write is in flight', used everywhere it can surface.

    A delivery holds this reservation from before its first Intervals write until the
    verified result is recorded. While it is open the plan may be read but not changed:
    a revision committed mid-flight would put content on the athlete's calendar that no
    version of PlanState ever described (archived issue #110).
    """
    sessions = ", ".join(attempt.get("session_ids") or []) or "unknown sessions"
    unresolved = unresolved_delivery_operations(attempt)
    outstanding = (
        f" Intervals may already hold {_operation_summary(unresolved)}."
        if unresolved
        else ""
    )
    return (
        f"a delivery to Intervals is in flight ({attempt.get('attempt_id')}, opened "
        f"{attempt.get('opened_at')}, sessions {sessions}); finish that delivery, or read "
        "the Intervals calendar and run clear-delivery-attempt, before changing state."
        + outstanding
    )


def _refuse_while_delivery_in_flight(root: Path, operation: str) -> None:
    """Refuse a maintenance operation that would fork, replace or advertise this store.

    Snapshot, restore and copy-adoption each produce a store that deliberately carries no
    reservation (`_COPY_IGNORE`). That is right for a store where nothing is in flight and
    wrong for one where something is: the copy would present itself as a recovery point
    while omitting the only record of a provider write still in the air, and the restore
    would install an unfenced store on top of a delivery whose network calls are still
    running (archived issue #122).

    Link adoption is deliberately not on this list: it does not copy anything, so the
    adopted path keeps referring to the same reservation file (see `adopt_store`).
    """
    attempt = _read_delivery_attempt(root)
    if attempt is None:
        return
    sessions = ", ".join(attempt.get("session_ids") or []) or "unknown sessions"
    unresolved = unresolved_delivery_operations(attempt)
    outstanding = (
        f" Intervals may already hold {_operation_summary(unresolved)}."
        if unresolved
        else " Nothing has reached Intervals yet."
    )
    raise StateStoreError(
        f"{operation} is refused while a delivery to Intervals is in flight "
        f"({attempt['attempt_id']}, opened {attempt['opened_at']}, sessions {sessions})."
        + outstanding
        + " Finish or retry that delivery, or read the Intervals calendar and run "
        "clear-delivery-attempt, first.",
        details=attempt,
    )


def _utc_stamp() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


# --------------------------------------------------------------------------------------
# The handoff seal: a store whose history now lives on the hosted gateway
# --------------------------------------------------------------------------------------


def _handoff_path(root: Path) -> Path:
    return Path(root) / HOSTED_HANDOFF_FILE


def read_handoff(state_dir: Path | str) -> dict[str, Any] | None:
    """This store's handoff marker, or ``None`` when it is still a writable store.

    A marker that cannot be read as one raises rather than reading as absent, exactly as
    an unparseable delivery reservation does: the two files answer the same kind of
    question -- "is this store allowed to be written to right now" -- and guessing "no
    marker" from a corrupt one would unfence the very store the marker exists to fence.
    """
    path = _handoff_path(Path(state_dir))
    if not path.exists():
        return None
    value = _read_object(path)
    if value.get("schema_version") != HOSTED_HANDOFF_SCHEMA_VERSION:
        raise StateStoreError(
            f"{HOSTED_HANDOFF_FILE} schema_version must be {HOSTED_HANDOFF_SCHEMA_VERSION}"
        )
    for field in ("sealed_at", "hosted_entry"):
        if not isinstance(value.get(field), str) or not value[field]:
            raise StateStoreError(f"{HOSTED_HANDOFF_FILE} is missing {field}")
    return value


def _refuse_when_handed_off(root: Path, operation: str) -> None:
    """Refuse any write to a store whose history has been handed to the hosted gateway.

    The check lives here rather than in the CLI on purpose. A rule that only the command
    layer enforces is a rule the next entry -- a script, a scheduled job, a future
    command -- gets to skip without noticing, and the failure it produces is a second
    current plan for one athlete, which is exactly what the migration was for.
    """
    handoff = read_handoff(root)
    if handoff is None:
        return
    raise StateStoreError(
        f"{operation} is refused: this store was handed off to the hosted coach at "
        f"{handoff['hosted_entry']} on {handoff['sealed_at']}, and the plan there is the "
        "current one. Read it through the hosted entry. To make this local store writable "
        "again -- knowing it will be a second plan for the same athlete -- run "
        "seal-local-store --release --confirm.",
        details=handoff,
    )


def seal_store(
    state_dir: Path | str,
    *,
    hosted_entry: str,
    reason: str = "migrated to the hosted owner store",
    release: bool = False,
    confirm: bool = False,
) -> dict[str, Any]:
    """Mark this store read-only because the hosted gateway now holds its plan, or undo that.

    Sealing is the second half of a migration and is deliberately separate from the first:
    exporting a bundle proves the history can be carried, importing it proves the
    destination opens, and only then is there any reason to stop writing here. A store
    sealed before the import landed would have fenced the only working copy.

    ``release=True`` is the operator's way back. It is not a repair -- the hosted store
    keeps whatever it has -- so it says plainly that continuing to write here forks the
    athlete's plan in two, and the caller has to confirm anyway.
    """
    root = _state_root(state_dir)
    if not root.is_dir():
        raise StateStoreError("state directory does not exist")
    existing = read_handoff(root)
    if release:
        if existing is None:
            raise StateStoreError("this store is not sealed; there is nothing to release")
        result = {
            "status": "released" if confirm else "preview",
            "state_dir": str(root),
            "sealed_at": existing["sealed_at"],
            "hosted_entry": existing["hosted_entry"],
            "warning": (
                "releasing the seal makes this a second writable plan for one athlete; "
                "the hosted store keeps whatever it already holds and neither side will "
                "learn about the other"
            ),
        }
        if confirm:
            _handoff_path(root).unlink(missing_ok=True)
        return result

    if existing is not None:
        # Idempotent rather than an error: re-running the last step of a migration that
        # was interrupted after the write should say what is already true.
        return {
            "status": "already_sealed",
            "state_dir": str(root),
            **{key: existing[key] for key in ("sealed_at", "hosted_entry")},
        }
    if not isinstance(hosted_entry, str) or not hosted_entry.strip():
        raise StateStoreError("sealing requires the hosted entry this store was handed to")
    with _exclusive_lock(root, operation="seal-local-store"):
        # A store with a delivery still in the air has an unreconciled external effect
        # that only this side can finish (see `_refuse_while_delivery_in_flight`). Sealing
        # it would fence the retry.
        _refuse_while_delivery_in_flight(root, "seal-local-store")
        doctor, _, _ = _inspect_store(root, ignore_lock=True)
        if doctor["status"] != "passed":
            raise StateStoreError(_doctor_failure_message(doctor), details=doctor)
        marker = {
            "schema_version": HOSTED_HANDOFF_SCHEMA_VERSION,
            "sealed_at": _utc_stamp(),
            "hosted_entry": hosted_entry.strip(),
            "reason": reason,
            "plan_id": doctor["plan_id"],
            "current_version": doctor["current_version"],
            "event_count": doctor["event_count"],
        }
        if not confirm:
            return {"status": "preview", "state_dir": str(root), **marker}
        _atomic_json(_handoff_path(root), marker)
    return {"status": "sealed", "state_dir": str(root), **marker}


def open_delivery_attempt(
    state_dir: Path | str,
    *,
    kind: str,
    plan_id: str,
    plan_version: int,
    proposal_hash: str,
    operations: list[dict[str, Any]],
) -> dict[str, Any]:
    """Reserve this store for one provider-writing delivery, before its first write.

    This is the only point where the full store check runs *ahead* of an Intervals
    mutation: a torn store, or one written under a newer writer contract, refuses here
    and no provider write happens at all. It deliberately does not hold the store lock
    across the network calls that follow -- unrelated reads keep working; only state
    changes are fenced, by the reservation file this leaves behind.

    Every operation the set may perform is journalled up front as `not_started`, with the
    product-owned marker it will act under. The alternative -- appending a row when a
    write begins -- cannot survive the failure it exists for: a process that dies inside
    the mutating call never appends anything.

    Re-opening the same proposal against the same current plan resumes the existing
    attempt rather than refusing it, so a retry after a crash is the same operation.
    """
    if kind not in DELIVERY_ATTEMPT_KINDS:
        raise StateStoreError(f"delivery attempt kind must be one of {list(DELIVERY_ATTEMPT_KINDS)}")
    root = _state_root(state_dir)
    if not root.is_dir():
        raise StateStoreError("state directory does not exist; run init-store first")
    journalled = _new_operations(operations)
    ordered = sorted({operation["session_id"] for operation in journalled})
    with _exclusive_lock(root, operation="publishing a delivery"):
        # The earliest point a delivery can be stopped: before the reservation, and so
        # before any provider write. A store that has been handed off must not put a
        # workout on the athlete's calendar that the canonical plan has never seen.
        _refuse_when_handed_off(root, "publishing a delivery")
        existing = _read_delivery_attempt(root)
        if existing is not None:
            if (
                existing["proposal_hash"] == proposal_hash
                and existing["plan_id"] == plan_id
                and existing["plan_version"] == plan_version
                and existing["kind"] == kind
                and existing["session_ids"] == ordered
            ):
                return existing
            raise StateStoreError(
                _delivery_attempt_conflict_message(existing), details=existing
            )
        doctor, before, _ = _inspect_store(root, ignore_lock=True)
        if doctor["status"] != "passed" or before is None:
            raise StateStoreError(_doctor_failure_message(doctor), details=doctor)
        if before.get("plan_id") != plan_id or before.get("version") != plan_version:
            # Marked, because this is the delivery boundary refusing a stale binding --
            # not the store failing. The caller re-raises it as a delivery block so the
            # athlete gets "re-preview this" rather than "your state is in conflict".
            detail = (
                "current plan_id changed after publish-set preview"
                if before.get("plan_id") != plan_id
                else "current PlanState version changed after publish-set preview"
            )
            raise StateStoreError(
                f"{detail}; the current plan is {before.get('plan_id')} version "
                f"{before.get('version')}",
                details={
                    "kind": "stale_plan_binding",
                    "plan_id": before.get("plan_id"),
                    "current_version": before.get("version"),
                },
            )
        attempt = {
            "schema_version": DELIVERY_ATTEMPT_SCHEMA_VERSION,
            "attempt_id": "delivery-attempt-"
            + canonical_hash(
                {
                    "plan_id": plan_id,
                    "plan_version": plan_version,
                    "proposal_hash": proposal_hash,
                    "session_ids": ordered,
                }
            )[:24],
            "kind": kind,
            "plan_id": plan_id,
            "plan_version": plan_version,
            "proposal_hash": proposal_hash,
            "session_ids": ordered,
            "writer_contract_version": WRITER_CONTRACT_VERSION,
            "opened_at": _utc_stamp(),
            "recorded_plan_version": None,
            "operations": journalled,
        }
        _atomic_json(_attempt_path(root), _validated_attempt(attempt))
    return attempt


def _new_operations(operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not isinstance(operations, list) or not operations:
        raise StateStoreError("delivery attempt must name at least one operation")
    journalled: list[dict[str, Any]] = []
    stamp = _utc_stamp()
    for operation in operations:
        if not isinstance(operation, dict):
            raise StateStoreError("delivery attempt operation must be an object")
        journalled.append(
            {
                "session_id": str(operation.get("session_id")),
                "operation": operation.get("operation"),
                "state": "not_started",
                "owned_external_id": str(operation.get("owned_external_id")),
                "external_id": (
                    str(operation["external_id"])
                    if operation.get("external_id") is not None
                    else None
                ),
                "scheduled_date": str(operation.get("scheduled_date")),
                "detail": None,
                "result": None,
                "updated_at": stamp,
            }
        )
    if len({operation["session_id"] for operation in journalled}) != len(journalled):
        raise StateStoreError("delivery attempt names the same session more than once")
    return sorted(journalled, key=lambda operation: operation["session_id"])


def record_delivery_attempt_operation(
    state_dir: Path | str,
    *,
    attempt_id: str,
    session_id: str,
    state: str,
    external_id: str | None = None,
    detail: str | None = None,
    result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Move one operation of an open attempt to its next state, durably.

    Called on both sides of every mutating provider call, so an interruption anywhere --
    inside the request, between the response and the read-back, between the read-back and
    the PlanState commit -- leaves the store saying which session, which operation, which
    product-owned marker, and which provider event id are outstanding.

    ``external_id`` is never unlearned: a state that arrives without one keeps whatever the
    journal already knows, because the id of an event that may exist is the single most
    expensive thing to lose. The one exception is a return to ``not_started``, which is the
    provider itself saying the effect is not there.
    """
    if state not in DELIVERY_OPERATION_STATES:
        raise StateStoreError(f"delivery operation state must be one of {list(DELIVERY_OPERATION_STATES)}")
    root = _state_root(state_dir)
    with _exclusive_lock(root, operation="recording a delivery operation"):
        attempt = _read_delivery_attempt(root)
        if attempt is None or attempt["attempt_id"] != attempt_id:
            raise StateStoreError("no such delivery attempt is open")
        operation = next(
            (item for item in attempt["operations"] if item["session_id"] == session_id),
            None,
        )
        if operation is None:
            raise StateStoreError(f"delivery attempt does not cover session {session_id}")
        operation["state"] = state
        if state == "not_started":
            operation["external_id"] = None
            operation["result"] = None
        elif external_id is not None:
            operation["external_id"] = str(external_id)
        operation["detail"] = detail
        if result is not None:
            operation["result"] = copy.deepcopy(result)
        operation["updated_at"] = _utc_stamp()
        _atomic_json(_attempt_path(root), _validated_attempt(attempt))
    return attempt


def mark_delivery_attempt_recorded(
    state_dir: Path | str,
    *,
    attempt_id: str,
    session_ids: list[str],
    plan_version: int,
) -> dict[str, Any]:
    """Mark the operations a PlanState commit has just recorded, and the version it wrote.

    The commit and this mark are two writes, so a process can die between them. That is
    survivable and does not need a transaction: the retry re-reads the plan and promotes
    any operation the plan already records (see ``delivery``'s reconciliation). What the
    mark buys is that the common path does not have to.
    """
    root = _state_root(state_dir)
    with _exclusive_lock(root, operation="recording a delivery"):
        attempt = _read_delivery_attempt(root)
        if attempt is None or attempt["attempt_id"] != attempt_id:
            raise StateStoreError("no such delivery attempt is open")
        wanted = set(session_ids)
        stamp = _utc_stamp()
        for operation in attempt["operations"]:
            if operation["session_id"] in wanted:
                operation["state"] = "recorded"
                operation["updated_at"] = stamp
        attempt["recorded_plan_version"] = plan_version
        _atomic_json(_attempt_path(root), _validated_attempt(attempt))
    return attempt


def close_delivery_attempt(
    state_dir: Path | str,
    *,
    attempt_id: str | None = None,
    abandon_unresolved: bool = False,
) -> dict[str, Any]:
    """Release the reservation. Without an attempt_id this is the operator's recovery path.

    With an ``attempt_id`` this is a delivery closing its own reservation, and it refuses
    while any operation is unresolved: closing there is exactly the loss archived issue #121 is
    about. Without one it is the human saying they have read the Intervals calendar and
    taken responsibility for whatever the journal still names, so it clears anything --
    including a file this code cannot parse -- and reports what was abandoned.

    ``abandon_unresolved`` is the third caller: a person who is taking that same
    responsibility from somewhere that has no filesystem, and who therefore has to prove
    which reservation they were looking at. It requires an ``attempt_id``, and checks it
    inside the same lock that does the removal, so a reservation opened between reading
    the id and clearing it is never the one that gets cleared.
    """
    if abandon_unresolved and attempt_id is None:
        raise StateStoreError(
            "abandoning a delivery reservation's unresolved operations must name the "
            "attempt being released"
        )
    root = _state_root(state_dir)
    with _exclusive_lock(root, operation="clear-delivery-attempt"):
        unreadable: str | None = None
        try:
            attempt = _read_delivery_attempt(root)
        except StateStoreError as exc:
            if attempt_id is not None:
                # A delivery may only close the reservation it can prove is its own, and
                # a reservation this code cannot parse proves nothing about which one it
                # is. Clearing that one stays the local operator's call.
                raise
            attempt, unreadable = None, str(exc)
        if attempt is None and unreadable is None:
            return {"status": "passed", "cleared": False, "attempt": None, "abandoned": []}
        abandoned: list[dict[str, Any]] = []
        if attempt is not None:
            if attempt_id is not None and attempt["attempt_id"] != attempt_id:
                raise StateStoreError(
                    _delivery_attempt_conflict_message(attempt), details=attempt
                )
            outstanding = unresolved_delivery_operations(attempt)
            if attempt_id is not None and outstanding and not abandon_unresolved:
                raise StateStoreError(
                    "refusing to release a delivery reservation that still holds "
                    f"unreconciled Intervals effects: {_operation_summary(outstanding)}",
                    details=attempt,
                )
            abandoned = [
                {
                    "session_id": operation["session_id"],
                    "operation": operation["operation"],
                    "state": operation["state"],
                    "external_id": operation["external_id"],
                    "owned_external_id": operation["owned_external_id"],
                }
                for operation in outstanding
            ]
        _attempt_path(root).unlink(missing_ok=True)
    result = {"status": "passed", "cleared": True, "attempt": attempt, "abandoned": abandoned}
    if unreadable is not None:
        result["unreadable"] = unreadable
    return result


def pending_delivery_attempt(state_dir: Path | str) -> dict[str, Any] | None:
    """The delivery reservation this store currently holds, if any.

    Raises rather than answering ``None`` when the file exists and cannot be read: absent
    and unreadable are different facts, and only one of them means no provider write is
    outstanding (AGENTS.md 3).
    """
    root = _state_root(state_dir)
    if not root.is_dir():
        return None
    return _read_delivery_attempt(root)


def _writer_contract_conflict_message(store_version: int) -> str:
    """The one wording for 'this store outran this code', used everywhere it can surface.

    ``_inspect_store`` puts it in a doctor report's ``errors``; the write paths put it as
    the raised exception's own top-level message, not just in ``details`` -- the gateway's
    generic ``StateStoreError`` handler forwards only ``str(exc)`` to the athlete side, so
    the actionable text has to live there to ever reach the client's response.
    """
    return (
        f"store writer-contract version {store_version} is newer than this code's "
        f"writer-contract version {WRITER_CONTRACT_VERSION}; pull a checkout that supports "
        f"writer-contract version {store_version} or later before reading or writing this "
        "store."
    )


def _writer_contract_upgrade_message(store_version: int) -> str:
    """The one wording for 'this code outran the store' -- the far more common direction.

    Mirrors ``_writer_contract_conflict_message`` for the opposite side, with one
    difference in how it is used: an older store is not refused on this fact alone (see
    ``_inspect_store``), because this checkout was taught its shape and a store whose
    data still fits the current shape opens and writes normally, snapshot included. This
    wording is only ever surfaced once doctor's full pass has *also* found something
    wrong, as the leading line of that report rather than the only one -- a version
    mismatch explains itself; a page of schema errors that all trace back to it does not.
    """
    return (
        f"store writer-contract version {store_version} is older than this code's "
        f"writer-contract version {WRITER_CONTRACT_VERSION}; this code cannot open its "
        "stored history as-is, so regenerate the store under this checkout, or use a "
        f"checkout that still supports writer-contract version {store_version}, before "
        "reading or writing it further."
    )


def _doctor_failure_message(doctor: dict[str, Any]) -> str:
    """The top-level message a write path should raise for a blocked doctor report.

    Both directions of a writer-contract mismatch are common enough, and fixable enough
    by an operator reading only the exception message, that each gets its own wording;
    every other doctor failure (tampering, an incomplete pending commit, and so on) keeps
    the existing generic message, with the specifics carried in ``details`` as before. The
    older-than-code branch is only ever reached from an already-blocked report (see
    ``_inspect_store``), so the mismatch is known to actually be part of why.
    """
    version = doctor.get("writer_contract_version")
    if isinstance(version, int) and not isinstance(version, bool):
        if version > WRITER_CONTRACT_VERSION:
            return _writer_contract_conflict_message(version)
        if version < WRITER_CONTRACT_VERSION:
            return _writer_contract_upgrade_message(version)
    return "state store failed doctor"


def _commit_slug(event_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", event_id).strip("-._")
    return (slug or "decision")[:64]


def _commit_name(sequence: int, suffix: str) -> str:
    return f"{sequence:08d}-{suffix}"


def _write_commit(
    root: Path,
    *,
    sequence: int,
    plan: dict[str, Any],
    event: dict[str, Any] | None,
    context_hash: str | None,
    confirmed_delivery: dict[str, Any] | None = None,
    initialization_availability: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    suffix = "initial" if event is None else _commit_slug(str(event["event_id"]))
    name = _commit_name(sequence, suffix)
    commits = root / "commits"
    final = commits / name
    if final.exists():
        raise StateStoreError(f"append-only commit already exists: {name}")
    pending = commits / f".pending-{uuid.uuid4().hex}"
    pending.mkdir(mode=0o700)
    created_at = (
        dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        if event is None
        else str(event["created_at"])
    )
    receipt = {
        "schema_version": STORE_SCHEMA_VERSION,
        "sequence": sequence,
        "kind": "initial" if event is None else "decision",
        "plan_id": plan["plan_id"],
        "plan_version": plan["version"],
        "event_id": None if event is None else event["event_id"],
        "context_hash": context_hash,
        "plan_hash": canonical_hash(plan),
        "event_hash": None if event is None else canonical_hash(event),
        "created_at": created_at,
    }
    if confirmed_delivery is not None:
        receipt["confirmed_delivery"] = copy.deepcopy(confirmed_delivery)
    if initialization_availability is not None:
        receipt["initialization_availability"] = copy.deepcopy(initialization_availability)
    receipt["receipt_hash"] = canonical_hash(receipt)
    try:
        _write_new_json(pending / "plan.json", plan)
        if event is not None:
            _write_new_json(pending / "event.json", event)
        _write_new_json(pending / "receipt.json", receipt)
        os.replace(pending, final)
    except Exception:
        for child in pending.iterdir() if pending.exists() else ():
            child.unlink(missing_ok=True)
        if pending.exists():
            pending.rmdir()
        raise
    return name, receipt


def _manifest(
    *,
    plan_id: str,
    sequence: int,
    version: int,
    commit_name: str,
    created_at: str,
    updated_at: str,
) -> dict[str, Any]:
    return {
        "schema_version": STORE_SCHEMA_VERSION,
        "plan_id": plan_id,
        "current_sequence": sequence,
        "current_version": version,
        "current_commit": commit_name,
        "created_at": created_at,
        "updated_at": updated_at,
        "stores_coach_context": False,
        "stores_provider_state": False,
        "writer_contract_version": WRITER_CONTRACT_VERSION,
    }


def _delivery_transition_errors(
    before: dict[str, Any],
    after: dict[str, Any],
    event: dict[str, Any],
) -> list[str]:
    """Fence the deterministic delivery observation stored in PlanState.

    Delivery is not a coaching decision.  The only allowed mutation is recording the
    Intervals event that was written and then read back successfully.  Keeping this
    fence beside the append-only writer makes both new writes and historical replay
    enforce the same narrow transition.
    """

    errors: list[str] = []
    if event.get("mode") != "record_delivery" or event.get("action") != "record":
        errors.append("delivery event requires mode record_delivery and action record")
    if event.get("reason_codes") != ["delivery_verified"]:
        errors.append("delivery event requires only reason code delivery_verified")
    if before.get("plan_id") != after.get("plan_id") or event.get("plan_id") != before.get("plan_id"):
        errors.append("delivery event must preserve and bind plan_id")
    if event.get("plan_version_before") != before.get("version"):
        errors.append("delivery event before version mismatch")
    if event.get("plan_version_after") != after.get("version"):
        errors.append("delivery event after version mismatch")
    if after.get("version") != before.get("version", 0) + 1:
        errors.append("delivery event must increment PlanState version exactly once")

    for field in ("schema_version", "status", "goal", "cycle", "athlete_baseline"):
        if before.get(field) != after.get(field):
            errors.append(f"delivery event must not change {field}")
    before_week = before.get("week") if isinstance(before.get("week"), dict) else {}
    after_week = after.get("week") if isinstance(after.get("week"), dict) else {}
    for field in set(before_week) | set(after_week):
        if field != "sessions" and before_week.get(field) != after_week.get(field):
            errors.append(f"delivery event must not change week.{field}")

    before_sessions = _sessions_by_id(before)
    after_sessions = _sessions_by_id(after)
    if set(before_sessions) != set(after_sessions):
        errors.append("delivery event must preserve the weekly session set")
        return errors
    changed = [
        candidate
        for candidate in before_sessions
        if before_sessions[candidate] != after_sessions[candidate]
    ]
    if not changed:
        errors.append("delivery event must change at least one session")
        return errors
    session_id = event.get("session_id")
    if len(changed) == 1 and session_id != changed[0]:
        errors.append("single-session delivery event must bind its changed session_id")
    if len(changed) > 1 and session_id is not None:
        errors.append("multi-session delivery event must use a null session_id")

    for changed_id in changed:
        before_session = before_sessions[changed_id]
        after_session = after_sessions[changed_id]
        for field in set(before_session) | set(after_session):
            if field != "execution" and before_session.get(field) != after_session.get(field):
                errors.append(f"delivery event must not change session field {field}")
        before_execution = before_session.get("execution") or {}
        after_execution = after_session.get("execution") or {}
        if before_execution.get("publish_supported") is not True:
            errors.append(f"delivery session {changed_id} must declare publish_supported=true")
        if (
            before_execution.get("delivery_state") != "not_published"
            or before_execution.get("external_id") is not None
        ):
            errors.append(
                f"delivery transition for {changed_id} must start at not_published with no external_id"
            )
        external_id = after_execution.get("external_id")
        if (
            after_execution.get("delivery_state") != "intervals_accepted"
            or not isinstance(external_id, str)
            or not external_id
        ):
            errors.append(
                f"delivery transition for {changed_id} must end at intervals_accepted with an external_id"
            )
        expected_execution = {
            **before_execution,
            "delivery_state": "intervals_accepted",
            "external_id": external_id,
        }
        if before_execution.get("superseded_external_id") == external_id:
            # The replacement was written to the very event that had been superseded, so
            # the calendar no longer holds an instruction the plan disagrees with. A
            # superseded id that is *not* this event survives: that orphan is still there.
            expected_execution.pop("superseded_external_id", None)
        if after_execution != expected_execution:
            errors.append(
                f"delivery event may only set delivery_state and external_id for {changed_id}"
            )
    return errors


def init_store(
    state_dir: Path | str, plan: dict[str, Any], *,
    proposal_claims: dict[str, Any] | None = None,
    confirmed_delivery: dict[str, Any] | None = None,
    initialization_availability: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _validate_confirmed_delivery(proposal_claims, confirmed_delivery, plan)
    _validate_initialization_availability(initialization_availability)
    root = _state_root(state_dir)
    validation = validate_plan_state(plan)
    if validation["status"] != "passed":
        raise StateStoreError("initial PlanState is invalid", details=validation)
    if plan.get("version") != 1:
        raise StateStoreError("initial PlanState version must be 1")
    # An athlete may state which days they train before deciding what to train on them
    # (issue #28), so the one file that can legitimately predate a plan does not count as
    # "already in use". Everything else still refuses: a commit chain, a manifest, or any
    # stray file means initializing here would discard or silently adopt state this code
    # did not write.
    # Under the owner maintenance fence, not merely checked against it: this is the
    # operation that *creates* an owner directory, and an import is the operation that
    # installs one over a path it checked was free. Both take this fence, so the two can
    # never interleave -- and a store initialized while a cutover holds it fails here,
    # before a directory exists, rather than half-made under a rename that then refuses
    # (issue #128).
    with owner_maintenance_fence(root, operation="init-store") as fence:
        if root.is_dir():
            # Before the generic refusal below, because "already exists and is not empty"
            # is the wrong thing to tell somebody whose plan is on the hosted side: what
            # they need to know is where it went, not that this directory is occupied.
            _refuse_when_handed_off(root, "init-store")
        if root.exists() and (
            not root.is_dir()
            or any(path.name != ATHLETE_EVIDENCE_FILE for path in root.iterdir())
        ):
            raise StateStoreError("state directory already exists and is not empty")
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)
        (root / "commits").mkdir(mode=0o700)
        with _exclusive_lock(
            root, operation="init-store", fence_token=fence["fence_id"]
        ):
            commit_name, receipt = _write_commit(
                root,
                sequence=1,
                plan=plan,
                event=None,
                context_hash=None,
                confirmed_delivery=confirmed_delivery,
                initialization_availability=initialization_availability,
            )
            manifest = _manifest(
                plan_id=plan["plan_id"],
                sequence=1,
                version=1,
                commit_name=commit_name,
                created_at=receipt["created_at"],
                updated_at=receipt["created_at"],
            )
            _atomic_json(root / "store.json", manifest)
    return {
        "status": "initialized",
        "policy": "private_repo_external_current_state",
        "plan_id": plan["plan_id"],
        "current_version": 1,
        "event_count": 0,
        "warnings": validation["warnings"],
    }


ADOPTION_MODES = ("link", "copy")


def adopt_store(
    source: Path | str,
    destination: Path | str,
    *,
    mode: str = "link",
    confirm: bool = False,
) -> dict[str, Any]:
    """Give an existing valid store a second home, without rewriting either one.

    ``init_store`` answers "there is no plan yet, here is the first one". This answers a
    different question: a store already exists somewhere, and some other path -- a
    gateway owner directory -- must now open *that* store. Re-initialising from its
    current plan would silently drop every earlier version, so nothing here writes a
    commit at all: ``link`` points the destination at the source, ``copy`` duplicates the
    whole append-only chain and then reopens it to prove the duplicate is sound.

    The difference matters and is the caller's to make: a link keeps one plan that both
    paths read and write, a copy creates a second plan that starts identical and diverges
    from the next decision onward.

    ``confirm=False`` runs every check and writes nothing, so the same code path decides
    what a preview promises and what the write does. A destination that already holds
    anything is refused in both, always: adopting is not merging.
    """
    if mode not in ADOPTION_MODES:
        raise StateStoreError(f"adoption mode must be one of {list(ADOPTION_MODES)}")

    source_root = _state_root(source)
    # The final path component is kept verbatim: resolving it would follow an existing
    # symlink and hide the very collision this refuses to write over.
    destination_path = Path(destination).expanduser()
    if destination_path.parent == destination_path:
        raise StateStoreError("destination must name a directory inside a state root")
    destination_root = _state_root(destination_path.parent) / destination_path.name
    if source_root == destination_root:
        raise StateStoreError("source and destination are the same store")

    report = doctor_store(source_root)
    if report["status"] != "passed":
        raise StateStoreError("source is not a valid PlanState store", details=report)
    # A handed-off store is an archive, and adoption hands its contents to a path that
    # will be written through. Whichever direction that went -- linking it back under a
    # gateway owner, or copying it forward a second time -- it would restart the fork the
    # handoff closed. `import_bundle` is the one way a handed-off history moves.
    _refuse_when_handed_off(source_root, "adopt-owner-store")
    # A source being archived is a source about to be renamed; a link would point at a
    # path that is no longer there and a copy would duplicate a store mid-move.
    _refuse_during_maintenance(source_root, "adopt-owner-store")
    if destination_root.exists() or destination_root.is_symlink():
        raise StateStoreError("destination already exists; refusing to overwrite or merge it")
    if mode == "copy":
        # A copy forks the plan while the source may still be putting an event on the one
        # shared Intervals calendar. The two stores would disagree about that calendar
        # from their first moment (archived issue #122). A link cannot: it is the same store.
        _refuse_while_delivery_in_flight(source_root, "adopt-owner-store --mode copy")
    source_attempt = _read_delivery_attempt(source_root)

    result = {
        "status": "preview" if not confirm else "adopted",
        "mode": mode,
        "source": str(source_root),
        "destination": str(destination_root),
        "plan_id": report["plan_id"],
        "current_version": report["current_version"],
        "event_count": report["event_count"],
        "policy": "private_repo_external_current_state",
    }
    if not confirm:
        return result

    with owner_maintenance_fence(destination_root, operation="adopt-owner-store"):
        # Re-read under the fence, and it is the re-read that counts: every other
        # operation that claims an owner directory -- import, initialization -- takes this
        # same fence, so a destination that was free when the preview looked cannot have
        # been claimed between then and here without this seeing it (issue #128).
        if destination_root.exists() or destination_root.is_symlink():
            raise StateStoreError(
                "destination already exists; refusing to overwrite or merge it"
            )
        destination_root.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if mode == "link":
            destination_root.symlink_to(source_root, target_is_directory=True)
        else:
            # A lock is one operation's transient claim on one store, never part of its
            # content; copying one forward would leave the duplicate permanently locked.
            shutil.copytree(source_root, destination_root, ignore=_COPY_IGNORE)
            os.chmod(destination_root, 0o700)
        adopted = doctor_store(destination_root)
        failure: dict[str, Any] | None = (
            adopted if adopted["status"] != "passed" else None
        )
        if failure is None and mode == "link":
            # A link is only allowed to keep an open reservation because it demonstrably
            # keeps *the same* one. Proved rather than assumed: the adopted path must
            # resolve to the same reservation file and report the same attempt id, or the
            # link is undone.
            adopted_attempt = _read_delivery_attempt(destination_root)
            same_file = (
                _attempt_path(destination_root).resolve()
                == _attempt_path(source_root).resolve()
            )
            if not same_file or (source_attempt or {}).get("attempt_id") != (
                adopted_attempt or {}
            ).get("attempt_id"):
                failure = {
                    "status": "blocked",
                    "errors": [
                        "the adopted path does not reference the source's delivery reservation"
                    ],
                }
            elif adopted_attempt is not None:
                result["pending_delivery_attempt"] = adopted_attempt["attempt_id"]
        if failure is not None:
            if mode == "link":
                destination_root.unlink()
            else:
                shutil.rmtree(destination_root, ignore_errors=True)
            raise StateStoreError(
                "adopted store does not open; nothing was kept", details=failure
            )
    return result


# --------------------------------------------------------------------------------------
# Carrying one store to another machine: export, import, archive
#
# `adopt_store` answers "this store and that path are the same store", which needs both to
# be reachable from one filesystem. A hosted gateway is not: the local store is on the
# athlete's machine and the owner store is on the deployment's volume, and no path joins
# them. These three functions are the route that does not need one -- a bundle is written
# here, moved by the operator, and opened there -- and they keep the same refusals
# `adopt_store` has: nothing merges, nothing is overwritten, and nothing lands that does
# not open on its own afterwards.
# --------------------------------------------------------------------------------------

# The only files a bundle may carry, and exactly the ones `_inspect_store` walks. A tight
# whitelist rather than a traversal check: it refuses `..` and absolute paths for free, and
# it also refuses the interesting case -- a well-formed relative path to a file this store
# format has no meaning for, which an import would otherwise write into an owner directory.
_BUNDLE_COMMIT_FILES = ("plan.json", "event.json", "receipt.json")


def _bundle_relative_paths(root: Path) -> list[str]:
    """Every file a bundle carries, in a fixed order, or a refusal naming what is stray.

    Transient, machine-local files are excluded by not being listed: the lock and the
    delivery reservation describe an operation running *here* (see `_COPY_IGNORE`), and
    the handoff marker records where this copy handed off to, which is never true of the
    copy being made.
    """
    def regular(path: Path) -> bool:
        """A real file here, not a link to one somewhere else.

        ``is_file()`` follows symlinks, so a link planted inside a store would put a file
        from outside it into a bundle that is about to be carried to another machine. A
        store never legitimately contains one.
        """
        if path.is_symlink():
            raise StateStoreError(f"refusing to export the symlink {path.name}")
        return path.is_file()

    paths: list[str] = ["store.json"]
    if not regular(root / "store.json"):
        raise StateStoreError("store.json is missing")
    if regular(root / ATHLETE_EVIDENCE_FILE):
        paths.append(ATHLETE_EVIDENCE_FILE)
    commits = root / "commits"
    if commits.is_symlink() or not commits.is_dir():
        raise StateStoreError("store has no commits directory to export")
    for commit in sorted(commits.iterdir()):
        if commit.is_symlink() or not commit.is_dir() or not COMMIT_PATTERN.match(commit.name):
            raise StateStoreError(f"refusing to export unexpected commit entry {commit.name}")
        for name in _BUNDLE_COMMIT_FILES:
            if regular(commit / name):
                paths.append(f"commits/{commit.name}/{name}")
    return paths


def _bundle_digest(files: dict[str, str]) -> str:
    """One handle for the whole payload, stable across the transfer that carries it.

    Not a signature: it proves the bundle that opened is the bundle that was written, which
    is what an operator moving a file between two machines can actually check, and it is
    what the import receipt prints so the two ends can be compared by eye.
    """
    return canonical_hash({"files": files})


def export_bundle(state_dir: Path | str) -> dict[str, Any]:
    """Read one whole store out as a portable object, leaving it exactly as it was.

    Refuses the same two situations a snapshot refuses. A store that does not open must
    not be carried anywhere -- the destination would inherit the damage with no way back
    to the original -- and a store with a delivery in flight would export a history that
    omits the provider write still in the air (archived issue #122).

    Under the store lock, for the reason ``snapshot_store`` takes it: checking the chain
    and then reading it are two steps, and a commit landing between them would produce a
    bundle whose manifest and commits disagree. The import would refuse that bundle, which
    is a safe failure but a confusing one -- the operator would be told the file changed in
    transit when nothing about the transfer went wrong.
    """
    root = _state_root(state_dir)
    if not root.is_dir():
        raise StateStoreError("state directory does not exist")
    with _exclusive_lock(root, operation="export-store"):
        _refuse_while_delivery_in_flight(root, "export-store")
        report, _, _ = _inspect_store(root, ignore_lock=True)
        if report["status"] != "passed":
            raise StateStoreError(_doctor_failure_message(report), details=report)
        files = {
            relative: (root / relative).read_text(encoding="utf-8")
            for relative in _bundle_relative_paths(root)
        }
    return {
        "schema_version": STORE_BUNDLE_SCHEMA_VERSION,
        "kind": STORE_BUNDLE_KIND,
        "exported_at": _utc_stamp(),
        "plan_id": report["plan_id"],
        "current_version": report["current_version"],
        "event_count": report["event_count"],
        "writer_contract_version": report["writer_contract_version"],
        "bundle_digest": _bundle_digest(files),
        "files": files,
    }


def _bundle_files(bundle: dict[str, Any]) -> dict[str, str]:
    """Validate a bundle's shape and return its files, or refuse to open it at all."""
    if not isinstance(bundle, dict):
        raise StateStoreError("store bundle must be a JSON object")
    if bundle.get("kind") != STORE_BUNDLE_KIND:
        raise StateStoreError(f"store bundle kind must be {STORE_BUNDLE_KIND}")
    if bundle.get("schema_version") != STORE_BUNDLE_SCHEMA_VERSION:
        raise StateStoreError(
            f"store bundle schema_version must be {STORE_BUNDLE_SCHEMA_VERSION}"
        )
    files = bundle.get("files")
    if not isinstance(files, dict) or not files:
        raise StateStoreError("store bundle carries no files")
    allowed = {"store.json", ATHLETE_EVIDENCE_FILE}
    for name, content in files.items():
        if not isinstance(name, str) or not isinstance(content, str):
            raise StateStoreError("store bundle file names and contents must be strings")
        if name in allowed:
            continue
        parts = name.split("/")
        if (
            len(parts) != 3
            or parts[0] != "commits"
            or not COMMIT_PATTERN.match(parts[1])
            or parts[2] not in _BUNDLE_COMMIT_FILES
        ):
            raise StateStoreError(f"store bundle carries an unexpected file: {name}")
    if "store.json" not in files:
        raise StateStoreError("store bundle has no store.json")
    observed = _bundle_digest(files)
    if bundle.get("bundle_digest") != observed:
        raise StateStoreError(
            "store bundle digest does not match its contents; the file changed in transit"
        )
    return dict(files)


def import_bundle(
    state_dir: Path | str,
    bundle: dict[str, Any],
    *,
    confirm: bool = False,
) -> dict[str, Any]:
    """Open one exported store at a destination that holds nothing, or refuse.

    **Two histories are never merged.** Where the destination already holds a plan, this
    refuses and says so: whichever of the two is the athlete's real current plan is a
    judgement about training, made by looking at both, and a merge invented here would
    silently pick one. The way past it is deliberate and reversible -- archive the
    destination store first, which keeps it whole and named -- not a flag on this call.

    Nothing is written into the destination path until the whole bundle has been
    materialized elsewhere and reopened on its own: an import that fails leaves the
    destination exactly as empty as it found it.

    A destination checked free is only free if nothing may claim it in the meantime, so
    the check and the install both happen under the owner maintenance fence (issue #128).
    Every other operation that claims an owner directory -- ``init_store``,
    ``adopt_store``, ``archive_store`` -- takes the same fence, and every write to an
    existing one meets it under the store lock.
    """
    files = _bundle_files(bundle)
    destination = Path(state_dir).expanduser()
    if destination.parent == destination:
        raise StateStoreError("destination must name a directory inside a state root")
    # The final component verbatim, for `adopt_store`'s reason: resolving it would follow
    # a symlinked owner directory and write through it into whatever it points at.
    destination_root = _state_root(destination.parent) / destination.name
    if destination_root.is_symlink():
        raise StateStoreError("destination is a link to another store; refusing to import through it")

    with owner_maintenance_fence(destination_root, operation="import-store"):
        _refuse_occupied_destination(destination_root)

        result: dict[str, Any] = {
            "status": "imported" if confirm else "preview",
            "destination": str(destination_root),
            "plan_id": bundle.get("plan_id"),
            "current_version": bundle.get("current_version"),
            "event_count": bundle.get("event_count"),
            "writer_contract_version": bundle.get("writer_contract_version"),
            "bundle_digest": bundle.get("bundle_digest"),
            "exported_at": bundle.get("exported_at"),
            "file_count": len(files),
        }
        if not confirm:
            return result

        destination_root.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        pending = destination_root.parent / f".pending-import-{uuid.uuid4().hex}"
        try:
            pending.mkdir(mode=0o700)
            for name, content in sorted(files.items()):
                target = pending / name
                target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                _write_new_json_text(target, content)
            report = doctor_store(pending)
            if report["status"] != "passed":
                raise StateStoreError(
                    "imported store does not open; nothing was kept", details=report
                )
            # The bundle's own summary is a claim about its contents; this is the store
            # answering. A bundle whose header disagreed with the chain it carries would
            # otherwise print a reassuring receipt for something else.
            if (
                report["plan_id"] != bundle.get("plan_id")
                or report["current_version"] != bundle.get("current_version")
                or report["event_count"] != bundle.get("event_count")
            ):
                raise StateStoreError(
                    "imported store does not match the bundle's own summary; nothing was kept",
                    details=report,
                )
            # Before the swap, not after: a failure between the two would otherwise
            # install a store whose permissions were never settled.
            os.chmod(pending, 0o700)
            # Read once more, immediately before the only irreversible step. The fence is
            # what makes this hold; this is what proves it did, and it costs one stat.
            _refuse_occupied_destination(destination_root)
            os.replace(pending, destination_root)
        except Exception:
            shutil.rmtree(pending, ignore_errors=True)
            raise
    return result


def _refuse_occupied_destination(destination_root: Path) -> None:
    """Refuse to install over anything: importing is not merging.

    Split out of ``import_bundle`` so the same answer is given at the start of the fenced
    section and again immediately before the install, rather than a second wording of the
    same rule drifting from the first.
    """
    if not destination_root.exists():
        return
    if not destination_root.is_dir():
        raise StateStoreError("destination exists and is not a directory")
    occupied = sorted(path.name for path in destination_root.iterdir())
    if occupied:
        raise StateStoreError(
            "destination already holds state; importing is not merging. Archive it "
            "first (archive-store) if the imported history is meant to replace it.",
            details={"destination": str(destination_root), "contains": occupied},
        )


def archive_store(
    state_dir: Path | str,
    *,
    reason: str = "superseded",
    confirm: bool = False,
) -> dict[str, Any]:
    """Move one store aside, whole, so a destination can be imported into.

    A move rather than a delete, and named rather than timestamped only: this runs when
    two stores hold two plans for one athlete, which is exactly the moment nobody should
    be destroying either of them. What was archived stays openable by ``doctor-store`` at
    the path this reports, and putting it back is a rename.

    Held under the owner maintenance fence from the first check to the rename (issue
    #128). The fence, not this function, is what refuses while a writer holds the store
    lock and what refuses while a delivery reservation is open -- and, crucially, what
    keeps refusing a *new* one for as long as the move takes. Before the fence existed
    those were two bare checks with a window after them, and a reservation opened in that
    window travelled into the archive away from the delivery that had to finish it.
    """
    source = Path(state_dir).expanduser()
    if source.parent == source:
        raise StateStoreError("state directory must name a directory inside a state root")
    root = _state_root(source.parent) / source.name
    if root.is_symlink():
        raise StateStoreError(
            "this path is a link to another store; archive the store it points at instead"
        )
    if not root.is_dir():
        raise StateStoreError("state directory does not exist")
    with owner_maintenance_fence(root, operation="archive-store", reason=reason):
        # Reported, not required: a store that no longer opens is precisely one an
        # operator may need to move out of the way, and archiving preserves every byte.
        report = doctor_store(root)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        archived = root.parent / f"{root.name}.archived-{stamp}-{_commit_slug(reason)}"
        result = {
            "status": "archived" if confirm else "preview",
            "state_dir": str(root),
            "archive_dir": str(archived),
            "reason": reason,
            "store_status": report["status"],
            "plan_id": report.get("plan_id"),
            "current_version": report.get("current_version"),
            "event_count": report.get("event_count"),
        }
        if "hosted_handoff" in report:
            # Moving a sealed store leaves its path empty, and an empty path is one
            # `init-store` away from being a writable second plan again -- without the
            # warning `seal_store` prints when the seal is released properly. The seal
            # stops the routine writes, not an operator relocating the directory, so what
            # this can do is refuse to be quiet about which store is being moved.
            result["hosted_handoff"] = report["hosted_handoff"]
            result["warning"] = (
                "this store was handed off to the hosted coach; archiving it frees its "
                "path, and anything created there afterwards is a second plan for the "
                "same athlete"
            )
        if not confirm:
            return result
        if archived.exists():  # pragma: no cover - one archive per second per reason
            raise StateStoreError("an archive of this store already exists at this second")
        # The fence file stays where it is: it is a sibling of the owner directory, not a
        # member of it, so the archive carries no coordination artefact into its history
        # and opens under `doctor-store` exactly as it did before the move.
        os.replace(root, archived)
    return result


def _inspect_store(
    state_dir: Path | str,
    *,
    ignore_lock: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, dict[str, Any]]]:
    root = _state_root(state_dir)
    errors: list[str] = []
    warnings: list[str] = []
    if not root.is_dir():
        return (
            {"status": "blocked", "errors": ["state directory does not exist"], "warnings": []},
            None,
            {},
        )
    if (root / ".lock").exists() and not ignore_lock:
        errors.append("state store is locked by another operation")
    try:
        manifest = _read_object(root / "store.json")
    except StateStoreError as exc:
        return {"status": "blocked", "errors": [str(exc)], "warnings": warnings}, None, {}

    # writer_contract_version arrived with archived issue #88; a manifest written before that has
    # no such field, and never having recorded one *is* contract version 1 -- the only
    # contract that has ever existed until some store carries a higher number.
    raw_contract_version = manifest.get("writer_contract_version", 1)
    if (
        isinstance(raw_contract_version, bool)
        or not isinstance(raw_contract_version, int)
        or raw_contract_version < 1
    ):
        observed_contract_version = None
    else:
        observed_contract_version = raw_contract_version

    if observed_contract_version is not None and observed_contract_version > WRITER_CONTRACT_VERSION:
        # A store written under a newer contract may hold fields or transitions this
        # checkout was never taught. Walking its history with today's validators would
        # not produce a trustworthy answer, only a confusing one -- so this refuses
        # before spending that effort, and before any write path gets near a commit.
        return (
            {
                "status": "blocked",
                "errors": [_writer_contract_conflict_message(observed_contract_version)],
                "warnings": [],
                "plan_id": manifest.get("plan_id"),
                "current_version": manifest.get("current_version"),
                "event_count": None,
                "policy": "private_repo_external_current_state",
                "writer_contract_version": observed_contract_version,
            },
            None,
            {},
        )

    # The opposite direction (archived issue #101): a store written under an older contract,
    # opened by this code -- the athlete's own upgrade, and the common one. Unlike a
    # newer store, this checkout was taught this shape (it is a subset of what it writes
    # today), so there is no reason to refuse on the version field alone: doctor's full
    # pass below still runs, a torn store still fails it whatever version it claims, and
    # a store whose data already fits the current shape still opens cleanly and writes
    # normally, snapshot included (see ``apply_decision``). All this narrow pre-check
    # does -- from the manifest field alone, before a single commit is opened -- is
    # precompute the sentence that pass should lead with *if* it finds something wrong,
    # so the actionable finding does not end up buried after a page of schema errors
    # that all trace back to the same cause. It is applied below, only once ``errors``
    # is known not to be empty.
    leading_error = (
        _writer_contract_upgrade_message(observed_contract_version)
        if observed_contract_version is not None and observed_contract_version < WRITER_CONTRACT_VERSION
        else None
    )

    required_manifest = {
        "schema_version",
        "plan_id",
        "current_sequence",
        "current_version",
        "current_commit",
        "created_at",
        "updated_at",
        "stores_coach_context",
        "stores_provider_state",
    }
    # writer_contract_version is the one manifest field allowed to be absent; see above.
    optional_manifest = {"writer_contract_version"}
    manifest_fields = set(manifest)
    if required_manifest - manifest_fields or manifest_fields - required_manifest - optional_manifest:
        errors.append("store.json fields do not match the V1 manifest")
    if observed_contract_version is None:
        errors.append("store.json writer_contract_version must be a positive integer")
    if manifest.get("schema_version") != STORE_SCHEMA_VERSION:
        errors.append(f"store schema_version must be {STORE_SCHEMA_VERSION}")
    if manifest.get("stores_coach_context") is not False:
        errors.append("store must not retain CoachContext")
    if manifest.get("stores_provider_state") is not False:
        errors.append("store must not retain provider state")

    commits_dir = root / "commits"
    pending_paths = sorted(commits_dir.glob(".pending-*")) if commits_dir.is_dir() else []
    if pending_paths:
        errors.append("store contains an incomplete pending commit")
    commit_paths = sorted(
        path for path in commits_dir.iterdir()
        if path.is_dir() and COMMIT_PATTERN.match(path.name)
    ) if commits_dir.is_dir() else []
    if not commit_paths:
        errors.append("store has no immutable commits")
    expected_sequences = list(range(1, len(commit_paths) + 1))
    observed_sequences: list[int] = []
    previous_plan: dict[str, Any] | None = None
    current_plan: dict[str, Any] | None = None
    event_index: dict[str, dict[str, Any]] = {}

    for path in commit_paths:
        match = COMMIT_PATTERN.match(path.name)
        assert match is not None
        sequence = int(match.group(1))
        observed_sequences.append(sequence)
        try:
            plan = _read_object(path / "plan.json")
            receipt = _read_object(path / "receipt.json")
        except StateStoreError as exc:
            errors.append(f"{path.name}: {exc}")
            continue
        plan_report = validate_plan_state(plan)
        errors.extend(f"{path.name}: {error}" for error in plan_report["errors"])
        warnings.extend(f"{path.name}: {warning}" for warning in plan_report["warnings"])
        if receipt.get("schema_version") != STORE_SCHEMA_VERSION:
            errors.append(f"{path.name}: invalid receipt schema_version")
        receipt_without_hash = dict(receipt)
        observed_receipt_hash = receipt_without_hash.pop("receipt_hash", None)
        if observed_receipt_hash != canonical_hash(receipt_without_hash):
            errors.append(f"{path.name}: receipt integrity hash mismatch")
        if receipt.get("sequence") != sequence:
            errors.append(f"{path.name}: receipt sequence mismatch")
        if receipt.get("plan_id") != plan.get("plan_id"):
            errors.append(f"{path.name}: receipt plan_id mismatch")
        if receipt.get("plan_version") != plan.get("version"):
            errors.append(f"{path.name}: receipt plan_version mismatch")
        if receipt.get("plan_hash") != canonical_hash(plan):
            errors.append(f"{path.name}: plan integrity hash mismatch")

        event_path = path / "event.json"
        if sequence == 1:
            if receipt.get("kind") != "initial" or event_path.exists():
                errors.append(f"{path.name}: sequence 1 must be the initial plan only")
            if plan.get("version") != 1:
                errors.append(f"{path.name}: initial plan version must be 1")
        else:
            if receipt.get("kind") != "decision" or not event_path.is_file():
                errors.append(f"{path.name}: decision commit must contain event.json")
            else:
                try:
                    event = _read_object(event_path)
                except StateStoreError as exc:
                    errors.append(f"{path.name}: {exc}")
                else:
                    event_report = validate_decision_event(event)
                    errors.extend(f"{path.name}: {error}" for error in event_report["errors"])
                    if receipt.get("event_id") != event.get("event_id"):
                        errors.append(f"{path.name}: receipt event_id mismatch")
                    if receipt.get("event_hash") != canonical_hash(event):
                        errors.append(f"{path.name}: event integrity hash mismatch")
                    event_id = event.get("event_id")
                    if isinstance(event_id, str):
                        if event_id in event_index:
                            errors.append(f"{path.name}: duplicate event_id {event_id}")
                        event_index[event_id] = {
                            "event": event,
                            "plan": plan,
                            "receipt": receipt,
                        }
                    if previous_plan is not None:
                        if event.get("plan_id") != previous_plan.get("plan_id"):
                            errors.append(f"{path.name}: event plan_id does not match history")
                        if event.get("plan_version_before") != previous_plan.get("version"):
                            errors.append(f"{path.name}: event before version breaks history")
                        if event.get("plan_version_after") != plan.get("version"):
                            errors.append(f"{path.name}: event after version breaks history")
                        changed = canonical_hash(previous_plan) != canonical_hash(plan)
                        expected_version = previous_plan.get("version", 0) + (1 if changed else 0)
                        if plan.get("version") != expected_version:
                            errors.append(f"{path.name}: PlanState version does not match exact change")
                        # Both deterministic transitions are re-checked on replay, not
                        # only on the write path: a commit that claims one of them is
                        # held to its own narrow fence every time the store is opened.
                        if event.get("reason_codes") == ["delivery_verified"]:
                            errors.extend(
                                f"{path.name}: {error}"
                                for error in _delivery_transition_errors(previous_plan, plan, event)
                            )
                        if event.get("reason_codes") == ["delivery_withdrawn"]:
                            errors.extend(
                                f"{path.name}: {error}"
                                for error in _withdrawal_transition_errors(
                                    previous_plan, plan, event
                                )
                            )
        previous_plan = plan
        current_plan = plan

    if observed_sequences != expected_sequences:
        errors.append("commit sequences must be contiguous from 1")
    if commit_paths:
        last = commit_paths[-1]
        if manifest.get("current_sequence") != observed_sequences[-1]:
            errors.append("store current_sequence does not match immutable history")
        if manifest.get("current_commit") != last.name:
            errors.append("store current_commit does not match immutable history")
        if current_plan is not None and manifest.get("current_version") != current_plan.get("version"):
            errors.append("store current_version does not match current PlanState")
        if current_plan is not None and manifest.get("plan_id") != current_plan.get("plan_id"):
            errors.append("store plan_id does not match current PlanState")

    # The pre-check computed above only ever changes what is reported, never whether
    # doctor found a problem: an older store with no other errors stays "passed" here,
    # exactly as it did before this existed, and goes on to write and snapshot normally.
    if leading_error is not None and errors:
        errors = [leading_error, *errors]

    report = {
        "status": "passed" if not errors else "blocked",
        "errors": errors,
        "warnings": warnings,
        "plan_id": manifest.get("plan_id"),
        "current_version": manifest.get("current_version"),
        "event_count": max(len(commit_paths) - 1, 0),
        "policy": "private_repo_external_current_state",
        "writer_contract_version": (
            observed_contract_version
            if observed_contract_version is not None
            else raw_contract_version
        ),
    }
    return report, current_plan, event_index


def doctor_store(state_dir: Path | str) -> dict[str, Any]:
    report, _, _ = _inspect_store(state_dir)
    try:
        handoff = read_handoff(state_dir)
    except StateStoreError as exc:
        # Same rule as an unreadable reservation below: a marker this code cannot parse
        # blocks the store rather than reading as absent, because "absent" is the answer
        # that would let a handed-off store be written to again.
        report["status"] = "blocked"
        report["errors"] = [*report.get("errors", []), str(exc)]
        report["hosted_handoff_error"] = str(exc)
        return report
    if handoff is not None:
        # Not an error: a sealed store is a healthy archive. It is reported because every
        # write against it will be refused, and this is where an operator finds out why.
        report["hosted_handoff"] = handoff
    try:
        fence = read_maintenance_fence(state_dir)
    except StateStoreError as exc:
        # Same rule again: a fence this code cannot parse blocks rather than reading as
        # absent, because absent is the answer that unfences a store being moved.
        report["status"] = "blocked"
        report["errors"] = [*report.get("errors", []), str(exc)]
        report["maintenance_fence_error"] = str(exc)
        return report
    if fence is not None:
        # Not an error, and deliberately not part of the store: the fence is a sibling
        # file, so it never enters the commit chain this report revalidates and never
        # moves WRITER_CONTRACT_VERSION. It is reported for the reason the reservation is
        # -- an operator meeting a refused write finds the reason here.
        #
        # Under its own key when it is a deletion tombstone, because the two are opposite
        # news: `maintenance_fence` means wait, and a tombstone means this owner is gone
        # and the directory beside it is never coming back (issue #137). Informational
        # either way -- neither adds an error, and whatever this report says about the
        # store itself, it says for the store's own reasons.
        held_as = "deletion_tombstone" if fence.get("tombstone") is True else "maintenance_fence"
        report[held_as] = fence
    try:
        attempt = pending_delivery_attempt(state_dir)
    except StateStoreError as exc:
        # A reservation that cannot be parsed is a blocked store, not a missing one: it
        # may be the only record of an Intervals write, and no maintenance command may
        # run past it. The message carries the exact way out (archived issue #122).
        report["status"] = "blocked"
        report["errors"] = [*report.get("errors", []), str(exc)]
        report["delivery_attempt_error"] = str(exc)
        return report
    if attempt is not None:
        # Not an error: an open reservation is the normal state of a delivery in flight.
        # It is reported because after an interruption it is the only place the sessions
        # Intervals already accepted are written down.
        report["pending_delivery_attempt"] = attempt
        outstanding = unresolved_delivery_operations(attempt)
        if outstanding:
            # Named separately from the attempt itself, because this is the actionable
            # half: these are the operations Intervals may hold and the plan does not.
            report["unresolved_delivery_operations"] = outstanding
    return report


def _snapshot(root: Path, *, reason: str) -> dict[str, Any]:
    """Copy an already-known-good ``root`` to a verified, timestamped directory beside it.

    Assumes the caller already confirmed ``root`` passes doctor -- this never re-checks
    that itself, so it must never run against a store that has not just been inspected.
    The copy is written under a throwaway name first and only renamed into its final,
    discoverable name once ``doctor_store`` has opened the copy on its own and found it
    clean; nothing a restore could ever be pointed at is left half-written.

    The snapshot lives beside ``root`` (``<name>.snapshots/``), never inside it: ``root``'s
    own contents stay exactly what ``_inspect_store`` already knows how to walk, and
    ``adopt_store``'s copy mode does not pick up snapshots as part of a store it copies.
    """
    manifest = _read_object(root / "store.json")
    snapshots_root = root.parent / f"{root.name}.snapshots"
    snapshots_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(snapshots_root, 0o700)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = f"{stamp}-{_commit_slug(reason)}-{uuid.uuid4().hex[:8]}"
    pending = snapshots_root / f".pending-{uuid.uuid4().hex}"
    try:
        shutil.copytree(root, pending, ignore=_COPY_IGNORE)
        os.chmod(pending, 0o700)
        verification = doctor_store(pending)
        if verification["status"] != "passed":
            raise StateStoreError(
                "snapshot verification failed; nothing was kept", details=verification
            )
        final = snapshots_root / name
        os.replace(pending, final)
    except Exception:
        shutil.rmtree(pending, ignore_errors=True)
        raise
    return {
        "status": "passed",
        "snapshot_dir": str(final),
        "source": str(root),
        "reason": reason,
        "plan_id": manifest.get("plan_id"),
        "writer_contract_version": manifest.get("writer_contract_version", 1),
        "current_version": manifest.get("current_version"),
        "event_count": max(manifest["current_sequence"] - 1, 0),
        "created_at": stamp,
    }


def snapshot_store(state_dir: Path | str, *, reason: str = "manual") -> dict[str, Any]:
    """Take and verify an atomic, point-in-time copy of a store, on demand.

    This is the same mechanism ``apply_decision`` and ``apply_delivery_observations``
    trigger automatically before the first write under a new writer-contract version (see
    ``WRITER_CONTRACT_VERSION``), exposed here so an operator can take one before any
    operation they want an undo for -- and so the restore drill in ``restore_snapshot`` has
    something to test against without waiting for a real contract change.
    """
    root = _state_root(state_dir)
    if not root.is_dir():
        raise StateStoreError("state directory does not exist")
    with _exclusive_lock(root, operation="snapshot-store"):
        _refuse_while_delivery_in_flight(root, "snapshot-store")
        doctor, _, _ = _inspect_store(root, ignore_lock=True)
        if doctor["status"] != "passed":
            raise StateStoreError(_doctor_failure_message(doctor), details=doctor)
        return _snapshot(root, reason=reason)


def restore_snapshot(
    snapshot_dir: Path | str,
    state_dir: Path | str,
    *,
    confirm: bool = False,
) -> dict[str, Any]:
    """Roll a store back to a previously verified snapshot.

    This is the documented recovery path for the guard in ``apply_decision`` and
    ``apply_delivery_observations``: whatever went wrong after a snapshot was taken, this
    is how an operator gets back to the exact state it captured. ``confirm=False`` runs
    every check and writes nothing -- the same preview/confirm split ``adopt_store`` uses.
    The destination is renamed aside rather than deleted, so a mistaken restore -- wrong
    snapshot, wrong destination -- never destroys the only copy of anything, and a restore
    that fails part way puts the original straight back rather than leaving neither.
    """
    snapshot_root = _state_root(snapshot_dir)
    snapshot_report = doctor_store(snapshot_root)
    if snapshot_report["status"] != "passed":
        raise StateStoreError(
            "snapshot does not open; refusing to restore from it", details=snapshot_report
        )

    destination_root = _state_root(state_dir)
    if (destination_root / ".lock").exists():
        raise StateStoreError("destination state store is locked by another operation")
    # A restore over a handed-off store would put a writable plan back where the migration
    # deliberately left none, and the store it restores is by definition older than the
    # history already carried to the hosted side.
    _refuse_when_handed_off(destination_root, "restore-store")
    # The lock and the reservation answer different questions: `.lock` says a filesystem
    # mutation is running right now, the reservation says a provider transaction is open
    # across network time. Only the second one survives the moment this rename would take
    # (archived issue #122), and it is checked in preview too -- a preview that promised a restore
    # the confirm would refuse is not a preview of anything.
    _refuse_while_delivery_in_flight(destination_root, "restore-store")
    # And the third question, asked the same way: is the whole store being moved right
    # now. This one is not taken, only read -- restoring is not a cutover -- but it is the
    # difference between rolling a store back and racing a rename of it (issue #128).
    _refuse_during_maintenance(destination_root, "restore-store")

    result = {
        "status": "restored" if confirm else "preview",
        "snapshot_dir": str(snapshot_root),
        "state_dir": str(destination_root),
        "plan_id": snapshot_report["plan_id"],
        "writer_contract_version": snapshot_report["writer_contract_version"],
        "current_version": snapshot_report["current_version"],
        "event_count": snapshot_report["event_count"],
    }
    if not confirm:
        return result

    displaced: Path | None = None
    if destination_root.exists():
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        displaced = (
            destination_root.parent
            / f"{destination_root.name}.pre-restore-{stamp}-{uuid.uuid4().hex[:8]}"
        )
        os.replace(destination_root, displaced)
    try:
        shutil.copytree(snapshot_root, destination_root, ignore=_COPY_IGNORE)
        os.chmod(destination_root, 0o700)
        restored_report = doctor_store(destination_root)
        if restored_report["status"] != "passed":
            raise StateStoreError(
                "restored store does not open; nothing was kept", details=restored_report
            )
    except Exception:
        shutil.rmtree(destination_root, ignore_errors=True)
        if displaced is not None:
            os.replace(displaced, destination_root)
        raise
    result["displaced_previous_store"] = str(displaced) if displaced is not None else None
    return result


def delete_owner_store(
    state_dir: Path | str,
    *,
    confirm: bool = False,
    operation: str = "delete-owner",
    fence_token: str | None = None,
) -> dict[str, Any]:
    """Remove one owner's entire private state, in full or not at all.

    Issue #6's operator deletion, store half. The caller resolves ``state_dir`` through
    ``resolve_state_dir`` first -- its canonical-UUID check is the only thing standing
    between an owner id and someone else's directory, and this function trusts that
    resolution rather than re-deriving it from an owner id itself.

    Deliberately does not resolve ``state_dir`` through ``_state_root`` the way every
    other write path in this module does: that call follows symlinks, and the one shape
    an owner directory can legitimately have is a symlink left by
    ``adopt-owner-store --mode link``, pointing at a store this owner does not
    exclusively own -- most plausibly a CLI operator's own dogfood store. Resolving it
    away and then deleting would delete the target's real data, not this owner's link to
    it. Only the containing directory is resolved (the same "keep the final component
    verbatim" split ``adopt_store`` uses for its own destination), so a symlinked entry is
    still detected as one. Deletion then removes only the link -- the one piece of state
    this owner actually owns -- and leaves the target, and its own history, untouched. A
    real (non-symlink) owner directory, the ordinary case, is removed in full as before.

    Reaches the automatic pre-migration snapshot beside the store (``_snapshot``'s
    ``<name>.snapshots`` sibling, taken by ``apply_decision`` and
    ``apply_delivery_observations`` before a writer-contract upgrade) as well as the store
    itself: a snapshot is a full, verified copy of the same owner's history, and leaving
    it behind would make this "deletion" false. It does not, and cannot, reach anything
    already written to the provider's own calendar -- that boundary is documented, not
    enforced here (the deletion contract's "deleting local product data must not silently claim to
    delete provider-owned history").

    Refuses while a delivery reservation is open, in preview and confirm alike -- the same
    fence ``snapshot_store`` and ``restore_snapshot`` already enforce: an
    unresolved reservation may be the only record of an effect Intervals already holds,
    and deleting the directory that holds it would make that effect both unrecoverable and
    unrecorded in the same stroke. Clear it with ``clear-delivery-attempt``, or finish the
    delivery, before retrying. Not checked for a symlinked owner: removing the link alone
    changes nothing Intervals can observe, so there is nothing to fence.

    ``fence_token`` is the owner maintenance fence this removal is running under, when it
    is running under one: the hosted deletion takes that fence around the whole erasure
    (issue #137), and without its own token here the removal would meet its own fence at
    the store lock and refuse itself.

    ``confirm=False`` previews only; nothing is removed. Idempotent: an owner with neither
    a store directory/link nor a snapshot reports nothing to delete, not an error -- the
    same "unknown resolves to nothing" shape the identity registry's own read paths use.
    """
    raw = Path(state_dir).expanduser()
    if raw.parent == raw:
        raise StateStoreError("state directory must name a directory inside a state root")
    root = _state_root(raw.parent) / raw.name
    is_link = root.is_symlink()
    snapshots_root = root.parent / f"{root.name}.snapshots"
    state_dir_existed = root.exists() or is_link
    snapshots_dir_existed = snapshots_root.exists()
    if not state_dir_existed and not snapshots_dir_existed:
        return {
            "status": "absent",
            "state_dir": str(root),
            "state_dir_existed": False,
            "state_dir_removed": False,
            "state_dir_is_link": False,
            "snapshots_dir": str(snapshots_root),
            "snapshots_dir_existed": False,
            "snapshots_dir_removed": False,
        }
    if state_dir_existed and not is_link:
        # Named by the caller: this message reaches a hosted athlete as well as an
        # operator, and telling somebody with no shell to run `delete-owner` is telling
        # them nothing.
        _refuse_while_delivery_in_flight(root, operation)
    if not confirm:
        return {
            "status": "preview",
            "state_dir": str(root),
            "state_dir_existed": state_dir_existed,
            "state_dir_removed": False,
            "state_dir_is_link": is_link,
            "snapshots_dir": str(snapshots_root),
            "snapshots_dir_existed": snapshots_dir_existed,
            "snapshots_dir_removed": False,
        }
    if state_dir_existed:
        if is_link:
            root.unlink()
        else:
            with _exclusive_lock(root, operation=operation, fence_token=fence_token):
                shutil.rmtree(root)
    if snapshots_dir_existed:
        shutil.rmtree(snapshots_root)
    return {
        "status": "deleted",
        "state_dir": str(root),
        "state_dir_existed": state_dir_existed,
        "state_dir_removed": state_dir_existed,
        "state_dir_is_link": is_link,
        "snapshots_dir": str(snapshots_root),
        "snapshots_dir_existed": snapshots_dir_existed,
        "snapshots_dir_removed": snapshots_dir_existed,
    }


def _local_today(
    today: dt.date | str | None,
    *,
    timezone: str | None = None,
    now: dt.datetime | None = None,
) -> str:
    """The athlete's own calendar date, as an ISO string.

    "Next" is a question about a calendar, so it needs the athlete's calendar. UTC would
    answer with yesterday through the first eight hours of every Taipei morning -- which
    is when the day's session is decided. An unresolvable zone is refused rather than
    quietly answered in the wrong one.

    ``today`` is an explicit override and wins outright: an already-resolved date needs
    no timezone to interpret it, so ``timezone`` is never even consulted when ``today``
    is given. Only when no date is given does an athlete's own IANA ``timezone`` (issue
    #112) decide what "today" means; omitting it too keeps every existing owner's
    ``DEFAULT_TIMEZONE`` (Asia/Taipei) behavior unchanged. ``now`` is an optional
    injection point for deterministic tests, mirroring
    ``context_builder.build_context``'s own ``now`` parameter -- it must be
    timezone-aware when given, and defaults to the real wall clock.
    """
    if isinstance(today, dt.date):
        return today.isoformat()
    if isinstance(today, str) and today:
        return dt.date.fromisoformat(today).isoformat()
    zone_name = timezone or DEFAULT_TIMEZONE
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise StateStoreError(f"unknown timezone: {zone_name!r}") from exc
    moment = now if now is not None else dt.datetime.now(dt.timezone.utc)
    return moment.astimezone(zone).date().isoformat()


def status_store(
    state_dir: Path | str,
    *,
    today: dt.date | str | None = None,
    timezone: str | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Store health, what to do next, and the current plan.

    ``next_session`` answers "what comes next", so it never looks backwards: a session
    whose day has passed cannot be next, whatever its recorded outcome. Sessions that did
    pass without one are reported as ``elapsed_without_outcome`` -- a plain fact, not a
    question. Not training is a normal state; whether a particular missed session matters
    enough to reshape the week is the coach's judgment, and re-planning is where it gets
    made (AGENTS.md 4).

    Every actionable status counts, not only ``planned``: a session that was moved or
    replaced is still work the athlete is meant to do, and dropping it from "next" hid
    exactly the session a plan change had just touched.

    ``timezone`` (archived issue #112) lets a caller answer from an explicit IANA zone instead of
    pre-computing ``today`` -- the same athlete-local resolution every context-building
    command already applies to ``as_of`` via ``ContextRequest.timezone_name``, so this and
    ``build-context``/``refresh-context`` can never disagree about which calendar day it
    is around a UTC/local midnight boundary. See ``_local_today`` for how ``today``,
    ``timezone`` and ``now`` combine.
    """
    report, plan, _ = _inspect_store(state_dir)
    if report["status"] != "passed" or plan is None:
        raise StateStoreError(_doctor_failure_message(report), details=report)
    as_of = _local_today(today, timezone=timezone, now=now)
    actionable = sorted(
        (
            session for session in plan.get("week", {}).get("sessions", [])
            if session.get("match_status") in ACTIONABLE_MATCH_STATUSES
        ),
        key=lambda session: (session.get("scheduled_date", ""), session.get("session_id", "")),
    )
    upcoming = [s for s in actionable if s.get("scheduled_date", "") >= as_of]
    status = {
        **report,
        "as_of_date": as_of,
        "next_session": upcoming[0] if upcoming else None,
        "elapsed_without_outcome": [s for s in actionable if s.get("scheduled_date", "") < as_of],
        "current_plan": plan,
    }
    # Where the plan is read from matters as much as what it says: a sealed store's plan
    # is history, and the current one is on the hosted side (issue #40).
    handoff = read_handoff(state_dir)
    if handoff is not None:
        status["hosted_handoff"] = handoff
    # Deliberately not caught: an unreadable reservation blocks `status` exactly as it
    # blocks every other entry point, and the exception carries the way out.
    attempt = pending_delivery_attempt(state_dir)
    if attempt is not None:
        status["pending_delivery_attempt"] = attempt
        outstanding = unresolved_delivery_operations(attempt)
        if outstanding:
            status["unresolved_delivery_operations"] = outstanding
    return status


def _validate_initialization_availability(value: dict[str, Any] | None) -> None:
    """Persist only the days the confirmed first plan asked to store.

    This is recovery bookkeeping on the initial receipt, not athlete evidence and not
    PlanState. A missing value is a plan that named no days. A malformed value would
    leave a retry unable to tell which days to store, so it is refused before the
    first commit rather than written as a guess.
    """
    if value is None:
        return
    if not isinstance(value, dict) or set(value) != {"days", "before_hash"}:
        raise StateStoreError(
            "initialization availability bookkeeping requires days and before_hash"
        )
    days = value["days"]
    if not isinstance(days, list) or not days:
        raise StateStoreError("initialization availability days must be a non-empty list")
    before_hash = value["before_hash"]
    if not isinstance(before_hash, str) or not before_hash:
        raise StateStoreError(
            "initialization availability before_hash must be a non-empty string"
        )


def _validate_confirmed_delivery(
    claims: dict[str, Any] | None, confirmed: dict[str, Any] | None, plan: dict[str, Any],
) -> None:
    """Persist only the exact calendar intent bound by the verified confirmation.

    A different set would authorize a provider write the athlete never saw. This
    rejects only a missing/mismatched binding; legacy plan-only writes remain valid.
    """
    if confirmed is None:
        if claims and claims.get("delivery_hash"):
            raise StateStoreError("confirmed calendar effects must commit with their plan")
        return
    if not claims or set(confirmed) != {"approval_key", "prepared"}:
        raise StateStoreError("confirmed delivery requires its exact approval binding")
    if not isinstance(confirmed.get("approval_key"), str) or not confirmed["approval_key"]:
        raise StateStoreError("confirmed delivery approval_key must be non-empty")
    if canonical_hash(confirmed["prepared"]) != claims.get("delivery_hash"):
        raise StateStoreError("confirmed delivery differs from the approved effects")
    plan_hash = claims.get("after_hash") if claims.get("kind") == "decision" else claims.get("plan_hash")
    if canonical_hash(plan) != plan_hash:
        raise StateStoreError("confirmed delivery must bind the approved plan")


def read_confirmed_delivery(
    state_dir: Path | str, *, approval_key: str, claims: dict[str, Any],
) -> dict[str, Any] | None:
    """Find an immutable confirmed effect even after later delivery commits.

    Only committed sequence numbers qualify: an orphan append must not become a
    provider approval. The signed claims, receipt and plan are all hash-checked.
    """
    root = _state_root(state_dir)
    if not (root / "store.json").is_file() or not claims.get("delivery_hash"):
        return None
    current = read_current_plan(root)
    manifest = _read_object(root / "store.json")
    for path in sorted((root / "commits").iterdir(), reverse=True):
        match = COMMIT_PATTERN.match(path.name)
        if not path.is_dir() or not match or int(match.group(1)) > manifest["current_sequence"]:
            continue
        receipt = _read_object(path / "receipt.json")
        confirmed = receipt.get("confirmed_delivery")
        if not isinstance(confirmed, dict) or confirmed.get("approval_key") != approval_key:
            continue
        material = dict(receipt)
        if material.pop("receipt_hash", None) != canonical_hash(material):
            raise StateStoreError("confirmed delivery receipt integrity mismatch")
        plan = _read_object(path / "plan.json")
        if receipt.get("plan_hash") != canonical_hash(plan) or plan.get("plan_id") != current["plan_id"]:
            raise StateStoreError("confirmed delivery plan integrity mismatch")
        if claims.get("kind") == "decision" and any(
            receipt.get(field) != claims.get(field) for field in ("event_hash", "context_hash")
        ):
            raise StateStoreError("confirmed delivery decision binding mismatch")
        _validate_confirmed_delivery(claims, confirmed, plan)
        return {"plan": plan, "receipt": receipt, "confirmed_delivery": confirmed}
    return None


def read_current_plan(state_dir: Path | str) -> dict[str, Any]:
    """Read the current PlanState through the manifest pointer, verifying only its hashes.

    ``status_store`` answers the same question by replaying and revalidating every commit.
    That is the right cost for a session that starts by asking whether the whole history
    is sound, and the wrong cost for a request path that serves many reads against one
    plan. This opens exactly the two files the manifest points at and checks the receipt's
    own integrity hash plus the plan hash it records, so a tampered or torn *current*
    commit still fails closed.

    It is not a doctor: it says nothing about earlier commits. Every write path keeps
    running the full check under the store lock, so nothing new can be appended on top of
    a broken chain.
    """
    root = _state_root(state_dir)
    if not root.is_dir():
        raise StateStoreError("state directory does not exist")
    if (root / ".lock").exists():
        raise StateStoreError("state store is locked by another operation")
    manifest = _read_object(root / "store.json")
    if manifest.get("schema_version") != STORE_SCHEMA_VERSION:
        raise StateStoreError(f"store schema_version must be {STORE_SCHEMA_VERSION}")
    commit_name = manifest.get("current_commit")
    if not isinstance(commit_name, str) or not COMMIT_PATTERN.match(commit_name):
        raise StateStoreError("store.json does not name a current commit")
    commit = root / "commits" / commit_name
    plan = _read_object(commit / "plan.json")
    receipt = _read_object(commit / "receipt.json")
    receipt_material = dict(receipt)
    if receipt_material.pop("receipt_hash", None) != canonical_hash(receipt_material):
        raise StateStoreError(f"{commit_name}: receipt integrity hash mismatch")
    if receipt.get("plan_hash") != canonical_hash(plan):
        raise StateStoreError(f"{commit_name}: plan integrity hash mismatch")
    if manifest.get("plan_id") != plan.get("plan_id"):
        raise StateStoreError("store plan_id does not match the current PlanState")
    if manifest.get("current_version") != plan.get("version"):
        raise StateStoreError("store current_version does not match the current PlanState")
    sequence = manifest.get("current_sequence")
    return {
        "status": "passed",
        "plan_id": plan["plan_id"],
        "current_version": plan["version"],
        "current_commit": commit_name,
        "event_count": max(sequence - 1, 0) if isinstance(sequence, int) else 0,
        "current_plan": plan,
        "receipt": receipt,
        "policy": "current_commit_only",
    }


def _sessions_by_id(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        session["session_id"]: session
        for session in plan.get("week", {}).get("sessions", [])
        if isinstance(session, dict) and isinstance(session.get("session_id"), str)
    }


def _changed_fields(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    return sorted(
        key for key in set(before) | set(after)
        if json.dumps(before.get(key), sort_keys=True, ensure_ascii=False)
        != json.dumps(after.get(key), sort_keys=True, ensure_ascii=False)
    )


def plan_diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """The exact material difference between two PlanState versions.

    ``history_store`` derives this per stored revision; a caller previewing a *candidate*
    PlanState needs the same answer before anything is committed, so the derivation lives
    here once instead of in each caller.
    """
    previous = _sessions_by_id(before)
    current = _sessions_by_id(after)
    before_week = before.get("week") if isinstance(before.get("week"), dict) else {}
    after_week = after.get("week") if isinstance(after.get("week"), dict) else {}
    return {
        "sessions_added": sorted(set(current) - set(previous)),
        "sessions_removed": sorted(set(previous) - set(current)),
        "sessions_modified": [
            {"session_id": sid, "fields": _changed_fields(previous[sid], current[sid])}
            for sid in sorted(set(current) & set(previous))
            if _changed_fields(previous[sid], current[sid])
        ],
        "week_changed_fields": [
            field for field in _changed_fields(before_week, after_week) if field != "sessions"
        ],
        "goal_changed": before.get("goal") != after.get("goal"),
        "cycle_changed": before.get("cycle") != after.get("cycle"),
        "baseline_changed": before.get("athlete_baseline") != after.get("athlete_baseline"),
    }


def cycle_sessions(state_dir: Path | str, *, since: str, before: str) -> list[dict[str, Any]]:
    """Every session scheduled in ``[since, before)``, in the last state it was written with.

    The plan holds one week; every earlier week exists only in the commit chain, where a
    session that rolled out of the week keeps the last state it was written with. Reading
    that chain is what makes "planned five, did three" answerable at all -- without it the
    record resets every Monday and there is no such thing as *too many* missed sessions.

    Completed work stays in: this is the record of what the cycle prescribed, not a list
    of failures. "Planned but not done" is one reading of it -- a session with no attached
    activity whose status never reached completed -- and the two readings a coach needs
    ("could not finish it" versus "never started it") are the same rows read against what
    came back, not two separately maintained lists.

    Three things are deliberately not in the record:

    - a session the plan **rewrote out of the week it was still in**. Dropping it was the
      plan's own change of mind, made while the day was still ahead, so the athlete was
      never expected to do it -- counting that as their miss would report the coach's
      decisions as the athlete's. A session that instead survived until the week rolled
      past it was live on its day, and stays in the record. The week boundary answers
      this and the clock is not consulted: the version that dropped the session either
      still covered its date, or had already moved beyond it;
    - a rescheduled session, twice. It is identified by ``session_id`` across versions, so
      one piece of work that moved counts once;
    - rest days, which are not work.
    """
    root = _state_root(state_dir)
    commits = sorted(
        path for path in (root / "commits").iterdir()
        if path.is_dir() and COMMIT_PATTERN.match(path.name)
    )
    # session_id -> (week start of the version that dropped it, or None while carried)
    latest: dict[str, tuple[str | None, dict[str, Any]]] = {}
    for commit in commits:
        plan_path = commit / "plan.json"
        if not plan_path.exists():
            continue
        plan = _read_object(plan_path)
        carried = _sessions_by_id(plan)
        week_start = (plan.get("week") or {}).get("start")
        for session_id, (dropped_by_week, session) in list(latest.items()):
            if session_id not in carried and dropped_by_week is None:
                latest[session_id] = (week_start, session)
        for session in carried.values():
            latest[session["session_id"]] = (None, session)
    return sorted(
        (
            session
            for dropped_by_week, session in latest.values()
            if session.get("sport") != "rest"
            and isinstance(session.get("scheduled_date"), str)
            and since <= session["scheduled_date"] < before
            and (
                dropped_by_week is None
                or not isinstance(dropped_by_week, str)
                or session["scheduled_date"] < dropped_by_week
            )
        ),
        key=lambda session: (session["scheduled_date"], session["session_id"]),
    )


# The sentence ``reconcile.build_reconcile_bundle`` writes as a reconciliation event's
# trigger. Events written before the structured evidence row existed name the activity
# only here, so this is how their attachment is read back; a test pins the two together.
RECONCILE_TRIGGER = re.compile(r"\Amatched activity (\S+) completed actionable session (\S+)\Z")
_RECONCILED = ["planned_actual_reconciled"]
_ATHLETE_CONFIRMED = ["athlete_confirmed_activity_match"]


def _recorded_attachment(event: dict[str, Any]) -> tuple[str, str, str] | None:
    """``(session_id, activity_id, by)`` a committed decision attached, or ``None``.

    ``by`` is ``reconciliation`` or ``athlete_confirmation``.

    Two decisions attach an activity to a session: a reconciliation, and an athlete
    confirming a probable pair. A reconciliation names the activity in a structured
    evidence row (``recent_actuals.<session>.<activity>``) and, for events written
    before that row existed, only in its trigger sentence. A confirmation names it in
    ``athlete_confirmation.<session>.<activity>``.
    """
    session_id = event.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    reasons = event.get("reason_codes")
    if reasons == _RECONCILED:
        prefix = f"recent_actuals.{session_id}."
    elif reasons == _ATHLETE_CONFIRMED:
        prefix = f"athlete_confirmation.{session_id}."
    else:
        return None
    for item in event.get("evidence") or []:
        field = item.get("field") if isinstance(item, dict) else None
        if isinstance(field, str) and field.startswith(prefix) and field[len(prefix):]:
            by = "reconciliation" if reasons == _RECONCILED else "athlete_confirmation"
            return session_id, field[len(prefix):], by
    if reasons == _RECONCILED:
        match = RECONCILE_TRIGGER.match(str(event.get("trigger") or ""))
        if match and match.group(2) == session_id:
            return session_id, match.group(1), "reconciliation"
    return None


def recent_chain_sessions(
    state_dir: Path | str, *, since: str, before: str
) -> list[dict[str, Any]]:
    """Every session scheduled in ``[since, before)``, with the cycle that carried it.

    ``cycle_sessions`` reads one cycle, so a session id names one session there. This
    reads across cycles, where the plan id does not change and a session id may be
    used again, so a session is identified by the cycle start of the version that
    carried it together with its id: a later cycle reusing ``run-quality-01`` does not
    hide the earlier one. The same rules otherwise: a session keeps the last state it
    was written with, one the plan rewrote out of the week it was still in is dropped,
    and rest is not work.

    Each entry also says which activity a committed decision attached to the session,
    when one did -- the reconciliation or the athlete's confirmation the chain holds,
    read back rather than matched again, so an earlier cycle's session reads the
    activity it was settled against. Nothing here is written: it is derived from each
    commit's ``plan.json`` and ``event.json`` as they already are.
    """
    root = _state_root(state_dir)
    commits = sorted(
        path for path in (root / "commits").iterdir()
        if path.is_dir() and COMMIT_PATTERN.match(path.name)
    )
    latest: dict[tuple[str, str], tuple[str | None, dict[str, Any]]] = {}
    recorded: dict[tuple[str, str], tuple[str, str]] = {}
    for commit in commits:
        plan_path = commit / "plan.json"
        if not plan_path.exists():
            continue
        plan = _read_object(plan_path)
        cycle_start = str((plan.get("cycle") or {}).get("start") or "")
        carried = {(cycle_start, sid): session for sid, session in _sessions_by_id(plan).items()}
        week_start = (plan.get("week") or {}).get("start")
        for key, (dropped_by_week, session) in list(latest.items()):
            if key not in carried and dropped_by_week is None:
                latest[key] = (week_start, session)
        for key, session in carried.items():
            latest[key] = (None, session)
        event_path = commit / "event.json"
        if event_path.exists():
            attachment = _recorded_attachment(_read_object(event_path))
            if attachment is not None:
                recorded[(cycle_start, attachment[0])] = (attachment[1], attachment[2])
    entries = [
        {
            "session": session,
            "cycle_start": key[0],
            "recorded_activity_id": (recorded.get(key) or (None, None))[0],
            "recorded_by": (recorded.get(key) or (None, None))[1],
        }
        for key, (dropped_by_week, session) in latest.items()
        if session.get("sport") != "rest"
        and isinstance(session.get("scheduled_date"), str)
        and since <= session["scheduled_date"] < before
        and (
            dropped_by_week is None
            or not isinstance(dropped_by_week, str)
            or session["scheduled_date"] < dropped_by_week
        )
    ]
    return sorted(
        entries,
        key=lambda entry: (entry["session"]["scheduled_date"], entry["session"]["session_id"]),
    )


def history_store(state_dir: Path | str, *, session_id: str | None = None) -> dict[str, Any]:
    """Replay the commit chain into a readable revision history.

    The store already holds every version; what it does not hold is an answer to
    "when did this session change, and what pushed it". This walks the chain and
    derives that per revision -- and, with ``session_id``, follows one session
    across its whole life so a prescription that drifted over four versions is
    visible without diffing plan snapshots by hand.

    ``initiative`` is surfaced whether or not the events carry it yet: a null
    column is an honest "we never recorded this", not a silent omission.
    """
    report, _, _ = _inspect_store(state_dir)
    if report["status"] != "passed":
        raise StateStoreError(_doctor_failure_message(report), details=report)

    root = _state_root(state_dir)
    commits = sorted(
        path for path in (root / "commits").iterdir()
        if path.is_dir() and COMMIT_PATTERN.match(path.name)
    )

    revisions: list[dict[str, Any]] = []
    timeline: list[dict[str, Any]] = []
    previous_plan: dict[str, Any] | None = None

    for commit in commits:
        plan = _read_object(commit / "plan.json")
        event_path = commit / "event.json"
        event = _read_object(event_path) if event_path.exists() else {}
        current = _sessions_by_id(plan)
        previous = _sessions_by_id(previous_plan) if previous_plan else {}
        diff = plan_diff(previous_plan or {}, plan)

        revisions.append({
            "version": plan.get("version"),
            "commit": commit.name,
            "event_id": event.get("event_id"),
            "mode": event.get("mode"),
            "action": event.get("action"),
            # Null until the DecisionEvent carries it -- an honest gap, not an omission.
            "initiative": event.get("initiative"),
            "trigger": event.get("trigger"),
            "authored_by": event.get("authored_by"),
            "supersedes": event.get("supersedes"),
            "reason_codes": event.get("reason_codes", []),
            "created_at": event.get("created_at"),
            "summary": (event.get("change") or {}).get("summary"),
            **({"session_assessments": event["session_assessments"]}
               if event.get("session_assessments") else {}),
            "sessions_added": diff["sessions_added"],
            "sessions_removed": diff["sessions_removed"],
            "sessions_modified": diff["sessions_modified"],
            # The first revision has nothing to differ from; "changed" there would claim
            # a revision that never happened.
            "cycle_changed": bool(previous_plan) and diff["cycle_changed"],
            "baseline_changed": bool(previous_plan) and diff["baseline_changed"],
        })

        if session_id is not None:
            entry: dict[str, Any] | None = None
            if session_id in current and session_id not in previous:
                entry = {"change": "created", "fields": []}
            elif session_id in previous and session_id not in current:
                entry = {"change": "removed", "fields": []}
            elif session_id in current and session_id in previous:
                fields = _changed_fields(previous[session_id], current[session_id])
                if fields:
                    entry = {"change": "modified", "fields": fields}
            if entry is not None:
                timeline.append({
                    "version": plan.get("version"),
                    "event_id": event.get("event_id"),
                    "initiative": event.get("initiative"),
                    "authored_by": event.get("authored_by"),
                    "supersedes": event.get("supersedes"),
                    "reason_codes": event.get("reason_codes", []),
                    "summary": (event.get("change") or {}).get("summary"),
                    **entry,
                    "snapshot": current.get(session_id),
                })

        previous_plan = plan

    result: dict[str, Any] = {
        # Every command reports a status; history is only ever reached with a
        # passing doctor, but the caller should not have to know that.
        "status": report["status"],
        "plan_id": report.get("plan_id"),
        "current_version": report.get("current_version"),
        "revision_count": len(revisions),
        "revisions": revisions,
    }
    if session_id is not None:
        result["session_id"] = session_id
        result["timeline"] = timeline
        if not timeline:
            result["note"] = f"no revision of this plan has ever contained session {session_id}"
    return result


def apply_decision(
    state_dir: Path | str,
    *,
    context: dict[str, Any],
    after: dict[str, Any],
    event: dict[str, Any],
) -> dict[str, Any]:
    """Commit one decision that nothing outside this process approved.

    The local operator's path, and the reconciler's: whoever calls this built the
    candidate artifacts here, in this process, from a plan it read here. There is no
    confirmation to honour and nothing to compare the stored head against beyond the
    version the event names, so the receipt's ``context_hash`` is derived from the
    context object it was handed.
    """
    return _apply_decision(state_dir, context=context, after=after, event=event)


def apply_confirmed_decision(
    state_dir: Path | str,
    *,
    proposal_claims: dict[str, Any],
    context: dict[str, Any],
    after: dict[str, Any],
    event: dict[str, Any],
    confirmed_delivery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Commit one decision an athlete confirmed, against the plan they were shown.

    The difference from ``apply_decision`` is a gap of up to a proposal's whole lifetime
    between the preview and this call, and a caller -- the gateway -- that read the plan,
    projected against it and validated the result before ever reaching the store. Every
    one of those reads happened outside this store's exclusive lock, so none of them can
    say what the head is *now*.

    ``proposal_claims`` are the claims of an already-verified proposal: the caller has
    checked the signature, the owner and the route before calling, and this trusts them
    to that extent and no further. What it does not trust is any statement about the
    stored plan, which is why ``before_hash`` is re-compared here against the head this
    function reads under the lock rather than against anything the caller read. A caller
    assertion would be a check of one read against another read, which is the race the
    lock exists to close.

    The receipt's ``context_hash`` comes from the claims for a different reason: it is
    what an idempotent replay is compared against, and the claims are where the athlete's
    confirmation recorded which evidence it was given for.
    """
    return _apply_decision(
        state_dir, context=context, after=after, event=event, claims=proposal_claims,
        confirmed_delivery=confirmed_delivery
    )


def _claimed_hash(claims: dict[str, Any], name: str) -> str:
    """One hash a confirmation must actually carry, or a refusal that says which.

    A proposal issued before this binding existed reaches its route's own refusal long
    before here, so an absent claim at this depth is a caller that skipped the binding
    rather than an old confirmation. Failing closed keeps the store from being the place
    where a proposal quietly stops meaning anything.
    """
    value = claims.get(name)
    if not isinstance(value, str) or not value:
        raise StateStoreError(f"a confirmed decision must carry its {name}")
    return value


def _refuse_when_prepared_against_another_plan(
    before: dict[str, Any], claims: dict[str, Any]
) -> None:
    """Refuse a confirmation whose plan is not the head this write would land on.

    The whole plan, hashed, because the version is not a content address for it.
    ``restore-store`` opens the snapshot it restores from and never compares that
    snapshot's history against the destination's, and ``adopt-owner-store --mode copy``
    permits a divergent fork by design -- so a plan at version N can be replaced by a
    *different* plan at version N while a proposal for version N is still alive.

    That case has to be named separately in the message. Both branches are the same
    refusal, but "the plan moved on" and "a different plan is standing where yours was"
    send an operator to entirely different places, and a single sentence covering both
    would send them to the wrong one half the time.
    """
    claimed = _claimed_hash(claims, "before_hash")
    if canonical_hash(before) == claimed:
        return
    stored_version = before.get("version")
    if stored_version == claims.get("base_version"):
        raise StateStoreError(
            "this confirmation was prepared against a different plan than the one "
            f"stored at version {stored_version}: the stored plan was replaced -- "
            "restored from a snapshot or adopted from another store -- rather than "
            "changed. Nothing was written. Read the plan again and prepare the change "
            "against what is actually there"
        )
    raise StateStoreError(
        "this confirmation was prepared against plan version "
        f"{claims.get('base_version')} and the stored plan is now version "
        f"{stored_version}; prepare the change again against the current plan"
    )


def _apply_decision(
    state_dir: Path | str,
    *,
    context: dict[str, Any],
    after: dict[str, Any],
    event: dict[str, Any],
    claims: dict[str, Any] | None = None,
    confirmed_delivery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    _validate_confirmed_delivery(claims, confirmed_delivery, after)
    root = _state_root(state_dir)
    if not root.is_dir():
        raise StateStoreError("state directory does not exist; run init-store first")
    snapshot: dict[str, Any] | None = None
    with _exclusive_lock(root, operation="apply-decision"):
        _refuse_when_handed_off(root, "apply-decision")
        doctor, before, event_index = _inspect_store(root, ignore_lock=True)
        if doctor["status"] != "passed" or before is None:
            raise StateStoreError(_doctor_failure_message(doctor), details=doctor)
        # A plan revision committed while an approved delivery is writing to Intervals
        # would leave the athlete's calendar holding content no PlanState version ever
        # described (archived issue #110). The delivery either finishes or is cleared first.
        in_flight = _read_delivery_attempt(root)
        if in_flight is not None:
            raise StateStoreError(
                _delivery_attempt_conflict_message(in_flight), details=in_flight
            )
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            raise StateStoreError("DecisionEvent event_id is required")
        # A confirmation states which context it was given for, and that statement is
        # what the replaying caller compares this receipt against. Recomputing it here
        # from the context object would be a second opinion about the same value, and the
        # day the two drift is the day an already-committed decision reads as a conflict.
        context_hash = (
            canonical_hash(context) if claims is None else _claimed_hash(claims, "context_hash")
        )
        existing = event_index.get(event_id)
        if existing is not None:
            if (
                existing["receipt"].get("context_hash") == context_hash
                and existing["receipt"].get("event_hash") == canonical_hash(event)
                and existing["receipt"].get("plan_hash") == canonical_hash(after)
            ):
                return {
                    "status": "passed",
                    "idempotent_replay": True,
                    "plan_id": before["plan_id"],
                    "current_version": before["version"],
                    "event_count": doctor["event_count"],
                    "validation": {"status": "passed", "errors": [], "warnings": []},
                    "policy": "private_repo_external_current_state",
                }
            raise StateStoreError("event_id already exists with different content")

        # After the replay answer and before anything is judged against the head: a
        # decision already committed is a finished write whatever the head has become
        # since, while a decision still to be made has to meet the plan it was confirmed
        # against. Both this and the version check below read `before`, which was read
        # inside this lock, so neither can be overtaken between the read and the write.
        if claims is not None:
            _refuse_when_prepared_against_another_plan(before, claims)

        if event.get("plan_version_before") != before.get("version"):
            raise StateStoreError("DecisionEvent before version is not the current PlanState")
        validation = validate_bundle(context, before, after, event)
        if validation["status"] != "passed":
            raise StateStoreError("decision bundle failed validation", details=validation)
        changed = canonical_hash(before) != canonical_hash(after)
        expected_version = before["version"] + (1 if changed else 0)
        if after.get("version") != expected_version:
            raise StateStoreError("PlanState version does not match exact change")

        # Every check above has passed, so the write below is certain to happen -- the
        # first (and only) point a snapshot is worth taking. Any earlier and an idempotent
        # replay or a validation failure, neither of which writes anything, would trigger
        # one for nothing.
        if doctor["writer_contract_version"] < WRITER_CONTRACT_VERSION:
            snapshot = _snapshot(
                root,
                reason=f"writer-contract-{doctor['writer_contract_version']}-to-{WRITER_CONTRACT_VERSION}",
            )

        manifest = _read_object(root / "store.json")
        sequence = manifest["current_sequence"] + 1
        commit_name, receipt = _write_commit(
            root,
            sequence=sequence,
            plan=after,
            event=event,
            context_hash=context_hash,
            confirmed_delivery=confirmed_delivery,
        )
        updated_manifest = _manifest(
            plan_id=after["plan_id"],
            sequence=sequence,
            version=after["version"],
            commit_name=commit_name,
            created_at=manifest["created_at"],
            updated_at=receipt["created_at"],
        )
        _atomic_json(root / "store.json", updated_manifest)
    result = {
        "status": "passed",
        "idempotent_replay": False,
        "plan_id": after["plan_id"],
        "current_version": after["version"],
        "event_count": sequence - 1,
        "validation": validation,
        "policy": "private_repo_external_current_state",
    }
    if snapshot is not None:
        result["writer_contract_snapshot"] = snapshot["snapshot_dir"]
    return result


def apply_delivery_observations(
    state_dir: Path | str,
    *,
    observations: list[dict[str, Any]],
    attempt_id: str | None = None,
) -> dict[str, Any]:
    """Atomically append one verified Intervals delivery set to current state.

    ``attempt_id`` is the reservation this delivery opened before its first provider
    write. Passing it is what distinguishes "the delivery that is in flight is now
    recording its own result" from "something else is trying to change state while a
    delivery is in flight", which is refused.
    """
    required = {
        "plan_id",
        "plan_version",
        "session_id",
        "session_content_hash",
        "external_id",
        "proposal_hash",
        "readback_hash",
        "verified_at",
    }
    if not isinstance(observations, list) or not observations:
        raise StateStoreError("delivery observations must contain at least one verified item")
    for index, observation in enumerate(observations):
        if not isinstance(observation, dict) or set(observation) != required:
            observed = set(observation) if isinstance(observation, dict) else set()
            raise StateStoreError(
                f"delivery observation {index} fields do not match the exact contract",
                details={
                    "missing": sorted(required - observed),
                    "extra": sorted(observed - required),
                },
            )
        for field in required - {"plan_version"}:
            if not isinstance(observation.get(field), str) or not observation[field].strip():
                raise StateStoreError(
                    f"delivery observation {index} {field} must be a non-empty string"
                )
        version = observation.get("plan_version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise StateStoreError(
                f"delivery observation {index} plan_version must be a positive integer"
            )
    ordered_observations = sorted(observations, key=lambda item: item["session_id"])
    session_ids = [observation["session_id"] for observation in ordered_observations]
    external_ids = [observation["external_id"] for observation in ordered_observations]
    if len(session_ids) != len(set(session_ids)):
        raise StateStoreError("delivery observations must bind unique session_id values")
    if len(external_ids) != len(set(external_ids)):
        raise StateStoreError("delivery observations must bind unique Intervals event ids")
    plan_versions = {observation["plan_version"] for observation in ordered_observations}
    if len(plan_versions) != 1:
        raise StateStoreError("delivery observations must bind one exact PlanState version")

    observation_context_hash = canonical_hash(
        {"delivery_observations": ordered_observations}
    )

    root = _state_root(state_dir)
    if not root.is_dir():
        raise StateStoreError("state directory does not exist; run init-store first")
    snapshot: dict[str, Any] | None = None
    with _exclusive_lock(root, operation="recording a delivery"):
        _refuse_when_handed_off(root, "recording a delivery")
        doctor, before, event_index = _inspect_store(root, ignore_lock=True)
        if doctor["status"] != "passed" or before is None:
            raise StateStoreError(_doctor_failure_message(doctor), details=doctor)
        in_flight = _read_delivery_attempt(root)
        if in_flight is not None and in_flight.get("attempt_id") != attempt_id:
            raise StateStoreError(
                _delivery_attempt_conflict_message(in_flight), details=in_flight
            )

        existing_delivery = next(
            (
                item
                for item in event_index.values()
                if item["event"].get("reason_codes") == ["delivery_verified"]
                and item["receipt"].get("context_hash") == observation_context_hash
            ),
            None,
        )
        if existing_delivery is not None:
            recorded_sessions = _sessions_by_id(existing_delivery["plan"])
            recorded_matches = True
            for observation in ordered_observations:
                recorded_session = recorded_sessions.get(observation["session_id"]) or {}
                recorded_execution = recorded_session.get("execution") or {}
                if (
                    recorded_execution.get("delivery_state") != "intervals_accepted"
                    or recorded_execution.get("external_id") != observation["external_id"]
                ):
                    recorded_matches = False
                    break
            if recorded_matches:
                return {
                    "status": "passed",
                    "idempotent_replay": True,
                    "plan_id": before["plan_id"],
                    "current_version": before["version"],
                    "event_count": doctor["event_count"],
                    "session_ids": session_ids,
                    "delivery_state": "intervals_accepted",
                    "external_ids": external_ids,
                    "policy": "verified_intervals_delivery",
                }
            raise StateStoreError("delivery receipt already exists with conflicting state")

        if any(
            observation["plan_id"] != before.get("plan_id")
            for observation in ordered_observations
        ):
            raise StateStoreError("delivery observation plan_id is not the current plan")
        expected_version = next(iter(plan_versions))
        if before.get("version") != expected_version:
            raise StateStoreError(
                "delivery observation PlanState version is stale; refusing state advancement"
            )

        sessions = _sessions_by_id(before)
        pending: list[dict[str, Any]] = []
        for observation in ordered_observations:
            session = sessions.get(observation["session_id"])
            if session is None:
                raise StateStoreError("delivery observation session_id is not in the current week")
            if delivery_session_content_hash(session) != observation["session_content_hash"]:
                raise StateStoreError(
                    f"session {observation['session_id']} changed after delivery verification; "
                    "refusing state advancement"
                )
            execution = (
                session.get("execution") if isinstance(session.get("execution"), dict) else {}
            )
            if (
                execution.get("delivery_state") != "not_published"
                or execution.get("external_id") is not None
            ):
                raise StateStoreError(
                    f"session {observation['session_id']} delivery state conflicts with the verified observation"
                )
            pending.append(observation)

        after = copy.deepcopy(before)
        after_sessions = _sessions_by_id(after)
        for observation in pending:
            after_session = after_sessions[observation["session_id"]]
            after_session["execution"]["external_id"] = observation["external_id"]
            after_session["execution"]["delivery_state"] = "intervals_accepted"
            if (
                after_session["execution"].get("superseded_external_id")
                == observation["external_id"]
            ):
                after_session["execution"].pop("superseded_external_id")
        after["version"] = before["version"] + 1
        event_identity = {
            "plan_id": before["plan_id"],
            "deliveries": [
                {
                    "session_id": observation["session_id"],
                    "external_id": observation["external_id"],
                    "proposal_hash": observation["proposal_hash"],
                    "session_content_hash": observation["session_content_hash"],
                }
                for observation in pending
            ],
        }
        changed_session_ids = [observation["session_id"] for observation in pending]
        event = {
            "schema_version": "1.0",
            "event_id": f"delivery-{canonical_hash(event_identity)[:24]}",
            "mode": "record_delivery",
            "plan_id": before["plan_id"],
            "plan_version_before": before["version"],
            "plan_version_after": after["version"],
            "action": "record",
            "session_id": changed_session_ids[0] if len(changed_session_ids) == 1 else None,
            "inputs_used": [
                "approved delivery proposal",
                "Intervals.icu event read-back",
            ],
            "evidence": [
                item
                for observation in pending
                for item in (
                    {
                        "field": f"week.sessions.{observation['session_id']}.execution.external_id",
                        "observation": observation["external_id"],
                    },
                    {
                        "field": f"delivery.{observation['session_id']}.readback_hash",
                        "observation": observation["readback_hash"],
                    },
                    {
                        "field": f"delivery.{observation['session_id']}.proposal_hash",
                        "observation": observation["proposal_hash"],
                    },
                )
            ],
            "unknowns": [],
            "reason_codes": ["delivery_verified"],
            "change": {
                "before": "No verified Intervals delivery was recorded.",
                "after": "Intervals accepted every workout and each exact read-back matched.",
                "summary": f"Recorded verified delivery for {', '.join(changed_session_ids)}.",
            },
            "goal_effect": {
                "week": "Training prescription unchanged; delivery is now observable.",
                "cycle": "No effect on the 28-day direction.",
            },
            "next_review_condition": "Revisit the session after its actual activity is available.",
            "created_at": max(observation["verified_at"] for observation in pending),
        }
        plan_report = validate_plan_state(after)
        event_report = validate_decision_event(event)
        transition_errors = _delivery_transition_errors(before, after, event)
        validation = {
            "status": "passed" if not (plan_report["errors"] or event_report["errors"] or transition_errors) else "blocked",
            "errors": [
                *(f"after: {error}" for error in plan_report["errors"]),
                *(f"event: {error}" for error in event_report["errors"]),
                *transition_errors,
            ],
            "warnings": [
                *(f"after: {warning}" for warning in plan_report["warnings"]),
                *(f"event: {warning}" for warning in event_report["warnings"]),
            ],
        }
        if validation["status"] != "passed":
            raise StateStoreError("delivery observation failed validation", details=validation)

        # See the identical comment in apply_decision: everything above has to pass
        # before a write is certain, so this is the one place to take it.
        if doctor["writer_contract_version"] < WRITER_CONTRACT_VERSION:
            snapshot = _snapshot(
                root,
                reason=f"writer-contract-{doctor['writer_contract_version']}-to-{WRITER_CONTRACT_VERSION}",
            )

        manifest = _read_object(root / "store.json")
        sequence = manifest["current_sequence"] + 1
        commit_name, receipt = _write_commit(
            root,
            sequence=sequence,
            plan=after,
            event=event,
            context_hash=observation_context_hash,
        )
        updated_manifest = _manifest(
            plan_id=after["plan_id"],
            sequence=sequence,
            version=after["version"],
            commit_name=commit_name,
            created_at=manifest["created_at"],
            updated_at=receipt["created_at"],
        )
        _atomic_json(root / "store.json", updated_manifest)
    result = {
        "status": "passed",
        "idempotent_replay": False,
        "plan_id": after["plan_id"],
        "current_version": after["version"],
        "event_count": sequence - 1,
        "event_id": event["event_id"],
        "session_ids": changed_session_ids,
        "delivery_state": "intervals_accepted",
        "external_ids": [observation["external_id"] for observation in pending],
        "validation": validation,
        "policy": "verified_intervals_delivery",
    }
    if snapshot is not None:
        result["writer_contract_snapshot"] = snapshot["snapshot_dir"]
    return result


def _withdrawal_transition_errors(
    before: dict[str, Any],
    after: dict[str, Any],
    event: dict[str, Any],
) -> list[str]:
    """Fence the one mutation a verified withdrawal may record.

    A withdrawal removes a provider event the plan had already stopped describing. The
    only thing it may change in PlanState is the record of that outstanding event; it
    cannot touch delivery state, the plan, or anything else. Nothing here writes to
    Intervals: by the time this runs, the event is already verified gone.
    """
    errors: list[str] = []
    if event.get("mode") != "record_delivery" or event.get("action") != "record":
        errors.append("withdrawal event requires mode record_delivery and action record")
    if event.get("reason_codes") != ["delivery_withdrawn"]:
        errors.append("withdrawal event requires only reason code delivery_withdrawn")
    if before.get("plan_id") != after.get("plan_id") or event.get("plan_id") != before.get("plan_id"):
        errors.append("withdrawal event must preserve and bind plan_id")
    if event.get("plan_version_before") != before.get("version"):
        errors.append("withdrawal event before version mismatch")
    if event.get("plan_version_after") != after.get("version"):
        errors.append("withdrawal event after version mismatch")
    if after.get("version") != before.get("version", 0) + 1:
        errors.append("withdrawal event must increment PlanState version exactly once")

    for field in ("schema_version", "status", "goal", "cycle", "athlete_baseline"):
        if before.get(field) != after.get(field):
            errors.append(f"withdrawal event must not change {field}")
    before_sessions = _sessions_by_id(before)
    after_sessions = _sessions_by_id(after)
    if set(before_sessions) != set(after_sessions):
        errors.append("withdrawal event must preserve the weekly session set")
        return errors
    changed = [
        candidate
        for candidate in before_sessions
        if before_sessions[candidate] != after_sessions[candidate]
    ]
    if not changed:
        errors.append("withdrawal event must change at least one session")
        return errors
    for changed_id in changed:
        before_execution = before_sessions[changed_id].get("execution") or {}
        after_execution = after_sessions[changed_id].get("execution") or {}
        for field in set(before_sessions[changed_id]) | set(after_sessions[changed_id]):
            if field != "execution" and before_sessions[changed_id].get(field) != after_sessions[
                changed_id
            ].get(field):
                errors.append(f"withdrawal event must not change session field {field}")
        if not before_execution.get("superseded_external_id"):
            errors.append(
                f"withdrawal for {changed_id} must start from a recorded superseded event"
            )
        expected_execution = {
            key: value
            for key, value in before_execution.items()
            if key != "superseded_external_id"
        }
        if after_execution != expected_execution:
            errors.append(
                f"withdrawal event may only clear superseded_external_id for {changed_id}"
            )
    return errors


def apply_delivery_withdrawals(
    state_dir: Path | str,
    *,
    withdrawals: list[dict[str, Any]],
    attempt_id: str | None = None,
) -> dict[str, Any]:
    """Record that a superseded Intervals event is verified gone from the calendar."""
    required = {
        "plan_id",
        "plan_version",
        "session_id",
        "withdrawn_external_id",
        "owned_external_id",
        "verified_at",
    }
    if not isinstance(withdrawals, list) or not withdrawals:
        raise StateStoreError("delivery withdrawals must contain at least one verified item")
    for index, withdrawal in enumerate(withdrawals):
        if not isinstance(withdrawal, dict) or set(withdrawal) != required:
            observed = set(withdrawal) if isinstance(withdrawal, dict) else set()
            raise StateStoreError(
                f"delivery withdrawal {index} fields do not match the exact contract",
                details={
                    "missing": sorted(required - observed),
                    "extra": sorted(observed - required),
                },
            )
        for field in required - {"plan_version"}:
            if not isinstance(withdrawal.get(field), str) or not withdrawal[field].strip():
                raise StateStoreError(
                    f"delivery withdrawal {index} {field} must be a non-empty string"
                )
        version = withdrawal.get("plan_version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise StateStoreError(
                f"delivery withdrawal {index} plan_version must be a positive integer"
            )
    ordered = sorted(withdrawals, key=lambda item: item["session_id"])
    session_ids = [withdrawal["session_id"] for withdrawal in ordered]
    if len(session_ids) != len(set(session_ids)):
        raise StateStoreError("delivery withdrawals must bind unique session_id values")
    if len({withdrawal["plan_version"] for withdrawal in ordered}) != 1:
        raise StateStoreError("delivery withdrawals must bind one exact PlanState version")
    withdrawal_context_hash = canonical_hash({"delivery_withdrawals": ordered})

    root = _state_root(state_dir)
    if not root.is_dir():
        raise StateStoreError("state directory does not exist; run init-store first")
    snapshot: dict[str, Any] | None = None
    with _exclusive_lock(root, operation="recording a withdrawal"):
        _refuse_when_handed_off(root, "recording a withdrawal")
        doctor, before, event_index = _inspect_store(root, ignore_lock=True)
        if doctor["status"] != "passed" or before is None:
            raise StateStoreError(_doctor_failure_message(doctor), details=doctor)
        in_flight = _read_delivery_attempt(root)
        if in_flight is not None and in_flight.get("attempt_id") != attempt_id:
            raise StateStoreError(
                _delivery_attempt_conflict_message(in_flight), details=in_flight
            )
        existing = next(
            (
                item
                for item in event_index.values()
                if item["event"].get("reason_codes") == ["delivery_withdrawn"]
                and item["receipt"].get("context_hash") == withdrawal_context_hash
            ),
            None,
        )
        if existing is not None:
            return {
                "status": "passed",
                "idempotent_replay": True,
                "plan_id": before["plan_id"],
                "current_version": before["version"],
                "event_count": doctor["event_count"],
                "session_ids": session_ids,
                "withdrawn_external_ids": [
                    withdrawal["withdrawn_external_id"] for withdrawal in ordered
                ],
                "policy": "verified_intervals_withdrawal",
            }
        if any(withdrawal["plan_id"] != before.get("plan_id") for withdrawal in ordered):
            raise StateStoreError("delivery withdrawal plan_id is not the current plan")
        if before.get("version") != ordered[0]["plan_version"]:
            raise StateStoreError(
                "delivery withdrawal PlanState version is stale; refusing state advancement"
            )

        sessions = _sessions_by_id(before)
        for withdrawal in ordered:
            session = sessions.get(withdrawal["session_id"])
            if session is None:
                raise StateStoreError("delivery withdrawal session_id is not in the current week")
            execution = session.get("execution") if isinstance(session.get("execution"), dict) else {}
            if execution.get("superseded_external_id") != withdrawal["withdrawn_external_id"]:
                raise StateStoreError(
                    f"session {withdrawal['session_id']} does not hold "
                    f"{withdrawal['withdrawn_external_id']} as a superseded event"
                )

        after = copy.deepcopy(before)
        after_sessions = _sessions_by_id(after)
        for withdrawal in ordered:
            after_sessions[withdrawal["session_id"]]["execution"].pop(
                "superseded_external_id", None
            )
        after["version"] = before["version"] + 1
        event = {
            "schema_version": "1.0",
            "event_id": "withdrawal-" + canonical_hash(
                {
                    "plan_id": before["plan_id"],
                    "withdrawals": [
                        {
                            "session_id": withdrawal["session_id"],
                            "withdrawn_external_id": withdrawal["withdrawn_external_id"],
                        }
                        for withdrawal in ordered
                    ],
                }
            )[:24],
            "mode": "record_delivery",
            "plan_id": before["plan_id"],
            "plan_version_before": before["version"],
            "plan_version_after": after["version"],
            "action": "record",
            "session_id": session_ids[0] if len(session_ids) == 1 else None,
            "inputs_used": [
                "confirmed withdrawal proposal",
                "Intervals.icu event absence read-back",
            ],
            "evidence": [
                {
                    "field": f"delivery.{withdrawal['session_id']}.withdrawn_external_id",
                    "observation": withdrawal["withdrawn_external_id"],
                }
                for withdrawal in ordered
            ],
            "unknowns": [],
            "reason_codes": ["delivery_withdrawn"],
            "change": {
                "before": "A superseded Intervals event was still on the calendar.",
                "after": "The superseded event is gone and the calendar matches the plan.",
                "summary": f"Withdrew the superseded delivery for {', '.join(session_ids)}.",
            },
            "goal_effect": {
                "week": "Training prescription unchanged; the calendar now matches it.",
                "cycle": "No effect on the 28-day direction.",
            },
            "next_review_condition": "Deliver the current content for this session when it is ready.",
            "created_at": max(withdrawal["verified_at"] for withdrawal in ordered),
        }
        plan_report = validate_plan_state(after)
        event_report = validate_decision_event(event)
        transition_errors = _withdrawal_transition_errors(before, after, event)
        validation = {
            "status": "passed"
            if not (plan_report["errors"] or event_report["errors"] or transition_errors)
            else "blocked",
            "errors": [
                *(f"after: {error}" for error in plan_report["errors"]),
                *(f"event: {error}" for error in event_report["errors"]),
                *transition_errors,
            ],
            "warnings": [
                *(f"after: {warning}" for warning in plan_report["warnings"]),
                *(f"event: {warning}" for warning in event_report["warnings"]),
            ],
        }
        if validation["status"] != "passed":
            raise StateStoreError("delivery withdrawal failed validation", details=validation)

        if doctor["writer_contract_version"] < WRITER_CONTRACT_VERSION:
            snapshot = _snapshot(
                root,
                reason=f"writer-contract-{doctor['writer_contract_version']}-to-{WRITER_CONTRACT_VERSION}",
            )
        manifest = _read_object(root / "store.json")
        sequence = manifest["current_sequence"] + 1
        commit_name, receipt = _write_commit(
            root,
            sequence=sequence,
            plan=after,
            event=event,
            context_hash=withdrawal_context_hash,
        )
        _atomic_json(
            root / "store.json",
            _manifest(
                plan_id=after["plan_id"],
                sequence=sequence,
                version=after["version"],
                commit_name=commit_name,
                created_at=manifest["created_at"],
                updated_at=receipt["created_at"],
            ),
        )
    result = {
        "status": "passed",
        "idempotent_replay": False,
        "plan_id": after["plan_id"],
        "current_version": after["version"],
        "event_count": sequence - 1,
        "event_id": event["event_id"],
        "session_ids": session_ids,
        "withdrawn_external_ids": [
            withdrawal["withdrawn_external_id"] for withdrawal in ordered
        ],
        "validation": validation,
        "policy": "verified_intervals_withdrawal",
    }
    if snapshot is not None:
        result["writer_contract_snapshot"] = snapshot["snapshot_dir"]
    return result


def set_baseline(
    state_dir: Path | str,
    *,
    context: dict[str, Any],
    baseline: dict[str, Any],
    event: dict[str, Any],
) -> dict[str, Any]:
    """Persist a new `athlete_baseline` into the current PlanState.

    This is a thin convenience wrapper around `apply_decision`, not a second
    persistence path: it only relieves the caller from re-copying every unrelated
    session verbatim just to change one athlete-level field. It reads the current
    PlanState, replaces `athlete_baseline`, lets the same version-diff rule every
    other change uses decide whether the version bumps, and then commits through
    `apply_decision` so idempotent replay and stale-version blocking behave exactly
    as they do for any other decision. No new stored object is introduced; the
    baseline lives inside PlanState like everything else in the store.

    Deliberately not gated on the event's mode (issue #32). Judging whether the
    baseline still describes the athlete happens wherever a prescription is being
    anchored to it -- a week change or a cycle review -- so the event carries
    whatever mode that conversation was already in, and `apply_decision` holds it
    to the same mode/action rules as any other decision. An earlier version
    required `plan_cycle` here, which forced a week plan that found its anchor
    stale to fake a cycle event just to move one number.
    """
    status = status_store(state_dir)
    before = status["current_plan"]
    after = copy.deepcopy(before)
    after["athlete_baseline"] = baseline
    changed = canonical_hash(before) != canonical_hash(after)
    after["version"] = before["version"] + (1 if changed else 0)
    return apply_decision(state_dir, context=context, after=after, event=event)
