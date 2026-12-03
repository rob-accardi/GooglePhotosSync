"""Has Playwright run JavaScript in an open Google Photos tab to call Google's undocumented
batchexecute RPC endpoint.

The JavaScript only sends the request and passes Google's raw answer back to Python
(page.evaluate's return value); the page's login cookies go along automatically.
All decoding happens in format.py.
"""

import email.utils
import random
import time
from collections.abc import Callable
from datetime import datetime

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from . import format as gf

MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 2  # multiplied by the attempt number
# Wait before every request so the traffic stays slower than a person scrolling quickly.
# Randomized so the requests don't arrive at a machine-like steady rhythm.
PAUSE_SECONDS = (2.0, 3.0)
ERROR_BODY_CHARS = 2000  # how much of a failed response to keep in the error log

SEND_REQUEST_JS = """
async ({ rpcid, payload, keys }) => {
    const pageData = window.WIZ_global_data;
    const params = new URLSearchParams({
        rpcids: rpcid,
        "source-path": location.pathname,
        "f.sid": pageData[keys.sessionId],
        bl: pageData[keys.build],
        pageId: "none",
        rt: "c",
    });
    const body = new URLSearchParams({
        "f.req": JSON.stringify([[[rpcid, JSON.stringify(payload), null, "generic"]]]),
        at: pageData[keys.token],
    });
    const url = `https://photos.google.com${pageData[keys.path]}data/batchexecute?${params}`;
    const response = await fetch(url, {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded;charset=UTF-8" },
        body,
        credentials: "include",
    });
    // returned whatever the status, so Python can tell a 429 from other failures
    return {
        status: response.status,
        statusText: response.statusText,
        headers: Object.fromEntries(response.headers),
        text: await response.text(),
    };
}
"""

_PAGE_DATA_KEYS = {
    "sessionId": gf.PAGE_DATA_SESSION_ID,
    "build": gf.PAGE_DATA_BUILD,
    "path": gf.PAGE_DATA_PATH,
    "token": gf.PAGE_DATA_TOKEN,
}


class GoogleRequestError(Exception):
    """A request to Google Photos failed after all retries."""


class RateLimitedError(GoogleRequestError):
    """Google answered 429 Too Many Requests. Not retried: retrying while limited
    only gets more 429s and may make the limit last longer."""

    def __init__(self, message: str, retry_after_seconds: int | None):
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds  # from Google's Retry-After header, if sent


class WindowClosedError(Exception):
    """The window (or its Google Photos tab) was closed, so no more requests can be sent."""


class _HttpError(Exception):
    def __init__(self, response: dict):
        super().__init__(f"HTTP {response['status']} {response['statusText']}".strip())
        self.response = response


