"""Which private state store belongs to which provider athlete -- and nothing else.

A gateway serving more than one athlete needs exactly one fact the single-user CLI never
needed: given a live provider token, whose store may this request touch. That fact needs
four rows, so this module has four tables for it and no framework around them:

- ``owners``: the product's own opaque owner ids. An owner id is a UUID and never carries
  provider meaning, so a provider that changes its athlete-id format cannot rename a
  store directory.
- ``provider_identities``: ``(provider, provider_athlete_id) -> owner_id``. Stable across
  re-authorization, which is what makes "the same athlete comes back tomorrow" resolve to
  the same store instead of a fresh empty one.
- ``token_fingerprints``: ``HMAC(access_token) -> owner_id``. The plaintext token is never
  written, logged, or returned; the fingerprint is the only stored form, and it is keyed
  so a stolen database still cannot be brute-forced back into tokens.
- ``token_scopes``: the normalized scope names returned for that fingerprint at exchange.
  They are a historical observation, not proof that the provider will still accept a token.

Two more tables sit beside those four without being identity facts. ``owner_revocations``
records the instant an athlete signed every client out, which is a fact about a decision
rather than about who they are.

The sixth is here for a reason that is neither: deletion. ``activity_days`` counts
authenticated tool calls per owner per UTC day, which is how the operator answers "how
many people use this, and how often" without a third-party analytics service or a second
identifier. It is here, and not in a file of its own, because it is keyed by owner id:
erasing an account has to erase it too, and in the same transaction as the rows above
rather than in a second step somebody has to remember.
It stores no request body, no address, no client string, and no timestamp finer than a
date -- a count and a day is the whole of what usage reporting needs.

Intervals.icu issues no refresh tokens: re-authorizing mints a new access token, and the
provider keeps earlier tokens valid alongside it (multiple access tokens per app since
late 2023). ``record_token_fingerprint`` records each one beside the others, so an owner's
live connections are exactly the ones the provider still accepts. An athlete who connects
this product twice -- one agent entry, one MCP client -- has two working connections, not
whichever they authorized last.

This is not a credential vault and not an account system. There are no passwords, no
sessions, no roles, and no second provider abstraction waiting to be filled in.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


_CONNECT_TIMEOUT_SECONDS = 10

# `client_disclosures` is the one identity table an athlete can own rows in that a
# *previous* release does not know to clear. Every other table here arrived with the
# `delete_owner_identity` that clears it; this one arrived in 1.4.3, and rolling a
# deployment back to 1.4.2 leaves a delete that reaches `owners` while these rows still
# reference it -- `FOREIGN KEY constraint failed`, and the athlete cannot delete their
# account until the deployment moves forward again. `ON DELETE CASCADE` moves that
# clearing into the schema, where a release that has never heard of the table still
# performs it. Held as one string because the migration below has to build the same
# table under another name (issue #409, follow-up review of PR #411).
_CLIENT_DISCLOSURES_DDL = """
    CREATE TABLE IF NOT EXISTS {table} (
        owner_id TEXT NOT NULL REFERENCES owners(owner_id) ON DELETE CASCADE,
        origin TEXT NOT NULL,
        disclosed_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, origin)
    )
    """


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS owners (
        owner_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS provider_identities (
        provider TEXT NOT NULL,
        provider_athlete_id TEXT NOT NULL,
        owner_id TEXT NOT NULL REFERENCES owners(owner_id),
        created_at TEXT NOT NULL,
        PRIMARY KEY (provider, provider_athlete_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS token_fingerprints (
        fingerprint TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL REFERENCES owners(owner_id),
        provider TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS token_scopes (
        fingerprint TEXT PRIMARY KEY REFERENCES token_fingerprints(fingerprint),
        scope_names_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS activity_days (
        owner_id TEXT NOT NULL REFERENCES owners(owner_id),
        day TEXT NOT NULL,
        tool TEXT NOT NULL,
        calls INTEGER NOT NULL,
        PRIMARY KEY (owner_id, day, tool)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS owner_revocations (
        owner_id TEXT PRIMARY KEY REFERENCES owners(owner_id),
        revoked_after INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS entry_origins (
        owner_id TEXT NOT NULL REFERENCES owners(owner_id),
        origin TEXT NOT NULL,
        first_seen_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, origin)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS spent_authorization_codes (
        fingerprint TEXT PRIMARY KEY,
        expires_at INTEGER NOT NULL
    )
    """,
    _CLIENT_DISCLOSURES_DDL.format(table="client_disclosures"),
    """
    CREATE TABLE IF NOT EXISTS call_outcomes (
        owner_id TEXT NOT NULL REFERENCES owners(owner_id),
        day TEXT NOT NULL,
        tool TEXT NOT NULL,
        outcome TEXT NOT NULL,
        refusal TEXT NOT NULL,
        calls INTEGER NOT NULL,
        PRIMARY KEY (owner_id, day, tool, outcome, refusal)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS watch_pairings (
        code_fingerprint TEXT PRIMARY KEY,
        secret_fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        owner_id TEXT REFERENCES owners(owner_id) ON DELETE CASCADE,
        claimed_at TEXT,
        account_label TEXT,
        consumed_at TEXT
    )
    """,
    # The sweep in `start_watch_pairing` deletes by expiry on every code request; without
    # this it would scan the whole table while holding the registry's write lock.
    "CREATE INDEX IF NOT EXISTS watch_pairings_expiry ON watch_pairings (expires_at)",
    """
    CREATE TABLE IF NOT EXISTS watch_devices (
        credential_fingerprint TEXT PRIMARY KEY,
        owner_id TEXT NOT NULL REFERENCES owners(owner_id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL,
        account_label TEXT,
        pairing_fingerprint TEXT
    )
    """,
)

ACCEPTED = "accepted"
REFUSED = "refused"

# The two words `call_outcomes` rows were filed under, and the label a code outside the
# gateway's own set was reduced to. Nothing writes those rows any more (see "usage
# counters, and why there are none" below); these are kept because `activity_report`
# still reads the rows written before 1.4.3, and a reader that cannot spell the values
# cannot read them.
OTHER_REFUSAL = "other"


class IdentityError(RuntimeError):
    """An identity-registry operation was blocked."""


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IdentityError(f"{field} must be a non-empty string")
    return value


def token_fingerprint(access_token: str, *, hmac_key: bytes) -> str:
    """Return the keyed, one-way handle this registry stores instead of a token.

    HMAC rather than a plain digest on purpose: access tokens are drawn from a space small
    enough that an unkeyed hash of a leaked database is a lookup table away from the
    tokens themselves. The key lives only in the server process environment, never here.
    """
    _text(access_token, "access token")
    if not isinstance(hmac_key, (bytes, bytearray)) or not bytes(hmac_key):
        raise IdentityError("token fingerprint key must be non-empty bytes")
    return hmac.new(bytes(hmac_key), access_token.encode("utf-8"), hashlib.sha256).hexdigest()


