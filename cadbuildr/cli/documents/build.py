"""`cadbuildr documents build`: the PDFs a project's template declares.

The template's `documents:` block (resolved by the Hub's own template rules,
`check_project_template`) names what to make:

* `drawings`: one ISO manufacturing drawing sheet per part. The views are the
  Prototype viewer's own hidden-line projections (`exportModel` format
  `drawing`, OCCT HLR), laid out by first- or third-angle projection.
* `assembly_instructions`: a step book. Cover, the parts, the bill of
  materials (the template's `bom` table), then one page per step: the model
  so far in the viewer, the parts the step adds highlighted.

Everything visual comes from the headless Prototype viewer (the one
`cadbuildr mcp` drives); Chromium prints the pages. The PDFs are layer-5
artifacts: written to `--out` and, with `--upload`, stored in the project's
artifact store pinned to the commit they were built from, never committed.

Output folder:

    documents.json                   what was built (version 1, below)
    drawings.pdf, drawings/page-1.png ...
    assembly_instructions.pdf, assembly_instructions/page-1.png ...

    {"version": 1, "project": "cadbuildr/chess", "commit": "<sha>", "revision": "v0.2.0",
     "builtAt": "...", "documents": [{"id": "drawings", "title": "...", "file": "drawings.pdf",
     "pages": 3, "pageImages": ["drawings/page-1.png", ...]}], "problems": []}
"""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from cadbuildr.cli import artifacts, hub
from cadbuildr.cli.artifact_build import BuildError, _files
from cadbuildr.cli.documents import model as m
from cadbuildr.cli.documents import sheets as s
from cadbuildr.cli.mcp import runner
from cadbuildr.cli.mcp.renderer import Renderer, RendererUnavailable

DOCUMENT_IDS = ("drawings", "assembly_instructions")
MANIFEST_VERSION = 1
STEP_SHOT = (1400, 1100)
THUMB = (420, 420)


def _git(folder: Path, *args: str) -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(folder), *args],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.stdout.strip() or None


def revision_of(folder: Path) -> tuple[Optional[str], str, bool]:
    """(commit sha, revision label, dirty). The label is the tag at HEAD, else the short sha."""
    sha = _git(folder, "rev-parse", "HEAD")
    tag = _git(folder, "describe", "--tags", "--exact-match", "HEAD")
    dirty = bool(_git(folder, "status", "--porcelain", "--untracked-files=no"))
    rev = tag or (sha[:7] if sha else "uncommitted")
    return sha, (f"{rev}+dirty" if dirty else rev), dirty


def resolve_template(
    call: Callable[[str, dict[str, Any]], Any], folder: Path
) -> dict[str, Any]:
    """The project's template as the Hub reads it, from the working copy (`check_project_template`)."""

    def text(rel: str) -> Optional[str]:
        path = folder / rel
        return path.read_text() if path.is_file() else None

    reply = (
        call(
            "check_project_template",
            {
                "template_yaml": text(".cadbuildr/template.yaml"),
                "pyproject_toml": text("pyproject.toml"),
            },
        )
        or {}
    )
    template = reply.get("template") if isinstance(reply, dict) else None
    if not isinstance(template, dict):
        raise BuildError(f"check_project_template answered {json.dumps(reply)[:300]}")
    return template


def model_file(ref: dict[str, Any], models: dict[str, Any]) -> str:
    """The Python file a document entry builds: its `file`, or its `model`'s."""
    if ref.get("file"):
        return str(ref["file"])
    name = ref.get("model")
    entry = models.get(name) if name else None
    if isinstance(entry, dict) and entry.get("file"):
        return str(entry["file"])
    raise BuildError(
        f"{ref}: names no file and no model of the template ({', '.join(models) or 'none'})"
    )


