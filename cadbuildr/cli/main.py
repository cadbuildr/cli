"""cadbuildr: work with CADbuildr Hub projects, artifacts and libraries from the terminal.

Shaped like GitHub's `gh`: `cadbuildr <group> <verb>`, the project inferred
from the current folder's git remote (or `-R OWNER/NAME`), `--json FIELDS`,
`--jq` and `--template` on list and view commands, `cadbuildr api` as the
raw escape hatch. Generated commands come from the Hub command registry
(GET /api/v1/commands): every Hub MCP tool is also `cadbuildr <group> <verb>`,
so the CLI and the MCP can't drift.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import getpass
import json
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import requests

from cadbuildr.cli import (
    __version__,
    artifacts,
    auth,
    completion,
    config,
    git_auth,
    hub,
    libs_pin,
    output,
)

# Hand-written commands; the registry never overrides these.
STATIC_COMMANDS = {
    ("auth", "login"),
    ("auth", "logout"),
    ("auth", "status"),
    ("auth", "token"),
    ("auth", "setup-git"),
    ("auth", "git-credential"),
    ("project", "list"),
    ("project", "view"),
    ("project", "create"),
    ("project", "clone"),
    ("project", "edit"),
    ("project", "delete"),
    ("project", "publish"),
    ("project", "curate"),
    ("project", "move"),
    ("project", "template"),
    ("project", "check"),
    ("project", "template-upgrade"),
    ("artifact", "build"),
    ("project", "check-views"),
    ("documents", "build"),
    ("artifact", "upload"),
    ("artifact", "download"),
    ("artifact", "list"),
    ("library", "list"),
    ("library", "view"),
    ("library", "search"),
    ("library", "publish"),
    ("library", "show"),  # hidden alias of view, for one release
    ("libs", "pin"),
    ("pr", "list"),
    ("pr", "view"),
    ("pr", "browse"),
}
# Top-level commands that are only hand-written (no registry needed to parse them).
# `review` is the design review engine (review.py), hand-written: it calls the
# Hub's write_design_review / post_design_review itself.
STATIC_GROUPS = {
    "commands",
    "mcp",
    "render",
    "measure",
    "api",
    "browse",
    "completion",
    "reference",
    "review",
}

# Another installed package can add a top-level command: an entry point in
# this group, named after the command, that points at a `main()`. It is called
# as a console script is, with sys.argv set to ["cadbuildr <name>", *arguments].
# A plugin cannot take the name of a hand-written command.
PLUGIN_GROUP = "cadbuildr.cli.commands"


def plugin_commands() -> dict[str, Any]:
    """The commands other installed packages add, by name."""
    from importlib.metadata import entry_points

    reserved = {group for group, _ in STATIC_COMMANDS} | STATIC_GROUPS | {"help"}
    return {
        entry.name: entry
        for entry in entry_points(group=PLUGIN_GROUP)
        if entry.name not in reserved
    }


# Exit codes, as gh: 0 ok, 1 failure, 2 usage error / cancelled, 4 auth required.
EXIT_AUTH = 4

NO_TOKEN_HELP = (
    "Not signed in. Run `cadbuildr auth login` (browser), "
    "`cadbuildr auth login --with-token < key.txt` (a Hub key from Hub Settings → "
    "MCP API Keys), or set CADBUILDR_TOKEN."
)

EPILOG = """\
examples:
  cadbuildr auth login                         # sign in with the browser
  cadbuildr project list
  cadbuildr project view --web                 # this folder's project on the Hub
  cadbuildr project publish --visibility private
  cadbuildr project template                   # how the project's Hub page is set up
  cadbuildr artifact upload out/bracket.step   # project = this folder's git remote
  cadbuildr artifact list -R ada/gear --json filename,sha256
  cadbuildr artifact download bracket.step -o out/
  cadbuildr library search gear
  cadbuildr pr list                            # this project's pull requests
  cadbuildr review --pr 12 --post              # design review of PR 12, posted on it
  cadbuildr api /api/v1/commands/get_me -X POST
  cadbuildr mcp                                # the Prototype MCP over stdio, no app needed
  cadbuildr render parts/bracket.py --view hero   # headless picture -> out/bracket-hero.png
  cadbuildr measure parts/bracket.py --density 2.7

list/view commands take --json [FIELDS], --jq EXPR and --template TPL.
`cadbuildr reference` prints every command; `cadbuildr completion -s zsh` a shell completion.

exit codes: 0 ok, 1 failed, 2 usage error, 4 not signed in.

