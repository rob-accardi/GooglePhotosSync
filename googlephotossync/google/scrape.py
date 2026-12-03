"""Reading the Google Photos library into the database.

Full scrape: goes through the whole library one page (about 300 items) at a time, with one
request for the page and one for those items' details. It reads the main library
first, then the archive, as the website's two views do. Before starting, it gets a
delta token, saved when the scrape finishes.

Get changes: sends the saved delta token to get only items added, changed or trashed
since it was issued, then saves the new delta token.

Albums: reads the albums list, then every album's items, to record which items are in
which albums. "Get changes" doesn't report album changes, so this is a separate run.

Album: makes a new album holding the items missing from this computer, so the user can
download them as one zip (requirement 4.1.1). The only run that changes the account.

Requests are sent one at a time with pauses between them (see client.py) so the
traffic looks like normal use of the website.

If Google answers 429 (too many requests), the run stops and the account must wait
before the next run (see db.record_rate_limit). A full scrape that stopped or failed
is resumed from the page it reached by the next full scrape.
"""

import json
import threading
from datetime import datetime
from contextlib import closing

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from .. import db, matching
from ..local.computer import computer_id
from . import format as gf
from . import pictures, profiles
from .client import GooglePhotosClient, GoogleRequestError, RateLimitedError, WindowClosedError
from ..settings import load_settings

WINDOW_CLOSED_MESSAGE = "The app's browser was closed, so it stopped."
# "changes" is the Sync now run. Both runs read changed albums after the library.
_RUN_TASKS = {"full": "scraping", "changes": "getting changes", "album": "making album"}  # busy labels shown per profile
_stop_requested = threading.Event()
_progress: dict = {}  # how far the current run has got, for the web page
_album_job: dict = {}  # an "album" run's title and media keys


class NoDeltaTokenError(Exception):
    pass


class RateLimitWaitError(Exception):
    """The account is still waiting after a 429."""


def start_full_scrape() -> None:
    _start("full")


def start_get_changes() -> None:
    _start("changes")


# Limits for each download album: Google allows 20,000 items per album, and one album downloads as
# one zip, which is more likely to fail the bigger it gets. The size limit is a guess.
ALBUM_MAX_ITEMS = 20_000
ALBUM_MAX_BYTES = 5_000_000_000


def split_into_albums(items: list[dict]) -> list[list[dict]]:
    """Items ({media_key, size}, in order) split into albums under ALBUM_MAX_ITEMS and ALBUM_MAX_BYTES.
    An item bigger than ALBUM_MAX_BYTES gets an album of its own."""
    albums: list[list[dict]] = []
    size = 0
    for item in items:
        if not albums or len(albums[-1]) >= ALBUM_MAX_ITEMS or (albums[-1] and size + item["size"] > ALBUM_MAX_BYTES):
            albums.append([])
            size = 0
        albums[-1].append(item)
        size += item["size"]
    return albums


def start_make_album(title: str, items: list[dict], empty_old: bool) -> None:
    """Put the items ({media_key, size}) in albums named "<title> 1", "<title> 2", ...
    empty_old: the user agreed to empty the albums from last time if they still have items."""
    if not items:
        raise ValueError("No items to put in an album.")
    _album_job.clear()
    _album_job.update(title=title, albums=split_into_albums(items), empty_old=empty_old)
    _start("album")


def continue_plan(account: str, computer: str, items: list[dict]) -> list[dict] | None:
    """If the last download-album run stopped or failed partway, its albums with the media keys meant
    for each ("keys"), so a new run can carry on where it left off; otherwise None.
    A run from before the planned items were saved is worked out again from `items` (the items
    missing now), but only if they still split into exactly the same albums."""
    parts = db.unfinished_download_run(account, computer)
    if not parts:
        return None
    if all(p["planned"] for p in parts):
        return [{**p, "keys": json.loads(p["planned"])} for p in parts]
    groups = split_into_albums(items)
    if len(groups) != len(parts) or any(
            len(g) != p["items_total"] or sum(i["size"] for i in g) != p["size_total"] for g, p in zip(groups, parts)):
        return None
    return [{**p, "keys": [i["media_key"] for i in g]} for g, p in zip(groups, parts)]


def start_continue_albums(plan: list[dict]) -> None:
    """Carry on filling the albums of a stopped or failed run (plan from continue_plan)."""
    _album_job.clear()
    _album_job.update(plan=plan)
    _start("album")


def stop() -> None:
    """Ask a running full scrape to stop after the page it's working on, or a running
    "get changes" to stop without saving what Google sends."""
    _stop_requested.set()


