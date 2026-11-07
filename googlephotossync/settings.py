"""Read and save app settings."""

import json
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent.parent
# Local-only files: Chrome profiles (with Google logins), settings, scrape results.
# ensure_data_dir() puts a .gitignore inside it, so git ignores it wherever it lives.
DATA_DIR = PROJECT_DIR / "data"
SETTINGS_FILE = DATA_DIR / "settings.json"

SERVER_HOST = "127.0.0.1"  # this computer only; the server opens Chrome windows here
SERVER_PORT = 8000
SERVER_URL = f"http://{SERVER_HOST}:{SERVER_PORT}"


def ensure_data_dir() -> None:
    """Create DATA_DIR if needed, with a .gitignore that makes git ignore everything in it."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    gitignore = DATA_DIR / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text("# Local data; never commit\n*\n", encoding="utf-8")


def load_settings() -> dict:
    if not SETTINGS_FILE.exists():
        return {}
    return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))


def save_settings(settings: dict) -> None:
    ensure_data_dir()
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")