@contextmanager
def _connect(db_path: Path | str, *, create: bool) -> Iterator[sqlite3.Connection]:
    """Open the registry, creating the file 0600 and the schema only when asked.

    ``create=False`` is what a read path uses: ``sqlite3.connect`` happily creates an
    empty database for a missing file, which would turn "this token is unknown" into a
    brand-new registry silently appearing on disk.
    """
    path = Path(db_path)
    if not path.exists():
        if not create:
            raise FileNotFoundError(path)
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        # Create the file before sqlite does, so it is never briefly world-readable.
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    connection = sqlite3.connect(path, timeout=_CONNECT_TIMEOUT_SECONDS, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if create:
            for statement in _SCHEMA_STATEMENTS:
                connection.execute(statement)
            _cascade_client_disclosures(connection)
        yield connection
    finally:
        connection.close()


def _cascade_client_disclosures(connection: sqlite3.Connection) -> None:
    """Give an existing ``client_disclosures`` the cascade its first shape did not have.

    ``CREATE TABLE IF NOT EXISTS`` changes nothing about a table that already exists, so
    a registry written by a build of 1.4.3 before this fix -- or by any deployment that
    ran the first shape -- still holds rows that block ``DELETE FROM owners``. Only
    SQLite's rebuild answers a changed constraint: copy into a table with the right one,
    drop, rename. The check in front of it is a string test on the stored DDL, so the
    ordinary case is one read of ``sqlite_master`` and no write at all.

    Foreign keys are disabled for the rebuild, per SQLite's own procedure for this kind
    of schema change: the copy would otherwise be checked against a parent table the
    ``DROP`` is about to reshape. They are restored in ``finally``, on the connection
    this call was handed, before it is used for anything else.

    The copy is filtered to owners that still exist. Nothing should ever have written a
    row for one that does not, but foreign keys are off for the length of the rebuild,
    and a table whose whole purpose is to satisfy its own constraint should not be
    rebuilt carrying a row that violates it. A row belonging to a deleted owner is
    already unreachable -- the athlete it named is gone -- so dropping it loses nothing
    an athlete could be told twice about.

    Two steps of that procedure are deliberately absent, because this table has nothing
    for them to act on: there are no indexes on it beyond the primary key's own, which
    the ``CREATE`` above recreates, and the registry holds no view or trigger that names
    it. **Adding either to this table means adding it here.**

    A rebuild that fails leaves the original table: the whole of it is one transaction,
    and the release it is fixing is one an operator may still be rolling back.
    """
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'client_disclosures'"
    ).fetchone()
    if row is None or "ON DELETE CASCADE" in str(row[0] or ""):
        return
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute(
                _CLIENT_DISCLOSURES_DDL.format(table="client_disclosures_cascading")
            )
            connection.execute(
                "INSERT OR IGNORE INTO client_disclosures_cascading"
                " (owner_id, origin, disclosed_at)"
                " SELECT owner_id, origin, disclosed_at FROM client_disclosures"
                " WHERE owner_id IN (SELECT owner_id FROM owners)"
            )
            connection.execute("DROP TABLE client_disclosures")
            connection.execute(
                "ALTER TABLE client_disclosures_cascading RENAME TO client_disclosures"
            )
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        connection.execute("COMMIT")
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


@contextmanager
def _write_transaction(db_path: Path | str) -> Iterator[sqlite3.Connection]:
    """One serialized write. ``BEGIN IMMEDIATE`` takes the write lock before reading, so a
    concurrent request cannot mint a second owner for the same athlete."""
    with _connect(db_path, create=True) as connection:
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        connection.execute("COMMIT")


def ensure_registry(db_path: Path | str) -> None:
    """Open the registry, creating the file and schema when either is missing, then close.

    A gateway process calls this once at startup, before it binds a socket, so a state
    root mounted for the first time -- or one whose ``identity.db`` was lost -- fails
    startup with a clear reason instead of first surfacing as a 500 on somebody's sign-in.
    Reuses exactly the ``create=True`` path ``_write_transaction`` already takes on every
    write (see above); this just opens it once with nothing to write.
    """
    try:
        with _connect(db_path, create=True):
            pass
    except OSError as exc:
        # `strerror`, not `str(exc)`: the latter interpolates the full path, and the
        # caller of this function never echoes a configured value back either.
        raise IdentityError(f"identity registry is unusable: {exc.strerror or exc}") from exc
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry is unusable: {exc}") from exc


def spend_authorization_code(
    db_path: Path | str, fingerprint: str, *, expires_at: int, now: int
) -> bool:
    """Claim one authorization code. ``True`` the first time, ``False`` every time after.

    An OAuth authorization code is a one-time credential, and a stateless server cannot
    say a code was already redeemed by looking at the code (issue #284). This is the
    smallest thing that can: one row, claimed inside the ``BEGIN IMMEDIATE`` transaction
    every other write here uses, so two redemptions arriving together resolve to exactly
    one winner rather than two tokens.

    ``fingerprint`` is the keyed one-way handle of the code, never the code -- the same
    construction ``token_fingerprint`` uses for provider credentials, and for the same
    reason. Nothing recoverable is stored: not the code, not the provider token sealed
    inside it, not the PKCE verifier. A reader of this table learns only that some code
    was spent and when it stopped mattering.

    ``expires_at`` is when the row may be dropped: a spent code only has to be remembered
    for as long as it could still be presented. Expired rows are swept on the way past, so
    the table stays the size of the last minute of traffic rather than growing forever,
    and no separate reaper has to exist for it.
    """
    fingerprint = _text(fingerprint, "authorization code fingerprint")
    try:
        with _write_transaction(db_path) as connection:
            connection.execute(
                "DELETE FROM spent_authorization_codes WHERE expires_at <= ?", (int(now),)
            )
            try:
                connection.execute(
                    "INSERT INTO spent_authorization_codes (fingerprint, expires_at)"
                    " VALUES (?, ?)",
                    (fingerprint, int(expires_at)),
                )
            except sqlite3.IntegrityError:
                # The primary key already holds it: this code was redeemed before.
                return False
            return True
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def lookup_or_create_owner(db_path: Path | str, provider: str, provider_athlete_id: str) -> str:
    """Return the owner id for one provider athlete, creating it on first sight.

    Idempotent by construction: the same ``(provider, provider_athlete_id)`` always
    resolves to the same owner id, which is what keeps a re-authorizing athlete on their
    existing store instead of an empty new one.
    """
    provider = _text(provider, "provider")
    provider_athlete_id = _text(provider_athlete_id, "provider athlete id")
    try:
        with _write_transaction(db_path) as connection:
            row = connection.execute(
                "SELECT owner_id FROM provider_identities WHERE provider = ? AND provider_athlete_id = ?",
                (provider, provider_athlete_id),
            ).fetchone()
            if row is not None:
                return str(row[0])
            owner_id = str(uuid.uuid4())
            created_at = _utc_now()
            connection.execute(
                "INSERT INTO owners (owner_id, created_at) VALUES (?, ?)",
                (owner_id, created_at),
            )
            connection.execute(
                "INSERT INTO provider_identities (provider, provider_athlete_id, owner_id, created_at)"
                " VALUES (?, ?, ?, ?)",
                (provider, provider_athlete_id, owner_id, created_at),
            )
            return owner_id
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def record_token_fingerprint(
    db_path: Path | str,
    fingerprint: str,
    owner_id: str,
    provider: str,
    *,
    scope_names: tuple[str, ...] | None = None,
) -> None:
    """Add one fingerprint to the owner's live connections for that provider.

    Per-entry rather than one-at-a-time: an owner's earlier fingerprints are left in
    place, because Intervals leaves the tokens behind them working and a registry that
    forgot them would log the athlete out of one entry every time they connected another.
    Two clients therefore hold two tokens, both resolving to the same store.

    Recording the same fingerprint twice is idempotent. Its scope row is replaced rather
    than inserted beside itself, and is cleared first so the fingerprint row can be
    rewritten without a foreign key pointing at the version being replaced.
    """
    fingerprint = _text(fingerprint, "fingerprint")
    owner_id = _text(owner_id, "owner_id")
    provider = _text(provider, "provider")
    try:
        with _write_transaction(db_path) as connection:
            known = connection.execute(
                "SELECT 1 FROM owners WHERE owner_id = ?", (owner_id,)
            ).fetchone()
            if known is None:
                raise IdentityError("cannot record a fingerprint for an unknown owner")
            connection.execute(
                "DELETE FROM token_scopes WHERE fingerprint = ?", (fingerprint,)
            )
            connection.execute(
                "INSERT OR REPLACE INTO token_fingerprints (fingerprint, owner_id, provider, created_at)"
                " VALUES (?, ?, ?, ?)",
                (fingerprint, owner_id, provider, _utc_now()),
            )
            if scope_names is not None:
                connection.execute(
                    "INSERT INTO token_scopes (fingerprint, scope_names_json, recorded_at) VALUES (?, ?, ?)",
                    (fingerprint, json.dumps(list(scope_names), separators=(",", ":")), _utc_now()),
                )
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def forget_token_fingerprint(db_path: Path | str, fingerprint: str) -> bool:
    """Drop one connection, leaving the owner and every other connection intact.

    This is what an observed revocation does. The product holds no provider credential to
    invalidate -- only the keyed fingerprint that says which store a token opens -- so
    "the credential no longer works" is expressed by no longer recognising it. The next
    call from that token is then a plain ``401`` with the challenge that restarts
    authorization, rather than a provider error the client can only report.

    Deliberately one fingerprint and not the owner's set: an athlete connected through two
    entries has two tokens, and one of them being revoked says nothing about the other
    (``record_token_fingerprint``). Deliberately not the owner either: a revoked
    connection is not a deletion request, and the plan stays exactly where it was
    (docs/account-lifecycle.md).

    Returns whether a row was actually removed, so a caller can tell "this revocation was
    news" from "already forgotten" without a second read. Idempotent, and a registry that
    does not exist has nothing to forget.
    """
    fingerprint = _text(fingerprint, "fingerprint")
    if not Path(db_path).exists():
        return False
    try:
        with _write_transaction(db_path) as connection:
            connection.execute(
                "DELETE FROM token_scopes WHERE fingerprint = ?", (fingerprint,)
            )
            removed = connection.execute(
                "DELETE FROM token_fingerprints WHERE fingerprint = ?", (fingerprint,)
            ).rowcount
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc
    return bool(removed)