async def show_file(renderer: Any, folder: Path, rel: str, python: str) -> None:
    path = (folder / rel).resolve()
    if not path.is_file():
        raise BuildError(f"{rel}: no such file in {folder}")
    value = await runner.run_file(folder, path, python)
    if not value.get("ok"):
        detail = f"\n{value['diagnosis']}" if value.get("diagnosis") else ""
        raise BuildError(f"{rel}: {value.get('error') or 'the run failed'}{detail}")
    if value.get("dag") is None:
        raise BuildError(f"{rel} ran but did not call show()")
    shown = await renderer.call("show", {"dag": value["dag"]})
    errors = [
        *([shown["error"]] if shown.get("error") else []),
        *(shown.get("processing_errors") or []),
    ]
    if errors:
        raise BuildError(f"{rel}: the kernel reported {json.dumps(errors)[:1500]}")


async def shot(
    renderer: Any, request_id: str, size: tuple[int, int], **extra: Any
) -> bytes:
    reply = await renderer.call(
        "screenshot",
        {
            "request_id": request_id,
            "target": "viewer",
            "view": "iso",
            "width": size[0],
            "height": size[1],
            "grid": False,
            "wait_for_paint": True,
            "background": "#ffffff",
            **{k: v for k, v in extra.items() if v is not None},
        },
    )
    if reply.get("error") or not reply.get("image_base64"):
        raise BuildError(
            f"screenshot {request_id}: {reply.get('error') or 'the viewer sent no image'}"
        )
    return base64.b64decode(reply["image_base64"])


# ── drawings ──────────────────────────────────────────────────────────


async def drawing_views(
    renderer: Any, part_filter: Optional[str], rel: str
) -> tuple[str, dict[str, Any]]:
    """(part name, its views) from the viewer's `drawing` export of what is shown."""
    reply = await renderer.call(
        "exportModel",
        # Only the named part goes to the kernel: hidden-line views of a whole assembly are slow.
        {"request_id": "drawing", "format": "drawing", **({"parts": part_filter} if part_filter else {})}
    )
    payload = json.loads(_files(reply, f"{rel} drawing")[0][1])
    parts: dict[str, Any] = payload.get("parts") or {}
    if payload.get("processingErrors"):
        raise BuildError(
            f"{rel}: projection failed: {json.dumps(payload['processingErrors'])[:800]}"
        )
    if part_filter:
        chosen = [n for n in parts if m.part_matches(n, [part_filter])]
        if not chosen:
            raise BuildError(
                f"{rel}: no part named {part_filter!r} (parts: {', '.join(list(parts)[:20])})"
            )
        name = chosen[0]
    elif len(parts) == 1:
        name = next(iter(parts))
    else:
        raise BuildError(
            f"{rel} shows {len(parts)} parts; say which one with `part:` (parts: {', '.join(list(parts)[:20])})"
        )
    return name, parts[name]


