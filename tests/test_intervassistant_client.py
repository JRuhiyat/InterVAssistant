from __future__ import annotations

import sys
import threading
import time
import types
from unittest.mock import MagicMock, patch

# pyrefly: ignore [missing-import]
import pytest


# Allow running headless (or under Python 3.14) even if PyQt6 shared libs/display aren't configured.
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

    qtwidgets = types.ModuleType("PyQt6.QtWidgets")
    qtwidgets.QMessageBox = MagicMock()
    qtwidgets.QWidget = object

    pyqt6 = types.ModuleType("PyQt6")
    pyqt6.QtCore = qtcore
    pyqt6.QtWidgets = qtwidgets

    sys.modules["PyQt6"] = pyqt6
    sys.modules["PyQt6.QtCore"] = qtcore
    sys.modules["PyQt6.QtWidgets"] = qtwidgets


from backend.api_client import (
    AuthRequiredError,
    InterVAssistantClient,
    QuotaError,
    TokenStore,
)


def _make_response(status_code: int, payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.__enter__.return_value = resp
    resp.status_code = status_code
    resp.headers = {}
    resp.text = str(payload)
    resp.json.return_value = payload
    resp.raise_for_status.side_effect = (
        None if 200 <= status_code < 300 else RuntimeError(f"HTTP {status_code}")
    )
    return resp


def _build_client(
    byok_mock: MagicMock,
    *,
    with_byok_key: bool = True,
) -> tuple[InterVAssistantClient, TokenStore]:
    with patch("keyring.get_password", return_value=None), patch(
        "keyring.set_password"
    ), patch("keyring.delete_password"):
        store = TokenStore()
        # Force in-memory storage during unit tests so real OS keyring is never touched.
        store._using_memory_fallback = True
        store._mem.clear()
        if hasattr(store.settings, "_data"):
            store.settings._data.clear()
        store.set_mode("pro")
        store.set_jwt("jwt-initial")
        store.set_session_token("sess-1")
        if with_byok_key:
            store.set_byok_groq_key("gsk_local_fallback")

        client = InterVAssistantClient(
            api_base_url="http://localhost:3000",
            auth_base_url="https://example.neonauth.test/neondb/auth",
            token_store=store,
            byok_auto_answer_fn=byok_mock,
        )
    return client, store


def test_pro_201_success_skips_byok():
    byok = MagicMock(return_value={"answer": "byok", "model": "fallback"})
    client, _ = _build_client(byok)

    post_resp = _make_response(
        201,
        {
            "answer": "Indexed B-trees.",
            "model": "openai/gpt-oss-20b",
            "used_this_period": 1,
            "remaining": 4,
        },
    )

    with patch("requests.post", return_value=post_resp) as mock_post:
        result = client.auto_answer("Explain indexes", "fast")

    assert result["answer"] == "Indexed B-trees."
    assert result["used_this_period"] == 1
    assert result["remaining"] == 4
    assert mock_post.call_count == 1
    assert mock_post.call_args.kwargs["headers"]["Authorization"] == "Bearer jwt-initial"
    byok.assert_not_called()


def test_401_single_flight_refresh_retries_once():
    byok = MagicMock()
    client, store = _build_client(byok)

    refresh_resp = _make_response(200, {"token": "jwt-refreshed"})
    start_barrier = threading.Barrier(2)
    results: list[dict] = []
    errors: list[Exception] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        if headers["Authorization"] == "Bearer jwt-initial":
            # Synchronize both threads right before returning 401 so they hit refresh together.
            start_barrier.wait(timeout=2)
            return _make_response(401, {"message": "Expired"})
        assert headers["Authorization"] == "Bearer jwt-refreshed"
        return _make_response(
            201, {"answer": f"Fresh answer for {json['prompt']}", "model": "openai/gpt-oss-20b"}
        )

    def fake_get(*args, **kwargs):
        # Hold the lock briefly so the second thread reliably hits the generation check.
        time.sleep(0.05)
        return refresh_resp

    with patch("requests.post", side_effect=fake_post) as mock_post, patch(
        "requests.get", side_effect=fake_get
    ) as mock_get:
        def worker(prompt: str):
            try:
                results.append(client.auto_answer(prompt, "fast"))
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=("Prompt 1",))
        t2 = threading.Thread(target=worker, args=("Prompt 2",))
        t1.start()
        t2.start()
        t1.join(timeout=3)
        t2.join(timeout=3)

    assert not errors, errors
    assert len(results) == 2
    assert store.get_jwt() == "jwt-refreshed"
    # True single-flight: exactly ONE refresh call across both concurrent 401s.
    assert mock_get.call_count == 1
    assert mock_post.call_count == 4
    byok.assert_not_called()


