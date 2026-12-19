"""HTTP calls to the Hub: the command registry and the publish endpoint.

Every Hub MCP tool is also ``POST /api/v1/commands/<name>`` (same handler,
same auth, same JSON), listed by ``GET /api/v1/commands``. The CLI builds
its generated commands from that list, so the CLI and the MCP can't drift.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import time
from typing import Any, Optional

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

import requests

from cadbuildr.cli import config

REGISTRY_TTL_S = 24 * 3600
USER_AGENT = "cadbuildr-cli"


class HubError(RuntimeError):
    """A command the Hub answered with an error (status >= 400)."""

    def __init__(
        self,
        status: int,
        payload: Any,
        *,
        hub_url: Optional[str] = None,
        token: Optional[str] = None,
    ) -> None:
        self.status = status
        self.payload = payload
        super().__init__(error_message(status, payload, hub_url=hub_url, token=token))


def sso_authorize_url(
    payload: Any, *, hub_url: Optional[str] = None, token: Optional[str] = None
) -> Optional[str]:
    """For an ``sso_required`` reply, the Hub page that signs in to the
    org and authorizes this token: ``<hub>/orgs/<org>/sso?authorize=key:<id>``
    for a ``cbmcp_<id>_...`` key. None for any other reply."""
    if not isinstance(payload, dict) or payload.get("error") != "sso_required":
        return None
    org = str(payload.get("org") or "").strip()
    path = str(payload.get("url") or payload.get("sso_url") or "").strip()
    if not path and org:
        path = f"/orgs/{org}/sso"
    if not path:
        return None
    base = (hub_url or config.resolve_hub_url()).rstrip("/")
    url = path if path.startswith("http") else f"{base}{path}"
    parts = (token or "").split("_")
    if len(parts) >= 3 and parts[0] == "cbmcp" and parts[1] and "authorize=" not in url:
        url += ("&" if "?" in url else "?") + f"authorize=key:{parts[1]}"
    return url


def error_message(
    status: int,
    payload: Any,
    *,
    hub_url: Optional[str] = None,
    token: Optional[str] = None,
) -> str:
    sso = sso_authorize_url(payload, hub_url=hub_url, token=token)
    if sso:
        org = payload.get("org") or "This project's organization"
        return (
            f"{org} requires single sign-on (HTTP 403). Open {sso} in a browser, "
            "sign in through the organization's identity provider and authorize "
            "this token, then run the command again."
        )
    if isinstance(payload, dict):
        text = payload.get("message") or payload.get("detail") or payload.get("error")
        if text:
            return f"{text} (HTTP {status})"
    if status == 401:
        return "not signed in, or the token expired (HTTP 401). Run `cadbuildr auth login`."
    return f"HTTP {status}"


def _payload(resp: Any) -> Any:
    try:
        return resp.json()
    except ValueError:
        text = (getattr(resp, "text", "") or "")[:200]
        if getattr(resp, "status_code", 0) in REDIRECTS:
            text = SIGN_IN_HINT
        return {"error": "bad_response", "message": text}


# ── command registry ────────────────────────────────────────────────────


def fetch_registry(
    hub_url: str, *, session: Any = requests, refresh: bool = False
) -> list[dict[str, Any]]:
    """The Hub command registry, cached for a day; the stale cache if the Hub is down."""
    cache = config.cache_dir() / "commands-v1.json"
    cached: Optional[dict[str, Any]] = None
    try:
        cached = json.loads(cache.read_text())
    except (OSError, ValueError):
        cached = None
    fresh = (
        cached is not None
        and cached.get("hub_url") == hub_url
        and time.time() - float(cached.get("fetched_at", 0)) < REGISTRY_TTL_S
    )
    if fresh and not refresh:
        return list(cached["commands"])  # type: ignore[index]
    try:
        resp = session.get(
            f"{hub_url}/api/v1/commands",
            headers={"user-agent": USER_AGENT},
            timeout=10,
            allow_redirects=False,
        )
        resp.raise_for_status()
        commands = list(resp.json()["commands"])
    except Exception:  # noqa: BLE001 — offline: fall back to whatever we have.
        usable = cached and cached.get("hub_url") == hub_url
        return list(cached["commands"]) if usable else []  # type: ignore[index]
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(
            json.dumps(
                {"hub_url": hub_url, "fetched_at": time.time(), "commands": commands}
            )
        )
    except OSError:
        pass
    return commands


REDIRECTS = (301, 302, 303, 307, 308)

SIGN_IN_HINT = (
    "the Hub sent the CLI to its login page: the token was refused, or this Hub "
    "predates the CLI API. Run `cadbuildr auth login` (or set CADBUILDR_TOKEN) and "
    "check CADBUILDR_HUB_URL."
)


def invoke(
    *,
    hub_url: str,
    token: str,
    name: str,
    body: dict[str, Any],
    session: Any = requests,
    timeout: float = 120,
) -> tuple[int, Any]:
    """Run one registry command. Returns (HTTP status, JSON reply)."""
    resp = session.post(
        f"{hub_url}/api/v1/commands/{name}",
        json=body,
        headers={"Authorization": f"Bearer {token}", "user-agent": USER_AGENT},
        timeout=timeout,
        allow_redirects=False,
    )
    return resp.status_code, _payload(resp)


def call(hub_url: str, token: str, name: str, body: dict[str, Any], **kw: Any) -> Any:
    """``invoke`` that raises HubError on failure and returns the reply."""
    status, payload = invoke(hub_url=hub_url, token=token, name=name, body=body, **kw)
    if (
        status >= 300
    ):  # a redirect is never an answer (it used to read as an empty reply)
        raise HubError(status, payload, hub_url=hub_url, token=token)
    if isinstance(payload, dict) and payload.get("ok") is False:
        code = {"not_found": 404, "sso_required": 403}.get(
            str(payload.get("error")), 400
        )
        raise HubError(code, payload, hub_url=hub_url, token=token)
    return payload


# ── project publish ─────────────────────────────────────────────────────


def git_remote_url(directory: str) -> Optional[str]:
    """``git remote get-url origin`` of ``directory``, or None (no repo / no remote)."""
    try:
        out = subprocess.run(
            ["git", "-C", directory, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    url = out.stdout.strip()
    return url or None


def release_ref(directory: str) -> Optional[str]:
    """The ref a library release builds: the local HEAD commit when
    the remote already has it, else None (nothing pushed to release)."""

    def git(*args: str) -> Optional[str]:
        try:
            out = subprocess.run(
                ["git", "-C", directory, *args],
                capture_output=True,
                text=True,
                check=True,
            )
        except (OSError, subprocess.CalledProcessError):
            return None
        return out.stdout.strip() or None

    sha = git("rev-parse", "HEAD")
    if not sha:
        return None
    # Pushed = some remote-tracking branch contains it.
    return sha if git("branch", "-r", "--contains", sha) else None


def release_library(
    *,
    hub_url: str,
    token: str,
    owner: str,
    name: str,
    ref: str,
    session: Any = requests,
) -> tuple[int, dict[str, Any]]:
    """Queue the Hub index wheel of ``ref`` under the library's own
    ``[project].version`` (``POST /pypi/<owner>/<name>/builds``), so projects
    can depend on it by version range with no git tag."""
    resp = session.post(
        f"{hub_url.rstrip('/')}/pypi/{owner}/{name}/builds",
        json={"ref": ref, "release": True},
        headers={"Authorization": f"Bearer {token}", "user-agent": USER_AGENT},
        timeout=30,
        allow_redirects=False,
    )
    payload = _payload(resp)
    return resp.status_code, (
        payload if isinstance(payload, dict) else {"result": payload}
    )


def https_remote(url: str) -> str:
    """``git@host:owner/repo.git`` → ``https://host/owner/repo.git`` (the form
    the Hub stores); https URLs come back unchanged, minus any credentials."""
    url = url.strip()
    if url.startswith("git@") and ":" in url:
        host, path = url[len("git@") :].split(":", 1)
        return f"https://{host}/{path}"
    if url.startswith("ssh://git@"):
        rest = url[len("ssh://git@") :]
        host, _, path = rest.partition("/")
        return f"https://{host.split(':')[0]}/{path}"
    if url.startswith("https://") and "@" in url.split("/")[2]:
        netloc = url.split("/")[2]
        return url.replace(netloc, netloc.split("@", 1)[1], 1)
    return url


LIBRARY_FIELDS = ("import_root", "keywords", "version_spec")


def _pyproject(directory: str) -> Optional[dict[str, Any]]:
    path = pathlib.Path(directory) / "pyproject.toml"
    if not path.is_file():
        return None
    return tomllib.loads(path.read_text(encoding="utf-8"))


def library_metadata(directory: str) -> Optional[dict[str, Any]]:
    """``[project].name`` + ``[tool.cadbuildr.library]`` of ``directory``'s
    ``pyproject.toml``, as the publish call's ``library`` field. ``example``
    names a file (relative to the folder) whose text becomes
    ``example_snippet``. None without a pyproject."""
    data = _pyproject(directory)
    if data is None:
        return None
    table = data.get("tool", {}).get("cadbuildr", {}).get("library")
    project = data.get("project", {})
    name = project.get("name")
    if not isinstance(table, dict) and not name:
        return None
    table = table if isinstance(table, dict) else {}
    out: dict[str, Any] = {"distribution": name} if name else {}
    # The import root foundation's library discovery registers; the table's
    # own import_root still wins.
    roots = list(
        (project.get("entry-points", {}).get("cadbuildr.libraries") or {}).values()
    )
    if len(roots) == 1:
        out["import_root"] = roots[0]
    out.update({k: table[k] for k in LIBRARY_FIELDS if k in table})
    example = table.get("example")
    if isinstance(example, str) and example:
        example_path = pathlib.Path(directory) / example
        if example_path.is_file():
            out["example_snippet"] = example_path.read_text(encoding="utf-8")
    return out


def has_library_table(directory: str) -> bool:
    data = _pyproject(directory) or {}
    return isinstance(data.get("tool", {}).get("cadbuildr", {}).get("library"), dict)


def publish(
    *,
    hub_url: str,
    token: str,
    repo_url: str,
    visibility: Optional[str],
    kind: Optional[str] = None,
    name: Optional[str] = None,
    description: Optional[str] = None,
    pypi_name: Optional[str] = None,
    library: Optional[dict[str, Any]] = None,
    default_branch: Optional[str] = None,
    org: Optional[str] = None,
    session: Any = requests,
) -> tuple[int, dict[str, Any]]:
    body = {
        "repo_url": repo_url,
        "visibility": visibility,
        "kind": kind,
        "name": name,
        "description": description,
        "pypi_name": pypi_name,
        "library": library,
        "default_branch": default_branch,
        "org": org,
    }
    resp = session.post(
        f"{hub_url.rstrip('/')}/api/v1/projects/publish",
        json={k: v for k, v in body.items() if v is not None},
        headers={"Authorization": f"Bearer {token}", "user-agent": USER_AGENT},
        timeout=30,
        allow_redirects=False,
    )
    payload = _payload(resp)
    return resp.status_code, (
        payload if isinstance(payload, dict) else {"result": payload}
    )


def curate(
    *,
    hub_url: str,
    token: str,
    repo_url: str,
    featured: Optional[bool] = None,
    preview_url: Optional[str] = None,
    suggested_prompt: Optional[str] = None,
    session: Any = requests,
) -> tuple[int, Any]:
    """Hub admins: set ``featured`` / ``preview_url`` / ``suggested_prompt`` on a
    published public project (``POST /api/v1/projects/curate``). An empty
    string clears a text field; None leaves it alone."""
    body = {
        "repo_url": repo_url,
        "featured": featured,
        "preview_url": preview_url,
        "suggested_prompt": suggested_prompt,
    }
    resp = session.post(
        f"{hub_url.rstrip('/')}/api/v1/projects/curate",
        json={k: v for k, v in body.items() if v is not None},
        headers={"Authorization": f"Bearer {token}", "user-agent": USER_AGENT},
        timeout=30,
        allow_redirects=False,
    )
    return resp.status_code, _payload(resp)


def promote_visuals(
    *,
    hub_url: str,
    token: str,
    cursor: Optional[str] = None,
    force: bool = False,
    limit: int = 10,
    session: Any = requests,
) -> tuple[int, Any]:
    """Hub admins: one page of the card-visual backfill
    (``POST /api/v1/projects/visuals``). Answers ``results`` and
    ``next_cursor`` (None when done)."""
    body: dict[str, Any] = {"limit": limit, "force": force}
    if cursor:
        body["cursor"] = cursor
    resp = session.post(
        f"{hub_url.rstrip('/')}/api/v1/projects/visuals",
        json=body,
        headers={"Authorization": f"Bearer {token}", "user-agent": USER_AGENT},
        timeout=300,
        allow_redirects=False,
    )
    return resp.status_code, _payload(resp)
