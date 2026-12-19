"""Pure logic of the project documents: no renderer, no network.

Which parts a step adds, how many of each, which ISO scale fits a sheet and
where each view goes on it. The builder (`build.py`) feeds it what the
headless Prototype viewer answered; the sheets (`sheets.py`) draw the result.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional

# ISO 5457 sheets, landscape, millimetres (the step book turns A4 portrait).
SHEET_SIZES: dict[str, tuple[float, float]] = {
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
    "A1": (841.0, 594.0),
    "A0": (1189.0, 841.0),
}

# ISO 5455 scales, largest first: enlargements, full size, reductions.
ISO_SCALES: list[tuple[str, float]] = [
    ("50:1", 50.0),
    ("20:1", 20.0),
    ("10:1", 10.0),
    ("5:1", 5.0),
    ("2:1", 2.0),
    ("1:1", 1.0),
    ("1:2", 0.5),
    ("1:5", 0.2),
    ("1:10", 0.1),
    ("1:20", 0.05),
    ("1:50", 0.02),
    ("1:100", 0.01),
    ("1:200", 0.005),
    ("1:500", 0.002),
    ("1:1000", 0.001),
]

_SEPARATORS = "_-./ "


def part_matches(name: str, filters: Iterable[str]) -> bool:
    """The viewer's rule (screenshotFraming.partMatches): the name, or the name
    followed by a separator, case-insensitive. `pawn` matches `pawn_3`, and
    `pawn_1` does not match `pawn_10`."""
    lowered = name.lower()
    for raw in filters:
        f = raw.strip().lower()
        if not f:
            continue
        if lowered == f or (lowered.startswith(f) and lowered[len(f)] in _SEPARATORS):
            return True
    return False


_INDEX = re.compile(r"[_\-. ]*\d+$")


def stem(name: str) -> str:
    """`pawn_12` -> `pawn`, `inlay_tile_3` -> `inlay_tile`: one kind of part."""
    leaf = name.rsplit("/", 1)[-1]
    return _INDEX.sub("", leaf) or leaf


def label(text: str) -> str:
    """`inlay_tile` -> `Inlay tile`."""
    words = re.sub(r"[_\-]+", " ", text).strip()
    return words[:1].upper() + words[1:]


@dataclass
class Part:
    name: str
    z: float  # lowest placement height (tf translation z), for the bottom-up order
    order: int  # place in the model


def parts_from_mesh(parts: list[dict[str, Any]]) -> list[Part]:
    """Parts of the viewer's `json` export, in model order."""
    out: list[Part] = []
    for i, p in enumerate(parts):
        name = p.get("name")
        if not isinstance(name, str) or not name:
            continue
        tf = p.get("tf") or p.get("transform") or []
        z = float(tf[14]) if isinstance(tf, list) and len(tf) == 16 else 0.0
        out.append(Part(name, z, i))
    return out


@dataclass
class Step:
    number: int
    title: str
    filters: list[str]  # what the step adds, as the template names it
    added: list[str]  # part names the step adds
    shown: list[str]  # every part placed so far, this step's included
    counts: list[tuple[str, int]] = field(default_factory=list)  # (kind, quantity)
    note: Optional[str] = None


def kinds(names: Iterable[str]) -> list[tuple[str, int]]:
    """(stem, count) in first-seen order."""
    counted: dict[str, int] = {}
    for n in names:
        counted[stem(n)] = counted.get(stem(n), 0) + 1
    return list(counted.items())


def auto_steps(parts: list[Part]) -> list[dict[str, Any]]:
    """One step per kind of part, bottom-up: a kind's lowest part decides, then model order."""
    groups: dict[str, list[Part]] = {}
    for p in parts:
        groups.setdefault(stem(p.name), []).append(p)
    ordered = sorted(
        groups.items(),
        key=lambda kv: (round(min(p.z for p in kv[1]), 3), min(p.order for p in kv[1])),
    )
    return [{"title": label(k), "parts": [k]} for k, _ in ordered]


