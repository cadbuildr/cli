"""Headless handlers for the Prototype MCP tools.

Each handler answers like the desktop tool of the same name: same
arguments (the manifest's input schema), same JSON fields, same error kinds (`{ok: false, error, message}` as an error result).
Viewer work goes to the renderer page, which runs the desktop's own handlers.
"""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from cadbuildr.cli.mcp import contract, runner
from cadbuildr.cli.mcp.paths import PathNotAllowed, PathPolicy
from cadbuildr.cli.mcp.renderer import Renderer, RendererUnavailable

Content = dict[str, Any]
Result = tuple[list[Content], bool]

MESH_FORMATS = ("json", "glb", "stl-zip", "step-zip", "drawing")


def text(payload: Any) -> Content:
    return {
        "type": "text",
        "text": payload if isinstance(payload, str) else json.dumps(payload),
    }


def ok(payload: dict[str, Any]) -> Result:
    return [text({"ok": True, **payload})], False


def error(kind: str, message: str, **extras: Any) -> Result:
    return [text({"ok": False, "error": kind, "message": message, **extras})], True


class ToolError(Exception):
    def __init__(self, kind: str, message: str, **extras: Any) -> None:
        super().__init__(message)
        self.kind = kind
        self.extras = extras


@dataclass
class Session:
    """What the desktop app tracks per window: the folder on screen, the last run."""

    workspace: Optional[str] = None
    previous: Optional[str] = None
    holder: Optional[str] = None
    opened: dict[str, dict[str, Any]] = field(default_factory=dict)
    shown: Optional[tuple[str, str]] = None  # (folder, file) the renderer holds


