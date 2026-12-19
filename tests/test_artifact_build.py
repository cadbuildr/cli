"""`cadbuildr artifact build`: manifest, mesh file and failure cases, with the viewer faked."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import struct
import zipfile
from pathlib import Path
from typing import Any

import pytest

from cadbuildr.cli import artifact_build
from cadbuildr.cli import main as cli
from cadbuildr.cli.mcp import runner

CUBE = {"vertices": [0, 0, 0, 1, 0, 0, 0, 1, 0], "triangles": [0, 1, 2]}
KERNEL = {"kernel": "ironstream", "kernelVersion": "0.1.0", "meshCacheKey": "v2:abc"}
PNG = b"\x89PNG fake"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


class FakeViewer:
    """Answers like the renderer page's `window.__cadbuildrHeadless`."""

    def __init__(
        self,
        parts: list[dict[str, Any]],
        kernel: Any = KERNEL,
        **overrides: Any,
    ) -> None:
        self.parts = parts
        # None: a viewer build from before the `meshCacheKey` call.
        self.kernel = kernel
        self.overrides = overrides
        self.calls: list[tuple[str, Any]] = []

    async def supports(self, method: str) -> bool:
        return method != "meshCacheKey" or self.kernel is not None

    async def call(self, method: str, payload: Any = None) -> Any:
        self.calls.append((method, payload))
        if method in self.overrides:
            return self.overrides[method]
        if method == "meshCacheKey":
            return self.kernel
        if method == "show":
            return {"status": "accepted", "rev": 1, "processing_errors": []}
        if method == "screenshot":
            return {"image_base64": _b64(PNG)}
        fmt = payload["format"]
        if fmt == "json":
            body = json.dumps(
                {"parts": self.parts, "failedParts": [], "processingErrors": []}
            )
            return {"files": [{"name": "meshes.json", "base64": _b64(body.encode())}]}
        if fmt == "step-zip":
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                for index, part in enumerate(self.parts):
                    archive.writestr(f"{part['name']}_{index}.step", b"ISO-10303-21;")
            return {"files": [{"name": "step.zip", "base64": _b64(buffer.getvalue())}]}
        raise AssertionError(f"unexpected export {fmt}")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "lego_fort.py").write_text("show(fort)\n")
    (tmp_path / "main.py").write_text("show(part)\n")

    async def run_file(folder: Path, file: Path, python: str) -> dict[str, Any]:
        return {"ok": True, "dag": {"rootNodeId": "r", "DAG": {}, "file": file.name}}

    monkeypatch.setattr(runner, "run_file", run_file)
    monkeypatch.setattr(artifact_build, "foundation_version", lambda python: "0.4.2")
    return tmp_path


def _build(
    project: Path, viewer: FakeViewer, files: list[str], **kwargs: Any
) -> dict[str, Any]:
    entries = artifact_build.collect_entries(
        project, files, kwargs.pop("schemas", None)
    )
    return asyncio.run(
        artifact_build.build(
            project,
            project / "site" / "cadbuildr",
            entries,
            renderer=viewer,
            python="python3",
            project="ada/fort",
            commit="c0ffee",
            **kwargs,
        )
    )


def test_manifest_and_files(project: Path) -> None:
    parts = [
        {"name": "Brick", "color": [1, 0.5, 0], "tf": list(range(16)), **CUBE},
        {"name": "Brick", "color": [0, 0, 0], "tf": None, **CUBE},
    ]
    manifest = _build(project, FakeViewer(parts), ["examples/lego_fort.py", "main.py"])
    out = project / "site" / "cadbuildr"
    assert json.loads((out / "manifest.json").read_text()) == manifest
    assert manifest["version"] == 1
    assert (manifest["project"], manifest["commit"], manifest["foundation"]) == (
        "ada/fort",
        "c0ffee",
        "0.4.2",
    )
    assert manifest["default"] == "lego_fort"
    assert [e["id"] for e in manifest["entries"]] == ["lego_fort", "main"]
    entry = manifest["entries"][0]
    assert (entry["source"], entry["parts"], entry["triangles"]) == (
        "examples/lego_fort.py",
        2,
        2,
    )
    files = entry["artifacts"]
    assert (
        files["mesh"]["url"] == "lego_fort/mesh.json"
        and files["mesh"]["format"] == "kernel-json"
    )
    # Every listed file exists with the size and hash the manifest gives.
    assert set(files) == {"mesh", "glb", "dag", "thumbnail", "step"}
    for item in files.values():
        data = (out / item["url"]).read_bytes()
        assert len(data) == item["bytes"]
        assert artifact_build.hashlib.sha256(data).hexdigest() == item["sha256"]
    assert (out / "lego_fort" / "thumbnail.png").read_bytes() == PNG
    assert files["step"]["files"] == 2
    with zipfile.ZipFile(out / files["step"]["url"]) as archive:
        assert archive.namelist() == ["Brick_0.step", "Brick_1.step"]


