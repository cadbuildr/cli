"""File access for the headless host: the workspace plus `--allow-path` folders.

The desktop app only touches folders its user opens. Headless, an agent can
name any path, so every folder and file argument is resolved (symlinks too)
and must sit inside an allowed root.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable


class PathNotAllowed(ValueError):
    pass


@dataclass
class PathPolicy:
    workspace: Path
    allowed: list[Path] = field(default_factory=list)

    @classmethod
    def build(
        cls,
        workspace: str | os.PathLike[str],
        allow: Iterable[str | os.PathLike[str]] = (),
    ) -> "PathPolicy":
        ws = Path(workspace).expanduser().resolve()
        return cls(ws, [ws, *(Path(p).expanduser().resolve() for p in allow)])

    def roots(self) -> list[str]:
        return [str(p) for p in self.allowed]

    def folder(self, path: str) -> Path:
        """An existing directory inside an allowed root."""
        resolved = self._check(Path(path).expanduser())
        if not resolved.is_dir():
            raise FileNotFoundError(f"not an existing directory: {path}")
        return resolved

    def inside(self, folder: Path, relative: str) -> tuple[Path, str]:
        """`relative` resolved under `folder`, which it may not leave.

        As the app's `resolve_in_workspace`: an absolute path must be inside
        `folder`; a relative one may not climb out with `..`.
        """
        trimmed = relative.strip()
        if not trimmed:
            raise PathNotAllowed("path must be non-empty")
        given = Path(trimmed)
        if not given.is_absolute() and ".." in given.parts:
            raise PathNotAllowed(f"{relative} climbs out of the folder with `..`")
        candidate = (
            given if given.is_absolute() else folder / trimmed.removeprefix("./")
        )
        resolved = self._check(candidate)
        try:
            shown = resolved.relative_to(folder).as_posix()
        except ValueError as exc:
            raise PathNotAllowed(f"{relative} is outside the folder {folder}") from exc
        return resolved, shown

    def _check(self, path: Path) -> Path:
        if not path.is_absolute():
            raise PathNotAllowed(f"expected an absolute path, got {path}")
        resolved = path.resolve()
        for root in self.allowed:
            if resolved == root or root in resolved.parents:
                return resolved
        raise PathNotAllowed(
            f"{path} is outside the allowed folders ({', '.join(self.roots())}). "
            "Start `cadbuildr mcp` in that folder or add `--allow-path DIR`."
        )
