"""Chrome profiles used to reach Google Photos.

Each profile is its own Chrome user-data folder under data/browser-profiles, with its
own Google login. They are separate from the user's normal Chrome profiles, which
Chrome does not allow automation tools to control.

Logging in happens in a plain Chrome window with no automation attached, because
Google refuses logins in browsers it detects are being controlled by a program.
We only watch the tab addresses; Playwright attaches once Google Photos has loaded.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, Playwright
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .format import PAGE_DATA_ACCOUNT
from ..settings import DATA_DIR, ensure_data_dir, load_settings, save_settings

PROFILES_DIR = DATA_DIR / "browser-profiles"
INFO_FILE = "gps-profile.json"  # our notes about the profile, stored inside its folder
PHOTOS_URL = "https://photos.google.com/"
# Logged-out visits to photos.google.com land on a marketing page with no login button,
# so start at the login page; Google skips it and goes on to Photos if already logged in.
LOGIN_URL = "https://accounts.google.com/ServiceLogin?continue=https://photos.google.com/"
CHECK_TIMEOUT_MS = 60 * 1000
# Reads the logged-in account from the page; it only exists once signed in
READ_ACCOUNT_JS = "key => window.WIZ_global_data?.[key] ?? null"
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
CHROME_PATHS = [
    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
]

# Profiles that are in use, mapped to what's happening ("login" or "checking").
# Chrome can't open the same profile folder twice, so only one task per profile at a time.
_busy: dict[str, str] = {}
_lock = threading.Lock()


def list_profiles() -> list[dict]:
    if not PROFILES_DIR.exists():
        return []
    selected = load_settings().get("selected_profile")
    result = []
    for folder in sorted(PROFILES_DIR.iterdir()):
        if folder.is_dir():
            info = _read_info(folder.name)
            info["name"] = folder.name
            info["selected"] = folder.name == selected
            info["busy"] = _busy.get(folder.name)
            result.append(info)
    return result


def create_profile(name: str) -> None:
    if not NAME_PATTERN.match(name):
        raise ValueError("Use 1-40 letters, numbers, dashes or underscores.")
    folder = _profile_dir(name)
    if folder.exists():
        raise ValueError(f"A profile named '{name}' already exists.")
    ensure_data_dir()
    folder.mkdir(parents=True)
    _write_info(name, {"account": None, "logged_in": False, "last_checked": None, "error": None})

    # the first profile is selected automatically
    settings = load_settings()
    if not settings.get("selected_profile"):
        settings["selected_profile"] = name
        save_settings(settings)


def delete_profile(name: str) -> None:
    folder = _existing_profile_dir(name)
    if name in _busy:
        raise RuntimeError("Close the profile's Chrome window first.")
    shutil.rmtree(folder)

    settings = load_settings()
    if settings.get("selected_profile") == name:
        settings["selected_profile"] = None
        save_settings(settings)


def select_profile(name: str) -> None:
    _existing_profile_dir(name)
    settings = load_settings()
    settings["selected_profile"] = name
    save_settings(settings)


def start_login(name: str) -> None:
    """Open plain Chrome on the Google login page; check the login once the window is closed."""
    run_in_background(name, "login", _login_worker)


def start_check(name: str) -> None:
    """Open the profile with Playwright and see whether Google Photos loads logged in."""
    run_in_background(name, "checking", _check_worker)


def start_test(name: str) -> None:
    """Open Google Photos with the profile and run test JavaScript in the page."""
    run_in_background(name, "testing", _test_worker)


def busy_task(name: str | None) -> str | None:
    """What the profile is busy with ("login", "checking", ...), or None."""
    return _busy.get(name) if name else None


def run_in_background(name: str, task: str, worker) -> None:
    """Run worker(name) on its own thread, marking the profile busy with `task` meanwhile."""
    _existing_profile_dir(name)
    with _lock:
        if name in _busy:
            raise RuntimeError("Chrome is already open for this profile.")
        _busy[name] = task
    threading.Thread(target=_run_task, args=(name, worker), daemon=True).start()


def _run_task(name: str, worker) -> None:
    try:
        worker(name)
    finally:
        with _lock:
            _busy.pop(name, None)


def _login_worker(name: str) -> None:
    chrome = _find_chrome()
    if chrome is None:
        _save_result(name, logged_in=False, error="Couldn't find Chrome on this computer.")
        return
    port = _free_port()
    chrome_process = subprocess.Popen([
        str(chrome),
        f"--user-data-dir={_profile_dir(name)}",
        # lets us list the open tabs' addresses without attaching to any page during login
        f"--remote-debugging-port={port}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",  # this profile only needs the Google login, not bookmarks/extensions
        LOGIN_URL,
    ])

    # wait for a tab to reach Google Photos (logged in) or for the user to close Chrome
    while chrome_process.poll() is None:
        if any(url.startswith(PHOTOS_URL) for url in _open_tab_urls(port)):
            _busy[name] = "checking"
            _finish_login(name, port, chrome_process)
            return
        time.sleep(2)

    # the user closed the window themselves; see whether the login took
    _busy[name] = "checking"
    _check_worker(name)


def _finish_login(name: str, port: int, chrome_process: subprocess.Popen) -> None:
    """Login is done: read the account from the Photos tab, then close Chrome."""
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            pages = [pg for ctx in browser.contexts for pg in ctx.pages]
            page = next(pg for pg in pages if pg.url.startswith(PHOTOS_URL))
            page.wait_for_function(READ_ACCOUNT_JS, arg=PAGE_DATA_ACCOUNT, timeout=CHECK_TIMEOUT_MS)
            account = page.evaluate(READ_ACCOUNT_JS, PAGE_DATA_ACCOUNT)
            # close Chrome properly so it saves the login to disk
            browser.new_browser_cdp_session().send("Browser.close")
    except (PlaywrightError, StopIteration) as e:
        chrome_process.wait()  # leave it to the user to close Chrome
        _save_result(name, logged_in=False, error=f"Couldn't read the account: {e}")
        return
    try:
        chrome_process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass  # still closing; the login is already confirmed
    _save_result(name, logged_in=True, account=account)


def _open_tab_urls(port: int) -> list[str]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=2) as response:
            return [t["url"] for t in json.load(response) if t.get("type") == "page"]
    except (OSError, ValueError):
        return []  # Chrome not ready yet, or closing


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


HIDE_WEBDRIVER_JS = "Object.defineProperty(Navigator.prototype, 'webdriver', { get: () => false });"


def launch_profile(playwright: Playwright, name: str) -> BrowserContext:
    """Open Chrome with a profile under Playwright's control, reusing its saved login."""
    browser = playwright.chromium.launch_persistent_context(
        user_data_dir=_existing_profile_dir(name),
        channel="chrome",  # use the installed Chrome, not Playwright's Chromium
        headless=False,
        # Playwright turns Chrome's sandbox off by default, which shows a warning bar
        chromium_sandbox=True,
        # this flag marks the browser as automated and shows a warning bar
        ignore_default_args=["--enable-automation"],
    )
    # navigator.webdriver tells pages the browser is being controlled by a program;
    # hide it before any page script runs
    browser.add_init_script(HIDE_WEBDRIVER_JS)
    return browser


