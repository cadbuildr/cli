"""git access to private Hub libraries, like ``gh auth setup-git``.

Private CADbuildr libraries live on the Hub's git host and are pinned at
their canonical URLs (``git+https://<git host>/<owner>/<lib>@<tag>``). That
host knows nothing about Hub membership, so git reads them through the Hub
instead:

* ``cadbuildr auth setup-git`` asks the Hub which git host it fronts, then
  writes two things to ``~/.gitconfig``: ``url."<hub>/git/".insteadOf
  "https://<git host>/"`` (reads go to the Hub) and a credential helper for
  the Hub host.
* ``cadbuildr auth git-credential`` is that helper: git calls it, it asks the
  Hub for a 1-hour git-read token with the CLI's sign-in, and hands it to git.

After that, plain ``git clone`` / ``uv sync`` / ``pip install`` of a library
you can read on the Hub (public, yours, or your organization's) just works.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Optional, TextIO
from urllib.parse import urlsplit

import requests

from cadbuildr.cli import config

# Ask for a new token this long before the cached one expires.
REFRESH_MARGIN_S = 120


class GitAuthError(RuntimeError):
    pass


def _origin(url: str) -> str:
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise GitAuthError(f"not an http(s) URL: {url!r}")
    return f"{parts.scheme}://{parts.netloc}"


def _base(url: str) -> str:
    return url.strip().rstrip("/") + "/"


def helper_command(argv0: Optional[str] = None) -> str:
    """How git should run this CLI: an absolute path when we have one."""
    candidate = argv0 if argv0 is not None else sys.argv[0]
    if (
        candidate
        and os.path.basename(candidate).startswith("cadbuildr")
        and os.path.isfile(candidate)
    ):
        exe = os.path.abspath(candidate)
    else:
        exe = shutil.which("cadbuildr") or ""
    if exe:
        return f"!{shlex.quote(exe)} auth git-credential"
    return f"!{shlex.quote(sys.executable)} -m cadbuildr.cli auth git-credential"


def git_config_entries(hub_url: str, forgejo_url: str, helper: str) -> list[list[str]]:
    """The ``git config --global`` calls setup-git makes, in order."""
    hub_git = _base(hub_url) + "git/"
    credential_key = f"credential.{_origin(hub_url)}.helper"
    return [
        ["--replace-all", f"url.{hub_git}.insteadOf", _base(forgejo_url)],
        # An empty value first resets helpers inherited from system config
        # (osxkeychain, manager…), exactly like `gh auth setup-git`.
        ["--replace-all", credential_key, ""],
        ["--add", credential_key, helper],
    ]


def git_host_from_hub(hub_url: str, cli_token: str, *, session: Any = requests) -> str:
    """The git host the Hub fronts (``forgejo_base_url`` of /api/v1/git/token).
    Also proves the sign-in works before git config is touched."""
    resp = session.post(
        f"{hub_url.rstrip('/')}/api/v1/git/token",
        headers={"Authorization": f"Bearer {cli_token}"},
        timeout=30,
    )
    if resp.status_code == 401:
        raise GitAuthError("the Hub refused the sign-in: run `cadbuildr auth login`")
    if resp.status_code >= 400:
        raise GitAuthError(f"this Hub has no git endpoint (HTTP {resp.status_code})")
    host = str(resp.json().get("forgejo_base_url") or "")
    if not host:
        raise GitAuthError(
            "the Hub did not say which git host it fronts; pass --git-host"
        )
    return _base(host)


def setup_git(
    hub_url: str,
    *,
    forgejo_url: str,
    helper: Optional[str] = None,
    run: Callable[..., Any] = subprocess.run,
) -> list[str]:
    if not shutil.which("git") and run is subprocess.run:
        raise GitAuthError("git is not installed")
    lines = []
    for entry in git_config_entries(hub_url, forgejo_url, helper or helper_command()):
        run(["git", "config", "--global", *entry], check=True)
        lines.append("git config --global " + " ".join(shlex.quote(a) for a in entry))
    return lines


def unset_git(hub_url: str, *, run: Callable[..., Any] = subprocess.run) -> None:
    hub_git = _base(hub_url) + "git/"
    for key in (f"url.{hub_git}.insteadOf", f"credential.{_origin(hub_url)}.helper"):
        run(["git", "config", "--global", "--unset-all", key], check=False)


# ── the credential helper ───────────────────────────────────────────────


def _token_cache_path() -> Path:
    return config.cache_dir() / "git-token.json"


def _read_cached(hub_url: str) -> Optional[dict[str, Any]]:
    try:
        data = json.loads(_token_cache_path().read_text())
    except (OSError, ValueError):
        return None
    if data.get("hub_url") != hub_url or not data.get("token"):
        return None
    if float(data.get("expires_at") or 0) - REFRESH_MARGIN_S <= time.time():
        return None
    return data


def _write_cached(data: dict[str, Any]) -> None:
    path = _token_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(data))
    path.chmod(0o600)


def fetch_git_token(
    hub_url: str, cli_token: Callable[[], str], *, session: Any = requests
) -> dict[str, Any]:
    """A git-read token for the signed-in user (cached until near expiry).
    ``cli_token`` is only called on a cache miss (the CLI's ``ctx.token``)."""
    cached = _read_cached(hub_url)
    if cached:
        return cached
    cli_token = cli_token()
    resp = session.post(
        f"{hub_url.rstrip('/')}/api/v1/git/token",
        headers={"Authorization": f"Bearer {cli_token}"},
        timeout=30,
    )
    if resp.status_code == 401:
        raise GitAuthError("the Hub refused the sign-in: run `cadbuildr auth login`")
    if resp.status_code >= 400:
        raise GitAuthError(
            f"the Hub could not issue a git token (HTTP {resp.status_code})"
        )
    payload = resp.json()
    data = {
        "hub_url": hub_url,
        "token": payload["token"],
        "username": payload.get("username") or "cadbuildr",
        "expires_at": float(payload.get("expires_at") or time.time() + 3600),
    }
    _write_cached(data)
    return data


def read_credential_request(stream: TextIO) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in stream:
        line = line.rstrip("\n")
        if not line:
            break
        key, _, value = line.partition("=")
        out[key] = value
    return out


def git_credential(
    operation: str,
    *,
    hub_url: str,
    cli_token: Callable[[], str],
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
    session: Any = requests,
) -> int:
    """git's credential-helper protocol (gitcredentials(7)): answer ``get``
    for the Hub host only; ``store`` / ``erase`` are no-ops (the Hub is the
    source of truth, the cache refreshes itself)."""
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    request = read_credential_request(stdin)
    if operation != "get":
        return 0
    hub = urlsplit(hub_url)
    if request.get("protocol") != hub.scheme or request.get("host") != hub.netloc:
        return 0  # not ours: let git try its other helpers
    try:
        data = fetch_git_token(hub_url, cli_token, session=session)
    except (GitAuthError, requests.RequestException) as exc:
        print(f"cadbuildr: {exc}", file=sys.stderr)
        return 0  # git then reports the 401 itself
    stdout.write(f"protocol={hub.scheme}\nhost={hub.netloc}\n")
    stdout.write(f"username={data['username']}\npassword={data['token']}\n")
    stdout.write(f"password_expiry_utc={int(data['expires_at'])}\n")
    return 0
