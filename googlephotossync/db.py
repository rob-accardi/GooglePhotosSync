"""The SQLite database (library.db in the data folder; see settings.DATA_DIR) holding everything scraped."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

from .google.format import CHANGES_FIELDS, Album, GoogleItem
from .local.computer import computer_id, computer_name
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
    delta_checked INTEGER,  -- full scrape only: 1 if it checked what "get changes" missed
    -- Full scrape only; lets a stopped or failed full scrape be resumed by a later run:
    first_run_id  INTEGER,  -- the run this full scrape began in (itself, unless resumed)
    scrape_started TEXT,    -- when the full scrape began; items not seen since then are removed
    page_id       TEXT,     -- next library page to read; NULL for the first page
    library_source INTEGER, -- which part page_id is in: 1 = main library, 2 = archive
    new_token     TEXT,     -- delta token to save once the whole library has been read
    token_issued  TEXT
);

-- Every failed request to Google, for reviewing rate limits and other problems
CREATE TABLE IF NOT EXISTS request_errors (
    id            INTEGER PRIMARY KEY,
    time          TEXT NOT NULL,
    account       TEXT,
    run_id        INTEGER,          -- scrape_runs.id
    rpcid         TEXT,             -- which request (see format.py RPC_*)
    attempt       INTEGER,          -- 1 = first try, 2+ = retries
    http_status   INTEGER,          -- NULL if no answer came back
    error         TEXT,
    retry_after   INTEGER,          -- seconds, from Google's Retry-After header
    headers       TEXT,             -- response headers, JSON
    body          TEXT,             -- start of the response body
    request_number INTEGER,         -- how many requests this run had sent, this one included
    client_seconds INTEGER,         -- seconds since this run's first request
    requests_last_hour INTEGER      -- requests this run sent in the hour up to this one
);

-- Accounts Google has rate-limited (HTTP 429); no runs until wait_until
CREATE TABLE IF NOT EXISTS rate_limits (
    account       TEXT PRIMARY KEY,
    strikes       INTEGER NOT NULL,  -- 429s in a row with no successful run between
    last_429      TEXT NOT NULL,
    wait_until    TEXT NOT NULL
);

-- What a full scrape found that "get changes" had missed
CREATE TABLE IF NOT EXISTS delta_misses (
    run_id      INTEGER NOT NULL,  -- the full scrape (scrape_runs.id)
    media_key   TEXT NOT NULL,
    problem     TEXT NOT NULL,     -- new, changed, removed
    details     TEXT               -- for changed: which fields, with database and Google values
);

CREATE TABLE IF NOT EXISTS albums (
    account     TEXT NOT NULL,
    media_key   TEXT NOT NULL,  -- Google's ID for the album
    title       TEXT,
    item_count  INTEGER,        -- how many of the user's own items it holds
    is_shared   INTEGER,        -- 1/0
    is_mine     INTEGER,        -- 0 for an album shared with the user (none of their items in it);
                                -- kept only so the next run can skip it, never shown
    modified    TEXT,           -- when Google says the album last changed
    first_seen  TEXT NOT NULL,
    last_seen   TEXT NOT NULL,
    items_read  TEXT,           -- when album_items was last filled for it
    removed     TEXT,           -- when we learned it was deleted; NULL if still there
    PRIMARY KEY (account, media_key)
);

-- Which items are in which album. An item can be in many albums.
-- Only the user's own items (ones in google_items); other people's are left out.
CREATE TABLE IF NOT EXISTS album_items (
    account     TEXT NOT NULL,
    album_key   TEXT NOT NULL,  -- albums.media_key
    media_key   TEXT NOT NULL,  -- google_items.media_key
    position    INTEGER,        -- order within the album, from 0
    PRIMARY KEY (account, album_key, media_key)
);
CREATE INDEX IF NOT EXISTS album_items_by_item ON album_items (account, media_key);

-- Each computer that has scanned folders (see local/computer.py)
CREATE TABLE IF NOT EXISTS computers (
    id          TEXT PRIMARY KEY,  -- Windows' ID for the computer; stays the same if it's renamed
    name        TEXT NOT NULL,     -- the computer's name when the app last ran on it
    last_seen   TEXT NOT NULL
);

-- Photos and videos in the folders on each computer (see local/folders.py)
CREATE TABLE IF NOT EXISTS local_files (
    computer      TEXT NOT NULL,  -- computers.id
    path          TEXT NOT NULL,  -- full path
    folder        TEXT NOT NULL,  -- the folder it's in
    name          TEXT NOT NULL,  -- file name
    kind          TEXT NOT NULL,  -- photo or video
    size          INTEGER,        -- bytes
    modified      TEXT,           -- date modified, ISO, UTC
    -- Read through Windows (local/details.py); only re-read when size or date modified changes:
    media_created TEXT,           -- ISO, UTC: "Media created" for videos, "Date taken" for photos
    duration_ms   INTEGER,        -- videos only
    video_format  TEXT,           -- e.g. HEVC, H264, MPG2
    width         INTEGER,
    height        INTEGER,
    title         TEXT,
    comment       TEXT,
    details_read  TEXT,           -- when the above were read; NULL if not yet
    details_error TEXT,           -- why Windows couldn't read them, if it couldn't
    sha1          TEXT,           -- fingerprint of the whole file, hex; Google's dedup key is the same
                                  -- fingerprint of the file as uploaded (see matching.py)
    windows_user  TEXT,           -- who ran the scan that found it
    first_seen    TEXT NOT NULL,
    last_seen     TEXT NOT NULL,
    PRIMARY KEY (computer, path)
);

-- Google items paired with local files (see matching.py). A pair is kept once found, even if
-- either file changes later (e.g. details written into it), until one side is gone.
CREATE TABLE IF NOT EXISTS matches (
    account     TEXT NOT NULL,  -- google_items.account
    media_key   TEXT NOT NULL,  -- google_items.media_key
    computer    TEXT NOT NULL,  -- computers.id
    path        TEXT NOT NULL,  -- local_files.path
    method      TEXT NOT NULL,  -- fingerprint (same file), name (same name and length/date/size),
                                -- or manual (paired by the user in the "Only on Google" report)
    matched     TEXT NOT NULL,  -- when the pair was found
    checked     TEXT,           -- when the user said it's right ("Pairs to check" review, or paired by hand);
                                -- checked pairs are left out of "Pairs to check"
    PRIMARY KEY (account, media_key, computer, path)
);
CREATE INDEX IF NOT EXISTS matches_by_file ON matches (computer, path);

-- Pairs the user unpaired in the "Pairs to check" report: matching.py never pairs them again,
-- and the "Only on Google" report no longer suggests the file for the item.
CREATE TABLE IF NOT EXISTS rejected_pairs (
    account     TEXT NOT NULL,
    media_key   TEXT NOT NULL,
    computer    TEXT NOT NULL,
    path        TEXT NOT NULL,
    rejected    TEXT NOT NULL,  -- when the user unpaired them
    PRIMARY KEY (account, media_key, computer, path)
);

CREATE TABLE IF NOT EXISTS local_scans (
    id            INTEGER PRIMARY KEY,
    computer      TEXT NOT NULL,  -- computers.id
    started       TEXT NOT NULL,
    finished      TEXT,
    status        TEXT NOT NULL,  -- running, done, stopped, failed
    files_seen    INTEGER NOT NULL DEFAULT 0,
    details_read  INTEGER NOT NULL DEFAULT 0,  -- files whose details were (re-)read
    removed       INTEGER NOT NULL DEFAULT 0,  -- files gone since the last scan
    error         TEXT
);

-- Albums the app made to hold the items missing from a computer, for downloading them (google/scrape.py
-- "album" runs; the only change the app makes to the account). One row per album per run: the items are
-- split across albums so each stays under Google's item limit and a manageable zip size.
CREATE TABLE IF NOT EXISTS download_albums (
    run_id      INTEGER NOT NULL,     -- scrape_runs.id of the run that filled it
    part        INTEGER NOT NULL,     -- 1, 2, ...: which of the run's albums
    account     TEXT NOT NULL,
    computer    TEXT NOT NULL,        -- computers.id the items were missing from
    album_key   TEXT,                 -- Google's ID for the album; NULL until it's made
    title       TEXT NOT NULL,
    items_total INTEGER NOT NULL,
    size_total  INTEGER NOT NULL,     -- bytes
    items_added INTEGER NOT NULL DEFAULT 0,
    old_items   INTEGER,              -- a "waiting" run: items still in this album from last time
    skipped     TEXT,                 -- JSON list of media keys Google wouldn't add (e.g. deleted since the last sync)
    planned     TEXT,                 -- JSON list of the media keys meant for this album, in order,
                                      -- so a stopped or failed run can be continued
    PRIMARY KEY (run_id, part)
);

-- The gJL1hd delta token for each account: send it to get changes made after it was issued
CREATE TABLE IF NOT EXISTS delta_tokens (
    account     TEXT PRIMARY KEY,
    token       TEXT NOT NULL,
    issued      TEXT NOT NULL
);
"""

