"""`cadbuildr mcp`: the local Prototype MCP over stdio, with or without the app.

    claude mcp add cadbuildr -- cadbuildr mcp                 # headless
    claude mcp add cadbuildr -- cadbuildr mcp --connect       # the running app

Headless serves the app's tool contract (`contract.py`) and runs the tools
itself: Python natively, viewer work in a headless renderer page.
`--connect [HOST:PORT]` instead forwards every call to the open CADbuildr
Prototype app (its streamable-HTTP MCP, port from the app's discovery file),
so stdio-only clients reach the windowed app too.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

from cadbuildr.cli import __version__

SERVER_NAME = "cadbuildr-prototype"
DEFAULT_PORT = 48317
BUNDLE_IDENTIFIER = "com.cadbuildr.prototype"


def discovery_file() -> Path:
    """Where the desktop app writes its MCP URL."""
    home = Path.home()
    if sys.platform == "darwin":
        root = home / "Library" / "Application Support"
    elif os.name == "nt":
        root = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
    else:
        root = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    return root / BUNDLE_IDENTIFIER / "prototype-mcp.json"


def connect_url(target: str) -> str:
    """`--connect` value → the app's /mcp URL. Empty: the discovery file, then :48317."""
    if target:
        if target.startswith("http"):
            base = target
        elif ":" in target:
            base = f"http://{target}"
        else:
            base = f"http://127.0.0.1:{target}"
    else:
        base = f"http://127.0.0.1:{os.environ.get('CADBUILDR_MCP_PORT', DEFAULT_PORT)}"
        try:
            found = json.loads(discovery_file().read_text("utf-8"))
            base = (
                found.get("url")
                or f"http://{found.get('host', '127.0.0.1')}:{found['port']}"
            )
        except (OSError, ValueError, KeyError):
            pass
    base = base.rstrip("/")
    return base if base.endswith("/mcp") else f"{base}/mcp"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cadbuildr mcp",
        description="The local CADbuildr Prototype MCP over stdio: headless, or attached to the app with --connect.",
        epilog="Setup: claude mcp add cadbuildr -- cadbuildr mcp",
    )
    p.add_argument(
        "--connect",
        nargs="?",
        const="",
        default=None,
        metavar="HOST:PORT",
        help="Forward to the running CADbuildr Prototype app instead (default: its discovery file, else :48317).",
    )
    p.add_argument(
        "--workspace",
        default=os.getcwd(),
        help="The folder agents work in (default: the current directory).",
    )
    p.add_argument(
        "--allow-path",
        action="append",
        default=[],
        metavar="DIR",
        help="Another folder the tools may read and write (repeatable). Nothing else is reachable.",
    )
    p.add_argument(
        "--python",
        help="Interpreter with cadbuildr-foundation, when the folder has no .venv.",
    )
    p.add_argument(
        "--renderer-dir",
        help="A folder that holds a headless renderer build. Default: CADBUILDR_RENDERER_DIR.",
    )
    p.add_argument(
        "--list-tools", action="store_true", help="Print the tool names and exit."
    )
    p.add_argument(
        "--install-browser",
        action="store_true",
        help="Download what headless mode needs (the Chromium matching this install's Playwright, then the pinned renderer build) and exit.",
    )
    return p


def _require_sdk() -> None:
    try:
        import mcp  # noqa: F401
    except ImportError:
        print(
            "cadbuildr mcp needs the MCP SDK: install 'cadbuildr-cli[mcp]', then run `cadbuildr mcp --install-browser`.",
            file=sys.stderr,
        )
        raise SystemExit(2)


