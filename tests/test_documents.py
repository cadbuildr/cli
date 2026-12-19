"""`cadbuildr documents build`: step grouping, sheet layout and
the build flow against a fake viewer (the real one is exercised by the demo)."""

from __future__ import annotations

import asyncio
import base64
import json
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from cadbuildr.cli.documents import build as b
from cadbuildr.cli.documents import model as m
from cadbuildr.cli.documents import sheets as s

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def tf(z: float) -> list[float]:
    return [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, z, 1]


def test_part_matches_is_separator_aware():
    assert m.part_matches("pawn_3", ["pawn"])
    assert m.part_matches("Pawn_3", ["PAWN"])
    assert not m.part_matches("pawn_10", ["pawn_1"])
    assert m.part_matches("pawn_1", ["pawn_1"])
    assert not m.part_matches("pawnshop", ["pawn"])


def test_stem_and_label():
    assert m.stem("inlay_tile_12") == "inlay_tile"
    assert m.stem("leg-4") == "leg"
    assert m.stem("board_frame") == "board_frame"
    assert m.label("inlay_tile") == "Inlay tile"


def test_auto_steps_go_bottom_up():
    parts = m.parts_from_mesh(
        [
            {"name": "pawn_1", "tf": tf(339)},
            {"name": "leg_1", "tf": tf(0)},
            {"name": "table_top", "tf": tf(300)},
            {"name": "leg_2", "tf": tf(0)},
            {"name": "pawn_2", "tf": tf(339)},
        ]
    )
    steps = m.resolve_steps("auto", parts)
    assert [st.title for st in steps] == ["Leg", "Table top", "Pawn"]
    assert steps[0].counts == [("leg", 2)]
    assert steps[-1].shown == ["leg_1", "leg_2", "table_top", "pawn_1", "pawn_2"]


def test_explicit_steps_and_leftovers():
    parts = m.parts_from_mesh(
        [
            {"name": n, "tf": tf(0)}
            for n in ["leg_1", "leg_2", "top", "king_1", "pawn_1"]
        ]
    )
    problems: list[str] = []
    steps = m.resolve_steps(
        [
            {"title": "Legs", "parts": ["leg"]},
            {"parts": ["rook"]},
            {"title": "Top", "parts": ["top"], "note": "Glue it"},
        ],
        parts,
        problems,
    )
    assert [st.title for st in steps] == ["Legs", "Top", "King, Pawn"]
    assert steps[1].note == "Glue it"
    assert steps[1].number == 2
    assert problems and "rook" in problems[0]


def test_place_views_first_and_third_angle():
    boxes = {
        "front": (0, -50, 100, 50),
        "top": (0, -30, 100, 30),
        "left": (0, -50, 30, 50),
        "iso": (0, -80, 110, 80),
    }
    region = (0, 0, 380, 200)
    name, factor, placed = m.place_views(boxes, "first-angle", region)
    at = {p.name: p for p in placed}
    assert name in dict(m.ISO_SCALES)
    assert at["top"].y > at["front"].y  # first angle: top view below
    assert at["left"].x > at["front"].x  # view from the left on the right
    assert at["iso"].x > at["front"].x and at["iso"].y < at["front"].y
    for p in placed:
        assert (
            p.x >= 0
            and p.y >= 0
            and p.x + p.w <= 380 + 1e-6
            and p.y + p.h <= 200 + 1e-6
        )
    _, _, third = m.place_views(boxes, "third-angle", region)
    at3 = {p.name: p for p in third}
    assert at3["top"].y < at3["front"].y and at3["left"].x < at3["front"].x


def test_place_views_picks_largest_fitting_iso_scale():
    boxes = {"front": (0, -10, 25, 10)}
    name, factor, _ = m.place_views(boxes, "first-angle", (0, 0, 400, 200))
    assert name == "10:1"
    name, _, _ = m.place_views(
        {"front": (0, -500, 2100, 500)}, "first-angle", (0, 0, 400, 200)
    )
    assert name == "1:10"
    name, factor, _ = m.place_views(boxes, "first-angle", (0, 0, 400, 200), "1:1")
    assert (name, factor) == ("1:1", 1.0)


def test_read_bom():
    rows = m.read_bom("part_number,description,quantity\nCHS-1,LEG,4\n,,\n")
    assert rows == [{"part_number": "CHS-1", "description": "LEG", "quantity": "4"}]