_tables_ready = False  # SCHEMA and _update_old_tables have run since the app started


def connect() -> sqlite3.Connection:
    """Bringing the tables up to date writes to the database, so it's done once, by the first
    connection, not each time: a write waits for every read in other threads to finish."""
    global _tables_ready
    ensure_data_dir()
    conn = sqlite3.connect(DB_FILE, timeout=30)  # wait up to 30 s for another thread's write
    conn.row_factory = sqlite3.Row
    if not _tables_ready:
        try:
            conn.executescript(SCHEMA)
            _update_old_tables(conn)
        except BaseException:
            conn.close()  # an unfinished write left open would block the database for everyone
            raise
        _tables_ready = True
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
    for column in ("first_run_id INTEGER", "scrape_started TEXT", "page_id TEXT", "library_source INTEGER",
                   "new_token TEXT", "token_issued TEXT"):
        if column.split()[0] not in run_columns:
            conn.execute(f"ALTER TABLE scrape_runs ADD COLUMN {column}")
    if "part" not in _columns(conn, "download_albums"):
        # the first version held one album per run; no app version filled it on a real account
        conn.execute("DROP TABLE download_albums")
        conn.executescript(SCHEMA)
    album_columns_now = _columns(conn, "download_albums")
    for column in ("skipped TEXT", "planned TEXT"):
        if column.split()[0] not in album_columns_now:
            conn.execute(f"ALTER TABLE download_albums ADD COLUMN {column}")
    if "checked" not in _columns(conn, "matches"):
        conn.execute("ALTER TABLE matches ADD COLUMN checked TEXT")
        conn.execute("UPDATE matches SET checked = matched WHERE method = 'manual'")
    if "sha1" not in _columns(conn, "local_files"):
        conn.execute("ALTER TABLE local_files ADD COLUMN sha1 TEXT")
    album_columns = _columns(conn, "albums")
    for column in ("is_mine INTEGER", "modified TEXT"):
        if column.split()[0] not in album_columns:
            conn.execute(f"ALTER TABLE albums ADD COLUMN {column}")
    conn.execute("UPDATE albums SET is_mine = 1 WHERE is_mine IS NULL")  # only the user's own were saved before
    _record_computer(conn)
    old = [c for c in ("raw_library", "raw_details", "is_archived", "is_favorite") if c in item_columns]
    for column in old:
        conn.execute(f"ALTER TABLE google_items DROP COLUMN {column}")
    conn.commit()
    if old:
        conn.execute("VACUUM")  # give the freed space back to the disk


