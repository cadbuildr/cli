"""`cadbuildr --help` lists only user-facing groups, each with a real one-line summary."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from cadbuildr.cli import main as cli

REGISTRY = [
    {
        "name": f"{g}_{v}",
        "group": g,
        "verb": v,
        "groupDescription": f"The {g} group, described by the Hub",
        "description": "Does it.",
        "inputSchema": {},
    }
    for g, v in [
        ("org", "list"),
        ("team", "list"),
        ("session", "list"),
        ("task", "list"),
    ]
]


def _plugin(calls: list, code=None) -> SimpleNamespace:
    def run():
        calls.append(list(sys.argv))
        return code

    return SimpleNamespace(
        name="extra",
        value="x:main",
        dist=SimpleNamespace(name="some-package"),
        load=lambda: run,
    )


def _help(monkeypatch, capsys, plugins: dict) -> str:
    monkeypatch.setattr(cli, "plugin_commands", lambda: plugins)
    with pytest.raises(SystemExit):
        cli.build_parser(REGISTRY).parse_args(["--help"])
    return " ".join(capsys.readouterr().out.split())


def test_no_plugin_no_extra_group(monkeypatch, capsys) -> None:
    out = _help(monkeypatch, capsys, {})
    assert "Commands added by" not in out


def test_a_plugin_command_is_listed_with_its_package(monkeypatch, capsys) -> None:
    out = _help(monkeypatch, capsys, {"extra": _plugin([])})
    assert "extra Commands added by the some-package package." in out


def test_registry_groups_take_the_hubs_help(monkeypatch, capsys) -> None:
    out = _help(monkeypatch, capsys, {})
    for group in ("org", "team", "session", "task"):
        assert f"{group} commands" not in out
        assert f"The {group} group, described by the Hub" in out


def test_a_plugin_command_runs_as_its_console_script_would(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(
        cli, "plugin_commands", lambda: {"extra": _plugin(calls, code=3)}
    )
    monkeypatch.setattr(sys, "argv", ["cadbuildr"])
    assert cli.main(["extra", "run", "--flag"]) == 3
    assert calls == [["cadbuildr extra", "run", "--flag"]]


def test_a_plugin_cannot_take_a_hand_written_name(monkeypatch) -> None:
    from importlib import metadata

    entries = [SimpleNamespace(name=n) for n in ("project", "mcp", "help", "extra")]
    monkeypatch.setattr(metadata, "entry_points", lambda group: entries)
    assert list(cli.plugin_commands()) == ["extra"]