def test_mesh_is_a_kernel_mesh_with_each_geometry_once(project: Path) -> None:
    other = {
        "vertices": {
            "0": 0,
            "1": 0,
            "2": 0,
            "3": 2,
            "4": 0,
            "5": 0,
            "6": 0,
            "7": 2,
            "8": 0,
        },
        "triangles": [0, 1, 2],
    }
    moved = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 8, 0, 0, 1]
    parts = [
        {"name": "a", "color": [1, 0, 0], **CUBE},
        {"name": "b", "tf": moved, **CUBE},
        {"name": "c", **other},
    ]
    _build(project, FakeViewer(parts), ["main.py"], step=False)
    mesh = json.loads(
        (project / "site" / "cadbuildr" / "main" / "mesh.json").read_text()
    )
    assert set(mesh) == {"store", "partInstances"}
    assert len(mesh["store"]) == 2
    a, b, c = mesh["partInstances"]
    assert [i["name"] for i in (a, b, c)] == ["a", "b", "c"] and [
        i["id"] for i in (a, b, c)
    ] == ["0", "1", "2"]
    assert a["hash"] == b["hash"] != c["hash"]
    # One path per instance, so a viewer can hide one part of two alike.
    assert [i["path"] for i in (a, b, c)] == ["a__0", "b__1", "c__2"]
    assert a["color"] == [1, 0, 0] and "color" not in b
    # No transform is the identity, as kernel-api writes it.
    assert a["tf"] == artifact_build.IDENTITY and b["tf"] == moved
    entry = mesh["store"][c["hash"]]
    assert entry["type"] == "mesh"
    # A typed array that JSON wrote as an object is read in index order.
    assert entry["data"]["faces"]["vertices"][3] == 2


def test_dag_is_written_without_library_stamps() -> None:
    dag = {
        "rootNodeId": "r",
        "DAG": {
            "r": {
                "type": "AssemblyRoot",
                "deps": {"components": ["p"], "library": "l"},
            },
            "p": {"type": "PartRoot", "deps": {"library": "l2"}},
            "l": {"type": "LibraryRef", "deps": {}},
            "l2": {"type": "LibraryRef", "deps": {}},
        },
    }
    out = artifact_build.strip_library_refs(dag)
    assert out["DAG"]["r"]["deps"] == {"components": ["p"]}
    assert out["DAG"]["p"]["deps"] == {}
    assert dag["DAG"]["r"]["deps"]["library"] == "l"  # the input is untouched
    plain = {"rootNodeId": "a", "DAG": {"a": {"type": "PartRoot", "deps": {}}}}
    assert artifact_build.strip_library_refs(plain) is plain