def _record_computer(conn: sqlite3.Connection) -> None:
    """Add this computer to the computers table, or update its name if it was renamed. The first
    time, also move its rows over from the computer's name, which tagged them before."""
    id_, name = computer_id(), computer_name()
    known = conn.execute("SELECT name FROM computers WHERE id = ?", (id_,)).fetchone()
    if known and known["name"] == name:
        return
    if not known:
        for table in ("local_files", "matches", "local_scans"):
            conn.execute(f"UPDATE {table} SET computer = ? WHERE computer = ?", (id_, name))
    conn.execute("INSERT INTO computers (id, name, last_seen) VALUES (?, ?, ?) "
                 "ON CONFLICT (id) DO UPDATE SET name = excluded.name, last_seen = excluded.last_seen",
                 (id_, name, _now()))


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


def library_ids(conn: sqlite3.Connection, account: str) -> tuple[set[str], dict[str, str]]:
    """For every item in the account's library (not removed): the set of IDs, and each
    dedup key mapped to the ID. Items in albums can have their own IDs, so they're
    matched to the library by dedup key."""
    rows = conn.execute("SELECT media_key, dedup_key FROM google_items WHERE account = ? AND removed IS NULL",
                        (account,)).fetchall()
    return {r["media_key"] for r in rows}, {r["dedup_key"]: r["media_key"] for r in rows if r["dedup_key"]}


