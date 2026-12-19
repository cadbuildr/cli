"""Project resolution and artifact upload / download.

An upload is three steps the MCP exposes separately (bytes never ride a
tool call): ``create_artifact_upload`` mints a direct-to-storage session,
the CLI PUTs the file there, and ``finalize_artifact_upload`` checks size +
md5 and creates the artifact row. ``cadbuildr artifact upload`` does all
three. A download lists the project's artifacts (signed URLs), picks one
and streams it to disk, checking its sha256.
"""

from __future__ import annotations

import base64
import hashlib
import mimetypes
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import requests

from cadbuildr.cli import hub

CHUNK = 1 << 20

# The one artifact kind enum (the Hub semantics canon).
KINDS = (
    "step",
    "stl",
    "dxf",
    "gltf",
    "screenshot",
    "pdf",
    "video",
    "bom",
    "mesh_report",
    "report",
    "transcript",
    "log",
    "generated_file",
)
_KIND_BY_SUFFIX = {
    ".step": "step",
    ".stp": "step",
    ".stl": "stl",
    ".dxf": "dxf",
    ".gltf": "gltf",
    ".glb": "gltf",
    ".png": "screenshot",
    ".jpg": "screenshot",
    ".jpeg": "screenshot",
    ".webp": "screenshot",
    ".pdf": "pdf",
    ".mp4": "video",
    ".webm": "video",
    ".mov": "video",
    ".gif": "video",
    ".log": "log",
}
_CONTENT_TYPES = {
    ".step": "model/step",
    ".stp": "model/step",
    ".stl": "model/stl",
    ".gltf": "model/gltf+json",
    ".glb": "model/gltf-binary",
    ".dxf": "image/vnd.dxf",
    ".html": "text/html",
    ".htm": "text/html",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".svg": "image/svg+xml",
    ".json": "application/json",
}
_ID = re.compile(r"^c[a-z0-9]{24}$")  # a cuid


class CliError(RuntimeError):
    """A user-facing failure (exit status 1)."""


def guess_kind(path: Path) -> str:
    return _KIND_BY_SUFFIX.get(path.suffix.lower(), "generated_file")


def guess_content_type(path: Path) -> str:
    suffix = path.suffix.lower()
    return (
        _CONTENT_TYPES.get(suffix)
        or mimetypes.guess_type(path.name)[0]
        or "application/octet-stream"
    )


@dataclass(frozen=True)
class FileDigest:
    sha256: str
    md5_b64: str
    size_bytes: int


def digest(path: Path) -> FileDigest:
    sha, md5, size = (
        hashlib.sha256(),
        hashlib.md5(),
        0,
    )  # noqa: S324 — GCS integrity check, not security
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            sha.update(chunk)
            md5.update(chunk)
            size += len(chunk)
    return FileDigest(sha.hexdigest(), base64.b64encode(md5.digest()).decode(), size)


# ── project resolution ──────────────────────────────────────────────────

Caller = Callable[[str, dict[str, Any]], Any]


def resolve_project(
    call: Caller, project: Optional[str], directory: str = "."
) -> dict[str, Any]:
    """The project a command targets, as ``{"id", "name", "url", ...}``.

    ``-R/--project`` takes a project id, ``OWNER/NAME`` (the code repo's
    owner and name, as on the Hub page), a repo URL or a project name; without
    it, the git remote of ``directory`` (like gh)."""
    if project and not _looks_like_url(project) and _ID.match(project):
        return {"id": project}
    if project and _looks_like_url(project):
        return _resolve_url(call, project)
    if project:
        projects = (call("list_projects", {"limit": 200}) or {}).get("projects") or []
        if "/" in project:
            want = project.strip("/").lower()
            matches = [
                p for p in projects if owner_and_name(p.get("url")).lower() == want
            ]
        else:
            matches = [
                p for p in projects if str(p.get("name", "")).lower() == project.lower()
            ]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise CliError(
                f"no project {project!r} you can open (see `cadbuildr project list`)"
            )
        ids = ", ".join(str(p.get("id")) for p in matches)
        raise CliError(
            f"{len(matches)} projects match {project!r}; pass OWNER/NAME or the id ({ids})"
        )
    remote = hub.git_remote_url(directory)
    if not remote:
        raise CliError(
            f"{os.path.abspath(directory)} has no git remote 'origin'. "
            "Pass -R <OWNER/NAME | id | name | repo URL>."
        )
    return _resolve_url(call, remote)


def owner_and_name(url: Any) -> str:
    """``https://github.com/ada/gear.git`` → ``ada/gear`` ("" if not a repo URL)."""
    if not isinstance(url, str) or not url:
        return ""
    path = hub.https_remote(url).split("://", 1)[-1].split("/", 1)[-1].rstrip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    parts = [p for p in path.split("/") if p]
    return "/".join(parts[-2:]) if len(parts) >= 2 else ""


def hub_page_url(hub_url: str, project: dict[str, Any]) -> str:
    """The project's Hub page: ``/projects/<owner>/<repo>`` of its code URL."""
    slug = owner_and_name(project.get("url"))
    if not slug:
        raise CliError(
            f"project {project.get('id')} has no code URL to build its Hub page from"
        )
    return f"{hub_url.rstrip('/')}/projects/{slug}"


def _looks_like_url(value: str) -> bool:
    return value.startswith(("https://", "http://", "git@", "ssh://"))