def test_402_emits_quota_error_without_byok_fallback():
    byok = MagicMock()
    client, store = _build_client(byok)

    quota_events: list[QuotaError] = []
    client.signals.quota_exceeded.emit.side_effect = lambda err: quota_events.append(err)

    resp_402 = _make_response(
        402,
        {
            "statusCode": 402,
            "error": "Payment Required",
            "message": "Auto-answer quota exhausted for the current billing period.",
            "plan_tier": "free",
            "auto_answer_quota": 1,
            "used_this_period": 1,
            "remaining": 0,
            "current_period_end": None,
        },
    )

    with patch("requests.post", return_value=resp_402):
        with pytest.raises(QuotaError) as exc_info:
            client.auto_answer("Quota test", "fast")

    err = exc_info.value
    assert err.plan_tier == "free"
    assert err.auto_answer_quota == 1
    assert err.used_this_period == 1
    assert err.remaining == 0
    assert err.current_period_end is None
    assert err.get("plan_tier") == "free"
    assert len(quota_events) == 1
    assert store.get_mode() == "pro"
    byok.assert_not_called()


def test_401_refresh_failure_falls_back_to_byok():
    byok = MagicMock(return_value={"answer": "BYOK answer", "model": "openai/gpt-oss-20b"})
    client, store = _build_client(byok, with_byok_key=True)

    resp_401 = _make_response(401, {"message": "Invalid token"})
    refresh_401 = _make_response(401, {"message": "Session expired"})

    with patch("requests.post", return_value=resp_401), patch(
        "requests.get", return_value=refresh_401
    ):
        result = client.auto_answer("Fallback test", "fast", allow_byok_fallback=True)

    assert result["answer"] == "BYOK answer"
    assert store.get_mode() == "byok"
    assert store.get_jwt() is None
    byok.assert_called_once_with("Fallback test", "fast")
    client.signals.reauth_required.emit.assert_called_once()
    client.signals.fell_back_to_byok.emit.assert_called_once()


def test_401_refresh_failure_without_byok_key_raises_auth_error():
    byok = MagicMock()
    client, store = _build_client(byok, with_byok_key=False)

    resp_401 = _make_response(401, {"message": "Invalid token"})
    refresh_401 = _make_response(401, {"message": "Session expired"})

    with patch("requests.post", return_value=resp_401), patch(
        "requests.get", return_value=refresh_401
    ):
        with pytest.raises(AuthRequiredError):
            client.auto_answer("No fallback key", "fast", allow_byok_fallback=True)

    assert store.get_jwt() is None
    byok.assert_not_called()
    client.signals.reauth_required.emit.assert_called_once()
    client.signals.fell_back_to_byok.emit.assert_not_called()


def test_token_store_jwt_and_mode_round_trip():
    from backend.token_store import DEFAULT_API_BASE_URL

    assert DEFAULT_API_BASE_URL == "http://127.0.0.1:3000"
    store = TokenStore()
    store._using_memory_fallback = True
    store._mem.clear()
    if hasattr(store.settings, "_data"):
        store.settings._data.clear()

    assert store.get_mode() == "byok"
    assert store.get_jwt() is None
    assert store.get_session_token() is None

    store.set_mode("pro")
    assert store.get_mode() == "pro"

    store.set_jwt("jwt-round-trip-12345")
    assert store.get_jwt() == "jwt-round-trip-12345"

    store.set_session_token("sess-round-trip-67890")
    assert store.get_session_token() == "sess-round-trip-67890"

    store.clear_jwt()
    assert store.get_jwt() is None
    assert store.get_session_token() == "sess-round-trip-67890"

    store.clear_session_token()
    assert store.get_session_token() is None


def test_refresh_preserves_session_token_on_500_and_clears_on_401():
    byok = MagicMock()
    client, store = _build_client(byok, with_byok_key=False)

    with patch("requests.get", return_value=_make_response(500, {"message": "Temp error"})):
        assert client.refresh_token(failed_jwt="jwt-initial") is None
    assert store.get_session_token() == "sess-1"

    with patch("requests.get", return_value=_make_response(401, {"message": "Revoked"})):
        assert client.refresh_token(failed_jwt="jwt-initial") is None
    assert store.get_session_token() is None


def test_auto_answer_silently_refreshes_when_jwt_missing():
    byok = MagicMock()
    client, store = _build_client(byok, with_byok_key=False)
    store.clear_jwt()

    with patch("requests.get", return_value=_make_response(200, {"token": "jwt-fresh"})), patch(
        "requests.post",
        return_value=_make_response(201, {"answer": "Refreshed OK"}),
    ) as mock_post:
        result = client.auto_answer("Explain ACID", "fast")

    assert result["answer"] == "Refreshed OK"
    assert store.get_jwt() == "jwt-fresh"
    assert mock_post.call_args.kwargs["headers"]["Authorization"] == "Bearer jwt-fresh"


def test_fetch_entitlements_normalizes_response():
    byok = MagicMock()
    client, _ = _build_client(byok, with_byok_key=False)

    payload = {
        "email": "user@example.com",
        "plan_tier": "free",
        "auto_answer_quota": 20,
        "used_this_period": 7,
        "remaining": 13,
        "current_period_end": "2027-01-27T00:00:00Z",
    }
    with patch("requests.get", return_value=_make_response(200, payload)):
        data = client.fetch_entitlements()

    assert data["email"] == "user@example.com"
    assert data["plan_tier"] == "free"
    assert data["auto_answer_quota"] == 20
    assert data["used_this_period"] == 7
    assert data["remaining"] == 13
    assert data["current_period_end"] == "2027-01-27T00:00:00Z"
