"""The two standard page templates of the project documents.

* A manufacturing drawing sheet (ISO 5457 frame and grid, ISO 7200 title
  block, revision block, ISO 128 lines, ISO 5456-2 projection symbol), one
  per part, as SVG in millimetres.
* An assembly step book page (cover, parts, bill of materials, one step per
  page), A4 portrait, as HTML.

Every page is a `<section class="sheet">` of its exact paper size: Chromium
prints the document to a vector PDF and photographs each section for the
Hub's page viewer. Projects never bring their own layout: what varies is
what the template declares (sheet, projection, part number, material…).
"""

from __future__ import annotations

import base64
import html
import math
from dataclasses import dataclass, field
from typing import Any, Optional

from cadbuildr.cli.documents.model import Placed, fmt_mm, label

FONT = "'DejaVu Sans', 'Liberation Sans', Arial, Helvetica, sans-serif"
INK = "#000"
HIGHLIGHT = "#f08c00"  # the viewer's CAPTURE_HIGHLIGHT_COLOR
LINE_VISIBLE = 0.5  # ISO 128-20 type 01.2 (continuous wide), 0.5 mm group
LINE_HIDDEN = 0.25  # type 02.1 (dashed narrow)
LINE_THIN = 0.25  # dimension, extension and frame-detail lines
FRAME = 0.7  # ISO 5457 drawing frame


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


# ── drawing sheet ─────────────────────────────────────────────────────


@dataclass
class TitleBlock:
    """ISO 7200 fields. Empty strings print as empty cells, never invented values."""

    title: str
    part_number: str
    revision: str  # git tag, else short commit sha
    date: str  # date of issue, ISO 8601
    sheet: str  # "2/5"
    owner: str
    document_type: str = "Manufacturing drawing"
    status: str = "Released for review"
    created_by: str = "cadbuildr documents build"
    approved_by: str = ""
    material: str = ""
    finish: str = ""
    tolerance: str = "ISO 2768-mK"
    scale: str = "1:1"
    projection: str = "first-angle"
    mass: str = ""


@dataclass
class Revision:
    rev: str
    description: str
    date: str
    commit: str


def projection_symbol(x: float, y: float, projection: str, size: float = 7.0) -> str:
    """ISO 5456-2 symbol: the truncated cone (narrow end left) and its end view.

    First angle puts the circles to the right of the cone, third angle to the left.
    """
    h = size
    d_small, d_large = h * 0.5, h
    cone_w = h * 1.2
    gap = h * 0.35
    first = projection != "third-angle"
    cone_x = x if first else x + d_large + gap
    circle_cx = (x + cone_w + gap + d_large / 2) if first else (x + d_large / 2)
    cy = y + h / 2
    cone = (
        f"M{cone_x:.3f},{cy - d_small / 2:.3f} L{cone_x + cone_w:.3f},{cy - d_large / 2:.3f} "
        f"L{cone_x + cone_w:.3f},{cy + d_large / 2:.3f} L{cone_x:.3f},{cy + d_small / 2:.3f} Z"
    )
    axis_x0 = min(cone_x, circle_cx - d_large / 2) - 1
    axis_x1 = max(cone_x + cone_w, circle_cx + d_large / 2) + 1
    return (
        f'<g fill="none" stroke="{INK}" stroke-width="0.35">'
        f'<path d="{cone}"/>'
        f'<circle cx="{circle_cx:.3f}" cy="{cy:.3f}" r="{d_large / 2:.3f}"/>'
        f'<circle cx="{circle_cx:.3f}" cy="{cy:.3f}" r="{d_small / 2:.3f}"/>'
        f'<line x1="{axis_x0:.3f}" y1="{cy:.3f}" x2="{axis_x1:.3f}" y2="{cy:.3f}" '
        f'stroke-width="0.18" stroke-dasharray="4 0.8 0.5 0.8"/>'
        "</g>"
    )


