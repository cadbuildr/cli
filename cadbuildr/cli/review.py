"""`cadbuildr review`: a mechanical design review of a change.

The engine behind CADbuildr's design review on pull requests. It runs
where the code is, on a laptop or in a task run, and collects evidence at
the change's base and head:

- each 3D view the project's template names (``models:``), plus each
  changed Python file, built and measured with the headless renderer
  (``cadbuildr mcp``'s, the Prototype viewer in Chromium): bounding box,
  volume, part count, and a screenshot;
- the template's tables (requirements, BOM) at both revisions: rows added,
  removed and changed, and what a reviewer would send back at head;
- the requirement checks recorded on the Hub.

Then the Hub writes the review (``write_design_review``: a tier model with
the template's skills as rubric) and, with ``--post``, posts it on the pull
request (``post_design_review``). ``--no-llm`` stops after the evidence.
Nothing here draws or meshes geometry itself.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import io
import json
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any, Callable, Optional

EVIDENCE_SCHEMA = "cadbuildr.design-review.evidence/1"
MAX_MODELS = 6
MAX_IMAGES = 8
SHOT_SIZE = (720, 540)
REQUIREMENT_METHODS = {"test", "analysis", "inspection", "demonstration"}


class ReviewError(RuntimeError):
    pass


# ── git ────────────────────────────────────────────────────────────────


def git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    if check and proc.returncode != 0:
        raise ReviewError(f"git {' '.join(args)}: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout.strip()


def repo_root(directory: str) -> Path:
    return Path(git(Path(directory), "rev-parse", "--show-toplevel"))


def has_commit(repo: Path, sha: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True,
        ).returncode
        == 0
    )


def ensure_commits(repo: Path, pull: Optional[int], shas: list[str]) -> None:
    """Fetch what is missing: the PR's head ref (GitHub and Forgejo both serve
    ``refs/pull/<n>/head``) and the base branch."""
    missing = [sha for sha in shas if not has_commit(repo, sha)]
    if not missing:
        return
    refs = [f"refs/pull/{pull}/head"] if pull else []
    for ref in [*refs, *missing]:
        subprocess.run(
            ["git", "-C", str(repo), "fetch", "--quiet", "origin", ref],
            capture_output=True,
        )
    still = [sha for sha in shas if not has_commit(repo, sha)]
    if still:
        raise ReviewError(
            f"commit(s) {', '.join(s[:7] for s in still)} are not in {repo} and could not be fetched "
            "from origin. Fetch the pull request's branch first."
        )


def export_tree(repo: Path, sha: str, target: Path) -> None:
    """The repo at ``sha`` as plain files (``git archive``: no worktree, no checkout)."""
    target.mkdir(parents=True, exist_ok=True)
    data = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", sha],
        capture_output=True,
        check=False,
    )
    if data.returncode != 0:
        raise ReviewError(f"git archive {sha[:7]} failed: {data.stderr.decode(errors='replace')}")
    with tarfile.open(fileobj=io.BytesIO(data.stdout)) as archive:
        for member in archive.getmembers():
            if member.issym() or member.islnk() or member.name.startswith(("/", "..")):
                continue
            # Python 3.12+: the "data" filter refuses anything that is not a plain file or folder.
            archive.extract(member, target, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))


def local_diff(repo: Path, base: str, head: str) -> list[dict[str, Any]]:
    """Changed files with their patch, the shape the Hub's get_project_pull returns."""
    statuses = {"A": "added", "D": "removed", "M": "modified", "R": "renamed"}
    out: list[dict[str, Any]] = []
    for line in git(repo, "diff", "--name-status", "-M", f"{base}..{head}").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status = statuses.get(parts[0][:1], "modified")
        path = parts[-1]
        patch = git(repo, "diff", "--unified=3", f"{base}..{head}", "--", path, check=False)
        patch = "\n".join(patch.splitlines()[4:]) if patch else None  # drop the file header
        added = sum(1 for p in (patch or "").splitlines() if p.startswith("+"))
        removed = sum(1 for p in (patch or "").splitlines() if p.startswith("-"))
        out.append(
            {
                "path": path,
                "status": status,
                "additions": added,
                "deletions": removed,
                "patch": patch,
            }
        )
    return out


