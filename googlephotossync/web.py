"""Web server: serves the page and handles its button clicks."""

import os
from contextlib import closing
from datetime import datetime
from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import copy_details, db, reports
from .google import pictures, profiles, scrape
from .local import folders, scan as local_scan
from .local.computer import computer_id, computer_name
from .local.recycle import recycle
from .local.thumbnail import thumbnail
from .settings import load_settings, save_settings

STATIC_DIR = Path(__file__).parent / "static"
# Raise this when terms.html changes in a way users must accept again.
TERMS_VERSION = 1

app = FastAPI(title="GooglePhotosSync")


@app.middleware("http")
async def no_stale_pages(request, call_next):
    """Make the browser check for a newer copy of each page file, so it never runs old code."""
    response = await call_next(request)
    if not request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")  # style.css, common.js


def _terms_accepted() -> bool:
    return load_settings().get("terms_accepted", {}).get("version") == TERMS_VERSION


def _require_terms() -> None:
    """Refuse anything that talks to Google until the user has accepted the terms."""
    if not _terms_accepted():
        raise HTTPException(403, "Accept the terms of use first: open the app's home page.")


_GOOGLE = [Depends(_require_terms)]


@app.get("/")
def index():
    """The main page: accounts and their Google Photos scrapes."""
    if not _terms_accepted():
        return RedirectResponse("/terms")
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/terms")
def terms_page():
    """Risk warning the user must accept before using the app."""
    return FileResponse(STATIC_DIR / "terms.html")


@app.post("/api/terms")
def accept_terms():
    settings = load_settings()
    settings["terms_accepted"] = {"version": TERMS_VERSION, "at": datetime.now().isoformat(timespec="seconds")}
    save_settings(settings)


@app.get("/login-help")
def login_help():
    """Instructions page shown in the Chrome window that opens to log in a profile."""
    return FileResponse(STATIC_DIR / "login-help.html")


@app.get("/login-help/google")
def open_google_login():
    """The instructions page's "Open Google login" button links here."""
    return RedirectResponse(profiles.LOGIN_URL)


@app.get("/api/profiles")
def get_profiles():
    return profiles.list_profiles()


@app.post("/api/profiles", dependencies=_GOOGLE)
def add_profile():
    """The page's + tab: a new account, logged in through the window that opens."""
    name = profiles.create_profile()
    _run(profiles.start_login, name)
    return {"name": name}


@app.post("/api/profiles/{name}/login", dependencies=_GOOGLE)
def log_in(name: str):
    _run(profiles.start_login, name)


@app.post("/api/profiles/{name}/select")
def select_profile(name: str):
    _run(profiles.select_profile, name)


@app.delete("/api/profiles/{name}")
def delete_profile(name: str):
    _run(profiles.delete_profile, name)


@app.get("/api/scrape")
def get_scrape():
    return scrape.status()


@app.post("/api/scrape/full", dependencies=_GOOGLE)
def run_full_scrape():
    _run(scrape.start_full_scrape)


@app.post("/api/scrape/changes", dependencies=_GOOGLE)
def run_get_changes():
    _run(scrape.start_get_changes)


@app.post("/api/scrape/stop")
def stop_scrape():
    scrape.stop()


@app.get("/reports/google-only")
def google_only_page():
    """Report: items on Google that aren't on this computer, with possible matches."""
    return FileResponse(STATIC_DIR / "google-only.html")


@app.get("/api/reports/google-only")
def google_only_report():
    return reports.google_only(_selected_account(), computer_id())


@app.get("/reports/review-pairs")
def pairs_to_check_page():
    """Report: pairs not proven by file contents, to look over and unpair if wrong."""
    return FileResponse(STATIC_DIR / "review-pairs.html")


@app.get("/api/reports/review-pairs")
def pairs_to_check_report():
    return reports.pairs_to_check(_selected_account(), computer_id())


@app.get("/reports/local-duplicates")
def local_duplicates_page():
    """Report: files on this computer that may be the same photo or video."""
    return FileResponse(STATIC_DIR / "local-duplicates.html")


@app.get("/api/reports/local-duplicates")
def local_duplicates_report():
    return reports.local_duplicates(computer_id())


@app.get("/download-missing")
def download_missing_page():
    """Puts the items missing from this computer in an album, to download as a zip."""
    return FileResponse(STATIC_DIR / "download-missing.html")


@app.get("/api/download-missing")
def download_missing_status():
    account = _selected_account()
    items, left_out = reports.missing_items(account, computer_id())
    albums = scrape.split_into_albums(items)
    running = profiles.busy_task(load_settings().get("selected_profile")) == "making album"
    s = scrape.status()
    return {
        "account": account,
        "items": len(items),
        "size": sum(i["size"] for i in items),
        "albums": [{"items": len(a), "size": sum(i["size"] for i in a)} for a in albums],
        "left_out": left_out,
        "running": running,
        "stopping": running and s["stopping"],
        "progress": s["progress"] if running else None,
        "busy": profiles.busy_task(load_settings().get("selected_profile")),
        "rate_limited_until": s["rate_limited_until"],
        "last": db.last_download_run(account, computer_id()),
        # the last run stopped or failed partway and can carry on where it left off
        "can_continue": scrape.continue_plan(account, computer_id(), items) is not None,
    }


