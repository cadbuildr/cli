"""The tool contract: the local Prototype MCP's tools, as the desktop app defines them.

`data/mcp-tools.json` is generated from the desktop app's MCP router and
copied here byte for byte. The headless host serves it verbatim — names, descriptions, input schemas, instructions — so a
client sees the same server whether the desktop app or `cadbuildr mcp`
answers. Every tool is either run headless or answers `needs_app`; the parity
test fails when the app gains a tool this file doesn't place.
"""

from __future__ import annotations

import json
from functools import lru_cache
from importlib import resources
from typing import Any

# Run without a window: files, Python, the renderer page (screenshot, export,
# measure, inspect) and the sign-in status.
HEADLESS_TOOLS = frozenset(
    {
        "list_workspaces",
        "get_workspace_status",
        "open_workspace",
        "write_file",
        "run_python_file",
        "screenshot",
        "export_meshes",
        "export_dag",
        "measure",
        "inspect",
        "auth_login",
        "auth_login_status",
        "auth_start_device_login",
        "auth_get_device_login_status",
    }
)

# Need the desktop app: its UI (viewer controls, chat), its library panel or
# its artifact cache. Headless they answer `needs_app` and say what to use
# instead; `cadbuildr mcp --connect` sends them to the running app.
NEEDS_APP = {
    "get_viewer_edits": "edits made in the app's editing viewer",
    "viewer_list_controls": "the app's viewer UI",
    "viewer_list_interfaces": "the app's viewer UI",
    "viewer_connect": "the app's viewer UI",
    "viewer_add_interface": "the app's viewer UI",
    "viewer_save_part_to_library": "the app's viewer UI",
    "viewer_check": "the app's viewer UI",
    "viewer_click": "the app's viewer UI",
    "viewer_fill": "the app's viewer UI",
    "viewer_canvas_click": "the app's viewer UI",
    "viewer_canvas_wheel": "the app's viewer UI",
    "viewer_set_view": "the app's viewer UI (headless: pass `view` to screenshot)",
    "viewer_press_key": "the app's viewer UI",
    "library_list": "the app's library panel (shell: `cadbuildr library list`)",
    "library_sources": "the app's library panel",
    "delegate": "the app's chat agent",
    "subagent": "the app's chat agent",
    "resolve_project": "the app's artifact cache (shell: `cadbuildr project view`)",
    "resolve_current_project": "the app's artifact cache (shell: `cadbuildr project view`)",
    "list_artifacts": "the app's artifact cache (shell: `cadbuildr artifact list`)",
    "list_project_artifacts": "the app's artifact cache (shell: `cadbuildr artifact list`)",
    "download_artifact": "the app's artifact cache (shell: `cadbuildr artifact download`)",
    "pull_artifact": "the app's artifact cache (shell: `cadbuildr artifact download`)",
    "upload_artifact": "the app's artifact cache (shell: `cadbuildr artifact upload`)",
    "promote_file": "the app's artifact cache (shell: `cadbuildr artifact upload`)",
}


@lru_cache(maxsize=1)
def manifest() -> dict[str, Any]:
    text = (
        resources.files("cadbuildr.cli.mcp")
        .joinpath("data/mcp-tools.json")
        .read_text("utf-8")
    )
    return json.loads(text)


def tools() -> list[dict[str, Any]]:
    return list(manifest()["tools"])


def tool_names() -> list[str]:
    return [t["name"] for t in tools()]


def instructions() -> str:
    return str(manifest().get("instructions") or "")
