"""Chrome profiles used to reach Google Photos.

Each profile is its own Chrome user-data folder under data/browser-profiles, with its
own Google login. They are separate from the user's normal Chrome profiles, which
Chrome does not allow automation tools to control.

The page shows accounts, not profiles: a new profile is named new-1, new-2... and its
folder is renamed to the account (e.g. someone@gmail.com) once a login shows which
account it is.

Logging in happens in a plain Chrome window with no automation attached, because
Google refuses logins in browsers it detects are being controlled by a program.
The window opens on our instructions page (static/login-help.html), which has a
button that opens Google's login in a new tab. We only watch the tab addresses;
Playwright attaches once Google Photos has loaded, brings the instructions tab back
to the front to show the result, and closes the window a few seconds later.
"""

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

from playwright.sync_api import BrowserContext, Page, Playwright
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from .format import PAGE_DATA_ACCOUNT
from ..settings import DATA_DIR, SERVER_URL, ensure_data_dir, load_settings, save_settings

PROFILES_DIR = DATA_DIR / "browser-profiles"
INFO_FILE = "gps-profile.json"  # our notes about the profile, stored inside its folder
PHOTOS_URL = "https://photos.google.com/"
# Logged-out visits to photos.google.com land on a marketing page with no login button,
# so start at the login page; Google skips it and goes on to Photos if already logged in.
LOGIN_URL = "https://accounts.google.com/ServiceLogin?continue=https://photos.google.com/"
LOGIN_HELP_URL = f"{SERVER_URL}/login-help"  # our instructions page; ?profile=<name> is added
LOGIN_DONE_SECONDS = 5  # how long the instructions page shows "logged in" before Chrome closes
CHECK_TIMEOUT_MS = 60 * 1000
# Reads the logged-in account from the page; it only exists once signed in
READ_ACCOUNT_JS = "key => window.WIZ_global_data?.[key] ?? null"
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.@+-]{1,100}$")  # an account, or new-N before the first login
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
    with _lock:
        # catches folders a login couldn't rename (Chrome still closing) and ones made before this naming
        for folder in list(PROFILES_DIR.iterdir()):
            if folder.is_dir():
                _name_after_account(folder.name)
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


def create_profile() -> str:
    """Make a profile named new-N, renamed to its account after login; returns its name."""
    ensure_data_dir()
    PROFILES_DIR.mkdir(exist_ok=True)
    n = 1
    while _profile_dir(f"new-{n}").exists():
        n += 1
    name = f"new-{n}"
    _profile_dir(name).mkdir()
    _write_info(name, {"account": None, "logged_in": False, "last_checked": None, "error": None})
    return name


def _name_after_account(name: str) -> None:
    """Rename an idle profile's folder to the account it's logged in to. Call with _lock held."""
    account = _read_info(name).get("account")
    if not account or account == name or name in _busy or not NAME_PATTERN.match(account):
        return
    target = _profile_dir(account)
    try:
        if target.exists():
            # the account was added again: the newer login replaces the older one
            if account in _busy:
                return  # tried again once the older one is free
            shutil.rmtree(target)
        _profile_dir(name).rename(target)
    except OSError:
        return  # Chrome may still be closing; tried again next time the list is read
    settings = load_settings()
    if settings.get("selected_profile") == name:
        settings["selected_profile"] = account
        save_settings(settings)


def delete_profile(name: str) -> None:
    folder = _existing_profile_dir(name)
    if name in _busy:
        raise RuntimeError("Close this account's window first.")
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
    """Open plain Chrome on our login instructions page and wait for the user to log in to Google."""
    run_in_background(name, "login", _login_worker)


def start_check(name: str) -> None:
    """Open the profile with Playwright and see whether Google Photos loads logged in."""
    run_in_background(name, "checking", _check_worker)


def start_test(name: str) -> None:
    """Open Google Photos with the profile and run test JavaScript in the page."""
    run_in_background(name, "testing", _test_worker)


def get_account(name: str | None) -> str | None:
    """The Google account the profile was last seen logged in as, or None."""
    return _read_info(name).get("account") if name else None


def busy_task(name: str | None) -> str | None:
    """What the profile is busy with ("login", "checking", ...), or None."""
    return _busy.get(name) if name else None


def run_in_background(name: str, task: str, worker) -> None:
    """Run worker(name) on its own thread, marking the profile busy with `task` meanwhile."""
    _existing_profile_dir(name)
    with _lock:
        if name in _busy:
            raise RuntimeError("A window is already open for this account.")
        _busy[name] = task
    threading.Thread(target=_run_task, args=(name, worker), daemon=True).start()


def _run_task(name: str, worker) -> None:
    try:
        worker(name)
    finally:
        with _lock:
            _busy.pop(name, None)
            _name_after_account(name)  # a login or check may have just found the account


def _login_worker(name: str) -> None:
    chrome = _find_chrome()
    if chrome is None:
        _save_result(name, logged_in=False, error="Google Chrome needs to be installed on this computer.")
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
        f"{LOGIN_HELP_URL}?{urllib.parse.urlencode({'profile': name})}",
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
    """Login is done: read the account from the Photos tab, show the result on the
    instructions tab, then close Chrome."""
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            pages = [pg for ctx in browser.contexts for pg in ctx.pages]
            page = next(pg for pg in pages if pg.url.startswith(PHOTOS_URL))
            page.wait_for_function(READ_ACCOUNT_JS, arg=PAGE_DATA_ACCOUNT, timeout=CHECK_TIMEOUT_MS)
            account = page.evaluate(READ_ACCOUNT_JS, PAGE_DATA_ACCOUNT)
            # the instructions tab watches for this result and shows it
            _save_result(name, logged_in=True, account=account)
            try:
                help_page = next((pg for pg in pages if pg.url.startswith(f"{LOGIN_HELP_URL}?")), None)
                if help_page:
                    help_page.bring_to_front()
                    time.sleep(LOGIN_DONE_SECONDS)
                # close Chrome properly so it saves the login to disk
                browser.new_browser_cdp_session().send("Browser.close")
            except PlaywrightError:
                pass  # the user closed the window first; the login is already saved
    except (PlaywrightError, StopIteration) as e:
        chrome_process.wait()  # leave it to the user to close Chrome
        _save_result(name, logged_in=False, error=f"Couldn't read the account: {e}")
        return
    try:
        chrome_process.wait(timeout=30)
    except subprocess.TimeoutExpired:
        pass  # still closing; the login is already confirmed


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
        _save_result(name, logged_in=False, error="Click Log in.")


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
        return "The window was closed before the check finished."
    return str(e).splitlines()[0]


def _find_chrome() -> Path | None:
    return next((p for p in CHROME_PATHS if p.is_file()), None)


def _profile_dir(name: str) -> Path:
    return PROFILES_DIR / name


def _existing_profile_dir(name: str) -> Path:
    folder = _profile_dir(name)
    if not NAME_PATTERN.match(name) or not folder.is_dir():
        raise LookupError("That account isn't in the app.")
    return folder


def _read_info(name: str) -> dict:
    path = _profile_dir(name) / INFO_FILE
    if not path.exists():
        return {"account": None, "logged_in": False, "last_checked": None, "error": None}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_info(name: str, info: dict) -> None:
    (_profile_dir(name) / INFO_FILE).write_text(json.dumps(info, indent=2), encoding="utf-8")