def _fit(value: str, size: float, room: float) -> str:
    """Squeeze a value into its cell only when it would overflow it."""
    estimate = len(value) * size * 0.62
    return (
        f' textLength="{room:.2f}" lengthAdjust="spacingAndGlyphs"'
        if estimate > room
        else ""
    )


def _cell(
    x: float, y: float, w: float, h: float, name: str, value: str, big: bool = False
) -> str:
    size = 4.2 if big else 2.8
    return (
        f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}" fill="none" stroke="{INK}" stroke-width="{LINE_THIN}"/>'
        f'<text x="{x + 1:.2f}" y="{y + 2.4:.2f}" font-size="1.8" fill="#333">{esc(name)}</text>'
        f'<text x="{x + 1.2:.2f}" y="{y + h - 1.6:.2f}" font-size="{size}" '
        f"{_fit(value, size, w - 2.4)}>{esc(value)}</text>"
        if value
        else f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{h:.2f}" fill="none" stroke="{INK}" stroke-width="{LINE_THIN}"/>'
        f'<text x="{x + 1:.2f}" y="{y + 2.4:.2f}" font-size="1.8" fill="#333">{esc(name)}</text>'
    )


TITLE_W = 180.0
ROW_H = 8.0
TITLE_H = 6 * ROW_H


def title_block(x: float, y: float, t: TitleBlock) -> str:
    """ISO 7200: 180 mm wide, at the bottom right of the drawing area.

    Identification zone (bottom row): identification number, revision, date of
    issue, sheet; above it the title, legal owner and the other data fields.
    """
    w = TITLE_W
    r = [y + i * ROW_H for i in range(6)]
    parts = [
        _cell(x, r[0], 90, ROW_H, "Material", t.material),
        _cell(x + 90, r[0], 90, ROW_H, "Finish", t.finish),
        _cell(x, r[1], 54, ROW_H, "General tolerances", t.tolerance),
        _cell(x + 54, r[1], 27, ROW_H, "Scale", t.scale),
        _cell(x + 81, r[1], 27, ROW_H, "Units", "mm"),
        _cell(x + 108, r[1], 36, ROW_H, "Mass", t.mass),
        _cell(x + 144, r[1], 36, ROW_H, "Projection", ""),
        projection_symbol(x + 158, r[1] + 2.8, t.projection, 4.6),
        _cell(x, r[2], 60, ROW_H, "Created by", t.created_by),
        _cell(x + 60, r[2], 60, ROW_H, "Approved by", t.approved_by),
        _cell(x + 120, r[2], 60, ROW_H, "Document type", t.document_type),
        _cell(x, r[3], 60, ROW_H, "Legal owner", t.owner),
        _cell(x, r[4], 60, ROW_H, "Document status", t.status),
        _cell(x + 60, r[3], 120, 2 * ROW_H, "Title", t.title, big=True),
        _cell(x, r[5], 70, ROW_H, "Identification number", t.part_number, big=True),
        _cell(x + 70, r[5], 40, ROW_H, "Revision", t.revision),
        _cell(x + 110, r[5], 40, ROW_H, "Date of issue", t.date),
        _cell(x + 150, r[5], 30, ROW_H, "Sheet", t.sheet),
        f'<rect x="{x:.2f}" y="{y:.2f}" width="{w:.2f}" height="{TITLE_H:.2f}" fill="none" stroke="{INK}" stroke-width="{FRAME}"/>',
    ]
    return "".join(parts)


REV_ROW = 6.0


