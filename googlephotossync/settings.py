"""Read and save app settings."""

import json
import os
from pathlib import Path

# This computer's files: Chrome profiles (with Google logins), settings, scrape results.
# Kept in %LOCALAPPDATA%\GooglePhotosSync, outside the project folder.
DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "GooglePhotosSync"
SETTINGS_FILE = DATA_DIR / "settings.json"

SERVER_HOST = "127.0.0.1"  # this computer only; the server opens Chrome windows here
SERVER_PORT = 8000
SERVER_URL = f"http://{SERVER_HOST}:{SERVER_PORT}"


def ensure_data_dir() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def load_settings() -> dict:
    if not SETTINGS_FILE.exists():
        return {}
    return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))


def save_settings(settings: dict) -> None:
    ensure_data_dir()
    SETTINGS_FILE.write_text(json.dumps(settings, indent=2), encoding="utf-8")
