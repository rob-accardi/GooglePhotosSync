"""Sends Google Photos' private requests from inside an open Google Photos tab.

The JavaScript only sends the request and returns Google's raw answer; the page's
login cookies go along automatically. All decoding happens in format.py.
"""

import random
import time

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from . import format as gf

MAX_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 2  # multiplied by the attempt number
# Wait before every request so the traffic stays slower than a person scrolling quickly.
# Randomized so the requests don't arrive at a machine-like steady rhythm.
PAUSE_SECONDS = (2.0, 3.0)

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
    if (!response.ok) throw new Error(`HTTP ${response.status} ${response.statusText}`);
    return await response.text();
}
"""

_PAGE_DATA_KEYS = {
    "sessionId": gf.PAGE_DATA_SESSION_ID,
    "build": gf.PAGE_DATA_BUILD,
    "path": gf.PAGE_DATA_PATH,
    "token": gf.PAGE_DATA_TOKEN,
}


class GoogleRequestError(Exception):
    pass


class GooglePhotosClient:
    def __init__(self, page: Page):
        self._page = page  # must be a logged-in Google Photos tab

    def library_page(self, page_id: str | None = None) -> gf.Page[gf.LibraryItem]:
        return gf.parse_library_page(self._send(gf.RPC_LIBRARY_PAGE, gf.library_page_request(page_id)))

    def item_details(self, media_keys: list[str]) -> list[gf.ItemDetails]:
        return gf.parse_item_details(self._send(gf.RPC_ITEM_DETAILS, gf.item_details_request(media_keys)))

    def albums_page(self, page_id: str | None = None) -> gf.Page[gf.Album]:
        return gf.parse_albums_page(self._send(gf.RPC_ALBUMS_PAGE, gf.albums_page_request(page_id)))

    def album_items_page(self, album: gf.Album, page_id: str | None = None) -> gf.Page[gf.LibraryItem]:
        request = gf.album_items_request(album.media_key, page_id, album.auth_key)
        return gf.parse_album_items_page(self._send(gf.RPC_ALBUM_ITEMS, request))

    def changes(self, delta_token: str | None) -> gf.Changes:
        """What changed since the delta token was issued; see format.RPC_CHANGES."""
        return gf.parse_changes(self._send(gf.RPC_CHANGES, gf.changes_request(delta_token)))

    def _send(self, rpcid: str, payload: list):
        """Send one request, retrying on failure (Google sometimes returns empty or error responses)."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            time.sleep(random.uniform(*PAUSE_SECONDS))
            try:
                text = self._page.evaluate(
                    SEND_REQUEST_JS, {"rpcid": rpcid, "payload": payload, "keys": _PAGE_DATA_KEYS}
                )
                return gf.parse_batchexecute_response(text, rpcid)
            except (PlaywrightError, ValueError) as e:
                if attempt == MAX_ATTEMPTS:
                    raise GoogleRequestError(f"{rpcid} request failed after {MAX_ATTEMPTS} tries: {e}") from e
                time.sleep(RETRY_DELAY_SECONDS * attempt)