def album_states(conn: sqlite3.Connection, account: str) -> dict[str, sqlite3.Row]:
    """The account's saved albums by ID, with when Google said each last changed."""
    return {row["media_key"]: row for row in conn.execute(
        "SELECT media_key, modified, items_read FROM albums WHERE account = ?", (account,))}


def touch_album(conn: sqlite3.Connection, account: str, album: Album) -> None:
    """The album is unchanged since its items were read: only note it's still there."""
    with conn:
        conn.execute("UPDATE albums SET title = ?, is_shared = ?, last_seen = ?, removed = NULL "
                     "WHERE account = ? AND media_key = ?",
                     (album.title, int(album.is_shared), _now(), account, album.media_key))


def save_album(conn: sqlite3.Connection, account: str, album: Album, media_keys: list[str], is_mine: bool) -> None:
    """Add or update the album and replace its item list with `media_keys`, in album order."""
    now = _now()
    modified = album.modified.isoformat() if album.modified else None
    with conn:
        conn.execute(
            "INSERT INTO albums (account, media_key, title, item_count, is_shared, is_mine, modified, "
            "first_seen, last_seen, items_read) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (account, media_key) DO UPDATE SET title = excluded.title, "
            "item_count = excluded.item_count, is_shared = excluded.is_shared, is_mine = excluded.is_mine, "
            "modified = excluded.modified, last_seen = excluded.last_seen, items_read = excluded.items_read, "
            "removed = NULL",
            (account, album.media_key, album.title, len(media_keys), int(album.is_shared), int(is_mine), modified,
             now, now, now),
        )
        conn.execute("DELETE FROM album_items WHERE account = ? AND album_key = ?", (account, album.media_key))
        conn.executemany(
            "INSERT OR IGNORE INTO album_items (account, album_key, media_key, position) VALUES (?, ?, ?, ?)",
            [(account, album.media_key, key, i) for i, key in enumerate(media_keys)],
        )


def mark_unseen_albums_removed(conn: sqlite3.Connection, account: str, since: str) -> None:
    """After reading the whole albums list: mark albums it didn't have as removed and drop their item lists."""
    where = "account = ? AND last_seen < ? AND removed IS NULL"
    with conn:
        conn.execute(f"DELETE FROM album_items WHERE account = ? AND album_key IN "
                     f"(SELECT media_key FROM albums WHERE {where})", (account, account, since))
        conn.execute(f"UPDATE albums SET removed = ? WHERE {where}", (_now(), account, since))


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
            "WHERE m.run_id = ? ORDER BY m.problem, i.file_name",
            (run["account"], run.get("first_run_id") or run["id"]))]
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


def start_run(conn: sqlite3.Connection, kind: str, account: str | None) -> int:
    """`account` is the profile's last known account, so a run that fails before Chrome
    opens still shows for it; the run replaces it with the account Chrome is logged in to."""
    with conn:
        return conn.execute(
            "INSERT INTO scrape_runs (kind, account, started, status) VALUES (?, ?, ?, 'running')",
            (kind, account, _now())
        ).lastrowid


def update_run(conn: sqlite3.Connection, run_id: int, **fields) -> None:
    if fields.get("status") in ("done", "stopped", "failed"):
        fields["finished"] = _now()
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with conn:
        conn.execute(f"UPDATE scrape_runs SET {assignments} WHERE id = :id", {**fields, "id": run_id})


