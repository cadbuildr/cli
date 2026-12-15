import io
import json
import os
import subprocess
import time

import pytest

from cadbuildr.cli import git_auth, main as cli_main


class FakeResp:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, status=200, payload=None):
        self.calls = []
        self.status = status
        self.payload = payload or {
            "token": "cbv1.x.y",
            "username": "cadbuildr",
            "expires_at": time.time() + 3600,
        }

    def post(self, url, headers=None, timeout=None, **_):
        self.calls.append((url, headers))
        return FakeResp(self.status, self.payload)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CADBUILDR_TOKEN", "cbmcp_test")
    monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
    return tmp_path


def _helper(stdin_text, session, hub="https://hub.example.com", op="get"):
    out = io.StringIO()
    rc = git_auth.git_credential(
        op,
        hub_url=hub,
        cli_token=lambda: "cbmcp_test",
        stdin=io.StringIO(stdin_text),
        stdout=out,
        session=session,
    )
    return rc, out.getvalue()


def test_helper_answers_for_the_hub_with_a_git_token():
    session = FakeSession()
    rc, out = _helper(
        "protocol=https\nhost=hub.example.com\npath=git/cadbuildr/motion\n\n", session
    )
    assert rc == 0
    assert "username=cadbuildr\n" in out and "password=cbv1.x.y\n" in out
    assert "password_expiry_utc=" in out
    url, headers = session.calls[0]
    assert url == "https://hub.example.com/api/v1/git/token"
    assert headers["Authorization"] == "Bearer cbmcp_test"


def test_helper_caches_the_token_privately():
    session = FakeSession()
    _helper("protocol=https\nhost=hub.example.com\n\n", session)
    _helper("protocol=https\nhost=hub.example.com\n\n", session)
    assert len(session.calls) == 1
    cache = git_auth._token_cache_path()
    assert oct(cache.stat().st_mode & 0o777) == "0o600"


def test_helper_ignores_other_hosts_and_operations():
    session = FakeSession()
    assert _helper("protocol=https\nhost=github.com\n\n", session) == (0, "")
    assert _helper("protocol=https\nhost=hub.example.com\n\n", session, op="store") == (
        0,
        "",
    )
    assert session.calls == []


def test_helper_stays_silent_when_the_hub_refuses():
    rc, out = _helper(
        "protocol=https\nhost=hub.example.com\n\n", FakeSession(status=401, payload={})
    )
    assert (rc, out) == (0, "")


def test_setup_git_config_entries():
    entries = git_auth.git_config_entries(
        "https://hub.example.com",
        "https://git.example.org",
        "!cadbuildr auth git-credential",
    )
    assert entries == [
        [
            "--replace-all",
            "url.https://hub.example.com/git/.insteadOf",
            "https://git.example.org/",
        ],
        ["--replace-all", "credential.https://hub.example.com.helper", ""],
        [
            "--add",
            "credential.https://hub.example.com.helper",
            "!cadbuildr auth git-credential",
        ],
    ]


def test_setup_git_writes_global_config_git_understands(isolated):
    gitconfig = isolated / ".gitconfig"
    git_auth.setup_git(
        "https://hub.example.com",
        forgejo_url="https://git.example.org",
        helper="!cadbuildr auth git-credential",
    )
    git_auth.setup_git(
        "https://hub.example.com",
        forgejo_url="https://git.example.org",
        helper="!cadbuildr auth git-credential",
    )  # idempotent
    helpers = subprocess.run(
        [
            "git",
            "config",
            "--global",
            "--get-all",
            "credential.https://hub.example.com.helper",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert helpers == ["", "!cadbuildr auth git-credential"]
    repo = isolated / "r"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "o",
            "https://git.example.org/cadbuildr/motion",
        ],
        check=True,
    )
    fetch = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "o"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert fetch == "https://hub.example.com/git/cadbuildr/motion"
    assert gitconfig.exists()


def test_cli_wiring(isolated, monkeypatch, capsys):
    monkeypatch.setenv("CADBUILDR_HUB_URL", "https://hub.example.com")
    calls = []
    monkeypatch.setattr(
        git_auth,
        "setup_git",
        lambda hub, forgejo_url, helper=None: calls.append((hub, forgejo_url))
        or ["git config --global x y"],
    )
    monkeypatch.setattr(
        git_auth,
        "git_host_from_hub",
        lambda hub, token, session=None: "https://git.example.org/",
    )
    assert cli_main.main(["auth", "setup-git"]) == 0
    assert (
        cli_main.main(["auth", "setup-git", "--git-host", "https://other.example.org"])
        == 0
    )
    assert calls == [
        ("https://hub.example.com", "https://git.example.org/"),
        ("https://hub.example.com", "https://other.example.org"),
    ]
    monkeypatch.setattr(
        "sys.stdin", io.StringIO("protocol=https\nhost=other.example.com\n\n")
    )
    capsys.readouterr()
    assert cli_main.main(["auth", "git-credential", "get"]) == 0
    assert capsys.readouterr().out == ""  # not our host: nothing on stdout


def test_git_credential_is_hidden_from_help(capsys):
    with pytest.raises(SystemExit):
        cli_main.main(["auth", "--help"])
    out = capsys.readouterr().out
    assert "setup-git" in out and "git-credential" not in out


def test_git_host_comes_from_the_hub():
    session = FakeSession(
        payload={"token": "t", "forgejo_base_url": "https://git.example.org"}
    )
    assert (
        git_auth.git_host_from_hub(
            "https://hub.example.com", "cbmcp_test", session=session
        )
        == "https://git.example.org/"
    )
    with pytest.raises(git_auth.GitAuthError):
        git_auth.git_host_from_hub(
            "https://hub.example.com", "x", session=FakeSession(status=401, payload={})
        )
