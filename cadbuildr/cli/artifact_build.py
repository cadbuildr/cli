"""`cadbuildr artifact build`: the files a project page shows before any kernel runs.

Each entry is a Python file that calls `show()`. It is run the way the app's
Play button runs it, shown in the headless Prototype viewer (the one
`cadbuildr mcp` drives, so the kernel is the app's, and no kernel-api call or
key is needed), and written out as a mesh, a GLB, STEP files, a thumbnail and
the DAG. `manifest.json` lists them.

The manifest (version 1). Every `url` is relative to the manifest's own URL,
so the folder can be served from anywhere:

    {
      "version": 1,
      "project": "ada/gear",              # OWNER/NAME of the code repo, or null
      "commit": "<sha>",                  # or null outside a git checkout
      "builtAt": "2026-12-15T21:00:00Z",
      "foundation": "0.4.2",              # cadbuildr-foundation of the run, or null
      "renderer": "67147efb8c40",         # the viewer build that meshed it, or null
      "default": "fort",                  # the first entry
      "entries": [{
        "id": "fort", "title": "Fort", "source": "examples/fort.py",
        "params": {"courses": 6},         # the values this build used
        "kernel": "ironstream", "kernelVersion": "0.1.0", "meshCacheKey": "v2:<sha256>",
        "parts": 412, "triangles": 51234,
        "artifacts": {
          "mesh":      {"url": "fort/mesh.json", "format": "kernel-json", "bytes": 1, "sha256": "…"},
          "glb":       {"url": "fort/model.glb", ...},
          "dag":       {"url": "fort/dag.json", ...},
          "thumbnail": {"url": "fort/thumbnail.png", "width": 800, "height": 600, ...},
          "step":      {"url": "fort/step.zip", "files": 48, ...},
          "paramsSchema": {"url": "fort/params.schema.json", ...}
        }
      }]
    }

`mesh` is always there; a reader ignores fields and artifacts it does not
know. Only additions are made within version 1.

`kernel` is the kernel that meshed the entry: the viewer's default, or the
one asked for with `--kernel`. `kernelVersion` is that kernel package's
version, and `meshCacheKey` is the key kernel-api and the SDK compute for
this kernel, this version, default mesh settings and the DAG in `dag.json`.
A page that holds a DAG computes the key with the entry's `kernel` and
`kernelVersion`: the same key means the built mesh is the mesh of its DAG. It
equals kernel-api's own key only when the entry was built with kernel-api's
kernel at its version (`--kernel replicad`). The three are null when the
viewer build cannot tell (one from before cadbuildr-cli 0.3).

The mesh file (`kernel-json`) has the shape kernel-api answers for
`format: "json"`, so a viewer that draws one draws the other (the SDK's
`MeshGroup` takes it as `meshPayload`). Millimetres, Z up:

    {
      "store": {"<hash>": {"type": "mesh", "data": {"faces": {"vertices": [x, y, z, ...],
                                                              "triangles": [a, b, c, ...]}}}},
      "partInstances": [{"id": "0", "name": "Brick 2x4", "path": "Brick 2x4__0",
                         "hash": "<hash>", "color": [r, g, b],
                         "tf": [16 numbers, column-major]}]
    }

A geometry used by many instances (a wall of the same brick) is stored once,
in the mesh file and in the GLB. The GLB is glTF 2.0 as its spec asks: metres,
Y up, one node per part instance.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import struct
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from cadbuildr.cli import artifacts, hub
from cadbuildr.cli.mcp import runner
from cadbuildr.cli.mcp.renderer import (
    CALL_TIMEOUT_S,
    Renderer,
    RendererUnavailable,
    renderer_pin,
)

MANIFEST_VERSION = 1
MESH_FORMAT = "kernel-json"
IDENTITY = [
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
    0.0,
    0.0,
    0.0,
    0.0,
    1.0,
]
# Part grey of the viewers, for a part with no colour of its own.
DEFAULT_COLOR = [0.66, 0.69, 0.75]
THUMBNAIL = (800, 600)
# Coordinates are millimetres: a tenth of a micron is below what a mesh shows.
DECIMALS = 4


class BuildError(artifacts.CliError):
    pass


@dataclass
class Entry:
    id: str
    file: Path
    source: str
    title: str
    params: dict[str, Any] = field(default_factory=dict)
    schema: Optional[Path] = None


def entry_id(path: Path) -> str:
    """`examples/Fort Wall.py` -> `fort-wall`: safe in a URL and as a folder name."""
    slug = re.sub(r"[^a-z0-9_]+", "-", path.stem.lower()).strip("-")
    if not slug:
        raise BuildError(f"{path} gives no usable entry id; rename the file")
    return slug


def default_entry(folder: Path) -> str:
    """`[tool.cadbuildr] entrypoint` of pyproject.toml, else main.py."""
    try:
        import tomllib
    except ImportError:  # Python 3.10
        import tomli as tomllib  # type: ignore[no-redef]
    try:
        data = tomllib.loads((folder / "pyproject.toml").read_text())
    except (OSError, ValueError):
        data = {}
    value = data.get("tool", {}).get("cadbuildr", {}).get("entrypoint")
    return value if isinstance(value, str) and value.strip() else "main.py"


def read_schema(path: Path) -> tuple[Optional[str], dict[str, Any]]:
    """Title and default values of a `<id>.schema.json` (cadbuildr.foundation.parameters)."""
    try:
        schema = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise BuildError(f"{path} is not a parameter schema: {exc}") from exc
    params = {
        str(p["id"]): p.get("default")
        for p in schema.get("parameters") or []
        if isinstance(p, dict) and "id" in p
    }
    title = schema.get("title")
    return (title if isinstance(title, str) and title else None), params


def collect_entries(
    folder: Path, files: list[str], schemas: Optional[str]
) -> list[Entry]:
    names = files or [default_entry(folder)]
    schema_dir = (folder / schemas).resolve() if schemas else None
    if schema_dir is not None and not schema_dir.is_dir():
        raise BuildError(f"--schemas: {schema_dir} is not a folder")
    entries: list[Entry] = []
    for name in names:
        path = (folder / name).resolve()
        if not path.is_file():
            raise BuildError(f"entry file not found: {path}")
        try:
            source = path.relative_to(folder).as_posix()
        except ValueError as exc:
            raise BuildError(f"{path} is outside the project folder {folder}") from exc
        ident = entry_id(path)
        if any(e.id == ident for e in entries):
            raise BuildError(
                f"two entries are named {ident!r}; entry ids come from the file names"
            )
        entry = Entry(
            ident,
            path,
            source,
            path.stem.replace("_", " ").replace("-", " ").strip().capitalize(),
        )
        candidate = schema_dir / f"{path.stem}.schema.json" if schema_dir else None
        if candidate is not None and candidate.is_file():
            title, entry.params = read_schema(candidate)
            entry.title = title or entry.title
            entry.schema = candidate
        entries.append(entry)
    return entries


def _numbers(value: Any) -> list[float]:
    """A JSON array, or a typed array that JSON wrote as {"0": …, "1": …}."""
    if isinstance(value, dict):
        return [value[key] for key in sorted(value, key=int)]
    return list(value or [])


def compact_mesh(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """The viewer's per-part meshes as a kernel-api mesh, each distinct geometry stored once."""
    store: dict[str, dict[str, Any]] = {}
    instances: list[dict[str, Any]] = []
    for part in parts:
        vertices = [round(float(v), DECIMALS) for v in _numbers(part.get("vertices"))]
        triangles = [int(i) for i in _numbers(part.get("triangles"))]
        if not vertices or not triangles:
            continue
        digest = hashlib.sha256(
            json.dumps([vertices, triangles], separators=(",", ":")).encode()
        ).hexdigest()[:16]
        store.setdefault(
            digest,
            {
                "type": "mesh",
                "data": {"faces": {"vertices": vertices, "triangles": triangles}},
            },
        )
        tf = [float(n) for n in _numbers(part.get("tf"))]
        name = str(part.get("name") or "part")
        instance: dict[str, Any] = {
            "id": str(len(instances)),
            "name": name,
            # Viewers hide and list parts by path (kernel-api writes
            # "assembly/part__<id>"). The export has no assembly tree, so each
            # instance gets a path of one segment that only it has.
            "path": f"{name.replace('/', '-')}__{len(instances)}",
            "hash": digest,
            "tf": tf if len(tf) == 16 else list(IDENTITY),
        }
        color = part.get("color")
        if color:
            instance["color"] = [float(c) for c in list(color)[:3]]
        instances.append(instance)
    return {"store": store, "partInstances": instances}