def find_resumable_full_scrape(conn: sqlite3.Connection, account: str, before_run: int | None = None) -> dict | None:
    """The account's last full scrape (before run `before_run`, if given), if it ended
    before reading the whole library."""
    row = conn.execute("SELECT * FROM scrape_runs WHERE kind = 'full' AND account = ? AND id < ? "
                       "ORDER BY id DESC LIMIT 1", (account, before_run or 2**62)).fetchone()
    # no library_source: stopped before the library was read in two parts, so its page ID can't be used
    if row and row["status"] != "done" and row["scrape_started"] and row["library_source"]:
        return dict(row)
    return None


def log_request_error(conn: sqlite3.Connection, run_id: int, account: str | None, details: dict) -> None:
    """`details` comes from GooglePhotosClient: one failed request."""
    row = {**details, "headers": json.dumps(details["headers"]) if details.get("headers") else None,
           "time": _now(), "account": account, "run_id": run_id}
    columns = ["time", "account", "run_id", "rpcid", "attempt", "http_status", "error", "retry_after",
               "headers", "body", "request_number", "client_seconds", "requests_last_hour"]
    with conn:
        conn.execute(f"INSERT INTO request_errors ({', '.join(columns)}) "
                     f"VALUES ({', '.join(':' + c for c in columns)})", {c: row.get(c) for c in columns})


# How long to wait after the 1st, 2nd and 3rd+ 429 in a row
RATE_LIMIT_WAITS = [timedelta(hours=1), timedelta(hours=4), timedelta(hours=24)]


def record_rate_limit(conn: sqlite3.Connection, account: str, retry_after_seconds: int | None) -> str:
    """Note a 429 and work out how long to wait; returns the wait_until time.
    Waits longer each time in a row, or as long as Google's Retry-After asked if that's longer."""
    row = conn.execute("SELECT strikes FROM rate_limits WHERE account = ?", (account,)).fetchone()
    strikes = (row["strikes"] if row else 0) + 1
    wait = RATE_LIMIT_WAITS[min(strikes, len(RATE_LIMIT_WAITS)) - 1]
    if retry_after_seconds:
        wait = max(wait, timedelta(seconds=retry_after_seconds))
    now = datetime.now()
    wait_until = (now + wait).isoformat(timespec="seconds")
    with conn:
        conn.execute(
            "INSERT INTO rate_limits (account, strikes, last_429, wait_until) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (account) DO UPDATE SET strikes = excluded.strikes, last_429 = excluded.last_429, "
            "wait_until = excluded.wait_until",
            (account, strikes, now.isoformat(timespec="seconds"), wait_until),
        )
    return wait_until


def clear_rate_limit(conn: sqlite3.Connection, account: str) -> None:
    """After a run that finished without a 429: the next 429 starts again at the shortest wait."""
    with conn:
        conn.execute("DELETE FROM rate_limits WHERE account = ?", (account,))


def rate_limited_until(account: str | None) -> str | None:
    """When the account may send requests again, or None if it isn't waiting."""
    if not account:
        return None
    with closing(connect()) as conn:
        row = conn.execute("SELECT wait_until FROM rate_limits WHERE account = ?", (account,)).fetchone()
    return row["wait_until"] if row and row["wait_until"] > _now() else None


def last_run(account: str | None) -> dict | None:
    """The account's newest run that read the library (not one that made a download album)."""
    if not account:
        return None
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM scrape_runs WHERE account = ? AND kind != 'album' "
                           "ORDER BY id DESC LIMIT 1", (account,)).fetchone()
        return dict(row) if row else None


