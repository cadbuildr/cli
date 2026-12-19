"""`cadbuildr mcp`: tool parity with the Prototype app, file safety, a stdio round trip."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from cadbuildr.cli.mcp import contract
from cadbuildr.cli.mcp.paths import PathNotAllowed, PathPolicy
from cadbuildr.cli.mcp.renderer import Renderer
from cadbuildr.cli.mcp.server import connect_url
from cadbuildr.cli.mcp.tools import HeadlessTools

PKG = Path(__file__).resolve().parents[1]
DATA = PKG / "cadbuildr" / "cli" / "mcp" / "data"


# -- the tool contract -------------------------------------------------------


def test_every_app_tool_is_placed():
    """Each tool of the app runs headless or answers needs_app; nothing else."""
    names = set(contract.tool_names())
    headless = contract.HEADLESS_TOOLS
    needs_app = set(contract.NEEDS_APP)
    assert not headless & needs_app
    assert (
        names - headless - needs_app == set()
    ), "new app tools: add them to HEADLESS_TOOLS or NEEDS_APP"
    assert (headless | needs_app) - names == set(), "tools the app no longer has"


def test_headless_handlers_cover_headless_tools(tmp_path):
    tools = HeadlessTools(PathPolicy.build(tmp_path), Renderer())
    assert tools.handled() == set(contract.HEADLESS_TOOLS)


def test_headless_tool_list_equals_app_tool_list(tmp_path):
    """tools/list over stdio == the app's router (via the manifest)."""
    listed = asyncio.run(_list_over_stdio(tmp_path))
    app = {t["name"]: t for t in contract.tools()}
    assert sorted(listed) == sorted(app)
    for name, tool in listed.items():
        assert tool["description"] == app[name]["description"]
        assert tool["inputSchema"] == app[name]["inputSchema"]


def test_new_geometry_tools_are_in_the_contract():
    names = set(contract.tool_names())
    assert {
        "measure",
        "inspect",
        "export_meshes",
        "screenshot",
        "run_python_file",
        "write_file",
    } <= names
    export = next(t for t in contract.tools() if t["name"] == "export_meshes")
    assert "step-zip" in export["description"]


