"""
Multi-character token storage.

Tokens (refresh_token, access_token) are stored in the DB table `characters`.
client_id stays in .eve_config.json (the only application-level value, not per-char).

Public API:
- ensure_characters_table(conn)
- list_characters(conn)                                         → [(id, name), ...]
- has_any_character(conn)                                       → bool
- get_character_row(conn, character_id)                         → dict | None
- save_tokens(conn, access, refresh, expires_in, char_id, name) → upsert
- get_valid_token(conn, character_id)                           → str | None  (auto-refresh)
- delete_character(conn, character_id)
- update_corporation_id(conn, character_id, corp_id)
- get_client_id() / save_client_id(...)                         → JSON file
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import httpx

_APP_DIR = os.environ.get("EVE_APP_DIR") or os.path.join(
    os.path.dirname(__file__), "..", ".."
)
CONFIG_PATH = os.path.join(_APP_DIR, ".eve_config.json")
TOKEN_ENDPOINT = "https://login.eveonline.com/v2/oauth/token"
_DEFAULT_CLIENT_ID = "50cc73daf13d4109a06821c143cb5ca4"

# Per-character refresh locks. EVE rotates the refresh token on every use, so two
# concurrent refreshes with the same token invalidate each other (one gets
# invalid_grant → None). Serializing refreshes per character - whoever wins the
# lock refreshes and stores the new token; everyone else re-reads it - removes
# that race (e.g. "Sync All" running while the dashboard fetches live data).
_refresh_locks: dict[int, threading.Lock] = {}
_refresh_locks_guard = threading.Lock()


def _refresh_lock_for(character_id: int) -> threading.Lock:
    with _refresh_locks_guard:
        lk = _refresh_locks.get(character_id)
        if lk is None:
            lk = threading.Lock()
            _refresh_locks[character_id] = lk
        return lk


# Characters whose refresh token EVE has rejected (invalid_grant) - the token is
# dead and only a re-login fixes it. Tracked in-process so the UI can prompt the
# user; self-corrects (set on a 400 invalid_grant, cleared once a valid token is
# obtained again, e.g. after re-login). Not persisted: a restart just re-detects.
_invalid_refresh: set[int] = set()
# When each rejection happened. Every page and background job asks for tokens,
# and a dead refresh token used to get a new SSO round trip each time. Asking
# again after a pause keeps a one-off SSO hiccup from locking a character out.
_invalid_since: dict[int, float] = {}
_INVALID_RETRY_S = 10 * 60


def is_refresh_invalid(character_id: int) -> bool:
    """True if this character's refresh token was rejected and needs a re-login."""
    return int(character_id) in _invalid_refresh


def clear_refresh_invalid(character_id: int) -> None:
    _invalid_refresh.discard(int(character_id))
    _invalid_since.pop(int(character_id), None)


# ---------------------------------------------------------------------------
# JSON config (client_id only)
# ---------------------------------------------------------------------------

def _load_json() -> dict:
    if not os.path.exists(CONFIG_PATH):
        return {}
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_json(data: dict) -> None:
    with open(CONFIG_PATH, "w") as f:
        json.dump(data, f, indent=2)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except Exception:
        pass


def get_client_id() -> str | None:
    return _load_json().get("client_id") or _DEFAULT_CLIENT_ID


def save_client_id(client_id: str) -> None:
    data = _load_json()
    data["client_id"] = client_id
    _save_json(data)


# ---------------------------------------------------------------------------
# DB schema + migration from legacy .eve_config.json
# ---------------------------------------------------------------------------