async def build_drawings(
    renderer: Any,
    folder: Path,
    python: str,
    spec: dict[str, Any],
    models: dict[str, Any],
    ctx: dict[str, Any],
    log: Callable[[str], None],
) -> tuple[list[str], dict[str, tuple[float, float]]]:
    """One SVG sheet section per part; returns (sections, paper sizes used)."""
    entries = list(spec.get("parts") or [])
    if not entries:
        raise BuildError("documents.drawings lists no parts")
    sections: list[str] = []
    sizes: dict[str, tuple[float, float]] = {}
    for i, entry in enumerate(entries, start=1):
        rel = model_file(entry, models)
        await show_file(renderer, folder, rel, python)
        name, views = await drawing_views(renderer, entry.get("part"), rel)
        wanted = [
            v
            for v in (
                entry.get("views")
                or spec.get("views")
                or ["front", "top", "left", "iso"]
            )
        ]
        boxes = {
            v: tuple(views["views"][v]["box"])
            for v in wanted
            if v in (views.get("views") or {}) and views["views"][v].get("box")
        }
        if "front" not in boxes:
            raise BuildError(f"{rel}: the front view of {name} came out empty")
        size_name = entry.get("sheet") or spec.get("sheet") or "A3"
        width, height = m.SHEET_SIZES[size_name]
        if size_name == "A4":
            width, height = height, width  # ISO 5457: A4 is used upright
        sizes[size_name] = (width, height)
        projection = spec.get("projection") or "first-angle"
        # The views fit in the drawing area above the revision and title blocks.
        area = (20 + 5, 10 + 5, width - 30 - 10, height - 20 - 10)
        reserved = s.TITLE_H + s.REV_ROW * 2 + 4
        notes = drawing_notes(entry, spec)
        if area[2] - s.TITLE_W < 110:
            reserved += 3.5 + s.NOTES_LINE * len(notes) + 6
        # Room above and left of the views for the overall dimensions (8 mm off, plus text).
        region = (area[0] + 6, area[1] + 16, area[2] - 10, area[3] - reserved - 20)
        scale_name, factor, placed = m.place_views(
            boxes, projection, region, entry.get("scale") or spec.get("scale")
        )
        title = entry.get("title") or m.label(name)
        tb = s.TitleBlock(
            title=title,
            part_number=entry.get("part_number") or "",
            revision=ctx["revision"],
            date=ctx["date"],
            sheet=f"{i}/{len(entries)}",
            owner=spec.get("owner") or ctx["owner"],
            created_by=spec.get("drawn_by") or "cadbuildr documents build",
            material=entry.get("material") or "",
            finish=entry.get("finish") or "",
            tolerance=entry.get("tolerance") or spec.get("tolerance") or "ISO 2768-mK",
            scale=scale_name,
            projection=projection,
            mass=m.mass_text(
                views.get("volume"),
                entry.get("material") or "",
                entry.get("density"),
                entry.get("mass_g"),
            ),
        )
        revisions = [
            s.Revision(
                ctx["revision"],
                f"Built from {rel}",
                ctx["date"],
                (ctx["commit"] or "uncommitted")[:12],
            )
        ]
        svg = s.drawing_sheet(
            s.DrawingSheet(
                width, height, views["views"], placed, factor, tb, revisions, notes
            )
        )
        sections.append(s.drawing_section(svg, size_name))
        log(
            f"drawings: {title} ({name}) on {size_name} at {scale_name}, views {', '.join(boxes)}"
        )
    return sections, sizes


