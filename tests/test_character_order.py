"""Dashboard character cards can be dragged into an order the app keeps."""
from __future__ import annotations

import re
import sqlite3
import time

import pytest

from app.auth import token_store

ALPHA, BETA = 900000001, 900000002


@pytest.fixture
def restore_order(app_module):
    yield
    conn = app_module.get_conn()
    try:
        conn.execute("UPDATE characters SET sort_order=NULL")
        conn.commit()
    finally:
        conn.close()


def _mem_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("""CREATE TABLE characters (
        character_id INTEGER PRIMARY KEY, character_name TEXT NOT NULL,
        refresh_token TEXT NOT NULL, access_token TEXT, token_expires_at REAL,
        corporation_id INTEGER, last_sync_at REAL, added_at REAL NOT NULL)""")
    now = time.time()
    for i, (cid, name) in enumerate([(1, "A"), (2, "B"), (3, "C")]):
        conn.execute("INSERT INTO characters (character_id, character_name, refresh_token,"
                     " added_at) VALUES (?,?,?,?)", (cid, name, "x", now + i))
    return conn


def test_old_table_gets_the_column_and_keeps_added_order(monkeypatch):
    monkeypatch.setattr(token_store, "_migrate_legacy_json", lambda conn: None)
    conn = _mem_db()
    token_store.ensure_characters_table(conn)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(characters)")}
    assert "sort_order" in cols
    assert [c for c, _ in token_store.list_characters(conn)] == [1, 2, 3]
    token_store.ensure_characters_table(conn)      # idempotent


def test_saved_order_wins_and_unplaced_characters_go_last(monkeypatch):
    monkeypatch.setattr(token_store, "_migrate_legacy_json", lambda conn: None)
    conn = _mem_db()
    token_store.ensure_characters_table(conn)
    token_store.set_character_order(conn, [3, 1, 999, 3])   # unknown + duplicate skipped
    assert [c for c, _ in token_store.list_characters(conn)] == [3, 1, 2]
    conn.execute("INSERT INTO characters (character_id, character_name, refresh_token,"
                 " added_at) VALUES (4, 'D', 'x', ?)", (time.time() + 10,))
    assert [c for c, _ in token_store.list_characters(conn)] == [3, 1, 2, 4]
    token_store.set_character_order(conn, [2])
    assert [c for c, _ in token_store.list_characters(conn)] == [2, 1, 3, 4]


def _card_order(html: str) -> list[int]:
    return [int(x) for x in re.findall(r'class="[^"]*char-col[^"]*" data-cid="(\d+)"', html)]


def test_dashboard_renders_in_saved_order(client, restore_order):
    assert _card_order(client.get("/").text) == [ALPHA, BETA]
    r = client.post("/api/characters/order", json={"order": [BETA, ALPHA]})
    assert r.status_code == 200 and r.json()["ok"]
    html = client.get("/").text
    assert _card_order(html) == [BETA, ALPHA]
    assert html.count('class="btn btn-link p-0 ms-auto char-grip') == 2


def test_order_endpoint_rejects_garbage(client, restore_order):
    assert client.post("/api/characters/order", json={"order": ["x"]}).status_code == 400
    assert client.post("/api/characters/order", json={}).status_code == 400
    assert _card_order(client.get("/").text) == [ALPHA, BETA]
