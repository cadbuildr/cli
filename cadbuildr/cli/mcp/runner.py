"""Run a workspace file the way the desktop app's Play button does.

Same adapter script (`data/run-foundation-file.py`, a byte-for-byte copy of
the one the app ships), same environment for source capture. The interpreter
is the project's own (`<folder>/.cadbuildr_code/.venv`, then `<folder>/.venv`),
else `CADBUILDR_FOUNDATION_PYTHON`, else `--python`, else python3. The script prints one JSON line: the captured DAG.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from importlib import resources
from pathlib import Path
from typing import Any, Optional

RUN_TIMEOUT_S = 300.0


def run_script_path() -> Path:
    return Path(
        str(
            resources.files("cadbuildr.cli.mcp").joinpath("data/run-foundation-file.py")
        )
    )


def resolve_python(folder: Path, fallback: Optional[str] = None) -> str:
    for candidate in (
        folder / ".cadbuildr_code" / ".venv" / "bin" / "python",
        folder / ".cadbuildr_code" / ".venv" / "Scripts" / "python.exe",
        folder / ".venv" / "bin" / "python",
        folder / ".venv" / "Scripts" / "python.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    env = os.environ.get("CADBUILDR_FOUNDATION_PYTHON", "").strip()
    if env:
        return env
    if fallback:
        return fallback
    return shutil.which("python3") or sys.executable


async def run_file(folder: Path, file: Path, python: str) -> dict[str, Any]:
    """{ok, dag?, parameter_ui?, error?, diagnosis?, python} — never raises for a failed run."""
    env = {
        **os.environ,
        "CADBUILDR_WITH_SOURCE": "1",
        "CADBUILDR_SOURCE_ROOT": str(folder),
        # Library sources as in the desktop app: editable path libraries.
        "CADBUILDR_RUNTIME": "desktop",
    }
    try:
        proc = await asyncio.create_subprocess_exec(
            python,
            str(run_script_path()),
            str(file),
            cwd=str(folder),
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return {
            "ok": False,
            "error": f"failed to spawn `{python}`: {exc}",
            "python": python,
        }
    try:
        out, err = await asyncio.wait_for(proc.communicate(), RUN_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        return {
            "ok": False,
            "error": f"the run took longer than {RUN_TIMEOUT_S:.0f}s",
            "python": python,
        }
    stdout = out.decode("utf-8", "replace")
    stderr = err.decode("utf-8", "replace")
    last = next((line for line in reversed(stdout.splitlines()) if line.strip()), "")
    if not last:
        return {
            "ok": False,
            "error": f"run-foundation-file.py produced no JSON (exit {proc.returncode})",
            "diagnosis": stderr[-4000:],
            "python": python,
        }
    try:
        value = json.loads(last)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "error": f"run-foundation-file.py output not JSON: {exc}",
            "diagnosis": f"last line: {last[:400]}\nstderr:\n{stderr[-4000:]}",
            "python": python,
        }
    value["python"] = python
    return value