def revision_block(x: float, y: float, revisions: list[Revision]) -> tuple[str, float]:
    """Revision table above the title block; returns (svg, height)."""
    cols = [("Rev", 22.0), ("Description", 80.0), ("Date", 26.0), ("Commit", 52.0)]
    rows = [[r.rev, r.description, r.date, r.commit] for r in revisions]
    h = REV_ROW * (len(rows) + 1)
    out = [
        f'<rect x="{x:.2f}" y="{y:.2f}" width="{TITLE_W:.2f}" height="{h:.2f}" fill="none" stroke="{INK}" stroke-width="0.5"/>'
    ]
    cx = x
    for i, (name, cw) in enumerate(cols):
        out.append(
            f'<text x="{cx + 1:.2f}" y="{y + 4.2:.2f}" font-size="2.5" font-weight="bold">{esc(name)}</text>'
        )
        for j, row in enumerate(rows):
            out.append(
                f'<text x="{cx + 1:.2f}" y="{y + REV_ROW * (j + 1) + 4.2:.2f}" font-size="2.5">{esc(row[i])}</text>'
            )
        if i:
            out.append(
                f'<line x1="{cx:.2f}" y1="{y:.2f}" x2="{cx:.2f}" y2="{y + h:.2f}" stroke="{INK}" stroke-width="{LINE_THIN}"/>'
            )
        cx += cw
    for j in range(1, len(rows) + 1):
        out.append(
            f'<line x1="{x:.2f}" y1="{y + REV_ROW * j:.2f}" x2="{x + TITLE_W:.2f}" y2="{y + REV_ROW * j:.2f}" stroke="{INK}" stroke-width="{LINE_THIN}"/>'
        )
    return "".join(out), h


def frame(width: float, height: float) -> tuple[str, tuple[float, float, float, float]]:
    """ISO 5457: 20 mm filing margin left, 10 mm elsewhere, a 5 mm grid
    reference band inside the frame (letters down, numbers across, fields
    about 50 mm), centring marks. Returns (svg, drawing area x, y, w, h)."""
    left, other, band = 20.0, 10.0, 5.0
    fx, fy, fw, fh = left, other, width - left - other, height - 2 * other
    ix, iy, iw, ih = fx + band, fy + band, fw - 2 * band, fh - 2 * band
    out = [
        f'<rect x="{fx}" y="{fy}" width="{fw}" height="{fh}" fill="none" stroke="{INK}" stroke-width="{FRAME}"/>',
        f'<rect x="{ix}" y="{iy}" width="{iw}" height="{ih}" fill="none" stroke="{INK}" stroke-width="0.35"/>',
    ]
    nx = max(
        2, 2 * round(fw / 100)
    )  # even counts, so a field boundary meets each centring mark
    ny = max(2, 2 * round(fh / 100))
    for i in range(nx):
        x0 = fx + fw * i / nx
        if i:
            for y0, y1 in ((fy, iy), (iy + ih, fy + fh)):
                out.append(
                    f'<line x1="{x0:.2f}" y1="{y0:.2f}" x2="{x0:.2f}" y2="{y1:.2f}" stroke="{INK}" stroke-width="0.35"/>'
                )
        mid = fx + fw * (i + 0.5) / nx
        for ty in (fy + 3.6, fy + fh - 1.4):
            out.append(
                f'<text x="{mid:.2f}" y="{ty:.2f}" font-size="3" text-anchor="middle">{i + 1}</text>'
            )
    letters = "ABCDEFGHJKLMNPRSTUVWXYZ"  # ISO 5457 skips I, O, Q
    for j in range(ny):
        y0 = fy + fh * j / ny
        if j:
            for x0, x1 in ((fx, ix), (ix + iw, fx + fw)):
                out.append(
                    f'<line x1="{x0:.2f}" y1="{y0:.2f}" x2="{x1:.2f}" y2="{y0:.2f}" stroke="{INK}" stroke-width="0.35"/>'
                )
        mid = fy + fh * (j + 0.5) / ny
        for tx in (fx + 2.5, fx + fw - 2.5):
            out.append(
                f'<text x="{tx:.2f}" y="{mid + 1.1:.2f}" font-size="3" text-anchor="middle">{letters[j]}</text>'
            )
    # Centring marks: from the trimmed edge into the frame, mid-sides.
    for x0, y0, x1, y1 in (
        (width / 2 + left / 2 - other / 2, 0, width / 2 + left / 2 - other / 2, iy),
        (
            width / 2 + left / 2 - other / 2,
            height,
            width / 2 + left / 2 - other / 2,
            iy + ih,
        ),
        (0, height / 2, ix, height / 2),
        (width, height / 2, ix + iw, height / 2),
    ):
        out.append(
            f'<line x1="{x0:.2f}" y1="{y0:.2f}" x2="{x1:.2f}" y2="{y1:.2f}" stroke="{INK}" stroke-width="{FRAME}"/>'
        )
    return "".join(out), (ix, iy, iw, ih)