def test_entry_names_the_kernel_that_meshed_it_and_the_key_of_its_dag(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stamped = {
        "rootNodeId": "r",
        "DAG": {"r": {"type": "PartRoot", "deps": {"library": "l"}}, "l": {}},
    }

    async def run_file(folder: Path, file: Path, python: str) -> dict[str, Any]:
        return {"ok": True, "dag": stamped}

    monkeypatch.setattr(runner, "run_file", run_file)
    viewer = FakeViewer([{"name": "a", **CUBE}])
    entry = _build(project, viewer, ["main.py"], step=False)["entries"][0]
    assert {key: entry[key] for key in KERNEL} == KERNEL
    # The key is asked for the DAG that dag.json holds: the one a kernel compiles.
    asked = [
        payload["dag"] for method, payload in viewer.calls if method == "meshCacheKey"
    ]
    written = json.loads(
        (project / "site" / "cadbuildr" / "main" / "dag.json").read_text()
    )
    assert asked == [written] and "library" not in written["DAG"]["r"]["deps"]


def test_a_viewer_without_the_key_call_leaves_the_kernel_fields_null(
    project: Path,
) -> None:
    viewer = FakeViewer([{"name": "a", **CUBE}], kernel=None)
    entry = _build(project, viewer, ["main.py"], step=False)["entries"][0]
    assert (entry["kernel"], entry["kernelVersion"], entry["meshCacheKey"]) == (
        None,
        None,
        None,
    )
    assert "meshCacheKey" not in [method for method, _ in viewer.calls]


def test_the_asked_kernel_must_be_the_one_that_built(project: Path) -> None:
    viewer = FakeViewer([{"name": "a", **CUBE}])
    with pytest.raises(artifact_build.BuildError, match="ironstream built the model"):
        _build(project, viewer, ["main.py"], step=False, kernel="replicad")
    entry = _build(project, viewer, ["main.py"], step=False, kernel="ironstream")
    assert entry["entries"][0]["kernel"] == "ironstream"


def test_glb_shares_geometry_between_instances(project: Path) -> None:
    moved = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 8, 0, 0, 1]
    parts = [
        {"name": "a", "color": [1, 0, 0], **CUBE},
        {"name": "b", "color": [1, 0, 0], "tf": moved, **CUBE},
        {"name": "c", **CUBE},
    ]
    _build(project, FakeViewer(parts), ["main.py"], step=False)
    data = (project / "site" / "cadbuildr" / "main" / "model.glb").read_bytes()
    magic, version, length = struct.unpack_from("<4sII", data)
    assert (magic, version, length) == (b"glTF", 2, len(data)) and len(data) % 4 == 0
    json_length, json_type = struct.unpack_from("<I4s", data, 12)
    assert json_type == b"JSON"
    doc = json.loads(data[20 : 20 + json_length])
    bin_length, bin_type = struct.unpack_from("<I4s", data, 20 + json_length)
    assert (
        bin_type == b"BIN\0"
        and bin_length == doc["buffers"][0]["byteLength"] == 9 * 4 + 3 * 4
    )
    # One geometry, two colours: two meshes on the same accessors, three part nodes under the root.
    assert (
        len(doc["accessors"]) == 2
        and len(doc["materials"]) == 2
        and len(doc["meshes"]) == 2
    )
    assert doc["accessors"][0]["min"] == [0, 0, 0] and doc["accessors"][0]["max"] == [
        1,
        1,
        0,
    ]
    assert [n["name"] for n in doc["nodes"]] == ["a", "b", "c", "model"]
    assert doc["nodes"][0]["mesh"] == doc["nodes"][1]["mesh"] != doc["nodes"][2]["mesh"]
    assert "matrix" not in doc["nodes"][0] and doc["nodes"][1]["matrix"] == moved
    root = doc["nodes"][doc["scenes"][0]["nodes"][0]]
    assert root["children"] == [0, 1, 2]
    # Z up in millimetres becomes Y up in metres: CAD (0, 0, 1000) lands on glTF (0, 1, 0).
    m = root["matrix"]
    assert [m[8] * 1000, m[9] * 1000, m[10] * 1000] == [0, 1, 0]


def test_schema_gives_title_and_defaults(project: Path) -> None:
    (project / "parameters").mkdir()
    (project / "parameters" / "lego_fort.schema.json").write_text(
        json.dumps(
            {
                "project_id": "lego_fort",
                "title": "LEGO fort",
                "parameters": [{"id": "courses", "type": "int", "default": 6}],
            }
        )
    )
    manifest = _build(
        project,
        FakeViewer([{"name": "a", **CUBE}]),
        ["examples/lego_fort.py"],
        schemas="parameters",
        step=False,
    )
    entry = manifest["entries"][0]
    assert (entry["title"], entry["params"]) == ("LEGO fort", {"courses": 6})
    assert entry["artifacts"]["paramsSchema"]["url"] == "lego_fort/params.schema.json"
    assert "step" not in entry["artifacts"]


def test_default_entry_is_the_pyproject_entrypoint(project: Path) -> None:
    assert [e.source for e in artifact_build.collect_entries(project, [], None)] == [
        "main.py"
    ]
    (project / "pyproject.toml").write_text(
        '[tool.cadbuildr]\nentrypoint = "examples/lego_fort.py"\n'
    )
    assert [e.id for e in artifact_build.collect_entries(project, [], None)] == [
        "lego_fort"
    ]


