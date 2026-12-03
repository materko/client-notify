"""Shared helpers for the notifier test suite.

- This module is not a test module. unittest discover ignores it because its
  name does not start with "test".
- It gives every test file the same small config fixture and repo paths.
"""

import copy
import json
import os

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CALENDAR_FILE = os.path.join(REPO_ROOT, "notifier", "modules", "odpad", "calendar_data.json")
FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def base_raw_config():
    """Return a fresh raw config dict with one odpad subscriber (jan)."""
    return {
        "timezone": "Europe/Bratislava",
        "admin_email": "admin@example.com",
        "smtp": {"host": "smtp.example.com", "port": 587, "security": "starttls",
                 "username": "", "password_file": "smtp_password", "from": "Notifier <n@example.com>"},
        "kuma": {"push_url": ""},
        "logging": {"level": "INFO", "syslog": False},
        "modules": {"odpad": {"enabled": True,
                               "page_check": {"url": "https://example.invalid/kalendar", "interval_hours": 24},
                               "sheets": {"enabled": True, "interval_days": 7}}},
        "recipients": [
            {"id": "jan", "email": "jan@example.com", "name": "Ján", "enabled": True,
             "subscriptions": {"odpad": {
                 "types": ["zko", "bio"],
                 "zko": {"area": "chgrob", "frequency": "F26"},
                 "reminders": [{"days_before": 1, "at": "18:00"}],
                 "collection_at": "05:00",
             }}},
        ],
    }


def write_config(dirpath, raw=None):
    """Write a config.json in dirpath and return its path."""
    raw = copy.deepcopy(raw) if raw is not None else base_raw_config()
    path = os.path.join(dirpath, "config.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False)
    return path


def read_fixture(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()