def _arrow(x: float, y: float, angle: float) -> str:
    """A filled arrowhead (ISO 129-1: 3 mm long, 15°... drawn 18° for print)."""
    length, half = 3.0, 0.5
    ca, sa = math.cos(angle), math.sin(angle)
    bx, by = x - length * ca, y - length * sa
    return (
        f'<path d="M{x:.3f},{y:.3f} L{bx - half * sa:.3f},{by + half * ca:.3f} '
        f'L{bx + half * sa:.3f},{by - half * ca:.3f} Z" fill="{INK}"/>'
    )


def linear_dimension(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    offset: float,
    value: str,
    horizontal: bool,
) -> str:
    """ISO 129-1 linear dimension between two points on the sheet, `offset` mm
    off the feature (negative: above / to the left), text above the line."""
    out = []
    if horizontal:
        dy = y0 + offset
        out.append(
            f'<line x1="{x0:.3f}" y1="{y0 - math.copysign(1, offset) * -1:.3f}" x2="{x0:.3f}" y2="{dy + math.copysign(2, offset):.3f}"/>'
        )
        out.append(
            f'<line x1="{x1:.3f}" y1="{y1 - math.copysign(1, offset) * -1:.3f}" x2="{x1:.3f}" y2="{dy + math.copysign(2, offset):.3f}"/>'
        )
        out.append(f'<line x1="{x0:.3f}" y1="{dy:.3f}" x2="{x1:.3f}" y2="{dy:.3f}"/>')
        arrows = _arrow(x0, dy, math.pi) + _arrow(x1, dy, 0)
        text = f'<text x="{(x0 + x1) / 2:.3f}" y="{dy - 1:.3f}" font-size="3.5" text-anchor="middle" stroke="none" fill="{INK}">{esc(value)}</text>'
    else:
        dx = x0 + offset
        out.append(
            f'<line x1="{x0 + math.copysign(1, offset):.3f}" y1="{y0:.3f}" x2="{dx + math.copysign(2, offset):.3f}" y2="{y0:.3f}"/>'
        )
        out.append(
            f'<line x1="{x1 + math.copysign(1, offset):.3f}" y1="{y1:.3f}" x2="{dx + math.copysign(2, offset):.3f}" y2="{y1:.3f}"/>'
        )
        out.append(f'<line x1="{dx:.3f}" y1="{y0:.3f}" x2="{dx:.3f}" y2="{y1:.3f}"/>')
        arrows = _arrow(dx, y0, -math.pi / 2) + _arrow(dx, y1, math.pi / 2)
        cy = (y0 + y1) / 2
        if abs(y1 - y0) < len(value) * 2.2 + 4:
            # Too short for the value between the arrows: write it beside the line, level.
            text = (
                f'<text x="{dx - 3.5:.3f}" y="{cy + 1.25:.3f}" font-size="3.5" text-anchor="end" '
                f'stroke="none" fill="{INK}">{esc(value)}</text>'
            )
        else:
            text = (
                f'<text x="{dx - 1:.3f}" y="{cy:.3f}" font-size="3.5" text-anchor="middle" stroke="none" fill="{INK}" '
                f'transform="rotate(-90 {dx - 1:.3f} {cy:.3f})">{esc(value)}</text>'
            )
    return f'<g stroke="{INK}" stroke-width="{LINE_THIN}" fill="none">{"".join(out)}</g>{arrows}{text}'


