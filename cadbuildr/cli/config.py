"""Where the CLI keeps its sign-in and cache, and which Hub it talks to.

* Hub: ``CADBUILDR_HUB_URL``, else the Hub the saved sign-in belongs to,
  else https://hub.cadbuildr.com.
* Sign-in: ``CADBUILDR_TOKEN`` (any token the Hub accepts), else
  ``~/.config/cadbuildr/credentials.json`` (mode 600), written by
  ``cadbuildr auth login``. That file holds either a Hub key
  (``{"token": "cbmcp_…"}``) or a browser sign-in
  (``{"access_token", "refresh_token", "expires_at"}``).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

DEFAULT_HUB_URL = "https://hub.cadbuildr.com"


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "cadbuildr"


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "cadbuildr"


def credentials_path() -> Path:
    return config_dir() / "credentials.json"


def load_credentials() -> dict[str, Any]:
    try:
        data = json.loads(credentials_path().read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_credentials(creds: dict[str, Any]) -> Path:
    path = credentials_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # Create it private: never let the token sit world-readable, even briefly.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(creds))
    path.chmod(0o600)
    return path


def clear_credentials() -> bool:
    path = credentials_path()
    if path.exists():
        path.unlink()
        return True
    return False


def resolve_hub_url() -> str:
    return (
        os.environ.get("CADBUILDR_HUB_URL", "").strip()
        or str(load_credentials().get("hub_url") or "")
        or DEFAULT_HUB_URL
    ).rstrip("/")