def open_photos_page(browser: BrowserContext) -> Page:
    """Go to Google Photos in the browser's first tab and wait until it's loaded and logged in."""
    page = browser.pages[0] if browser.pages else browser.new_page()
    page.goto(PHOTOS_URL)
    page.wait_for_function(READ_ACCOUNT_JS, arg=PAGE_DATA_ACCOUNT, timeout=CHECK_TIMEOUT_MS)
    return page


def _check_worker(name: str) -> None:
    try:
        with sync_playwright() as p:
            browser = launch_profile(p, name)
            try:
                page = browser.pages[0] if browser.pages else browser.new_page()
                page.goto(PHOTOS_URL)
                # logged-out visits get redirected away from photos.google.com
                page.wait_for_function(
                    f"key => location.hostname !== 'photos.google.com' || ({READ_ACCOUNT_JS})(key)",
                    arg=PAGE_DATA_ACCOUNT,
                    timeout=CHECK_TIMEOUT_MS,
                )
                account = page.evaluate(READ_ACCOUNT_JS, PAGE_DATA_ACCOUNT)
            finally:
                try:
                    browser.close()
                except PlaywrightError:
                    pass  # user already closed the window
    except PlaywrightError as e:
        _save_result(name, logged_in=False, error=_describe_error(e))
        return

    if account:
        _save_result(name, logged_in=True, account=account)
    else:
        _save_result(name, logged_in=False, error="Not logged in. Click Log in.")


# Shows a banner on the page and returns a few values read from it
TEST_JS = """
accountKey => {
    const banner = document.createElement("div");
    banner.textContent = "GooglePhotosSync: JavaScript injected";
    banner.style.cssText = "position:fixed;top:0;left:0;right:0;z-index:99999;" +
        "padding:8px;background:#1a7f37;color:#fff;font:16px sans-serif;text-align:center";
    document.body.appendChild(banner);
    return {
        title: document.title,
        account: window.WIZ_global_data?.[accountKey] ?? null,
        url: location.href,
        webdriver: navigator.webdriver,  // should be false; true means automation is visible
    };
}
"""
TEST_BANNER_SECONDS = 5


def _test_worker(name: str) -> None:
    info = _read_info(name)
    try:
        with sync_playwright() as p:
            browser = launch_profile(p, name)
            try:
                page = open_photos_page(browser)
                info["test"] = {"ok": True, **page.evaluate(TEST_JS, PAGE_DATA_ACCOUNT)}
                page.wait_for_timeout(TEST_BANNER_SECONDS * 1000)  # time to see the banner
            finally:
                try:
                    browser.close()
                except PlaywrightError:
                    pass  # user already closed the window
    except PlaywrightError as e:
        info["test"] = {"ok": False, "error": _describe_error(e)}
    info["test"]["ran_at"] = datetime.now().isoformat(timespec="seconds")
    _write_info(name, info)


def _save_result(name: str, logged_in: bool, account: str | None = None, error: str | None = None) -> None:
    info = _read_info(name)
    info["logged_in"] = logged_in
    info["error"] = error
    if account:
        info["account"] = account
    info["last_checked"] = datetime.now().isoformat(timespec="seconds")
    _write_info(name, info)


def _describe_error(e: PlaywrightError) -> str:
    if isinstance(e, PlaywrightTimeoutError):
        return "Timed out waiting for Google Photos to load."
    if "closed" in str(e):
        return "The Chrome window was closed before the check finished."
    return str(e).splitlines()[0]


def _find_chrome() -> Path | None:
    return next((p for p in CHROME_PATHS if p.is_file()), None)


def _profile_dir(name: str) -> Path:
    return PROFILES_DIR / name


def _existing_profile_dir(name: str) -> Path:
    folder = _profile_dir(name)
    if not NAME_PATTERN.match(name) or not folder.is_dir():
        raise LookupError(f"No profile named '{name}'.")
    return folder


def _read_info(name: str) -> dict:
    path = _profile_dir(name) / INFO_FILE
    if not path.exists():
        return {"account": None, "logged_in": False, "last_checked": None, "error": None}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_info(name: str, info: dict) -> None:
    (_profile_dir(name) / INFO_FILE).write_text(json.dumps(info, indent=2), encoding="utf-8")