def status() -> dict:
    name = load_settings().get("selected_profile")
    running = profiles.busy_task(name) in _RUN_TASKS.values()
    account = profiles.get_account(name)  # everything below is for the selected profile's account
    return {
        "running": running,
        "stopping": running and _stop_requested.is_set(),
        "progress": _progress if running else None,
        "last_run": (last_run := db.last_run(account)),
        "delta_check": db.delta_check_result(last_run),
        "totals": db.account_totals(account, computer_id()),
        "download_albums": db.download_albums_left(account),
        # "Get changes" needs a delta token
        "delta_token_issued": db.get_delta_token_issued(account),
        "rate_limited_until": db.rate_limited_until(account),
        "resumable": _resumable_items(account),
    }


def _resumable_items(account: str | None) -> int | None:
    """Items read so far by an unfinished full scrape the next one will resume, or None."""
    if not account:
        return None
    with closing(db.connect()) as conn:
        run = db.find_resumable_full_scrape(conn, account)
    return run["items_seen"] if run else None


def _start(kind: str) -> None:
    name = load_settings().get("selected_profile")
    if not name:
        raise ValueError("Add an account first.")
    pictures.close(name)  # the review page's picture window gives way to a run
    if profiles.busy_task(name):
        raise RuntimeError("This account is busy. Wait for it to finish.")
    if until := db.rate_limited_until(profiles.get_account(name)):
        raise RuntimeError(_wait_message(until))
    _stop_requested.clear()
    # set before the thread starts, so the page's next status check already shows this run
    _progress.clear()
    # expected: the account's item count from earlier runs, for the page's rough percentage
    expected = (db.account_totals(profiles.get_account(name), computer_id()) or {}).get("items")
    _progress.update(kind=kind, items=0, expected=expected, reached_date=None, archive=False, started=_now())
    if kind == "album":
        _progress.update(added=0, total=sum(len(a) for a in _album_job["albums"]) if "albums" in _album_job
                         else sum(len(p["keys"]) for p in _album_job["plan"]))
    profiles.run_in_background(name, _RUN_TASKS[kind], lambda profile: _worker(profile, kind))


def _worker(name: str, kind: str) -> None:
    with closing(db.connect()) as conn:
        run_id = db.start_run(conn, kind, profiles.get_account(name))
        status, error, account = "failed", None, None
        try:
            with sync_playwright() as p:
                browser = profiles.launch_profile(p, name)
                try:
                    page = profiles.open_photos_page(browser)
                    profiles.show_run_notice(browser)
                    account = page.evaluate(profiles.READ_ACCOUNT_JS, gf.PAGE_DATA_ACCOUNT)
                    profiles.note_login(name, account)
                    db.update_run(conn, run_id, account=account)
                    # the profile may be logged in to a different account than last noted
                    if until := db.rate_limited_until(account):
                        raise RateLimitWaitError(_wait_message(until))
                    client = GooglePhotosClient(
                        page, lambda details: db.log_request_error(conn, run_id, account, details))
                    if kind == "album":
                        status = _make_album(conn, run_id, account, client)
                    elif kind == "full":
                        status = _full_scrape(conn, run_id, account, client)
                        if status == "done":
                            # the library part is finished; a later full scrape mustn't resume it
                            db.update_run(conn, run_id, library_source=None)
                    else:
                        status, error = _get_changes(conn, run_id, account, client)
                    if status == "done" and kind != "album":
                        status = _albums_scrape(conn, account, client)
                finally:
                    try:
                        browser.close()
                    except PlaywrightError:
                        pass  # user already closed the window
            if status == "done":
                db.clear_rate_limit(conn, account)
                matching.run(conn, computer_id())
        except RateLimitedError as e:
            until = db.record_rate_limit(conn, account, e.retry_after_seconds)
            error = _wait_message(until)
        except profiles.LoggedOutError as e:
            error = str(e)
            profiles.note_login(name, None)  # the account bar then shows Not logged in and Log in
        except WindowClosedError:
            status, error = "stopped", WINDOW_CLOSED_MESSAGE
        except PlaywrightError as e:
            if "closed" in str(e):  # closed while opening Google Photos
                status, error = "stopped", WINDOW_CLOSED_MESSAGE
            else:
                error = str(e).splitlines()[0]
        except (GoogleRequestError, NoDeltaTokenError, RateLimitWaitError) as e:
            error = str(e).splitlines()[0]
        finally:
            db.update_run(conn, run_id, status=status, error=error)


