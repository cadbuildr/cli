"""``cadbuildr libs pin``: write the git pins a project needs for unreleased libraries.

A project can use a library before it is on PyPI with a direct reference
to a git tag::

    cadbuildr-vendor-blum @ git+https://git.example.org/acme/vendor-blum@v0.1.0

The library itself depends on other libraries by version range
(``cadbuildr-woodworking>=0.5``). pip, the cloud runner and the browser
ignore a dependency's own ``[tool.uv.sources]`` (and an exported library
carries none), so when that range has no PyPI release yet the project must
pin those libraries too. This command walks the project's git pins,
reads each library's ``pyproject.toml`` at its pinned ref, and for every
``cadbuildr-*`` requirement that no PyPI release satisfies finds a git source:

1. a sibling subdirectory at the same commit, when the parent is a
   subdirectory pin (``…/mono@<sha>#subdirectory=libs/cadbuildr/motion``
   → ``…/cadbuildr/stdlib`` at the same sha);
2. a sibling repo on the same host and owner, named after the library
   (``woodworking`` or ``cadbuildr-woodworking``), at its newest version tag
   that satisfies the range.

Git runs with your own credentials (``gh auth setup-git``, a credential
manager, ``~/.netrc``). Nothing is written with ``--dry-run``.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Optional

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]

import requests
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

_VERSION_TAG = re.compile(
    r"^[vV]?\d+(\.\d+)*([._-]?(a|b|rc|alpha|beta|post|dev)\.?\d*)*$"
)
_SHA = re.compile(r"^[0-9a-f]{7,40}$", re.I)
_GIT_URL = re.compile(
    r"^git\+(?P<repo>https://[^@#\s]+?)(?:@(?P<ref>[^#@\s]+))?(?:#(?P<frag>\S*))?$"
)
LIBRARY_PREFIX = "cadbuildr-"
NOT_A_LIBRARY = {"cadbuildr-foundation"}


@dataclass(frozen=True)
class GitPin:
    name: str
    repo: str  # https URL without the git+ prefix and without a ref
    ref: str
    subdirectory: Optional[str] = None

    def requirement(self) -> str:
        frag = f"#subdirectory={self.subdirectory}" if self.subdirectory else ""
        return f"{self.name} @ git+{self.repo}@{self.ref}{frag}"


class PinError(RuntimeError):
    pass


def parse_pin(requirement: str) -> Optional[GitPin]:
    """A ``name @ git+https://…@ref`` requirement, or None for anything else."""
    try:
        req = Requirement(requirement)
    except InvalidRequirement:
        return None
    if not req.url or not req.url.startswith("git+"):
        return None
    m = _GIT_URL.match(req.url)
    if not m:
        return None
    ref = m.group("ref")
    if not ref or not (_SHA.match(ref) or _VERSION_TAG.match(ref)):
        raise PinError(
            f"{req.name}: pin a version tag or a commit sha, not {ref or 'no ref'!r}"
        )
    sub = None
    for part in (m.group("frag") or "").split("&"):
        key, _, value = part.partition("=")
        if key == "subdirectory" and value:
            sub = value
    return GitPin(req.name, m.group("repo"), ref, sub)


def _git(args: list[str], cwd: Optional[str] = None) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if out.returncode != 0:
        raise PinError(f"git {' '.join(args[:2])} failed: {out.stderr.strip()[-300:]}")
    return out.stdout