def _resolve_url(call: Caller, url: str) -> dict[str, Any]:
    try:
        reply = call("resolve_project", {"repo_url": hub.https_remote(url)})
    except hub.HubError as exc:
        if exc.status == 404:
            raise CliError(
                f"{url} is not a Hub project you can open. "
                "Publish it first: `cadbuildr project publish --visibility private`."
            ) from exc
        raise
    return dict((reply or {}).get("project") or {})


# ── upload ──────────────────────────────────────────────────────────────


def parse_links(values: list[str]) -> list[dict[str, str]]:
    """``--link verifies=REQ-012`` → ``{"rel": "verifies", "to": "REQ-012"}``."""
    links = []
    for value in values:
        rel, sep, to = value.partition("=")
        if not sep or not rel.strip() or not to.strip():
            raise CliError(f"--link {value!r}: expected REL=ID, e.g. verifies=REQ-012")
        links.append({"rel": rel.strip(), "to": to.strip()})
    return links


def upload(
    call: Caller,
    repository_id: str,
    path: Path,
    *,
    kind: Optional[str] = None,
    content_type: Optional[str] = None,
    commit_sha: Optional[str] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
    links: Optional[list[str]] = None,
    category: Optional[str] = None,
    filename: Optional[str] = None,
    session: Any = requests,
) -> dict[str, Any]:
    if not path.is_file():
        raise CliError(f"{path}: no such file")
    d = digest(path)
    claim = {
        "repository_id": repository_id,
        "filename": filename or path.name,
        "kind": kind or guess_kind(path),
        "sha256": d.sha256,
        "size_bytes": d.size_bytes,
        "md5_b64": d.md5_b64,
        "content_type": content_type or guess_content_type(path),
    }
    minted = call("create_artifact_upload", claim) or {}
    status = minted.get("status")
    uploaded = False
    if status == "upload":
        headers = {
            str(k): str(v) for k, v in (minted.get("upload_headers") or {}).items()
        }
        headers.setdefault("content-type", claim["content_type"])
        with path.open("rb") as fh:
            resp = session.put(
                minted["upload_url"], data=fh, headers=headers, timeout=600
            )
        # 412: the object is already stored (another upload won the race).
        if resp.status_code >= 400 and resp.status_code != 412:
            raise CliError(
                f"storage refused the upload (HTTP {resp.status_code}): {resp.text[:200]}"
            )
        uploaded = resp.status_code < 400
    elif status != "exists":
        raise CliError(f"unexpected reply from create_artifact_upload: {minted}")
    extra = {
        "commit_sha": commit_sha,
        "title": title,
        "description": description,
        "links": parse_links(links or []),
        "category": category,
    }
    final = (
        call(
            "finalize_artifact_upload",
            {**claim, **{k: v for k, v in extra.items() if v}},
        )
        or {}
    )
    result = dict(final) if isinstance(final, dict) else {"result": final}
    result.setdefault("sha256", d.sha256)
    result.setdefault("size_bytes", d.size_bytes)
    result["uploaded_bytes"] = d.size_bytes if uploaded else 0
    return result


# ── download ────────────────────────────────────────────────────────────


def artifact_filename(artifact: dict[str, Any]) -> str:
    for key in ("filename", "s3_key", "title"):
        value = artifact.get(key)
        if isinstance(value, str) and value:
            return value.rsplit("/", 1)[-1]
    return str(artifact.get("sha256") or "artifact")


def pick(artifacts: list[dict[str, Any]], selector: str) -> dict[str, Any]:
    """The artifact a selector names: a filename, a title, or a sha256 prefix
    (>= 7 hex chars). The newest wins when a filename repeats."""
    sel = selector.strip()
    by_sha = (
        [a for a in artifacts if str(a.get("sha256") or "").startswith(sel.lower())]
        if re.fullmatch(r"[0-9a-fA-F]{7,64}", sel)
        else []
    )
    if by_sha:
        if len({a.get("sha256") for a in by_sha}) > 1:
            raise CliError(f"{sel} matches several artifacts; give more of the sha256")
        return by_sha[0]
    by_name = [a for a in artifacts if sel in (artifact_filename(a), a.get("title"))]
    if by_name:
        return by_name[0]
    names = ", ".join(sorted({artifact_filename(a) for a in artifacts})[:20]) or "none"
    raise CliError(f"no artifact {sel!r} in this project (have: {names})")


def download(
    artifact: dict[str, Any],
    dest: Path,
    *,
    session: Any = requests,
) -> Path:
    url = artifact.get("download_url") or artifact.get("url")
    if not url:
        raise CliError(f"{artifact_filename(artifact)} has no download URL")
    if dest.is_dir():
        dest = dest / artifact_filename(artifact)
    sha = hashlib.sha256()
    tmp = dest.with_name(dest.name + ".part")
    with session.get(url, stream=True, timeout=600) as resp:
        if resp.status_code >= 400:
            raise CliError(f"download failed (HTTP {resp.status_code})")
        with tmp.open("wb") as fh:
            for chunk in resp.iter_content(CHUNK):
                sha.update(chunk)
                fh.write(chunk)
    expected = artifact.get("sha256")
    if expected and sha.hexdigest() != expected:
        tmp.unlink(missing_ok=True)
        raise CliError(f"{dest.name}: sha256 mismatch (got {sha.hexdigest()[:12]}…)")
    tmp.replace(dest)
    return dest
