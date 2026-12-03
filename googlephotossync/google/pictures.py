"""Google Photos pictures for the review page.

Google's picture links only work on Google's own pages (they're sent with
Cross-Origin-Resource-Policy: same-site), so the review page can't show them directly. Instead
the app opens its logged-in browser window (minimized) and fetches each picture there, with the
login, and the server passes it on.

The window stays open while pictures keep being asked for, and closes after IDLE_SECONDS without
one. Meanwhile the account counts as busy; a run that wants the account closes it first (close()).
Playwright only works from the thread that opened the window, so all fetching happens on that
thread; the web server's threads hand it requests through a queue.
"""

import queue
import threading
import time
from concurrent.futures import Future

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ..settings import load_settings
from . import profiles

TASK = "showing pictures"  # the account's busy label while the window is open
IDLE_SECONDS = 120
FETCH_TIMEOUT_SECONDS = 30  # includes opening the window for the first picture
PICTURE_SIZE = "=w800-h600"  # added to a picture link: fit in 800×600

_lock = threading.Lock()
_requests: "queue.Queue[tuple[str, Future]] | None" = None  # the open window's queue, if any


class PicturesUnavailable(Exception):
    """Pictures can't be fetched right now; the message says why."""


def fetch(thumbnail_url: str) -> tuple[bytes, str]:
    """The picture's bytes and content type, fetched through the app's browser window."""
    future: Future = Future()
    _queue().put((thumbnail_url + PICTURE_SIZE, future))
    try:
        return future.result(timeout=FETCH_TIMEOUT_SECONDS)
    except TimeoutError:
        raise PicturesUnavailable("Google Photos took too long to send the picture.")


def close(name: str) -> None:
    """Close the window if it's open for this account, and wait until it has closed."""
    with _lock:
        requests = _requests
    if requests is None or profiles.busy_task(name) != TASK:
        return
    requests.put(None)  # tells the worker to stop
    for _ in range(100):  # up to 10 seconds
        if profiles.busy_task(name) != TASK:
            return
        time.sleep(0.1)


def _queue() -> "queue.Queue":
    """The open window's request queue, opening the window first if it isn't open."""
    global _requests
    with _lock:
        if _requests is not None:
            return _requests
        name = load_settings().get("selected_profile")
        if not name:
            raise PicturesUnavailable("Add a Google account first.")
        if task := profiles.busy_task(name):
            raise PicturesUnavailable(f"Pictures from Google can't be shown while the app is busy ({task}).")
        requests: queue.Queue = queue.Queue()
        try:
            profiles.run_in_background(name, TASK, lambda profile: _worker(profile, requests))
        except RuntimeError as e:
            raise PicturesUnavailable(str(e))
        _requests = requests
        return requests


def _worker(name: str, requests: "queue.Queue") -> None:
    global _requests
    try:
        with sync_playwright() as p:
            browser = profiles.launch_profile(p, name)
            try:
                page = browser.pages[0] if browser.pages else browser.new_page()
                _minimize(browser, page)
                while True:
                    try:
                        request = requests.get(timeout=IDLE_SECONDS)
                    except queue.Empty:
                        break  # nobody has asked for a picture for a while
                    if request is None:
                        break  # close() was called
                    url, future = request
                    try:
                        response = browser.request.get(url)
                        if response.ok:
                            future.set_result((response.body(), response.headers.get("content-type", "image/jpeg")))
                        else:
                            future.set_exception(PicturesUnavailable(f"Google Photos answered {response.status}."))
                    except PlaywrightError as e:
                        future.set_exception(PicturesUnavailable(str(e).splitlines()[0]))
                        if "closed" in str(e):
                            break  # the user closed the window
            finally:
                try:
                    browser.close()
                except PlaywrightError:
                    pass
    finally:
        with _lock:
            _requests = None
        # anyone still waiting gets an answer instead of waiting out the timeout
        while not requests.empty():
            if request := requests.get_nowait():
                request[1].set_exception(PicturesUnavailable("The app's browser window closed."))


def _minimize(browser, page) -> None:
    """Keep the window out of the way; it's only there for its login."""
    try:
        session = browser.new_cdp_session(page)
        window = session.send("Browser.getWindowForTarget")["windowId"]
        session.send("Browser.setWindowBounds", {"windowId": window, "bounds": {"windowState": "minimized"}})
    except PlaywrightError:
        pass  # only cosmetic
