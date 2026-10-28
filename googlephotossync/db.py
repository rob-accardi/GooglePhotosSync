"""The SQLite database (data/library.db) holding everything scraped."""

import sqlite3
from contextlib import closing
from datetime import datetime

from .google.format import ChangedItem, ItemDetails, LibraryItem
from .settings import DATA_DIR, ensure_data_dir

DB_FILE = DATA_DIR / "library.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS google_items (
    account               TEXT NOT NULL,  -- Google account email
    media_key             TEXT NOT NULL,  -- Google's ID for the item; also in its URL
    dedup_key             TEXT,
    file_name             TEXT,
    description           TEXT,
    taken_utc             TEXT,           -- ISO date/time
    taken_utc_offset_ms   INTEGER,        -- time zone where it was taken
    uploaded_utc          TEXT,
    duration_ms           INTEGER,        -- videos only
    width                 INTEGER,
    height                INTEGER,
    size                  INTEGER,        -- bytes
    takes_up_space        INTEGER,        -- 1/0; NULL if Google didn't say
    space_taken           INTEGER,        -- bytes counted against storage
    is_original_quality   INTEGER,
    is_archived           INTEGER,
    is_favorite           INTEGER,
    is_live_photo         INTEGER,
    thumbnail_url         TEXT,
    first_seen            TEXT NOT NULL,
    last_seen             TEXT NOT NULL,
    last_full_seen        TEXT,           -- last seen by a full scrape; NULL if only "get changes" saw it
    removed               TEXT,           -- when we learned it was trashed/deleted; NULL if still there
    PRIMARY KEY (account, media_key)
);

CREATE TABLE IF NOT EXISTS scrape_runs (
    id          INTEGER PRIMARY KEY,
    account     TEXT,
    kind        TEXT,           -- full (whole library) or changes (delta token)
    started     TEXT NOT NULL,
    finished    TEXT,
    status      TEXT NOT NULL,  -- running, done, stopped, failed
    items_seen  INTEGER NOT NULL DEFAULT 0,
    error       TEXT,
    delta_checked INTEGER   -- full scrape only: 1 if it checked what "get changes" missed
);

-- What a full scrape found that "get changes" had missed
CREATE TABLE IF NOT EXISTS delta_misses (
    run_id      INTEGER NOT NULL,  -- the full scrape (scrape_runs.id)
    media_key   TEXT NOT NULL,
    problem     TEXT NOT NULL,     -- new, changed, removed
    details     TEXT               -- for changed: which fields, with database and Google values
);

-- The gJL1hd delta token for each account: send it to get changes made after it was issued
CREATE TABLE IF NOT EXISTS delta_tokens (
    account     TEXT PRIMARY KEY,
    token       TEXT NOT NULL,
    issued      TEXT NOT NULL
);
"""

_UPSERT_ITEM = """
INSERT INTO google_items (
    account, media_key, dedup_key, file_name, description, taken_utc, taken_utc_offset_ms,
    uploaded_utc, duration_ms, width, height, size, takes_up_space, space_taken,
    is_original_quality, is_archived, is_favorite, is_live_photo, thumbnail_url,
    first_seen, last_seen, last_full_seen
) VALUES (
    :account, :media_key, :dedup_key, :file_name, :description, :taken_utc, :taken_utc_offset_ms,
    :uploaded_utc, :duration_ms, :width, :height, :size, :takes_up_space, :space_taken,
    :is_original_quality, :is_archived, :is_favorite, :is_live_photo, :thumbnail_url,
    :now, :now, :now
)
ON CONFLICT (account, media_key) DO UPDATE SET
    dedup_key = excluded.dedup_key, file_name = excluded.file_name,
    description = excluded.description, taken_utc = excluded.taken_utc,
    taken_utc_offset_ms = excluded.taken_utc_offset_ms, uploaded_utc = excluded.uploaded_utc,
    duration_ms = excluded.duration_ms, width = excluded.width, height = excluded.height,
    size = excluded.size, takes_up_space = excluded.takes_up_space,
    space_taken = excluded.space_taken, is_original_quality = excluded.is_original_quality,
    is_archived = excluded.is_archived, is_favorite = excluded.is_favorite,
    is_live_photo = excluded.is_live_photo, thumbnail_url = excluded.thumbnail_url,
    last_seen = excluded.last_seen, last_full_seen = excluded.last_full_seen, removed = NULL
