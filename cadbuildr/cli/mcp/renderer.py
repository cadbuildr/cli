"""The headless renderer: the Prototype's own viewer in headless Chromium.

The desktop app sends viewer work (screenshot, export_meshes, export_dag,
measure, inspect) to its webview. Headless, the same renderer code runs in
a page built from the app (`headless.html`): it mounts the app's CAD viewer
and calls the same handlers as the desktop bridge. Playwright drives it;
nothing here draws pixels or meshes geometry itself.

Why a browser and not a server-side render: the kernel-api returns meshes
and STEP, not images, so a server render would need a second renderer that
looks unlike the app. The rAF freeze that bites the desktop comes from a
hidden window; a headless page is never hidden, and the Stage capture is
synchronous anyway.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import http.server
import json
import os
import shutil
import sys
import tarfile
import tempfile
import threading
import urllib.request
from pathlib import Path
from typing import Any, Optional

from cadbuildr.cli import config

PAGE = "headless.html"
READY_TIMEOUT_MS = 120_000
CALL_TIMEOUT_S = 150.0

CHROMIUM_ARGS = [
    # WebGL without a GPU: SwiftShader through ANGLE.
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--ignore-gpu-blocklist",
    "--disable-dev-shm-usage",
]


# The hosted renderer build this CLI release was tested with: a tarball of
# that page, on the public download host the desktop app's installers are
# served from, pinned by sha256 so a changed file is refused, never run.
PIN_FILE = Path(__file__).parent / "data" / "renderer.json"


class RendererUnavailable(RuntimeError):
    pass


def renderer_pin() -> Optional[dict[str, str]]:
    """The pinned hosted renderer, or None when this build pins none."""
    try:
        pin = json.loads(PIN_FILE.read_text())
    except (OSError, ValueError):
        return None
    if not (pin.get("url") and pin.get("sha256")):
        return None
    return pin


def _pinned_cache_dir(pin: dict[str, str]) -> Path:
    return config.cache_dir() / "renderer" / pin["sha256"][:16]


def find_renderer_dir(explicit: Optional[str] = None) -> Path:
    """`--renderer-dir`, then CADBUILDR_RENDERER_DIR, then the installed pinned build."""
    pin = renderer_pin()
    candidates = [
        explicit,
        os.environ.get("CADBUILDR_RENDERER_DIR"),
        str(_pinned_cache_dir(pin)) if pin else None,
    ]
    for candidate in candidates:
        if candidate and (Path(candidate).expanduser() / PAGE).is_file():
            return Path(candidate).expanduser().resolve()
    raise RendererUnavailable(
        "no headless renderer installed. Run `cadbuildr mcp --install-browser`, or point "
        "`--renderer-dir` / CADBUILDR_RENDERER_DIR at a folder that holds a renderer build."
    )


def _safe_extract(archive: tarfile.TarFile, target: Path) -> None:
    root = target.resolve()
    for member in archive.getmembers():
        dest = (target / member.name).resolve()
        if not (member.isfile() or member.isdir()) or (
            dest != root and root not in dest.parents
        ):
            raise RendererUnavailable(
                f"refusing unexpected entry in the renderer archive: {member.name}"
            )
    if sys.version_info >= (3, 12):
        archive.extractall(target, filter="data")
    else:
        archive.extractall(target)


def install_renderer(force: bool = False) -> Path:
    """Download the pinned renderer build into the cache, checking its sha256."""
    pin = renderer_pin()
    if pin is None:
        raise RendererUnavailable(
            "this cadbuildr-cli build pins no hosted renderer; point `--renderer-dir` / "
            "CADBUILDR_RENDERER_DIR at a folder that holds a renderer build."
        )
    target = _pinned_cache_dir(pin)
    if (target / PAGE).is_file() and not force:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        archive_path = Path(tmp) / "renderer.tar.gz"
        digest = hashlib.sha256()
        with urllib.request.urlopen(
            pin["url"], timeout=120
        ) as response, archive_path.open("wb") as out:
            for chunk in iter(lambda: response.read(1 << 20), b""):
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != pin["sha256"]:
            raise RendererUnavailable(
                f"renderer download does not match its pin (got sha256 {digest.hexdigest()}, "
                f"expected {pin['sha256']}); not installing it."
            )
        staging = Path(tmp) / "renderer"
        staging.mkdir()
        with tarfile.open(archive_path, "r:gz") as archive:
            _safe_extract(archive, staging)
        if not (staging / PAGE).is_file():
            raise RendererUnavailable(f"the renderer archive has no {PAGE}")
        if target.exists():
            shutil.rmtree(target)
        staging.rename(target)
    print(
        f"installed the headless renderer {pin.get('version', '')} in {target}",
        file=sys.stderr,
    )
    return target


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".wasm": "application/wasm",
        ".js": "text/javascript",
        ".mjs": "text/javascript",
    }

    def log_message(
        self, format: str, *args: Any
    ) -> None:  # noqa: A002 - stdlib signature
        pass

    def end_headers(self) -> None:
        # Cross-origin isolation lets the kernel use SharedArrayBuffer.
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Embedder-Policy", "require-corp")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        super().end_headers()


class Renderer:
    """One headless page, started on first use and kept warm."""

    def __init__(
        self,
        renderer_dir: Optional[str] = None,
        *,
        width: int = 1280,
        height: int = 960,
        kernel: Optional[str] = None,
        call_timeout: float = CALL_TIMEOUT_S,
    ) -> None:
        self._explicit_dir = renderer_dir
        # Seconds one page call may take; a big model meshes for longer.
        self._call_timeout = call_timeout
        # None: the viewer's own default kernel.
        self._kernel = kernel
        self._size = {"width": width, "height": height}
        self._lock = asyncio.Lock()
        self._page: Any = None
        self._browser: Any = None
        self._playwright: Any = None
        self._httpd: Optional[http.server.ThreadingHTTPServer] = None
        self.console: list[str] = []

    async def _start(self) -> None:
        directory = find_renderer_dir(self._explicit_dir)
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RendererUnavailable(
                "the headless renderer needs Playwright: install 'cadbuildr-cli[mcp]', "
                "then run `cadbuildr mcp --install-browser`"
            ) from exc
        handler = functools.partial(_QuietHandler, directory=str(directory))
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        port = self._httpd.server_address[1]
        self._playwright = await async_playwright().start()
        try:
            self._browser = await self._playwright.chromium.launch(
                headless=True, args=CHROMIUM_ARGS
            )
        except Exception as exc:  # noqa: BLE001 - surface Playwright's own hint
            raise RendererUnavailable(
                f"could not start Chromium ({exc}). Run `cadbuildr mcp --install-browser`."
            ) from exc
        page = await self._browser.new_page(viewport=self._size, device_scale_factor=1)
        if self._kernel:
            # The switch the desktop app sets from CADBUILDR_CAD_KERNEL; the
            # viewer reads it when it starts its kernel.
            await page.add_init_script(
                f"window.__CADBUILDR_CAD_KERNEL__ = {json.dumps(self._kernel)};"
            )
        page.on("console", lambda msg: self._remember(f"{msg.type}: {msg.text}"))
        page.on("pageerror", lambda err: self._remember(f"pageerror: {err}"))
        await page.goto(f"http://127.0.0.1:{port}/{PAGE}")
        await page.wait_for_function(
            "() => window.__cadbuildrHeadless?.ready === true", timeout=READY_TIMEOUT_MS
        )
        self._page = page

    def _remember(self, line: str) -> None:
        self.console.append(line)
        del self.console[:-200]

    async def call(self, method: str, payload: Any = None) -> Any:
        """`window.__cadbuildrHeadless[method](payload)` in the page."""
        async with self._lock:
            if self._page is None:
                await self._start()
            script = "([m, p]) => window.__cadbuildrHeadless[m](p)"
            return await asyncio.wait_for(
                self._page.evaluate(script, [method, payload]), self._call_timeout
            )

    async def supports(self, method: str) -> bool:
        """Whether this renderer build has `window.__cadbuildrHeadless[method]`."""
        async with self._lock:
            if self._page is None:
                await self._start()
            script = "(m) => typeof window.__cadbuildrHeadless[m] === 'function'"
            return bool(
                await asyncio.wait_for(
                    self._page.evaluate(script, method), self._call_timeout
                )
            )

    async def print_document(
        self, html: str, *, selector: str = "section.sheet", pixel_ratio: float = 2.0
    ) -> tuple[bytes, list[bytes]]:
        """Print an HTML document of fixed-size pages to a vector PDF, and
        photograph each page (`selector`) for screens that show no PDF.

        The same Chromium as the viewer, in a page of its own; each section
        carries its paper size as a named CSS page."""
        async with self._lock:
            if self._page is None:
                await self._start()
            page = await self._browser.new_page(device_scale_factor=pixel_ratio)
            try:
                await page.set_content(html, wait_until="load")
                pdf = await page.pdf(prefer_css_page_size=True, print_background=True)
                await page.emulate_media(media="screen")
                shots = [
                    await section.screenshot(type="png")
                    for section in await page.query_selector_all(selector)
                ]
            finally:
                await page.close()
            return pdf, shots

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.close()
        if self._playwright is not None:
            await self._playwright.stop()
        if self._httpd is not None:
            self._httpd.shutdown()
        self._page = self._browser = self._playwright = self._httpd = None