def _full_scrape(conn, run_id: int, account: str, client: GooglePhotosClient) -> str:
    """Save every library page; returns "done", or "stopped" if the user stopped it.
    Carries on from where the account's last full scrape ended, if it didn't finish."""
    if previous := db.find_resumable_full_scrape(conn, account, before_run=run_id):
        state = {name: previous[name] for name in ("scrape_started", "page_id", "library_source", "new_token",
                                                   "token_issued", "delta_checked", "items_seen")}
        state["first_run_id"] = previous["first_run_id"] or previous["id"]
        _progress["items"] = previous["items_seen"]
    else:
        state = _begin_full_scrape(conn, run_id, account, client)
    db.update_run(conn, run_id, **state)
    started, page_id, check = state["scrape_started"], state["page_id"], state["delta_checked"]
    source = state["library_source"]
    misses_run_id = state["first_run_id"]  # misses from every part of a resumed scrape go together
    resuming = previous is not None
    while True:
        if _stop_requested.is_set():
            return "stopped"
        try:
            library = client.get_library_page(page_id, source)
        except RateLimitedError:
            raise
        except GoogleRequestError:
            if not (resuming and page_id):
                raise
            # Google may no longer accept an old page ID; read the library from the start instead
            page_id, source, resuming, _progress["items"] = None, gf.LIBRARY_MAIN, False, 0
            continue
        resuming = False
        keys = [item.media_key for item in library.items]
        details = {d.media_key: d for d in client.get_item_details(keys)} if keys else {}
        items = [gf.merge_details(item, details.get(item.media_key)) for item in library.items]
        if check:
            db.save_delta_misses(conn, misses_run_id, db.find_delta_misses(conn, account, items))
        db.save_items(conn, account, items, gf.FULL_SCRAPE_FIELDS, full_scrape=True)

        _progress["items"] += len(items)
        # pages go from newest date taken to oldest, so this shows how far back it has got
        dates = [item.taken_utc for item in items if item.taken_utc]
        if dates:
            _progress["reached_date"] = min(dates).date().isoformat()
        page_id = library.next_page_id
        if not page_id and source == gf.LIBRARY_MAIN:
            source = gf.LIBRARY_ARCHIVE  # main library done; now the archive, from its first page
            _progress.update(reached_date=None, archive=True)
        elif not page_id:
            break
        # saved after each page, so a later run can carry on from here
        db.update_run(conn, run_id, items_seen=_progress["items"], page_id=page_id, library_source=source)

    # the whole library was read, so anything not seen is gone from Google Photos
    removed = db.mark_unseen_removed(conn, account, started)
    if check:
        db.save_delta_misses(conn, misses_run_id, [{"media_key": key, "problem": "removed", "details": None}
                                                   for key in removed])
    if state["new_token"]:
        db.save_delta_token(conn, account, state["new_token"], state["token_issued"])
    return "done"


def _begin_full_scrape(conn, run_id: int, account: str, client: GooglePhotosClient) -> dict:
    """Start a full scrape from the first page; returns its state for the scrape_runs row."""
    started = _now()
    delta_token = db.get_delta_token(conn, account)
    # Catch up with "get changes" first: the database then holds everything "get changes"
    # can report, so whatever this scrape finds that differs is something it missed.
    # The new delta token is taken before reading the library, so anything changed
    # during the scrape shows up in the next "get changes".
    token_issued = _now()  # just before the request; the delta token comes from its first part
    changes = client.get_changes(delta_token)
    check = delta_token is not None
    if delta_token:
        db.save_items(conn, account, changes.items, gf.CHANGES_FIELDS, full_scrape=False)
        db.mark_removed(conn, account, changes.removed_ids)
    return {"first_run_id": run_id, "scrape_started": started, "page_id": None, "library_source": gf.LIBRARY_MAIN,
            "new_token": changes.delta_token, "token_issued": token_issued,
            "delta_checked": int(check), "items_seen": 0}


def _get_changes(conn, run_id: int, account: str, client: GooglePhotosClient) -> tuple[str, str | None]:
    """Save changes since the saved delta token; returns (status, warning or None)."""
    delta_token = db.get_delta_token(conn, account)
    if not delta_token:
        raise NoDeltaTokenError("Read the whole library once before updating.")
    token_issued = _now()  # just before the request; the delta token comes from its first part
    changes = client.get_changes(delta_token)
    if _stop_requested.is_set():
        return "stopped", None  # nothing saved; the old delta token stays, so the next run gets these changes
    db.save_items(conn, account, changes.items, gf.CHANGES_FIELDS, full_scrape=False)
    db.mark_removed(conn, account, changes.removed_ids)
    _progress["items"] = len(changes.items) + len(changes.removed_ids)
    db.update_run(conn, run_id, items_seen=_progress["items"])
    if changes.delta_token:
        db.save_delta_token(conn, account, changes.delta_token, token_issued)
    return "done", None


