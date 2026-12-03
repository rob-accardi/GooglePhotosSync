"""Everything we know about the requests the Google Photos website uses, in one place.

Google Photos' website talks to its server through undocumented "batchexecute"
requests. Data goes both ways as nested JSON lists (protocol buffers written as JSON),
so fields have no names: a value is found by its position, e.g. item[1][9] is the
size, or by a large number used as a key, e.g. "76647426" for a video's duration.

All of those positions and numbers are defined here and nowhere else. They were
worked out from xob0t's Google Photos Toolkit (MIT license):
https://github.com/xob0t/Google-Photos-Toolkit (src/api/api.ts and parser.ts)
Google can change any of them without notice.
"""

import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone

# --- Values Google puts in the page (window.WIZ_global_data) -----------------------

PAGE_DATA_ACCOUNT = "oPEP7c"     # logged-in account's email; only present once signed in
PAGE_DATA_SESSION_ID = "FdrFJe"  # sent as the "f.sid" request parameter
PAGE_DATA_BUILD = "cfb2h"        # website version, sent as "bl"
PAGE_DATA_PATH = "eptZe"         # path prefix for the request URL
PAGE_DATA_TOKEN = "SNlM0e"       # anti-forgery token, sent as "at"

ITEM_URL = "https://photos.google.com/photo/{media_key}"


# --- Response envelope -------------------------------------------------------------

class GoogleRefusedError(ValueError):
    """Google answered, but refused the request: its answer has an error code instead of data
    (e.g. 5, "not found", when adding an item it no longer has to an album). Retrying won't help."""

    def __init__(self, rpcid: str, code: int):
        super().__init__(f"Google Photos refused the request (error {code}).")
        self.rpcid, self.code = rpcid, code


def parse_batchexecute_response(text: str, rpcid: str):
    """Pull our request's data out of a batchexecute response.

    The body is a few lines of JSON; the one holding the answer looks like
    [["wrb.fr", "<rpcid>", "<the data, itself JSON-encoded>", ...]].
    """
    for line in text.splitlines():
        if "wrb.fr" not in line:
            continue
        envelope = json.loads(line)
        if _get(envelope, 0, 1) == rpcid and isinstance(_get(envelope, 0, 2), str):
            return json.loads(envelope[0][2])
        # a refusal: [["wrb.fr", "<rpcid>", null, null, null, [<code>], "generic"]]
        if _get(envelope, 0, 1) == rpcid and isinstance(code := _get(envelope, 0, 5, 0), int):
            raise GoogleRefusedError(rpcid, code)
    raise ValueError(f"No data for {rpcid} in Google's response")

# --- Request IDs and request bodies ------------------------------------------------

RPC_LIBRARY_PAGE = "lcxiM"   # library items, newest date taken first. Gives some details
RPC_ITEM_DETAILS = "EWgK9e"  # details for many items at once. Fills gaps left by the library call.
RPC_ALBUMS_PAGE = "Z5xsfc"   # albums
RPC_ALBUM_ITEMS = "snAcKc"   # items in one album
RPC_CHANGES     = "gJL1hd"   # get changes since some point defined by a delta token
# The only requests that change the account. From the Google Photos Toolkit (gptk.js
# createEmptyAlbum and addItemsToAlbum); the Toolkit adds at most 500 items per request.
RPC_CREATE_ALBUM = "OXvT9d"  # a new, empty album
RPC_ADD_TO_ALBUM = "E1Cajb"  # add items to an album
# remove items from an album (not from the library). Takes the IDs the album's own item list gives,
# which can differ from the items' library IDs. There's no known request for deleting an album.
RPC_REMOVE_FROM_ALBUM = "ycV3Nd"
ADD_TO_ALBUM_BATCH_SIZE = 500

ITEM_DETAILS_BATCH_SIZE = 5000
ALBUMS_PAGE_SIZE = 75  # what the website asks for
# Which items a library page holds. The website never asks for both at once (3):
# its main Photos view asks for MAIN and its Archive view for ARCHIVE.
LIBRARY_MAIN = 1
LIBRARY_ARCHIVE = 2