def resolve_steps(
    steps: Any, parts: list[Part], problems: Optional[list[str]] = None
) -> list[Step]:
    """The template's steps ("auto" or a list) against the model's parts.

    A part goes to the first step that names it; parts no step names are
    added in a last step, so the book always ends with the whole model.
    """
    problems = problems if problems is not None else []
    spec = auto_steps(parts) if steps in (None, "auto") else list(steps)
    placed: list[str] = []
    out: list[Step] = []
    for i, s in enumerate(spec, start=1):
        filters = [str(f) for f in s.get("parts") or []]
        added = [
            p.name
            for p in parts
            if p.name not in placed and part_matches(p.name, filters)
        ]
        if not added:
            problems.append(
                f"step {i} ({s.get('title') or ', '.join(filters)}): no part of the model matches {filters}"
            )
            continue
        placed.extend(added)
        title = s.get("title") or ", ".join(label(k) for k, _ in kinds(added))
        out.append(
            Step(
                len(out) + 1,
                title,
                filters,
                added,
                list(placed),
                kinds(added),
                s.get("note"),
            )
        )
    rest = [p.name for p in parts if p.name not in placed]
    if rest:
        placed.extend(rest)
        out.append(
            Step(
                len(out) + 1,
                ", ".join(label(k) for k, _ in kinds(rest)),
                sorted({stem(n) for n in rest}),
                rest,
                list(placed),
                kinds(rest),
            )
        )
    return out


def read_bom(text: str) -> list[dict[str, str]]:
    """Rows of a BOM table (the hardware-project `bom` CSV)."""
    reader = csv.DictReader(io.StringIO(text))
    return [
        {k.strip(): (v or "").strip() for k, v in row.items() if k}
        for row in reader
        if any((v or "").strip() for v in row.values())
    ]


# ── drawing sheet layout ──────────────────────────────────────────────

# Grid cells (column, row) around the front view at (1, 1). First angle
# (ISO 5456-2, method E): the top view goes below, the view from the left
# to the right. Third angle (method A): mirrored.
CELLS = {
    "first-angle": {
        "front": (1, 1),
        "top": (1, 2),
        "bottom": (1, 0),
        "left": (2, 1),
        "right": (0, 1),
        "back": (3, 1),
    },
    "third-angle": {
        "front": (1, 1),
        "top": (1, 0),
        "bottom": (1, 2),
        "left": (0, 1),
        "right": (2, 1),
        "back": (3, 1),
    },
}
# The free corner diagonal to the front view, where drawings put the pictorial view.
ISO_CELLS = [(2, 0), (0, 0), (3, 0), (2, 2), (0, 2)]
# Beside the row of principal views: often bigger, since it adds no row.
ISO_BESIDE = [(3, 1), (4, 1), (-1, 1)]
VIEW_GAP = 18.0  # mm on the sheet between views (room for a dimension)


@dataclass
class Placed:
    name: str
    x: float  # sheet mm, left of the view box
    y: float  # sheet mm, top of the view box
    w: float
    h: float


def place_views(
    boxes: dict[str, tuple[float, float, float, float]],
    projection: str,
    region: tuple[float, float, float, float],
    scale: Optional[str] = None,
) -> tuple[str, float, list[Placed]]:
    """Lay the views out in `region` (x, y, w, h on the sheet).

    `boxes` maps a view to its box in model mm (minX, minY, w, h). Returns the
    ISO scale name, its factor and where each view goes. `scale` "auto" or
    None picks the largest ISO 5455 scale that fits.
    """
    base = dict(CELLS.get(projection, CELLS["first-angle"]))
    taken = {base[v] for v in boxes if v in base}
    if "iso" not in boxes:
        return _place(boxes, base, region, scale)
    # The pictorial view goes where the principal views come out largest:
    # the corner diagonal to the front view, else beside the row.
    best: Optional[tuple[str, float, list[Placed]]] = None
    for cell in [c for c in ISO_CELLS + ISO_BESIDE if c not in taken]:
        result = _place(boxes, {**base, "iso": cell}, region, scale)
        if best is None or result[1] > best[1] + 1e-9:
            best = result
    assert best is not None
    return best