@pytest.mark.parametrize(
    "overrides, message",
    [
        (
            {"show": {"processing_errors": [{"message": "fillet failed"}]}},
            "fillet failed",
        ),
        ({"show": {"error": "bad dag"}}, "bad dag"),
        ({"screenshot": {"error": "no canvas"}}, "no canvas"),
    ],
)
def test_a_kernel_or_viewer_error_fails_the_build(
    project: Path, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(artifact_build.BuildError, match=message):
        _build(project, FakeViewer([{"name": "a", **CUBE}], **overrides), ["main.py"])
    assert not (project / "site" / "cadbuildr" / "manifest.json").exists()


def test_a_viewer_timeout_names_the_entry(project: Path) -> None:
    class SlowViewer(FakeViewer):
        async def call(self, method: str, payload: Any = None) -> Any:
            if method == "exportModel":
                raise asyncio.TimeoutError
            return await super().call(method, payload)

    with pytest.raises(artifact_build.BuildError, match=r"main\.py: .*--timeout"):
        _build(project, SlowViewer([{"name": "a", **CUBE}]), ["main.py"])


def test_a_failed_run_or_missing_show_fails(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(folder: Path, file: Path, python: str) -> dict[str, Any]:
        return {"ok": False, "error": "NameError: fort", "diagnosis": "Traceback"}

    monkeypatch.setattr(runner, "run_file", failing)
    with pytest.raises(artifact_build.BuildError, match="NameError: fort"):
        _build(project, FakeViewer([]), ["main.py"])

    async def silent(folder: Path, file: Path, python: str) -> dict[str, Any]:
        return {"ok": True, "dag": None}

    monkeypatch.setattr(runner, "run_file", silent)
    with pytest.raises(artifact_build.BuildError, match="did not call show"):
        _build(project, FakeViewer([]), ["main.py"])


def test_entries_must_exist_and_have_distinct_ids(project: Path) -> None:
    with pytest.raises(artifact_build.BuildError, match="not found"):
        artifact_build.collect_entries(project, ["nope.py"], None)
    (project / "examples" / "main.py").write_text("show(x)\n")
    with pytest.raises(artifact_build.BuildError, match="two entries"):
        artifact_build.collect_entries(project, ["main.py", "examples/main.py"], None)


def test_command_needs_no_hub(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`artifact build` parses without the Hub's command list and prints the manifest with --json."""
    seen: dict[str, Any] = {}

    def run(
        directory: str, files: list[str], output: str, **kwargs: Any
    ) -> dict[str, Any]:
        seen.update(directory=directory, files=files, output=output, **kwargs)
        return {"version": 1, "entries": []}

    monkeypatch.setattr(artifact_build, "run", run)

    class NoNetwork:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("artifact build must not call the Hub")

    code = cli.main(
        [
            "artifact",
            "build",
            "a.py",
            "-C",
            str(project),
            "-o",
            "site/cadbuildr",
            "--no-step",
            "--kernel",
            "replicad",
            "--json",
        ],
        session=NoNetwork(),
    )
    assert code == 0
    assert (
        seen["files"] == ["a.py"]
        and seen["output"] == "site/cadbuildr"
        and seen["step"] is False
        and seen["kernel"] == "replicad"
    )
    assert json.loads(capsys.readouterr().out)["version"] == 1


def test_the_story_is_checked_by_the_viewer(project: Path) -> None:
    (project / "cadbuildr").mkdir()
    (project / "cadbuildr" / "story.yaml").write_text("entry: hero\nbeats: []\n")
    viewer = FakeViewer(
        [{"name": "Brick", **CUBE}],
        checkStory=['entry "hero" names no manifest entry (built: main).'],
    )
    with pytest.raises(artifact_build.BuildError, match='story.yaml: entry "hero"'):
        _build(project, viewer, ["main.py"], step=False)
    asked = next(p for m, p in viewer.calls if m == "checkStory")
    assert asked["default"] == "main" and asked["entries"] == {
        "main": [{"id": "0", "name": "Brick", "path": "Brick__0"}]
    }
    assert not (project / "site" / "cadbuildr" / "manifest.json").exists()

    viewer = FakeViewer([{"name": "Brick", **CUBE}], checkStory=[])
    assert _build(project, viewer, ["main.py"], step=False)["default"] == "main"


def test_a_default_that_names_no_entry_fails(tmp_path: Path) -> None:
    lines: list[str] = []
    check = lambda manifest: asyncio.run(  # noqa: E731
        artifact_build.manifest_problems(
            manifest, tmp_path, tmp_path, FakeViewer([]), lines.append
        )
    )
    assert check({"default": "hero", "entries": [{"id": "fort"}]}) == [
        "manifest default 'hero' names no entry (fort)"
    ]
    assert check({"entries": [{"id": "fort"}]}) == [] and lines == [
        "manifest has no default entry: the first entry plays"
    ]
