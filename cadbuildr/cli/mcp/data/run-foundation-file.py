#!/usr/bin/env python3
"""Run a user's cadbuildr.foundation Python file and emit its DAG as JSON.

The CADbuildr app's Play button and `cadbuildr mcp` run a file through
this script, with the project's own interpreter. It swaps
`cadbuildr.foundation.show` for a capturing function, runs the file, then
prints what was shown as a single JSON line on stdout.

Usage:
    run-foundation-file.py <python_file>

Stdout (success):
    {"ok": true, "dag": {...}, "parameter_ui": null, "run_id": "<uuid>"}

Stdout (failure — JSON line on stdout, exit 0 so the caller gets the
diagnostic instead of a generic non-zero):
    {"ok": false, "error": "<short reason>", "diagnosis": "<traceback>"}
"""

from __future__ import annotations

import argparse
import json
import re
import runpy
import sys
import traceback
import uuid
from pathlib import Path


def _short_traceback(exc: BaseException, limit: int = 8) -> str:
    return "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__, limit=limit)
    )


def _emit(payload: dict) -> None:
    """Single JSON line on stdout — the caller reads the last non-empty line."""
    print(json.dumps(payload))


def _declared_dependencies(workspace_root: Path) -> list[str] | None:
    """Normalized names in ``[project] dependencies`` of the workspace's
    ``pyproject.toml``; ``None`` when there is none (or it can't be read)."""
    path = workspace_root / "pyproject.toml"
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        import tomllib  # type: ignore[import-not-found]

        requirements = (tomllib.loads(text).get("project") or {}).get(
            "dependencies"
        ) or []
    except ImportError:  # Python < 3.11: the `dependencies = [...]` array of [project]
        project = re.search(r"^\[project\]\s*$(.*?)(?=^\[|\Z)", text, re.M | re.S)
        array = project and re.search(
            r"^dependencies\s*=\s*\[(.*?)\]", project.group(1), re.M | re.S
        )
        requirements = (
            re.findall(r"[\"']([^\"']+)[\"']", array.group(1)) if array else []
        )
    except Exception:  # noqa: BLE001
        return None
    names = []
    for requirement in requirements:
        name = re.split(r"[\s<>=!~;\[@(]", str(requirement).strip(), maxsplit=1)[0]
        names.append(_normalize(name))
    return names


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _installed_version(distribution: str) -> str | None:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:  # pragma: no cover
        return None
    try:
        return version(distribution)
    except PackageNotFoundError:
        return None


def missing_library_error(exc: BaseException, workspace_root: Path) -> dict | None:
    """An actionable payload when ``exc`` is a missing ``cadbuildr.<lib>`` module.

    CADbuildr libraries are ordinary dependencies of the project: Play installs
    what ``pyproject.toml`` declares (``uv sync``), nothing else. So a missing
    ``cadbuildr.electronics`` means one of: the project doesn't declare
    ``cadbuildr-electronics``; it does, but the install didn't provide it; or
    the installed version predates the module. ``None`` for anything else.
    """
    if not isinstance(exc, ModuleNotFoundError):
        return None
    name = exc.name or ""
    parts = name.split(".")
    if parts[0] != "cadbuildr":
        return None
    # Bare `cadbuildr` missing: not even foundation is installed.
    lib = parts[1] if len(parts) > 1 else "foundation"
    module = f"cadbuildr.{lib}"
    distribution = _normalize(f"cadbuildr-{lib}")
    declared = _declared_dependencies(workspace_root)
    installed = _installed_version(distribution)
    if installed is not None:
        error = (
            f"`{name}` isn't in the installed {distribution} {installed}: that version predates it. "
            f"Pin a newer {distribution} in pyproject.toml and press Play again."
        )
    elif declared is None:
        error = (
            f"`{module}` isn't installed: this folder has no pyproject.toml declaring {distribution}. "
            f"Add a pyproject.toml that lists {distribution} in [project] dependencies; "
            "Play installs what it declares."
        )
    elif distribution not in declared:
        error = (
            f"`{module}` isn't installed: {distribution} isn't declared in pyproject.toml. "
            f"Add it to [project] dependencies (a version, or a git pin for a library not on PyPI yet) "
            "and press Play again: Play installs what pyproject.toml declares."
        )
    else:
        error = (
            f"`{module}` isn't installed, although pyproject.toml declares {distribution}. "
            f"Installing it failed or its pin doesn't provide `{module}`: check the {distribution} "
            "entry in pyproject.toml (and [tool.uv.sources]), then press Play again."
        )
    return {
        "ok": False,
        "error": error,
        "diagnosis": _short_traceback(exc),
        "missing_library": {
            "module": name,
            "distribution": distribution,
            "installed": installed,
        },
    }


