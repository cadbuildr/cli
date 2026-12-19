# cadbuildr-cli

`cadbuildr`, the command line for the [CADbuildr Hub](https://hub.cadbuildr.com),
in the spirit of `gh`: sign in, create and publish projects, upload and
download artifacts, find libraries, start sessions and task runs.

Most commands are generated from the Hub command registry
(`GET /api/v1/commands`). Every Hub MCP tool is also `cadbuildr <group> <verb>`,
run through `POST /api/v1/commands/<name>`, so the CLI, the REST API and the
MCP stay the same. A tool named `add_team_member` is `cadbuildr team add-member`;
one that takes a `repository_id` (`project transfer`, `project move`, …) also
takes `-R` and defaults to this folder's project. Commands that do more than one call or touch local files
are written by hand, shaped like their `gh` counterparts (table below).

### Install

You need Python 3.10 or newer. With [uv](https://docs.astral.sh/uv/):

```bash
uv tool install cadbuildr-cli          # or: pipx install cadbuildr-cli
cadbuildr --version
cadbuildr auth login
```

Upgrade with `uv tool upgrade cadbuildr-cli`. Full guide:
<https://documentation.cadbuildr.com/agents/cli>.

### If you know `gh`

| gh | cadbuildr |
|---|---|
| `gh auth login / logout / status / token` | `cadbuildr auth login / logout / status / token` |
| `gh auth login --with-token < t` | `cadbuildr auth login --with-token < key.txt` |
| `gh repo list` | `cadbuildr project list` |
| `gh repo view [--web]` | `cadbuildr project view [OWNER/NAME] [--web]` |
| `gh repo create --source .` | `cadbuildr project create --private` (the git repo must exist) |
| `gh repo clone OWNER/NAME` | `cadbuildr project clone OWNER/NAME` |
| `gh repo edit` | `cadbuildr project edit --description … --visibility …` |
| `gh browse` | `cadbuildr browse` |
| `gh pr list / view / view --web` | `cadbuildr pr list / view / browse` |
| `gh release upload / download / view` | `cadbuildr artifact upload / download / list` |
| `gh search repos` | `cadbuildr library search` |
| `gh api <path>` | `cadbuildr api <path>` (`-X`, `-f`, `-F`, `--input`, `-H`, `--jq`) |
| `-R OWNER/REPO` | `-R OWNER/NAME` (default: this folder's git remote) |
| `--json f1,f2 --jq … --template …` | the same, on list and view commands |
| `gh completion -s zsh` | `cadbuildr completion -s zsh` |
| `gh help reference` | `cadbuildr help reference` |
| exit codes 0 / 1 / 2 / 4 | the same: ok / failed / usage / not signed in |

### Sign in

```bash
cadbuildr auth login                   # browser sign-in (Hub OAuth, PKCE, loopback)
cadbuildr auth login --no-browser      # headless: open the link anywhere, paste back where it lands
cadbuildr auth login --with-token < key.txt   # a Hub key (Hub Settings → MCP API Keys), for CI/agents
cadbuildr auth status                  # how the CLI is signed in
cadbuildr auth whoami                  # who the Hub thinks you are (generated command)
cadbuildr auth token                   # print the token (for curl / scripts)
cadbuildr auth logout
```

A browser sign-in keeps an access token (1 hour) and a refresh token
(30 days, renewed on every use) in `~/.config/cadbuildr/credentials.json`
(mode 600). A key never expires until you revoke it in Hub Settings.
`CADBUILDR_TOKEN` (a key, a Hub OAuth access token or a Firebase ID token)
wins over the saved sign-in; `CADBUILDR_HUB_URL` points at another Hub.

### Projects

```bash
cadbuildr project list --json nameWithOwner,visibility
cadbuildr project view ada/gear              # or no argument: this folder's git remote
cadbuildr project view --web                 # open the Hub page (also: cadbuildr browse)
cadbuildr project create --private           # Hub project for this folder's existing git repo
cadbuildr project publish --dir ../gripper --kind library --visibility public
cadbuildr project edit --description "M3 gripper"
cadbuildr project clone ada/gear
cadbuildr project move ada/gear --to github:ada/gear   # Forgejo -> GitHub, same Hub project
cadbuildr project move cadbuildr/vendor-x --to forgejo:cadbuildr/vendor-x --archive-github   # vendor catalog back to Forgejo
cadbuildr project curate --featured --suggested-prompt "a gripper for M3 bolts"   # Hub admins only
```

`project move` keeps the same Hub project (id, stars, runs) and archives the
Forgejo repo read-only. If the GitHub repo already has commits, it is
adopted as is (nothing pushed) when it contains every Forgejo tag and the
Forgejo default branch; if it diverged the move fails (409
`github_repo_diverged`, listing the refs) unless you pass `--github-wins`,
which keeps GitHub's history and prints the Forgejo-only refs it drops.
Vendor catalogs live on Forgejo, so they are the one project that moves back:
`--to forgejo:OWNER/REPO` repoints the same Hub project to a Forgejo repo
that already has every GitHub tag (export it first; 409
`forgejo_repo_diverged` otherwise), and `--archive-github` archives the GitHub
repo afterwards (never deleted; a refusal is printed, the move stands).

How the project's Hub page is set up, from its [template](https://documentation.cadbuildr.com/hub/project-templates):

```bash
cadbuildr project template                   # tables, views, where to extend it; --guidance for the agent text
```

Only repo-backed folders can be published; a folder with no `origin` remote
is refused. A library repo (`--kind library`, or a `pyproject.toml` with a
`[tool.cadbuildr.library]` table) also sends its package metadata, which
the library catalog serves.

### Artifacts

```bash
cadbuildr artifact upload out/bracket.step out/bracket.stl   # kind from the extension
cadbuildr artifact upload render.png --kind screenshot --commit $(git rev-parse HEAD)
cadbuildr artifact list -R ada/gear --json filename,sha256
cadbuildr artifact download bracket.step -o out/
cadbuildr artifact download --all --kind stl -o meshes/
```

The project is the folder's git remote unless you pass `-R`
(`OWNER/NAME`, an id, a project name or a repo URL). An upload creates a
direct-to-storage session, PUTs the bytes and finalizes, so the Hub checks
size and md5; content already stored is not sent again. Downloads are
checked against their sha256.

### Build what a project page shows

```bash
cadbuildr mcp --install-browser        # once: the headless viewer (needs cadbuildr-cli[mcp])
cadbuildr artifact build examples/fort.py examples/brick.py -o site/cadbuildr
```

`artifact build` runs each entry file (a Python file that calls `show()`) and
writes, per entry, the mesh, a GLB, the STEP files, a thumbnail and the DAG,
plus a `manifest.json` that lists them:

```text
site/cadbuildr/manifest.json
site/cadbuildr/fort/mesh.json  model.glb  step.zip  thumbnail.png  dag.json
```

Run it in the workflow that publishes the project's site, before the site is
built. A page that reads `cadbuildr/manifest.json` then shows the model with
no kernel call, no key and no Python in the browser, and only builds live when
a visitor changes something. Meshing is done by the same viewer as
`cadbuildr mcp`, on the machine that runs the command: it needs no sign-in and
calls no CADbuildr service. Each viewer step of an entry may take 150 s; give
a big model longer with `--timeout SECONDS`.

- No `FILE`: the `[tool.cadbuildr] entrypoint` of `pyproject.toml`, else `main.py`.
  The first entry is the manifest's `default`; an entry's id is its file name.
- `--schemas DIR`: a `<file name>.schema.json` there (written by
  `cadbuildr.foundation.parameters`) is copied next to the entry and gives it
  its title and default values.
- The Python is the folder's `.venv`, or `--python`. `--no-step` skips STEP.
- `--kernel ironstream|replicad`: the kernel that meshes. The default is the
  viewer's own (IronStream). Each entry records its `kernel`, `kernelVersion`
  and `meshCacheKey`, the key kernel-api and the SDK compute for that kernel
  and the entry's `dag.json`; with `--kernel replicad` it equals kernel-api's.
- Every `url` in the manifest is relative to the manifest. The mesh has the
  shape kernel-api answers for `format: "json"`; the GLB is in metres, Y up.
  The format is described at the top of `cadbuildr/cli/artifact_build.py`.
- The build fails, and writes no `manifest.json`, when the manifest's
  `default` names no entry, or when `cadbuildr/story.yaml` does not play: its
  `entry:` names no built entry, or an anchor names no part of that entry
  (checked by the viewer with the story code the page runs).

### Libraries

```bash
cadbuildr library list
cadbuildr library search gear
cadbuildr library view cadbuildr-stdlib       # import root, version range, install line, example
cadbuildr library publish --visibility private   # = project publish --kind library
```

A library that isn't on PyPI yet is used through a git tag. Its own
dependencies on other unreleased libraries need pins too, since installers
ignore a dependency's `[tool.uv.sources]`:

```bash
cadbuildr libs pin --dry-run   # print the git pins this project still needs
cadbuildr libs pin             # add them to ./pyproject.toml
```

### Pull requests and design review

```bash
cadbuildr pr list                    # this project's pull requests (--state closed|all)
cadbuildr pr view 4 [--web]          # one pull request, its files and reviews
cadbuildr review --pr 4              # design review of PR 4, printed here
cadbuildr review --pr 4 --post       # ... and posted on the pull request
cadbuildr review --base main         # review this folder's commits since main
```

`review` builds each changed model at the base and the head on your machine
with the headless renderer (`--no-render` skips it), lints the requirements
and BOM tables, and sends that evidence to the Hub, which writes the review
at a Hub tier (`--tier small|medium|large`). `--no-llm` prints the evidence
only. Pro projects get 30 reviews a month.

### Everything else

`cadbuildr --help` lists every group the Hub serves (`session`, `task`,
`viewer`, …); `cadbuildr <group> <verb> --help` shows each command's flags,
taken from the tool's input schema. `--args '<json>'` passes arguments the
flags don't cover. Add `--json` to any command for the raw reply.
`cadbuildr api <path>` calls any Hub endpoint with your sign-in. The
command list is cached for a day in `~/.cache/cadbuildr/`;
`cadbuildr commands` refreshes it. `cadbuildr reference` prints every
command; `eval "$(cadbuildr completion -s zsh)"` adds shell completion.

Old spellings (`library show`, `-p`, `auth login --token`) still work for
one release.

### Local Prototype MCP (`cadbuildr mcp`)

`cadbuildr mcp` serves the CADbuildr Prototype app's local MCP over stdio, with
or without the app. Headless, it writes and runs Foundation files, renders them
in the app's own viewer (headless Chromium), and screenshots, measures,
inspects and exports them (STL, GLB, STEP). Tools that need the app's UI answer
`needs_app`; `--connect` forwards every call to the running app instead.

```bash
uv tool install 'cadbuildr-cli[mcp]'
cadbuildr mcp --install-browser                 # headless Chromium + renderer, once
claude mcp add cadbuildr -- cadbuildr mcp       # headless, in this folder
claude mcp add cadbuildr -- cadbuildr mcp --connect   # the open Prototype app
```

For one call from a shell, with no MCP client: `cadbuildr render FILE
[--view hero] [--out x.png]` saves a picture (default `out/<file>-<view>.png`)
and `cadbuildr measure FILE [--density 2.7]` prints the measure JSON.

`--allow-path DIR` (repeatable) adds folders the tools may touch; nothing
outside the workspace and those folders is reachable. The tool list is the
app's own (generated from the app's tool router), so both hosts expose the
same contract.

### Hosted kernel-api client

To compile a Foundation model on your own machine you don't need this: use
[`cadbuildr-castiron`](https://pypi.org/project/cadbuildr-castiron/)
(`castiron.compile(model, format="step")`, in process, no network). The
client below calls the hosted kernel-api service (or a self-hosted one) to
render a Foundation DAG as a JSON mesh, STL or STEP, or as Onshape
FeatureScript.

```python
from cadbuildr.cli.kernel_api import KernelApiClient
from cadbuildr.foundation.dag_utils import show_dag

client = KernelApiClient()  # $CADBUILDR_API_KEY for the hosted service
stl = client.download_stl(dag=show_dag(model))
step = client.render(dag=show_dag(model), format="step")
```

The base URL comes from `CAD_COMPILE_API_BASE_URL` or
`CADBUILDR_KERNEL_API_BASE_URL` (default `https://kernel-api.cadbuildr.com`);
`CADBUILDR_KERNEL_SOCKET` switches to a local kernel sidecar on a unix socket.
It moved here from `cadbuildr.foundation.coms.kernel_api` with the same API:
change the import, nothing else.

### Not there yet

- Publishing a static HTML page or site to a project: the Hub has no
  endpoint that serves one. `artifact upload page.html` stores the file, but
  its signed link expires and relative assets don't resolve.
- A true device-code sign-in (code typed on another device, nothing pasted
  back): the Hub's device flow (`/api/auth/desktop-device/*`) hands out a
  Firebase custom token meant for the desktop app, not a Hub token.