class HeadlessTools:
    def __init__(
        self,
        policy: PathPolicy,
        renderer: Renderer,
        *,
        python: Optional[str] = None,
        version: str = "",
    ) -> None:
        self.policy = policy
        self.renderer = renderer
        self.python = python
        self.version = version
        self.session = Session()
        self._handlers: dict[str, Callable[[dict[str, Any]], Awaitable[Result]]] = {
            "list_workspaces": self.list_workspaces,
            "get_workspace_status": self.get_workspace_status,
            "open_workspace": self.open_workspace,
            "write_file": self.write_file,
            "run_python_file": self.run_python_file,
            "screenshot": self.screenshot,
            "export_meshes": self.export_meshes,
            "export_dag": self.export_dag,
            "measure": self.measure,
            "inspect": self.inspect,
            "auth_login": self.auth_login,
            "auth_start_device_login": self.auth_login,
            "auth_login_status": self.auth_login_status,
            "auth_get_device_login_status": self.auth_login_status,
        }

    def handled(self) -> set[str]:
        return set(self._handlers)

    async def call(self, name: str, args: dict[str, Any]) -> Result:
        if name in contract.NEEDS_APP:
            return error(
                "needs_app",
                f"`{name}` needs {contract.NEEDS_APP[name]}, which the headless host does not have. "
                "Run `cadbuildr mcp --connect` with the CADbuildr Prototype app open to use it.",
            )
        handler = self._handlers.get(name)
        if handler is None:
            return error("unknown_tool", f"no tool named `{name}`")
        try:
            return await handler(args)
        except PathNotAllowed as exc:
            return error("path_not_allowed", str(exc), allowed=self.policy.roots())
        except FileNotFoundError as exc:
            return error("invalid_path", str(exc))
        except RendererUnavailable as exc:
            return error("renderer_unavailable", str(exc))
        except ToolError as exc:
            return error(exc.kind, str(exc), **exc.extras)

    # -- workspaces -----------------------------------------------------

    def _ensure(self, folder: str, agent: Optional[str]) -> tuple[Path, dict[str, Any]]:
        path = self.policy.folder(folder)
        key = str(path)
        switched = self.session.workspace != key
        previous = self.session.workspace if switched else None
        displaced = (
            self.session.holder
            if switched and self.session.holder and self.session.holder != agent
            else None
        )
        if switched:
            self.session.previous = self.session.workspace
            self.session.workspace = key
        self.session.holder = agent or self.session.holder or "agent"
        self.session.opened[key] = {
            "path": key,
            "last_agent": self.session.holder,
            "opened_at": int(time.time() * 1000),
        }
        return path, {
            "workspace": key,
            "switched": switched,
            "previous_workspace": previous,
            "displaced_agent": displaced,
        }

    async def list_workspaces(self, args: dict[str, Any]) -> Result:
        active = self.session.workspace
        listed = [
            {**entry, "active": entry["path"] == active}
            for entry in self.session.opened.values()
        ]
        if str(self.policy.workspace) not in self.session.opened:
            listed.append(
                {
                    "path": str(self.policy.workspace),
                    "active": active == str(self.policy.workspace),
                }
            )
        return ok(
            {
                "active": active,
                "holder": self.session.holder,
                "workspaces": listed,
                "allowed": self.policy.roots(),
            }
        )

    async def get_workspace_status(self, args: dict[str, Any]) -> Result:
        return ok(
            {
                "workspace": self.session.workspace,
                "holder": self.session.holder,
                "session_id": None,
                "pid": os.getpid(),
                "app_version": self.version,
                "mcp_url": None,
                "renderer": "headless",
                "host": "headless",
                "allowed": self.policy.roots(),
            }
        )

    async def open_workspace(self, args: dict[str, Any]) -> Result:
        _, meta = self._ensure(args["path"], args.get("agent"))
        return ok({**meta, "session_id": None, "holder": self.session.holder})

    async def write_file(self, args: dict[str, Any]) -> Result:
        folder, meta = self._ensure(args["folder"], args.get("agent"))
        absolute, relative = self.policy.inside(folder, args["path"])
        absolute.parent.mkdir(parents=True, exist_ok=True)
        content = args["content"]
        absolute.write_text(content, encoding="utf-8")
        return ok({**meta, "path": relative, "bytes": len(content.encode("utf-8"))})

    # -- runs and the renderer ------------------------------------------

    async def _run_and_show(
        self, folder: Path, file: str
    ) -> tuple[str, dict[str, Any]]:
        absolute, relative = self.policy.inside(folder, file)
        if not absolute.is_file():
            raise ToolError(
                "run_python_file_failed", f"python file not found: {absolute}"
            )
        python = runner.resolve_python(folder, self.python)
        value = await runner.run_file(folder, absolute, python)
        if not value.get("ok"):
            message = str(value.get("error") or "unknown error")
            if value.get("diagnosis"):
                message = f"{message}\n\n{value['diagnosis']}"
            message += (
                f"\n\n(interpreter: {value.get('python', python)} — the runtime prefers "
                "<workspace>/.cadbuildr_code/.venv, then <workspace>/.venv, then --python / python3)"
            )
            raise ToolError("run_failed", message)
        if value.get("dag") is not None:
            shown = await self.renderer.call("show", {"dag": value["dag"]})
            if shown.get("error"):
                raise ToolError("render_failed", str(shown["error"]))
            value["model"] = {
                "status": shown.get("status", "accepted"),
                "rev": shown.get("rev"),
            }
            value["processing_errors"] = shown.get("processing_errors", [])
            self.session.shown = (str(folder), relative)
        return relative, value

    async def run_python_file(self, args: dict[str, Any]) -> Result:
        folder, meta = self._ensure(args["folder"], args.get("agent"))
        relative, value = await self._run_and_show(folder, args["file_path"])
        payload = {**meta, "rendered": value.get("dag") is not None, "path": relative}
        if "model" in value:
            payload["model"] = value["model"]
        if value.get("processing_errors"):
            payload["processing_errors"] = value["processing_errors"]
        if value.get("warning"):
            payload["warning"] = value["warning"]
        return ok(payload)

    async def _prepare(
        self, args: dict[str, Any], tool: str
    ) -> tuple[Path, dict[str, Any]]:
        """`file` given: run it first. Otherwise use what the renderer shows for `folder`."""
        folder, meta = self._ensure(args["folder"], args.get("agent"))
        if args.get("file"):
            _, value = await self._run_and_show(folder, args["file"])
            if value.get("dag") is None:
                raise ToolError("no_dag", "the file ran but did not call show()")
        elif not self.session.shown or self.session.shown[0] != str(folder):
            raise ToolError(
                "no_model",
                f"nothing is shown for {folder} yet — pass `file` to {tool}, or call run_python_file first",
            )
        return folder, meta

    async def _export(self, request: dict[str, Any]) -> dict[str, Any]:
        reply = await self.renderer.call("exportModel", request)
        if reply.get("error"):
            raise ToolError("export_failed", str(reply["error"]))
        return reply

    async def screenshot(self, args: dict[str, Any]) -> Result:
        folder, meta = self._ensure(args["folder"], args.get("agent"))
        if not self.session.shown or self.session.shown[0] != str(folder):
            raise ToolError(
                "no_model",
                f"nothing is shown for {folder} yet — call run_python_file first",
            )
        reply = await self.renderer.call(
            "screenshot",
            {
                "request_id": f"screenshot-{int(time.time() * 1000)}",
                "target": args.get("target") or "viewer",
                "view": args.get("view"),
                "azimuth": args.get("azimuth"),
                "elevation": args.get("elevation"),
                "zoom": args.get("zoom"),
                "background": args.get("background"),
                "width": args.get("width"),
                "height": args.get("height"),
                "grid": args.get("grid"),
                "show_parts": args.get("show_parts"),
                "highlight_parts": args.get("highlight_parts"),
                "fit_parts": args.get("fit_parts"),
                "wait_for_paint": True,
            },
        )
        if reply.get("error"):
            return error("renderer_error", str(reply["error"]))
        if not reply.get("image_base64"):
            return error(
                "malformed_reply",
                f"renderer reply missing image_base64: {json.dumps(reply)[:400]}",
            )
        info = {
            **meta,
            "ok": True,
            "paint_wait_timed_out": bool(reply.get("paint_wait_timed_out")),
        }
        if reply.get("viewer_metrics"):
            info["viewer_metrics"] = reply["viewer_metrics"]
        image = {
            "type": "image",
            "data": reply["image_base64"],
            "mimeType": reply.get("mime_type", "image/png"),
        }
        return [image, text(info)], False

    def _write_out(self, folder: Path, name: str, data: bytes) -> str:
        out = (folder / "out").resolve()
        target = (out / name).resolve()
        if out not in target.parents:
            raise ToolError("invalid_path", f"export file name escapes out/: {name}")
        out.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return str(target)

    async def export_meshes(self, args: dict[str, Any]) -> Result:
        fmt = args.get("format") or "json"
        if fmt not in MESH_FORMATS:
            return error(
                "invalid_input", "`format` must be json, glb, stl-zip, step-zip or drawing"
            )
        folder, meta = await self._prepare(args, "export_meshes")
        reply = await self._export(
            {"request_id": "export", "format": fmt, "parts": args.get("parts")}
        )
        written = []
        for file in reply.get("files") or []:
            try:
                data = base64.b64decode(file["base64"])
            except (KeyError, ValueError):
                return error(
                    "malformed_reply", "renderer sent a file without valid base64"
                )
            written.append(
                self._write_out(folder, file.get("name") or "meshes.bin", data)
            )
        errors = reply.get("processing_errors") or []
        return [
            text(
                {
                    **meta,
                    "ok": not errors,
                    "format": fmt,
                    "files": written,
                    "parts": reply.get("parts") or [],
                    "processing_errors": errors,
                }
            )
        ], False

    async def export_dag(self, args: dict[str, Any]) -> Result:
        folder, meta = await self._prepare(args, "export_dag")
        reply = await self._export({"request_id": "export", "format": "dag"})
        path = self._write_out(
            folder, "dag.json", json.dumps(reply.get("dag")).encode("utf-8")
        )
        return ok({**meta, "path": path})

    async def measure(self, args: dict[str, Any]) -> Result:
        between = args.get("between")
        if between is not None and len(between) != 2:
            return error(
                "invalid_input", "`between` takes exactly two part-name filters"
            )
        _, meta = await self._prepare(args, "measure")
        reply = await self._export(
            {
                "request_id": "measure",
                "format": "measure",
                "parts": args.get("parts"),
                "density": args.get("density"),
                "between": between,
            }
        )
        return [text(geometry_payload(meta, reply.get("measure") or {}))], False

    async def inspect(self, args: dict[str, Any]) -> Result:
        _, meta = await self._prepare(args, "inspect")
        reply = await self._export(
            {"request_id": "inspect", "format": "inspect", "parts": args.get("parts")}
        )
        return [text(geometry_payload(meta, reply.get("inspect") or {}))], False

    # -- sign-in --------------------------------------------------------

    async def auth_login(self, args: dict[str, Any]) -> Result:
        return ok(
            {
                "signed_in": _signed_in(),
                "message": "Headless sign-in uses the cadbuildr CLI: run `cadbuildr auth login` in a terminal "
                "(or set CADBUILDR_TOKEN). The CAD tools work signed out.",
            }
        )

    async def auth_login_status(self, args: dict[str, Any]) -> Result:
        return ok(
            {
                "signed_in": _signed_in(),
                "status": "signed_in" if _signed_in() else "signed_out",
            }
        )


def _signed_in() -> bool:
    from cadbuildr.cli import auth

    try:
        return bool(auth.resolve_token())
    except Exception:  # noqa: BLE001 - no credentials is "signed out"
        return False


def geometry_payload(meta: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    """The same merge the desktop app does for its geometry tools."""
    payload = dict(meta)
    for key, value in facts.items():
        payload["processing_errors" if key == "processingErrors" else key] = value
    payload["ok"] = not payload.get("processing_errors")
    return payload
