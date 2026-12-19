import base64
import hashlib
import io
import json
import subprocess
import time

import pytest

from cadbuildr.cli import artifacts, auth, config, hub, main as cli, output


class _Resp:
    def __init__(self, status: int, payload=None, body: bytes = b"") -> None:
        self.status_code = status
        self._payload = payload
        self.text = ""
        self.body = body

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise OSError(self.status_code)

    def iter_content(self, _n):
        yield self.body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class _Session:
    def __init__(self, resp: _Resp) -> None:
        self.resp = resp
        self.calls: list[dict] = []

    def post(self, url: str, **kwargs) -> _Resp:
        self.calls.append({"url": url, **kwargs})
        return self.resp


REGISTRY = [
    {
        "name": "list_sessions",
        "group": "session",
        "verb": "list",
        "description": "List sessions. More text.",
        "inputSchema": {"type": "object", "properties": {"limit": {"type": "number"}}},
    },
    {
        "name": "get_me",
        "group": "auth",
        "verb": "whoami",
        "description": "Who am I.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "create_session",
        "group": "session",
        "verb": "create",
        "description": "Start a session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string"},
                "repo_url": {"type": "string"},
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "transfer_project",
        "group": "project",
        "verb": "transfer",
        "description": "Transfer a project.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repository_id": {"type": "string"},
                "new_owner": {"type": "string"},
            },
            "required": ["repository_id", "new_owner"],
        },
    },
    # The registry never shadows hand-written commands.
    {
        "name": "publish_project",
        "group": "project",
        "verb": "publish",
        "description": "x",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_libraries",
        "group": "library",
        "verb": "list",
        "description": "x",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("CADBUILDR_HUB_URL", "https://hub.example")
    monkeypatch.delenv("CADBUILDR_TOKEN", raising=False)
    return tmp_path


class _Calls(list):
    replies: dict


@pytest.fixture
def registry(env, monkeypatch):
    """Fake Hub: the registry, plus canned replies per command name."""
    monkeypatch.setattr(hub, "fetch_registry", lambda hub_url, **_: REGISTRY)
    calls = _Calls()
    replies: dict = {}

    def fake_invoke(**kwargs):
        calls.append(kwargs)
        reply = replies.get(kwargs["name"], {"ok": True})
        return (reply[0], reply[1]) if isinstance(reply, tuple) else (200, reply)

    monkeypatch.setattr(hub, "invoke", fake_invoke)
    calls.replies = replies
    return calls


# ── publish ────────────────────────────────────────────────────────────


def test_publish_posts_to_hub() -> None:
    session = _Session(_Resp(201, {"created": True, "project": {"name": "gear"}}))
    status, payload = hub.publish(
        hub_url="https://hub.example/",
        token="t",
        repo_url="https://github.com/ada/gear",
        visibility="private",
        session=session,
    )
    assert status == 201 and payload["created"] is True
    call = session.calls[0]
    assert call["url"] == "https://hub.example/api/v1/projects/publish"
    assert call["json"] == {
        "repo_url": "https://github.com/ada/gear",
        "visibility": "private",
    }
    assert call["headers"]["Authorization"] == "Bearer t"


def test_local_folder_is_refused(tmp_path, capsys, monkeypatch, registry) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    code = cli.main(
        ["project", "publish", "--dir", str(repo), "--visibility", "private"]
    )
    assert code == 2
    assert "local folders stay local" in capsys.readouterr().err


def _git_repo(path, remote="git@github.com:ada/gear.git"):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", "-C", str(path), "remote", "add", "origin", remote], check=True
    )
    return path


def test_reads_the_folder_remote(tmp_path) -> None:
    assert hub.git_remote_url(str(_git_repo(tmp_path))) == "git@github.com:ada/gear.git"


@pytest.mark.parametrize(
    "remote,https",
    [
        ("git@github.com:ada/gear.git", "https://github.com/ada/gear.git"),
        (
            "ssh://git@git.example.org:2222/ada/gear.git",
            "https://git.example.org/ada/gear.git",
        ),
        ("https://user:pw@github.com/ada/gear", "https://github.com/ada/gear"),
        ("https://github.com/ada/gear", "https://github.com/ada/gear"),
    ],
)
def test_https_remote(remote, https) -> None:
    assert hub.https_remote(remote) == https


def test_requires_a_subcommand(registry) -> None:
    with pytest.raises(SystemExit):
        cli.main([])


def _library_repo(tmp_path):
    (tmp_path / "examples").mkdir()
    (tmp_path / "examples" / "demo.py").write_text("print('demo')\n")
    (tmp_path / "pyproject.toml").write_text(
        """[project]
name = "acme-gripper"
version = "1.2.0"

[tool.cadbuildr.library]
import_root = "acme.gripper"
keywords = ["gripper", "robot hand"]
version_spec = ">=1.2,<2"
example = "examples/demo.py"
"""
    )
    return tmp_path


def test_library_metadata_reads_the_pyproject(tmp_path) -> None:
    assert hub.library_metadata(str(_library_repo(tmp_path))) == {
        "distribution": "acme-gripper",
        "import_root": "acme.gripper",
        "keywords": ["gripper", "robot hand"],
        "version_spec": ">=1.2,<2",
        "example_snippet": "print('demo')\n",
    }


def test_library_metadata_reads_the_import_root_from_the_entry_point(tmp_path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        """[project]
name = "cadbuildr-vendor-feetech"

[project.entry-points."cadbuildr.libraries"]
feetech = "cadbuildr_vendor_feetech"
"""
    )
    assert hub.library_metadata(str(tmp_path)) == {
        "distribution": "cadbuildr-vendor-feetech",
        "import_root": "cadbuildr_vendor_feetech",
    }


def test_library_metadata_without_pyproject_is_none(tmp_path) -> None:
    assert hub.library_metadata(str(tmp_path)) is None