def view_svg(view: dict[str, Any], placed: Placed, factor: float) -> str:
    """One projected view, scaled into its place; ISO 128 line types in sheet mm."""
    min_x, min_y, _, _ = view["box"]
    s = factor
    # A pictorial view shows no hidden edges (ISO 128-30).
    hidden = "".join(
        f'<path d="{esc(d)}"/>'
        for d in ([] if placed.name == "iso" else view.get("hidden") or [])
    )
    visible = "".join(f'<path d="{esc(d)}"/>' for d in view.get("visible") or [])
    transform = f"translate({placed.x:.4f} {placed.y:.4f}) scale({s:.6f}) translate({-min_x:.4f} {-min_y:.4f})"
    return (
        f'<g transform="{transform}" fill="none" stroke="{INK}" stroke-linecap="round" stroke-linejoin="round">'
        f'<g stroke-width="{LINE_HIDDEN / s:.5f}" stroke-dasharray="{3 / s:.5f} {0.75 / s:.5f}">{hidden}</g>'
        f'<g stroke-width="{LINE_VISIBLE / s:.5f}">{visible}</g>'
        "</g>"
    )


@dataclass
class DrawingSheet:
    width: float
    height: float
    views: dict[str, dict[str, Any]]  # name -> {visible, hidden, box}
    placed: list[Placed]
    factor: float
    title: TitleBlock
    revisions: list[Revision]
    notes: list[str] = field(default_factory=list)


def notes_svg(x: float, y: float, notes: list[str], width: float) -> str:
    lines = [
        f'<text x="{x:.2f}" y="{y + 3.5:.2f}" font-size="3.5" font-weight="bold">NOTES</text>'
    ]
    for i, n in enumerate(notes, start=1):
        lines.append(
            f'<text x="{x:.2f}" y="{y + 3.5 + 5.2 * i:.2f}" font-size="2.8">{i}. {esc(n)}</text>'
        )
    return "".join(lines)


NOTES_LINE = 5.2


def drawing_sheet(sheet: DrawingSheet) -> str:
    """The SVG of one drawing sheet."""
    w, h = sheet.width, sheet.height
    frame_svg, (ax, ay, aw, ah) = frame(w, h)
    tb_x, tb_y = ax + aw - TITLE_W, ay + ah - TITLE_H
    rev_svg, rev_h = revision_block(
        tb_x, tb_y - REV_ROW * (len(sheet.revisions) + 1), sheet.revisions
    )
    body = [frame_svg, title_block(tb_x, tb_y, sheet.title), rev_svg]
    notes_h = 3.5 + NOTES_LINE * len(sheet.notes) + 2
    if sheet.notes:
        if aw - TITLE_W >= 110:  # beside the title block
            body.append(
                notes_svg(ax + 4, ay + ah - notes_h, sheet.notes, aw - TITLE_W - 8)
            )
        else:  # above it
            body.append(
                notes_svg(ax + 4, tb_y - rev_h - notes_h - 2, sheet.notes, aw - 8)
            )
    by_name = {p.name: p for p in sheet.placed}
    for p in sheet.placed:
        body.append(view_svg(sheet.views[p.name], p, sheet.factor))
        if p.name == "iso":
            body.append(
                f'<text x="{p.x + p.w / 2:.2f}" y="{p.y - 3:.2f}" font-size="3" text-anchor="middle">ISOMETRIC VIEW</text>'
            )
    # Overall dimensions (ISO 129-1): width and height on the front view, depth on the side view.
    front = by_name.get("front")
    if front:
        fv = sheet.views["front"]["box"]
        body.append(
            linear_dimension(
                front.x, front.y, front.x + front.w, front.y, -8, fmt_mm(fv[2]), True
            )
        )
        body.append(
            linear_dimension(
                front.x, front.y, front.x, front.y + front.h, -8, fmt_mm(fv[3]), False
            )
        )
    side = by_name.get("left") or by_name.get("right")
    if side:
        sv = sheet.views[side.name]["box"]
        body.append(
            linear_dimension(
                side.x, side.y, side.x + side.w, side.y, -8, fmt_mm(sv[2]), True
            )
        )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}mm" height="{h}mm" viewBox="0 0 {w} {h}" '
        f'font-family="{FONT}" fill="{INK}">{"".join(body)}</svg>'
    )