def strip_library_refs(dag: Any) -> Any:
    """The DAG a kernel compiles: the `library` dependency of every node removed.

    Foundation stamps each library component with where it comes from (a
    `LibraryRef` node). The stamps carry no geometry, a kernel that does not
    know the type refuses them, and mesh cache keys are computed without
    them. The same rule as `stripLibraryRefs` in the SDK, so a page that
    hashes or builds `dag.json` gets what it would get from its own run.
    """
    nodes = dag.get("DAG") if isinstance(dag, dict) else None
    if not isinstance(nodes, dict):
        return dag
    stripped: dict[str, Any] = {}
    changed = False
    for key, node in nodes.items():
        deps = node.get("deps") if isinstance(node, dict) else None
        if isinstance(deps, dict) and "library" in deps:
            node = {**node, "deps": {k: v for k, v in deps.items() if k != "library"}}
            changed = True
        stripped[key] = node
    return {**dag, "DAG": stripped} if changed else dag


KERNEL_FIELDS = ("kernel", "kernelVersion", "meshCacheKey")


async def built_by(renderer: Any, dag: Any) -> dict[str, Any]:
    """The kernel that meshed the model on screen, its version, and the mesh cache key of `dag` for it.

    Asked of the viewer, which computes the key with the code kernel-api and
    the SDK use. A viewer build without the call cannot tell: all three are None.
    """
    reply = None
    if await renderer.supports("meshCacheKey"):
        reply = await renderer.call("meshCacheKey", {"dag": dag})
    info = reply if isinstance(reply, dict) else {}
    return {key: info.get(key) or None for key in KERNEL_FIELDS}


