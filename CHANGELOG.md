# Changelog

## 0.4.0

- Pins the IronStream 0.1.1 headless renderer, which fixes the ISO 7040 nut thread. Run `cadbuildr mcp --install-browser` again after upgrading to get the new renderer.
- `library publish` releases the pushed head on the Hub package index under the library's own `[project].version` (no git tag needed), so projects can depend on a private Hub library by version range. `--no-release` skips it.
- `render FILE` and `measure FILE`: one headless tool call from a shell, with no MCP client and no desktop app. `render` saves a PNG named after the file and view (`out/<file>-<view>.png`, or `--out`) so repeated renders don't overwrite each other; `measure` prints the `measure` tool's JSON.
- `mcp --install-browser` says to install the `[mcp]` extra when Playwright is missing, instead of failing with `No module named playwright`.
- `cadbuildr.cli.kernel_api`: the hosted kernel-api client (`KernelApiClient`, `KernelApiError`), moved from `cadbuildr.foundation.coms.kernel_api` with the same API and environment variables (`CAD_COMPILE_API_BASE_URL`, `CADBUILDR_KERNEL_API_BASE_URL`, `CADBUILDR_API_KEY`, `CADBUILDR_KERNEL_SOCKET`). Foundation no longer ships a network client; to migrate, change the import.
- `artifact build --timeout SECONDS`: how long the viewer may take on one step of an entry. The default stays 150 s; big models (container-home, steel-shed) need longer. A timeout now names the entry that ran out of time.
- `cadbuildr pr list / view / browse`: a project's pull requests from the Hub, like `gh pr`.
- `cadbuildr review [--pr N] [--base REF] [--post]`: design review of a pull request or a local range. Renders the changed models at both revisions, lints the template tables, and has the Hub write the review; `--post` puts it on the pull request with inline comments and images.

## 0.3.1

- Pins the headless renderer that reports the kernel and the mesh cache key. 0.3.0 still pinned the earlier renderer, so its `artifact build` writes null for `kernel`, `kernelVersion` and `meshCacheKey`. Run `cadbuildr mcp --install-browser` again after upgrading to get the new renderer.

## 0.3.0

- `artifact build`: each manifest entry now names the kernel that really meshed it (`kernel`), that kernel's version (`kernelVersion`) and the mesh cache key of its `dag.json` (`meshCacheKey`, the key kernel-api and `@cadbuildr/sdk-react` compute). A page that holds a DAG can tell from the key that a built mesh is the mesh of that DAG. 0.2.0 wrote `"kernel": "replicad"` for every entry although the viewer meshes with IronStream by default.
- `artifact build --kernel ironstream|replicad`: choose the kernel. `replicad` is kernel-api's kernel, so its keys equal kernel-api's.
- The three fields are null with a headless renderer older than this release's pin, which cannot tell.

## 0.2.0

First PyPI release: `uv tool install cadbuildr-cli`.

- `artifact build [FILE…] -o DIR`: build what a project page shows before any kernel runs. Each entry file is run and shown in the headless viewer of `cadbuildr mcp`, then written as a mesh (kernel-api's JSON shape), a GLB, a zip of STEP files, a thumbnail and the DAG (without its `library` stamps, as a kernel compiles it), with a `manifest.json` that lists them. No sign-in, key or kernel-api call.
- `cadbuildr --help` lists only user-facing groups, each with a one-line summary (`org`, `team`, `session`, `task`). Another installed package can add a top-level command through the `cadbuildr.cli.commands` entry point group; it is listed with the package's name.
- `mcp --install-browser` also installs the headless renderer: it downloads the build pinned in `mcp/data/renderer.json` into the cache and refuses it unless its sha256 matches. `--renderer-dir` and `CADBUILDR_RENDERER_DIR` still win.
- `project move OWNER/NAME --to forgejo:OWNER/REPO [--archive-github]`: bring a vendor catalog from GitHub back to Forgejo on the same Hub project, once the Forgejo repo has every GitHub tag; `--archive-github` archives the GitHub repo afterwards.
- `project move OWNER/NAME --to github:OWNER/REPO [--create] [--github-wins]`: move a project's code from Forgejo to GitHub on the same Hub project. A GitHub repo that already has the code is adopted in place; `--github-wins` adopts a diverged one and lists the Forgejo refs it drops.
- `project template [--guidance]`: read a project's template (its tables, views and guidance for agents) from the Hub.

## 0.1.0

First release: the `cadbuildr` command line for the CADbuildr Hub, shaped like `gh`.

- `auth login|logout|status|token`: browser sign-in (OAuth 2.1 + PKCE), `--no-browser` paste-back, `--with-token` for Hub keys, `CADBUILDR_TOKEN`.
- `project list|view|create|clone|edit|publish|curate` and `browse`, targeting `-R OWNER/NAME` or the folder's git remote.
- `artifact upload|download|list`: direct-to-storage uploads, sha256-checked downloads.
- `library list|search|view|publish`.
- `libs pin [--dry-run]`: git pins for the unreleased libraries a project's git-pinned libraries need.
- `api <path>` for any Hub endpoint; `completion -s bash|zsh|fish`; `reference`.
- `--json [FIELDS]`, `--jq`, `--template` on list and view commands; exit codes 0/1/2/4.
- Every Hub MCP tool is also a command, generated from the Hub command registry. Project-scoped ones (`repository_id`) take `-R`/`--dir` like the hand-written commands, so the org, team, transfer and move tools land as `cadbuildr org …`, `team …`, `project transfer|move` with no CLI change.