def drawing_notes(entry: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    tol = entry.get("tolerance") or spec.get("tolerance") or "ISO 2768-mK"
    notes = [
        "Dimensions in millimetres. Do not scale the drawing.",
        f"General tolerances {tol} unless stated.",
        "Features not dimensioned are defined by the 3D model (STEP) at the same revision (ISO 16792).",
        "Break sharp edges 0.2-0.5 mm unless stated.",
    ]
    return notes


# ── assembly instructions ─────────────────────────────────────────────


def bom_rows(folder: Path, template: dict[str, Any]) -> list[dict[str, str]]:
    """The template's `bom` table, when the project has one."""
    tables = template.get("tables") or {}
    table = tables.get("bom") if isinstance(tables, dict) else None
    path = (table or {}).get("path") if isinstance(table, dict) else None
    if not path or not (folder / path).is_file():
        return []
    return m.read_bom((folder / path).read_text())


async def build_instructions(
    renderer: Any,
    folder: Path,
    python: str,
    spec: dict[str, Any],
    template: dict[str, Any],
    ctx: dict[str, Any],
    log: Callable[[str], None],
    problems: list[str],
) -> list[str]:
    models = template.get("models") or {}
    rel = model_file(spec, models)
    await show_file(renderer, folder, rel, python)
    reply = await renderer.call(
        "exportModel", {"request_id": "parts", "format": "json"}
    )
    meshed = json.loads(_files(reply, f"{rel} mesh")[0][1])
    parts = m.parts_from_mesh(meshed.get("parts") or [])
    if not parts:
        raise BuildError(f"{rel}: the model has no part")
    steps = m.resolve_steps(spec.get("steps"), parts, problems)
    title = spec.get("title") or "Assembly instructions"
    project_title = ctx["project_title"]

    hero = await shot(renderer, "cover", STEP_SHOT)
    thumbs: dict[str, bytes] = {}
    all_kinds = m.kinds(p.name for p in parts)
    first = {}
    for p in parts:
        first.setdefault(m.stem(p.name), p.name)
    for kind, _ in all_kinds:
        # One of the kind, framed on its own (the callout says how many).
        thumbs[kind] = await shot(
            renderer, f"thumb-{kind}", THUMB, show_parts=[first[kind]], fit_parts=True
        )
    sections = [
        s.book_cover(
            title,
            project_title,
            hero,
            [
                f"{len(steps)} steps · {len(parts)} parts · {len(all_kinds)} kinds of part",
                f"Revision {ctx['revision']} · {ctx['date']}",
                f"Built from {rel} at commit {(ctx['commit'] or 'uncommitted')[:12]} by cadbuildr documents build",
            ],
        )
    ]
    per_page = 12
    for start in range(0, len(all_kinds), per_page):
        chunk = all_kinds[start : start + per_page]
        heading = "Parts" if start == 0 else "Parts (continued)"
        sections.append(
            s.book_parts(heading, [s.tile(thumbs[k], q, m.label(k)) for k, q in chunk])
        )
    rows = bom_rows(folder, template)
    for start in range(0, len(rows), 28):
        heading = "Bill of materials" if start == 0 else "Bill of materials (continued)"
        sections.append(s.book_bom(heading, rows[start : start + 28]))
    for step in steps:
        image = await shot(
            renderer,
            f"step-{step.number}",
            STEP_SHOT,
            show_parts=step.shown,
            highlight_parts=step.added,
        )
        callout = [s.tile(thumbs.get(k), q, m.label(k)) for k, q in step.counts]
        sections.append(s.book_step(step.number, step.title, image, callout, step.note))
        log(
            f"assembly_instructions: step {step.number} {step.title} (+{len(step.added)} parts)"
        )
    return s.number_book(sections, title, ctx["revision"])


# ── orchestration ─────────────────────────────────────────────────────


async def build(
    folder: Path,
    out: Path,
    template: dict[str, Any],
    *,
    renderer: Any,
    python: str,
    only: Optional[str] = None,
    project: Optional[str] = None,
    log: Callable[[str], None] = lambda line: None,
) -> dict[str, Any]:
    documents = template.get("documents") or {}
    wanted = [d for d in DOCUMENT_IDS if documents.get(d) and (only in (None, d))]
    if not wanted:
        declared = ", ".join(d for d in DOCUMENT_IDS if documents.get(d)) or "none"
        raise BuildError(
            f"nothing to build: the template declares {declared}"
            + (f" (asked for {only})" if only else "")
            + ". Add a `documents:` block to .cadbuildr/template.yaml."
        )
    commit, revision, dirty = revision_of(folder)
    owner_name = (
        project
        or artifacts.owner_and_name(hub.git_remote_url(str(folder)))
        or folder.name
    )
    ctx = {
        "commit": commit,
        "revision": revision,
        "dirty": dirty,
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "owner": owner_name.split("/", 1)[0],
        "project_title": owner_name,
    }
    out.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    built = []
    for doc in wanted:
        spec = documents[doc]
        if doc == "drawings":
            sections, sizes = await build_drawings(
                renderer, folder, python, spec, template.get("models") or {}, ctx, log
            )
        else:
            sections = await build_instructions(
                renderer, folder, python, spec, template, ctx, log, problems
            )
            sizes = {}
        title = spec.get("title") or m.label(doc)
        pdf, pages = await renderer.print_document(
            s.document_html(title, sections, sizes)
        )
        (out / f"{doc}.pdf").write_bytes(pdf)
        page_dir = out / doc
        page_dir.mkdir(exist_ok=True)
        for old in page_dir.glob("page-*.png"):
            old.unlink()
        images = []
        for n, png in enumerate(pages, start=1):
            (page_dir / f"page-{n}.png").write_bytes(png)
            images.append(f"{doc}/page-{n}.png")
        built.append(
            {
                "id": doc,
                "title": title,
                "file": f"{doc}.pdf",
                "pages": len(pages),
                "pageImages": images,
            }
        )
        log(
            f"{doc}: {len(pages)} pages, {len(pdf) / 1e6:.2f} MB → {out / f'{doc}.pdf'}"
        )
    manifest = {
        "version": MANIFEST_VERSION,
        "project": owner_name,
        "commit": commit,
        "revision": revision,
        "dirty": dirty,
        "builtAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "documents": built,
        "problems": problems,
    }
    (out / "documents.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest


def upload(
    call: Callable[[str, dict[str, Any]], Any],
    repository_id: str,
    out: Path,
    manifest: dict[str, Any],
    session: Any = None,
) -> list[dict[str, Any]]:
    """Store each PDF and its page pictures, pinned to the manifest's commit."""
    if manifest.get("dirty") or not manifest.get("commit"):
        raise BuildError(
            "the working copy has uncommitted changes (or no commit): a document stored on the Hub "
            "is pinned to a commit, so commit first, then build and upload again"
        )
    extra = {"session": session} if session is not None else {}
    results = []
    for doc in manifest["documents"]:
        result = artifacts.upload(
            call,
            repository_id,
            out / doc["file"],
            kind="pdf",
            content_type="application/pdf",
            commit_sha=manifest["commit"],
            title=f"{doc['title']} ({manifest['revision']})",
            links=[f"document={doc['id']}"],
            category="documents",
            **extra,
        )
        results.append({"file": doc["file"], **result})
        for n, rel in enumerate(doc["pageImages"], start=1):
            page = artifacts.upload(
                call,
                repository_id,
                out / rel,
                kind="screenshot",
                content_type="image/png",
                commit_sha=manifest["commit"],
                title=f"{doc['title']}, page {n}",
                links=[f"document-page={doc['id']}/{n}"],
                category="documents",
                filename=f"{doc['id']}-page-{n}.png",
                **extra,
            )
            results.append({"file": rel, **page})
    return results


def run(
    directory: str,
    output: str,
    *,
    call: Callable[[str, dict[str, Any]], Any],
    only: Optional[str] = None,
    python: Optional[str] = None,
    renderer_dir: Optional[str] = None,
    project: Optional[str] = None,
    template_json: Optional[str] = None,
) -> dict[str, Any]:
    folder = Path(directory).expanduser().resolve()
    if not folder.is_dir():
        raise BuildError(f"not a folder: {folder}")
    if template_json:
        loaded = json.loads(Path(template_json).read_text())
        template = loaded.get("template", loaded)
    else:
        template = resolve_template(call, folder)
    for problem in template.get("problems") or []:
        print(f"template: {problem}", file=sys.stderr)
    out = Path(output).expanduser()
    out = (out if out.is_absolute() else folder / out).resolve()
    interpreter = runner.resolve_python(folder, python)

    async def go() -> dict[str, Any]:
        renderer = Renderer(renderer_dir)
        try:
            return await build(
                folder,
                out,
                template,
                renderer=renderer,
                python=interpreter,
                only=only,
                project=project,
                log=lambda line: print(line, file=sys.stderr),
            )
        finally:
            await renderer.close()

    try:
        manifest = asyncio.run(go())
    except RendererUnavailable as exc:
        raise BuildError(str(exc)) from exc
    except asyncio.TimeoutError as exc:
        raise BuildError("the viewer did not answer in time") from exc
    manifest["out"] = str(out)
    return manifest