# ── assembly step book (A4 portrait) ──────────────────────────────────

BOOK_W, BOOK_H = 210.0, 297.0


def data_uri(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()


BOOK_CSS = f"""
* {{ box-sizing: border-box; }}
body {{ margin: 0; font-family: {FONT}; color: #1b1d22; }}
.sheet.book {{ width: {BOOK_W}mm; height: {BOOK_H}mm; padding: 14mm 14mm 18mm; position: relative; overflow: hidden; page: book; break-after: page; background: white; }}
.book h1 {{ font-size: 26pt; margin: 0 0 3mm; line-height: 1.1; }}
.book h2 {{ font-size: 15pt; margin: 0 0 5mm; }}
.book .sub {{ color: #555; font-size: 11pt; }}
.book .hero {{ width: 100%; height: 175mm; object-fit: contain; margin: 8mm 0; }}
.book .meta {{ font-size: 9pt; color: #555; line-height: 1.6; }}
.book .foot {{ position: absolute; left: 14mm; right: 14mm; bottom: 8mm; font-size: 8pt; color: #777; display: flex; justify-content: space-between; border-top: 0.3mm solid #ddd; padding-top: 2mm; }}
.book .grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 5mm; }}
.book .tile {{ border: 0.3mm solid #d9dce1; border-radius: 2mm; padding: 2mm; text-align: center; }}
.book .tile img {{ width: 100%; height: 38mm; object-fit: contain; }}
.book .tile .q {{ font-size: 15pt; font-weight: bold; }}
.book .tile .n {{ font-size: 8.5pt; color: #333; }}
.book table {{ width: 100%; border-collapse: collapse; font-size: 8.5pt; }}
.book th {{ text-align: left; border-bottom: 0.5mm solid #1b1d22; padding: 1.5mm 1.5mm; }}
.book td {{ border-bottom: 0.25mm solid #d9dce1; padding: 1.3mm 1.5mm; vertical-align: top; }}
.book td.num {{ text-align: right; white-space: nowrap; }}
.book .stephead {{ display: flex; align-items: baseline; gap: 5mm; }}
.book .stepno {{ font-size: 44pt; font-weight: bold; line-height: 1; }}
.book .steptitle {{ font-size: 15pt; }}
.book .callout {{ display: flex; flex-wrap: wrap; gap: 3mm; border: 0.5mm solid {HIGHLIGHT}; border-radius: 2mm; padding: 2.5mm; margin-top: 4mm; }}
.book .callout .tile {{ width: 34mm; border: none; padding: 0; }}
.book .callout .tile img {{ height: 22mm; }}
.book .stepimg {{ width: 100%; height: 168mm; object-fit: contain; margin-top: 2mm; }}
.book .note {{ font-size: 10pt; background: #f4f5f7; border-radius: 2mm; padding: 2.5mm 3mm; margin-top: 3mm; }}
"""

PAGE_CSS = "@page book {{ size: {w}mm {h}mm; margin: 0; }}"


def page_css(sizes: dict[str, tuple[float, float]]) -> str:
    """Named pages, one per paper size: Chromium prints each section on its own size."""
    rules = [PAGE_CSS.format(w=BOOK_W, h=BOOK_H)]
    for name, (w, h) in sizes.items():
        rules.append(f"@page {name} {{ size: {w}mm {h}mm; margin: 0; }}")
        rules.append(
            f".sheet.{name} {{ width: {w}mm; height: {h}mm; page: {name}; break-after: page; overflow: hidden; background: white; }}"
        )
        rules.append(f".sheet.{name} > svg {{ display: block; }}")
    return "\n".join(rules)


def document_html(
    title: str, sections: list[str], sizes: dict[str, tuple[float, float]]
) -> str:
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{esc(title)}</title><style>{page_css(sizes)}{BOOK_CSS}</style></head>"
        f"<body>{''.join(sections)}</body></html>"
    )