def owner_for_provider_athlete(
    db_path: Path | str, provider: str, provider_athlete_id: str
) -> str | None:
    """Resolve one provider athlete to its owner, or ``None`` when it has never connected.

    The read-only twin of ``lookup_or_create_owner``. An operator command that has to name
    an owner's state directory needs the id, but must not be able to mint an owner: an
    owner that exists only because somebody typed an athlete id is an owner no
    authorization ever created, and its directory would be a store no token can reach.
    """
    provider = _text(provider, "provider")
    provider_athlete_id = _text(provider_athlete_id, "provider athlete id")
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute(
                "SELECT owner_id FROM provider_identities"
                " WHERE provider = ? AND provider_athlete_id = ?",
                (provider, provider_athlete_id),
            ).fetchone()
    except FileNotFoundError:
        return None
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return None if row is None else str(row[0])


def provider_athlete_for_owner(
    db_path: Path | str, owner_id: str, provider: str
) -> str | None:
    """Which provider athlete this owner *is*, or ``None`` when the row is missing.

    The inverse of ``lookup_or_create_owner``, and the only supported way to ask "whose
    account does this request write to". The answer comes from the identity row the
    authorization created, never from a provider response and never from a caller
    argument, which is what lets a delivery bind the account it targets without any of
    them becoming an authorization input.

    An owner has at most one row per provider: ``lookup_or_create_owner`` inserts one and
    resolves to it forever after, so there is nothing to choose between here.
    """
    owner_id = _text(owner_id, "owner id")
    provider = _text(provider, "provider")
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute(
                "SELECT provider_athlete_id FROM provider_identities"
                " WHERE owner_id = ? AND provider = ?",
                (owner_id, provider),
            ).fetchone()
    except FileNotFoundError:
        return None
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return None if row is None else str(row[0])