def _activate_library_sources(workspace_root: Path) -> dict | None:
    """Prepare the workspace's library dependencies before the user's file runs.

    Libraries are ordinary Python dependencies (``[project] dependencies`` +
    ``[tool.uv.sources]``, installed by ``uv sync``; local folders are
    editable installs). ``sources.activate`` records which of them are live
    (editable folders, branch git sources) and ``sources.purge`` drops their
    modules so the run imports the current code (hot reload).

    Returns an error payload when activation fails (an unreadable
    pyproject.toml / uv.lock), ``None`` otherwise — including when the
    installed foundation predates ``cadbuildr.foundation.library``.
    """
    try:
        from cadbuildr.foundation.library import sources  # type: ignore
    except ImportError:
        return None
    try:
        report = sources.activate(workspace_root)
        for warning in (report or {}).get("warnings") or []:
            print(f"[libraries] {warning}", file=sys.stderr)
        sources.purge()
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"Could not load the project's libraries: {type(exc).__name__}: {exc}",
            "diagnosis": _short_traceback(exc),
        }
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("py_file", type=Path)
    args = parser.parse_args()

    if not args.py_file.exists():
        _emit({"ok": False, "error": f"File does not exist: {args.py_file}"})
        return 0

    # The script's own directory is on sys.path (so it can import sibling
    # modules) AND the workspace root (cwd: the caller runs this script from
    # the workspace folder) so a typical repo layout like
    #     repo/                     # ← the workspace root
    #       my_package/             # → ``import my_package``
    #       examples/today.py       # → press Play here
    # works without any sys.path boilerplate in the script.
    sys.path.insert(0, str(args.py_file.parent))
    workspace_root = Path.cwd().resolve()
    if str(workspace_root) not in sys.path:
        sys.path.insert(0, str(workspace_root))

    # Library dependencies (pyproject.toml + uv.lock, installed by uv):
    # drop stale modules of editable / branch libraries (hot reload).
    # Foundation releases without `cadbuildr.foundation.library` skip this.
    library_error = _activate_library_sources(workspace_root)
    if library_error is not None:
        _emit(library_error)
        return 0

    try:
        import cadbuildr.foundation  # type: ignore
        from cadbuildr.foundation.dag_utils import show_dag  # type: ignore
    except ImportError as exc:
        missing = missing_library_error(exc, workspace_root)
        if missing is not None and _declared_dependencies(workspace_root) is not None:
            _emit(missing)
            return 0
        _emit(
            {
                "ok": False,
                "error": (
                    f"Python isn't set up for this folder yet ({exc}). "
                    "Ask the agent to set up Python for this folder."
                ),
                "diagnosis": _short_traceback(exc),
            }
        )
        return 0

    captured: dict = {"dag": None}
    original_show = getattr(cadbuildr.foundation, "show", None)

    def _capturing_show(x):  # type: ignore[no-untyped-def]
        captured["dag"] = show_dag(x)

    cadbuildr.foundation.show = _capturing_show

    try:
        runpy.run_path(str(args.py_file), run_name="__main__")
    except SystemExit as exc:
        # `python file.py` style scripts may call sys.exit(0) at the end.
        # Treat exit code 0 as success and let the captured DAG flow.
        if exc.code not in (None, 0):
            _emit(
                {
                    "ok": False,
                    "error": f"Script exited with code {exc.code}",
                    "diagnosis": _short_traceback(exc),
                }
            )
            return 0
    except Exception as exc:  # noqa: BLE001
        missing = missing_library_error(exc, workspace_root)
        if missing is not None:
            _emit(missing)
            return 0
        _emit(
            {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "diagnosis": _short_traceback(exc),
            }
        )
        return 0
    finally:
        if original_show is not None:
            cadbuildr.foundation.show = original_show

    if captured["dag"] is None:
        _emit(
            {
                "ok": False,
                "error": (
                    "Nothing to show — did you call show() on a Part instance? "
                    "The file ran, but `cadbuildr.foundation.show(part)` was "
                    "never called, so there is no model to display."
                ),
            }
        )
        return 0

    _emit(
        {
            "ok": True,
            "dag": captured["dag"],
            "parameter_ui": None,
            "run_id": str(uuid.uuid4()),
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