def sheet_svg(projection: str = "first-angle") -> str:
    views = {
        "front": {
            "visible": ["M0 0 L100 0 L100 -50 L0 -50 Z"],
            "hidden": ["M10 0 L10 -50"],
            "box": [0, -50, 100, 50],
        },
        "top": {"visible": ["M0 0 L100 0"], "hidden": [], "box": [0, -30, 100, 30]},
    }
    _, factor, placed = m.place_views(
        {k: tuple(v["box"]) for k, v in views.items()}, projection, (30, 20, 360, 180)
    )
    tb = s.TitleBlock(
        title="King & queen <test>",
        part_number="CHS-301",
        revision="v0.2.0",
        date="2026-12-16",
        sheet="1/2",
        owner="cadbuildr",
        projection=projection,
    )
    return s.drawing_sheet(
        s.DrawingSheet(
            420,
            297,
            views,
            placed,
            factor,
            tb,
            [s.Revision("v0.2.0", "Built", "2026-12-16", "abc")],
            ["Note one"],
        )
    )


@pytest.mark.parametrize("projection", ["first-angle", "third-angle"])
def test_drawing_sheet_is_valid_svg_with_title_block(projection: str):
    svg = sheet_svg(projection)
    root = ET.fromstring(svg)
    assert root.get("viewBox") == "0 0 420 297"
    text = "".join(root.itertext())
    for field in (
        "Identification number",
        "CHS-301",
        "v0.2.0",
        "Scale",
        "ISO 2768-mK",
        "King & queen <test>",
        "NOTES",
    ):
        assert field in text
    assert "stroke-dasharray" in svg  # hidden lines dashed (ISO 128)


def test_projection_symbol_sides():
    first = s.projection_symbol(0, 0, "first-angle")
    third = s.projection_symbol(0, 0, "third-angle")
    cx = lambda svg: float(svg.split('cx="')[1].split('"')[0])  # noqa: E731
    assert cx(first) > cx(third)  # circles right of the cone in first angle


class FakeRenderer:
    """Answers like window.__cadbuildrHeadless, records the screenshots asked for."""

    def __init__(self, parts: list[dict[str, Any]], drawing: dict[str, Any]):
        self.parts = parts
        self.drawing = drawing
        self.shots: list[dict[str, Any]] = []
        self.printed: list[str] = []

    async def call(self, method: str, payload: Any = None) -> Any:
        if method == "show":
            return {"ok": True}
        if method == "exportModel":
            if payload["format"] == "drawing":
                data = {"format": "cadbuildr.drawing-views/1", "parts": self.drawing}
            else:
                data = {"parts": self.parts}
            return {
                "files": [
                    {
                        "name": "x.json",
                        "base64": base64.b64encode(json.dumps(data).encode()).decode(),
                    }
                ]
            }
        if method == "screenshot":
            self.shots.append(payload)
            return {"image_base64": base64.b64encode(PNG).decode()}
        raise AssertionError(method)

    async def print_document(self, html: str) -> tuple[bytes, list[bytes]]:
        self.printed.append(html)
        return b"%PDF-1.7 fake", [PNG] * html.count('<section class="sheet')