@pytest.mark.parametrize("argv", [["project", "publish"], ["library", "publish"]])
def test_publish_sends_the_library_table(argv, registry, tmp_path, monkeypatch) -> None:
    (tmp_path / "lib").mkdir()
    repo = _library_repo(tmp_path / "lib")
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    sent = {}

    def fake_publish(**kwargs):
        sent.update(kwargs)
        return 200, {"created": False, "project": {"name": "gripper"}}

    monkeypatch.setattr(hub, "publish", fake_publish)
    code = cli.main(
        [*argv, "--dir", str(repo), "--repo-url", "https://github.com/acme/gripper"]
    )
    assert code == 0
    assert sent["library"]["distribution"] == "acme-gripper"
    assert sent["library"]["import_root"] == "acme.gripper"
    if argv[0] == "library":
        assert sent["kind"] == "library"


# ── generated commands ─────────────────────────────────────────────────


def test_generated_command_posts_schema_args(registry, monkeypatch) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    code = cli.main(
        ["session", "create", "--prompt", "a gear", "--repo-url", "https://g/x"]
    )
    assert code == 0
    assert registry == [
        {
            "hub_url": "https://hub.example",
            "token": "t",
            "name": "create_session",
            "body": {"prompt": "a gear", "repo_url": "https://g/x"},
            "session": registry[0]["session"],
        }
    ]


def test_generated_numbers_and_raw_args(registry, monkeypatch) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    assert cli.main(["session", "list", "--limit", "5", "--args", '{"x": 1}']) == 0
    assert registry[0]["name"] == "list_sessions"
    assert registry[0]["body"] == {"x": 1, "limit": 5}