environment:
  CADBUILDR_TOKEN    a Hub key (cbmcp_*), Hub OAuth access token or Firebase ID token;
                     wins over `cadbuildr auth login`
  CADBUILDR_HUB_URL  Hub base URL (default https://hub.cadbuildr.com)
"""


class NotSignedIn(RuntimeError):
    pass


class Context:
    """The Hub and token a command runs against, resolved lazily."""

    def __init__(self, session: Any = requests) -> None:
        self.session = session
        self.hub_url = config.resolve_hub_url()
        self._token: Optional[str] = None

    @property
    def token(self) -> str:
        if self._token is None:
            self._token = auth.resolve_token(session=self.session)
        if not self._token:
            raise NotSignedIn(NO_TOKEN_HELP)
        return self._token

    def call(self, name: str, body: dict[str, Any]) -> Any:
        return hub.call(self.hub_url, self.token, name, body, session=self.session)


def wants_json(args: argparse.Namespace) -> bool:
    return getattr(args, "json", None) is not None


def emit(
    args: argparse.Namespace,
    payload: Any,
    *,
    rows: Any = None,
    human: Optional[Callable[[], None]] = None,
) -> None:
    output.emit(
        payload,
        json_fields=getattr(args, "json", None),
        jq=getattr(args, "jq", None),
        template=getattr(args, "template", None),
        rows=rows,
        human=human,
    )


def open_url(url: str, *, no_browser: bool = False) -> None:
    if no_browser or not webbrowser.open(url):
        print(url)
    else:
        print(f"Opening {url} in your browser.")


# ── auth ───────────────────────────────────────────────────────────────


def cmd_auth_login(args: argparse.Namespace, ctx: Context) -> int:
    hub_url = (args.hub_url or ctx.hub_url).rstrip("/")
    token = (args.token or "").strip()
    if args.with_token:
        token = sys.stdin.read().strip()
        if not token:
            print("No key on stdin.", file=sys.stderr)
            return 2
    elif args.key and not token:
        print(
            f"Create a key in Hub Settings → MCP API Keys ({hub_url}/settings), then paste it here."
        )
        token = getpass.getpass("Hub key: ").strip()
        if not token:
            print("No key given.", file=sys.stderr)
            return 2
    if token:
        path = auth.save_key(token, args.hub_url)
        print(f"Saved the key to {path}. Check it with `cadbuildr auth status`.")
        return 0
    if not sys.stdin.isatty() and not args.no_browser:
        print(
            "No terminal to finish a browser sign-in. Use --no-browser, "
            "--with-token < key.txt, or set CADBUILDR_TOKEN.",
            file=sys.stderr,
        )
        return 2
    path = auth.login_browser(
        hub_url, open_browser=not args.no_browser, session=ctx.session
    )
    print(f"Signed in to {hub_url}. Saved to {path}.")
    try:
        me = Context(ctx.session).call("get_me", {})
        user = (me or {}).get("user") or me or {}
        who = user.get("email") or user.get("handle") or user.get("id")
        if who:
            print(f"Logged in as {who}.")
    except Exception:  # noqa: BLE001 — the sign-in itself succeeded
        pass
    return 0


def cmd_auth_logout(args: argparse.Namespace, ctx: Context) -> int:
    if config.clear_credentials():
        print(f"Removed {config.credentials_path()}.")
    else:
        print("Not signed in.")
    return 0


def cmd_auth_status(args: argparse.Namespace, ctx: Context) -> int:
    status = auth.describe_credentials()
    emit(args, status)
    return 0 if status.get("signed_in") else 1


def cmd_auth_token(args: argparse.Namespace, ctx: Context) -> int:
    print(ctx.token)
    return 0


def cmd_auth_setup_git(args: argparse.Namespace, ctx: Context) -> int:
    hub_url = (args.hub_url or ctx.hub_url).rstrip("/")
    if args.unset:
        git_auth.unset_git(hub_url)
        print(f"Removed the git setup for {hub_url}.")
        return 0
    git_host = (args.git_host or os.environ.get("CADBUILDR_GIT_HOST", "")).strip()
    if not git_host:
        git_host = git_auth.git_host_from_hub(hub_url, ctx.token, session=ctx.session)
    for line in git_auth.setup_git(hub_url, forgejo_url=git_host):
        print(line)
    print(
        f"git now reads {git_host.rstrip('/')}/… through {hub_url}/git/ "
        "with your Hub sign-in (`cadbuildr auth login`)."
    )
    return 0


def cmd_auth_git_credential(args: argparse.Namespace, ctx: Context) -> int:
    # ctx.token raises NotSignedIn (exit 4, message on stderr): stdout stays
    # credential lines only, as git's helper protocol requires.
    return git_auth.git_credential(
        args.operation,
        hub_url=ctx.hub_url,
        cli_token=lambda: ctx.token,
        session=ctx.session,
    )


# ── project ────────────────────────────────────────────────────────────


def _publish(
    args: argparse.Namespace,
    ctx: Context,
    repo_url: str,
    *,
    kind: Optional[str],
    directory: Optional[str],
) -> dict[str, Any]:
    library = None
    if directory and (kind == "library" or hub.has_library_table(directory)):
        library = hub.library_metadata(directory)
    status, payload = hub.publish(
        hub_url=ctx.hub_url,
        token=ctx.token,
        repo_url=repo_url,
        visibility=getattr(args, "visibility", None),
        kind=kind,
        name=getattr(args, "name", None),
        description=getattr(args, "description", None),
        pypi_name=getattr(args, "pypi_name", None),
        library=library,
        default_branch=getattr(args, "default_branch", None),
        org=getattr(args, "org", None),
        session=ctx.session,
    )
    if status >= 400:
        raise hub.HubError(status, payload)
    return payload


def _print_published(payload: dict[str, Any], ctx: Context) -> None:
    project = payload.get("project", {})
    hub_info = project.get("hub") or {}
    verb = "Published" if payload.get("created") else "Updated"
    owner = hub_info.get("owner", {}).get("handle", "?")
    print(
        f"{verb} {project.get('name')} on the Hub ({hub_info.get('visibility', '?')}, owner {owner})."
    )
    url = (project.get("code") or {}).get("url")
    if url:
        try:
            print(artifacts.hub_page_url(ctx.hub_url, {"url": url}))
        except artifacts.CliError:
            pass


def cmd_project_publish(args: argparse.Namespace, ctx: Context) -> int:
    repo_url = args.repo_url or hub.git_remote_url(args.dir)
    if not repo_url:
        print(
            f"{args.dir} has no git remote 'origin'. Only repo-backed projects can be "
            "published; local folders stay local. Add a remote first "
            "(git remote add origin <url> && git push -u origin HEAD).",
            file=sys.stderr,
        )
        return 2
    payload = _publish(args, ctx, repo_url, kind=args.kind, directory=args.dir)
    args._published = payload
    emit(args, payload, human=lambda: _print_published(payload, ctx))
    return 0


def cmd_project_create(args: argparse.Namespace, ctx: Context) -> int:
    """gh repo create --source=. : the code repo must already exist (the Hub
    doesn't host new git repos from the CLI); this creates its Hub project."""
    if args.private and args.public:
        print("Pass one of --private / --public.", file=sys.stderr)
        return 2
    args.visibility = "public" if args.public else "private" if args.private else None
    if args.visibility is None:
        print("Choose a visibility: --private or --public.", file=sys.stderr)
        return 2
    args.repo_url = None
    args.dir = args.source
    return cmd_project_publish(args, ctx)


def _project_rows(
    ctx: Context, limit: int, owner: Optional[str], url: Optional[str] = None
) -> list[dict[str, Any]]:
    body: dict[str, Any] = {"limit": limit}
    if owner:
        body["owner"] = owner
    projects = list((ctx.call("list_projects", body) or {}).get("projects") or [])
    for p in projects:
        p.setdefault(
            "nameWithOwner", artifacts.owner_and_name(p.get("url")) or p.get("name")
        )
    if url:
        want = _same_repo_key(url)
        projects = [p for p in projects if _same_repo_key(p.get("url")) == want]
    return projects


def _same_repo_key(url: Any) -> str:
    """A repo URL in one spelling: https, no credentials, no .git, lower case."""
    if not isinstance(url, str) or not url:
        return ""
    key = hub.https_remote(url).rstrip("/").lower()
    return key[: -len(".git")] if key.endswith(".git") else key


def cmd_project_list(args: argparse.Namespace, ctx: Context) -> int:
    rows = _project_rows(ctx, args.limit, args.owner, args.url)

    def human() -> None:
        if not rows:
            print("No projects.")
            return
        output.table(
            [
                {
                    "name": r.get("nameWithOwner"),
                    "visibility": str(r.get("visibility", "")).lower(),
                    "kind": r.get("repoType"),
                    "url": r.get("url"),
                    "updatedAt": str(r.get("updatedAt", ""))[:10],
                }
                for r in rows
            ],
            sys.stdout,
        )

    emit(args, {"projects": rows}, rows=rows, human=human)
    return 0


def _full_project(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    ref = artifacts.resolve_project(
        ctx.call,
        getattr(args, "project", None) or getattr(args, "target", None),
        getattr(args, "dir", "."),
    )
    full = (ctx.call("get_project", {"id": ref["id"]}) or {}).get("project") or {}
    project = {**ref, **full}
    project["nameWithOwner"] = artifacts.owner_and_name(
        project.get("url")
    ) or project.get("name")
    try:
        project["hubUrl"] = artifacts.hub_page_url(ctx.hub_url, project)
    except artifacts.CliError:
        project["hubUrl"] = None
    return project


def cmd_project_view(args: argparse.Namespace, ctx: Context) -> int:
    project = _full_project(ctx, args)
    if args.web:
        if not project.get("hubUrl"):
            raise artifacts.CliError("this project has no Hub page URL")
        open_url(project["hubUrl"], no_browser=args.no_browser)
        return 0

    project.setdefault(
        "owner", (project.get("nameWithOwner") or "").split("/")[0] or None
    )

    def human() -> None:
        print(project.get("nameWithOwner"))
        if project.get("description"):
            print(project["description"])
        print()
        for key in (
            "id",
            "owner",
            "visibility",
            "kind",
            "repoType",
            "url",
            "hubUrl",
            "updatedAt",
        ):
            if project.get(key):
                print(f"{key + ':':12} {project[key]}")

    emit(args, project, rows=project, human=human)
    return 0


# ── project template ─────────────────────────────────────────────────────


def _project_id(ctx: Context, args: argparse.Namespace) -> str:
    ref = artifacts.resolve_project(
        ctx.call,
        getattr(args, "project", None) or getattr(args, "target", None),
        getattr(args, "dir", "."),
    )
    return str(ref["id"])


def cmd_project_template(args: argparse.Namespace, ctx: Context) -> int:
    payload = ctx.call("get_project_template", {"id": _project_id(ctx, args)}) or {}
    template = payload.get("template") or {}
    if args.guidance:
        print(template.get("guidance") or "")
        return 0

    def human() -> None:
        print(
            f"{template.get('title')} ({template.get('id')}@{template.get('version')})"
        )
        if template.get("description"):
            print(template["description"])
        for name, model in (template.get("models") or {}).items():
            print(f"3D view {name}: {model.get('file')}")
        for name, table in (template.get("tables") or {}).items():
            print(f"table {name}: {table.get('path')}")
        views = ", ".join(v.get("title", "") for v in template.get("views") or [])
        print(f"views: {views}")
        if template.get("skills"):
            print(f"skills: {', '.join(template['skills'])}")
        if template.get("file"):
            print(f"extend it in: {template['file']}")
        for problem in template.get("problems") or []:
            print(f"warning: {problem}", file=sys.stderr)
        if template.get("guidance"):
            print(
                "\nHow to work in this project: `cadbuildr project template --guidance`."
            )

    emit(args, payload, rows=template, human=human)
    return 0


TEMPLATE_FILE = os.path.join(".cadbuildr", "template.yaml")
_PIN_LINE = re.compile(r"""^(\s*template\s*=\s*)(["'])([^"']*)\2""", re.M)


def _read_text(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _check_template(ctx: Context, folder: str, kind: Optional[str]) -> dict[str, Any]:
    """The Hub's check of a working copy's template (check_project_template):
    the same contract and problems the project page shows, before a push."""
    body: dict[str, Any] = {
        "template_yaml": _read_text(os.path.join(folder, TEMPLATE_FILE)) or "",
    }
    pyproject = _read_text(os.path.join(folder, "pyproject.toml"))
    if pyproject is not None:
        body["pyproject_toml"] = pyproject
    if kind:
        body["kind"] = kind
    return (ctx.call("check_project_template", body) or {}).get("template") or {}


def cmd_project_check(args: argparse.Namespace, ctx: Context) -> int:
    template = _check_template(ctx, args.dir, args.kind)
    problems = list(template.get("problems") or [])

    def human() -> None:
        print(
            f"{template.get('title')} ({template.get('id')}@{template.get('version')})"
        )
        for problem in problems:
            print(f"problem: {problem}")
        if not problems:
            print(f"{TEMPLATE_FILE} and pyproject.toml check out.")

    emit(args, {"template": template, "ok": not problems}, rows=template, human=human)
    return 1 if problems else 0


def _pyproject_pin(text: str) -> Optional["re.Match[str]"]:
    """The `template = ...` line of [tool.cadbuildr.project], or None."""
    table = re.search(r"^\[tool\.cadbuildr\.project\]\s*$", text, re.M)
    if not table:
        return None
    nxt = re.search(r"^\[", text[table.end() :], re.M)
    stop = table.end() + nxt.start() if nxt else len(text)
    return _PIN_LINE.search(text, table.end(), stop)


def cmd_project_template_upgrade(args: argparse.Namespace, ctx: Context) -> int:
    path = os.path.join(args.dir, "pyproject.toml")
    text = _read_text(path)
    pin = _pyproject_pin(text) if text is not None else None
    if text is None or pin is None:
        print(
            f"{path} names no template ([tool.cadbuildr.project] template = ...): "
            "the project follows its kind's built-in, which is always current.",
            file=sys.stderr,
        )
        return 2
    template = _check_template(ctx, args.dir, None)
    if template.get("selected_by") != "pyproject":
        print(
            f"template {pin.group(3)!r} is not a built-in the Hub knows.",
            file=sys.stderr,
        )
        for problem in template.get("problems") or []:
            print(f"problem: {problem}", file=sys.stderr)
        return 2
    wanted = f"{template.get('id')}@{template.get('version')}"
    current = pin.group(3)
    changed = current != wanted
    if changed and not args.dry_run:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text[: pin.start(3)] + wanted + text[pin.end(3) :])
    result = {
        "from": current,
        "to": wanted,
        "changed": changed,
        "written": changed and not args.dry_run,
    }

    def human() -> None:
        if not changed:
            print(f"Already pinned to {wanted}.")
        elif args.dry_run:
            print(f"Would pin {current} -> {wanted} in {path}.")
        else:
            print(
                f"Pinned {current} -> {wanted} in {path}. Run `cadbuildr project check`, then commit."
            )

    emit(args, result, rows=result, human=human)
    return 0


# ── pull requests and design review ───────────────────────────────────


def _pull_page(project: dict[str, Any], number: Optional[int] = None) -> Optional[str]:
    if not project.get("hubUrl"):
        return None
    base = f"{str(project['hubUrl']).rstrip('/')}/pulls"
    return f"{base}/{number}" if number else base


def cmd_pr_list(args: argparse.Namespace, ctx: Context) -> int:
    project_id = _project_id(ctx, args)
    payload = (
        ctx.call("list_project_pulls", {"id": project_id, "state": args.state}) or {}
    )
    pulls = payload.get("pulls") or []

    def human() -> None:
        if not pulls:
            print(
                f"No {args.state if args.state != 'all' else ''} pull requests.".replace(
                    "  ", " "
                )
            )
        for pull in pulls:
            state = (
                "draft"
                if pull.get("draft") and pull.get("state") == "open"
                else pull.get("state")
            )
            print(
                f"#{pull.get('number'):<5} {state:<7} {pull.get('title')}  "
                f"[{pull.get('headRef')} → {pull.get('baseRef')}] {pull.get('author') or ''}"
            )

    emit(args, payload, rows=pulls, human=human)
    return 0


def cmd_pr_view(args: argparse.Namespace, ctx: Context) -> int:
    if args.web:
        project = _full_project(ctx, args)
        url = _pull_page(project, args.number)
        if not url:
            raise artifacts.CliError("this project has no Hub page URL")
        open_url(url, no_browser=args.no_browser)
        return 0
    payload = (
        ctx.call(
            "get_project_pull",
            {"id": _project_id(ctx, args), "number": args.number, "patches": False},
        )
        or {}
    )
    pull = payload.get("pull") or {}
    if not pull:
        raise artifacts.CliError(
            payload.get("message") or f"no pull request #{args.number}"
        )

    def human() -> None:
        print(f"{pull.get('title')} #{pull.get('number')}")
        print(
            f"{pull.get('state')} · {pull.get('author')} wants to merge {pull.get('headRef')} into {pull.get('baseRef')}"
        )
        if pull.get("body"):
            print(f"\n{pull['body']}\n")
        files = payload.get("files") or []
        print(f"{len(files)} file(s) changed:")
        for f in files:
            print(
                f"  {f.get('status'):<9} {f.get('path')} (+{f.get('additions')} -{f.get('deletions')})"
            )
        for review in payload.get("reviews") or []:
            who = (
                "CADbuildr design review"
                if review.get("designReview")
                else review.get("author")
            )
            print(
                f"review: {who}: {review.get('state')} ({len(review.get('comments') or [])} inline)"
            )
        if payload.get("hub_path"):
            print(f"\nOn the Hub: {ctx.hub_url.rstrip('/')}{payload['hub_path']}")

    emit(args, payload, rows=pull, human=human)
    return 0


def cmd_pr_browse(args: argparse.Namespace, ctx: Context) -> int:
    project = _full_project(ctx, args)
    url = _pull_page(project, args.number)
    if not url:
        raise artifacts.CliError("this project has no Hub page URL")
    open_url(url, no_browser=args.no_browser)
    return 0


def cmd_review(args: argparse.Namespace, ctx: Context) -> int:
    from cadbuildr.cli import review as engine

    if args.post and args.no_llm:
        raise artifacts.CliError("--post needs the review written: drop --no-llm")
    if args.post and not args.pr:
        raise artifacts.CliError(
            "--post needs --pr: a review is posted on a pull request"
        )
    log = (
        (lambda _m: None) if wants_json(args) else (lambda m: print(m, file=sys.stderr))
    )
    repo = engine.repo_root(args.dir)
    project_id = _project_id(ctx, args)
    from cadbuildr.cli.mcp import runner

    python = args.python or runner.resolve_python(repo)
    evidence, images = engine.collect_evidence(
        call=ctx.call,
        project_id=project_id,
        repo=repo,
        pull=args.pr,
        base=args.base,
        head=args.head,
        python=python,
        render=not args.no_render,
        log=log,
    )
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "evidence.json").write_text(
            json.dumps(evidence, indent=2), encoding="utf-8"
        )
        for name, data in images.items():
            (out / f"{name}.png").write_bytes(data)
        log(f"Evidence written to {out}/")
    if args.no_llm:
        emit(
            args,
            {"evidence": evidence, "images": sorted(images)},
            rows=None,
            human=lambda: engine.print_evidence(evidence),
        )
        return 0

    log("Writing the review on the Hub…")
    written = (
        ctx.call(
            "write_design_review",
            {
                "id": project_id,
                "evidence": evidence,
                "images": [
                    {"name": n, "data": base64.b64encode(d).decode("ascii")}
                    for n, d in images.items()
                ],
                "tier": args.tier,
                "trigger": "cli",
            },
        )
        or {}
    )
    review = written.get("review")
    if not review:
        raise artifacts.CliError(
            written.get("message") or "the Hub did not write a review"
        )
    result: dict[str, Any] = {"review": review, "remaining": written.get("remaining")}
    if args.post:
        posted = (
            ctx.call("post_design_review", {"id": project_id, "review": review["id"]})
            or {}
        )
        if not posted.get("url"):
            raise artifacts.CliError(
                posted.get("message") or "the review was written but not posted"
            )
        result["posted"] = posted

    def human() -> None:
        engine.print_evidence(evidence)
        print()
        engine.print_review(review)
        if result.get("posted"):
            print(f"\nPosted: {result['posted']['url']}")
            if result["posted"].get("hub_url"):
                print(f"On the Hub: {result['posted']['hub_url']}")
        if written.get("remaining") is not None:
            print(f"({written['remaining']} design reviews left this month)")

    emit(args, result, rows=review, human=human)
    return 0


def cmd_browse(args: argparse.Namespace, ctx: Context) -> int:
    project = _full_project(ctx, args)
    if not project.get("hubUrl"):
        raise artifacts.CliError("this project has no Hub page URL")
    open_url(project["hubUrl"], no_browser=args.no_browser)
    return 0


def cmd_project_clone(args: argparse.Namespace, ctx: Context) -> int:
    project = _full_project(ctx, args)
    url = project.get("url")
    if not url:
        raise artifacts.CliError("this project has no code URL to clone")
    cmd = [
        "git",
        "clone",
        url,
        *([args.directory] if args.directory else []),
        *args.git_args,
    ]
    return subprocess.call(cmd)


def cmd_project_edit(args: argparse.Namespace, ctx: Context) -> int:
    project = _full_project(ctx, args)
    if not project.get("url"):
        raise artifacts.CliError("this project has no code URL")
    if (
        args.visibility is None
        and args.description is None
        and args.name is None
        and args.default_branch is None
    ):
        print(
            "Nothing to change: pass --description, --visibility, --name or --default-branch.",
            file=sys.stderr,
        )
        return 2
    # Edit the row where it lives: an org's project is published under the org.
    owner = (project.get("hub") or {}).get("owner") or {}
    if owner.get("type") == "org" and owner.get("handle"):
        args.org = owner["handle"]
    payload = _publish(args, ctx, project["url"], kind=None, directory=None)
    emit(args, payload, human=lambda: _print_published(payload, ctx))
    return 0


def cmd_project_delete(args: argparse.Namespace, ctx: Context) -> int:
    """Remove a project from the Hub (like ``gh repo delete``); the code stays."""
    project = _full_project(ctx, args)
    name = str(project.get("name") or "")
    if not project.get("id") or not name:
        raise artifacts.CliError("couldn't read that project's id and name")
    owner = ((project.get("hub") or {}).get("owner") or {}).get("handle")
    label = f"{owner}/{name}" if owner else name
    if not args.yes:
        if not sys.stdin.isatty():
            raise artifacts.CliError(
                f"refusing to delete {label} without --yes (no terminal to confirm on)"
            )
        typed = input(
            f"Type {name} to delete {label} ({project['id']}) from the Hub. "
            "The code repo is kept. > "
        )
        if typed.strip().lower() != name.lower():
            print("Not deleted: the name didn't match.", file=sys.stderr)
            return 1
    payload = ctx.call(
        "delete_project", {"repository_id": project["id"], "confirm": name}
    )
    emit(
        args,
        payload,
        human=lambda: print(
            f"Deleted {label} ({project['id']}) from the Hub. The code repo is untouched."
        ),
    )
    return 0


# Text files a project page mounts (same filter as the Hub's project check).
_VIEW_CHECK_TEXT = re.compile(
    r"\.(py|pyi|toml|ya?ml|json|csv|tsv|txt|md|cfg|ini|lock|svg|dxf|step|stp|xml|html|scad)$",
    re.I,
)
_VIEW_CHECK_SKIP = re.compile(
    r"(^|/)(\.git|\.venv|\.cadbuildr_code|node_modules|__pycache__)/"
)


def _view_check_files(directory: str) -> dict[str, str]:
    """The working tree's text files (tracked + untracked, not ignored): what a push would carry."""
    try:
        listed = subprocess.run(
            [
                "git",
                "-C",
                directory,
                "ls-files",
                "--cached",
                "--others",
                "--exclude-standard",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
    except (OSError, subprocess.CalledProcessError):
        raise artifacts.CliError(f"{os.path.abspath(directory)} is not a git repo")
    files: dict[str, str] = {}
    total = 0
    for path in listed:
        if not _VIEW_CHECK_TEXT.search(path) or _VIEW_CHECK_SKIP.search(path):
            continue
        full = os.path.join(directory, path)
        try:
            if os.path.getsize(full) > 2_000_000:
                continue
            with open(full, encoding="utf-8", errors="replace") as fh:
                files[path] = fh.read()
        except OSError:
            continue
        total += len(files[path])
        if total > 8_000_000:
            raise artifacts.CliError(
                "the project's text files are over 8 MB: too large to check"
            )
    return files


def cmd_project_check_views(args: argparse.Namespace, ctx: Context) -> int:
    """Build every 3D view the project's Hub page shows; exit 1 when one fails.

    Default: the pushed default branch, recorded on the Hub as `view:<id>`
    checks. `--local`: this folder's working tree, before you push (nothing
    recorded)."""
    project = artifacts.resolve_project(ctx.call, args.project or args.target, args.dir)
    body: dict[str, Any] = {"id": project["id"]}
    if args.only:
        body["only"] = args.only
    if args.local:
        body["files"] = _view_check_files(args.dir)
    status, payload = hub.invoke(
        hub_url=ctx.hub_url,
        token=ctx.token,
        name="check_project_views",
        body=body,
        session=ctx.session,
        timeout=330,
    )
    # A failing view is an answer, not an error: the Hub replies HTTP 400
    # with the report (`ok: false`), which is what this command prints.
    if not isinstance(payload, dict) or "views" not in payload:
        raise hub.HubError(status, payload)
    views = payload.get("views") or []

    def human() -> None:
        for problem in payload.get("problems") or []:
            print(f"! {problem}")
        for v in views:
            mark = "✓" if v.get("ok") else "✗"
            extra = "" if v.get("ok") else f"  [{v.get('stage')}] {v.get('error')}"
            print(f"{mark} {str(v.get('id')):<24} {str(v.get('file')):<32}{extra}")
        ok_count = sum(1 for v in views if v.get("ok"))
        where = (
            f" at {str(payload.get('commit'))[:7]}"
            if payload.get("commit")
            else " (working tree)"
        )
        print(f"{ok_count}/{len(views)} views build{where}")
        if payload.get("recorded"):
            print(
                f"Recorded {payload['recorded']} check(s): `cadbuildr project view-checks`"
            )
        for v in views:
            if not v.get("ok") and v.get("log"):
                print(f"\n--- {v.get('id')} ({v.get('file')}) ---\n{v.get('log')}")

    emit(args, payload, rows=views, human=human)
    return 0 if payload.get("ok") else 1


def cmd_project_move(args: argparse.Namespace, ctx: Context) -> int:
    """Move a project's code home on the same Hub row (the `move_project`
    command), by OWNER/NAME like the other project verbs: Forgejo -> GitHub,
    or a vendor catalog GitHub -> Forgejo (`--to forgejo:OWNER/REPO`)."""
    project = artifacts.resolve_project(ctx.call, args.project or args.target, args.dir)
    body: dict[str, Any] = {"repository_id": project["id"], "to": args.to}
    if args.create:
        body["create"] = True
    if args.github_wins:
        body["adopt"] = "github_wins"
    if args.archive_github:
        body["archive_github"] = True
    payload = ctx.call("move_project", body) or {}

    def human() -> None:
        moved = payload.get("project") or {}
        how = {
            "adopt_existing": "adopted the existing GitHub repo",
            "adopt_forgejo": "repointed to the Forgejo repo that already holds it",
        }.get(payload.get("mode") or "", "copied every branch and tag")
        print(
            f"Moved {moved.get('name') or project.get('name')} (id {moved.get('id') or project['id']}) "
            f"to {payload.get('to_url')}: {how}."
        )
        dropped = payload.get("dropped_refs") or []
        if dropped:
            print(
                f"Kept GitHub's history; {len(dropped)} Forgejo ref(s) not carried over "
                "(still readable on the archived Forgejo repo):"
            )
            for ref in dropped:
                print(f"  {ref.get('ref')}  {ref.get('reason')}")
        if payload.get("forgejo_archived") is False:
            print("Forgejo refused the archive: archive the old repo by hand.")
        reexported = payload.get("reexported_tags") or []
        if reexported:
            print(
                f"{len(reexported)} tag(s) are a separate Forgejo export of the same version:"
            )
            for ref in reexported:
                print(f"  {ref.get('ref')}")
        if payload.get("github_archived") is True:
            print(
                f"Archived the old GitHub repo {payload.get('from_url')} (read-only)."
            )
        elif payload.get("github_archived") is False:
            print(
                payload.get("github_archive_error")
                or "GitHub refused the archive: archive the old repo by hand."
            )

    emit(args, payload, human=human)
    return 0


def _promote_visuals(args: argparse.Namespace, ctx: Context) -> int:
    """`project curate --promote-visuals`: walk every public project."""
    results: list[Any] = []
    cursor: Optional[str] = None
    while True:
        status, payload = hub.promote_visuals(
            hub_url=ctx.hub_url,
            token=ctx.token,
            cursor=cursor,
            force=args.force_visuals,
            session=ctx.session,
        )
        if status >= 400:
            if isinstance(payload, dict) and payload.get("error") == "not_admin":
                payload = {
                    **payload,
                    "message": "only Hub admins can promote card visuals",
                }
            raise hub.HubError(status, payload)
        results.extend((payload or {}).get("results") or [])
        cursor = (payload or {}).get("next_cursor")
        if not cursor:
            break

    def human() -> None:
        counts: dict[str, int] = {}
        for result in results:
            counts[result.get("status", "?")] = (
                counts.get(result.get("status", "?"), 0) + 1
            )
            if result.get("status") == "failed":
                print(f"failed  {result.get('name')}: {result.get('reason')}")
        print(
            ", ".join(f"{n} {k}" for k, n in sorted(counts.items()))
            or "No public projects."
        )

    emit(args, {"results": results}, rows=results, human=human)
    return 0


def cmd_project_curate(args: argparse.Namespace, ctx: Context) -> int:
    if getattr(args, "promote_visuals", False):
        return _promote_visuals(args, ctx)
    repo_url = args.repo_url or hub.git_remote_url(args.dir)
    if not repo_url:
        print(
            f"{args.dir} has no git remote 'origin'; pass --repo-url.", file=sys.stderr
        )
        return 2
    if (
        args.featured is None
        and args.preview_url is None
        and args.suggested_prompt is None
    ):
        print(
            "Nothing to change: pass --featured/--no-featured, --preview-url or --suggested-prompt.",
            file=sys.stderr,
        )
        return 2
    status, payload = hub.curate(
        hub_url=ctx.hub_url,
        token=ctx.token,
        repo_url=hub.https_remote(repo_url),
        featured=args.featured,
        preview_url=args.preview_url,
        suggested_prompt=args.suggested_prompt,
        session=ctx.session,
    )
    if (
        status == 403
        and isinstance(payload, dict)
        and payload.get("error") == "not_admin"
    ):
        payload = {
            **payload,
            "message": "only Hub admins can curate projects",
        }
    if status >= 400:
        raise hub.HubError(status, payload)
    projects = (payload or {}).get("projects") or []

    def human() -> None:
        for project in projects:
            hub_info = project.get("hub") or {}
            featured = hub_info.get("featured", project.get("featured"))
            print(f"Curated {project.get('name')} (featured: {featured}).")
        if not projects:
            print("Curated.")

    emit(args, payload, rows=projects, human=human)
    return 0


# ── artifact ───────────────────────────────────────────────────────────


def cmd_artifact_build(args: argparse.Namespace, ctx: Context) -> int:
    from cadbuildr.cli import artifact_build

    manifest = artifact_build.run(
        args.dir,
        args.files,
        args.output,
        schemas=args.schemas,
        python=args.python,
        renderer_dir=args.renderer_dir,
        project=args.project,
        commit=args.commit,
        step=not args.no_step,
        kernel=args.kernel,
        timeout=args.timeout,
    )
    if wants_json(args):
        output.print_json(manifest)
    else:
        print(
            f"Wrote {len(manifest['entries'])} entries and manifest.json to {args.output}"
        )
    return 0


# ── documents ──────────────────────────────────────────────────────────


def cmd_documents_build(args: argparse.Namespace, ctx: Context) -> int:
    from cadbuildr.cli.documents import build as documents

    manifest = documents.run(
        args.dir,
        args.output,
        call=ctx.call,
        only=args.only,
        python=args.python,
        renderer_dir=args.renderer_dir,
        project=args.project,
        template_json=args.template_json,
    )
    out = Path(manifest["out"])
    if args.upload:
        project = artifacts.resolve_project(ctx.call, args.project, args.dir)
        manifest["uploaded"] = documents.upload(
            ctx.call, project["id"], out, manifest, session=ctx.session
        )
    if wants_json(args):
        output.print_json(manifest)
    else:
        for doc in manifest["documents"]:
            print(f"{doc['title']}: {out / doc['file']} ({doc['pages']} pages)")
        for problem in manifest.get("problems") or []:
            print(f"warning: {problem}", file=sys.stderr)
        if args.upload:
            print(
                f"Stored on the Hub, pinned to {manifest['commit'][:12]} ({manifest['revision']})"
            )
    return 0


def cmd_artifact_upload(args: argparse.Namespace, ctx: Context) -> int:
    project = artifacts.resolve_project(ctx.call, args.project, args.dir)
    results = []
    for file in args.files:
        result = artifacts.upload(
            ctx.call,
            project["id"],
            Path(file),
            kind=args.kind,
            content_type=args.content_type,
            commit_sha=args.commit,
            title=args.title,
            description=args.description,
            links=args.link,
            category=args.category,
            session=ctx.session,
        )
        results.append({"file": file, **result})
        if not wants_json(args):
            state = "uploaded" if result.get("uploaded_bytes") else "already stored"
            print(
                f"{file} → {project.get('name') or project['id']} ({state}, sha256 {result['sha256'][:12]})"
            )
    if wants_json(args):
        output.print_json(results[0] if len(results) == 1 else results)
    return 0


def _list_artifacts(
    ctx: Context, args: argparse.Namespace
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    project = artifacts.resolve_project(ctx.call, args.project, args.dir)
    body = {"repository_id": project["id"]}
    if args.commit:
        body["commit_sha"] = args.commit
    if args.kind:
        body["kind"] = args.kind
    listed = list((ctx.call("list_artifacts", body) or {}).get("artifacts") or [])
    for a in listed:
        a.setdefault("filename", artifacts.artifact_filename(a))
    return project, listed


def cmd_artifact_list(args: argparse.Namespace, ctx: Context) -> int:
    _, listed = _list_artifacts(ctx, args)

    def human() -> None:
        if not listed:
            print("No artifacts.")
            return
        output.table(
            [
                {
                    "filename": a.get("filename"),
                    "kind": a.get("kind"),
                    "size_bytes": a.get("size_bytes"),
                    "sha256": str(a.get("sha256") or "")[:12],
                    "commit_sha": str(a.get("commit_sha") or "")[:9],
                }
                for a in listed
            ],
            sys.stdout,
        )

    emit(args, {"artifacts": listed}, rows=listed, human=human)
    return 0


def cmd_artifact_download(args: argparse.Namespace, ctx: Context) -> int:
    _, listed = _list_artifacts(ctx, args)
    chosen = listed if args.all else [artifacts.pick(listed, s) for s in args.selectors]
    if not chosen:
        raise artifacts.CliError(
            "nothing to download (give a filename or sha256, or --all)"
        )
    dest = Path(args.output)
    if len(chosen) > 1 or args.output.endswith(("/", "\\")):
        dest.mkdir(parents=True, exist_ok=True)
    paths = []
    for artifact in chosen:
        path = artifacts.download(artifact, dest, session=ctx.session)
        paths.append(str(path))
        if not wants_json(args):
            print(f"{artifacts.artifact_filename(artifact)} → {path}")
    if wants_json(args):
        output.print_json({"files": paths})
    return 0


# ── library ────────────────────────────────────────────────────────────


def _libraries(ctx: Context) -> list[dict[str, Any]]:
    try:
        reply = ctx.call("list_libraries", {})
    except hub.HubError as exc:
        if exc.status == 404:
            raise artifacts.CliError(
                f"{ctx.hub_url} has no library catalog command yet (list_libraries)."
            ) from exc
        raise
    return list((reply or {}).get("libraries") or [])


def _filter_libraries(
    libs: list[dict[str, Any]], query: Optional[str]
) -> list[dict[str, Any]]:
    if not query:
        return libs
    needle = query.lower()
    return [
        lib
        for lib in libs
        if needle in str(lib.get("pypi_name", "")).lower()
        or needle in str(lib.get("description", "")).lower()
        or any(needle in str(k).lower() for k in lib.get("keywords") or [])
    ]


def _library_table(libs: list[dict[str, Any]]) -> None:
    if not libs:
        print("No libraries.")
        return
    output.table(
        [
            {
                "pypi_name": lib.get("pypi_name"),
                "version_spec": lib.get("version_spec"),
                "owner": lib.get("owner"),
                "visibility": lib.get("visibility"),
                "description": lib.get("description"),
            }
            for lib in libs
        ],
        sys.stdout,
    )


def cmd_library_list(args: argparse.Namespace, ctx: Context) -> int:
    libs = _filter_libraries(
        _libraries(ctx), getattr(args, "search", None) or getattr(args, "query", None)
    )
    emit(args, {"libraries": libs}, rows=libs, human=lambda: _library_table(libs))
    return 0


def install_line(lib: dict[str, Any]) -> Optional[str]:
    """The requirement to add for a library, when the catalog knows one."""
    if lib.get("pypi"):
        return f"{lib['pypi']}{lib.get('version_spec') or ''}"
    return None


def cmd_library_view(args: argparse.Namespace, ctx: Context) -> int:
    name = args.name.lower()
    matches = [
        lib
        for lib in _libraries(ctx)
        if name
        in (
            str(lib.get("pypi_name", "")).lower(),
            str(lib.get("id", "")).lower(),
            str(lib.get("project_id", "")).lower(),
        )
    ]
    if not matches:
        raise artifacts.CliError(
            f"no library {args.name!r} (see `cadbuildr library list`)"
        )
    for lib in matches:
        lib["install"] = install_line(lib)

    def human() -> None:
        for lib in matches:
            keys = (
                "description",
                "import_root",
                "version_spec",
                "owner",
                "visibility",
                "project_id",
                "repo",
                "pypi",
            )
            # pypi_name is the distribution name; only `pypi` means released.
            dist = lib.get("pypi_name")
            shown = {"distribution": dist, **{k: lib.get(k) for k in keys}}
            shown["install"] = lib["install"] or (
                f"not on PyPI: pin a release tag, {dist} @ git+"
                f"{lib.get('repo') or '<repo-url>'}@<tag>"
            )
            output.render({k: v for k, v in shown.items() if v not in (None, "")})
            if lib.get("example_snippet"):
                print("\nexample:\n" + str(lib["example_snippet"]).rstrip())

    data = matches[0] if len(matches) == 1 else matches
    emit(args, data, rows=data, human=human)
    return 0


def cmd_library_publish(args: argparse.Namespace, ctx: Context) -> int:
    args.kind = "library"
    code = cmd_project_publish(args, ctx)
    if code == 0 and not getattr(args, "no_release", False):
        _release_published_library(args, ctx)
    return code


def _release_published_library(args: argparse.Namespace, ctx: Context) -> None:
    """Build the pushed head's wheel on the Hub index under the library's own
    version, so projects depend on it by version range. A failure
    only warns: the library row is published either way."""
    machine = any(getattr(args, k, None) for k in ("json", "jq", "template"))
    out = sys.stderr if machine else sys.stdout
    payload = getattr(args, "_published", None) or {}
    project = payload.get("project") or {}
    owner = ((project.get("hub") or {}).get("owner") or {}).get("handle")
    name = project.get("name")
    ref = hub.release_ref(args.dir)
    ref = ref or getattr(args, "default_branch", None) or "main"
    if not owner or not name:
        print(
            "Not releasing: the Hub did not return the library's owner and name.",
            file=sys.stderr,
        )
        return
    try:
        status, body = hub.release_library(
            hub_url=ctx.hub_url,
            token=ctx.token,
            owner=owner,
            name=name,
            ref=ref,
            session=ctx.session,
        )
    except requests.RequestException as err:
        print(f"Not released on the Hub index: {err}", file=sys.stderr)
        return
    if status >= 400:
        detail = body.get("detail") if isinstance(body, dict) else body
        print(f"Not released on the Hub index ({status}): {detail}", file=sys.stderr)
        return
    print(
        f"Releasing {name} at {ref[:12]} on the Hub index under its [project].version "
        f"(run {body.get('run_id', '?')}). Projects can depend on it by version range "
        "once the wheel is built (about a minute).",
        file=out,
    )


def cmd_libs_pin(args: argparse.Namespace, ctx: Context) -> int:
    try:
        return libs_pin.run(args.dir, dry_run=args.dry_run)
    except libs_pin.PinError as exc:
        print(f"cadbuildr libs pin: {exc}", file=sys.stderr)
        return 2


# ── api ────────────────────────────────────────────────────────────────


def _typed(value: str) -> Any:
    """gh api -F: true/false/null/numbers typed, @file read from disk."""
    if value.startswith("@"):
        return Path(value[1:]).read_text() if value != "@-" else sys.stdin.read()
    if value in ("true", "false"):
        return value == "true"
    if value == "null":
        return None
    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return value


def _fields(pairs: list[str], typed: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep:
            raise artifacts.CliError(f"field {pair!r} is not key=value")
        out[key] = _typed(value) if typed else value
    return out


def cmd_api(args: argparse.Namespace, ctx: Context) -> int:
    """gh api: an authenticated request to any Hub path, reply printed as is."""
    path = args.path if args.path.startswith(("/", "http")) else "/" + args.path
    url = path if path.startswith("http") else f"{ctx.hub_url}{path}"
    if url.startswith("http") and not url.startswith(ctx.hub_url):
        raise artifacts.CliError(f"cadbuildr api only calls {ctx.hub_url} (got {url})")
    body: Any = None
    fields = {**_fields(args.raw_field, False), **_fields(args.field, True)}
    if args.input:
        text = sys.stdin.read() if args.input == "-" else Path(args.input).read_text()
        body = json.loads(text) if text.strip() else None
    elif fields:
        body = fields
    method = (args.method or ("POST" if body is not None else "GET")).upper()
    headers = {
        "Authorization": f"Bearer {ctx.token}",
        "user-agent": hub.USER_AGENT,
        "accept": "application/json",
    }
    for header in args.header:
        key, _, value = header.partition(":")
        headers[key.strip()] = value.strip()
    params = None
    if method == "GET" and fields:
        params, body = {k: str(v) for k, v in fields.items()}, None
    resp = ctx.session.request(
        method,
        url,
        json=body,
        params=params,
        headers=headers,
        timeout=120,
        allow_redirects=False,
    )
    if args.include:
        print(f"HTTP {resp.status_code}")
        for k, v in resp.headers.items():
            print(f"{k}: {v}")
        print()
    if resp.status_code in hub.REDIRECTS:
        where = resp.headers.get("location", "")
        reason = (
            "this route only accepts a browser session (cookie), not a Hub key or CLI token"
            if "/login" in where
            else f"it redirects to {where}"
        )
        print(f"cadbuildr: {path}: HTTP {resp.status_code}, {reason}.", file=sys.stderr)
        return 1
    try:
        payload = resp.json()
    except ValueError:
        sys.stdout.write(resp.text)
        return 0 if resp.status_code < 400 else 1
    if args.jq:
        sys.stdout.write(output.run_jq(payload, args.jq))
    elif args.template:
        sys.stdout.write(output.render_template(payload, args.template))
    else:
        output.print_json(payload)
    if resp.status_code >= 400:
        print(
            f"cadbuildr: {hub.error_message(resp.status_code, payload)}",
            file=sys.stderr,
        )
        return 1
    return 0


# ── generated commands (Hub command registry) ─────────────────────────


def _number(value: str) -> float | int:
    num = float(value)
    return int(num) if num.is_integer() else num


def _json_value(value: str) -> Any:
    try:
        return json.loads(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not JSON: {value}") from exc


# A tool that takes this targets one project: its command also takes -R/--dir
# and defaults to this folder's project, like the hand-written ones.
PROJECT_ARG = "repository_id"


def _add_schema_args(parser: argparse.ArgumentParser, schema: dict[str, Any]) -> None:
    props: dict[str, Any] = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    if PROJECT_ARG in props:
        _target_args(parser)
        required.discard(PROJECT_ARG)
    for name, prop in props.items():
        flag = "--" + name.replace("_", "-")
        kind = prop.get("type")
        kwargs: dict[str, Any] = {
            "dest": f"arg__{name}",
            "help": prop.get("description"),
        }
        if kind == "boolean":
            parser.add_argument(flag, action="store_true", default=None, **kwargs)
            continue
        if prop.get("enum"):
            kwargs["choices"] = prop["enum"]
        if kind in ("number", "integer"):
            kwargs["type"] = _number
            kwargs["metavar"] = "N"
        elif kind in ("object", "array"):
            kwargs["type"] = _json_value
            kwargs["metavar"] = "JSON"
        else:
            kwargs["metavar"] = name.upper()
        parser.add_argument(flag, required=name in required, **kwargs)
    parser.add_argument(
        "--args",
        dest="raw_args",
        type=_json_value,
        metavar="JSON",
        help="Extra arguments as a JSON object (merged under the flags).",
    )


def cmd_registry(args: argparse.Namespace, ctx: Context) -> int:
    body: dict[str, Any] = dict(args.raw_args or {})
    for key, value in vars(args).items():
        if key.startswith("arg__") and value is not None:
            body[key[len("arg__") :]] = value
    if hasattr(args, "project") and PROJECT_ARG not in body:
        project = artifacts.resolve_project(ctx.call, args.project, args.dir)
        body[PROJECT_ARG] = project["id"]
    payload = ctx.call(args.command_name, body)
    rows = None
    if isinstance(payload, dict):
        key = output._rows_key(payload)  # noqa: SLF001 — same module family
        rows = payload[key] if key else None
    emit(args, payload, rows=rows)
    return 0


def add_registry_commands(
    groups: dict[str, Any],
    sub: Any,
    commands: list[dict[str, Any]],
    fmt: argparse.ArgumentParser,
) -> None:
    for command in commands:
        group, verb = command.get("group"), command.get("verb")
        if (
            not group
            or not verb
            or (group, verb) in STATIC_COMMANDS
            or group in STATIC_GROUPS
        ):
            continue
        if group not in groups:
            # The Hub serves each group's help with its commands (cliPaths.ts).
            help_text = command.get("groupDescription") or f"{group} commands"
            groups[group] = sub.add_parser(
                group, help=help_text, description=help_text
            ).add_subparsers(dest="verb", required=True, metavar="<command>")
        description = str(command.get("description") or "")
        parser = groups[group].add_parser(
            verb,
            help=description.split(". ")[0],
            description=description,
            parents=[fmt],
        )
        _add_schema_args(parser, command.get("inputSchema") or {})
        parser.set_defaults(func=cmd_registry, command_name=command["name"])


def cmd_commands_refresh(args: argparse.Namespace, ctx: Context) -> int:
    commands = hub.fetch_registry(ctx.hub_url, refresh=True, session=ctx.session)
    emit(
        args,
        {"hub_url": ctx.hub_url, "commands": commands},
        rows=commands,
        human=lambda: print(f"{len(commands)} commands from {ctx.hub_url}."),
    )
    return 0 if commands else 1


def cmd_completion(args: argparse.Namespace, ctx: Context) -> int:
    commands = hub.fetch_registry(ctx.hub_url, session=ctx.session)
    sys.stdout.write(completion.SHELLS[args.shell](build_parser(commands)))
    return 0


def cmd_reference(args: argparse.Namespace, ctx: Context) -> int:
    commands = hub.fetch_registry(ctx.hub_url, session=ctx.session)
    print(completion.reference(build_parser(commands)))
    return 0


# ── parser ─────────────────────────────────────────────────────────────


def _group(sub: Any, groups: dict[str, Any], name: str, help_text: str) -> Any:
    if name not in groups:
        groups[name] = sub.add_parser(
            name, help=help_text, description=help_text
        ).add_subparsers(dest="verb", required=True, metavar="<command>")
    return groups[name]


def _publish_args(parser: argparse.ArgumentParser, *, kind: bool = True) -> None:
    parser.add_argument(
        "--dir", default=".", help="Project folder (reads its git remote). Default: ."
    )
    parser.add_argument(
        "--repo-url", help="Repo URL instead of reading --dir's remote."
    )
    parser.add_argument(
        "--visibility",
        choices=["private", "public"],
        help="Required the first time a repo is published.",
    )
    if kind:
        parser.add_argument("--kind", choices=["project", "library", "template"])
    parser.add_argument("--name")
    parser.add_argument("--description", "-d")
    parser.add_argument(
        "--pypi-name",
        help="Libraries: the PyPI name, when it is also released on PyPI (a badge).",
    )
    parser.add_argument("--default-branch")
    parser.add_argument("--org", help="Publish under this organization (slug).")


def _target_args(parser: argparse.ArgumentParser, *, positional: bool = False) -> None:
    if positional:
        parser.add_argument(
            "target",
            nargs="?",
            metavar="PROJECT",
            help="OWNER/NAME, id, name or repo URL. Default: this folder's git remote.",
        )
    parser.add_argument(
        "-R",
        "--project",
        "--repo",
        dest="project",
        metavar="OWNER/NAME",
        help="Target project: OWNER/NAME, id, name or repo URL. Default: the git remote of --dir.",
    )
    parser.add_argument("-p", dest="project", help=argparse.SUPPRESS)  # pre-gh spelling
    parser.add_argument(
        "--dir",
        default=".",
        help="Folder whose git remote names the project. Default: .",
    )


def build_parser(
    commands: Optional[list[dict[str, Any]]] = None,
) -> argparse.ArgumentParser:
    fmt = argparse.ArgumentParser(add_help=False)
    fmt.add_argument(
        "--json",
        nargs="?",
        const="",
        metavar="FIELDS",
        help="Print JSON: the whole reply, or only these comma-separated fields.",
    )
    fmt.add_argument(
        "-q",
        "--jq",
        metavar="EXPR",
        help="Filter the JSON with a jq expression (needs jq).",
    )
    fmt.add_argument(
        "-t",
        "--template",
        metavar="TPL",
        help="Format each row with {{.field}} placeholders.",
    )
    plain = argparse.ArgumentParser(add_help=False)
    plain.add_argument(
        "--json",
        nargs="?",
        const="",
        metavar="FIELDS",
        help="Print the result as JSON.",
    )

    parser = argparse.ArgumentParser(
        prog="cadbuildr",
        description=(__doc__ or "").split("\n\n")[0],
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"cadbuildr-cli {__version__}"
    )
    sub = parser.add_subparsers(dest="group", required=True, metavar="<command>")
    groups: dict[str, Any] = {}

    # auth (gh auth)
    a = _group(sub, groups, "auth", "Sign in to the Hub")
    login = a.add_parser(
        "login",
        help="Sign in (browser by default; --with-token for a Hub key).",
        description=auth.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    login.add_argument(
        "--with-token", action="store_true", help="Read a Hub key (cbmcp_*) from stdin."
    )
    login.add_argument(
        "-w",
        "--web",
        action="store_true",
        help="Sign in with the browser (the default).",
    )
    login.add_argument(
        "--key",
        action="store_true",
        help="Paste a Hub key at a prompt instead of the browser.",
    )
    login.add_argument(
        "--token", help=argparse.SUPPRESS
    )  # kept for older scripts; prefer --with-token
    login.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the sign-in link; paste back where the browser lands.",
    )
    login.add_argument(
        "--hub-url",
        "--hostname",
        dest="hub_url",
        help=f"Hub base URL (default {config.DEFAULT_HUB_URL}).",
    )
    login.set_defaults(func=cmd_auth_login)
    a.add_parser("logout", help="Forget the saved sign-in.").set_defaults(
        func=cmd_auth_logout
    )
    a.add_parser(
        "status", help="Show how the CLI is signed in.", parents=[fmt]
    ).set_defaults(func=cmd_auth_status)
    a.add_parser(
        "token", help="Print the token the CLI sends (for scripts)."
    ).set_defaults(func=cmd_auth_token)
    setup_git = a.add_parser(
        "setup-git",
        help="Let git and uv read private Hub libraries (like gh auth setup-git).",
        description=git_auth.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    setup_git.add_argument(
        "--hub-url",
        "--hostname",
        dest="hub_url",
        help="Hub base URL (default: the signed-in Hub).",
    )
    setup_git.add_argument(
        "--git-host",
        help="Git host whose URLs go through the Hub (default: the one the Hub reports; env CADBUILDR_GIT_HOST).",
    )
    setup_git.add_argument("--unset", action="store_true", help="Remove the git setup.")
    setup_git.set_defaults(func=cmd_auth_setup_git)
    # Hidden (no help=), like `library show`: git calls it, people don't.
    git_credential = a.add_parser("git-credential")
    git_credential.add_argument("operation", choices=["get", "store", "erase"])
    git_credential.set_defaults(func=cmd_auth_git_credential)

    # project (gh repo)
    p = _group(sub, groups, "project", "Hub projects (like gh repo)")
    ls = p.add_parser("list", help="List the projects you can open.", parents=[fmt])
    ls.add_argument(
        "-L",
        "--limit",
        type=int,
        default=100,
        help="Most projects to list (default 100).",
    )
    ls.add_argument("--owner", help="Only 'me' or one organization slug.")
    ls.add_argument(
        "--url",
        metavar="REPO_URL",
        help="Only the rows for this code repo URL (any spelling: ssh, https, .git).",
    )
    ls.set_defaults(func=cmd_project_list)
    view = p.add_parser(
        "view", help="Show a project (--web opens its Hub page).", parents=[fmt]
    )
    _target_args(view, positional=True)
    view.add_argument(
        "-w", "--web", action="store_true", help="Open the project's Hub page."
    )
    view.add_argument(
        "-n",
        "--no-browser",
        action="store_true",
        help="With --web: print the URL instead.",
    )
    view.set_defaults(func=cmd_project_view)
    template = p.add_parser(
        "template",
        help="Show the project's template: its tables, views and guidance.",
        parents=[fmt],
    )
    _target_args(template, positional=True)
    template.add_argument(
        "--guidance",
        action="store_true",
        help="Print only the template's guidance for agents.",
    )
    template.set_defaults(func=cmd_project_template)
    check = p.add_parser(
        "check",
        help="Check .cadbuildr/template.yaml (and the template pyproject.toml names) before you push.",
        description=(
            "Send the working copy's .cadbuildr/template.yaml and pyproject.toml to the Hub's "
            "check_project_template and print the problems the project page would show. "
            "Exits 1 when there are any."
        ),
        parents=[fmt],
    )
    check.add_argument("--dir", default=".", help="Project folder. Default: .")
    check.add_argument(
        "--kind",
        choices=["project", "library", "template"],
        help="Project kind (default project).",
    )
    check.set_defaults(func=cmd_project_check)
    upgrade = p.add_parser(
        "template-upgrade",
        help="Pin the project's template to the built-in's current version.",
        description=(
            'Rewrite `[tool.cadbuildr.project] template = "<id>@<n>"` in pyproject.toml '
            "to the version the Hub ships now. A project that names no template follows "
            "its kind's built-in and needs no upgrade."
        ),
        parents=[fmt],
    )
    upgrade.add_argument("--dir", default=".", help="Project folder. Default: .")
    upgrade.add_argument(
        "--dry-run", action="store_true", help="Print the change, write nothing."
    )
    upgrade.set_defaults(func=cmd_project_template_upgrade)
    create = p.add_parser(
        "create",
        help="Create the Hub project of an existing git repo (gh repo create --source).",
        description="Create the Hub project for a repo that already has a git remote. The Hub doesn't host new git repos from the CLI: create and push the repo first.",
        parents=[plain],
    )
    create.add_argument(
        "--source",
        "-s",
        default=".",
        help="Folder of the repo (reads its git remote). Default: .",
    )
    create.add_argument("--private", action="store_true")
    create.add_argument("--public", action="store_true")
    create.add_argument("--description", "-d")
    create.add_argument("--name")
    create.add_argument("--kind", choices=["project", "library", "template"])
    create.add_argument("--org", help="Create it under this organization (slug).")
    create.set_defaults(func=cmd_project_create, pypi_name=None, default_branch=None)
    clone = p.add_parser("clone", help="git clone a project's code repo.")
    clone.add_argument(
        "target", metavar="PROJECT", help="OWNER/NAME, id, name or repo URL."
    )
    clone.add_argument("directory", nargs="?")
    clone.add_argument(
        "git_args", nargs=argparse.REMAINDER, help="Extra git clone flags after --."
    )
    clone.set_defaults(func=cmd_project_clone, project=None, dir=".")
    edit = p.add_parser(
        "edit",
        help="Change a project's description, visibility or name.",
        parents=[plain],
    )
    _target_args(edit, positional=True)
    edit.add_argument("--description", "-d")
    edit.add_argument("--visibility", choices=["private", "public"])
    edit.add_argument("--name")
    edit.add_argument("--default-branch")
    edit.set_defaults(func=cmd_project_edit, pypi_name=None, org=None)
    delete = p.add_parser(
        "delete",
        help="Remove a project from the Hub (the code repo is kept).",
        description=(
            "Remove a project from the Hub, like `gh repo delete`: its row, "
            "collaborators, team grants and stars. The code repo is not touched. "
            "Needs admin access (the owner, or an org owner/admin)."
        ),
        parents=[plain],
    )
    _target_args(delete, positional=True)
    delete.add_argument(
        "--yes", action="store_true", help="Delete without typing the name to confirm."
    )
    delete.set_defaults(func=cmd_project_delete)
    check_views = p.add_parser(
        "check-views",
        help="Build every 3D view of the project's Hub page; exit 1 when one fails.",
        description=(
            "Build every 3D view the project's Hub page shows (template models: "
            "and views/*.py) in the page's own runtime. Default: the "
            "pushed default branch, recorded on the Hub as the checks view:<id> "
            "(the page then says 'build failed at <sha>'). --local: this folder's "
            "working tree, before you push; nothing is recorded. Exits 1 when a "
            "view fails."
        ),
        parents=[fmt],
    )
    _target_args(check_views, positional=True)
    check_views.add_argument(
        "--local",
        action="store_true",
        help="Check the working tree of --dir, not the pushed branch.",
    )
    check_views.add_argument(
        "--only",
        action="append",
        metavar="VIEW",
        help="Only this view id (repeatable).",
    )
    check_views.set_defaults(func=cmd_project_check_views)
    move = p.add_parser(
        "move",
        help="Move a project's code between Forgejo and GitHub, on the same Hub project.",
        description=(
            "Move a project's code home from the Hub's own git host (Forgejo) to "
            "GitHub. The Hub project keeps its id, stars and runs; the Forgejo repo "
            "is archived read-only. A GitHub repo that already has the code is "
            "adopted in place; one that diverged needs --github-wins. "
            "Vendor catalogs live on Forgejo: --to forgejo:OWNER/REPO repoints one "
            "from GitHub to the Forgejo repo that already holds it "
            "(--archive-github archives the GitHub repo afterwards)."
        ),
        parents=[fmt],
    )
    _target_args(move, positional=True)
    move.add_argument(
        "--to",
        required=True,
        metavar="github:OWNER/REPO|forgejo:OWNER/REPO",
        help="The new home (forgejo: for vendor catalogs only).",
    )
    move.add_argument(
        "--create",
        action="store_true",
        help="Create the GitHub repo when it doesn't exist.",
    )
    move.add_argument(
        "--github-wins",
        action="store_true",
        help="The GitHub repo diverged from Forgejo: keep GitHub's history and drop the Forgejo-only refs.",
    )
    move.add_argument(
        "--archive-github",
        action="store_true",
        help="With --to forgejo:...: archive the old GitHub repo (never deleted) after the repoint.",
    )
    move.set_defaults(func=cmd_project_move)
    pub = p.add_parser(
        "publish",
        help="Put this repo on the Hub (or update it). Folders without a git remote are refused.",
        parents=[plain],
    )
    _publish_args(pub)
    pub.set_defaults(func=cmd_project_publish)
    cur = p.add_parser(
        "curate",
        help="Hub admins: feature a public project, set its card image or suggested prompt.",
        description=(
            "Set the catalog's editorial fields on a published public project "
            "(POST /api/v1/projects/curate). Only Hub admins may. "
            "An empty string clears --preview-url or --suggested-prompt."
        ),
        parents=[fmt],
    )
    cur.add_argument(
        "--dir", default=".", help="Project folder (reads its git remote). Default: ."
    )
    cur.add_argument("--repo-url", help="Repo URL instead of reading --dir's remote.")
    feat = cur.add_mutually_exclusive_group()
    feat.add_argument(
        "--featured",
        dest="featured",
        action="store_true",
        default=None,
        help="Show it in the home gallery and Explore's Featured sort.",
    )
    feat.add_argument(
        "--no-featured",
        dest="featured",
        action="store_false",
        help="Stop featuring it.",
    )
    cur.add_argument(
        "--preview-url",
        metavar="URL",
        help='https card image (for repos without preview.png); "" clears it.',
    )
    cur.add_argument(
        "--suggested-prompt",
        metavar="TEXT",
        help='Prompt the Prototype prefills from the card; "" clears it.',
    )
    cur.add_argument(
        "--promote-visuals",
        action="store_true",
        help=(
            "Copy every public project's card image into the Hub's artifact "
            "store (newest screenshot, else the committed preview). Ignores --dir."
        ),
    )
    cur.add_argument(
        "--force-visuals",
        action="store_true",
        help="With --promote-visuals: redo projects already promoted.",
    )
    cur.set_defaults(func=cmd_project_curate)

    # documents: the PDFs the project's template declares
    docs = _group(
        sub,
        groups,
        "documents",
        "Manufacturing drawings and assembly instructions, as PDFs",
    )
    dbld = docs.add_parser(
        "build",
        help="Build the drawings and assembly instructions the project's template declares.",
        description="Read the `documents:` block of .cadbuildr/template.yaml (resolved by the Hub's "
        "template rules), run each model in the headless Prototype viewer and print ISO drawing "
        "sheets (hidden-line views, title block, revision) and an assembly step book to PDF, with "
        "one picture per page. With --upload the PDFs are stored on the project, pinned to the "
        "commit they were built from: commit first. Set the viewer up once with "
        "`cadbuildr mcp --install-browser`.",
        parents=[plain],
    )
    dbld.add_argument(
        "--dir", "-C", default=".", metavar="DIR", help="The project folder. Default: ."
    )
    dbld.add_argument(
        "--output",
        "-o",
        default="out/documents",
        metavar="DIR",
        help="Folder to write to. Default: out/documents (keep it out of git).",
    )
    dbld.add_argument(
        "--only",
        choices=["drawings", "assembly_instructions"],
        help="Build one document. Default: every one the template declares.",
    )
    dbld.add_argument(
        "--upload",
        action="store_true",
        help="Store the PDFs and page pictures on the project, pinned to HEAD.",
    )
    dbld.add_argument(
        "-R",
        "--project",
        metavar="OWNER/NAME",
        help="The project. Default: this folder's git remote.",
    )
    dbld.add_argument(
        "--python",
        help="Interpreter with the project's dependencies, when the folder has no .venv.",
    )
    dbld.add_argument(
        "--renderer-dir",
        help="A headless viewer build to use instead of the installed one.",
    )
    dbld.add_argument(
        "--template-json",
        metavar="FILE",
        help="A resolved template (get_project_template / check_project_template output) "
        "instead of asking the Hub; for offline builds.",
    )
    dbld.set_defaults(func=cmd_documents_build)

    # artifact (gh release upload|download|view)
    art = _group(
        sub, groups, "artifact", "Project artifacts (like gh release upload/download)"
    )
    bld = art.add_parser(
        "build",
        help="Build what a project page shows first: mesh, GLB, STEP, thumbnail and a manifest.",
        description="Run each entry file (a Python file that calls show()) and write its mesh, GLB, "
        "STEP files, thumbnail and DAG, plus manifest.json, to a folder a site can serve. "
        "Meshing is done by the headless Prototype viewer (set it up once with "
        "`cadbuildr mcp --install-browser`), so no kernel-api call, sign-in or key is needed.",
        parents=[plain],
    )
    bld.add_argument(
        "files",
        nargs="*",
        metavar="FILE",
        help="Entry files, relative to the project folder. The first is the default. "
        "Default: [tool.cadbuildr] entrypoint of pyproject.toml, else main.py.",
    )
    bld.add_argument(
        "--output",
        "-o",
        default="out/cadbuildr",
        metavar="DIR",
        help="Folder to write to. Default: out/cadbuildr.",
    )
    bld.add_argument(
        "--dir", "-C", default=".", metavar="DIR", help="The project folder. Default: ."
    )
    bld.add_argument(
        "--schemas",
        metavar="DIR",
        help="Folder of <entry file name>.schema.json parameter schemas "
        "(cadbuildr.foundation.parameters); a matching one is copied and gives the entry "
        "its title and default values.",
    )
    bld.add_argument(
        "-R",
        "--project",
        metavar="OWNER/NAME",
        help="Written to the manifest. Default: this folder's git remote.",
    )
    bld.add_argument(
        "--commit", help="Written to the manifest. Default: this folder's HEAD."
    )
    bld.add_argument(
        "--python",
        help="Interpreter with the project's dependencies, when the folder has no .venv.",
    )
    bld.add_argument(
        "--renderer-dir",
        help="A headless viewer build to use instead of the installed one.",
    )
    bld.add_argument("--no-step", action="store_true", help="Skip the STEP files.")
    bld.add_argument(
        "--kernel",
        choices=["ironstream", "replicad"],
        help="The CAD kernel that meshes. Default: the viewer's own (ironstream). "
        "replicad is kernel-api's kernel, so its mesh cache keys equal kernel-api's.",
    )
    bld.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help="How long the viewer may take on one step of an entry (meshing, export). "
        "Default: 150. Raise it for big models.",
    )
    bld.set_defaults(func=cmd_artifact_build)
    up = art.add_parser(
        "upload",
        help="Upload files to a project's artifact repository.",
        description="Upload files to a project's artifact repository: create the upload, PUT the bytes to storage, finalize. Content already stored is not sent twice.",
        parents=[plain],
    )
    up.add_argument("files", nargs="+", metavar="FILE")
    _target_args(up)
    up.add_argument(
        "--kind",
        metavar="KIND",
        help="Artifact kind (default: from the file extension). The Hub checks it; "
        "known kinds: " + ", ".join(artifacts.KINDS) + ".",
    )
    up.add_argument(
        "--content-type", help="MIME type (default: from the file extension)."
    )
    up.add_argument(
        "--commit", help="Git commit sha (project version) to key the artifact to."
    )
    up.add_argument("--title")
    up.add_argument("--description")
    up.add_argument(
        "--link",
        action="append",
        metavar="REL=ID",
        help="What the file is about, e.g. about=SUB-legs or verifies=REQ-012 "
        "(repeatable). The project page groups reports by these.",
    )
    up.add_argument(
        "--category",
        help="Report category: analysis, test, review or simulation.",
    )
    up.set_defaults(func=cmd_artifact_upload)
    down = art.add_parser(
        "download", help="Download artifacts by filename or sha256.", parents=[plain]
    )
    down.add_argument(
        "selectors",
        nargs="*",
        metavar="NAME|SHA256",
        help="Artifact filename, title or sha256 prefix.",
    )
    _target_args(down)
    down.add_argument(
        "--all", action="store_true", help="Download every listed artifact."
    )
    down.add_argument(
        "--kind", choices=artifacts.KINDS, help="Only artifacts of this kind."
    )
    down.add_argument("--commit", help="Only artifacts of this commit sha.")
    down.add_argument(
        "--output",
        "-o",
        "--dir-out",
        dest="output",
        default=".",
        help="File or folder to write to. Default: .",
    )
    down.set_defaults(func=cmd_artifact_download)
    al = art.add_parser("list", help="List a project's artifacts.", parents=[fmt])
    _target_args(al)
    al.add_argument(
        "--kind", choices=artifacts.KINDS, help="Only artifacts of this kind."
    )
    al.add_argument("--commit", help="Only artifacts of this commit sha.")
    al.set_defaults(func=cmd_artifact_list)

    # library
    lib = _group(sub, groups, "library", "Libraries (kind=library Hub projects)")
    lls = lib.add_parser("list", help="Libraries you can use.", parents=[fmt])
    lls.add_argument("--search", "-s", help="Filter by name, description or keyword.")
    lls.set_defaults(func=cmd_library_list)
    lsearch = lib.add_parser(
        "search",
        help="Search libraries by name, description or keyword.",
        parents=[fmt],
    )
    lsearch.add_argument("query")
    lsearch.set_defaults(func=cmd_library_list)
    for name, hidden in (("view", False), ("show", True)):
        kwargs = (
            {}
            if hidden
            else {"help": "One library: import root, version, install line, example."}
        )
        lview = lib.add_parser(name, parents=[fmt], **kwargs)
        lview.add_argument(
            "name",
            help="Distribution name (cadbuildr-stdlib), catalog id or project id.",
        )
        lview.set_defaults(func=cmd_library_view)
    lpub = lib.add_parser(
        "publish",
        help="Put this library repo on the Hub (project publish --kind library).",
        parents=[plain],
    )
    _publish_args(lpub, kind=False)
    lpub.add_argument(
        "--no-release",
        action="store_true",
        help=(
            "Don't build the pushed head's wheel on the Hub index. By default a "
            "publish releases it under its [project].version, so projects can "
            "depend on the library by version range."
        ),
    )
    lpub.set_defaults(func=cmd_library_publish)

    # libs: this project's library dependencies (local, no Hub call)
    libs = _group(sub, groups, "libs", "This project's library dependencies")
    pin = libs.add_parser(
        "pin",
        help="Add git pins for the unreleased libraries your git-pinned libraries need.",
        description=(libs_pin.__doc__ or "").strip(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    pin.add_argument("--dir", default=".", help="Project folder. Default: .")
    pin.add_argument(
        "--dry-run", action="store_true", help="Print the pins, write nothing."
    )
    pin.set_defaults(func=cmd_libs_pin)

    # pull requests (gh pr)
    pr = _group(
        sub,
        groups,
        "pr",
        "Pull requests of a project (like gh pr), on GitHub or CADbuildr git",
    )
    prl = pr.add_parser("list", help="List the project's pull requests.", parents=[fmt])
    _target_args(prl)
    prl.add_argument("-s", "--state", choices=["open", "closed", "all"], default="open")
    prl.set_defaults(func=cmd_pr_list)
    prv = pr.add_parser(
        "view",
        help="Show a pull request: files, reviews (--web opens its Hub page).",
        parents=[fmt],
    )
    prv.add_argument("number", type=int)
    _target_args(prv)
    prv.add_argument(
        "-w", "--web", action="store_true", help="Open the pull request's Hub page."
    )
    prv.add_argument(
        "-n",
        "--no-browser",
        action="store_true",
        help="With --web: print the URL instead.",
    )
    prv.set_defaults(func=cmd_pr_view)
    prb = pr.add_parser(
        "browse", help="Open the pull requests page, or one pull request, on the Hub."
    )
    prb.add_argument("number", type=int, nargs="?")
    _target_args(prb)
    prb.add_argument(
        "-n", "--no-browser", action="store_true", help="Print the URL instead."
    )
    prb.set_defaults(func=cmd_pr_browse)

    # design review
    rev = sub.add_parser(
        "review",
        help="Mechanical design review of a pull request or a local change (Pro).",
        description=(
            "Builds the template's 3D views and the changed Python files at base and head with the headless renderer, "
            "diffs and lints the template's tables, then has the Hub write a design review (a Hub model with the "
            "project's skills as rubric). --post puts it on the pull request with inline comments and screenshots. "
            "Without --pr it reviews this folder's HEAD against --base (default origin's default branch)."
        ),
        parents=[fmt],
    )
    rev.add_argument(
        "--pr", type=int, help="Pull request number on the project's git host."
    )
    rev.add_argument(
        "--base",
        help="Without --pr: the revision to compare with. Default: origin's default branch.",
    )
    rev.add_argument(
        "--head", help="Without --pr: the revision to review. Default: HEAD."
    )
    rev.add_argument(
        "--post",
        action="store_true",
        help="Post the review on the pull request (needs --pr).",
    )
    rev.add_argument(
        "--no-llm",
        action="store_true",
        help="Only collect and print the evidence; no Hub review.",
    )
    rev.add_argument(
        "--no-render", action="store_true", help="Skip building the 3D models."
    )
    rev.add_argument(
        "--tier",
        choices=["small", "medium", "large"],
        default="medium",
        help="Model size. Default medium.",
    )
    rev.add_argument(
        "--python",
        help="Python that runs the models (default: the repo's .venv, then python3).",
    )
    rev.add_argument(
        "--out",
        metavar="DIR",
        help="Also write evidence.json and the screenshots here.",
    )
    _target_args(rev)
    rev.set_defaults(func=cmd_review)

    # top-level
    browse = sub.add_parser("browse", help="Open the project's Hub page (gh browse).")
    _target_args(browse, positional=True)
    browse.add_argument(
        "-n",
        "--no-browser",
        action="store_true",
        help="Print the URL instead of opening it.",
    )
    browse.set_defaults(func=cmd_browse)
    api = sub.add_parser(
        "api",
        help="Make an authenticated request to the Hub API (gh api).",
        description=(
            "Call any Hub path with your sign-in and print the JSON reply. "
            "-f key=value adds a string field, -F key=value a typed one (numbers, true/false/null, @file). "
            "Fields make it a POST with a JSON body (a GET sends them as query parameters)."
        ),
    )
    api.add_argument(
        "path", help="Path such as /api/v1/commands/get_me or api/v1/projects."
    )
    api.add_argument(
        "-X", "--method", help="HTTP method (default GET, POST with fields)."
    )
    api.add_argument(
        "-f", "--raw-field", action="append", default=[], metavar="KEY=VALUE"
    )
    api.add_argument("-F", "--field", action="append", default=[], metavar="KEY=VALUE")
    api.add_argument(
        "--input", metavar="FILE", help="JSON body from a file (- for stdin)."
    )
    api.add_argument("-H", "--header", action="append", default=[], metavar="KEY:VALUE")
    api.add_argument(
        "-i",
        "--include",
        action="store_true",
        help="Print the status line and headers.",
    )
    api.add_argument("-q", "--jq", metavar="EXPR")
    api.add_argument("-t", "--template", metavar="TPL")
    api.set_defaults(func=cmd_api)
    comp = sub.add_parser(
        "completion", help="Print a shell completion script (gh completion)."
    )
    comp.add_argument(
        "-s", "--shell", choices=sorted(completion.SHELLS), default="bash"
    )
    comp.set_defaults(func=cmd_completion)
    sub.add_parser(
        "reference", help="Print every command and its flags (gh help reference)."
    ).set_defaults(func=cmd_reference)
    sub.add_parser(
        "commands", help="Refresh the command list from the Hub.", parents=[plain]
    ).set_defaults(func=cmd_commands_refresh)
    sub.add_parser(
        "mcp",
        help="The local Prototype MCP over stdio, without the desktop app "
        "(`claude mcp add cadbuildr -- cadbuildr mcp`); --connect attaches to the app.",
        add_help=False,
    )
    from cadbuildr.cli.mcp.verbs import VERBS

    for verb, summary in VERBS.items():
        sub.add_parser(verb, help=summary, add_help=False)

    add_registry_commands(groups, sub, commands or [], fmt)
    for name, entry in sorted(plugin_commands().items()):
        if name not in sub.choices:
            package = entry.dist.name if entry.dist else entry.value
            sub.add_parser(name, help=f"Commands added by the {package} package.")
    return parser


def _strip_leading_json(argv: list[str]) -> tuple[list[str], bool]:
    """``cadbuildr --json <group> …``: a bare --json ahead of the command."""
    found = False
    while argv and argv[0] == "--json":
        argv, found = argv[1:], True
    return argv, found


def _run_plugin(name: str, entry: Any, argv: list[str]) -> int:
    """Run a command another package added, the way its own console script would."""
    sys.argv = [f"cadbuildr {name}", *argv]
    code = entry.load()()
    return code if isinstance(code, int) else 0


def main(argv: Optional[Sequence[str]] = None, *, session: Any = requests) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    plugins = plugin_commands() if argv and not argv[0].startswith("-") else {}
    if argv and argv[0] in plugins:
        return _run_plugin(argv[0], plugins[argv[0]], argv[1:])
    if argv and argv[0] == "mcp":
        from cadbuildr.cli import mcp

        return mcp.main(argv[1:])
    if argv and argv[0] in ("render", "measure"):
        from cadbuildr.cli.mcp import verbs

        return verbs.main(argv[0], argv[1:])
    if argv[:2] == ["help", "reference"]:
        argv = ["reference"]
    elif argv and argv[0] == "help":
        argv = [*argv[1:], "--help"]
    argv, leading_json = _strip_leading_json(argv)
    ctx = Context(session)
    static = bool(argv) and (
        tuple(argv[:2]) in STATIC_COMMANDS
        or argv[0] in STATIC_GROUPS
        or argv[0] in ("--version", "-V")
    )
    commands = [] if static else hub.fetch_registry(ctx.hub_url, session=session)
    if not static and not commands and argv and not argv[0].startswith("-"):
        print(
            f"cadbuildr: {ctx.hub_url} served no command list (GET /api/v1/commands), so only "
            "the built-in commands exist (auth, project, artifact, library, api, browse).",
            file=sys.stderr,
        )
    args = build_parser(commands).parse_args(argv)
    if leading_json and getattr(args, "json", None) is None:
        args.json = ""
    func: Callable[[argparse.Namespace, Context], int] = args.func
    try:
        return int(func(args, ctx))
    except NotSignedIn as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_AUTH
    except hub.HubError as exc:
        if wants_json(args):
            output.print_json(exc.payload, sys.stderr)
        print(f"cadbuildr: {exc}", file=sys.stderr)
        return EXIT_AUTH if exc.status == 401 or exc.status in hub.REDIRECTS else 1
    except (
        artifacts.CliError,
        auth.AuthError,
        git_auth.GitAuthError,
        output.FormatError,
    ) as exc:
        print(f"cadbuildr: {exc}", file=sys.stderr)
        return 1
    except requests.RequestException as exc:
        print(f"cadbuildr: can't reach {ctx.hub_url}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