class GitReader:
    """Reads files at a ref with one blobless, depth-1 fetch per (repo, ref).

    A monorepo pin reads several sibling ``pyproject.toml`` files at the same
    commit; they share one fetch. ``close()`` removes the temp clones.
    """

    def __init__(self) -> None:
        self._dirs: dict[tuple[str, str], tempfile.TemporaryDirectory] = {}

    def _checkout(self, repo: str, ref: str) -> str:
        key = (repo, ref)
        if key not in self._dirs:
            if _SHA.match(ref) and len(ref) != 40:
                raise PinError(f"{repo}@{ref}: use the full 40-character commit sha")
            tmp = tempfile.TemporaryDirectory(prefix="cadbuildr-pin-")
            _git(["init", "-q", tmp.name])
            target = ref if _SHA.match(ref) else f"refs/tags/{ref}"
            _git(
                ["fetch", "-q", "--depth=1", "--filter=blob:none", repo, target],
                cwd=tmp.name,
            )
            self._dirs[key] = tmp
        return self._dirs[key].name

    def read_pyproject(
        self, repo: str, ref: str, subdirectory: Optional[str]
    ) -> Optional[dict]:
        """``pyproject.toml`` of ``repo`` at ``ref`` (tag or full sha), or None if absent."""
        path = (
            f"{subdirectory.strip('/')}/pyproject.toml"
            if subdirectory
            else "pyproject.toml"
        )
        try:
            text = _git(["show", f"FETCH_HEAD:{path}"], cwd=self._checkout(repo, ref))
        except PinError as exc:
            if "fetch" in str(exc):
                raise
            return None
        return tomllib.loads(text)

    def close(self) -> None:
        for tmp in self._dirs.values():
            tmp.cleanup()
        self._dirs.clear()


def git_tags(repo: str) -> list[str]:
    try:
        out = _git(["ls-remote", "--tags", "--refs", repo])
    except PinError:
        return []
    return [
        line.split("refs/tags/", 1)[1]
        for line in out.splitlines()
        if "refs/tags/" in line
    ]


def pypi_satisfies(
    req: Requirement, session: Optional[requests.Session] = None
) -> bool:
    """True when a PyPI release of ``req.name`` matches ``req.specifier``."""
    resp = (session or requests).get(
        f"https://pypi.org/pypi/{req.name}/json", timeout=20
    )
    if resp.status_code != 200:
        return False
    for version in resp.json().get("releases", {}):
        try:
            if req.specifier.contains(Version(version), prereleases=False):
                return True
        except InvalidVersion:
            continue
    return False


@dataclass
class Sources:
    """The outside world, injectable for tests."""

    read_pyproject: Callable[[str, str, Optional[str]], Optional[dict]]
    tags: Callable[[str], list[str]] = git_tags
    on_pypi: Callable[[Requirement], bool] = pypi_satisfies


def _requirements(pyproject: dict) -> list[str]:
    return list((pyproject.get("project") or {}).get("dependencies") or [])


def _short(name: str) -> str:
    n = canonicalize_name(name)
    return n[len(LIBRARY_PREFIX) :] if n.startswith(LIBRARY_PREFIX) else n


def _find_source(req: Requirement, parent: GitPin, src: Sources) -> Optional[GitPin]:
    short = _short(req.name)
    if parent.subdirectory:
        sibling = f"{parent.subdirectory.rstrip('/').rsplit('/', 1)[0]}/{short}"
        meta = src.read_pyproject(parent.repo, parent.ref, sibling)
        project = (meta or {}).get("project") or {}
        if project and canonicalize_name(project.get("name", "")) == canonicalize_name(
            req.name
        ):
            if not req.specifier or req.specifier.contains(
                Version(project.get("version", "0")), prereleases=True
            ):
                return GitPin(req.name, parent.repo, parent.ref, sibling)
    base = parent.repo.rstrip("/")
    base = base[: -len(".git")] if base.endswith(".git") else base
    owner_url = base.rsplit("/", 1)[0]
    for repo_name in dict.fromkeys([short, canonicalize_name(req.name)]):
        repo = f"{owner_url}/{repo_name}"
        best: Optional[tuple[Version, str]] = None
        for tag in src.tags(repo):
            if not _VERSION_TAG.match(tag):
                continue
            try:
                version = Version(tag.lstrip("vV"))
            except InvalidVersion:
                continue
            if req.specifier and not req.specifier.contains(version, prereleases=True):
                continue
            if best is None or version > best[0]:
                best = (version, tag)
        if best:
            return GitPin(req.name, repo, best[1])
    return None


@dataclass
class PinPlan:
    add: list[GitPin]
    on_pypi: list[str]
    unresolved: list[str]


