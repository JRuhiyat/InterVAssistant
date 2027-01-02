"""One-click browser loopback sign-in helper for copilot-lite Pro / Account mode."""

from __future__ import annotations

import html
import json
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# pyrefly: ignore [missing-import]
from PyQt6.QtCore import QObject, pyqtSignal

from backend.token_store import ACCOUNT_EMAIL_KEY, TokenStore, set_auth_pref


def _render_result_page(title: str, message: str, ok: bool) -> bytes:
    accent = "#10B981" if ok else "#EF4444"
    body = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>{html.escape(title)}</title>
  <style>
    body {{
      margin: 0;
      min-height: 100vh;
      display: grid;
      place-items: center;
      background: #0f172a;
      color: #f8fafc;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    }}
    .card {{
      max-width: 420px;
      padding: 28px 32px;
      border-radius: 14px;
      background: #1e293b;
      border: 1px solid rgba(148, 163, 184, 0.25);
      text-align: center;
      box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
    }}
    .dot {{
      width: 42px;
      height: 42px;
      margin: 0 auto 14px;
      border-radius: 999px;
      background: {accent}22;
      border: 2px solid {accent};
      color: {accent};
      font-size: 20px;
      line-height: 38px;
      font-weight: 700;
    }}
    h1 {{ margin: 0 0 8px; font-size: 18px; }}
    p {{ margin: 0; color: #cbd5e1; font-size: 14px; line-height: 1.5; }}
  </style>
</head>
<body>
  <div class="card">
    <div class="dot">{"✓" if ok else "!"}</div>
    <h1>{html.escape(title)}</h1>
    <p>{html.escape(message)}</p>
  </div>
</body>
</html>"""
    return body.encode("utf-8")


def _extract_auth_params(params: dict[str, str]) -> tuple[str, str, str, str, str, str]:
    """Return ``(state, jwt, session_token, email, error, error_description)``."""
    state = str(params.get("state") or "").strip()
    jwt = str(
        params.get("jwt")
        or params.get("token")
        or params.get("access_token")
        or ""
    ).strip()
    session_token = str(
        params.get("session_token")
        or params.get("session")
        or ""
    ).strip()
    email = str(params.get("email") or "").strip()
    error = str(params.get("error") or "").strip()
    error_description = str(params.get("error_description") or "").strip()
    return state, jwt, session_token, email, error, error_description


def _append_query_params(url: str, extra: dict[str, str]) -> str:
    parts = urlsplit(url)
    query_items = dict(parse_qsl(parts.query, keep_blank_values=True))
    query_items.update(extra)
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query_items), parts.fragment)
    )


class BrowserAuthSession(QObject):
    """Temporary loopback HTTP server (``127.0.0.1:0/callback``) for one-click sign-in."""

    succeeded = pyqtSignal(dict)
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(
        self,
        token_store: TokenStore,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._token_store = token_store
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._done_event = threading.Event()
        self._cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._state = ""
        self._port = 0
        self._emitted = False

    @property
    def port(self) -> int:
        return self._port

    @property
    def state(self) -> str:
        return self._state

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self._port}/callback" if self._port else ""

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive() and not self._done_event.is_set()

    def _emit_once(self, kind: str, payload: Any = None) -> None:
        with self._lock:
            if self._emitted:
                return
            self._emitted = True
        self._done_event.set()
        if kind == "succeeded":
            self.succeeded.emit(payload or {})
        elif kind == "failed":
            self.failed.emit(str(payload or "Sign-in failed."))
        elif kind == "cancelled":
            self.cancelled.emit()

    def _shutdown_server(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.server_close()
            except Exception:
                pass

    def _handle_callback_params(self, params: dict[str, str]) -> tuple[int, bytes]:
        state, jwt, session_token, email, error, error_desc = _extract_auth_params(params)

        if not state or not secrets.compare_digest(state, self._state):
            return (
                400,
                _render_result_page(
                    "Invalid sign-in state",
                    "CSRF state validation failed. Please return to copilot-lite and try again.",
                    ok=False,
                ),
            )

        if error:
            detail = error_desc or error
            self._emit_once("failed", f"Sign-in denied: {detail}")
            return (
                400,
                _render_result_page(
                    "Sign-in cancelled",
                    f"{detail} You can close this tab.",
                    ok=False,
                ),
            )

        if not jwt and not session_token:
            return (
                400,
                _render_result_page(
                    "Missing credentials",
                    "The callback did not include a JWT or session token. Please try again.",
                    ok=False,
                ),
            )

        # Persist credentials in OS keyring (WinVaultKeyring on Windows).
        if jwt:
            self._token_store.set_jwt(jwt)
            if self._token_store.get_jwt() != jwt:
                err = self._token_store.last_error or "verification read-back mismatch"
                self._emit_once("failed", f"Failed to store sign-in token: {err}")
                return (
                    500,
                    _render_result_page(
                        "Storage error",
                        "Could not save credentials securely on this device.",
                        ok=False,
                    ),
                )

        if session_token:
            self._token_store.set_session_token(session_token)

        self._token_store.set_mode("pro")
        if email:
            set_auth_pref(ACCOUNT_EMAIL_KEY, email)

        result = {
            "jwt": jwt,
            "session_token": session_token,
            "email": email,
        }
        self._emit_once("succeeded", result)
        return (
            200,
            _render_result_page(
                "You're signed in",
                "You're signed in — you can close this tab and return to copilot-lite.",
                ok=True,
            ),
        )

    def start(
        self,
        login_url: str,
        timeout_sec: float = 180.0,
        open_browser: bool = True,
    ) -> str:
        """Start the loopback server and open ``login_url`` in the default browser.

        Returns the full browser launch URL including ``redirect_uri`` and ``state``.
        """
        clean_url = str(login_url or "").strip()
        if not clean_url.startswith(("http://", "https://")):
            raise ValueError("Login URL must start with http:// or https://.")

        self.cancel(emit_signal=False)
        self._done_event.clear()
        self._cancel_event.clear()
        with self._lock:
            self._emitted = False

        self._state = secrets.token_urlsafe(24)
        session_ref = self

        class _CallbackHandler(BaseHTTPRequestHandler):
            def _send_html(self, status_code: int, body: bytes) -> None:
                self.send_response(status_code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                if parsed.path != "/callback":
                    self._send_html(
                        404,
                        _render_result_page("Not found", "Invalid callback path.", ok=False),
                    )
                    return

                params = dict(parse_qsl(parsed.query, keep_blank_values=True))
                status_code, body = session_ref._handle_callback_params(params)
                self._send_html(status_code, body)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlsplit(self.path)
                if parsed.path != "/callback":
                    self._send_html(
                        404,
                        _render_result_page("Not found", "Invalid callback path.", ok=False),
                    )
                    return

                try:
                    content_len = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    content_len = 0
                raw_body = self.rfile.read(max(0, min(content_len, 65536))).decode("utf-8", "replace")
                ctype = (self.headers.get("Content-Type") or "").lower()
                params: dict[str, str] = {}
                if "application/json" in ctype:
                    try:
                        data = json.loads(raw_body)
                        if isinstance(data, dict):
                            params = {str(k): str(v) for k, v in data.items() if v is not None}
                    except ValueError:
                        params = {}
                else:
                    params = dict(parse_qsl(raw_body, keep_blank_values=True))
                status_code, body = session_ref._handle_callback_params(params)
                self._send_html(status_code, body)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                # Silence noisy HTTP logs to avoid leaking query parameters.
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), _CallbackHandler)
        server.daemon_threads = True
        self._server = server
        self._port = int(server.server_address[1])

        def _serve() -> None:
            server.timeout = 0.25
            deadline = time.monotonic() + max(5.0, float(timeout_sec))
            try:
                while not self._done_event.is_set() and not self._cancel_event.is_set():
                    if time.monotonic() >= deadline:
                        self._emit_once("failed", "Sign-in timed out. Please try again.")
                        break
                    try:
                        server.handle_request()
                    except OSError:
                        break
            finally:
                self._shutdown_server()

        thread = threading.Thread(target=_serve, daemon=True)
        self._thread = thread
        thread.start()

        browser_url = _append_query_params(
            clean_url,
            {
                "redirect_uri": self.redirect_uri,
                "state": self._state,
            },
        )
        if open_browser:
            try:
                webbrowser.open(browser_url)
            except Exception as exc:
                self._emit_once("failed", f"Could not open browser: {exc}")
                self._shutdown_server()
        return browser_url

    def cancel(self, emit_signal: bool = True) -> None:
        """Stop waiting for the browser callback and shut down the loopback server."""
        was_running = self.is_running
        self._cancel_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        self._shutdown_server()
        if emit_signal and was_running:
            self._emit_once("cancelled")