def account_totals(account: str | None, computer: str) -> dict | None:
    """Item counts for one account, or None if it has no items yet. on_computer counts the items
    paired with a file on the given computer."""
    if not account:
        return None
    with closing(connect()) as conn:
        row = conn.execute("""
            SELECT i.account,
                   SUM(removed IS NULL) AS items,
                   SUM(removed IS NULL AND kind = 'video') AS videos,
                   SUM(removed IS NULL AND kind = 'photo') AS photos,
                   SUM(removed IS NULL AND takes_up_space = 1) AS takes_up_space,
                   SUM(removed IS NOT NULL) AS removed,
                   t.issued AS delta_token_issued,
                   (SELECT COUNT(*) FROM albums a WHERE a.account = i.account AND a.removed IS NULL AND a.is_mine = 1) AS albums,
                   (SELECT COUNT(DISTINCT m.media_key) FROM matches m WHERE m.account = i.account
                    AND m.computer = :computer) AS on_computer,
                   (SELECT COUNT(*) FROM matches m WHERE m.account = i.account AND m.computer = :computer
                    AND m.method != 'fingerprint' AND m.checked IS NULL) AS to_check
            FROM google_items i LEFT JOIN delta_tokens t ON t.account = i.account
            WHERE i.account = :account GROUP BY i.account
        """, {"computer": computer, "account": account}).fetchone()
        return dict(row) if row else None


def local_file_states(conn: sqlite3.Connection, computer: str) -> dict[str, tuple]:
    """For every saved file on the computer: path -> (size, modified, details_read, sha1)."""
    return {r["path"]: (r["size"], r["modified"], r["details_read"], r["sha1"]) for r in conn.execute(
        "SELECT path, size, modified, details_read, sha1 FROM local_files WHERE computer = ?", (computer,))}