def plan_pins(pyproject: dict, src: Sources) -> PinPlan:
    """The git pins missing from ``pyproject`` (see the module docstring)."""
    pinned: dict[str, GitPin] = {}
    plain: set[str] = set()
    for raw in _requirements(pyproject):
        pin = parse_pin(raw)
        if pin:
            pinned[canonicalize_name(pin.name)] = pin
        else:
            try:
                plain.add(canonicalize_name(Requirement(raw).name))
            except InvalidRequirement:
                pass
    add: list[GitPin] = []
    on_pypi: list[str] = []
    unresolved: list[str] = []
    queue = list(pinned.values())
    seen = set(pinned)
    while queue:
        parent = queue.pop(0)
        meta = src.read_pyproject(parent.repo, parent.ref, parent.subdirectory)
        if meta is None:
            unresolved.append(
                f"{parent.name}: no pyproject.toml at {parent.repo}@{parent.ref}"
            )
            continue
        for raw in _requirements(meta):
            try:
                req = Requirement(raw)
            except InvalidRequirement:
                continue
            name = canonicalize_name(req.name)
            if (
                name in seen
                or name in NOT_A_LIBRARY
                or not name.startswith(LIBRARY_PREFIX)
            ):
                continue
            if req.marker is not None and not req.marker.evaluate({"extra": ""}):
                continue
            seen.add(name)
            if src.on_pypi(req):
                on_pypi.append(str(req))
                continue
            pin = _find_source(req, parent, src)
            if pin is None:
                note = "no PyPI release and no git source found"
                if parent.subdirectory:
                    sibling = f"{parent.subdirectory.rstrip('/').rsplit('/', 1)[0]}/{_short(req.name)}"
                    found = (
                        src.read_pyproject(parent.repo, parent.ref, sibling) or {}
                    ).get("project") or {}
                    if found.get("version"):
                        note = (
                            f"{sibling} at the same commit is {found['version']}, outside the range: "
                            f"fix {parent.name}'s requirement in the source repo"
                        )
                unresolved.append(f"{req} (needed by {parent.name}): {note}")
                continue
            add.append(pin)
            queue.append(pin)
    return PinPlan(add, on_pypi, unresolved)


def apply_pins(
    text: str, pins: Iterable[GitPin], plain_names: Iterable[str] = ()
) -> str:
    """Insert ``pins`` into ``[project].dependencies``; drop plain entries they replace."""
    pins = list(pins)
    if not pins:
        return text
    m = re.search(r"(?ms)^\[project\]\s*$.*?^dependencies\s*=\s*\[\n?", text)
    if not m:
        raise PinError(
            "pyproject.toml has no multi-line [project].dependencies = [ … ] to edit"
        )
    replaced = {canonicalize_name(p.name) for p in pins} & {
        canonicalize_name(n) for n in plain_names
    }
    body_start = m.end()
    close = re.search(r"(?m)^\]", text[body_start:])
    if not close:
        raise PinError(
            "could not find the closing ] of [project].dependencies (put it on its own line)"
        )
    body_end = body_start + close.start()
    lines = text[body_start:body_end].splitlines(keepends=True)
    kept = []
    for line in lines:
        entry = line.strip().rstrip(",").strip("\"'")
        try:
            name = (
                canonicalize_name(Requirement(entry).name)
                if entry and not entry.startswith("#")
                else None
            )
        except InvalidRequirement:
            name = None
        if name in replaced:
            continue
        kept.append(line)
    added = "".join(
        f'    "{p.requirement()}",  # added by cadbuildr libs pin\n' for p in pins
    )
    return text[:body_start] + "".join(kept) + added + text[body_end:]


def run(directory: str, dry_run: bool = False, src: Optional[Sources] = None) -> int:
    path = Path(directory) / "pyproject.toml"
    text = path.read_text()
    pyproject = tomllib.loads(text)
    reader = None
    if src is None:
        reader = GitReader()
        src = Sources(read_pyproject=reader.read_pyproject)
    try:
        plan = plan_pins(pyproject, src)
    finally:
        if reader:
            reader.close()
    for req in plan.on_pypi:
        print(f"on PyPI, no pin needed: {req}")
    for pin in plan.add:
        print(f"pin: {pin.requirement()}")
    for line in plan.unresolved:
        print(f"UNRESOLVED: {line}")
    if plan.add and not dry_run:
        plain = [
            Requirement(r).name for r in _requirements(pyproject) if not parse_pin(r)
        ]
        path.write_text(apply_pins(text, plan.add, plain))
        print(f"wrote {len(plan.add)} pin(s) to {path}")
    elif not plan.add:
        print("nothing to pin")
    return 1 if plan.unresolved else 0