def _place(
    boxes: dict[str, tuple[float, float, float, float]],
    cells: dict[str, tuple[int, int]],
    region: tuple[float, float, float, float],
    scale: Optional[str],
) -> tuple[str, float, list[Placed]]:
    used = {v: cells[v] for v in boxes if v in cells}
    cols = sorted({c for c, _ in used.values()})
    rows = sorted({r for _, r in used.values()})

    def extent(
        factor: float,
    ) -> tuple[dict[int, float], dict[int, float], float, float]:
        widths = {c: 0.0 for c in cols}
        heights = {r: 0.0 for r in rows}
        for v, (c, r) in used.items():
            widths[c] = max(widths[c], boxes[v][2] * factor)
            heights[r] = max(heights[r], boxes[v][3] * factor)
        total_w = sum(widths.values()) + VIEW_GAP * (len(cols) - 1)
        total_h = sum(heights.values()) + VIEW_GAP * (len(rows) - 1)
        return widths, heights, total_w, total_h

    rx, ry, rw, rh = region
    choices = ISO_SCALES
    if scale and scale != "auto":
        choices = [s for s in ISO_SCALES if s[0] == scale] or [(scale, _ratio(scale))]
    name, factor = choices[-1]
    for candidate in choices:
        _, _, tw, th = extent(candidate[1])
        if tw <= rw and th <= rh:
            name, factor = candidate
            break
    widths, heights, tw, th = extent(factor)
    x0 = rx + (rw - tw) / 2
    y0 = ry + (rh - th) / 2
    col_x, x = {}, x0
    for c in cols:
        col_x[c] = x
        x += widths[c] + VIEW_GAP
    row_y, y = {}, y0
    for r in rows:
        row_y[r] = y
        y += heights[r] + VIEW_GAP
    placed: list[Placed] = []
    for v, (c, r) in used.items():
        w, h = boxes[v][2] * factor, boxes[v][3] * factor
        # Centred in its cell, so projected views stay aligned with the front view.
        placed.append(
            Placed(
                v, col_x[c] + (widths[c] - w) / 2, row_y[r] + (heights[r] - h) / 2, w, h
            )
        )
    return name, factor, placed


def _ratio(text: str) -> float:
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\s*", text)
    if not m or float(m.group(2)) == 0:
        raise ValueError(f"scale {text!r} is not N:M")
    return float(m.group(1)) / float(m.group(2))


def fmt_mm(value: float) -> str:
    """A dimension value: 0.1 mm, no trailing zeros."""
    text = f"{round(value, 1):.1f}"
    return text[:-2] if text.endswith(".0") else text


# ── mass ──────────────────────────────────────────────────────────────

# Densities in g/cm³ for the materials projects name, first match wins, so
# the specific names come before the families they belong to. A part with
# its own `density:` (or `mass_g:`) skips this table; a material it does not
# know gets "—" on the sheet rather than a guess.
DENSITIES: list[tuple[str, float]] = [
    ("stainless", 7.93),
    ("aisi 304", 7.93),
    ("aisi 316", 7.98),
    ("aisi 321", 7.92),
    ("inconel", 8.44),
    ("titanium", 4.43),
    ("tungsten", 19.3),
    ("brass", 8.5),
    ("bronze", 8.8),
    ("copper", 8.96),
    ("magnesium", 1.78),
    ("6061", 2.70),
    ("7075", 2.81),
    ("aluminium", 2.70),
    ("aluminum", 2.70),
    ("cast iron", 7.2),
    ("4140", 7.85),
    ("steel", 7.85),
    ("pla", 1.24),
    ("petg", 1.27),
    ("abs", 1.04),
    ("nylon", 1.14),
    ("pa12", 1.01),
    ("polycarbonate", 1.20),
    ("acrylic", 1.18),
    ("pmma", 1.18),
    ("delrin", 1.41),
    ("pom", 1.41),
    ("hdpe", 0.95),
    ("plywood", 0.68),
    ("mdf", 0.75),
    ("oak", 0.75),
    ("beech", 0.72),
    ("maple", 0.70),
    ("walnut", 0.64),
    ("birch", 0.67),
    ("pine", 0.52),
    ("boxwood", 0.95),
    ("ebony", 1.12),
]


def density_for(material: str) -> Optional[float]:
    """g/cm³ for a material name from DENSITIES (whole words, case-insensitive)."""
    text = material.lower()
    for key, value in DENSITIES:
        if re.search(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", text):
            return value
    return None


def mass_text(
    volume_mm3: Optional[float],
    material: str = "",
    density: Optional[float] = None,
    mass_g: Optional[float] = None,
) -> str:
    """The title block's mass: given, or volume × density, in g under 1 kg; "—" when unknown."""
    grams = mass_g
    if grams is None and volume_mm3:
        rho = density if density else density_for(material or "")
        if rho:
            grams = volume_mm3 / 1000.0 * rho
    if not grams or grams <= 0:
        return "—"
    if grams >= 1000:
        return f"{grams / 1000:.2f} kg"
    if grams >= 10:
        return f"{grams:.0f} g"
    return f"{grams:.1f} g"