def _albums_scrape(conn, account: str, client: GooglePhotosClient) -> str:
    """Save every album and the items in it; returns "done", or "stopped" if the user stopped it.
    Reads the whole albums list first, then the items of each album that changed since its
    items were last read. A stopped run keeps the albums it finished; the rest keep their
    item lists from the last run.

    Only the user's own items are kept: items not in their library (other people's photos
    in shared albums) are left out, and an album with none of the user's items (one shared
    with them) is marked not theirs."""
    if not db.get_delta_token(conn, account):
        raise NoDeltaTokenError("Read the whole library once before reading albums.")
    _progress["phase"] = "albums"
    started = _now()
    albums: list[gf.Album] = []
    page_id = None
    while True:
        if _stop_requested.is_set():
            return "stopped"
        page = client.get_albums_page(page_id)
        albums += page.items
        page_id = page.next_page_id
        if not page_id:
            break
    _progress.update(albums_total=len(albums), albums_done=0,
                     expected=sum(a.item_count or 0 for a in albums) or None)

    library, by_dedup_key = db.library_ids(conn, account)
    saved = db.album_states(conn, account)
    for album in albums:
        old = saved.get(album.media_key)
        if old and old["items_read"] and album.modified and old["modified"] == album.modified.isoformat():
            db.touch_album(conn, account, album)  # unchanged since last read; skip its items
            _progress["albums_done"] += 1
            continue
        keys: list[str] = []
        page_id = None
        while True:
            if _stop_requested.is_set():
                return "stopped"
            page = client.get_album_items_page(album, page_id)
            for item in page.items:
                # the item's ID in the library; items not in it (other people's) are left out
                key = item.media_key if item.media_key in library else by_dedup_key.get(item.dedup_key)
                if key:
                    keys.append(key)
            _progress["items"] += len(page.items)
            page_id = page.next_page_id
            if not page_id:
                break
        _progress["albums_done"] += 1
        # an album with none of the user's items was shared with them; empty albums are the user's own
        db.save_album(conn, account, album, keys, is_mine=bool(keys) or not album.item_count)
    # every album was read, so saved albums not seen this time were deleted
    db.mark_unseen_albums_removed(conn, account, started)
    return "done"


def _make_album(conn, run_id: int, account: str, client: GooglePhotosClient) -> str:
    """Fill the download albums: the ones the app made last time, emptied first, plus new ones if more
    are needed (there's no known way to delete an album, so the app reuses its albums).
    Returns "done"; "stopped" if the user stopped it; or "waiting" if an old album still has items and
    the user hasn't agreed to empty them: the page then asks, and a new run starts with empty_old."""
    if "plan" in _album_job:
        return _continue_albums(conn, run_id, account, client)
    groups, computer = _album_job["albums"], computer_id()
    old = {a["part"]: a for a in db.previous_download_albums(conn, account, computer)}
    existing = _find_albums(client, {a["album_key"] for a in old.values()})  # album_key -> Album
    old_items = {part: existing[a["album_key"]].item_count or 0
                 for part, a in old.items() if a["album_key"] in existing}
    parts = [{"part": n, "title": f"{_album_job['title']} {n}", "items_total": len(group),
              "size_total": sum(i["size"] for i in group),
              "planned": json.dumps([i["media_key"] for i in group])} for n, group in enumerate(groups, 1)]
    if any(old_items.values()) and not _album_job["empty_old"]:
        # record the albums that still hold items, for the page's question
        db.save_download_albums(conn, run_id, account, computer, [
            {"part": part, "title": existing[old[part]["album_key"]].title or old[part]["title"],
             "album_key": old[part]["album_key"], "items_total": 0, "size_total": 0, "old_items": count}
            for part, count in sorted(old_items.items()) if count])
        return "waiting"
    db.save_download_albums(conn, run_id, account, computer, parts)
    for part, count in sorted(old_items.items()):  # every old album, used this time or not
        if count and _empty_album(client, existing[old[part]["album_key"]]) == "stopped":
            return "stopped"
    _progress["albums"] = len(groups)
    for n, group in enumerate(groups, 1):
        _progress.update(phase="adding", album=n)
        if n in old_items:
            album_key = old[n]["album_key"]
            db.update_download_album(conn, run_id, n, album_key=album_key, title=old[n]["title"])
        else:
            album_key = client.create_album(parts[n - 1]["title"])
            db.update_download_album(conn, run_id, n, album_key=album_key)
        if _fill_album(conn, run_id, client, n, album_key, [i["media_key"] for i in group], 0, []) == "stopped":
            return "stopped"
    return "done"