def test_project_scoped_command_defaults_to_the_folder(
    registry, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    repo = _git_repo(tmp_path / "repo", "git@github.com:ada/gear.git")
    registry.replies["resolve_project"] = {"project": {"id": "c" + "x" * 24}}
    argv = ["project", "transfer", "--new-owner", "acme", "--dir", str(repo)]
    assert cli.main(argv) == 0
    assert [c["name"] for c in registry] == ["resolve_project", "transfer_project"]
    assert registry[0]["body"] == {"repo_url": "https://github.com/ada/gear.git"}
    assert registry[1]["body"] == {"new_owner": "acme", "repository_id": "c" + "x" * 24}


def test_project_scoped_command_takes_an_explicit_id(registry, monkeypatch) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    pid = "c" + "y" * 24
    assert cli.main(["project", "transfer", "--new-owner", "acme", "-R", pid]) == 0
    assert [c["name"] for c in registry] == ["transfer_project"]
    assert registry[0]["body"]["repository_id"] == pid


def test_required_schema_args_are_enforced(registry, monkeypatch) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    with pytest.raises(SystemExit):
        cli.main(["session", "create"])


def test_json_flag_anywhere_and_table_output(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_projects"] = {
        "projects": [
            {
                "id": "c1",
                "name": "gear",
                "visibility": "PRIVATE",
                "description": "x",
                "url": "https://github.com/ada/gear.git",
            }
        ]
    }
    assert cli.main(["--json", "project", "list"]) == 0
    assert json.loads(capsys.readouterr().out)["projects"][0]["name"] == "gear"
    assert cli.main(["project", "list"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert {"NAME", "VISIBILITY"} <= set(out[0].split())
    assert {"ada/gear", "private"} <= set(out[1].split())


def test_json_fields_jq_and_template(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_projects"] = {
        "projects": [{"id": "c1", "name": "gear", "url": "https://github.com/ada/gear"}]
    }
    assert cli.main(["project", "list", "--json", "id,nameWithOwner"]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"id": "c1", "nameWithOwner": "ada/gear"}
    ]
    assert cli.main(["project", "list", "-t", "{{.nameWithOwner}} {{.id}}\n"]) == 0
    assert capsys.readouterr().out == "ada/gear c1\n"
    assert cli.main(["project", "list", "--json", "nope"]) == 1
    assert "nope" in capsys.readouterr().err


def test_hub_401_exits_4_with_the_message(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["get_me"] = (401, {"error": "unauthorized"})
    assert cli.main(["auth", "whoami"]) == 4
    assert "unauthorized (HTTP 401)" in capsys.readouterr().err


def test_auth_login_saves_key_for_generated_commands(
    registry, monkeypatch, env
) -> None:
    assert cli.main(["auth", "whoami"]) == 4  # gh: 4 = auth required
    monkeypatch.setattr("sys.stdin", io.StringIO("cbmcp_abc\n"))
    assert cli.main(["auth", "login", "--with-token"]) == 0
    creds = env / "config" / "cadbuildr" / "credentials.json"
    assert oct(creds.stat().st_mode & 0o777) == "0o600"
    assert cli.main(["auth", "whoami"]) == 0
    assert registry[-1]["token"] == "cbmcp_abc" and registry[-1]["name"] == "get_me"
    assert cli.main(["auth", "status"]) == 0
    assert cli.main(["auth", "logout"]) == 0
    assert not creds.exists()
    assert cli.main(["auth", "status"]) == 1


def test_legacy_token_flag_still_saves(registry, env) -> None:
    assert cli.main(["auth", "login", "--token", "cbmcp_abc"]) == 0
    assert config.load_credentials()["token"] == "cbmcp_abc"


def test_fetch_registry_caches_and_falls_back(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    class _Get:
        def __init__(self) -> None:
            self.n = 0
            self.fail = False

        def get(self, url, **_):
            self.n += 1
            if self.fail:
                raise OSError("offline")
            return _Resp(200, {"version": "1", "commands": REGISTRY})

    session = _Get()
    assert hub.fetch_registry("https://h", session=session) == REGISTRY
    assert hub.fetch_registry("https://h", session=session) == REGISTRY
    assert session.n == 1  # second call served from the cache
    session.fail = True
    assert hub.fetch_registry("https://h", session=session, refresh=True) == REGISTRY
    # A cache for another Hub is never used.
    assert hub.fetch_registry("https://other", session=session, refresh=True) == []


def test_login_redirect_is_reported(registry, monkeypatch) -> None:
    assert hub._payload(_Resp(307))["message"].startswith(
        "the Hub sent the CLI to its login page"
    )


# ── browser sign-in ────────────────────────────────────────────────────


def test_browser_login_paste_flow_exchanges_the_code(env) -> None:
    printed: list[str] = []
    session = _Session(
        _Resp(
            200,
            {
                "access_token": "cbmcp_at.a",
                "refresh_token": "cbmcp_rt.r",
                "expires_in": 3600,
            },
        )
    )

    def read_line(_prompt: str) -> str:
        url = next(line for line in printed if "/oauth/authorize?" in line).strip()
        q = dict(p.split("=", 1) for p in url.split("?", 1)[1].split("&"))
        assert (
            q["client_id"] == "cadbuildr-cli" and q["code_challenge_method"] == "S256"
        )
        redirect = q["redirect_uri"].replace("%3A", ":").replace("%2F", "/")
        return f"{redirect}?code=abc&state={q['state']}"

    auth.login_browser(
        "https://hub.example",
        open_browser=False,
        out=printed.append,
        read_line=read_line,
        session=session,
    )
    form = session.calls[0]["data"]
    assert session.calls[0]["url"] == "https://hub.example/api/mcp/token"
    assert form["grant_type"] == "authorization_code" and form["code"] == "abc"
    challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(form["code_verifier"].encode()).digest()
        )
        .rstrip(b"=")
        .decode()
    )
    assert challenge in next(line for line in printed if "/oauth/authorize?" in line)
    creds = config.load_credentials()
    assert (
        creds["access_token"] == "cbmcp_at.a" and creds["refresh_token"] == "cbmcp_rt.r"
    )
    assert auth.resolve_token() == "cbmcp_at.a"


def test_redirect_with_the_wrong_state_is_refused() -> None:
    with pytest.raises(auth.AuthError, match="state mismatch"):
        auth.code_from_redirect("http://127.0.0.1:1/callback?code=x&state=evil", "good")
    with pytest.raises(auth.AuthError, match="not approved"):
        auth.code_from_redirect(
            "http://127.0.0.1:1/callback?error=access_denied&state=good", "good"
        )


def test_expired_access_token_is_refreshed(env) -> None:
    config.save_credentials(
        {
            "hub_url": "https://hub.example",
            "access_token": "old",
            "refresh_token": "rt1",
            "expires_at": time.time() - 5,
        }
    )
    session = _Session(
        _Resp(200, {"access_token": "new", "refresh_token": "rt2", "expires_in": 3600})
    )
    assert auth.resolve_token(session=session) == "new"
    assert session.calls[0]["data"]["grant_type"] == "refresh_token"
    assert session.calls[0]["data"]["refresh_token"] == "rt1"
    assert config.load_credentials()["refresh_token"] == "rt2"


def test_dead_refresh_token_means_signed_out(env) -> None:
    config.save_credentials(
        {
            "hub_url": "https://hub.example",
            "access_token": "old",
            "refresh_token": "rt1",
            "expires_at": 0,
        }
    )
    session = _Session(_Resp(400, {"error": "invalid_grant"}))
    assert auth.resolve_token(session=session) == ""


# ── artifacts ──────────────────────────────────────────────────────────


class _StorageSession:
    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.puts: list[dict] = []
        self.files = files or {}

    def put(self, url, data, headers, timeout):
        self.puts.append({"url": url, "data": data.read(), "headers": headers})
        return _Resp(200, {})

    def get(self, url, stream=False, timeout=None):
        return _Resp(200, body=self.files[url])


def test_artifact_upload_runs_create_put_finalize(
    registry, monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    repo = _git_repo(tmp_path / "repo", "git@github.com:ada/gear.git")
    step = repo / "bracket.step"
    step.write_bytes(b"ISO-10303-21;")
    registry.replies["resolve_project"] = {
        "project": {"id": "c" + "x" * 24, "name": "gear"}
    }
    registry.replies["create_artifact_upload"] = {
        "status": "upload",
        "upload_url": "https://storage/put",
        "upload_headers": {"x-goog-hash": "md5=…"},
    }
    registry.replies["finalize_artifact_upload"] = {"artifact": {"kind": "step"}}
    storage = _StorageSession()
    code = cli.main(
        ["artifact", "upload", str(step), "--dir", str(repo)], session=_Wrap(storage)
    )
    assert code == 0, capsys.readouterr().err
    names = [c["name"] for c in registry]
    assert names == [
        "resolve_project",
        "create_artifact_upload",
        "finalize_artifact_upload",
    ]
    assert registry[0]["body"] == {"repo_url": "https://github.com/ada/gear.git"}
    create = registry[1]["body"]
    assert create["kind"] == "step" and create["content_type"] == "model/step"
    assert create["sha256"] == hashlib.sha256(b"ISO-10303-21;").hexdigest()
    assert (
        create["md5_b64"]
        == base64.b64encode(hashlib.md5(b"ISO-10303-21;").digest()).decode()
    )
    assert storage.puts[0]["data"] == b"ISO-10303-21;"
    assert storage.puts[0]["headers"]["x-goog-hash"] == "md5=…"
    assert registry[2]["body"]["sha256"] == create["sha256"]
    assert "uploaded" in capsys.readouterr().out


def test_artifact_upload_skips_stored_content(registry, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    f = tmp_path / "a.stl"
    f.write_bytes(b"solid")
    registry.replies["create_artifact_upload"] = {"status": "exists"}
    storage = _StorageSession()
    code = cli.main(
        ["artifact", "upload", str(f), "--project", "c" + "y" * 24, "--json"],
        session=_Wrap(storage),
    )
    assert code == 0
    assert storage.puts == []
    assert [c["name"] for c in registry] == [
        "create_artifact_upload",
        "finalize_artifact_upload",
    ]


def test_artifact_upload_sends_links_and_category(
    registry, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    f = tmp_path / "modal.html"
    f.write_text("<p>ok</p>")
    registry.replies["create_artifact_upload"] = {"status": "exists"}
    target = [str(f), "--project", "c" + "y" * 24, "--kind", "report"]
    code = cli.main(
        ["artifact", "upload", *target, "--category", "test"]
        + ["--link", "verifies=REQ-012", "--link", "about=SUB-legs"],
        session=_Wrap(_StorageSession()),
    )
    assert code == 0
    sent = registry[-1]["body"]
    assert sent["category"] == "test"
    assert sent["links"] == [
        {"rel": "verifies", "to": "REQ-012"},
        {"rel": "about", "to": "SUB-legs"},
    ]
    assert cli.main(["artifact", "upload", *target, "--link", "REQ-012"]) == 1


class _Wrap:
    """A requests-like session: storage calls go to the fake, nothing else is reached."""

    def __init__(self, storage) -> None:
        self.storage = storage

    def put(self, *a, **k):
        return self.storage.put(*a, **k)

    def get(self, *a, **k):
        return self.storage.get(*a, **k)


def test_artifact_download_by_name_checks_sha(registry, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    data = b"solid gear"
    sha = hashlib.sha256(data).hexdigest()
    registry.replies["list_projects"] = {
        "projects": [{"id": "c" + "z" * 24, "name": "gear"}]
    }
    registry.replies["list_artifacts"] = {
        "artifacts": [
            {
                "kind": "stl",
                "s3_key": f"sha256/{sha}/gear.stl",
                "sha256": sha,
                "download_url": "https://s/gear",
            },
            {
                "kind": "log",
                "s3_key": "sha256/ab/run.log",
                "sha256": "ab" * 32,
                "download_url": "https://s/log",
            },
        ]
    }
    storage = _StorageSession({"https://s/gear": data})
    out = tmp_path / "out"
    code = cli.main(
        ["artifact", "download", "gear.stl", "-p", "gear", "-o", f"{out}/"],
        session=_Wrap(storage),
    )
    assert code == 0
    assert (out / "gear.stl").read_bytes() == data
    assert registry[1]["body"] == {"repository_id": "c" + "z" * 24}


def test_artifact_download_refuses_a_corrupt_file(tmp_path) -> None:
    storage = _StorageSession({"u": b"tampered"})
    with pytest.raises(artifacts.CliError, match="sha256 mismatch"):
        artifacts.download(
            {"download_url": "u", "sha256": "0" * 64, "s3_key": "x/a.stl"},
            tmp_path,
            session=storage,
        )
    assert list(tmp_path.iterdir()) == []


def test_pick_by_sha_prefix_and_unknown_name() -> None:
    arts = [{"sha256": "abcdef1" + "0" * 57, "s3_key": "k/a.stl"}]
    assert artifacts.pick(arts, "abcdef1")["s3_key"] == "k/a.stl"
    with pytest.raises(artifacts.CliError, match="have: a.stl"):
        artifacts.pick(arts, "b.stl")


def test_project_name_must_be_unique(registry, monkeypatch) -> None:
    calls = []

    def call(name, body):
        calls.append(name)
        return {"projects": [{"id": "1", "name": "Gear"}, {"id": "2", "name": "gear"}]}

    with pytest.raises(artifacts.CliError, match="2 projects match"):
        artifacts.resolve_project(call, "gear")


# ── libraries ──────────────────────────────────────────────────────────

LIBS = {
    "libraries": [
        {
            "id": "stdlib",
            "pypi_name": "cadbuildr-stdlib",
            "version_spec": ">=0.6",
            "description": "Fasteners, bearings",
            "keywords": ["bolt"],
            "pypi": "cadbuildr-stdlib",
            "owner": "cadbuildr",
            "visibility": "public",
            "import_root": "cadbuildr.stdlib",
        },
        {
            "id": "jewelry",
            "pypi_name": "cadbuildr-jewelry",
            "description": "Rings",
            "keywords": [],
        },
    ]
}


def test_library_list_and_search(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_libraries"] = LIBS
    assert cli.main(["library", "list", "--search", "bolt"]) == 0
    out = capsys.readouterr().out
    assert "cadbuildr-stdlib" in out and "jewelry" not in out


def test_library_show_prints_the_install_line(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_libraries"] = LIBS
    assert cli.main(["library", "show", "cadbuildr-stdlib"]) == 0
    assert "cadbuildr-stdlib>=0.6" in capsys.readouterr().out
    assert cli.main(["library", "show", "jewelry"]) == 0
    assert "cadbuildr-jewelry @ git+<repo-url>@<tag>" in capsys.readouterr().out


def test_library_list_on_an_older_hub(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_libraries"] = (
        404,
        {"ok": False, "error": "unknown_command"},
    )
    assert cli.main(["library", "list"]) == 1
    assert "no library catalog command" in capsys.readouterr().err


# ── output ─────────────────────────────────────────────────────────────


def test_render_key_values_and_empty_lists() -> None:
    buf = io.StringIO()
    output.render({"user": {"email": "a@b"}, "ok": True}, stream=buf)
    assert "email  a@b" in buf.getvalue()
    buf = io.StringIO()
    output.render({"projects": []}, stream=buf)
    assert buf.getvalue().strip() == "(none)"


def test_version() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0


# ── curate ─────────────────────────────────────────────────────────────


def test_project_curate_sends_only_the_given_fields(
    registry, monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    repo = _git_repo(tmp_path / "repo", "git@github.com:ada/gear.git")
    session = _Session(
        _Resp(200, {"projects": [{"name": "gear", "hub": {"featured": True}}]})
    )
    code = cli.main(
        [
            "project",
            "curate",
            "--dir",
            str(repo),
            "--featured",
            "--suggested-prompt",
            "",
        ],
        session=session,
    )
    assert code == 0, capsys.readouterr().err
    call = session.calls[0]
    assert call["url"] == "https://hub.example/api/v1/projects/curate"
    assert call["json"] == {
        "repo_url": "https://github.com/ada/gear.git",
        "featured": True,
        "suggested_prompt": "",
    }
    assert "featured: True" in capsys.readouterr().out


def test_project_curate_promote_visuals_walks_every_page(
    registry, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    pages = [
        _Resp(
            200,
            {"results": [{"name": "a", "status": "promoted"}], "next_cursor": "id1"},
        ),
        _Resp(
            200,
            {
                "results": [{"name": "b", "status": "failed", "reason": "no_promoter"}],
                "next_cursor": None,
            },
        ),
    ]
    session = _Session(pages[0])
    session.post = lambda url, **kw: (
        session.calls.append({"url": url, **kw}),
        pages[len(session.calls) - 1],
    )[1]
    code = cli.main(["project", "curate", "--promote-visuals"], session=session)
    assert code == 0, capsys.readouterr().err
    assert [c["url"] for c in session.calls] == [
        "https://hub.example/api/v1/projects/visuals"
    ] * 2
    assert session.calls[0]["json"] == {"limit": 10, "force": False}
    assert session.calls[1]["json"] == {"limit": 10, "force": False, "cursor": "id1"}
    out = capsys.readouterr().out
    assert "failed  b: no_promoter" in out
    assert "1 failed, 1 promoted" in out


def test_project_curate_no_featured_and_errors(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    session = _Session(_Resp(403, {"error": "not_admin"}))
    code = cli.main(
        [
            "project",
            "curate",
            "--repo-url",
            "https://github.com/ada/gear",
            "--no-featured",
        ],
        session=session,
    )
    assert code == 1
    assert session.calls[0]["json"] == {
        "repo_url": "https://github.com/ada/gear",
        "featured": False,
    }
    assert "only Hub admins" in capsys.readouterr().err
    assert (
        cli.main(["project", "curate", "--repo-url", "https://github.com/ada/gear"])
        == 2
    )


# ── gh-shaped commands ────────────────────────────────────────────────

_GEAR = {"id": "c" + "g" * 24, "name": "gear", "url": "https://github.com/ada/gear.git"}


def test_project_view_by_owner_name_and_web(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_projects"] = {"projects": [_GEAR]}
    registry.replies["get_project"] = {"project": {**_GEAR, "description": "a gear"}}
    assert (
        cli.main(["project", "view", "ada/gear", "--json", "nameWithOwner,hubUrl"]) == 0
    )
    assert json.loads(capsys.readouterr().out) == {
        "nameWithOwner": "ada/gear",
        "hubUrl": "https://hub.example/projects/ada/gear",
    }
    assert cli.main(["browse", "-R", "ada/gear", "-n"]) == 0
    assert capsys.readouterr().out.strip() == "https://hub.example/projects/ada/gear"
    assert cli.main(["project", "view", "-R", "ada/nope"]) == 1
    assert "no project 'ada/nope'" in capsys.readouterr().err


_SPACE = {
    "id": "c" + "s" * 24,
    "name": "space",
    "url": "https://git.cadbuildr.com/cadbuildr/space",
}


def test_project_move_adopts_a_non_empty_github_repo_on_the_same_row(
    registry, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_projects"] = {"projects": [_SPACE]}
    registry.replies["move_project"] = {
        "project": {**_SPACE, "url": "https://github.com/cadbuildr/space"},
        "to_url": "https://github.com/cadbuildr/space",
        "mode": "adopt_existing",
        "dropped_refs": [],
        "forgejo_archived": True,
    }
    argv = ["project", "move", "cadbuildr/space", "--to", "github:cadbuildr/space"]
    assert cli.main(argv) == 0
    assert registry[-1]["name"] == "move_project"
    assert registry[-1]["body"] == {
        "repository_id": _SPACE["id"],
        "to": "github:cadbuildr/space",
    }
    out = capsys.readouterr().out
    assert f"id {_SPACE['id']}" in out and "adopted the existing GitHub repo" in out
    assert cli.main([*argv, "--json", "project"]) == 0
    assert json.loads(capsys.readouterr().out)["project"]["id"] == _SPACE["id"]


def test_project_move_github_wins_sends_adopt_and_lists_dropped_refs(
    registry, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_projects"] = {"projects": [_SPACE]}
    registry.replies["move_project"] = {
        "project": {**_SPACE, "url": "https://github.com/cadbuildr/space"},
        "to_url": "https://github.com/cadbuildr/space",
        "mode": "adopt_existing",
        "dropped_refs": [
            {"ref": "refs/tags/v0.1.4", "reason": "tag_missing"},
            {"ref": "refs/heads/main", "reason": "branch_not_on_github"},
        ],
        "forgejo_archived": True,
    }
    argv = ["project", "move", "-R", "cadbuildr/space"]
    argv += ["--to", "github:cadbuildr/space", "--github-wins"]
    assert cli.main(argv) == 0
    assert registry[-1]["body"]["adopt"] == "github_wins"
    out = capsys.readouterr().out
    assert "refs/tags/v0.1.4  tag_missing" in out
    assert "2 Forgejo ref(s) not carried over" in out


def test_project_move_diverged_without_the_flag_is_a_409(
    registry, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_projects"] = {"projects": [_SPACE]}
    registry.replies["move_project"] = (
        409,
        {
            "error": "github_repo_diverged",
            "message": "github.com/cadbuildr/space already has commits and lacks Forgejo refs: refs/tags/v0.1.4 (tag_missing).",
            "refs": [{"ref": "refs/tags/v0.1.4", "reason": "tag_missing"}],
        },
    )
    argv = ["project", "move", "cadbuildr/space", "--to", "github:cadbuildr/space"]
    assert cli.main(argv) == 1
    assert "refs/tags/v0.1.4" in capsys.readouterr().err
    assert "adopt" not in registry[-1]["body"]


_VENDOR = {
    "id": "c" + "v" * 24,
    "name": "vendor-azurspace",
    "url": "https://github.com/cadbuildr/vendor-azurspace",
}


def test_project_move_vendor_catalog_to_forgejo_archives_github(
    registry, monkeypatch, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_projects"] = {"projects": [_VENDOR]}
    forgejo = "https://git.cadbuildr.com/cadbuildr/vendor-azurspace"
    registry.replies["move_project"] = {
        "project": {**_VENDOR, "url": forgejo},
        "from_url": _VENDOR["url"],
        "to_url": forgejo,
        "mode": "adopt_forgejo",
        "dropped_refs": [],
        "forgejo_archived": None,
        "reexported_tags": [{"ref": "refs/tags/v0.1.1", "reason": "tag_mismatch"}],
        "github_archived": False,
        "github_archive_error": "GitHub answered 403: archive cadbuildr/vendor-azurspace by hand.",
    }
    argv = ["project", "move", "cadbuildr/vendor-azurspace"]
    argv += ["--to", "forgejo:cadbuildr/vendor-azurspace", "--archive-github"]
    assert cli.main(argv) == 0
    assert registry[-1]["body"] == {
        "repository_id": _VENDOR["id"],
        "to": "forgejo:cadbuildr/vendor-azurspace",
        "archive_github": True,
    }
    out = capsys.readouterr().out
    assert f"id {_VENDOR['id']}" in out
    assert "repointed to the Forgejo repo that already holds it" in out
    assert "refs/tags/v0.1.1" in out
    assert "archive cadbuildr/vendor-azurspace by hand" in out
    assert "Forgejo refused" not in out


def test_project_template(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["get_project_template"] = {
        "template": {
            "id": "vendor-library",
            "version": 1,
            "title": "Vendor library",
            "file": ".cadbuildr/template.yaml",
            "tables": {"catalog": {"path": "CATALOG.csv"}},
            "models": {"hinge": {"title": "Hinge", "file": "halden/hinge.py"}},
            "views": [{"title": "Overview"}, {"title": "Catalog"}, {"title": "Files"}],
            "guidance": "The pipeline writes CATALOG.csv.",
            "problems": [],
        }
    }
    target = ["-R", _GEAR["id"]]

    assert cli.main(["project", "template", *target]) == 0
    out = capsys.readouterr().out
    assert "Vendor library (vendor-library@1)" in out
    assert "table catalog: CATALOG.csv" in out
    assert "3D view hinge: halden/hinge.py" in out
    assert "views: Overview, Catalog, Files" in out
    assert "extend it in: .cadbuildr/template.yaml" in out
    assert registry[-1]["body"] == {"id": _GEAR["id"]}
    assert cli.main(["project", "template", *target, "--guidance"]) == 0
    assert capsys.readouterr().out.strip() == "The pipeline writes CATALOG.csv."
    assert cli.main(["project", "template", *target, "--json", "id"]) == 0
    assert json.loads(capsys.readouterr().out) == {"id": "vendor-library"}


def test_artifact_list_filters_and_fields(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_artifacts"] = {
        "artifacts": [
            {"s3_key": "a/b/bracket.step", "kind": "step", "sha256": "ab" * 32}
        ]
    }
    assert (
        cli.main(
            [
                "artifact",
                "list",
                "-R",
                _GEAR["id"],
                "--kind",
                "step",
                "--json",
                "filename,kind",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == [
        {"filename": "bracket.step", "kind": "step"}
    ]
    assert registry[-1]["body"] == {"repository_id": _GEAR["id"], "kind": "step"}


def test_library_search_view_and_hidden_show(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_libraries"] = {
        "libraries": [
            {
                "id": "stdlib",
                "pypi_name": "cadbuildr-stdlib",
                "pypi": "cadbuildr-stdlib",
                "version_spec": ">=0.3",
                "keywords": ["gear"],
            },
            {"id": "wood", "pypi_name": "cadbuildr-wood", "keywords": ["timber"]},
        ]
    }
    assert cli.main(["library", "search", "gear", "--json", "pypi_name"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"pypi_name": "cadbuildr-stdlib"}]
    for verb in ("view", "show"):
        assert cli.main(["library", verb, "cadbuildr-stdlib", "--json", "install"]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "install": "cadbuildr-stdlib>=0.3"
        }
    assert "show" not in cli.completion.bash(cli.build_parser())  # hidden alias


def test_api_get_and_post_fields(env, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    seen = []

    class _Api:
        def request(self, method, url, **kw):
            seen.append(
                (
                    method,
                    url,
                    kw.get("json"),
                    kw.get("params"),
                    kw["headers"]["Authorization"],
                )
            )
            return _Resp(200, {"ok": True, "n": 2})

    assert (
        cli.main(["api", "api/v1/commands/get_me", "-X", "POST"], session=_Api()) == 0
    )
    assert seen[-1][:3] == ("POST", "https://hub.example/api/v1/commands/get_me", None)
    assert seen[-1][4] == "Bearer t"
    assert (
        cli.main(
            ["api", "/api/v1/commands/list_projects", "-F", "limit=5", "--jq", ".n"],
            session=_Api(),
        )
        == 0
    )
    assert seen[-1][0] == "POST" and seen[-1][2] == {"limit": 5}
    assert cli.main(["api", "https://evil.example/x"], session=_Api()) == 1


def test_completion_reference_and_help_reference(registry, capsys) -> None:
    assert cli.main(["completion", "-s", "bash"]) == 0
    script = capsys.readouterr().out
    assert "complete -o default -F _cadbuildr cadbuildr" in script
    assert "artifact" in script and "session" in script  # registry commands too
    assert cli.main(["completion", "-s", "fish"]) == 0
    assert "__fish_use_subcommand" in capsys.readouterr().out
    assert cli.main(["help", "reference"]) == 0
    ref = capsys.readouterr().out
    assert (
        "## `cadbuildr artifact upload`" in ref
        and "## `cadbuildr session create`" in ref
    )


def test_old_p_flag_still_targets(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_artifacts"] = {"artifacts": []}
    assert cli.main(["artifact", "list", "-p", _GEAR["id"]]) == 0
    assert "No artifacts." in capsys.readouterr().out


def test_project_list_url_filter_and_view_owner(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    other = {"id": "c" + "o" * 24, "name": "arm", "url": "https://github.com/ada/arm"}
    registry.replies["list_projects"] = {"projects": [_GEAR, other]}
    assert (
        cli.main(
            ["project", "list", "--url", "git@github.com:Ada/gear", "--json", "id"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out) == [{"id": _GEAR["id"]}]
    registry.replies["get_project"] = {"project": {**_GEAR, "visibility": "PUBLIC"}}
    assert cli.main(["project", "view", "ada/gear"]) == 0
    out = capsys.readouterr().out
    assert "owner:" in out and "ada" in out


def test_report_files_get_text_content_types() -> None:
    from pathlib import Path

    assert artifacts.guess_content_type(Path("report.html")) == "text/html"
    assert artifacts.guess_content_type(Path("notes.md")) == "text/markdown"
    assert artifacts.guess_content_type(Path("bom.csv")) == "text/csv"


# ── redirects and tool errors ─────────────────────────────────────────


class _Login:
    def post(self, url, **kw):
        resp = _Resp(307, None)
        resp.text = "/login"
        return resp


def test_a_login_redirect_is_a_sign_in_error(env) -> None:
    with pytest.raises(hub.HubError) as err:
        hub.call("https://h", "t", "list_projects", {}, session=_Login())
    assert "cadbuildr auth login" in str(err.value)


def test_a_login_redirect_exits_4(registry, monkeypatch) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["list_projects"] = (307, {"error": "login_redirect"})
    assert cli.main(["project", "list"]) == 4


def test_tool_ok_false_is_an_error(env) -> None:
    class _NotFound:
        def post(self, url, **kw):
            return _Resp(200, {"ok": False, "error": "not_found"})

    with pytest.raises(hub.HubError) as err:
        hub.call("https://h", "t", "get_project", {"id": "x"}, session=_NotFound())
    assert err.value.status == 404


def test_sso_required_names_the_authorize_link(env) -> None:
    """Org SSO: the CLI says where to sign in and authorize the key."""

    class _Sso:
        def post(self, url, **kw):
            return _Resp(
                200,
                {
                    "ok": False,
                    "error": "sso_required",
                    "org": "acme",
                    "url": "/orgs/acme/sso",
                },
            )

    with pytest.raises(hub.HubError) as err:
        hub.call(
            "https://h",
            "cbmcp_kid42_secret",
            "get_project",
            {"id": "x"},
            session=_Sso(),
        )
    assert err.value.status == 403
    assert "https://h/orgs/acme/sso?authorize=key:kid42" in str(err.value)
    assert "single sign-on" in str(err.value)


def test_sso_required_without_a_key_links_the_org_page() -> None:
    msg = hub.error_message(
        403,
        {"error": "sso_required", "org": "acme"},
        hub_url="https://h",
        token="eyJ.firebase",
    )
    assert "https://h/orgs/acme/sso " in msg and "authorize=" not in msg


def test_api_on_a_cookie_only_route_says_so(env, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")

    class _Api:
        def request(self, method, url, **kw):
            resp = _Resp(307, None)
            resp.headers = {"location": "/login?redirect=%2Fapi%2Fprojects"}
            return resp

    assert cli.main(["api", "/api/projects"], session=_Api()) == 1
    assert "only accepts a browser session" in capsys.readouterr().err


# ── project edit / delete ──────────────────────────────────────────────

ORG_PROJECT = {
    "ok": True,
    "project": {
        "id": "cmxhgt3aj004pvvhue87dllg7",
        "name": "space",
        "url": "https://github.com/acme/space",
        "hub": {"owner": {"type": "org", "handle": "acme"}},
    },
}


def test_edit_targets_the_org_row(registry, monkeypatch) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["get_project"] = ORG_PROJECT
    sent = {}

    def fake_publish(**kwargs):
        sent.update(kwargs)
        return 200, {"created": False, "project": {"name": "space"}}

    monkeypatch.setattr(hub, "publish", fake_publish)
    code = cli.main(["project", "edit", "cmxhgt3aj004pvvhue87dllg7", "-d", "new"])
    assert code == 0
    assert sent["org"] == "acme", "an org's project is edited under the org"
    assert sent["repo_url"] == "https://github.com/acme/space"
    assert sent["description"] == "new"


def test_delete_with_yes_confirms_with_the_name(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["get_project"] = ORG_PROJECT
    registry.replies["delete_project"] = {"ok": True, "deleted": True}
    code = cli.main(["project", "delete", "cmxhgt3aj004pvvhue87dllg7", "--yes"])
    assert code == 0
    assert registry[-1]["name"] == "delete_project"
    assert registry[-1]["body"] == {
        "repository_id": "cmxhgt3aj004pvvhue87dllg7",
        "confirm": "space",
    }
    assert "Deleted acme/space" in capsys.readouterr().out


def test_delete_without_yes_needs_a_terminal(registry, monkeypatch, capsys) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["get_project"] = ORG_PROJECT
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    code = cli.main(["project", "delete", "cmxhgt3aj004pvvhue87dllg7"])
    assert code != 0
    assert not any(c["name"] == "delete_project" for c in registry)


def test_delete_typed_name_must_match(registry, monkeypatch) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["get_project"] = ORG_PROJECT

    class _Tty(io.StringIO):
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stdin", _Tty("spaec\n"))
    code = cli.main(["project", "delete", "cmxhgt3aj004pvvhue87dllg7"])
    assert code == 1
    assert not any(c["name"] == "delete_project" for c in registry)


def test_library_publish_releases_the_pushed_head(
    registry, tmp_path, monkeypatch, capsys
) -> None:
    """Publishing a library builds its index wheel under its own
    [project].version, so projects depend on it by version range."""
    (tmp_path / "lib").mkdir()
    repo = _library_repo(tmp_path / "lib")
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    monkeypatch.setattr(
        hub,
        "publish",
        lambda **kw: (
            200,
            {
                "created": True,
                "project": {"name": "gripper", "hub": {"owner": {"handle": "acme"}}},
            },
        ),
    )
    monkeypatch.setattr(hub, "release_ref", lambda directory: "0123456789abcdef0123")
    released = {}

    def fake_release(**kw):
        released.update(kw)
        return 202, {"status": "building", "run_id": "run-1", "version": "project"}

    monkeypatch.setattr(hub, "release_library", fake_release)
    argv = [
        "library",
        "publish",
        "--dir",
        str(repo),
        "--repo-url",
        "https://github.com/acme/gripper",
    ]
    assert cli.main(argv) == 0
    assert released["owner"] == "acme" and released["name"] == "gripper"
    assert released["ref"] == "0123456789abcdef0123"
    assert "Releasing gripper at 0123456789ab" in capsys.readouterr().out

    released.clear()
    assert cli.main([*argv, "--no-release"]) == 0
    assert released == {}


def test_release_library_posts_a_release_build() -> None:
    session = _Session(_Resp(202, {"status": "building", "run_id": "r"}))
    status, _ = hub.release_library(
        hub_url="https://hub.example/",
        token="t",
        owner="acme",
        name="gripper",
        ref="abc1234",
        session=session,
    )
    assert status == 202
    call = session.calls[0]
    assert call["url"] == "https://hub.example/pypi/acme/gripper/builds"
    assert call["json"] == {"ref": "abc1234", "release": True}


def test_release_ref_is_the_pushed_head_only(tmp_path) -> None:
    repo = _git_repo(tmp_path / "r")
    env = ["-c", "user.email=a@b", "-c", "user.name=a"]
    subprocess.run(
        ["git", "-C", str(repo), *env, "commit", "-q", "--allow-empty", "-m", "x"],
        check=True,
    )
    assert hub.release_ref(str(repo)) is None  # not pushed
    sha = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", sha],
        check=True,
    )
    assert hub.release_ref(str(repo)) == sha


# ── project check-views ─────────────────────────────────────────────────


def test_check_views_prints_the_failing_report_and_exits_1(
    registry, monkeypatch, capsys
) -> None:
    """A failing view comes back as HTTP 400 with the report: print it, exit 1."""
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    pid = "c" + "y" * 24
    registry.replies["check_project_views"] = (
        400,
        {
            "ok": False,
            "commit": "d7c65142104945a3599a3020ce09a0a9a55f7dbf",
            "recorded": 2,
            "problems": [],
            "views": [
                {"id": "office-sign", "file": "views/office_sign.py", "ok": True},
                {
                    "id": "spacer",
                    "file": "views/spacer.py",
                    "ok": False,
                    "stage": "python",
                    "error": "ImportError: cannot import name 'SPACER_DEFAULTS'",
                    "log": "Traceback (most recent call last):\n  ImportError",
                },
            ],
        },
    )
    assert cli.main(["project", "check-views", pid]) == 1
    out = capsys.readouterr().out
    assert "✗ spacer" in out and "✓ office-sign" in out
    assert "1/2 views build at d7c6514" in out
    assert "--- spacer (views/spacer.py) ---" in out


def test_check_views_without_a_report_is_an_error(registry, monkeypatch) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    registry.replies["check_project_views"] = (403, {"error": "forbidden"})
    assert cli.main(["project", "check-views", "c" + "y" * 24]) != 0


def test_project_check_sends_working_copy_and_fails_on_problems(
    registry, monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    (tmp_path / ".cadbuildr").mkdir()
    (tmp_path / ".cadbuildr" / "template.yaml").write_text("tables: {}\n")
    (tmp_path / "pyproject.toml").write_text(
        '[tool.cadbuildr.project]\ntemplate = "vendor-library"\n'
    )
    registry.replies["check_project_template"] = {
        "template": {
            "id": "vendor-library",
            "version": 2,
            "title": "Vendor library",
            "problems": ["bad column"],
        }
    }
    assert cli.main(["project", "check", "--dir", str(tmp_path)]) == 1
    out = capsys.readouterr().out
    assert "Vendor library (vendor-library@2)" in out
    assert "problem: bad column" in out
    assert registry[-1]["body"] == {
        "template_yaml": "tables: {}\n",
        "pyproject_toml": '[tool.cadbuildr.project]\ntemplate = "vendor-library"\n',
    }
    registry.replies["check_project_template"] = {
        "template": {"id": "default", "version": 1, "problems": []}
    }
    assert cli.main(["project", "check", "--dir", str(tmp_path / "empty")]) == 0
    assert registry[-1]["body"] == {"template_yaml": ""}


def test_project_template_upgrade_rewrites_the_pin(
    registry, monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "x"\ntemplate = "nope"\n\n[tool.cadbuildr.project]\ntemplate = "vendor-library@1"\n'
    )
    registry.replies["check_project_template"] = {
        "template": {
            "id": "vendor-library",
            "version": 3,
            "selected_by": "pyproject",
            "problems": [],
        }
    }
    assert (
        cli.main(["project", "template-upgrade", "--dir", str(tmp_path), "--dry-run"])
        == 0
    )
    assert "Would pin vendor-library@1 -> vendor-library@3" in capsys.readouterr().out
    assert 'template = "vendor-library@1"' in pyproject.read_text()
    assert cli.main(["project", "template-upgrade", "--dir", str(tmp_path)]) == 0
    text = pyproject.read_text()
    assert 'template = "vendor-library@3"' in text
    assert 'template = "nope"' in text, "only [tool.cadbuildr.project] changes"
    assert cli.main(["project", "template-upgrade", "--dir", str(tmp_path)]) == 0
    assert "Already pinned to vendor-library@3." in capsys.readouterr().out


def test_project_template_upgrade_without_a_pin(
    registry, monkeypatch, tmp_path, capsys
) -> None:
    monkeypatch.setenv("CADBUILDR_TOKEN", "t")
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\n')
    assert cli.main(["project", "template-upgrade", "--dir", str(tmp_path)]) == 2
    assert "names no template" in capsys.readouterr().err
