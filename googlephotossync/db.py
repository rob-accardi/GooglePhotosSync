"""The SQLite database (data/library.db) holding everything scraped."""

import sqlite3
from contextlib import closing
from datetime import datetime

from .google.format import CHANGES_FIELDS, GoogleItem
from .settings import DATA_DIR, ensure_data_dir

DB_FILE = DATA_DIR / "library.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS google_items (
    account               TEXT NOT NULL,  -- Google account email
    media_key             TEXT NOT NULL,  -- Google's ID for the item; also in its URL
    kind                  TEXT,           -- photo or video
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
    if "kind" not in item_columns:
        conn.execute("ALTER TABLE google_items ADD COLUMN kind TEXT")
        # until now only videos had a duration
        conn.execute("UPDATE google_items SET kind = CASE WHEN duration_ms IS NULL THEN 'photo' ELSE 'video' END")
    run_columns = _columns(conn, "scrape_runs")
    if "kind" not in run_columns:
        conn.execute("ALTER TABLE scrape_runs ADD COLUMN kind TEXT")
        conn.execute("UPDATE scrape_runs SET kind = 'full'")
    if "delta_checked" not in run_columns:
        conn.execute("ALTER TABLE scrape_runs ADD COLUMN delta_checked INTEGER")
    old = [c for c in ("raw_library", "raw_details", "is_archived", "is_favorite") if c in item_columns]
    for column in old:
        conn.execute(f"ALTER TABLE google_items DROP COLUMN {column}")
    conn.commit()
    if old:
        conn.execute("VACUUM")  # give the freed space back to the disk


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def save_items(conn: sqlite3.Connection, account: str, items: list[GoogleItem],
               fields: tuple[str, ...], full_scrape: bool) -> None:
    """Add or update items, writing only the columns in `fields`; other columns keep their values.

    `fields` is one of the *_FIELDS lists in format.py: the fields the request filled in.
    `full_scrape` also sets last_full_seen.
    """
    seen = ["last_seen", "last_full_seen"] if full_scrape else ["last_seen"]
    columns = ["account", "media_key", *fields, "first_seen", *seen]
    sql = (f"INSERT INTO google_items ({', '.join(columns)}) "
           f"VALUES ({', '.join(':' + c for c in columns)}) "
           "ON CONFLICT (account, media_key) DO UPDATE SET "
           + ", ".join(f"{c} = excluded.{c}" for c in [*fields, *seen])
           + ", removed = NULL")
    now = _now()
    rows = [{"account": account, "media_key": item.media_key, **_item_values(item, fields),
             "first_seen": now, "last_seen": now, "last_full_seen": now} for item in items]
    with conn:
        conn.executemany(sql, rows)


def _item_values(item: GoogleItem, fields: tuple[str, ...]) -> dict:
    """The item's values for those fields, as stored in the database."""
    values = {field: getattr(item, field) for field in fields}
    return {field: v.isoformat() if isinstance(v, datetime) else v for field, v in values.items()}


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


def find_delta_misses(conn: sqlite3.Connection, account: str, items: list[GoogleItem]) -> list[dict]:
    """Compare a page from a full scrape with the database, before the page is saved.

    Only CHANGES_FIELDS are compared: "get changes" fills in those, so a difference there
    means it missed something.
    """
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
        new = _item_values(item, CHANGES_FIELDS)
        different = [f"{field}: {row[field]!r} -> {new[field]!r}" for field in CHANGES_FIELDS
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


def get_delta_token_issued(account: str | None) -> str | None:
    """When the account's saved delta token was issued, or None if it has none."""
    if not account:
        return None
    with closing(connect()) as conn:
        row = conn.execute("SELECT issued FROM delta_tokens WHERE account = ?", (account,)).fetchone()
    return row["issued"] if row else None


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
                   SUM(removed IS NULL AND kind = 'video') AS videos,
                   SUM(removed IS NULL AND kind = 'photo') AS photos,
                   SUM(removed IS NULL AND takes_up_space = 1) AS takes_up_space,
                   SUM(removed IS NOT NULL) AS removed,
                   t.issued AS delta_token_issued
            FROM google_items i LEFT JOIN delta_tokens t ON t.account = i.account
            GROUP BY i.account ORDER BY i.account
        """)]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