async def serve_headless(args: argparse.Namespace) -> None:
    from mcp import types
    from mcp.server.lowlevel import NotificationOptions, Server
    from mcp.server.models import InitializationOptions
    from mcp.server.stdio import stdio_server

    from cadbuildr.cli.mcp import contract
    from cadbuildr.cli.mcp.paths import PathPolicy
    from cadbuildr.cli.mcp.renderer import Renderer
    from cadbuildr.cli.mcp.tools import HeadlessTools

    policy = PathPolicy.build(args.workspace, args.allow_path)
    renderer = Renderer(args.renderer_dir)
    tools = HeadlessTools(policy, renderer, python=args.python, version=__version__)
    server: Server = Server(
        SERVER_NAME, version=__version__, instructions=contract.instructions()
    )

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=t["name"],
                description=t.get("description"),
                inputSchema=t["inputSchema"],
            )
            for t in contract.tools()
        ]

    @server.call_tool(validate_input=True)
    async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
        content, is_error = await tools.call(name, arguments or {})
        blocks: list[types.ContentBlock] = [
            (
                types.ImageContent(type="image", data=c["data"], mimeType=c["mimeType"])
                if c["type"] == "image"
                else types.TextContent(type="text", text=c["text"])
            )
            for c in content
        ]
        return types.CallToolResult(content=blocks, isError=is_error)

    try:
        async with stdio_server() as (read, write):
            await server.run(
                read,
                write,
                InitializationOptions(
                    server_name=SERVER_NAME,
                    server_version=__version__,
                    capabilities=server.get_capabilities(NotificationOptions(), {}),
                    instructions=contract.instructions(),
                ),
            )
    finally:
        await renderer.close()


async def serve_connect(url: str) -> None:
    """stdio ↔ the app's streamable-HTTP MCP: its tools, its answers."""
    from mcp import ClientSession, types
    from mcp.client.streamable_http import streamablehttp_client
    from mcp.server.lowlevel import NotificationOptions, Server
    from mcp.server.models import InitializationOptions
    from mcp.server.stdio import stdio_server

    async with streamablehttp_client(url) as (app_read, app_write, _):
        async with ClientSession(app_read, app_write) as app:
            init = await app.initialize()
            server: Server = Server(
                SERVER_NAME, version=__version__, instructions=init.instructions
            )

            @server.list_tools()
            async def list_tools() -> list[types.Tool]:
                return (await app.list_tools()).tools

            @server.call_tool(validate_input=False)
            async def call_tool(
                name: str, arguments: dict[str, Any]
            ) -> types.CallToolResult:
                return await app.call_tool(name, arguments or {})

            async with stdio_server() as (read, write):
                await server.run(
                    read,
                    write,
                    InitializationOptions(
                        server_name=SERVER_NAME,
                        server_version=init.serverInfo.version,
                        capabilities=server.get_capabilities(NotificationOptions(), {}),
                        instructions=init.instructions,
                    ),
                )


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(list(argv or []))
    if args.list_tools:
        from cadbuildr.cli.mcp import contract

        print("\n".join(contract.tool_names()))
        return 0
    if args.install_browser:
        import importlib.util
        import subprocess

        if importlib.util.find_spec("playwright") is None:
            print(
                "cadbuildr mcp --install-browser needs Playwright: "
                "uv tool install --force 'cadbuildr-cli[mcp]' (or pip install playwright), then run it again.",
                file=sys.stderr,
            )
            return 2

        cmd = [
            sys.executable,
            "-m",
            "playwright",
            "install",
            "--only-shell",
            "chromium",
        ]
        code = subprocess.call(cmd)
        if code != 0:
            return code
        from cadbuildr.cli.mcp import renderer

        try:
            renderer.install_renderer()
        except (renderer.RendererUnavailable, OSError) as exc:
            print(f"cadbuildr mcp: {exc}", file=sys.stderr)
            return 1
        return 0
    _require_sdk()
    if args.connect is not None:
        url = connect_url(args.connect)
        try:
            asyncio.run(serve_connect(url))
        except OSError as exc:
            print(
                f"cadbuildr mcp: can't reach the CADbuildr Prototype app at {url}: {exc}",
                file=sys.stderr,
            )
            return 1
        return 0
    asyncio.run(serve_headless(args))
    return 0