def library_page_request(page_id: str | None = None, source: int = LIBRARY_MAIN) -> list:
    # No page size, like the website; Google then sends about 300 items per page.
    # Website's first page, as built into photos.google.com on 2026-11-16: [null,null,null,null,1,1]
    return [page_id, None, None, None, 1, source]


def item_details_request(media_keys: list[str]) -> list:
    # 36 mostly-empty option slots; positions 24 and 35 must be empty lists
    options = [None] * 36
    options[24] = []
    options[35] = []
    keys = [[key] for key in media_keys]
    return [[[keys], [options]]]


# "What changed since the delta token": the GP website sends this on page load and after
# changes. Sent without a delta token, it returns the 500 newest uploads and a delta
# token; sent with one, it returns only items added or changed since then and the items
# moved to the trash (with items repeated for unknown reasons) . Request copied as captured
# from the website on 2026-10-28; the delta token goes at position [0][5].
_CHANGES_REQUEST_TEMPLATE = (
    '[[[[null,null,null,[],null,null,null,null,null,null,null,null,null,null,null,[],[],null,[],'
    'null,null,null,null,null,[],null,null,1,null,[],null,[],null,null,[],[],[],null,[],null,[]],'
    'null,null,null,[null,[null,[null,null,null,[null,null,null,[]],1,[[]]],null,null,null,1,1],'
    '[null,[null,null,null,[null,null,null,[]],1,[[]]],[null,[null,1],[null,1],[],[]],null,null,1],'
    'null,[[null,null,[null,[null,1],null,null,[]],null,null,1],null,1]],null,[],null,[],null,[],'
    'null,null,[null,[],null,[]],null,null,null,null,null,null,null,[],[],[]],null,[null,[]],null,'
    'null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,null,'
    '[null,[null,[null,[],null,[]]],[null,[1],[],[[],[],null,null,null,[]]],null,null,[[]],'
    '[null,null,[1]],[null,null,[[[null,[1],[],[[],[],null,null,null,[]]]],[],[]],[[]]],[[]],'
    '[null,null,[]],[],null,null,[],null,null,[]]]]'
)
def changes_request(token: str | None, next_page: str | None = None) -> list:
    request = json.loads(_CHANGES_REQUEST_TEMPLATE)
    request[0][5] = token
    request[0][3] = next_page  # found by testing on 2026-11-16: gets the next, older part of the changes
    return request


def albums_page_request(page_id: str | None = None) -> list:
    return [page_id, None, None, None, 1, None, None, ALBUMS_PAGE_SIZE, [2], 5]


def create_album_request(title: str) -> list:
    return [title, None, 2]


def parse_created_album(data) -> str:
    """The new album's ID."""
    return data[0][0]


def add_to_album_request(album_key: str, media_keys: list[str]) -> list:
    return [media_keys, album_key]


def remove_from_album_request(album_item_keys: list[str]) -> list:
    return [album_item_keys]


def album_items_request(album_key: str, page_id: str | None = None, auth_key: str | None = None) -> list:
    return [album_key, page_id, None, auth_key]


# --- gJL1hd (changes since delta token) item layout ------------------------------------------------
_NOT_OWNED = 27  # in an item's code list ([1][4]): an extra entry that isn't in the user's library
_STORAGE_POSITION = 34  # storage info list within item [1]
_KIND_PHOTO = 1  # item [4][0]
_KIND_VIDEO = 2


# --- Numbered keys in an item's "extra fields" object (always its last element) -----

_EXTRA_DURATION = "76647426"  # videos only, so its presence marks a video
_EXTRA_LIVE_PHOTO = "146008172"
_EXTRA_ALBUM = "72930366"

# Codes in an item's storage info list (the last element of its details)
_TAKES_UP_SPACE = 1    # storage info [0] == 1 means it counts against storage
_ORIGINAL_QUALITY = 2  # storage info [2] == 2 means it's stored at original quality


# --- Decoded results ---------------------------------------------------------------

