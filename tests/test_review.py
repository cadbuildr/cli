"""`cadbuildr pr` and `cadbuildr review`."""

import json
import subprocess
from pathlib import Path

import pytest

from cadbuildr.cli import main as cli
from cadbuildr.cli import review as engine

from test_cli import _GEAR, env, registry  # noqa: F401 - pytest fixtures


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    (root / "requirements").mkdir()
    (root / "requirements" / "requirements.csv").write_text(
        "id,statement,parent,method\nSYS-001,The bracket shall hold 5 kg,,test\n", encoding="utf-8"
    )
    (root / "bracket.py").write_text("WALL = 3\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    (root / "requirements" / "requirements.csv").write_text(
        "id,statement,parent,method\n"
        "SYS-001,The bracket shall hold 5 kg,,test\n"
        "SYS-002,The wall is thin,SYS-009,guess\n",
        encoding="utf-8",
    )
    (root / "bracket.py").write_text("WALL = 0.8\n", encoding="utf-8")
    (root / "tests").mkdir()
    (root / "tests" / "test_bracket.py").write_text("", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "Thinner wall")
    return root


TEMPLATE = {
    "template": {
        "id": "hardware-project",
        "title": "Hardware project",
        "skills": ["write-requirements", "review-design"],
        "models": {"assembly": {"title": "Assembly", "file": "assembly.py"}},
        "tables": {
            "requirements": {
                "path": "requirements/requirements.csv",
                "key": "id",
                "title": "statement",
                "parent": "parent",
                "method": "method",
            }
        },
        "views": [{"view": "requirements", "table": "requirements"}],
    }
}


def test_requirement_problems() -> None:
    rows = [
        {"id": "A", "statement": "x shall y", "parent": "", "method": "test"},
        {"id": "B", "statement": "no modal", "parent": "Z", "method": "guess"},
        {"id": "A", "statement": "shall shall", "parent": "", "method": ""},
    ]
    problems = {(p["id"], p["problem"]) for p in engine.requirement_problems(rows, "id", "statement", "parent", "method")}
    assert ("B", "no 'shall'") in problems
    assert ("B", "unknown method 'guess'") in problems
    assert ("B", "parent Z is not in the table") in problems
    assert ("A", "more than one 'shall'") in problems
    assert ("A", "no verification method") in problems
    assert ("A", "id used twice") in problems


def test_models_to_review_skips_tests_and_init() -> None:
    diff = [
        {"path": "bracket.py", "status": "modified"},
        {"path": "tests/test_bracket.py", "status": "added"},
        {"path": "pkg/__init__.py", "status": "modified"},
        {"path": "new_part.py", "status": "added"},
    ]
    models = engine.models_to_review(TEMPLATE["template"], diff)
    assert [(m["name"], m["at_base"], m["at_head"]) for m in models] == [
        ("assembly", True, True),
        ("bracket.py", True, True),
        ("new_part.py", False, True),
    ]


def test_review_local_range_no_llm(registry, monkeypatch, capsys, repo) -> None:  # noqa: F811
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["get_project_template"] = TEMPLATE
    registry.replies["list_project_checks"] = {"checks": []}
    base = _git(repo, "rev-parse", "HEAD~1")
    code = cli.main(
        ["review", "-R", _GEAR["id"], "--dir", str(repo), "--base", base, "--no-render", "--no-llm", "--json"]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    evidence = payload["evidence"]
    assert evidence["schema"] == engine.EVIDENCE_SCHEMA
    assert evidence["pull"]["number"] == 0
    assert {d["path"] for d in evidence["diff"]} == {"bracket.py", "requirements/requirements.csv", "tests/test_bracket.py"}
    table = evidence["tables"][0]
    assert table["added"] == ["SYS-002"]
    assert {p["problem"] for p in table["lint"]} >= {"no 'shall'", "unknown method 'guess'", "parent SYS-009 is not in the table"}
    assert [m["name"] for m in evidence["models"]] == ["assembly", "bracket.py"]
    assert "3D models were not built (--no-render)." in evidence["notes"]


def test_review_writes_and_posts(registry, monkeypatch, capsys, repo) -> None:  # noqa: F811
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    base = _git(repo, "rev-parse", "HEAD~1")
    head = _git(repo, "rev-parse", "HEAD")
    registry.replies["get_project_template"] = TEMPLATE
    registry.replies["list_project_checks"] = {"checks": []}
    registry.replies["get_project_pull"] = {
        "pull": {"number": 4, "title": "Thinner wall", "body": "", "baseSha": base, "headSha": head, "baseRef": "main", "headRef": "thin"},
        "files": [{"path": "bracket.py", "status": "modified", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-WALL = 3\n+WALL = 0.8"}],
    }
    registry.replies["write_design_review"] = {
        "ok": True,
        "remaining": 29,
        "review": {
            "id": "rev1",
            "verdict": "request_changes",
            "summary": "The wall drops to 0.8 mm.",
            "findings": [{"severity": "blocker", "title": "Wall below printable", "body": "0.8 mm", "path": "bracket.py", "line": 1}],
        },
    }
    registry.replies["post_design_review"] = {"ok": True, "url": "https://git.example/ada/gear/pulls/4", "inline_comments": 1}
    assert cli.main(["review", "-R", _GEAR["id"], "--dir", str(repo), "--pr", "4", "--no-render", "--post"]) == 0
    out = capsys.readouterr().out
    assert "Design review: request changes" in out
    assert "[BLOCKER] Wall below printable" in out
    assert "Posted: https://git.example/ada/gear/pulls/4" in out
    names = [c["name"] for c in registry]
    assert names[-2:] == ["write_design_review", "post_design_review"]
    written = next(c for c in registry if c["name"] == "write_design_review")["body"]
    assert written["evidence"]["pull"]["number"] == 4
    assert written["tier"] == "medium" and written["trigger"] == "cli"


def test_review_post_needs_pr(registry, monkeypatch, capsys, repo) -> None:  # noqa: F811
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    assert cli.main(["review", "-R", _GEAR["id"], "--dir", str(repo), "--post"]) != 0


def test_pr_list_and_browse(registry, monkeypatch, capsys) -> None:  # noqa: F811
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_project_pulls"] = {
        "pulls": [{"number": 4, "title": "Thinner wall", "state": "open", "draft": False, "headRef": "thin", "baseRef": "main", "author": "ada"}]
    }
    assert cli.main(["pr", "list", "-R", _GEAR["id"]]) == 0
    assert "#4" in capsys.readouterr().out
    assert registry[-1]["body"] == {"id": _GEAR["id"], "state": "open"}
    registry.replies["list_projects"] = {"projects": [_GEAR]}
    registry.replies["get_project"] = {"project": _GEAR}
    assert cli.main(["pr", "browse", "4", "-R", "ada/gear", "-n"]) == 0
    assert capsys.readouterr().out.strip() == "https://hub.example/projects/ada/gear/pulls/4"