def owner_for_fingerprint(db_path: Path | str, fingerprint: str) -> str | None:
    """Resolve one fingerprint to its owner, or ``None`` when nothing matches.

    ``None`` covers "no registry yet" and "token never seen" alike -- both mean the same
    thing to the caller, and telling them apart in the response would say which tokens
    once existed.
    """
    fingerprint = _text(fingerprint, "fingerprint")
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute(
                "SELECT owner_id FROM token_fingerprints WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
    except FileNotFoundError:
        return None
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return None if row is None else str(row[0])


def _no_owner_rows() -> dict[str, int]:
    """Every identity table at zero, for a registry or an owner that does not exist.

    Named rather than repeated, so a table added to ``_owner_row_counts`` cannot be
    missing from the two "nothing here" answers and quietly change their shape.
    """
    return {
        "owners": 0,
        "provider_identities": 0,
        "token_fingerprints": 0,
        "token_scopes": 0,
        "owner_revocations": 0,
        "watch_pairings": 0,
        "watch_devices": 0,
    }


def _owner_row_counts(connection: sqlite3.Connection, owner_id: str) -> dict[str, int]:
    """This owner's row count in every identity table, in one connection.

    Shared by the deletion preview and the deletion itself so both agree on exactly what
    "this owner's rows" means -- the preview a `delete-owner --confirm` promises must be
    the same query the delete runs, not a second restatement of it.

    ``activity_days`` is deliberately not among them, and the reason is that sharing:
    a deletion proposal binds the hash of its preview, so every number here has to survive
    from the preview to the confirmation unchanged -- and a usage counter increments on
    every authenticated call, including the two calls that *are* the deletion. Counting it
    here would make an athlete's own confirmation the thing that invalidated it. The rows
    are still erased with the rest (``delete_owner_identity``), the preview still states
    that they go, and ``owner_active_day_count`` is how a read path asks for the number.
    """
    owners = connection.execute(
        "SELECT COUNT(*) FROM owners WHERE owner_id = ?", (owner_id,)
    ).fetchone()[0]
    provider_identities = connection.execute(
        "SELECT COUNT(*) FROM provider_identities WHERE owner_id = ?", (owner_id,)
    ).fetchone()[0]
    token_fingerprints = connection.execute(
        "SELECT COUNT(*) FROM token_fingerprints WHERE owner_id = ?", (owner_id,)
    ).fetchone()[0]
    token_scopes = connection.execute(
        "SELECT COUNT(*) FROM token_scopes WHERE fingerprint IN "
        "(SELECT fingerprint FROM token_fingerprints WHERE owner_id = ?)",
        (owner_id,),
    ).fetchone()[0]
    owner_revocations = connection.execute(
        "SELECT COUNT(*) FROM owner_revocations WHERE owner_id = ?", (owner_id,)
    ).fetchone()[0]
    watch_pairings = connection.execute(
        "SELECT COUNT(*) FROM watch_pairings WHERE owner_id = ?", (owner_id,)
    ).fetchone()[0]
    watch_devices = connection.execute(
        "SELECT COUNT(*) FROM watch_devices WHERE owner_id = ?", (owner_id,)
    ).fetchone()[0]
    return {
        "owners": owners,
        "provider_identities": provider_identities,
        "token_fingerprints": token_fingerprints,
        "token_scopes": token_scopes,
        "owner_revocations": owner_revocations,
        "watch_pairings": watch_pairings,
        "watch_devices": watch_devices,
    }


def owner_identity_row_counts(db_path: Path | str, owner_id: str) -> dict[str, int]:
    """Count this owner's rows in every identity table, for a deletion preview or receipt.

    Zero counts, not an error, when the registry does not exist yet or has never seen
    this owner: "nothing here" is a normal answer for an operator checking before a
    delete, the same way ``owner_for_fingerprint`` answers an unknown token with ``None``
    rather than raising -- and, like every other read path here, this never creates the
    registry file merely by being asked about an owner that turns out not to be in it.
    """
    owner_id = _text(owner_id, "owner_id")
    try:
        with _connect(db_path, create=False) as connection:
            return _owner_row_counts(connection, owner_id)
    except FileNotFoundError:
        return _no_owner_rows()
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc


def delete_owner_identity(db_path: Path | str, owner_id: str) -> dict[str, int]:
    """Remove one owner's rows from every identity table, in a single transaction.

    Issue #6's operator deletion, identity half. Deletes child rows before parents, the
    same order ``record_token_fingerprint`` already relies on to satisfy the schema's own
    foreign keys: ``token_scopes`` for this owner's fingerprints, then
    ``token_fingerprints``, then the ``provider_identities`` mapping, then ``owners``
    itself. Returns the count actually removed from each table -- never a token or
    fingerprint value -- which is the whole of the operator's audit receipt (the deletion contract's
    "minimal audit receipt without sensitive data").

    Idempotent and side-effect-free on an owner this registry has never seen: zero rows
    deleted everywhere is a normal result, not an error, and a missing registry file is
    never created merely by asking it to delete an owner that was never in it.
    """
    owner_id = _text(owner_id, "owner_id")
    if not Path(db_path).exists():
        return _no_owner_rows()
    try:
        with _write_transaction(db_path) as connection:
            counts = _owner_row_counts(connection, owner_id)
            connection.execute(
                "DELETE FROM token_scopes WHERE fingerprint IN "
                "(SELECT fingerprint FROM token_fingerprints WHERE owner_id = ?)",
                (owner_id,),
            )
            connection.execute("DELETE FROM token_fingerprints WHERE owner_id = ?", (owner_id,))
            # An owner who ever used `revoke-connections` has a row here, and it holds a
            # foreign key to `owners`. Deleting them without it does not leave an orphan,
            # it fails -- so the one athlete who signed every client out would be the one
            # who could not then delete their account.
            connection.execute("DELETE FROM owner_revocations WHERE owner_id = ?", (owner_id,))
            # Usage counters are the athlete's rows too. They hold no request content, but
            # "how often this account was used" is still a fact about them, and an erasure
            # that left it behind would be one this product told them it had performed.
            connection.execute("DELETE FROM activity_days WHERE owner_id = ?", (owner_id,))
            connection.execute("DELETE FROM call_outcomes WHERE owner_id = ?", (owner_id,))
            connection.execute(
                "DELETE FROM client_disclosures WHERE owner_id = ?", (owner_id,)
            )
            # Which platform they arrived through is a fact about them too, and the one
            # here that names a third party. It goes with the rest.
            connection.execute("DELETE FROM entry_origins WHERE owner_id = ?", (owner_id,))
            # A paired watch holds a credential that uploads for this account; it goes
            # with the account, explicitly as well as by cascade.
            connection.execute("DELETE FROM watch_devices WHERE owner_id = ?", (owner_id,))
            connection.execute("DELETE FROM watch_pairings WHERE owner_id = ?", (owner_id,))
            connection.execute("DELETE FROM provider_identities WHERE owner_id = ?", (owner_id,))
            connection.execute("DELETE FROM owners WHERE owner_id = ?", (owner_id,))
            return counts
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def revoke_owner_connections(
    db_path: Path | str, owner_id: str, *, now: int | None = None
) -> dict[str, int]:
    """Drop every recorded connection for one owner, keeping the owner and their plan.

    ``delete_owner_identity`` above answers a deletion request and takes the athlete with
    it. This answers a different one -- "sign every client out" -- and is the whole of it:
    every entry point resolves a request by looking its fingerprint up here, including the
    MCP entry, whose access token is a sealed envelope carrying the provider credential
    rather than anything stored. Removing the fingerprint therefore ends tokens this
    gateway already issued as well as the provider one behind them, without a revocation
    list to keep.

    Deleting the fingerprints is not by itself enough, and this is the subtle half.
    A gateway access token carries the provider credential rather than a fingerprint, so
    it resolves through whatever the registry holds *at the time of the call*. If the same
    provider credential is ever recorded again -- the athlete reconnecting on a token
    Intervals still accepts -- a token issued before the revocation would resolve once
    more. So the instant of revocation is recorded too, and every token issued before it
    is refused from here on regardless of which fingerprints exist. That is what makes
    "signed out" mean signed out rather than "until the next sign-in".

    What it deliberately does not do is reach Intervals. The provider's own tokens stay
    valid at the provider until the athlete revokes them there; what stops here is this
    product's use of them. Signing back in resolves to the same owner and the same
    PlanState, because ``provider_identities`` is untouched.
    """
    owner_id = _text(owner_id, "owner_id")
    revoked_after = int(dt.datetime.now(dt.timezone.utc).timestamp()) if now is None else int(now)
    if not Path(db_path).exists():
        return {"token_fingerprints": 0, "token_scopes": 0, "revoked_after": revoked_after}
    try:
        with _write_transaction(db_path) as connection:
            counts = _owner_row_counts(connection, owner_id)
            connection.execute(
                "DELETE FROM token_scopes WHERE fingerprint IN "
                "(SELECT fingerprint FROM token_fingerprints WHERE owner_id = ?)",
                (owner_id,),
            )
            connection.execute("DELETE FROM token_fingerprints WHERE owner_id = ?", (owner_id,))
            known = connection.execute(
                "SELECT 1 FROM owners WHERE owner_id = ?", (owner_id,)
            ).fetchone()
            if known is not None:
                # Never moves backwards: two revocations in the same second must not let
                # the later one widen what the earlier one closed.
                connection.execute(
                    "INSERT INTO owner_revocations (owner_id, revoked_after) VALUES (?, ?)"
                    " ON CONFLICT(owner_id) DO UPDATE SET revoked_after = MAX(revoked_after, excluded.revoked_after)",
                    (owner_id, revoked_after),
                )
            return {
                "token_fingerprints": counts["token_fingerprints"],
                "token_scopes": counts["token_scopes"],
                "revoked_after": revoked_after,
            }
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def revoked_after(db_path: Path | str, owner_id: str) -> int | None:
    """The instant this owner's connections were last revoked, or ``None`` if never.

    ``None`` for a registry created before this table existed, exactly as
    ``scopes_for_fingerprint`` answers for its own: a read path must not migrate a
    registry, and an owner who has never revoked anything is the same answer as an owner
    in a registry that could not record one.
    """
    owner_id = _text(owner_id, "owner_id")
    try:
        with _connect(db_path, create=False) as connection:
            table = connection.execute(
                "SELECT type FROM sqlite_master WHERE name = 'owner_revocations'"
            ).fetchone()
            if table is None:
                return None
            if table[0] != "table":
                raise IdentityError("owner revocation registry object is invalid")
            row = connection.execute(
                "SELECT revoked_after FROM owner_revocations WHERE owner_id = ?", (owner_id,)
            ).fetchone()
    except FileNotFoundError:
        return None
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return None if row is None else int(row[0])


def scopes_for_fingerprint(db_path: Path | str, fingerprint: str) -> tuple[str, ...] | None:
    """Return exchange scopes, or ``None`` when they were never recorded.

    Identity registries created before ``token_scopes`` existed remain readable: this
    read path must not migrate them merely to improve a diagnostic. Other malformed
    schema or SQLite errors still propagate as ``IdentityError``.
    """
    fingerprint = _text(fingerprint, "fingerprint")
    try:
        with _connect(db_path, create=False) as connection:
            scope_object = connection.execute(
                "SELECT type FROM sqlite_master WHERE name = 'token_scopes'"
            ).fetchone()
            if scope_object is None:
                return None
            if scope_object[0] != "table":
                raise IdentityError("token scopes registry object is invalid")
            row = connection.execute(
                "SELECT scope_names_json FROM token_scopes WHERE fingerprint = ?", (fingerprint,)
            ).fetchone()
    except FileNotFoundError:
        return None
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    if row is None:
        return None
    try:
        value = json.loads(str(row[0]))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise IdentityError("stored token scopes are invalid") from exc
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise IdentityError("stored token scopes are invalid")
    return tuple(value)


def owner_scope_name_sets(db_path: Path | str, owner_id: str) -> tuple[tuple[str, ...], ...]:
    """Distinct sets of scope names recorded across this owner's live fingerprints.

    Scope names are non-secret metadata about what a connection was granted --
    ``ACTIVITY:READ`` says what a token can do, never which token. The query that reaches
    them stays entirely inside this function: it joins ``token_scopes`` to
    ``token_fingerprints`` on the fingerprint to scope the read to one owner, but never
    selects that column, so nothing this function returns can be turned back into the
    value ``scopes_for_fingerprint`` is keyed by.

    "Live" follows the same fingerprints ``owner_identity_row_counts`` already counts: a
    forgotten connection (``forget_token_fingerprint``, ``revoke_owner_connections``)
    deletes its scope row with it, so this only ever lists what a *current* connection
    could do.

    Each set is returned once, as a sorted tuple of tuples: sorted within a set so storage
    order never splits one granted set into two, and sorted across sets so the result is
    stable for a caller -- a test or an athlete -- diffing it across two calls. Empty for a
    missing registry, a registry recorded before ``token_scopes`` existed, or an owner with
    no live connection that has one.
    """
    owner_id = _text(owner_id, "owner_id")
    try:
        with _connect(db_path, create=False) as connection:
            scope_object = connection.execute(
                "SELECT type FROM sqlite_master WHERE name = 'token_scopes'"
            ).fetchone()
            if scope_object is None:
                return ()
            if scope_object[0] != "table":
                raise IdentityError("token scopes registry object is invalid")
            rows = connection.execute(
                "SELECT DISTINCT ts.scope_names_json FROM token_scopes ts "
                "JOIN token_fingerprints tf ON tf.fingerprint = ts.fingerprint "
                "WHERE tf.owner_id = ?",
                (owner_id,),
            ).fetchall()
    except FileNotFoundError:
        return ()
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    sets: set[tuple[str, ...]] = set()
    for (raw,) in rows:
        try:
            value = json.loads(str(raw))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise IdentityError("stored token scopes are invalid") from exc
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise IdentityError("stored token scopes are invalid")
        sets.add(tuple(sorted(value)))
    return tuple(sorted(sets))


# -- usage counters, and why there are none ------------------------------------------
#
# Until 1.4.2 every dispatched call incremented two rows here: one per owner per UTC day
# per tool, and one per outcome. They answered how often an account called and whether it
# was answered or turned away, and they cost every read and preview the client permission
# of a write -- a platform review that counts a log line as a state change cannot be told
# a counter is not one (issue #408). The owner's decision was to drop the report rather
# than the permission, so the writers are gone and nothing took their place.
#
# `activity_days` and `call_outcomes` stay in the schema, and `activity_report` still
# reads them. Rows written before 1.4.3 are an operator's history and an account's data:
# deleting the account still clears them, and a fresh registry simply has two tables
# nobody writes. What still answers "is anyone using this" is `owners` and
# `entry_origins`, both written once at authorization, and the security log.


def client_origin_disclosed(db_path: Path | str, owner_id: str, origin: str) -> bool:
    """Whether this athlete has already been told about this unverified source.

    One row per owner per origin, so the notice is per athlete and per source rather
    than per token: a client that reconnects, refreshes, or is authorized a second time
    is the same source and does not say it again. Reconnecting is not the athlete asking
    to be warned twice.

    False for a registry that does not exist yet, and asking never creates one -- a
    missing registry means nobody has connected, so nobody has been told anything.
    """
    owner_id = _text(owner_id, "owner_id")
    origin = _text(origin, "origin")
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute(
                "SELECT 1 FROM client_disclosures WHERE owner_id = ? AND origin = ?",
                (owner_id, origin),
            ).fetchone()
    except FileNotFoundError:
        return False
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return row is not None


def owner_client_disclosures(db_path: Path | str, owner_id: str) -> list[str]:
    """Which unverified origins this athlete has already been told about.

    For a read that discloses what is held, and for the export that answers the same
    question. Sorted, so two reads of one account agree; empty for an athlete who has
    only ever connected from a verified platform, and asking never creates the registry.
    """
    owner_id = _text(owner_id, "owner_id")
    try:
        with _connect(db_path, create=False) as connection:
            rows = connection.execute(
                "SELECT origin FROM client_disclosures WHERE owner_id = ? ORDER BY origin",
                (owner_id,),
            ).fetchall()
    except FileNotFoundError:
        return []
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return [str(row[0]) for row in rows]


def record_client_origin_disclosure(
    db_path: Path | str, owner_id: str, origin: str
) -> None:
    """Remember that this athlete has now been told which source holds this connection.

    ``INSERT OR IGNORE``: the first telling is the one that counts, and a race between
    two calls of the same turn leaves one row rather than an error.

    This is the whole of the bookkeeping. Nothing here records that the client *showed*
    the notice, because nothing on this side can know that -- a client renders a tool
    result however it likes, and a requirement to prove otherwise would be a consent
    system rather than a disclosure (issue #409). Written only by the session route,
    which was already a write; a read stays a read.
    """
    owner_id = _text(owner_id, "owner_id")
    origin = _text(origin, "origin")
    try:
        with _write_transaction(db_path) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO client_disclosures (owner_id, origin, disclosed_at)"
                " VALUES (?, ?, ?)",
                (owner_id, origin, _utc_now()),
            )
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def record_entry_origin(db_path: Path | str, owner_id: str, origin: str) -> None:
    """Remember which platform an athlete first connected this account through.

    Recorded at the provider callback, which is the only point in the flow holding both
    facts at once: a client registers before any athlete has consented, so registration
    has an origin and no owner, and every request afterwards has an owner and no origin
    (issue #209).

    The value is a bounded label the caller has already reduced the client's redirect
    origin to: ``local``, an origin the deployment has verified, or the single word
    ``unverified`` for every origin nobody has -- so this stores a platform, never a
    referrer, a channel, a link, or an address chosen by an anonymous registration.
    First one wins: an athlete who later connects a
    second client gains a second row rather than losing the first, because the question
    this answers is which entry carried them in.
    """
    owner_id = _text(owner_id, "owner_id")
    origin = _text(origin, "origin")
    try:
        with _write_transaction(db_path) as connection:
            connection.execute(
                "INSERT OR IGNORE INTO entry_origins (owner_id, origin, first_seen_at) "
                "VALUES (?, ?, ?)",
                (owner_id, origin, _utc_now()),
            )
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def owner_active_day_count(db_path: Path | str, owner_id: str) -> int:
    """On how many distinct days this owner used the product, for a read that discloses it.

    ``COUNT(DISTINCT day)``, not a row count: the table stores one row per day *per tool*,
    so counting rows would tell an athlete asking what is held about them that they used
    the product on more days than they did. The same figure ``activity_report`` calls
    ``active_days``, so the operator's number and the athlete's are one query apart rather
    than two definitions apart.

    Separate from ``owner_identity_row_counts`` on purpose -- see its docstring for why a
    deletion preview cannot hash this one. Zero for a registry that does not exist yet,
    and asking never creates it.
    """
    owner_id = _text(owner_id, "owner_id")
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute(
                "SELECT COUNT(DISTINCT day) FROM activity_days WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
    except FileNotFoundError:
        return 0
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return int(row[0])


def owner_call_outcome_count(db_path: Path | str, owner_id: str) -> int:
    """How many outcome rows this owner still holds, for a read that discloses them.

    A count, because the honest answer changed with the writer: nothing has recorded an
    outcome since 1.4.3 (issue #408), so an account that arrived afterwards holds none and
    an account that predates it still holds its own. An export that answered from a
    literal would tell one of those two athletes something untrue.

    Zero for a registry that does not exist yet, and asking never creates it.
    """
    owner_id = _text(owner_id, "owner_id")
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM call_outcomes WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
    except FileNotFoundError:
        return 0
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return int(row[0])


def _since_day(value: object) -> str:
    """Return a ``YYYY-MM-DD`` bound, refusing anything the day column cannot mean.

    The days are stored as ``YYYY-MM-DD`` text and compared lexically, which is exact for
    that shape and quietly wrong for every other one: ``2026-8-1`` sorts after
    ``2026-12-31``, so a report bounded by it would omit most of the year and say nothing
    about having done so. An operator reading a usage report has no second source to
    catch that against, so the shape is refused here rather than reinterpreted.
    """
    text = _text(value, "since")
    try:
        parsed = dt.date.fromisoformat(text)
    except ValueError:
        raise IdentityError("since must be a UTC date in YYYY-MM-DD form") from None
    if parsed.isoformat() != text:
        raise IdentityError("since must be a UTC date in YYYY-MM-DD form")
    return text


def owner_entry_origins(db_path: Path | str, owner_id: str) -> list[str]:
    """Which platforms this owner has connected through, for a read that discloses it.

    A list rather than one value: an athlete who connects a second client gains a second
    row, and telling them only the first would understate what is held. Empty for an
    account that predates this table or a registry that does not exist, and asking never
    creates one.
    """
    owner_id = _text(owner_id, "owner_id")
    try:
        with _connect(db_path, create=False) as connection:
            rows = connection.execute(
                "SELECT origin FROM entry_origins WHERE owner_id = ? ORDER BY origin",
                (owner_id,),
            ).fetchall()
    except FileNotFoundError:
        return []
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return [str(row[0]) for row in rows]


def owner_count(db_path: Path | str) -> int:
    """How many accounts this registry holds, naming none of them.

    Read either side of an operator-run deletion so the receipt can state that exactly one
    account went. "The rows for the owner I named are gone" is the weaker claim -- it is
    equally true of a deletion that also took somebody else's -- and an operator working
    from an email thread has no other way to notice. Zero for a registry that does not
    exist yet, and asking never creates one.
    """
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute("SELECT COUNT(*) FROM owners").fetchone()
    except FileNotFoundError:
        return 0
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    return int(row[0])


def activity_report(db_path: Path | str, *, since: str | None = None) -> dict[str, object]:
    """Summarize usage across every account, without naming any athlete.

    Returns each owner's own id -- this is the operator's registry, and they need to be
    able to tie a row to a store directory -- and never a provider athlete id, a token,
    or a fingerprint. ``since`` bounds the counted activity to days on or after a
    ``YYYY-MM-DD`` date; ``registered`` counts every account regardless, so "two accounts,
    one of them active this month" reads as the two numbers it is.

    An empty report, not an error, when the registry does not exist yet: an operator
    asking a service that has never been connected to is asking a normal question.
    """
    since = _since_day(since) if since is not None else None
    empty: dict[str, object] = {"registered": 0, "active": 0, "since": since, "owners": []}
    try:
        with _connect(db_path, create=False) as connection:
            registered = connection.execute("SELECT COUNT(*) FROM owners").fetchone()[0]
            created = {
                str(row[0]): str(row[1])
                for row in connection.execute("SELECT owner_id, created_at FROM owners")
            }
            bounds = ("WHERE day >= ?", (since,)) if since else ("", ())
            rows = connection.execute(
                "SELECT owner_id, COUNT(DISTINCT day), SUM(calls), MIN(day), MAX(day) "
                f"FROM activity_days {bounds[0]} GROUP BY owner_id",
                bounds[1],
            ).fetchall()
            tools = connection.execute(
                "SELECT owner_id, tool, SUM(calls) "
                f"FROM activity_days {bounds[0]} GROUP BY owner_id, tool",
                bounds[1],
            ).fetchall()
            outcomes = connection.execute(
                "SELECT owner_id, outcome, refusal, SUM(calls) "
                f"FROM call_outcomes {bounds[0]} GROUP BY owner_id, outcome, refusal",
                bounds[1],
            ).fetchall()
            # Unbounded by `since` on purpose: which entry carried somebody in happens
            # once, at authorization, and a window asking who was active last week would
            # otherwise erase the answer for everybody who arrived before it.
            entries = connection.execute(
                "SELECT owner_id, origin FROM entry_origins ORDER BY origin"
            ).fetchall()
    except FileNotFoundError:
        return empty
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc

    by_owner: dict[str, dict[str, object]] = {}
    for owner_id, active_days, calls, first_day, last_day in rows:
        by_owner[str(owner_id)] = {
            "owner_id": str(owner_id),
            "registered_at": created.get(str(owner_id)),
            "active_days": int(active_days),
            "calls": int(calls or 0),
            "first_active_day": str(first_day),
            "last_active_day": str(last_day),
            "tools": {},
            "accepted": 0,
            "refused": {},
            "entries": [],
        }
    for owner_id, tool, calls in tools:
        owner = by_owner.get(str(owner_id))
        if owner is not None:
            # Typed as `object` above because the value is a nested mapping rather than a
            # count; the cast keeps that one field honest without widening the return type.
            assert isinstance(owner["tools"], dict)
            owner["tools"][str(tool)] = int(calls or 0)

    # Registered-but-never-active accounts are the interesting ones -- somebody authorized
    # and never came back -- so they appear with zeroes rather than being absent.
    for owner_id, registered_at in created.items():
        by_owner.setdefault(
            owner_id,
            {
                "owner_id": owner_id,
                "registered_at": registered_at,
                "active_days": 0,
                "calls": 0,
                "first_active_day": None,
                "last_active_day": None,
                "tools": {},
                "accepted": 0,
                "refused": {},
                "entries": [],
            },
        )

    # Both loops below run after the fill above, so an account with no counted day still
    # reports its outcomes and its entry -- that account is exactly the one worth asking
    # about, and dropping its rows here is what made it unanswerable in the first place.
    for owner_id, outcome, refusal, calls in outcomes:
        owner = by_owner.get(str(owner_id))
        if owner is None:
            continue
        if str(outcome) == ACCEPTED:
            owner["accepted"] = int(owner["accepted"] or 0) + int(calls or 0)  # type: ignore[call-overload]
        else:
            assert isinstance(owner["refused"], dict)
            code = str(refusal) or OTHER_REFUSAL
            owner["refused"][code] = owner["refused"].get(code, 0) + int(calls or 0)

    # After the fill above, so an account that authorized and never called anything still
    # says which entry it came through -- that account is exactly the one worth asking about.
    for owner_id, origin in entries:
        owner = by_owner.get(str(owner_id))
        if owner is not None:
            assert isinstance(owner["entries"], list)
            owner["entries"].append(str(origin))

    ordered = sorted(by_owner.values(), key=lambda item: str(item["registered_at"] or ""))
    return {
        "registered": int(registered),
        "active": sum(1 for item in ordered if int(item["active_days"] or 0) > 0),
        "since": since,
        "owners": ordered,
    }


# --- watch pairing ------------------------------------------------------------------
#
# A Connect IQ data field pairs to an account like an OAuth device flow (RFC 8628): the
# watch asks for a short code and shows it, the athlete says the code in their Coach
# conversation (which binds it to the owner of that conversation), and the watch, polling
# with a secret only it knows, receives a write-only device credential. Only keyed
# fingerprints of the code, the secret and the credential are stored.
#
# The other direction ends in the same credential: the conversation issues a code, the
# athlete pastes it into the field's settings in the Connect IQ app, and the watch redeems
# it in the background. Such a code is bound to its owner from the start and is redeemed by
# the code alone, so it lives under fingerprints of its own domain ("phone-code"): the
# watch's poll never finds it, and a conversation saying it back never finds it either.

WATCH_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
WATCH_CODE_LENGTH = 8
WATCH_PAIRING_PENDING = "pending"
WATCH_PAIRING_ISSUED = "issued"
WATCH_PAIRING_INVALID = "invalid"
_WATCH_SECRET_MIN = 32
_WATCH_SECRET_MAX = 256
_WATCH_PAIRING_RETAIN = dt.timedelta(days=1)
# What a code issued for the phone settings stores where a watch secret's fingerprint goes.
# It is never a fingerprint, so no secret can match it.
_PHONE_PAIRING = "phone-settings"


@dataclass(frozen=True)
class WatchRedeemResult:
    """Outcome of a watch polling for its credential. ``credential`` is set only when
    ``status`` is ``issued``, and is never recoverable from the registry afterwards."""

    status: str
    credential: str | None = None
    account_label: str | None = None


def _domain_fingerprint(domain: str, value: str, *, hmac_key: bytes) -> str:
    """Keyed fingerprint of ``value`` under a per-domain subkey.

    Deriving a subkey rather than prefixing the message keeps a code, a watch secret, a
    device credential and an access token (``token_fingerprint``, the unprefixed key) from
    ever producing the same fingerprint, whatever bytes the values contain.
    """
    _text(value, domain)
    if not isinstance(hmac_key, (bytes, bytearray)) or not bytes(hmac_key):
        raise IdentityError("token fingerprint key must be non-empty bytes")
    subkey = hmac.new(bytes(hmac_key), b"watch-pairing:" + domain.encode("ascii"), hashlib.sha256)
    return hmac.new(subkey.digest(), value.encode("utf-8"), hashlib.sha256).hexdigest()


def _watch_time(moment: dt.datetime | None) -> dt.datetime:
    if moment is None:
        return dt.datetime.now(dt.timezone.utc)
    if moment.tzinfo is None:
        raise IdentityError("now must be timezone-aware")
    return moment.astimezone(dt.timezone.utc)


def _watch_stamp(moment: dt.datetime) -> str:
    """Fixed-width UTC timestamp, so string comparison orders the same as time does."""
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _normalize_watch_code(code: object) -> str | None:
    if not isinstance(code, str):
        return None
    normalized = "".join(ch for ch in code.upper() if ch not in " -\t")
    if len(normalized) != WATCH_CODE_LENGTH or any(
        ch not in WATCH_CODE_ALPHABET for ch in normalized
    ):
        return None
    return normalized


def start_watch_pairing(
    db_path: Path | str,
    device_secret: str,
    *,
    hmac_key: bytes,
    now: dt.datetime | None = None,
    ttl_seconds: int = 600,
) -> str:
    """Open a pairing for a watch and return the short code it should display.

    ``device_secret`` is the watch's own 32-256 character secret; only its fingerprint is
    kept. The code is eight characters from an alphabet without look-alikes, drawn with
    ``secrets``. Pairings that expired more than a day ago are deleted here, through the
    expiry index, so the table does not grow without a separate sweeper; a used pairing
    expires at most ten minutes after its use.
    """
    if (
        not isinstance(device_secret, str)
        or not _WATCH_SECRET_MIN <= len(device_secret) <= _WATCH_SECRET_MAX
    ):
        raise IdentityError("watch secret must be a string of 32 to 256 characters")
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
        raise IdentityError("ttl_seconds must be a positive integer")
    moment = _watch_time(now)
    secret_fingerprint = _domain_fingerprint("secret", device_secret, hmac_key=hmac_key)
    created = _watch_stamp(moment)
    expires = _watch_stamp(moment + dt.timedelta(seconds=ttl_seconds))
    cutoff = _watch_stamp(moment - _WATCH_PAIRING_RETAIN)
    try:
        with _write_transaction(db_path) as connection:
            connection.execute("DELETE FROM watch_pairings WHERE expires_at < ?", (cutoff,))
            for _ in range(8):
                code = "".join(secrets.choice(WATCH_CODE_ALPHABET) for _ in range(WATCH_CODE_LENGTH))
                code_fingerprint = _domain_fingerprint("code", code, hmac_key=hmac_key)
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO watch_pairings"
                    " (code_fingerprint, secret_fingerprint, created_at, expires_at)"
                    " VALUES (?, ?, ?, ?)",
                    (code_fingerprint, secret_fingerprint, created, expires),
                )
                if cursor.rowcount == 1:
                    return code
            raise IdentityError("could not allocate a pairing code")
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def claim_watch_pairing(
    db_path: Path | str,
    code: str,
    owner_id: str,
    *,
    hmac_key: bytes,
    account_label: str | None = None,
    now: dt.datetime | None = None,
) -> bool:
    """Bind a displayed code to the owner of the conversation that said it.

    The code is normalized (case, spaces, hyphens). True for an unexpired, unclaimed,
    unconsumed pairing and an owner that exists, and again when that same owner repeats a
    code it already holds -- a retried call is the same pairing, label unchanged -- as long
    as that is still true: a code whose watch has since been replaced by another pairing
    answers ``False``, because the watch it paired no longer sends. Every other case is the
    same ``False``, so a caller cannot probe which codes are live or whose they are. ``account_label`` is the masked email the watch will show, supplied by
    the caller.
    """
    normalized = _normalize_watch_code(code)
    if normalized is None or not isinstance(owner_id, str) or not owner_id:
        return False
    if account_label is not None and not isinstance(account_label, str):
        raise IdentityError("account_label must be a string")
    moment = _watch_time(now)
    code_fingerprint = _domain_fingerprint("code", normalized, hmac_key=hmac_key)
    try:
        with _write_transaction(db_path) as connection:
            if connection.execute(
                "SELECT 1 FROM owners WHERE owner_id = ?", (owner_id,)
            ).fetchone() is None:
                return False
            stamp = _watch_stamp(moment)
            cursor = connection.execute(
                "UPDATE watch_pairings SET owner_id = ?, claimed_at = ?, account_label = ?"
                " WHERE code_fingerprint = ? AND owner_id IS NULL AND consumed_at IS NULL"
                " AND expires_at > ?",
                (owner_id, stamp, account_label, code_fingerprint, stamp),
            )
            if cursor.rowcount == 1:
                return True
            # Already this owner's: still waiting for the watch, or picked up by the watch
            # that is still this owner's -- the device row this pairing issued.
            return connection.execute(
                "SELECT 1 FROM watch_pairings p WHERE p.code_fingerprint = ? AND p.owner_id = ?"
                " AND ((p.consumed_at IS NULL AND p.expires_at > ?) OR EXISTS ("
                "SELECT 1 FROM watch_devices d WHERE d.owner_id = p.owner_id"
                " AND d.pairing_fingerprint = p.code_fingerprint))",
                (code_fingerprint, owner_id, stamp),
            ).fetchone() is not None
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def redeem_watch_pairing(
    db_path: Path | str,
    code: str,
    device_secret: str,
    *,
    hmac_key: bytes,
    now: dt.datetime | None = None,
) -> WatchRedeemResult:
    """What a polling watch is told: ``pending``, ``issued`` or ``invalid``.

    ``issued`` mints the device credential, replaces any credential this owner's earlier
    watch held (one watch per owner), and consumes the pairing in the same transaction,
    so a second poll gets ``invalid`` rather than a second credential. Wrong secret,
    unknown, expired and already-consumed pairings are indistinguishable.
    """
    invalid = WatchRedeemResult(WATCH_PAIRING_INVALID)
    normalized = _normalize_watch_code(code)
    if (
        normalized is None
        or not isinstance(device_secret, str)
        or not _WATCH_SECRET_MIN <= len(device_secret) <= _WATCH_SECRET_MAX
    ):
        return invalid
    moment = _watch_time(now)
    stamp = _watch_stamp(moment)
    code_fingerprint = _domain_fingerprint("code", normalized, hmac_key=hmac_key)
    secret_fingerprint = _domain_fingerprint("secret", device_secret, hmac_key=hmac_key)
    try:
        with _write_transaction(db_path) as connection:
            row = connection.execute(
                "SELECT secret_fingerprint, expires_at, owner_id, account_label, consumed_at"
                " FROM watch_pairings WHERE code_fingerprint = ?",
                (code_fingerprint,),
            ).fetchone()
            if (
                row is None
                or not hmac.compare_digest(str(row[0]), secret_fingerprint)
                or str(row[1]) <= stamp
                or row[4] is not None
            ):
                return invalid
            owner_id, account_label = row[2], row[3]
            if owner_id is None:
                return WatchRedeemResult(WATCH_PAIRING_PENDING)
            return _issue_watch_credential(
                connection, owner_id, account_label, code_fingerprint, stamp, hmac_key=hmac_key
            )
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def _issue_watch_credential(
    connection: sqlite3.Connection,
    owner_id: str,
    account_label: str | None,
    code_fingerprint: str,
    stamp: str,
    *,
    hmac_key: bytes,
) -> WatchRedeemResult:
    """Mint the device credential for a pairing, inside the caller's write transaction.

    It replaces any credential this owner's earlier watch held (one watch per owner) and
    consumes the pairing, so the same pairing never yields a second credential.
    """
    credential = secrets.token_urlsafe(32)
    connection.execute("DELETE FROM watch_devices WHERE owner_id = ?", (owner_id,))
    connection.execute(
        "INSERT INTO watch_devices (credential_fingerprint, owner_id, created_at,"
        " last_seen_at, account_label, pairing_fingerprint) VALUES (?, ?, ?, ?, ?, ?)",
        (
            _domain_fingerprint("credential", credential, hmac_key=hmac_key),
            owner_id,
            stamp,
            stamp,
            account_label,
            code_fingerprint,
        ),
    )
    connection.execute(
        "UPDATE watch_pairings SET consumed_at = ? WHERE code_fingerprint = ?",
        (stamp, code_fingerprint),
    )
    return WatchRedeemResult(WATCH_PAIRING_ISSUED, credential, account_label)