@dataclass
class GoogleItem:
    """One library item, be it a photo or a video. Each RPC call populates a different
    subset of fields: see the *_FIELDS field lists below."""
    media_key: str
    kind: str | None = None  # "photo" or "video"
    dedup_key: str | None = None
    file_name: str | None = None
    description: str | None = None
    taken_utc: datetime | None = None
    taken_utc_offset_ms: int | None = None  # time zone where it was taken, as ms ahead of UTC
    uploaded_utc: datetime | None = None
    duration_ms: int | None = None  # videos only
    width: int | None = None
    height: int | None = None
    size: int | None = None  # bytes
    takes_up_space: bool | None = None
    space_taken: int | None = None  # bytes counted against storage
    is_original_quality: bool | None = None
    is_live_photo: bool | None = None
    thumbnail_url: str | None = None

    @property
    def url(self) -> str:
        return ITEM_URL.format(media_key=self.media_key)


# Which GoogleItem fields each request fills in
LIBRARY_FIELDS = ("kind", "dedup_key", "taken_utc", "taken_utc_offset_ms", "uploaded_utc",
                  "duration_ms", "width", "height", "is_live_photo", "thumbnail_url")       # lcxiM
DETAILS_FIELDS = ("file_name", "description", "size", "takes_up_space", "space_taken",
                  "is_original_quality")                                                    # EWgK9e
CHANGES_FIELDS = ("kind", "file_name", "description", "taken_utc", "taken_utc_offset_ms",
                  "uploaded_utc", "duration_ms", "width", "height", "size", "takes_up_space",
                  "space_taken", "is_original_quality")                                     # gJL1hd
FULL_SCRAPE_FIELDS = LIBRARY_FIELDS + DETAILS_FIELDS


def merge_details(item: GoogleItem, details: GoogleItem | None) -> GoogleItem:
    """Merge data from the "details" rpc call with that of the prior "library" rpc call"""
    if details is None:
        return item
    return replace(item, **{field: getattr(details, field) for field in DETAILS_FIELDS})


@dataclass
class Album:
    """One album from Google's albums list (Z5xsfc)."""
    media_key: str
    title: str | None
    item_count: int | None
    is_shared: bool
    auth_key: str | None  # needed to list items in shared albums
    modified: datetime | None  # when the album last changed; its items need reading again after this


@dataclass
class ChangesResponse:
    """Google's answer to a "get changes" request (gJL1hd): what changed since the delta token."""
    items: list[GoogleItem]   # only the user's own items
    removed_ids: list[str]    # items moved to the trash
    delta_token: str | None   # send this next time
    next_page: str | None     # Google split the changes; send this to get the next part


@dataclass
class PageResponse[T]:
    """Google's answer to a request for one page of a list (library, albums, album items)."""
    items: list[T]
    next_page_id: str | None  # send this to get the next page; None on the last page


# --- Decoding responses ------------------------------------------------------------

def parse_library_page(data) -> PageResponse[GoogleItem]:
    return PageResponse(
        items=[_parse_library_item(raw) for raw in _get(data, 0) or []],
        next_page_id=_get(data, 1),
    )


def parse_item_details(data) -> list[GoogleItem]:
    return [_parse_item_details(raw) for raw in _get(data, 0, 1) or []]


def parse_albums_page(data) -> PageResponse[Album]:
    return PageResponse(
        items=[_parse_album(raw) for raw in _get(data, 0) or []],
        next_page_id=_get(data, 1),
    )


def parse_album_items_page(data) -> PageResponse[GoogleItem]:
    return PageResponse(
        items=[_parse_library_item(raw) for raw in _get(data, 1) or []],
        next_page_id=_get(data, 2),
    )


def parse_changes(data) -> ChangesResponse:
    """Decode a "get changes" response (gJL1hd), keeping only the user's own items."""
    raw_items = _get(data, 0, 1) or []
    return ChangesResponse(
        items=[_parse_changed_item(raw) for raw in raw_items if not _is_not_owned(raw)],
        removed_ids=[_get(entry, 0, 1, 0) for entry in _get(data, 0, 8) or [] if _get(entry, 0, 1, 0)],
        delta_token=_get(data, 0, 5),
        next_page=_get(data, 0, 0),
    )


