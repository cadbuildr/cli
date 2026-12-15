import pytest

from cadbuildr.cli import libs_pin
from cadbuildr.cli import main as cli

MONO = "https://github.com/acme/mono"
SHA = "5393a443d1c6096dc7478f9800496857ba097337"
FORGEJO = "https://git.example.org/acme"


def _pp(name, version, deps):
    return {"project": {"name": name, "version": version, "dependencies": deps}}


def _sources(files, tags=None, pypi=()):
    calls = []

    def read(repo, ref, sub):
        calls.append((repo, ref, sub))
        return files.get((repo, ref, sub))

    return (
        libs_pin.Sources(
            read_pyproject=read,
            tags=lambda repo: (tags or {}).get(repo, []),
            on_pypi=lambda req: req.name in pypi,
        ),
        calls,
    )


def test_parse_pin_refuses_branches() -> None:
    pin = libs_pin.parse_pin(
        f"cadbuildr-motion @ git+{MONO}@{SHA}#subdirectory=libs/cadbuildr/motion"
    )
    assert pin == libs_pin.GitPin(
        "cadbuildr-motion", MONO, SHA, "libs/cadbuildr/motion"
    )
    assert libs_pin.parse_pin("cadbuildr-stdlib>=0.6") is None
    with pytest.raises(libs_pin.PinError, match="tag or a commit"):
        libs_pin.parse_pin(f"x @ git+{MONO}@main")


def test_monorepo_siblings_pinned_at_the_same_sha() -> None:
    lib = "libs/cadbuildr"
    files = {
        (MONO, SHA, f"{lib}/machines"): _pp(
            "cadbuildr-machines",
            "0.1.0",
            [
                "cadbuildr-foundation>=0.3,<0.5",
                "cadbuildr-stdlib>=0.5,<0.7",
                "cadbuildr-cycles>=0.1",
            ],
        ),
        (MONO, SHA, f"{lib}/stdlib"): _pp(
            "cadbuildr-stdlib", "0.6.1", ["cadbuildr-foundation>=0.3,<0.5"]
        ),
        (MONO, SHA, f"{lib}/cycles"): _pp(
            "cadbuildr-cycles", "0.2.0", ["cadbuildr-stdlib>=0.5", "numpy>=2"]
        ),
    }
    src, _ = _sources(files)
    plan = libs_pin.plan_pins(
        {
            "project": {
                "dependencies": [
                    f"cadbuildr-machines @ git+{MONO}@{SHA}#subdirectory={lib}/machines"
                ]
            }
        },
        src,
    )
    assert [p.requirement() for p in plan.add] == [
        f"cadbuildr-stdlib @ git+{MONO}@{SHA}#subdirectory={lib}/stdlib",
        f"cadbuildr-cycles @ git+{MONO}@{SHA}#subdirectory={lib}/cycles",
    ]
    assert plan.unresolved == []


def test_sibling_repo_newest_matching_tag_and_pypi_skip() -> None:
    blum = f"{FORGEJO}/vendor-blum"
    files = {
        (f"{blum}.git", "v0.1.0", None): _pp(
            "cadbuildr-vendor-blum",
            "0.1.0",
            [
                "cadbuildr-woodworking>=0.5,<0.6",
                "cadbuildr-stdlib>=0.6",
                "cadbuildr-bom>=0.2",
            ],
        ),
        (f"{FORGEJO}/woodworking", "v0.5.1", None): _pp(
            "cadbuildr-woodworking", "0.5.1", []
        ),
    }
    tags = {
        f"{FORGEJO}/woodworking": ["v0.4.0", "v0.5.0", "v0.5.1", "v0.6.0", "nightly"]
    }
    src, _ = _sources(files, tags, pypi={"cadbuildr-bom"})
    plan = libs_pin.plan_pins(
        {
            "project": {
                "dependencies": [f"cadbuildr-vendor-blum @ git+{blum}.git@v0.1.0"]
            }
        },
        src,
    )
    assert [p.requirement() for p in plan.add] == [
        f"cadbuildr-woodworking @ git+{FORGEJO}/woodworking@v0.5.1"
    ]
    assert plan.on_pypi == ["cadbuildr-bom>=0.2"]
    assert plan.unresolved == [
        "cadbuildr-stdlib>=0.6 (needed by cadbuildr-vendor-blum): no PyPI release and no git source found"
    ]


def test_apply_pins_inserts_and_replaces_plain_entries() -> None:
    text = """[project]
name = "duck"
dependencies = [
    "cadbuildr-foundation>=0.4,<0.5",
    "cadbuildr-stdlib>=0.6",
]

[tool.uv]
dev-dependencies = []
"""
    pin = libs_pin.GitPin(
        "cadbuildr-stdlib", "https://github.com/cadbuildr/stdlib", "v0.6.0"
    )
    out = libs_pin.apply_pins(text, [pin], ["cadbuildr-foundation", "cadbuildr-stdlib"])
    assert '"cadbuildr-stdlib>=0.6"' not in out
    assert (
        '    "cadbuildr-stdlib @ git+https://github.com/cadbuildr/stdlib@v0.6.0",  # added by cadbuildr libs pin\n]'
        in out
    )
    assert out.endswith("[tool.uv]\ndev-dependencies = []\n")


def test_cli_wires_libs_pin(tmp_path, capsys) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\ndependencies = [\n]\n'
    )
    assert cli.main(["libs", "pin", "--dir", str(tmp_path), "--dry-run"]) == 0
    assert "nothing to pin" in capsys.readouterr().out


def test_monorepo_sibling_outside_range_is_explained() -> None:
    lib = "libs/cadbuildr"
    files = {
        (MONO, SHA, f"{lib}/machines"): _pp(
            "cadbuildr-machines", "0.1.0", ["cadbuildr-cycles>=0.1,<0.2"]
        ),
        (MONO, SHA, f"{lib}/cycles"): _pp("cadbuildr-cycles", "0.2.0", []),
    }
    src, _ = _sources(files)
    plan = libs_pin.plan_pins(
        {
            "project": {
                "dependencies": [
                    f"cadbuildr-machines @ git+{MONO}@{SHA}#subdirectory={lib}/machines"
                ]
            }
        },
        src,
    )
    assert plan.add == []
    assert plan.unresolved == [
        f"cadbuildr-cycles<0.2,>=0.1 (needed by cadbuildr-machines): {lib}/cycles at the same commit is 0.2.0, "
        "outside the range: fix cadbuildr-machines's requirement in the source repo"
    ]