# ── tables ─────────────────────────────────────────────────────────────


def read_csv(path: Path) -> Optional[tuple[list[str], list[dict[str, str]]]]:
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    rows = [{k: (v or "").strip() for k, v in row.items() if k is not None} for row in reader]
    return list(reader.fieldnames or []), rows


def requirement_problems(rows: list[dict[str, str]], key: str, title: str, parent: str, method: str) -> list[dict[str, str]]:
    """The lines a reviewer sends back (same rules as the Hub's Requirements view)."""
    problems: list[dict[str, str]] = []
    ids = [row.get(key, "") for row in rows]
    known = set(ids)
    seen: set[str] = set()
    for row in rows:
        rid = row.get(key, "") or "(no id)"
        statement = row.get(title, "")
        shalls = len(re.findall(r"\bshall\b", statement, flags=re.I))
        if shalls == 0:
            problems.append({"id": rid, "problem": "no 'shall'"})
        elif shalls > 1:
            problems.append({"id": rid, "problem": "more than one 'shall'"})
        methods = [m.strip().lower() for m in re.split(r"[;,]", row.get(method, "")) if m.strip()]
        if method and not methods:
            problems.append({"id": rid, "problem": "no verification method"})
        for m in methods:
            if m not in REQUIREMENT_METHODS:
                problems.append({"id": rid, "problem": f"unknown method '{m}'"})
        p = row.get(parent, "")
        if parent and p and p not in known:
            problems.append({"id": rid, "problem": f"parent {p} is not in the table"})
        if rid in seen:
            problems.append({"id": rid, "problem": "id used twice"})
        seen.add(rid)
    return problems[:60]


def table_evidence(name: str, table: dict[str, Any], base_dir: Path, head_dir: Path, kind: str) -> Optional[dict[str, Any]]:
    path = str(table.get("path") or "")
    if not path:
        return None
    base = read_csv(base_dir / path)
    head = read_csv(head_dir / path)
    if base is None and head is None:
        return None
    header = (head or base)[0]  # type: ignore[index]
    key = str(table.get("key") or (header[0] if header else ""))

    def by_key(t: Optional[tuple[list[str], list[dict[str, str]]]]) -> dict[str, dict[str, str]]:
        return {row.get(key, f"#{i}"): row for i, row in enumerate(t[1])} if t else {}

    b, h = by_key(base), by_key(head)
    evidence: dict[str, Any] = {
        "name": name,
        "kind": kind,
        "path": path,
        "base_rows": len(b) if base else None,
        "head_rows": len(h) if head else None,
        "added": sorted(set(h) - set(b))[:100],
        "removed": sorted(set(b) - set(h))[:100],
        "changed": sorted(k for k in set(h) & set(b) if h[k] != b[k])[:100],
        "lint": [],
    }
    if kind == "requirements" and head:
        evidence["lint"] = requirement_problems(
            head[1],
            key,
            str(table.get("title") or "statement"),
            str(table.get("parent") or ""),
            str(table.get("method") or ""),
        )
    if evidence["changed"]:
        evidence["changes"] = [
            {"key": k, "base": b[k], "head": h[k]} for k in evidence["changed"][:20]
        ]
    return evidence


# ── models ─────────────────────────────────────────────────────────────