def _parse_changed_item(raw) -> GoogleItem:
    """From one item in a gJL1hd response: a GoogleItem with only CHANGES_FIELDS set."""
    info = _get(raw, 1)
    storage = _get(info, _STORAGE_POSITION)
    media = _get(raw, 4)
    kind = {_KIND_PHOTO: "photo", _KIND_VIDEO: "video"}.get(_get(media, 0))
    if kind == "video":
        duration, width, height = _get(media, 2, 3, 0), _get(media, 2, 1, 1), _get(media, 2, 1, 2)
    else:
        duration, width, height = None, _get(media, 1, 0, 1), _get(media, 1, 0, 2)
    return GoogleItem(
        media_key=_get(raw, 0),
        kind=kind,
        file_name=_get(info, 3),
        description=_get(info, 37, 0),
        taken_utc=_from_ms(_get(info, 6)),
        taken_utc_offset_ms=_get(info, 7),
        uploaded_utc=_from_ms(_get(info, 8)),
        size=_get(info, 9),
        duration_ms=duration,
        width=width,
        height=height,
        takes_up_space=_flag(_get(storage, 0), _TAKES_UP_SPACE),
        space_taken=_get(storage, 1),
        is_original_quality=_flag(_get(storage, 2), _ORIGINAL_QUALITY),
    )


def _is_not_owned(raw) -> bool:
    return any(_get(code, 0) == _NOT_OWNED for code in _get(raw, 1, 4) or [])


def _parse_library_item(raw) -> GoogleItem:
    """From one item in an lcxiM or snAcKc response: a GoogleItem with only LIBRARY_FIELDS set."""
    extra = _extra_fields(raw)
    return GoogleItem(
        media_key=_get(raw, 0),
        kind="video" if _EXTRA_DURATION in extra else "photo",
        dedup_key=_get(raw, 3),
        taken_utc=_from_ms(_get(raw, 2)),
        taken_utc_offset_ms=_get(raw, 4),
        uploaded_utc=_from_ms(_get(raw, 5)),
        duration_ms=_get(extra, _EXTRA_DURATION, 0),
        width=_get(raw, 1, 1),
        height=_get(raw, 1, 2),
        is_live_photo=_EXTRA_LIVE_PHOTO in extra,
        thumbnail_url=_get(raw, 1, 0),
    )


def _parse_item_details(raw) -> GoogleItem:
    """From one item in an EWgK9e response: a GoogleItem with only DETAILS_FIELDS set."""
    storage = _get(raw, 1, -1)
    return GoogleItem(
        media_key=_get(raw, 0),
        description=_get(raw, 1, 2),
        file_name=_get(raw, 1, 3),
        size=_get(raw, 1, 9),
        takes_up_space=_flag(_get(storage, 0), _TAKES_UP_SPACE),
        space_taken=_get(storage, 1),
        is_original_quality=_flag(_get(storage, 2), _ORIGINAL_QUALITY),
    )


def _parse_album(raw) -> Album:
    info = _get(_extra_fields(raw), _EXTRA_ALBUM)
    return Album(
        media_key=_get(raw, 0),
        title=_get(info, 1),
        item_count=_get(info, 3),
        is_shared=bool(_get(info, 4)),
        auth_key=_get(info, 5),
        modified=_from_ms(_get(info, 2, 9)),
    )


# --- Helpers -----------------------------------------------------------------------

def _get(data, *path):
    """Follow list positions / object keys into nested data; None if anything's missing."""
    for step in path:
        try:
            data = data[step]
        except (IndexError, KeyError, TypeError):
            return None
    return data


def _extra_fields(raw) -> dict:
    last = _get(raw, -1)
    return last if isinstance(last, dict) else {}


def _flag(value, true_value) -> bool | None:
    return None if value is None else value == true_value


def _from_ms(ms) -> datetime | None:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if ms else None