@app.post("/api/download-missing", dependencies=_GOOGLE)
def make_download_album(empty_old: bool = Body(False), carry_on: bool = Body(False)):
    """empty_old: the user agreed to empty the albums from last time if they still have items.
    carry_on: continue the last run, which stopped or failed partway."""
    account = _selected_account()
    items, _ = reports.missing_items(account, computer_id())
    if carry_on:
        plan = scrape.continue_plan(account, computer_id(), items)
        if plan is None:
            raise HTTPException(400, "The last run can't be continued. Click Make albums to start over.")
        _run(scrape.start_continue_albums, plan)
    else:
        _run(scrape.start_make_album, f"Missing from {computer_name()}", items, empty_old)


@app.get("/copy-details")
def copy_details_page():
    """Copies dates and descriptions from Google items to their paired files (section 5)."""
    return FileResponse(STATIC_DIR / "copy-details.html")


@app.get("/api/copy-details")
def copy_details_plan():
    return {**copy_details.plan(_selected_account(), computer_id()), **copy_details.status(),
            "folders": [f["path"] for f in folders.list_folders()]}


@app.get("/api/copy-details/status")
def copy_details_status():
    return copy_details.status()


@app.post("/api/copy-details")
def start_copy_details(fields: list[str] = Body(), paths: list[str] = Body()):
    _run(copy_details.start, _selected_account(), fields, paths)


@app.post("/api/copy-details/stop")
def stop_copy_details():
    copy_details.stop()


@app.post("/api/pairs")
def pair_by_hand(pairs: list[dict] = Body(embed=True)):
    """Pairs chosen in the "Only on Google" report: [{media_key, path}, ...]."""
    added = db.pair_by_hand(_selected_account(), computer_id(), [(p["media_key"], p["path"]) for p in pairs])
    return {"added": added}


@app.post("/api/pairs/reject")
def reject(media_key: str = Body(), path: str = Body()):
    """A possible match in the "Only on Google" report that isn't the same: never suggest or pair it."""
    db.unpair(_selected_account(), computer_id(), media_key, path)


@app.post("/api/pairs/check")
def check_pair(media_key: str = Body(), path: str = Body()):
    """The user says a pair in "Review pairings" is right."""
    db.check_pair(_selected_account(), computer_id(), media_key, path)


@app.post("/api/pairs/unpair")
def unpair(media_key: str = Body(), path: str = Body()):
    db.unpair(_selected_account(), computer_id(), media_key, path)


def _selected_account() -> str:
    account = profiles.get_account(load_settings().get("selected_profile"))
    if not account:
        raise HTTPException(404, "Choose a Google account on the main page first.")
    return account


@app.get("/reports/review")
def review_page():
    """Match suggestions from the "Only on Google" report, one item at a time, with pictures."""
    return FileResponse(STATIC_DIR / "review.html")


@app.get("/reports/review-pairs/one-at-a-time")
def review_pairs_page():
    """Review pairings, one at a time, with pictures."""
    return FileResponse(STATIC_DIR / "review-pairs-one-at-a-time.html")


@app.get("/api/google-items/{media_key}/picture", dependencies=_GOOGLE)
def google_picture(media_key: str):
    """The item's picture, fetched through the app's browser window (see google/pictures.py)."""
    url = db.thumbnail_url(_selected_account(), media_key)
    if not url:
        raise HTTPException(404, "The app has no picture for this item.")
    try:
        body, content_type = pictures.fetch(url)
    except pictures.PicturesUnavailable as e:
        raise HTTPException(503, str(e))
    return Response(body, media_type=content_type, headers={"Cache-Control": "max-age=3600"})


@app.get("/api/local-files/thumbnail")
def local_thumbnail(path: str):
    """The picture File Explorer shows for a scanned file."""
    if not db.is_local_file(computer_id(), path):
        raise HTTPException(404, "That file isn't in the scanned folders.")
    try:
        body, content_type = thumbnail(path)
        return Response(body, media_type=content_type, headers={"Cache-Control": "max-age=3600"})
    except OSError as e:
        raise HTTPException(404, str(e))


@app.post("/api/local-files/open")
def open_local_file(path: str = Body(embed=True)):
    """Opens a scanned file in the program Windows uses for it, on this computer's screen."""
    # only files a scan found, so the page can't be used to run anything else
    if not db.is_local_file(computer_id(), path):
        raise HTTPException(404, "That file isn't in the scanned folders.")
    if not os.path.exists(path):
        raise HTTPException(404, "That file isn't there any more. Scan folders to update the list.")
    os.startfile(path)


@app.post("/api/local-files/delete")
def delete_local_file(path: str = Body(embed=True)):
    """Moves a scanned file to the Recycle Bin and forgets it (and its pairing)."""
    if not db.is_local_file(computer_id(), path):
        raise HTTPException(404, "That file isn't in the scanned folders.")
    if os.path.exists(path):
        try:
            recycle(path)
        except OSError as e:
            raise HTTPException(400, f"The file couldn't be deleted: {e}")
    with closing(db.connect()) as conn:
        db.remove_local_files(conn, computer_id(), [path])


@app.get("/api/folders")
def get_folders():
    return folders.list_folders()


@app.post("/api/folders/pick")
def pick_folder():
    """Opens the Windows folder picker on this computer and adds the chosen folder."""
    return _run(folders.pick_folder)


@app.post("/api/folders/remove")
def remove_folder(path: str = Body(embed=True)):
    _run(folders.remove_folder, path)


@app.get("/api/local-scan")
def get_local_scan():
    return local_scan.status()


@app.post("/api/local-scan/start")
def start_local_scan():
    _run(local_scan.start)


@app.post("/api/local-scan/stop")
def stop_local_scan():
    local_scan.stop()


def _run(action, *args):
    """Call action(*args). Turn a LookupError into a 404 response and a ValueError or
    RuntimeError into a 400, each carrying the error's message for the page to show."""
    try:
        return action(*args)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))
