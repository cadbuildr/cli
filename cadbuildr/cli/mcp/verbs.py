"""`cadbuildr render` and `cadbuildr measure`: one headless tool call from a shell.

    cadbuildr render parts/bracket.py --out bracket.png --view iso
    cadbuildr measure parts/bracket.py --density 2.7

Each verb runs one file through the same handlers `cadbuildr mcp` serves
(`HeadlessTools`, the app's own viewer in headless Chromium), so a script or
an agent gets a picture or the geometry facts without an MCP client and
without the desktop app.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from cadbuildr.cli import __version__
from cadbuildr.cli.mcp.paths import PathPolicy
from cadbuildr.cli.mcp.renderer import Renderer
from cadbuildr.cli.mcp.tools import HeadlessTools, Result

VERBS = {
    "render": "Run a Foundation file headless and save a picture of it (the Prototype viewer).",
    "measure": "Run a Foundation file headless and print its bounding box, volume, area and mass as JSON.",
}


def build_parser(verb: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=f"cadbuildr {verb}", description=VERBS[verb])
    p.add_argument("file", help="The .py file to run (inside --workspace).")
    p.add_argument(
        "--workspace",
        default=os.getcwd(),
        help="The project folder: its .venv runs the file (default: the current directory).",
    )
    p.add_argument(
        "--python",
        help="Interpreter with cadbuildr-foundation, when the folder has no .venv.",
    )
    p.add_argument(
        "--renderer-dir",
        help="A local headless renderer build (see `cadbuildr mcp --help`).",
    )
    if verb == "render":
        p.add_argument(
            "-o", "--out", help="PNG to write (default: out/<file name>-<view>.png)."
        )
        p.add_argument(
            "--view",
            help="Named view, e.g. hero, iso, front, top (as the screenshot tool).",
        )
        p.add_argument(
            "--azimuth",
            type=float,
            help="Degrees around the vertical axis (0 = front).",
        )
        p.add_argument("--elevation", type=float, help="Degrees above the horizon.")
        p.add_argument("--zoom", type=float)
        p.add_argument("--width", type=int)
        p.add_argument("--height", type=int)
        p.add_argument("--background", help="CSS colour, or `transparent`.")
        p.add_argument("--grid", action="store_true", help="Draw the ground grid.")
    else:
        p.add_argument(
            "--density",
            type=float,
            help="g/cm³ to add a mass (2.7 aluminium, 7.85 steel).",
        )
        p.add_argument("--parts", help="Keep parts whose name contains this text.")
        p.add_argument(
            "--between",
            nargs=2,
            metavar=("A", "B"),
            help="Minimum distance between two parts.",
        )
    return p


async def _call(args: argparse.Namespace, verb: str) -> Result:
    renderer = Renderer(args.renderer_dir)
    tools = HeadlessTools(
        PathPolicy.build(args.workspace),
        renderer,
        python=args.python,
        version=__version__,
    )
    folder = str(tools.policy.workspace)
    try:
        if verb == "measure":
            return await tools.call(
                "measure",
                {
                    "folder": folder,
                    "file": args.file,
                    "density": args.density,
                    "parts": args.parts,
                    "between": args.between,
                },
            )
        content, is_error = await tools.call(
            "run_python_file", {"folder": folder, "file_path": args.file}
        )
        if is_error:
            return content, is_error
        options = (
            "view",
            "azimuth",
            "elevation",
            "zoom",
            "width",
            "height",
            "background",
        )
        return await tools.call(
            "screenshot",
            {
                "folder": folder,
                "grid": args.grid or None,
                **{k: getattr(args, k) for k in options},
            },
        )
    finally:
        await renderer.close()


def _default_out(workspace: str, args: argparse.Namespace) -> Path:
    """A name per file and angle, so successive renders don't overwrite each other."""
    angle = args.view or (
        f"az{args.azimuth:g}-el{args.elevation or 0:g}"
        if args.azimuth is not None
        else "default"
    )
    return Path(workspace) / "out" / f"{Path(args.file).stem}-{angle}.png"


def main(verb: str, argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser(verb).parse_args(list(argv or []))
    content, is_error = asyncio.run(_call(args, verb))
    info = next((json.loads(c["text"]) for c in content if c["type"] == "text"), {})
    if is_error:
        print(
            f"cadbuildr {verb}: {info.get('error')}: {info.get('message')}",
            file=sys.stderr,
        )
        return 1
    if verb == "render":
        image = next(c for c in content if c["type"] == "image")
        out = Path(args.out) if args.out else _default_out(args.workspace, args)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(image["data"]))
        info["path"] = str(out.resolve())
    print(json.dumps(info, indent=2))
    return 0 if info.get("ok", True) else 1