def ensure_characters_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS characters (
            character_id     INTEGER PRIMARY KEY,
            character_name   TEXT    NOT NULL,
            refresh_token    TEXT    NOT NULL,
            access_token     TEXT,
            token_expires_at REAL,
            corporation_id   INTEGER,
            last_sync_at     REAL,
            added_at         REAL    NOT NULL
        )
    """)
    # v0.11.51: the order the user dragged the dashboard cards into. NULL = never
    # placed, so a character added later lands at the end.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(characters)")}
    if "sort_order" not in cols:
        conn.execute("ALTER TABLE characters ADD COLUMN sort_order INTEGER")
    conn.commit()
    _migrate_legacy_json(conn)


def _migrate_legacy_json(conn: sqlite3.Connection) -> None:
    """One-time migration of single-character .eve_config.json to characters table."""
    data = _load_json()
    char_id = data.get("character_id")
    refresh = data.get("refresh_token")
    if not (char_id and refresh):
        return  # nothing to migrate

    # Migrate only if this char isn't already in DB
    existing = conn.execute(
        "SELECT 1 FROM characters WHERE character_id=?", (int(char_id),)
    ).fetchone()
    if existing:
        _strip_token_fields(data)
        return

    conn.execute(
        """INSERT INTO characters
           (character_id, character_name, refresh_token, access_token,
            token_expires_at, added_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            int(char_id),
            data.get("character_name", "Unknown"),
            refresh,
            data.get("access_token"),
            data.get("token_expires_at"),
            time.time(),
        ),
    )
    conn.commit()
    _strip_token_fields(data)


def _strip_token_fields(data: dict) -> None:
    """Remove migrated per-char fields from .eve_config.json (keep client_id)."""
    changed = False
    for k in ("access_token", "refresh_token", "token_expires_at",
              "character_id", "character_name"):
        if k in data:
            del data[k]
            changed = True
    if changed:
        _save_json(data)


# ---------------------------------------------------------------------------
# Character CRUD
# ---------------------------------------------------------------------------

def list_characters(conn: sqlite3.Connection) -> list[tuple[int, str]]:
    """Characters in the user's order (dashboard drag), then by when added."""
    rows = conn.execute(
        "SELECT character_id, character_name FROM characters"
        " ORDER BY sort_order IS NULL, sort_order, added_at ASC"
    ).fetchall()
    return [(int(r[0]), r[1]) for r in rows]


def set_character_order(conn: sqlite3.Connection, character_ids: list[int]) -> None:
    """Store the order the user put the characters in. Ids that aren't known are
    skipped; characters missing from the list go after the listed ones."""
    known = {int(r[0]) for r in conn.execute("SELECT character_id FROM characters")}
    order = [cid for cid in dict.fromkeys(int(c) for c in character_ids) if cid in known]
    conn.execute("UPDATE characters SET sort_order=NULL")
    conn.executemany("UPDATE characters SET sort_order=? WHERE character_id=?",
                     [(i, cid) for i, cid in enumerate(order)])
    conn.commit()