def save_local_files(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """Add or update files. A row with details_read None keeps the details already saved;
    one with sha1 None keeps the fingerprint already saved."""
    now = _now()
    base = ["computer", "path", "folder", "name", "kind", "size", "modified", "windows_user"]
    details = ["media_created", "duration_ms", "video_format", "width", "height", "title", "comment",
               "details_read", "details_error"]
    columns = base + details + ["sha1", "first_seen", "last_seen"]
    sql = (f"INSERT INTO local_files ({', '.join(columns)}) VALUES ({', '.join(':' + c for c in columns)}) "
           "ON CONFLICT (computer, path) DO UPDATE SET "
           + ", ".join(f"{c} = excluded.{c}" for c in base[2:] + ["last_seen"])
           + ", " + ", ".join(f"{c} = CASE WHEN excluded.details_read IS NULL THEN {c} ELSE excluded.{c} END"
                              for c in details)
           + ", sha1 = COALESCE(excluded.sha1, sha1)")
    with conn:
        conn.executemany(sql, [{**{c: None for c in details}, "sha1": None, **row, "first_seen": now, "last_seen": now}
                               for row in rows])


def remove_local_files(conn: sqlite3.Connection, computer: str, paths: list[str]) -> None:
    with conn:
        conn.executemany("DELETE FROM local_files WHERE computer = ? AND path = ?", [(computer, p) for p in paths])
        conn.executemany("DELETE FROM matches WHERE computer = ? AND path = ?", [(computer, p) for p in paths])
        conn.executemany("DELETE FROM rejected_pairs WHERE computer = ? AND path = ?", [(computer, p) for p in paths])


def start_local_scan(conn: sqlite3.Connection, computer: str) -> int:
    with conn:
        return conn.execute("INSERT INTO local_scans (computer, started, status) VALUES (?, ?, 'running')",
                            (computer, _now())).lastrowid


def update_local_scan(conn: sqlite3.Connection, scan_id: int, **fields) -> None:
    if fields.get("status") in ("done", "stopped", "failed"):
        fields["finished"] = _now()
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with conn:
        conn.execute(f"UPDATE local_scans SET {assignments} WHERE id = :id", {**fields, "id": scan_id})


def last_local_scan(computer: str) -> dict | None:
    with closing(connect()) as conn:
        row = conn.execute("SELECT * FROM local_scans WHERE computer = ? ORDER BY id DESC LIMIT 1",
                           (computer,)).fetchone()
    return dict(row) if row else None


def local_totals(computer: str) -> dict:
    with closing(connect()) as conn:
        row = conn.execute("""
            SELECT SUM(kind = 'photo') AS photos, SUM(kind = 'video') AS videos, SUM(size) AS size,
                   SUM(details_error IS NOT NULL) AS unreadable,
                   (SELECT COUNT(DISTINCT path) FROM matches m WHERE m.computer = ?) AS on_google
            FROM local_files WHERE computer = ?""", (computer, computer)).fetchone()
    return dict(row)


def thumbnail_url(account: str, media_key: str) -> str | None:
    with closing(connect()) as conn:
        row = conn.execute("SELECT thumbnail_url FROM google_items WHERE account = ? AND media_key = ?",
                           (account, media_key)).fetchone()
    return row["thumbnail_url"] if row else None


def is_local_file(computer: str, path: str) -> bool:
    """Whether a scan of this computer found the file."""
    with closing(connect()) as conn:
        return conn.execute("SELECT 1 FROM local_files WHERE computer = ? AND path = ?",
                            (computer, path)).fetchone() is not None


def pair_by_hand(account: str, computer: str, pairs: list[tuple[str, str]]) -> int:
    """Pair Google items with local files, given as (media_key, path). Pairs whose item or file
    no longer exists are skipped. Returns how many were added."""
    now = _now()
    with closing(connect()) as conn, conn:
        added = 0
        for media_key, path in pairs:
            exists = conn.execute("""SELECT 1 FROM google_items g, local_files l
                WHERE g.account = ? AND g.media_key = ? AND g.removed IS NULL AND l.computer = ? AND l.path = ?""",
                (account, media_key, computer, path)).fetchone()
            if not exists:
                continue
            conn.execute("DELETE FROM rejected_pairs WHERE account = ? AND media_key = ? AND computer = ? AND path = ?",
                         (account, media_key, computer, path))
            added += conn.execute("INSERT OR IGNORE INTO matches (account, media_key, computer, path, method, matched, "
                                  "checked) VALUES (?, ?, ?, ?, 'manual', ?, ?)",
                                  (account, media_key, computer, path, now, now)).rowcount
        return added


def check_pair(account: str, computer: str, media_key: str, path: str) -> None:
    """The user says the pair is right: leave it out of "Pairs to check"."""
    with closing(connect()) as conn, conn:
        conn.execute("UPDATE matches SET checked = ? WHERE account = ? AND media_key = ? AND computer = ? AND path = ?",
                     (_now(), account, media_key, computer, path))


def unpair(account: str, computer: str, media_key: str, path: str) -> None:
    """Remove a pair (if there is one) and remember it, so it isn't made or suggested again."""
    with closing(connect()) as conn, conn:
        conn.execute("DELETE FROM matches WHERE account = ? AND media_key = ? AND computer = ? AND path = ?",
                     (account, media_key, computer, path))
        conn.execute("INSERT OR REPLACE INTO rejected_pairs (account, media_key, computer, path, rejected) "
                     "VALUES (?, ?, ?, ?, ?)", (account, media_key, computer, path, _now()))


def save_download_albums(conn: sqlite3.Connection, run_id: int, account: str, computer: str,
                         albums: list[dict]) -> None:
    """albums: {part, title, items_total, size_total, and optionally album_key, old_items, items_added,
    skipped, planned}"""
    defaults = {"album_key": None, "old_items": None, "items_added": 0, "skipped": None, "planned": None}
    with conn:
        conn.executemany("""INSERT INTO download_albums (run_id, part, account, computer, title, album_key,
                items_total, size_total, old_items, items_added, skipped, planned)
            VALUES (:run_id, :part, :account, :computer, :title, :album_key,
                :items_total, :size_total, :old_items, :items_added, :skipped, :planned)""",
            [{**defaults, **a, "run_id": run_id, "account": account, "computer": computer} for a in albums])


def update_download_album(conn: sqlite3.Connection, run_id: int, part: int, **fields) -> None:
    assignments = ", ".join(f"{name} = :{name}" for name in fields)
    with conn:
        conn.execute(f"UPDATE download_albums SET {assignments} WHERE run_id = :run_id AND part = :part",
                     {**fields, "run_id": run_id, "part": part})


def previous_download_albums(conn: sqlite3.Connection, account: str, computer: str) -> list[dict]:
    """The albums the app made for this computer, by part: {part: {album_key, title}}, newest first
    when a part was made more than once."""
    rows = conn.execute("""SELECT part, album_key, title FROM download_albums
        WHERE account = ? AND computer = ? AND album_key IS NOT NULL ORDER BY run_id DESC""",
        (account, computer)).fetchall()
    albums: dict[int, dict] = {}
    for r in rows:
        albums.setdefault(r["part"], dict(r))
    return [albums[part] for part in sorted(albums)]


def unfinished_download_run(account: str, computer: str) -> list[dict] | None:
    """The albums of the newest download-album run, if it stopped or failed before filling them all."""
    with closing(connect()) as conn:
        run = conn.execute("""SELECT r.id, r.status FROM scrape_runs r WHERE r.kind = 'album' AND EXISTS (
            SELECT 1 FROM download_albums d WHERE d.run_id = r.id AND d.account = ? AND d.computer = ?)
            ORDER BY r.id DESC LIMIT 1""", (account, computer)).fetchone()
        if not run or run["status"] not in ("stopped", "failed"):
            return None
        return [dict(r) for r in conn.execute(
            "SELECT part, title, album_key, items_total, size_total, items_added, skipped, planned "
            "FROM download_albums WHERE run_id = ? ORDER BY part", (run["id"],))]


def last_download_run(account: str | None, computer: str) -> dict | None:
    """The newest run that filled download albums for this computer, with its albums."""
    if not account:
        return None
    with closing(connect()) as conn:
        run = conn.execute("""SELECT r.id AS run_id, r.started, r.finished, r.status, r.error FROM scrape_runs r
            WHERE r.kind = 'album' AND EXISTS (SELECT 1 FROM download_albums d WHERE d.run_id = r.id
                AND d.account = ? AND d.computer = ?) ORDER BY r.id DESC LIMIT 1""", (account, computer)).fetchone()
        if not run:
            return None
        albums = [dict(r) for r in conn.execute(
            "SELECT part, title, album_key, items_total, size_total, items_added, old_items, skipped "
            "FROM download_albums WHERE run_id = ? ORDER BY part", (run["run_id"],))]
        skipped_keys = [k for a in albums for k in json.loads(a.pop("skipped") or "[]")]
        marks = ",".join("?" * len(skipped_keys))
        skipped = [dict(r) for r in conn.execute(
            f"SELECT media_key, file_name FROM google_items WHERE account = ? AND media_key IN ({marks})",
            (account, *skipped_keys))] if skipped_keys else []
    return {**dict(run), "albums": albums, "skipped": skipped}


def download_albums_left(account: str | None) -> list[dict]:
    """The albums the app made for downloading that are still on Google as far as the app knows:
    every album that no Sync now has found deleted since it was made. {album_key, title}"""
    if not account:
        return []
    with closing(connect()) as conn:
        # when Sync now last read the albums list
        list_read = conn.execute("SELECT MAX(last_seen) FROM albums WHERE account = ?", (account,)).fetchone()[0]
        rows = conn.execute("""SELECT d.album_key, MAX(d.title) AS title, MAX(r.started) AS made,
                a.media_key IS NOT NULL AS known, a.removed
            FROM download_albums d JOIN scrape_runs r ON r.id = d.run_id
            LEFT JOIN albums a ON a.account = d.account AND a.media_key = d.album_key
            WHERE d.account = ? AND d.album_key IS NOT NULL
            GROUP BY d.album_key ORDER BY d.computer, MIN(d.part)""", (account,)).fetchall()
    # an album Sync now hasn't seen is still there if it was made after the last sync
    return [{"album_key": r["album_key"], "title": r["title"]} for r in rows
            if not r["removed"] and (r["known"] or not list_read or list_read < r["made"])]


def unreadable_local_files(computer: str, limit: int = 200) -> list[dict]:
    """Files whose details Windows couldn't read, with why."""
    with closing(connect()) as conn:
        return [dict(r) for r in conn.execute(
            "SELECT path, details_error FROM local_files WHERE computer = ? AND details_error IS NOT NULL "
            "ORDER BY path LIMIT ?", (computer, limit))]


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