def drawing_section(svg: str, size_name: str) -> str:
    return f'<section class="sheet {size_name}">{svg}</section>'


def book_foot(title: str, revision: str, page: int, pages: int) -> str:
    return f'<div class="foot"><span>{esc(title)} · rev {esc(revision)}</span><span>{page} / {pages}</span></div>'


def tile(img: Optional[bytes], qty: Optional[int], name: str) -> str:
    pic = f'<img src="{data_uri(img)}" alt="{esc(name)}"/>' if img else ""
    q = f'<div class="q">{qty}×</div>' if qty else ""
    return f'<div class="tile">{pic}{q}<div class="n">{esc(name)}</div></div>'


def book_cover(title: str, project: str, hero: bytes, meta: list[str]) -> str:
    return (
        f'<section class="sheet book"><h1>{esc(title)}</h1><div class="sub">{esc(project)}</div>'
        f'<img class="hero" src="{data_uri(hero)}" alt="{esc(title)}"/>'
        f'<div class="meta">{"<br/>".join(esc(m) for m in meta)}</div>{{FOOT}}</section>'
    )


def book_parts(heading: str, tiles: list[str]) -> str:
    return f'<section class="sheet book"><h2>{esc(heading)}</h2><div class="grid">{"".join(tiles)}</div>{{FOOT}}</section>'


BOM_COLUMNS = [
    ("find_number", "Ref"),
    ("part_number", "Part number"),
    ("description", "Description"),
    ("quantity", "Qty"),
    ("make", "Make"),
    ("material", "Material"),
    ("vendor", "Vendor"),
    ("vendor_part_number", "Vendor P/N"),
]


def book_bom(heading: str, rows: list[dict[str, str]]) -> str:
    present = [c for c in BOM_COLUMNS if any(r.get(c[0]) for r in rows)]
    head = "".join(f"<th>{esc(t)}</th>" for _, t in present)
    body = "".join(
        "<tr>"
        + "".join(
            f'<td class="{"num" if k in ("quantity", "find_number") else ""}">{esc(r.get(k, ""))}</td>'
            for k, _ in present
        )
        + "</tr>"
        for r in rows
    )
    return f'<section class="sheet book"><h2>{esc(heading)}</h2><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>{{FOOT}}</section>'


def book_step(
    number: int, title: str, image: bytes, callout: list[str], note: Optional[str]
) -> str:
    note_html = f'<div class="note">{esc(note)}</div>' if note else ""
    return (
        f'<section class="sheet book"><div class="stephead"><span class="stepno">{number}</span>'
        f'<span class="steptitle">{esc(title)}</span></div>'
        f'<div class="callout">{"".join(callout)}</div>'
        f'<img class="stepimg" src="{data_uri(image)}" alt="Step {number}"/>{note_html}{{FOOT}}</section>'
    )


def number_book(sections: list[str], title: str, revision: str) -> list[str]:
    n = len(sections)
    return [
        s.replace("{FOOT}", book_foot(title, revision, i, n))
        for i, s in enumerate(sections, start=1)
    ]


__all__ = [
    "TitleBlock",
    "Revision",
    "DrawingSheet",
    "drawing_sheet",
    "drawing_section",
    "document_html",
    "book_cover",
    "book_parts",
    "book_bom",
    "book_step",
    "number_book",
    "tile",
    "label",
]