def _phone_code(owner_id: str, created: str, *, hmac_key: bytes) -> str:
    """The code a phone-settings pairing issued at ``created`` carries.

    Derived rather than stored, so the registry keeps only its fingerprint and the same
    pairing still answers with the same code when it is asked for again. Uniform over the
    alphabet: bytes past the largest multiple of its size are skipped.
    """
    limit = 256 - 256 % len(WATCH_CODE_ALPHABET)
    code = ""
    counter = 0
    while len(code) < WATCH_CODE_LENGTH:
        digest = hmac.new(
            bytes(hmac_key),
            f"watch-pairing:phone-code-seed:{counter}:{owner_id}:{created}".encode("utf-8"),
            hashlib.sha256,
        ).digest()
        for byte in digest:
            if byte < limit and len(code) < WATCH_CODE_LENGTH:
                code += WATCH_CODE_ALPHABET[byte % len(WATCH_CODE_ALPHABET)]
        counter += 1
    return code


def issue_phone_pairing(
    db_path: Path | str,
    owner_id: str,
    *,
    hmac_key: bytes,
    account_label: str | None = None,
    now: dt.datetime | None = None,
    ttl_seconds: int = 86_400,
) -> str | None:
    """The code this owner pastes into the watch field's settings, or ``None`` for an
    owner that does not exist.

    One such code is live per owner at a time: asked again while it is unexpired and no
    watch has redeemed it, this answers the same code, with ``account_label`` brought up to
    date. Once it is redeemed or expired, the next ask issues a new one. Only the code's
    fingerprint is stored; the code is derived again from the owner and the moment it was
    issued. Pairings that expired more than a day ago are deleted here, as on a watch's
    code request.
    """
    if not isinstance(owner_id, str) or not owner_id:
        return None
    if account_label is not None and not isinstance(account_label, str):
        raise IdentityError("account_label must be a string")
    if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool) or ttl_seconds <= 0:
        raise IdentityError("ttl_seconds must be a positive integer")
    if not isinstance(hmac_key, (bytes, bytearray)) or not bytes(hmac_key):
        raise IdentityError("token fingerprint key must be non-empty bytes")
    moment = _watch_time(now)
    stamp = _watch_stamp(moment)
    cutoff = _watch_stamp(moment - _WATCH_PAIRING_RETAIN)
    try:
        with _write_transaction(db_path) as connection:
            # The same sweep a watch's code request runs, so an account that only ever
            # pairs from the phone does not leave expired codes and labels behind.
            connection.execute("DELETE FROM watch_pairings WHERE expires_at < ?", (cutoff,))
            if connection.execute(
                "SELECT 1 FROM owners WHERE owner_id = ?", (owner_id,)
            ).fetchone() is None:
                return None
            live = connection.execute(
                "SELECT code_fingerprint, created_at FROM watch_pairings"
                " WHERE owner_id = ? AND secret_fingerprint = ? AND consumed_at IS NULL"
                " AND expires_at > ? ORDER BY created_at DESC LIMIT 1",
                (owner_id, _PHONE_PAIRING, stamp),
            ).fetchone()
            if live is not None:
                code = _phone_code(owner_id, str(live[1]), hmac_key=hmac_key)
                if hmac.compare_digest(
                    str(live[0]), _domain_fingerprint("phone-code", code, hmac_key=hmac_key)
                ):
                    connection.execute(
                        "UPDATE watch_pairings SET account_label = ? WHERE code_fingerprint = ?",
                        (account_label, live[0]),
                    )
                    return code
                # Issued under another key: it can no longer be told, so it is retired.
                connection.execute(
                    "UPDATE watch_pairings SET consumed_at = ? WHERE code_fingerprint = ?",
                    (stamp, live[0]),
                )
            expires = _watch_stamp(moment + dt.timedelta(seconds=ttl_seconds))
            for offset in range(8):
                created = _watch_stamp(moment + dt.timedelta(microseconds=offset))
                code = _phone_code(owner_id, created, hmac_key=hmac_key)
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO watch_pairings (code_fingerprint, secret_fingerprint,"
                    " created_at, expires_at, owner_id, claimed_at, account_label)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        _domain_fingerprint("phone-code", code, hmac_key=hmac_key),
                        _PHONE_PAIRING,
                        created,
                        expires,
                        owner_id,
                        created,
                        account_label,
                    ),
                )
                if cursor.rowcount == 1:
                    return code
            raise IdentityError("could not allocate a pairing code")
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def redeem_phone_pairing(
    db_path: Path | str,
    code: str,
    *,
    hmac_key: bytes,
    now: dt.datetime | None = None,
) -> WatchRedeemResult:
    """What a watch redeeming a code from its settings is told: ``issued`` or ``invalid``.

    ``issued`` mints the same device credential a polled pairing does, with the same
    replacement of this owner's earlier watch. Unknown, expired and already-redeemed codes,
    and a code a watch showed rather than one the conversation issued, are the same
    ``invalid``.
    """
    invalid = WatchRedeemResult(WATCH_PAIRING_INVALID)
    normalized = _normalize_watch_code(code)
    if normalized is None:
        return invalid
    moment = _watch_time(now)
    stamp = _watch_stamp(moment)
    code_fingerprint = _domain_fingerprint("phone-code", normalized, hmac_key=hmac_key)
    try:
        with _write_transaction(db_path) as connection:
            row = connection.execute(
                "SELECT secret_fingerprint, expires_at, owner_id, account_label, consumed_at"
                " FROM watch_pairings WHERE code_fingerprint = ?",
                (code_fingerprint,),
            ).fetchone()
            if (
                row is None
                or row[0] != _PHONE_PAIRING
                or str(row[1]) <= stamp
                or row[2] is None
                or row[4] is not None
            ):
                return invalid
            return _issue_watch_credential(
                connection, str(row[2]), row[3], code_fingerprint, stamp, hmac_key=hmac_key
            )
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc


