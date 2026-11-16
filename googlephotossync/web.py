"""Web server: serves the page and handles its button clicks."""

from datetime import datetime
from pathlib import Path

from fastapi import Body, Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from .google import profiles, scrape
from .local import folders, scan as local_scan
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