def models_to_review(template: dict[str, Any], diff: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Template models first, then changed Python files (same pick as the Hub's PR page)."""
    out: list[dict[str, Any]] = []
    by_path = {d["path"]: d for d in diff}
    seen: set[str] = set()
    for name, model in (template.get("models") or {}).items():
        file = str(model.get("file") or "")
        if not file:
            continue
        changed = by_path.get(file)
        out.append(
            {
                "name": name,
                "title": model.get("title") or name,
                "path": file,
                "reason": "template-model",
                "at_base": not changed or changed["status"] != "added",
                "at_head": not changed or changed["status"] != "removed",
            }
        )
        seen.add(file)
    for d in diff:
        path = d["path"]
        base = path.rsplit("/", 1)[-1]
        if path in seen or not path.endswith(".py") or base == "__init__.py" or base.startswith("test_") or "/tests/" in path:
            continue
        out.append(
            {
                "name": path,
                "title": path,
                "path": path,
                "reason": "changed",
                "at_base": d["status"] != "added",
                "at_head": d["status"] != "removed",
            }
        )
    return out[:MAX_MODELS]


def _safe_name(text: str) -> str:
    return re.sub(r"[^\w.@-]+", "_", text)[:80]


async def _render_side(tools: Any, folder: Path, path: str, image_name: str) -> tuple[dict[str, Any], Optional[bytes]]:
    """Build one model in the headless renderer: measures and a screenshot. Never raises."""
    side: dict[str, Any] = {"ok": False}
    result, is_error = await tools.call("run_python_file", {"folder": str(folder), "file_path": path, "agent": "review"})
    if is_error or not _payload(result).get("rendered"):
        side["error"] = (_payload(result).get("message") or _payload(result).get("error") or "did not call show()")[:1500]
        return side, None
    payload = _payload(result)
    if payload.get("processing_errors"):
        side["processing_errors"] = payload["processing_errors"][:10]
    measured, m_err = await tools.call("measure", {"folder": str(folder), "agent": "review"})
    if not m_err:
        facts = _payload(measured)
        total = facts.get("total") or {}
        side["bbox"] = _bbox(total.get("bbox"))
        side["volume_mm3"] = round(float(total.get("volume") or 0.0), 1)
        side["surface_mm2"] = round(float(total.get("surfaceArea") or 0.0), 1)
        parts = facts.get("parts") or []
        side["parts"] = len(parts)
        side["part_volumes"] = {
            str(p.get("name")): round(float(p.get("volume") or 0.0), 1) for p in parts[:40]
        }
    inspected, i_err = await tools.call("inspect", {"folder": str(folder), "agent": "review"})
    if not i_err:
        summary = _payload(inspected).get("summary") or {}
        side["failed_parts"] = summary.get("failedParts")
        not_watertight = [p.get("name") for p in _payload(inspected).get("parts") or [] if p.get("watertight") is False]
        if not_watertight:
            side["not_watertight"] = not_watertight[:20]
    shot, s_err = await tools.call(
        "screenshot",
        {
            "folder": str(folder),
            "agent": "review",
            "view": "iso",
            "width": SHOT_SIZE[0],
            "height": SHOT_SIZE[1],
            "grid": False,
        },
    )
    image: Optional[bytes] = None
    if not s_err:
        for part in shot:
            if part.get("type") == "image":
                image = base64.b64decode(part["data"])
                side["image"] = image_name
    side["ok"] = True
    return side, image


def _payload(result: Any) -> dict[str, Any]:
    """The JSON text part of a HeadlessTools result."""
    for part in result or []:
        if part.get("type") == "text":
            try:
                value = json.loads(part["text"])
                return value if isinstance(value, dict) else {}
            except (ValueError, KeyError):
                return {}
    return {}


def _bbox(raw: Any) -> Optional[list[list[float]]]:
    if isinstance(raw, dict) and "min" in raw and "max" in raw:
        return [[round(float(v), 2) for v in raw["min"]], [round(float(v), 2) for v in raw["max"]]]
    return None


async def render_models(
    models: list[dict[str, Any]],
    base_dir: Path,
    head_dir: Path,
    python: Optional[str],
    log: Callable[[str], None],
) -> tuple[list[dict[str, Any]], dict[str, bytes], list[str]]:
    notes: list[str] = []
    images: dict[str, bytes] = {}
    try:
        from cadbuildr.cli.mcp.paths import PathPolicy
        from cadbuildr.cli.mcp.renderer import Renderer, RendererUnavailable
        from cadbuildr.cli.mcp.tools import HeadlessTools
    except ImportError as exc:  # the [mcp] extra is not installed
        notes.append(f"3D models were not built: {exc}. Install 'cadbuildr-cli[mcp]'.")
        return [{**m, "base": None, "head": None} for m in models], images, notes
    policy = PathPolicy.build(base_dir.parent, [base_dir, head_dir])
    renderer = Renderer()
    tools = HeadlessTools(policy, renderer, python=python)
    out: list[dict[str, Any]] = []
    try:
        for model in models:
            entry = {k: model[k] for k in ("name", "title", "path", "reason")}
            for side, folder, present in (("base", base_dir, model["at_base"]), ("head", head_dir, model["at_head"])):
                if not present:
                    entry[side] = None
                    continue
                log(f"  building {model['path']} at {side}…")
                image_name = _safe_name(f"{model['name']}@{side}")
                try:
                    facts, image = await _render_side(tools, folder, model["path"], image_name)
                except RendererUnavailable as exc:
                    notes.append(f"3D models were not built: {exc}")
                    return [*out, {**entry, "base": None, "head": None}], images, notes
                if image and len(images) < MAX_IMAGES:
                    images[image_name] = image
                elif image:
                    facts.pop("image", None)
                entry[side] = facts
            out.append(entry)
    finally:
        await renderer.close()
    return out, images, notes


# ── review ─────────────────────────────────────────────────────────────


def collect_evidence(
    *,
    call: Callable[[str, dict[str, Any]], Any],
    project_id: str,
    repo: Path,
    pull: Optional[int],
    base: Optional[str],
    head: Optional[str],
    python: Optional[str],
    render: bool,
    log: Callable[[str], None],
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Evidence for a pull request (``pull``) or a local range (``base``..``head``)."""
    title, body, base_ref, head_ref = "", "", "", ""
    if pull:
        detail = call("get_project_pull", {"id": project_id, "number": pull}) or {}
        info = detail.get("pull") or {}
        if not info:
            raise ReviewError(detail.get("message") or f"pull request #{pull} not found")
        base_sha, head_sha = info["baseSha"], info["headSha"]
        title, body = info.get("title", ""), info.get("body", "")
        base_ref, head_ref = info.get("baseRef", ""), info.get("headRef", "")
        ensure_commits(repo, pull, [base_sha, head_sha])
        # The PR's base sha is its target branch tip; review what the PR adds.
        merge_base = git(repo, "merge-base", base_sha, head_sha, check=False) or base_sha
        base_sha = merge_base
        diff = [
            {
                "path": f["path"],
                "status": f["status"],
                "additions": f.get("additions"),
                "deletions": f.get("deletions"),
                "patch": f.get("patch"),
            }
            for f in detail.get("files") or []
        ]
    else:
        head_sha = git(repo, "rev-parse", head or "HEAD")
        base_rev = base or _default_base(repo)
        base_sha = git(repo, "merge-base", base_rev, head_sha)
        title = git(repo, "log", "-1", "--format=%s", head_sha)
        diff = local_diff(repo, base_sha, head_sha)
        head_ref = head or git(repo, "rev-parse", "--abbrev-ref", "HEAD", check=False)
        base_ref = base_rev

    template = (call("get_project_template", {"id": project_id}) or {}).get("template") or {}
    checks_payload = call("list_project_checks", {"id": project_id}) or {}
    checks = [
        {
            "requirement": c.get("requirement"),
            "verdict": c.get("verdict"),
            "commit": c.get("commit"),
            "stale": c.get("stale"),
        }
        for c in (checks_payload.get("checks") or [])[:200]
    ]

    notes: list[str] = []
    images: dict[str, bytes] = {}
    with tempfile.TemporaryDirectory(prefix="cadbuildr-review-") as tmp:
        base_dir, head_dir = Path(tmp) / "base", Path(tmp) / "head"
        log(f"Exporting {base_sha[:7]} (base) and {head_sha[:7]} (head)…")
        export_tree(repo, base_sha, base_dir)
        export_tree(repo, head_sha, head_dir)

        tables: list[dict[str, Any]] = []
        views = {v.get("table"): v.get("view") for v in template.get("views") or [] if v.get("table")}
        for name, table in (template.get("tables") or {}).items():
            kind = views.get(name) or ("requirements" if table.get("method") else "catalog")
            evidence = table_evidence(name, table, base_dir, head_dir, str(kind))
            if evidence:
                tables.append(evidence)

        models = models_to_review(template, diff)
        if render and models:
            log(f"Building {len(models)} model(s) at base and head with the headless renderer…")
            built, images, notes = asyncio.run(render_models(models, base_dir, head_dir, python, log))
        else:
            built = [{**m, "base": None, "head": None} for m in models]
            if not render:
                notes.append("3D models were not built (--no-render).")

    evidence = {
        "schema": EVIDENCE_SCHEMA,
        "pull": {
            "number": pull or 0,
            "title": title,
            "body": body,
            "base_sha": base_sha,
            "head_sha": head_sha,
            "base_ref": base_ref,
            "head_ref": head_ref,
        },
        "template": {"id": template.get("id"), "title": template.get("title"), "skills": template.get("skills") or []},
        "diff": diff,
        "models": built,
        "tables": tables,
        "checks": checks,
        "notes": notes,
    }
    return evidence, images


def _default_base(repo: Path) -> str:
    for candidate in ("origin/HEAD", "origin/main", "origin/master", "main", "master"):
        if subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", candidate],
            capture_output=True,
        ).returncode == 0:
            return candidate
    raise ReviewError("no base to compare with: pass --base")


SEVERITY_MARK = {"blocker": "BLOCKER", "major": "major", "minor": "minor", "note": "note"}


def print_review(review: dict[str, Any]) -> None:
    verdict = str(review.get("verdict") or "comment").replace("_", " ")
    print(f"Design review: {verdict}")
    if review.get("summary"):
        print(f"\n{review['summary']}\n")
    for finding in review.get("findings") or []:
        where = " · ".join(str(x) for x in (finding.get("model"), finding.get("path")) if x)
        line = f":{finding['line']}" if finding.get("line") else ""
        print(f"[{SEVERITY_MARK.get(finding.get('severity'), 'note')}] {finding.get('title')}" + (f"  ({where}{line})" if where else ""))
        if finding.get("body"):
            print(f"    {finding['body']}")
        if finding.get("suggestion"):
            print(f"    → {finding['suggestion']}")
    if not review.get("findings"):
        print("No findings.")


def print_evidence(evidence: dict[str, Any]) -> None:
    pull = evidence["pull"]
    print(f"Evidence for {pull['base_sha'][:7]}..{pull['head_sha'][:7]} ({len(evidence['diff'])} files changed)")
    for model in evidence["models"]:
        print(f"  model {model['title']} ({model['path']})")
        for side in ("base", "head"):
            facts = model.get(side)
            if facts is None:
                print(f"    {side}: (absent or not built)")
            elif not facts.get("ok"):
                print(f"    {side}: FAILED: {str(facts.get('error'))[:200]}")
            else:
                print(
                    f"    {side}: {facts.get('parts')} part(s), volume {facts.get('volume_mm3')} mm³, bbox {facts.get('bbox')}"
                )
    for table in evidence["tables"]:
        print(
            f"  table {table['name']} ({table['path']}): +{len(table['added'])} −{len(table['removed'])} ~{len(table['changed'])}"
            + (f", {len(table['lint'])} problem(s)" if table["lint"] else "")
        )
    for note in evidence["notes"]:
        print(f"  note: {note}")