async def _list_over_stdio(workspace: Path) -> dict:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    # stdio_client hands the child only a few "safe" env vars, so it would not
    # see how this interpreter finds packages. A test launcher may put them
    # on sys.path instead of a venv's site-packages: pass it on explicitly.
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cadbuildr.cli", "mcp", "--workspace", str(workspace)],
        env={"PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "cadbuildr-prototype"
            assert "measure" in (init.instructions or "")
            result = await session.list_tools()
            needs = await session.call_tool(
                "get_viewer_edits", {"folder": str(workspace)}
            )
            assert (
                needs.isError
                and json.loads(needs.content[0].text)["error"] == "needs_app"
            )
            written = await session.call_tool(
                "write_file",
                {
                    "folder": str(workspace),
                    "path": "parts/a.py",
                    "content": "print(1)\n",
                },
            )
            assert json.loads(written.content[0].text)["ok"] is True
            escaped = await session.call_tool(
                "write_file", {"folder": "/", "path": "x", "content": ""}
            )
            assert json.loads(escaped.content[0].text)["error"] == "path_not_allowed"
            return {
                t.name: {"description": t.description, "inputSchema": t.inputSchema}
                for t in result.tools
            }


# -- file safety ---------------------------------------------------------------


def test_policy_allows_workspace_and_extra_roots(tmp_path):
    ws = tmp_path / "ws"
    extra = tmp_path / "libs"
    ws.mkdir()
    extra.mkdir()
    policy = PathPolicy.build(ws, [extra])
    assert policy.folder(str(ws)) == ws.resolve()
    assert policy.folder(str(extra)) == extra.resolve()
    with pytest.raises(PathNotAllowed):
        policy.folder(str(tmp_path))


def test_policy_blocks_escapes_and_symlinks(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret"
    outside.mkdir()
    (ws / "link").symlink_to(outside)
    policy = PathPolicy.build(ws)
    with pytest.raises(PathNotAllowed):
        policy.inside(ws.resolve(), "../secret/x.py")
    with pytest.raises(PathNotAllowed):
        policy.inside(ws.resolve(), "link/x.py")
    with pytest.raises(PathNotAllowed):
        policy.folder("relative/path")
    with pytest.raises(PathNotAllowed):
        policy.inside(ws.resolve(), "/parts/a.py")  # absolute and outside, as the app
    path, shown = policy.inside(ws.resolve(), "./parts/a.py")
    assert shown == "parts/a.py" and path == ws.resolve() / "parts" / "a.py"
    _, shown = policy.inside(ws.resolve(), str(ws / "main.py"))
    assert shown == "main.py"


def test_tools_need_a_model_before_screenshot(tmp_path):
    tools = HeadlessTools(PathPolicy.build(tmp_path), Renderer())
    content, is_error = asyncio.run(tools.call("screenshot", {"folder": str(tmp_path)}))
    assert is_error and json.loads(content[0]["text"])["error"] == "no_model"


# -- --connect -----------------------------------------------------------------


def test_connect_url_forms(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.delenv("CADBUILDR_MCP_PORT", raising=False)
    assert connect_url("") == "http://127.0.0.1:48317/mcp"
    assert connect_url("9000") == "http://127.0.0.1:9000/mcp"
    assert connect_url("box:9000") == "http://box:9000/mcp"
    assert connect_url("http://h:1/mcp") == "http://h:1/mcp"
    from cadbuildr.cli.mcp.server import discovery_file

    discovery_file().parent.mkdir(parents=True)
    discovery_file().write_text(
        json.dumps({"url": "http://127.0.0.1:50001", "port": 50001})
    )
    assert connect_url("") == "http://127.0.0.1:50001/mcp"


def _renderer_archive(tmp_path: Path, members: dict[str, bytes]) -> Path:
    import io
    import tarfile

    archive = tmp_path / "renderer.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for name, body in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return archive


def _pin(monkeypatch, tmp_path: Path, archive: Path, sha256: str | None = None) -> None:
    import hashlib

    from cadbuildr.cli.mcp import renderer

    pin = tmp_path / "renderer.json"
    pin.write_text(
        json.dumps(
            {
                "version": "test",
                "url": archive.as_uri(),
                "sha256": sha256 or hashlib.sha256(archive.read_bytes()).hexdigest(),
            }
        )
    )
    monkeypatch.setattr(renderer, "PIN_FILE", pin)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("CADBUILDR_RENDERER_DIR", raising=False)


def test_install_renderer_downloads_the_pinned_build(monkeypatch, tmp_path):
    from cadbuildr.cli.mcp import renderer

    archive = _renderer_archive(
        tmp_path, {"headless.html": b"<html></html>", "assets/app.js": b"1"}
    )
    _pin(monkeypatch, tmp_path, archive)
    with pytest.raises(renderer.RendererUnavailable, match="--install-browser"):
        renderer.find_renderer_dir()
    installed = renderer.install_renderer()
    assert (installed / "assets" / "app.js").read_bytes() == b"1"
    assert renderer.find_renderer_dir() == installed.resolve()
    assert renderer.install_renderer() == installed  # cached: no second download


def test_install_renderer_refuses_a_changed_archive(monkeypatch, tmp_path):
    from cadbuildr.cli.mcp import renderer

    archive = _renderer_archive(tmp_path, {"headless.html": b"<html></html>"})
    _pin(monkeypatch, tmp_path, archive, sha256="0" * 64)
    with pytest.raises(renderer.RendererUnavailable, match="does not match its pin"):
        renderer.install_renderer()
    assert not (tmp_path / "cache" / "cadbuildr" / "renderer" / ("0" * 16)).exists()


def test_install_renderer_refuses_paths_outside_the_cache(monkeypatch, tmp_path):
    from cadbuildr.cli.mcp import renderer

    archive = _renderer_archive(
        tmp_path, {"headless.html": b"x", "../escape.txt": b"x"}
    )
    _pin(monkeypatch, tmp_path, archive)
    with pytest.raises(renderer.RendererUnavailable, match="unexpected entry"):
        renderer.install_renderer()
    assert not (tmp_path / "cache" / "cadbuildr" / "escape.txt").exists()


def test_packaged_renderer_pin_is_well_formed():
    pin = json.loads((DATA / "renderer.json").read_text())
    assert set(pin) == {"version", "url", "sha256"}
    if pin["url"]:
        # The public download host the desktop app's installers are served from.
        assert pin["url"].startswith(
            "https://storage.googleapis.com/cadbuildr-desktop-releases/headless-renderer/"
        )
        assert len(pin["sha256"]) == 64


# -- cadbuildr render / measure ------------------------------------------------


class _FakeRenderer:
    """Answers like the headless page; records what it was asked."""

    calls: list = []

    def __init__(self, *_: object, **__: object) -> None:
        pass

    async def call(self, method, payload=None):
        _FakeRenderer.calls.append((method, payload))
        if method == "screenshot":
            return {"image_base64": "iVBORw0K"}
        if method == "exportModel":
            return {"measure": {"total": {"volume": 1000.0}}}
        return {"status": "accepted", "rev": 1}

    async def close(self) -> None:
        pass


@pytest.fixture
def verb_workspace(monkeypatch, tmp_path):
    from cadbuildr.cli.mcp import runner, verbs

    async def fake_run(folder, absolute, python):
        return {"ok": True, "dag": {"nodes": {}}}

    monkeypatch.setattr(verbs, "Renderer", _FakeRenderer)
    monkeypatch.setattr(runner, "run_file", fake_run)
    _FakeRenderer.calls = []
    (tmp_path / "parts").mkdir()
    (tmp_path / "parts" / "bracket.py").write_text("show(None)\n")
    return tmp_path


def test_render_writes_a_png_per_view(verb_workspace, capsys):
    from cadbuildr.cli import main as cli

    ws = str(verb_workspace)
    assert (
        cli.main(["render", "parts/bracket.py", "--workspace", ws, "--view", "top"])
        == 0
    )
    assert (
        cli.main(["render", "parts/bracket.py", "--workspace", ws, "--azimuth", "90"])
        == 0
    )
    assert (
        (verb_workspace / "out" / "bracket-top.png").read_bytes().startswith(b"\x89PNG")
    )
    assert (verb_workspace / "out" / "bracket-az90-el0.png").is_file()
    shots = [p for m, p in _FakeRenderer.calls if m == "screenshot"]
    assert shots[0]["view"] == "top" and shots[1]["azimuth"] == 90


def test_measure_prints_the_tool_reply(verb_workspace, capsys):
    from cadbuildr.cli import main as cli

    code = cli.main(
        [
            "measure",
            "parts/bracket.py",
            "--workspace",
            str(verb_workspace),
            "--density",
            "2.7",
        ]
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out)["total"]["volume"] == 1000.0
    ((method, payload),) = [c for c in _FakeRenderer.calls if c[0] == "exportModel"]
    assert payload["format"] == "measure" and payload["density"] == 2.7


def test_render_reports_tool_errors(verb_workspace, capsys):
    from cadbuildr.cli import main as cli

    assert (
        cli.main(["render", "../elsewhere.py", "--workspace", str(verb_workspace)]) == 1
    )
    assert "path_not_allowed" in capsys.readouterr().err
