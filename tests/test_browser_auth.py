from __future__ import annotations

import json
import sys
import threading
import types
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import MagicMock

if "PyQt6" not in sys.modules:
    qtcore = types.ModuleType("PyQt6.QtCore")

    class _DummyQObject:
        def __init__(self, *args, **kwargs) -> None:
            pass

    class _DummyQSettings:
        def __init__(self, *args, **kwargs) -> None:
            self._data: dict[str, object] = {}

        def value(self, key: str, default=None, type=None):
            return self._data.get(key, default)

        def setValue(self, key: str, value) -> None:
            self._data[key] = value

        def sync(self) -> None:
            pass

    def _pyqt_signal(*args, **kwargs):
        class _Descriptor:
            def __set_name__(self, owner, name):
                self.name = name

            def __get__(self, instance, owner):
                if instance is None:
                    return self
                emitter = instance.__dict__.get(self.name)
                if emitter is None:
                    emitter = MagicMock()
                    instance.__dict__[self.name] = emitter
                return emitter

        return _Descriptor()

    qtcore.QObject = _DummyQObject
    qtcore.QSettings = _DummyQSettings
    qtcore.pyqtSignal = _pyqt_signal
    pyqt6 = types.ModuleType("PyQt6")
    pyqt6.QtCore = qtcore
    sys.modules["PyQt6"] = pyqt6
    sys.modules["PyQt6.QtCore"] = qtcore

from backend.browser_auth import BrowserAuthSession
from backend.token_store import ACCOUNT_EMAIL_KEY, TokenStore, get_auth_pref


def _make_memory_store() -> TokenStore:
    store = TokenStore()
    store._using_memory_fallback = True
    store._mem.clear()
    if hasattr(store.settings, "_data"):
        store.settings._data.clear()
    return store


def test_loopback_rejects_bad_state_then_accepts_valid_get_callback():
    store = _make_memory_store()
    session = BrowserAuthSession(token_store=store)
    events: list[dict] = []
    done = threading.Event()

    def _on_ok(payload):
        events.append(payload)
        done.set()

    session.succeeded.emit.side_effect = _on_ok
    launch_url = session.start("http://127.0.0.1:3000/login", timeout_sec=10, open_browser=False)

    parsed = urllib.parse.urlsplit(launch_url)
    qs = dict(urllib.parse.parse_qsl(parsed.query))
    assert qs["redirect_uri"] == f"http://127.0.0.1:{session.port}/callback"
    assert qs["state"] == session.state

    # 1. Bad CSRF state must return 400 and NOT store credentials.
    bad_url = f"{session.redirect_uri}?state=wrong&jwt=evil&session_token=bad"
    try:
        urllib.request.urlopen(bad_url, timeout=3)
        raise AssertionError("Expected HTTP 400 for invalid CSRF state")
    except urllib.error.HTTPError as exc:
        assert exc.code == 400
    assert store.get_jwt() is None
    assert not done.is_set()

    # 2. Valid callback stores JWT, session token, email, sets mode='pro', and shuts down.
    ok_query = urllib.parse.urlencode(
        {
            "state": session.state,
            "jwt": "jwt-from-browser",
            "session_token": "sess-from-browser",
            "email": "dev@example.com",
        }
    )
    with urllib.request.urlopen(f"{session.redirect_uri}?{ok_query}", timeout=3) as resp:
        assert resp.status == 200
        html_body = resp.read().decode("utf-8")
        assert "signed in" in html_body.lower()

    assert done.wait(timeout=3)
    assert store.get_jwt() == "jwt-from-browser"
    assert store.get_session_token() == "sess-from-browser"
    assert store.get_mode() == "pro"
    assert len(events) == 1
    assert events[0]["email"] == "dev@example.com"


def test_loopback_accepts_post_json_callback():
    store = _make_memory_store()
    session = BrowserAuthSession(token_store=store)
    done = threading.Event()
    session.succeeded.emit.side_effect = lambda _p: done.set()

    session.start("http://127.0.0.1:3000/login", timeout_sec=10, open_browser=False)
    body = json.dumps(
        {
            "state": session.state,
            "jwt": "jwt-post",
            "session_token": "sess-post",
            "email": "post@example.com",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        session.redirect_uri,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        assert resp.status == 200

    assert done.wait(timeout=3)
    assert store.get_jwt() == "jwt-post"
    assert store.get_session_token() == "sess-post"
    assert store.get_mode() == "pro"


def test_loopback_cancel_stops_server():
    store = _make_memory_store()
    session = BrowserAuthSession(token_store=store)
    cancelled = threading.Event()
    session.cancelled.emit.side_effect = cancelled.set

    session.start("http://127.0.0.1:3000/login", timeout_sec=30, open_browser=False)
    assert session.is_running
    session.cancel(emit_signal=True)
    assert cancelled.wait(timeout=2)
    assert not session.is_running
    assert get_auth_pref(ACCOUNT_EMAIL_KEY, "") in ("", "dev@example.com", "post@example.com")
