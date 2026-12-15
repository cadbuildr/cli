"""Signing the CLI in to the Hub.

Two ways, like ``gh auth login``:

* **Browser** (default): the Hub's OAuth 2.1 server (``/oauth/authorize`` +
  ``/api/mcp/token``, PKCE S256, loopback redirect, the same flow MCP
  clients use). The CLI keeps the access token (1 h) and the refresh token
  (30 days, renewed on every refresh), so a machine that is used at least
  once a month stays signed in.
  On a machine without a browser, ``--no-browser`` prints the sign-in link:
  open it anywhere, approve, and paste back the address the browser ends on
  (``http://127.0.0.1:…/callback?code=…``; that page may fail to load,
  which is fine).
* **Key**: a Hub MCP API key (``cbmcp_*``, Hub Settings → MCP API Keys),
  from ``--with-token`` (stdin) or the prompt. Keys don't expire; use them
  for CI and long-lived agents.

``CADBUILDR_TOKEN`` always wins over the saved sign-in.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import os
import secrets
import threading
import time
import urllib.parse
import webbrowser
from typing import Any, Callable, Optional

import requests

from cadbuildr.cli import config

CLIENT_ID = "cadbuildr-cli"
SCOPE = "cad"
# Refresh this long before the access token's expiry.
REFRESH_MARGIN_S = 120


class AuthError(RuntimeError):
    pass


# ── token resolution ─────────────────────────────────────────────────────


def resolve_token(*, session: Any = requests) -> str:
    """The token to send: ``CADBUILDR_TOKEN``, the saved key, or the saved
    browser sign-in (refreshed when it is about to expire). "" when signed out."""
    env = os.environ.get("CADBUILDR_TOKEN", "").strip()
    if env:
        return env
    creds = config.load_credentials()
    if creds.get("token"):
        return str(creds["token"]).strip()
    access = str(creds.get("access_token") or "")
    if not access:
        return ""
    if float(creds.get("expires_at") or 0) - REFRESH_MARGIN_S > time.time():
        return access
    refresh = str(creds.get("refresh_token") or "")
    if not refresh:
        return ""
    hub_url = str(creds.get("hub_url") or config.resolve_hub_url())
    try:
        tokens = _token_request(
            hub_url,
            {"grant_type": "refresh_token", "refresh_token": refresh},
            session=session,
        )
    except AuthError:
        return ""  # expired refresh token: the caller says "run auth login"
    config.save_credentials(_oauth_credentials(hub_url, tokens))
    return str(tokens["access_token"])


def describe_credentials() -> dict[str, Any]:
    """What ``auth status`` prints. Never includes a secret."""
    if os.environ.get("CADBUILDR_TOKEN", "").strip():
        return {"signed_in": True, "method": "CADBUILDR_TOKEN"}
    creds = config.load_credentials()
    out: dict[str, Any] = {
        "hub_url": config.resolve_hub_url(),
        "credentials": str(config.credentials_path()),
    }
    if creds.get("token"):
        token = str(creds["token"])
        return {**out, "signed_in": True, "method": "key", "key": token[:14] + "…"}
    if creds.get("access_token"):
        return {
            **out,
            "signed_in": True,
            "method": "browser",
            "access_token_expires_at": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ",
                time.gmtime(float(creds.get("expires_at") or 0)),
            ),
        }
    return {**out, "signed_in": False}


# ── key sign-in ─────────────────────────────────────────────────────────


def save_key(token: str, hub_url: Optional[str] = None) -> str:
    creds: dict[str, Any] = {"token": token.strip()}
    if hub_url:
        creds["hub_url"] = hub_url.rstrip("/")
    return str(config.save_credentials(creds))


# ── browser sign-in (OAuth 2.1 + PKCE, loopback redirect) ─────────────────


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def new_pkce() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(48))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def authorize_url(hub_url: str, redirect_uri: str, challenge: str, state: str) -> str:
    query = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": CLIENT_ID,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "scope": SCOPE,
            "state": state,
        }
    )
    return f"{hub_url.rstrip('/')}/oauth/authorize?{query}"


def _token_request(
    hub_url: str, form: dict[str, str], *, session: Any = requests
) -> dict[str, Any]:
    resp = session.post(
        f"{hub_url.rstrip('/')}/api/mcp/token",
        data={**form, "client_id": CLIENT_ID},
        timeout=30,
    )
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    if resp.status_code >= 400 or not payload.get("access_token"):
        detail = (
            payload.get("error_description") or payload.get("error") or resp.status_code
        )
        raise AuthError(f"the Hub refused the sign-in ({detail})")
    return payload


def _oauth_credentials(hub_url: str, tokens: dict[str, Any]) -> dict[str, Any]:
    return {
        "hub_url": hub_url.rstrip("/"),
        "access_token": tokens["access_token"],
        "refresh_token": tokens.get("refresh_token"),
        "expires_at": time.time() + float(tokens.get("expires_in") or 3600),
    }


def code_from_redirect(url: str, state: str) -> str:
    """The ``code`` of the address the browser was sent back to."""
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url.strip()).query)
    if query.get("error"):
        raise AuthError(f"sign-in not approved ({query['error'][0]})")
    if query.get("state", [""])[0] != state:
        raise AuthError("that address belongs to another sign-in (state mismatch)")
    code = query.get("code", [""])[0]
    if not code:
        raise AuthError("no ?code= in that address")
    return code


def _wait_for_redirect(
    state: str, timeout: float, announce: Callable[[str, str], None]
) -> tuple[str, str]:
    """Serve one loopback callback; returns (code, redirect_uri)."""
    result: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 — http.server API
            if not self.path.startswith("/callback"):
                self.send_response(404)
                self.end_headers()
                return
            try:
                result["code"] = code_from_redirect(self.path, state)
                body = "Signed in. You can close this tab and go back to the terminal."
            except AuthError as exc:
                result["error"] = str(exc)
                body = f"Sign-in failed: {exc}"
            self.send_response(200)
            self.send_header("content-type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *_: Any) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/callback"
    announce(redirect_uri, state)
    server.timeout = 1.0
    deadline = time.time() + timeout
    try:
        while not result and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    if "error" in result:
        raise AuthError(result["error"])
    if "code" not in result:
        raise AuthError("timed out waiting for the browser")
    return result["code"], redirect_uri


def login_browser(
    hub_url: str,
    *,
    open_browser: bool = True,
    timeout: float = 300,
    out: Callable[[str], None] = print,
    read_line: Callable[[str], str] = input,
    session: Any = requests,
) -> str:
    """Run the browser sign-in and save it. Returns the credentials path."""
    verifier, challenge = new_pkce()
    state = secrets.token_urlsafe(16)
    if open_browser:

        def announce(redirect_uri: str, state_: str) -> None:
            url = authorize_url(hub_url, redirect_uri, challenge, state_)
            out(
                "Opening the Hub in your browser to sign in. If it doesn't open, visit:"
            )
            out(f"  {url}")
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()

        code, redirect_uri = _wait_for_redirect(state, timeout, announce)
    else:
        # The redirect target only has to be a loopback address the Hub
        # accepts; nothing listens there, the user pastes it back.
        port = 1024 + secrets.randbelow(60000)
        redirect_uri = f"http://127.0.0.1:{port}/callback"
        out("Open this link in any browser, sign in and approve:")
        out(f"  {authorize_url(hub_url, redirect_uri, challenge, state)}")
        out(
            "The browser then goes to http://127.0.0.1:…/callback?code=… "
            "(that page may not load; that's expected)."
        )
        code = code_from_redirect(read_line("Paste that address here: "), state)
    tokens = _token_request(
        hub_url,
        {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        },
        session=session,
    )
    return str(config.save_credentials(_oauth_credentials(hub_url, tokens)))