def owner_for_watch_credential(
    db_path: Path | str,
    credential: str,
    *,
    hmac_key: bytes,
    now: dt.datetime | None = None,
    touch_after_seconds: int = 600,
) -> str | None:
    """Resolve a device credential to its owner, or ``None`` when it is not one.

    ``last_seen_at`` moves only when the stored value is older than
    ``touch_after_seconds``, so a watch uploading every few seconds is a read, not a
    write, on nearly every call.
    """
    if not isinstance(credential, str) or not credential.strip():
        return None
    moment = _watch_time(now)
    fingerprint = _domain_fingerprint("credential", credential, hmac_key=hmac_key)
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute(
                "SELECT owner_id, last_seen_at FROM watch_devices WHERE credential_fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        if row is None:
            return None
        stale_before = _watch_stamp(moment - dt.timedelta(seconds=touch_after_seconds))
        if str(row[1]) < stale_before:
            with _write_transaction(db_path) as connection:
                connection.execute(
                    "UPDATE watch_devices SET last_seen_at = ? WHERE credential_fingerprint = ?",
                    (_watch_stamp(moment), fingerprint),
                )
        return str(row[0])
    except FileNotFoundError:
        return None
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc


def watch_device(db_path: Path | str, owner_id: str) -> dict[str, str | None] | None:
    """This owner's paired watch -- when it paired, when it last uploaded, the label it
    shows -- or ``None`` when no watch is paired or the registry does not exist."""
    owner_id = _text(owner_id, "owner_id")
    try:
        with _connect(db_path, create=False) as connection:
            row = connection.execute(
                "SELECT created_at, last_seen_at, account_label FROM watch_devices"
                " WHERE owner_id = ? ORDER BY created_at DESC LIMIT 1",
                (owner_id,),
            ).fetchone()
    except FileNotFoundError:
        return None
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry read failed: {exc}") from exc
    if row is None:
        return None
    return {"paired_at": str(row[0]), "last_seen_at": str(row[1]), "account_label": row[2]}


def forget_watch_devices(db_path: Path | str, owner_id: str) -> int:
    """Delete this owner's paired watch credentials and pairings; return the device rows removed.

    Zero, without creating the registry, for an owner or a registry that does not exist.
    """
    owner_id = _text(owner_id, "owner_id")
    if not Path(db_path).exists():
        return 0
    try:
        with _write_transaction(db_path) as connection:
            removed = connection.execute(
                "DELETE FROM watch_devices WHERE owner_id = ?", (owner_id,)
            ).rowcount
            connection.execute("DELETE FROM watch_pairings WHERE owner_id = ?", (owner_id,))
            return int(removed)
    except sqlite3.Error as exc:
        raise IdentityError(f"identity registry write failed: {exc}") from exc