def has_any_character(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM characters LIMIT 1").fetchone()
    return row is not None


def get_character_row(conn: sqlite3.Connection, character_id: int) -> dict | None:
    row = conn.execute(
        """SELECT character_id, character_name, refresh_token, access_token,
                  token_expires_at, corporation_id, last_sync_at, added_at
           FROM characters WHERE character_id=?""",
        (int(character_id),),
    ).fetchone()
    if not row:
        return None
    return {
        "character_id":     int(row[0]),
        "character_name":   row[1],
        "refresh_token":    row[2],
        "access_token":     row[3],
        "token_expires_at": row[4],
        "corporation_id":   row[5],
        "last_sync_at":     row[6],
        "added_at":         row[7],
    }


def save_tokens(
    conn: sqlite3.Connection,
    access_token: str,
    refresh_token: str,
    expires_in: int,
    character_id: int,
    character_name: str,
) -> None:
    """Upsert character + tokens."""
    expires_at = time.time() + expires_in - 60
    conn.execute(
        """INSERT INTO characters
           (character_id, character_name, refresh_token, access_token,
            token_expires_at, added_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(character_id) DO UPDATE SET
             character_name   = excluded.character_name,
             refresh_token    = excluded.refresh_token,
             access_token     = excluded.access_token,
             token_expires_at = excluded.token_expires_at""",
        (
            int(character_id), character_name, refresh_token, access_token,
            expires_at, time.time(),
        ),
    )
    conn.commit()
    clear_refresh_invalid(character_id)
    # A new login is where new scopes arrive: refusals ESI gave this character
    # before must be asked again, not served from the HTTP cache.
    from app.esi.http_cache import forget_refusals
    forget_refusals(int(character_id))


def delete_character(conn: sqlite3.Connection, character_id: int) -> None:
    conn.execute("DELETE FROM characters WHERE character_id=?", (int(character_id),))
    # Cascade-clean per-char cache rows
    for tbl, col in (
        ("char_blueprints_cache", "character_id"),
        ("char_assets_cache",     "character_id"),
        ("char_skills_cache",     "character_id"),
    ):
        try:
            conn.execute(f"DELETE FROM {tbl} WHERE {col}=?", (int(character_id),))
        except sqlite3.OperationalError:
            pass
    conn.commit()


def update_corporation_id(
    conn: sqlite3.Connection, character_id: int, corp_id: int
) -> None:
    conn.execute(
        "UPDATE characters SET corporation_id=? WHERE character_id=?",
        (int(corp_id), int(character_id)),
    )
    conn.commit()


def update_last_sync(conn: sqlite3.Connection, character_id: int) -> None:
    conn.execute(
        "UPDATE characters SET last_sync_at=? WHERE character_id=?",
        (time.time(), int(character_id)),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# Token retrieval / refresh
# ---------------------------------------------------------------------------

def get_valid_token(conn: sqlite3.Connection, character_id: int) -> str | None:
    """Return a valid access_token for the given char - auto-refresh on expiry.

    Refreshes are serialized per character (see _refresh_locks) so concurrent
    callers - e.g. "Sync All" and the dashboard live fetch - can't invalidate
    each other's rotating refresh token.
    """
    row = get_character_row(conn, character_id)
    if not row:
        return None

    access = row["access_token"]
    expires = row["token_expires_at"] or 0
    if access and time.time() < expires:
        clear_refresh_invalid(character_id)   # a valid token means it's not dead
        return access

    client_id = get_client_id()
    if not client_id:
        return None

    lock = _refresh_lock_for(int(character_id))
    with lock:
        # Re-read under the lock: another caller may have just refreshed and
        # stored a fresh token, in which case we must NOT refresh again (that
        # would use an already-rotated refresh token and fail).
        row = get_character_row(conn, character_id)
        if not row:
            return None
        access = row["access_token"]
        refresh = row["refresh_token"]
        expires = row["token_expires_at"] or 0
        if access and time.time() < expires:
            return access
        if not refresh:
            return None
        if time.time() - _invalid_since.get(int(character_id), 0.0) < _INVALID_RETRY_S:
            return None         # rejected moments ago; only a re-login helps

        try:
            r = httpx.post(
                TOKEN_ENDPOINT,
                data={
                    "grant_type":    "refresh_token",
                    "refresh_token": refresh,
                    "client_id":     client_id,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=15,
            )
        except Exception as exc:
            print(f"[token] refresh request failed for {character_id}: {exc!r}", flush=True)
            return None
        if r.status_code != 200:
            print(f"[token] refresh rejected for {character_id}: HTTP {r.status_code} "
                  f"{r.text[:200]}", flush=True)
            # 400 invalid_grant = the refresh token is dead → only a re-login
            # fixes it. Flag it so the UI can prompt. (5xx / timeouts are
            # transient - leave the flag alone so we don't nag on a blip.)
            if r.status_code == 400 and "invalid_grant" in r.text.lower():
                _invalid_refresh.add(int(character_id))
                _invalid_since[int(character_id)] = time.time()
            return None

        resp = r.json()
        new_access = resp["access_token"]
        new_refresh = resp.get("refresh_token", refresh)
        new_expires_at = time.time() + resp.get("expires_in", 1200) - 60

        # Persisting the rotated refresh token is critical: EVE has already
        # invalidated the old one server-side, so if we don't store the new one
        # the character is locked out until re-login. Retry briefly on a lock.
        for _attempt in range(3):
            try:
                conn.execute(
                    """UPDATE characters
                       SET access_token=?, refresh_token=?, token_expires_at=?
                       WHERE character_id=?""",
                    (new_access, new_refresh, new_expires_at, int(character_id)),
                )
                conn.commit()
                break
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() and _attempt < 2:
                    time.sleep(0.5)
                    continue
                print(f"[token] failed to persist refreshed token for "
                      f"{character_id}: {exc!r}", flush=True)
                break
        clear_refresh_invalid(character_id)   # refresh succeeded → token is alive
        return new_access