"""

# Changes from gJL1hd don't include favorite/archived/thumbnail, so those are left as they are
_UPSERT_CHANGED_ITEM = """
INSERT INTO google_items (
    account, media_key, file_name, description, taken_utc, taken_utc_offset_ms, uploaded_utc,
    duration_ms, width, height, size, takes_up_space, space_taken, is_original_quality,
    first_seen, last_seen
) VALUES (
    :account, :media_key, :file_name, :description, :taken_utc, :taken_utc_offset_ms, :uploaded_utc,
    :duration_ms, :width, :height, :size, :takes_up_space, :space_taken, :is_original_quality,
    :now, :now
)
ON CONFLICT (account, media_key) DO UPDATE SET
    file_name = excluded.file_name, description = excluded.description,
    taken_utc = excluded.taken_utc, taken_utc_offset_ms = excluded.taken_utc_offset_ms,
    uploaded_utc = excluded.uploaded_utc, duration_ms = excluded.duration_ms,
    width = excluded.width, height = excluded.height, size = excluded.size,
    takes_up_space = excluded.takes_up_space, space_taken = excluded.space_taken,
    is_original_quality = excluded.is_original_quality,
    last_seen = excluded.last_seen, removed = NULL
"""


def connect() -> sqlite3.Connection:
    ensure_data_dir()
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _update_old_tables(conn)
    return conn


def _update_old_tables(conn: sqlite3.Connection) -> None:
    """Bring tables made by earlier versions of the app up to the current SCHEMA."""
    item_columns = _columns(conn, "google_items")
    if "removed" not in item_columns:
        conn.execute("ALTER TABLE google_items ADD COLUMN removed TEXT")
    if "last_full_seen" not in item_columns:
        conn.execute("ALTER TABLE google_items ADD COLUMN last_full_seen TEXT")
        # until now only full scrapes saved items
        conn.execute("UPDATE google_items SET last_full_seen = last_seen")
    run_columns = _columns(conn, "scrape_runs")
    if "kind" not in run_columns:
        conn.execute("ALTER TABLE scrape_runs ADD COLUMN kind TEXT")
        conn.execute("UPDATE scrape_runs SET kind = 'full'")
    if "delta_checked" not in run_columns:
        conn.execute("ALTER TABLE scrape_runs ADD COLUMN delta_checked INTEGER")
    old = [c for c in ("raw_library", "raw_details") if c in item_columns]
    for column in old:
        conn.execute(f"ALTER TABLE google_items DROP COLUMN {column}")
    conn.commit()
    if old:
        conn.execute("VACUUM")  # give the freed space back to the disk


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def save_items(conn: sqlite3.Connection, account: str, items: list[LibraryItem],
               details: dict[str, ItemDetails]) -> None:
    now = _now()
    rows = [_item_row(account, item, details.get(item.media_key), now) for item in items]
    with conn:
        conn.executemany(_UPSERT_ITEM, rows)


def _item_row(account: str, item: LibraryItem, d: ItemDetails | None, now: str) -> dict:
    return {
        "account": account,
        "media_key": item.media_key,
        "dedup_key": item.dedup_key,
        "file_name": d.file_name if d else None,
        "description": d.description if d else None,
        "taken_utc": _iso(item.taken),
        "taken_utc_offset_ms": item.taken_utc_offset_ms,
        "uploaded_utc": _iso(item.uploaded),
        "duration_ms": item.duration_ms,
        "width": item.width,
        "height": item.height,
        "size": d.size if d else None,
        "takes_up_space": d.takes_up_space if d else None,
        "space_taken": d.space_taken if d else None,
        "is_original_quality": d.is_original_quality if d else None,
        "is_archived": item.is_archived,
        "is_favorite": item.is_favorite,
        "is_live_photo": item.is_live_photo,
        "thumbnail_url": item.thumbnail_url,
        "now": now,
    }


def save_changed_items(conn: sqlite3.Connection, account: str, items: list[ChangedItem]) -> None:
    now = _now()
    rows = [{
        "account": account,
        "media_key": item.media_key,
        "file_name": item.file_name,
        "description": item.description,
        "taken_utc": _iso(item.taken),
        "taken_utc_offset_ms": item.taken_utc_offset_ms,
        "uploaded_utc": _iso(item.uploaded),
        "duration_ms": item.duration_ms,
        "width": item.width,
        "height": item.height,
        "size": item.size,
        "takes_up_space": item.takes_up_space,
        "space_taken": item.space_taken,
        "is_original_quality": item.is_original_quality,
        "now": now,
    } for item in items]
    with conn:
        conn.executemany(_UPSERT_CHANGED_ITEM, rows)


def mark_removed(conn: sqlite3.Connection, account: str, media_keys: list[str]) -> None:
    with conn:
        conn.executemany(
            "UPDATE google_items SET removed = ? WHERE account = ? AND media_key = ? AND removed IS NULL",
            [(_now(), account, key) for key in media_keys],
        )


def mark_unseen_removed(conn: sqlite3.Connection, account: str, since: str) -> list[str]:
    """After a complete full scrape: mark items it didn't see as removed; returns their IDs.

    Items only "get changes" has seen (like the hidden original in a stack) are left
    alone, since the library list that full scrapes read never includes them.
    """
    where = "account = ? AND last_full_seen < ? AND removed IS NULL"
    keys = [row["media_key"] for row in
            conn.execute(f"SELECT media_key FROM google_items WHERE {where}", (account, since))]
    with conn:
        conn.execute(f"UPDATE google_items SET removed = ? WHERE {where}", (_now(), account, since))
    return keys


# Fields both a full scrape and "get changes" fill in, so a difference means "get changes" missed it
_COMPARED_FIELDS = ["file_name", "description", "taken_utc", "taken_utc_offset_ms", "uploaded_utc",
                    "duration_ms", "width", "height", "size", "takes_up_space", "space_taken",
                    "is_original_quality"]


def find_delta_misses(conn: sqlite3.Connection, account: str, items: list[LibraryItem],
                      details: dict[str, ItemDetails]) -> list[dict]:
    """Compare a page from a full scrape with the database, before the page is saved."""
    misses = []
    for item in items:
        row = conn.execute("SELECT * FROM google_items WHERE account = ? AND media_key = ?",
                           (account, item.media_key)).fetchone()
        if row is None:
            misses.append({"media_key": item.media_key, "problem": "new", "details": None})
            continue
        if row["removed"]:
            misses.append({"media_key": item.media_key, "problem": "changed",
                           "details": "marked removed in the database, but still in Google Photos"})
            continue
        new = _item_row(account, item, details.get(item.media_key), "")
        different = [f"{field}: {row[field]!r} -> {new[field]!r}" for field in _COMPARED_FIELDS
                     if _normalize(row[field]) != _normalize(new[field])]
        if different:
            misses.append({"media_key": item.media_key, "problem": "changed", "details": "; ".join(different)})
    return misses


def save_delta_misses(conn: sqlite3.Connection, run_id: int, misses: list[dict]) -> None:
    with conn:
        conn.executemany(
            "INSERT INTO delta_misses (run_id, media_key, problem, details) VALUES (?, ?, ?, ?)",
            [(run_id, m["media_key"], m["problem"], m["details"]) for m in misses],
        )


def delta_check_result(run: dict | None) -> dict | None:
    """For a full scrape that checked "get changes": counts and the items it had missed."""
    if not run or run.get("kind") != "full" or not run.get("delta_checked"):
        return None
    with closing(connect()) as conn:
        misses = [dict(row) for row in conn.execute(
            "SELECT m.media_key, m.problem, m.details, i.file_name FROM delta_misses m "
            "LEFT JOIN google_items i ON i.account = ? AND i.media_key = m.media_key "
            "WHERE m.run_id = ? ORDER BY m.problem, i.file_name", (run["account"], run["id"]))]
    counts = {p: sum(1 for m in misses if m["problem"] == p) for p in ("new", "changed", "removed")}
    return {"counts": counts, "misses": misses[:200]}


def _normalize(value):
    """Treat empty text and missing values alike; compare booleans as 0/1 like SQLite stores them."""
    if value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    return value


def get_delta_token(conn: sqlite3.Connection, account: str) -> str | None:
    row = conn.execute("SELECT token FROM delta_tokens WHERE account = ?", (account,)).fetchone()
    return row["token"] if row else None


def save_delta_token(conn: sqlite3.Connection, account: str, token: str, issued: str) -> None:
    """`issued` is when Google sent the token; later changes show up in "get changes"."""
    with conn:
        conn.execute(
            "INSERT INTO delta_tokens (account, token, issued) VALUES (?, ?, ?) "
            "ON CONFLICT (account) DO UPDATE SET token = excluded.token, issued = excluded.issued",
            (account, token, issued),
        )


def start_run(conn: sqlite3.Connection, kind: str) -> int:
    with conn:
        return conn.execute(
            "INSERT INTO scrape_runs (kind, started, status) VALUES (?, ?, 'running')", (kind, _now())
        ).lastrowid


def update_run(conn: sqlite3.Connection, run_id: int, **fields) -> None:
    if fields.get("status") in ("done", "stopped", "failed"):
        fields["finished"] = _now()
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with conn:
        conn.execute(f"UPDATE scrape_runs SET {assignments} WHERE id = :id", {**fields, "id": run_id})


def last_run() -> dict | None:
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM scrape_runs ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None


def totals_by_account() -> list[dict]:
    with closing(connect()) as conn:
        return [dict(row) for row in conn.execute("""
            SELECT i.account,
                   SUM(removed IS NULL) AS items,
                   SUM(removed IS NULL AND duration_ms IS NOT NULL) AS videos,
                   SUM(removed IS NULL AND duration_ms IS NULL) AS photos,
                   SUM(removed IS NULL AND takes_up_space = 1) AS takes_up_space,
                   SUM(removed IS NOT NULL) AS removed,
                   t.issued AS delta_token_issued
            FROM google_items i LEFT JOIN delta_tokens t ON t.account = i.account
            GROUP BY i.account ORDER BY i.account
        """)]


def _iso(when: datetime | None) -> str | None:
    return when.isoformat() if when else None


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