def _pad(data: bytes, fill: bytes) -> bytes:
    return data + fill * (-len(data) % 4)


def glb(mesh: dict[str, Any]) -> bytes:
    """A kernel mesh as binary glTF 2.0: shared geometry, one node per instance."""
    binary = bytearray()
    views: list[dict[str, Any]] = []
    accessors: list[dict[str, Any]] = []
    # hash -> (position accessor, index accessor)
    geometry: dict[str, tuple[int, int]] = {}
    for key, entry in mesh["store"].items():
        faces = entry["data"]["faces"]
        vertices, triangles = faces["vertices"], faces["triangles"]
        columns = [vertices[axis::3] for axis in range(3)]
        for data, target in (
            (struct.pack(f"<{len(vertices)}f", *vertices), 34962),
            (struct.pack(f"<{len(triangles)}I", *triangles), 34963),
        ):
            views.append(
                {
                    "buffer": 0,
                    "byteOffset": len(binary),
                    "byteLength": len(data),
                    "target": target,
                }
            )
            binary += data
        accessors.append(
            {
                "bufferView": len(views) - 2,
                "componentType": 5126,
                "count": len(vertices) // 3,
                "type": "VEC3",
                # Read back from the packed floats, so the bounds are exactly what the file holds.
                "min": [
                    struct.unpack("<f", struct.pack("<f", min(c)))[0] for c in columns
                ],
                "max": [
                    struct.unpack("<f", struct.pack("<f", max(c)))[0] for c in columns
                ],
            }
        )
        accessors.append(
            {
                "bufferView": len(views) - 1,
                "componentType": 5125,
                "count": len(triangles),
                "type": "SCALAR",
            }
        )
        geometry[key] = (len(accessors) - 2, len(accessors) - 1)

    materials: list[dict[str, Any]] = []
    material_of: dict[tuple[float, ...], int] = {}
    meshes: list[dict[str, Any]] = []
    mesh_of: dict[tuple[str, int], int] = {}
    nodes: list[dict[str, Any]] = []
    for instance in mesh["partInstances"]:
        color = tuple(instance.get("color") or DEFAULT_COLOR)
        if color not in material_of:
            material_of[color] = len(materials)
            materials.append(
                {
                    "pbrMetallicRoughness": {
                        "baseColorFactor": [*color, 1.0],
                        "metallicFactor": 0.1,
                        "roughnessFactor": 0.45,
                    }
                }
            )
        pair = (instance["hash"], material_of[color])
        if pair not in mesh_of:
            position, indices = geometry[instance["hash"]]
            mesh_of[pair] = len(meshes)
            meshes.append(
                {
                    "primitives": [
                        {
                            "attributes": {"POSITION": position},
                            "indices": indices,
                            "material": pair[1],
                        }
                    ]
                }
            )
        node: dict[str, Any] = {"name": instance["name"], "mesh": mesh_of[pair]}
        if instance["tf"] != IDENTITY:
            node["matrix"] = instance["tf"]
        nodes.append(node)
    # CAD is millimetres with Z up; glTF is metres with Y up.
    s = 0.001
    root = {
        "name": "model",
        "children": list(range(len(nodes))),
        "matrix": [s, 0, 0, 0, 0, 0, -s, 0, 0, s, 0, 0, 0, 0, 0, 1],
    }
    document = {
        "asset": {"version": "2.0", "generator": "cadbuildr artifact build"},
        "scene": 0,
        "scenes": [{"nodes": [len(nodes)]}],
        "nodes": [*nodes, root],
        "meshes": meshes,
        "materials": materials,
        "accessors": accessors,
        "bufferViews": views,
        "buffers": [{"byteLength": len(binary)}],
    }
    text = _pad(json.dumps(document, separators=(",", ":")).encode(), b" ")
    body = _pad(bytes(binary), b"\0")
    return b"".join(
        [
            struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(text) + 8 + len(body)),
            struct.pack("<I4s", len(text), b"JSON"),
            text,
            struct.pack("<I4s", len(body), b"BIN\0"),
            body,
        ]
    )


