"""Web server: serves the page and handles its button clicks."""

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .google import profiles, scrape

STATIC_DIR = Path(__file__).parent / "static"

app = FastAPI(title="GooglePhotosSync")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")  # style.css, common.js


class AddProfileRequest(BaseModel):
    name: str


@app.get("/")
def index():
    """The Library page."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/profiles")
def profiles_page():
    return FileResponse(STATIC_DIR / "profiles.html")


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


@app.post("/api/profiles")
def add_profile(body: AddProfileRequest):
    _run(profiles.create_profile, body.name)
    _run(profiles.start_login, body.name)


@app.post("/api/profiles/{name}/login")
def log_in(name: str):
    _run(profiles.start_login, name)


@app.post("/api/profiles/{name}/check")
def check_login(name: str):
    _run(profiles.start_check, name)


@app.post("/api/profiles/{name}/test")
def test_profile(name: str):
    _run(profiles.start_test, name)


@app.post("/api/profiles/{name}/select")
def select_profile(name: str):
    _run(profiles.select_profile, name)


@app.delete("/api/profiles/{name}")
def delete_profile(name: str):
    _run(profiles.delete_profile, name)


@app.get("/api/scrape")
def get_scrape():
    return scrape.status()


@app.post("/api/scrape/full")
def run_full_scrape():
    _run(scrape.start_full_scrape)


@app.post("/api/scrape/changes")
def run_get_changes():
    _run(scrape.start_get_changes)


@app.post("/api/scrape/stop")
def stop_scrape():
    scrape.stop()


def _run(action, *args):
    """Call action(*args). Turn a LookupError into a 404 response and a ValueError or
    RuntimeError into a 400, each carrying the error's message for the page to show."""
    try:
        return action(*args)
    except LookupError as e:
        raise HTTPException(404, str(e))
    except (ValueError, RuntimeError) as e:
        raise HTTPException(400, str(e))
