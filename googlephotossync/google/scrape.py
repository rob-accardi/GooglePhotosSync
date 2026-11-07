"""Reading the Google Photos library into the database.

Full scrape: goes through the whole library one page (<LIBRARY_PAGE_SIZE> items) at a time, with one
request for the page and one for those items' details. Before starting, it gets a
delta token, saved when the scrape finishes.

Get changes: sends the saved delta token to get only items added, changed or trashed
since it was issued, then saves the new delta token.

Requests are sent one at a time with pauses between them (see client.py) so the
traffic looks like normal use of the website.
"""

import threading
from datetime import datetime
from contextlib import closing

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from .. import db
from . import format as gf
from . import profiles
from .client import GooglePhotosClient, GoogleRequestError
from ..settings import load_settings

_RUN_TASKS = {"full": "scraping", "changes": "getting changes"}  # busy labels shown per profile
_stop_requested = threading.Event()
_progress: dict = {}  # how far the current run has got, for the web page


class NoDeltaTokenError(Exception):
    pass


def start_full_scrape() -> None:
    _start("full")


def start_get_changes() -> None:
    _start("changes")


def stop() -> None:
    """Ask a running full scrape to stop after the page it's working on, or a running
    "get changes" to stop without saving what Google sends."""
    _stop_requested.set()


def status() -> dict:
    name = load_settings().get("selected_profile")
    running = profiles.busy_task(name) in _RUN_TASKS.values()
    return {
        "running": running,
        "stopping": running and _stop_requested.is_set(),
        "progress": _progress if running else None,
        "last_run": (last_run := db.last_run()),
        "delta_check": db.delta_check_result(last_run),
        "totals": db.totals_by_account(),
        # "Get changes" needs a delta token for the selected profile's account
        "delta_token_issued": db.get_delta_token_issued(profiles.get_account(name)),
    }


def _start(kind: str) -> None:
    name = load_settings().get("selected_profile")
    if not name:
        raise ValueError("Select a profile first.")
    if profiles.busy_task(name):
        raise RuntimeError("This profile is busy. Wait for it to finish.")
    _stop_requested.clear()
    # set before the thread starts, so the page's next status check already shows this run
    _progress.clear()
    _progress.update(kind=kind, items=0, reached_date=None, started=_now())
    profiles.run_in_background(name, _RUN_TASKS[kind], lambda profile: _worker(profile, kind))


def _worker(name: str, kind: str) -> None:
    with closing(db.connect()) as conn:
        run_id = db.start_run(conn, kind)
        status, error = "failed", None
        try:
            with sync_playwright() as p:
                browser = profiles.launch_profile(p, name)
                try:
                    page = profiles.open_photos_page(browser)
                    account = page.evaluate(profiles.READ_ACCOUNT_JS, gf.PAGE_DATA_ACCOUNT)
                    db.update_run(conn, run_id, account=account)
                    client = GooglePhotosClient(page)
                    if kind == "full":
                        status = _full_scrape(conn, run_id, account, client)
                    else:
                        status, error = _get_changes(conn, run_id, account, client)
                finally:
                    try:
                        browser.close()
                    except PlaywrightError:
                        pass  # user already closed the window
        except (PlaywrightError, GoogleRequestError, NoDeltaTokenError) as e:
            error = str(e).splitlines()[0]
        finally:
            db.update_run(conn, run_id, status=status, error=error)


def _full_scrape(conn, run_id: int, account: str, client: GooglePhotosClient) -> str:
    """Save every library page; returns "done", or "stopped" if the user stopped it."""
    started = _now()
    delta_token = db.get_delta_token(conn, account)
    # Catch up with "get changes" first: the database then holds everything "get changes"
    # can report, so whatever this scrape finds that differs is something it missed.
    # The new delta token is taken before reading the library, so anything changed
    # during the scrape shows up in the next "get changes".
    changes = client.get_changes(delta_token)
    token_issued = _now()
    check = delta_token is not None and not changes.more_to_come
    if delta_token:
        db.save_items(conn, account, changes.items, gf.CHANGES_FIELDS, full_scrape=False)
        db.mark_removed(conn, account, changes.removed_ids)
    delta_token = changes.delta_token
    db.update_run(conn, run_id, delta_checked=int(check))
    page_id = None
    while True:
        if _stop_requested.is_set():
            return "stopped"
        library = client.get_library_page(page_id)
        keys = [item.media_key for item in library.items]
        details = {d.media_key: d for d in client.get_item_details(keys)} if keys else {}
        items = [gf.merge_details(item, details.get(item.media_key)) for item in library.items]
        if check:
            db.save_delta_misses(conn, run_id, db.find_delta_misses(conn, account, items))
        db.save_items(conn, account, items, gf.FULL_SCRAPE_FIELDS, full_scrape=True)

        _progress["items"] += len(items)
        # pages go from newest date taken to oldest, so this shows how far back it has got
        dates = [item.taken_utc for item in items if item.taken_utc]
        if dates:
            _progress["reached_date"] = min(dates).date().isoformat()
        db.update_run(conn, run_id, items_seen=_progress["items"])

        page_id = library.next_page_id
        if not page_id:
            break

    # the whole library was read, so anything not seen is gone from Google Photos
    removed = db.mark_unseen_removed(conn, account, started)
    if check:
        db.save_delta_misses(conn, run_id, [{"media_key": key, "problem": "removed", "details": None}
                                            for key in removed])
    if delta_token:
        db.save_delta_token(conn, account, delta_token, token_issued)
    return "done"


def _get_changes(conn, run_id: int, account: str, client: GooglePhotosClient) -> tuple[str, str | None]:
    """Save changes since the saved delta token; returns (status, warning or None)."""
    delta_token = db.get_delta_token(conn, account)
    if not delta_token:
        raise NoDeltaTokenError(f"No delta token for {account} yet. Run a full scrape first.")
    changes = client.get_changes(delta_token)
    token_issued = _now()
    if _stop_requested.is_set():
        return "stopped", None  # nothing saved; the old delta token stays, so the next run gets these changes
    db.save_items(conn, account, changes.items, gf.CHANGES_FIELDS, full_scrape=False)
    db.mark_removed(conn, account, changes.removed_ids)
    _progress["items"] = len(changes.items) + len(changes.removed_ids)
    db.update_run(conn, run_id, items_seen=_progress["items"])
    if changes.delta_token:
        db.save_delta_token(conn, account, changes.delta_token, token_issued)
    if changes.more_to_come:
        return "done", "Google sent only part of the changes. Run a full scrape to catch the rest."
    return "done", None


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
