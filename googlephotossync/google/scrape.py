"""Reading the Google Photos library into the database.

Full scrape: goes through the whole library one page (about 300 items) at a time, with one
request for the page and one for those items' details. It reads the main library
first, then the archive, as the website's two views do. Before starting, it gets a
delta token, saved when the scrape finishes.

Get changes: sends the saved delta token to get only items added, changed or trashed
since it was issued, then saves the new delta token.

Requests are sent one at a time with pauses between them (see client.py) so the
traffic looks like normal use of the website.

If Google answers 429 (too many requests), the run stops and the account must wait
before the next run (see db.record_rate_limit). A full scrape that stopped or failed
is resumed from the page it reached by the next full scrape.
"""

import threading
from datetime import datetime
from contextlib import closing

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from .. import db
from . import format as gf
from . import profiles
from .client import GooglePhotosClient, GoogleRequestError, RateLimitedError
from ..settings import load_settings

_RUN_TASKS = {"full": "scraping", "changes": "getting changes"}  # busy labels shown per profile
_stop_requested = threading.Event()
_progress: dict = {}  # how far the current run has got, for the web page


class NoDeltaTokenError(Exception):
    pass


class RateLimitWaitError(Exception):
    """The account is still waiting after a 429."""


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
    account = profiles.get_account(name)  # everything below is for the selected profile's account
    return {
        "running": running,
        "stopping": running and _stop_requested.is_set(),
        "progress": _progress if running else None,
        "last_run": (last_run := db.last_run(account)),
        "delta_check": db.delta_check_result(last_run),
        "totals": db.account_totals(account),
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
    if profiles.busy_task(name):
        raise RuntimeError("This account is busy. Wait for it to finish.")
    if until := db.rate_limited_until(profiles.get_account(name)):
        raise RuntimeError(_wait_message(until))
    _stop_requested.clear()
    # set before the thread starts, so the page's next status check already shows this run
    _progress.clear()
    # expected: the account's item count from earlier runs, for the page's rough percentage
    expected = (db.account_totals(profiles.get_account(name)) or {}).get("items")
    _progress.update(kind=kind, items=0, expected=expected, reached_date=None, archive=False, started=_now())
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
                    account = page.evaluate(profiles.READ_ACCOUNT_JS, gf.PAGE_DATA_ACCOUNT)
                    db.update_run(conn, run_id, account=account)
                    # the profile may be logged in to a different account than last noted
                    if until := db.rate_limited_until(account):
                        raise RateLimitWaitError(_wait_message(until))
                    client = GooglePhotosClient(
                        page, lambda details: db.log_request_error(conn, run_id, account, details))
                    if kind == "full":
                        status = _full_scrape(conn, run_id, account, client)
                    else:
                        status, error = _get_changes(conn, run_id, account, client)
                finally:
                    try:
                        browser.close()
                    except PlaywrightError:
                        pass  # user already closed the window
            if status == "done":
                db.clear_rate_limit(conn, account)
        except RateLimitedError as e:
            until = db.record_rate_limit(conn, account, e.retry_after_seconds)
            error = _wait_message(until)
        except (PlaywrightError, GoogleRequestError, NoDeltaTokenError, RateLimitWaitError) as e:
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


def _wait_message(until: str) -> str:
    when = datetime.fromisoformat(until).strftime("%b %d, %I:%M %p")
    return f"Google asked the app to slow down. Try again after {when}."


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