def _described(out: Path, path: Path, data: bytes, **extra: Any) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {
        "url": path.relative_to(out).as_posix(),
        **extra,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def _files(reply: dict[str, Any], what: str) -> list[tuple[str, bytes]]:
    if reply.get("error"):
        raise BuildError(f"{what}: {reply['error']}")
    out = []
    for file in reply.get("files") or []:
        try:
            out.append(
                (str(file.get("name") or "file.bin"), base64.b64decode(file["base64"]))
            )
        except (KeyError, ValueError) as exc:
            raise BuildError(
                f"{what}: the viewer sent a file without valid base64"
            ) from exc
    if not out:
        raise BuildError(f"{what}: the viewer sent no file")
    return out


def _safe_name(name: str) -> str:
    return re.sub(r"[^\w.-]+", "_", name.rsplit("/", 1)[-1]) or "part"


async def build_entry(
    entry: Entry,
    folder: Path,
    out: Path,
    renderer: Any,
    python: str,
    *,
    step: bool,
    kernel: Optional[str] = None,
) -> dict[str, Any]:
    value = await runner.run_file(folder, entry.file, python)
    if not value.get("ok"):
        detail = f"\n{value['diagnosis']}" if value.get("diagnosis") else ""
        raise BuildError(
            f"{entry.source}: {value.get('error') or 'the run failed'}{detail}"
        )
    dag = value.get("dag")
    if dag is None:
        raise BuildError(f"{entry.source} ran but did not call show()")
    shown = await renderer.call("show", {"dag": dag})
    errors = [
        *([shown["error"]] if shown.get("error") else []),
        *(shown.get("processing_errors") or []),
    ]
    if errors:
        raise BuildError(
            f"{entry.source}: the kernel reported {json.dumps(errors)[:1500]}"
        )

    base = out / entry.id
    files: dict[str, Any] = {}

    reply = await renderer.call("exportModel", {"request_id": "mesh", "format": "json"})
    meshes = json.loads(_files(reply, f"{entry.source} mesh")[0][1])
    problems = [
        *(meshes.get("failedParts") or []),
        *(meshes.get("processingErrors") or []),
    ]
    if problems:
        raise BuildError(
            f"{entry.source}: parts failed to mesh: {json.dumps(problems)[:1500]}"
        )
    mesh = compact_mesh(meshes.get("parts") or [])
    if not mesh["partInstances"]:
        raise BuildError(f"{entry.source}: the model has no meshed part")
    files["mesh"] = _described(
        out,
        base / "mesh.json",
        json.dumps(mesh, separators=(",", ":")).encode(),
        format=MESH_FORMAT,
    )

    files["glb"] = _described(out, base / "model.glb", glb(mesh))

    compiled = strip_library_refs(dag)
    files["dag"] = _described(
        out,
        base / "dag.json",
        json.dumps(compiled, separators=(",", ":")).encode(),
    )
    built = await built_by(renderer, compiled)
    if kernel and built["kernel"] and built["kernel"] != kernel:
        raise BuildError(
            f"{entry.source}: asked for the {kernel} kernel, but {built['kernel']} built the model"
        )

    width, height = THUMBNAIL
    shot = await renderer.call(
        "screenshot",
        {
            "request_id": f"thumbnail-{entry.id}",
            "target": "viewer",
            "view": "iso",
            "width": width,
            "height": height,
            "grid": False,
            "wait_for_paint": True,
        },
    )
    if shot.get("error") or not shot.get("image_base64"):
        raise BuildError(
            f"{entry.source} thumbnail: {shot.get('error') or 'the viewer sent no image'}"
        )
    files["thumbnail"] = _described(
        out,
        base / "thumbnail.png",
        base64.b64decode(shot["image_base64"]),
        width=width,
        height=height,
    )

    if step:
        reply = await renderer.call(
            "exportModel", {"request_id": "step", "format": "step-zip"}
        )
        archive = zipfile.ZipFile(
            io.BytesIO(_files(reply, f"{entry.source} STEP")[0][1])
        )
        names = sorted(archive.namelist())
        if names:
            packed = io.BytesIO()
            with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as target:
                for name in names:
                    # A fixed date: the same model gives the same archive.
                    target.writestr(
                        zipfile.ZipInfo(_safe_name(name), (1980, 1, 1, 0, 0, 0)),
                        archive.read(name),
                        zipfile.ZIP_DEFLATED,
                    )
            files["step"] = _described(
                out, base / "step.zip", packed.getvalue(), files=len(names)
            )

    if entry.schema is not None:
        files["paramsSchema"] = _described(
            out, base / "params.schema.json", entry.schema.read_bytes()
        )

    triangles = sum(
        len(mesh["store"][i["hash"]]["data"]["faces"]["triangles"]) // 3
        for i in mesh["partInstances"]
    )
    return {
        "id": entry.id,
        "title": entry.title,
        "source": entry.source,
        "params": entry.params,
        **built,
        "parts": len(mesh["partInstances"]),
        "triangles": triangles,
        "artifacts": files,
    }


def _git(folder: Path, *args: str) -> Optional[str]:
    try:
        done = subprocess.run(
            ["git", "-C", str(folder), *args],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return done.stdout.strip() or None


def foundation_version(python: str) -> Optional[str]:
    code = "import importlib.metadata as m; print(m.version('cadbuildr-foundation'))"
    try:
        done = subprocess.run(
            [python, "-c", code], capture_output=True, text=True, check=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() or None


STORY_PATH = "cadbuildr/story.yaml"


async def manifest_problems(
    manifest: dict[str, Any], folder: Path, out: Path, renderer: Any, log: Any = None
) -> list[str]:
    """What a player would get wrong with this manifest; warnings go to `log`.

    The player (sdk-react `pickArtifactEntry`) plays the first entry when
    `default` names none, so a dropped default fails here instead of silently
    showing another model. The story is checked by the viewer's `checkStory`,
    the story code the player runs: its `entry:` must be a built entry and
    every anchor must name a part of it.
    """
    warn = log or (lambda line: None)
    ids = [e["id"] for e in manifest["entries"]]
    default = manifest.get("default")
    problems = []
    if default is None:
        warn("manifest has no default entry: the first entry plays")
    elif default not in ids:
        problems.append(
            f"manifest default {default!r} names no entry ({', '.join(ids)})"
        )
    story = folder / STORY_PATH
    if not story.is_file():
        return problems
    if not await renderer.supports("checkStory"):
        warn(f"{STORY_PATH} not checked: this viewer build cannot check stories")
        return problems
    parts = {
        e["id"]: [
            {k: p[k] for k in ("id", "name", "path")}
            for p in json.loads((out / e["artifacts"]["mesh"]["url"]).read_text())[
                "partInstances"
            ]
        ]
        for e in manifest["entries"]
    }
    reply = await renderer.call(
        "checkStory", {"text": story.read_text(), "entries": parts, "default": default}
    )
    return problems + [f"{STORY_PATH}: {p}" for p in reply or []]


async def build(
    folder: Path,
    out: Path,
    entries: list[Entry],
    *,
    renderer: Any,
    python: str,
    project: Optional[str] = None,
    commit: Optional[str] = None,
    step: bool = True,
    kernel: Optional[str] = None,
    log: Any = None,
) -> dict[str, Any]:
    """Build every entry into `out` and write `out/manifest.json`; returns the manifest."""
    built = []
    for entry in entries:
        try:
            result = await build_entry(
                entry, folder, out, renderer, python, step=step, kernel=kernel
            )
        except asyncio.TimeoutError as exc:
            raise BuildError(
                f"{entry.source}: the viewer did not answer in time; "
                "give it longer with --timeout SECONDS"
            ) from exc
        built.append(result)
        if log:
            size = sum(a["bytes"] for a in result["artifacts"].values())
            log(
                f"{entry.id}: {result['parts']} parts, {result['triangles']} triangles, {size / 1e6:.2f} MB"
            )
    pin = renderer_pin() or {}
    manifest = {
        "version": MANIFEST_VERSION,
        "project": project
        or artifacts.owner_and_name(hub.git_remote_url(str(folder)))
        or None,
        "commit": commit or _git(folder, "rev-parse", "HEAD"),
        "builtAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "foundation": foundation_version(python),
        "renderer": pin.get("version"),
        "default": built[0]["id"],
        "entries": built,
    }
    problems = await manifest_problems(manifest, folder, out, renderer, log)
    if problems:
        raise BuildError("\n".join(problems))
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def run(
    directory: str,
    files: list[str],
    output: str,
    *,
    schemas: Optional[str] = None,
    python: Optional[str] = None,
    renderer_dir: Optional[str] = None,
    project: Optional[str] = None,
    commit: Optional[str] = None,
    step: bool = True,
    kernel: Optional[str] = None,
    timeout: Optional[float] = None,
) -> dict[str, Any]:
    folder = Path(directory).expanduser().resolve()
    if not folder.is_dir():
        raise BuildError(f"not a folder: {folder}")
    entries = collect_entries(folder, files, schemas)
    out = Path(output).expanduser()
    out = out if out.is_absolute() else folder / out
    interpreter = runner.resolve_python(folder, python)

    async def go() -> dict[str, Any]:
        renderer = Renderer(
            renderer_dir, kernel=kernel, call_timeout=timeout or CALL_TIMEOUT_S
        )
        try:
            return await build(
                folder,
                out.resolve(),
                entries,
                renderer=renderer,
                python=interpreter,
                project=project,
                commit=commit,
                step=step,
                kernel=kernel,
                log=lambda line: print(line, file=sys.stderr),
            )
        finally:
            await renderer.close()

    try:
        return asyncio.run(go())
    except RendererUnavailable as exc:
        raise BuildError(str(exc)) from exc