class GooglePhotosClient:
    """Sends requests to Google Photos through a logged-in Chrome tab and returns the decoded answers."""

    def __init__(self, page: Page, log_error: Callable[[dict], None] | None = None):
        self._page = page  # must be a logged-in Google Photos tab
        # called with the details of every failed attempt, for the request_errors table
        self._log_error = log_error or (lambda details: None)
        self._sent: list[float] = []  # time.monotonic() of each request sent

    def get_library_page(self, page_id: str | None = None,
                         source: int = gf.LIBRARY_MAIN) -> gf.PageResponse[gf.GoogleItem]:
        return gf.parse_library_page(self._send(gf.RPC_LIBRARY_PAGE, gf.library_page_request(page_id, source)))

    def get_item_details(self, media_keys: list[str]) -> list[gf.GoogleItem]:
        return gf.parse_item_details(self._send(gf.RPC_ITEM_DETAILS, gf.item_details_request(media_keys)))

    def get_albums_page(self, page_id: str | None = None) -> gf.PageResponse[gf.Album]:
        return gf.parse_albums_page(self._send(gf.RPC_ALBUMS_PAGE, gf.albums_page_request(page_id)))

    def get_album_items_page(self, album: gf.Album, page_id: str | None = None) -> gf.PageResponse[gf.GoogleItem]:
        request = gf.album_items_request(album.media_key, page_id, album.auth_key)
        return gf.parse_album_items_page(self._send(gf.RPC_ALBUM_ITEMS, request))

    def get_changes(self, delta_token: str | None) -> gf.ChangesResponse:
        """Everything that changed since the delta token was issued, from all the parts Google
        splits it into; see format.RPC_CHANGES. Without a delta token, only the first part
        (the newest uploads), since the rest would be the whole library."""
        changes = gf.parse_changes(self._send(gf.RPC_CHANGES, gf.changes_request(delta_token)))
        # the first part's delta token is kept: it was issued before the later parts were read,
        # so anything that changes meanwhile shows up next time
        while delta_token and changes.next_page:
            more = gf.parse_changes(
                self._send(gf.RPC_CHANGES, gf.changes_request(delta_token, changes.next_page)))
            changes.items += more.items
            changes.removed_ids += more.removed_ids
            changes.next_page = more.next_page
        return changes

    def create_album(self, title: str) -> str:
        """Make a new, empty album; returns its ID."""
        return gf.parse_created_album(self._send(gf.RPC_CREATE_ALBUM, gf.create_album_request(title)))

    def add_to_album(self, album_key: str, media_keys: list[str]) -> None:
        """At most gf.ADD_TO_ALBUM_BATCH_SIZE items."""
        self._send(gf.RPC_ADD_TO_ALBUM, gf.add_to_album_request(album_key, media_keys))

    def remove_from_album(self, album_item_keys: list[str]) -> None:
        """At most gf.ADD_TO_ALBUM_BATCH_SIZE items, by the IDs the album's item list gave."""
        self._send(gf.RPC_REMOVE_FROM_ALBUM, gf.remove_from_album_request(album_item_keys))

    def _send(self, rpcid: str, payload: list):
        """Send one request, retrying on failure (Google sometimes returns empty or error responses).
        A 429 is not retried; it raises RateLimitedError straight away."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            time.sleep(random.uniform(*PAUSE_SECONDS))
            self._sent.append(time.monotonic())
            response = None
            try:
                response = self._page.evaluate(
                    SEND_REQUEST_JS, {"rpcid": rpcid, "payload": payload, "keys": _PAGE_DATA_KEYS}
                )
                if not 200 <= response["status"] < 300:
                    raise _HttpError(response)
                return gf.parse_batchexecute_response(response["text"], rpcid)
            except gf.GoogleRefusedError as e:
                self._log_error(self._error_details(rpcid, attempt, e, response, None))
                raise  # a clear answer from Google; retrying won't change it
            except (PlaywrightError, ValueError, _HttpError) as e:
                if self._page.is_closed():
                    raise WindowClosedError() from e  # not a Google problem; retrying can't help
                retry_after = _retry_after_seconds(response)
                self._log_error(self._error_details(rpcid, attempt, e, response, retry_after))
                if response and response["status"] == 429:
                    raise RateLimitedError("Google asked the app to slow down.",
                                           retry_after) from e
                if attempt == MAX_ATTEMPTS:
                    raise GoogleRequestError(f"Google Photos didn't answer properly after {MAX_ATTEMPTS} tries.") from e
                time.sleep(RETRY_DELAY_SECONDS * attempt)

    def _error_details(self, rpcid: str, attempt: int, error: Exception, response: dict | None,
                       retry_after: int | None) -> dict:
        """What to log about a failed attempt, including how fast requests were going."""
        now = time.monotonic()
        return {
            "rpcid": rpcid,
            "attempt": attempt,
            "http_status": response["status"] if response else None,
            "error": str(error).splitlines()[0] if str(error) else type(error).__name__,
            "retry_after": retry_after,
            "headers": response["headers"] if response else None,
            "body": response["text"][:ERROR_BODY_CHARS] if response else None,
            "request_number": len(self._sent),
            "client_seconds": round(now - self._sent[0]),
            "requests_last_hour": sum(1 for t in self._sent if now - t <= 3600),
        }


def _retry_after_seconds(response: dict | None) -> int | None:
    """Google's Retry-After header in seconds; it can be a number of seconds or a date."""
    value = (response or {}).get("headers", {}).get("retry-after")
    if not value:
        return None
    if value.strip().isdigit():
        return int(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0, round((when - datetime.now(when.tzinfo)).total_seconds()))