def test_build_both_documents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "views").mkdir()
    for f in ("king.py", "all.py"):
        (tmp_path / "views" / f).write_text("show()")
    (tmp_path / "bom.csv").write_text("part_number,description,quantity\nCHS-1,LEG,2\n")

    async def run_file(folder: Path, file: Path, python: str) -> dict[str, Any]:
        return {"ok": True, "dag": {"file": file.name}}

    monkeypatch.setattr(b.runner, "run_file", run_file)
    view = {"visible": ["M0 0 L10 0"], "hidden": [], "box": [0, -40, 30, 40]}
    drawing = {
        "king_1": {
            "units": "mm",
            "size": [30, 30, 40],
            "views": {v: view for v in ("front", "top", "left", "iso")},
        }
    }
    parts = [
        {"name": n, "tf": tf(z)}
        for n, z in [("leg_1", 0), ("leg_2", 0), ("top", 300), ("king_1", 339)]
    ]
    renderer = FakeRenderer(parts, drawing)
    template = {
        "models": {"king": {"file": "views/king.py"}, "all": {"file": "views/all.py"}},
        "tables": {"bom": {"path": "bom.csv"}},
        "documents": {
            "drawings": {
                "title": "Drawings",
                "sheet": "A3",
                "projection": "first-angle",
                "parts": [
                    {"model": "king", "part_number": "CHS-301", "material": "PLA"}
                ],
            },
            "assembly_instructions": {
                "title": "How to build",
                "model": "all",
                "steps": [{"title": "Legs", "parts": ["leg"]}, {"parts": ["top"]}],
            },
        },
    }
    manifest = asyncio.run(
        b.build(
            tmp_path,
            tmp_path / "out",
            template,
            renderer=renderer,
            python="python",
            project="ada/chess",
        )
    )
    ids = [d["id"] for d in manifest["documents"]]
    assert ids == ["drawings", "assembly_instructions"]
    book = manifest["documents"][1]
    # cover, parts, BOM, 3 steps (the king lands in a last step of its own)
    assert book["pages"] == 6
    assert (tmp_path / "out" / "assembly_instructions" / "page-6.png").is_file()
    assert (
        json.loads((tmp_path / "out" / "documents.json").read_text())["project"]
        == "ada/chess"
    )
    step_shots = [p for p in renderer.shots if p["request_id"].startswith("step-")]
    assert step_shots[0]["show_parts"] == ["leg_1", "leg_2"] and step_shots[0][
        "highlight_parts"
    ] == ["leg_1", "leg_2"]
    assert step_shots[1]["show_parts"] == ["leg_1", "leg_2", "top"] and step_shots[1][
        "highlight_parts"
    ] == ["top"]
    thumbs = [p for p in renderer.shots if p["request_id"].startswith("thumb-")]
    assert all(p["fit_parts"] and len(p["show_parts"]) == 1 for p in thumbs)
    assert "CHS-301" in renderer.printed[0] and "@page A3" in renderer.printed[0]
    assert "LEG" in renderer.printed[1]


def test_build_refuses_when_nothing_declared(tmp_path: Path):
    with pytest.raises(b.BuildError, match="nothing to build"):
        asyncio.run(
            b.build(
                tmp_path,
                tmp_path / "out",
                {"documents": None},
                renderer=None,
                python="python",
            )
        )


def test_upload_needs_a_clean_commit(tmp_path: Path):
    with pytest.raises(b.BuildError, match="uncommitted"):
        b.upload(
            lambda *_: None,
            "repo",
            tmp_path,
            {"dirty": True, "commit": "abc", "documents": []},
        )


def test_upload_pins_pdf_and_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    calls: list[dict[str, Any]] = []

    def fake_upload(call, repo, path, **kw):
        calls.append({"path": path.name, **kw})
        return {"sha256": "x"}

    monkeypatch.setattr(b.artifacts, "upload", fake_upload)
    manifest = {
        "dirty": False,
        "commit": "a" * 40,
        "revision": "v1",
        "documents": [
            {
                "id": "drawings",
                "title": "Drawings",
                "file": "drawings.pdf",
                "pageImages": ["drawings/page-1.png"],
            }
        ],
    }
    b.upload(lambda *_: None, "repo", tmp_path, manifest)
    assert (
        calls[0]["kind"] == "pdf"
        and calls[0]["links"] == ["document=drawings"]
        and calls[0]["commit_sha"] == "a" * 40
    )
    assert calls[1]["kind"] == "screenshot" and calls[1]["links"] == [
        "document-page=drawings/1"
    ]


def test_mass_from_volume_and_material():
    # 10 cm³ of steel: 78.5 g; a given density wins; an unknown material is "—".
    assert m.density_for("4140 QT, ground") == 7.85
    assert m.density_for("321 stainless sheet 0.5 mm") == 7.93
    assert m.density_for("Birch plywood 15 mm") == 0.68
    assert m.density_for("AISI 304") == 7.93
    assert m.density_for("Unobtainium") is None
    assert m.mass_text(10_000, "4140 QT") == "78 g"
    assert m.mass_text(10_000, "Unobtainium") == "—"
    assert m.mass_text(10_000, "Unobtainium", density=2.0) == "20 g"
    assert m.mass_text(2_000_000, "Oak") == "1.50 kg"
    assert m.mass_text(1_000, "PLA") == "1.2 g"
    assert m.mass_text(None, "Oak") == "—"
    assert m.mass_text(None, "", mass_g=250) == "250 g"