def _continue_albums(conn, run_id: int, account: str, client: GooglePhotosClient) -> str:
    """Carry on where a stopped or failed run left off: albums it filled are left as they are, and the
    rest are filled from the item it reached. Returns "done" or "stopped"."""
    plan = _album_job["plan"]
    db.save_download_albums(conn, run_id, account, computer_id(), [
        {k: p[k] for k in ("part", "title", "album_key", "items_total", "size_total", "items_added", "skipped")}
        | {"planned": json.dumps(p["keys"])} for p in plan])
    _progress.update(albums=len(plan))
    for p in plan:
        skipped = json.loads(p["skipped"] or "[]")
        done = p["items_added"] + len(skipped)  # items already added or refused
        _progress["added"] += min(done, len(p["keys"]))
        if done >= len(p["keys"]):
            continue
        _progress.update(phase="adding", album=p["part"])
        album_key = p["album_key"]
        if not album_key:
            album_key = client.create_album(p["title"])
            db.update_download_album(conn, run_id, p["part"], album_key=album_key)
        if _fill_album(conn, run_id, client, p["part"], album_key, p["keys"], done, skipped) == "stopped":
            return "stopped"
    return "done"


def _fill_album(conn, run_id: int, client: GooglePhotosClient, part: int, album_key: str, keys: list[str], start: int,
                skipped: list[str]) -> str:
    """Add keys[start:] to the album, a batch at a time. `skipped`: items Google already refused.
    Returns "done" or "stopped"."""
    for first in range(start, len(keys), gf.ADD_TO_ALBUM_BATCH_SIZE):
        if _stop_requested.is_set():
            return "stopped"
        batch = keys[first:first + gf.ADD_TO_ALBUM_BATCH_SIZE]
        skipped = skipped + _add_batch(client, album_key, batch)
        _progress["added"] += len(batch)
        db.update_download_album(conn, run_id, part, items_added=first + len(batch) - len(skipped),
                                 skipped=json.dumps(skipped) if skipped else None)
        db.update_run(conn, run_id, items_seen=_progress["added"])
    return "done"


def _add_batch(client: GooglePhotosClient, album_key: str, keys: list[str]) -> list[str]:
    """Add the items to the album. If Google refuses the batch because of some item it doesn't have
    (e.g. deleted since the last sync), split it in halves to find those items and add the rest.
    Returns the media keys it couldn't add."""
    try:
        client.add_to_album(album_key, keys)
        return []
    except gf.GoogleRefusedError:
        if len(keys) == 1:
            return keys
        half = len(keys) // 2
        return _add_batch(client, album_key, keys[:half]) + _add_batch(client, album_key, keys[half:])


def _find_albums(client: GooglePhotosClient, album_keys: set[str]) -> dict:
    """The albums from Google's albums list with these IDs, by ID; deleted ones are missing."""
    if not album_keys:
        return {}
    _progress["phase"] = "checking"
    found, page_id = {}, None
    while True:
        page = client.get_albums_page(page_id)
        found.update({a.media_key: a for a in page.items if a.media_key in album_keys})
        page_id = page.next_page_id
        if not page_id or len(found) == len(album_keys):
            return found


def _empty_album(client: GooglePhotosClient, album: gf.Album) -> str:
    """Remove every item from the album (they stay in the library). Returns "done" or "stopped"."""
    _progress.update(phase="emptying", removed=0, old_total=album.item_count, old_title=album.title)
    item_keys, page_id = [], None
    while True:
        page = client.get_album_items_page(album, page_id)
        item_keys += [item.media_key for item in page.items]
        page_id = page.next_page_id
        if not page_id:
            break
    for start in range(0, len(item_keys), gf.ADD_TO_ALBUM_BATCH_SIZE):
        if _stop_requested.is_set():
            return "stopped"
        batch = item_keys[start:start + gf.ADD_TO_ALBUM_BATCH_SIZE]
        client.remove_from_album(batch)
        _progress["removed"] += len(batch)
    return "done"


def _wait_message(until: str) -> str:
    when = datetime.fromisoformat(until).strftime("%b %d, %I:%M %p")
    return f"Google asked the app to slow down. Try again after {when}."


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
