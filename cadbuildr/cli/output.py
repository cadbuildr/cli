"""Printing replies: JSON with ``--json``, a readable table or key list otherwise.

Hub replies are JSON objects. When one holds a list of objects (``projects``,
``artifacts``, ``sessions``, ``libraries``…) it prints as a table of the
columns that list actually has, in a fixed preferred order; anything else
prints as ``key: value`` lines. ``--json`` always prints the reply as is,
for scripts and agents.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Optional, TextIO

PREFERRED_COLUMNS = (
    "id",
    "name",
    "pypi_name",
    "filename",
    "title",
    "kind",
    "repoType",
    "status",
    "visibility",
    "owner",
    "version_spec",
    "size_bytes",
    "sha256",
    "commit_sha",
    "updatedAt",
    "updated_at",
    "created_at",
)
MAX_COLUMNS = 6
MAX_CELL = 48


def print_json(payload: Any, stream: Optional[TextIO] = None) -> None:
    print(json.dumps(payload, indent=2, default=str), file=stream or sys.stdout)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        text = json.dumps(value, default=str)
    else:
        text = str(value)
    text = text.replace("\n", " ")
    if len(text) > MAX_CELL:
        text = text[: MAX_CELL - 1] + "…"
    return text


def _rows_key(payload: dict[str, Any]) -> Optional[str]:
    for key, value in payload.items():
        if (
            isinstance(value, list)
            and value
            and all(isinstance(v, dict) for v in value)
        ):
            return key
    return None


def table(rows: list[dict[str, Any]], stream: TextIO) -> None:
    present = [c for c in PREFERRED_COLUMNS if any(c in r for r in rows)]
    if not present:  # no known column: the first keys the rows have
        present = list(dict.fromkeys(k for r in rows for k in r))
    columns = present[:MAX_COLUMNS]
    cells = [[_cell(r.get(c)) for c in columns] for r in rows]
    widths = [
        max(len(c), *(len(row[i]) for row in cells)) for i, c in enumerate(columns)
    ]
    print(
        "  ".join(c.upper().ljust(w) for c, w in zip(columns, widths)).rstrip(),
        file=stream,
    )
    for row in cells:
        print("  ".join(v.ljust(w) for v, w in zip(row, widths)).rstrip(), file=stream)


def render(
    payload: Any, *, as_json: bool = False, stream: Optional[TextIO] = None
) -> None:
    out = stream or sys.stdout
    if as_json:
        print_json(payload, out)
        return
    if (
        isinstance(payload, list)
        and payload
        and all(isinstance(v, dict) for v in payload)
    ):
        table(payload, out)
        return
    if not isinstance(payload, dict):
        print_json(payload, out)
        return
    key = _rows_key(payload)
    if key:
        table(payload[key], out)
        rest = {
            k: v for k, v in payload.items() if k != key and v not in (None, "", [], {})
        }
        if rest:
            print(file=out)
            render(rest, stream=out)
        return
    if not payload:
        print("(nothing)", file=out)
        return
    if any(isinstance(payload.get(k), list) for k in payload) and all(
        not v for v in payload.values() if isinstance(v, list)
    ):
        print("(none)", file=out)
        return
    width = max(len(str(k)) for k in payload)
    for k, v in payload.items():
        if isinstance(v, dict) and v:
            print(f"{k}:", file=out)
            for line in _kv_lines(v, indent=2):
                print(line, file=out)
        else:
            print(
                f"{str(k).ljust(width)}  {_cell(v) if not isinstance(v, str) else v}",
                file=out,
            )


def _kv_lines(data: dict[str, Any], indent: int) -> list[str]:
    pad = " " * indent
    width = max(len(str(k)) for k in data)
    lines = []
    for k, v in data.items():
        if isinstance(v, dict) and v:
            lines.append(f"{pad}{k}:")
            lines.extend(_kv_lines(v, indent + 2))
        else:
            lines.append(f"{pad}{str(k).ljust(width)}  {_cell(v)}")
    return lines


# ── gh-style --json FIELDS / --jq / --template ─────────────────────────


class FormatError(RuntimeError):
    pass


def select_fields(data: Any, fields: list[str]) -> Any:
    """Keep only ``fields`` of a row or of each row of a list."""
    if isinstance(data, list):
        return [select_fields(row, fields) for row in data]
    if isinstance(data, dict):
        unknown = [f for f in fields if f not in data]
        if unknown and data:
            raise FormatError(
                f"unknown JSON field(s): {', '.join(unknown)}. "
                f"Available: {', '.join(sorted(data))}"
            )
        return {f: data.get(f) for f in fields}
    return data


def run_jq(data: Any, expression: str) -> str:
    import shutil
    import subprocess

    jq = shutil.which("jq")
    if not jq:
        raise FormatError("--jq needs the jq program on PATH (https://jqlang.org)")
    out = subprocess.run(
        [jq, "-r", expression],
        input=json.dumps(data, default=str),
        capture_output=True,
        text=True,
    )
    if out.returncode != 0:
        raise FormatError(f"jq: {out.stderr.strip()}")
    return out.stdout


_TEMPLATE_FIELD = __import__("re").compile(r"\{\{\s*\.([A-Za-z_][\w.]*)\s*\}\}")


def render_template(data: Any, template: str) -> str:
    """A small subset of gh's Go templates: ``{{.field}}`` (dotted paths
    allowed) filled from each row of a list, or from the object."""
    template = template.encode().decode("unicode_escape")

    def lookup(row: Any, path: str) -> str:
        value = row
        for part in path.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        return "" if value is None else str(value)

    rows = data if isinstance(data, list) else [data]
    return "".join(
        _TEMPLATE_FIELD.sub(lambda m: lookup(row, m.group(1)), template) for row in rows
    )


def emit(
    payload: Any,
    *,
    json_fields: Optional[str],
    jq: Optional[str] = None,
    template: Optional[str] = None,
    rows: Optional[Any] = None,
    human: Optional[Any] = None,
    stream: Optional[TextIO] = None,
) -> None:
    """Print a reply the gh way.

    ``json_fields``: None = human output; "" = the whole reply as JSON;
    "a,b" = only those fields of ``rows`` (the list or object the command is
    about; default the reply). ``--jq`` and ``--template`` apply to the same
    data and imply JSON."""
    out = stream or sys.stdout
    data = payload
    if json_fields:
        data = select_fields(
            rows if rows is not None else payload,
            [f.strip() for f in json_fields.split(",") if f.strip()],
        )
    elif (jq or template) and rows is not None:
        data = rows
    if jq:
        out.write(run_jq(data, jq))
        return
    if template:
        out.write(render_template(data, template))
        return
    if json_fields is not None:
        print_json(data, out)
        return
    if human is not None:
        human()
        return
    render(payload, stream=out)
