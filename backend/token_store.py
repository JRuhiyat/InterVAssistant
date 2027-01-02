"""Secure token storage (keyring with in-memory fallback) and non-sensitive auth prefs."""

from __future__ import annotations

import sys
import threading
from typing import Any

SERVICE_NAME = "copilot-lite"
JWT_KEY = "neon_auth_jwt"
SESSION_TOKEN_KEY = "neon_auth_session_token"
BYOK_GROQ_KEY = "byok_groq_api_key"

AUTH_MODE_KEY = "auth/mode"
API_BASE_URL_KEY = "auth/api_base_url"
AUTH_BASE_URL_KEY = "auth/auth_base_url"
WEB_APP_URL_KEY = "auth/web_app_url"
LOGIN_URL_KEY = "auth/login_url"
UPGRADE_URL_KEY = "auth/upgrade_url"
ACCOUNT_EMAIL_KEY = "auth/account_email"

DEFAULT_AUTH_MODE = "byok"
# Use IPv4 loopback by default so Windows host -> WSL NestJS requests never stall on ::1.
DEFAULT_API_BASE_URL = "http://127.0.0.1:3000"
DEFAULT_WEB_APP_URL = "http://localhost:5173"
VALID_AUTH_MODES = frozenset({"byok", "pro"})

_fallback_prefs_lock = threading.Lock()
_fallback_prefs: dict[str, Any] = {}


def _get_qsettings() -> Any:
    """Return a QSettings instance when PyQt6 is available, else None."""
    try:
        from PyQt6.QtCore import QSettings
    except ImportError:
        return None
    if not callable(QSettings):
        return None
    return QSettings(SERVICE_NAME, SERVICE_NAME)


def get_auth_mode() -> str:
    """Return the persisted auth mode (``'byok'`` by default or ``'pro'``)."""
    qs = _get_qsettings()
    if qs is not None:
        raw = qs.value(AUTH_MODE_KEY, DEFAULT_AUTH_MODE)
    else:
        with _fallback_prefs_lock:
            raw = _fallback_prefs.get(AUTH_MODE_KEY, DEFAULT_AUTH_MODE)
    mode = str(raw or DEFAULT_AUTH_MODE).strip().lower()
    return mode if mode in VALID_AUTH_MODES else DEFAULT_AUTH_MODE


def set_auth_mode(mode: str) -> str:
    """Persist non-sensitive ``auth/mode`` preference in QSettings."""
    clean = str(mode or DEFAULT_AUTH_MODE).strip().lower()
    if clean not in VALID_AUTH_MODES:
        raise ValueError(f"Unsupported auth mode {mode!r}; expected 'byok' or 'pro'.")
    qs = _get_qsettings()
    if qs is not None:
        qs.setValue(AUTH_MODE_KEY, clean)
        qs.sync()
    else:
        with _fallback_prefs_lock:
            _fallback_prefs[AUTH_MODE_KEY] = clean
    return clean


def get_auth_pref(key: str, default: str = "") -> str:
    """Read a non-sensitive auth preference from QSettings."""
    qs = _get_qsettings()
    if qs is not None:
        raw = qs.value(key, default)
    else:
        with _fallback_prefs_lock:
            raw = _fallback_prefs.get(key, default)
    return str(raw if raw is not None else default).strip()


def set_auth_pref(key: str, value: str) -> None:
    """Persist a non-sensitive auth preference in QSettings."""
    clean = str(value or "").strip()
    qs = _get_qsettings()
    if qs is not None:
        qs.setValue(key, clean)
        qs.sync()
    else:
        with _fallback_prefs_lock:
            _fallback_prefs[key] = clean


class TokenStore:
    """Stores Neon Auth JWT and optional session token in OS keyring.

    Falls back automatically to a thread-safe in-memory store if ``keyring`` is
    missing or no usable OS keychain backend is available.
    """

    def __init__(self, service_name: str = SERVICE_NAME) -> None:
        self._service_name = service_name
        self._lock = threading.Lock()
        self._memory: dict[str, str] = {}
        self._mem = self._memory
        self.settings: Any = _get_qsettings()
        self._keyring: Any = None
        self._using_memory_fallback = False
        self._last_error: str | None = None
        self._init_keyring()

    def _init_keyring(self) -> None:
        try:
            import keyring
            from keyring.backends.fail import Keyring as FailKeyring
        except Exception as exc:
            self._last_error = str(exc)
            self._using_memory_fallback = True
            return

        try:
            backend = keyring.get_keyring()
            if isinstance(backend, FailKeyring):
                self._last_error = "No usable OS keyring backend (FailKeyring)."
                self._using_memory_fallback = True
                return
        except Exception as exc:
            self._last_error = str(exc)
            self._using_memory_fallback = True
            return

        self._keyring = keyring
        self._using_memory_fallback = False

    @property
    def using_memory_fallback(self) -> bool:
        return self._using_memory_fallback

    @property
    def backend_name(self) -> str:
        if self._keyring is None or self._using_memory_fallback:
            return "in-memory fallback"
        try:
            return type(self._keyring.get_keyring()).__name__
        except Exception:
            return "OS keyring"

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def _get(self, key: str) -> str | None:
        if self._keyring is not None and not self._using_memory_fallback:
            try:
                value = self._keyring.get_password(self._service_name, key)
                return str(value).strip() if value else None
            except Exception as exc:
                self._last_error = str(exc)
                print(
                    f"[copilot-lite] Keyring read failed for '{key}'; falling back to memory: {exc}",
                    file=sys.stderr,
                )
                self._using_memory_fallback = True
        with self._lock:
            value = self._memory.get(key)
            return value if value else None

    def _set(self, key: str, value: str | None) -> None:
        clean = str(value or "").strip()
        if not clean:
            self._delete(key)
            return

        if self._keyring is not None and not self._using_memory_fallback:
            try:
                self._keyring.set_password(self._service_name, key, clean)
                self._last_error = None
                return
            except Exception as exc:
                self._last_error = str(exc)
                print(
                    f"[copilot-lite] Keyring write failed for '{key}'; falling back to memory: {exc}",
                    file=sys.stderr,
                )
                self._using_memory_fallback = True

        with self._lock:
            self._memory[key] = clean

    def _delete(self, key: str) -> None:
        if self._keyring is not None and not self._using_memory_fallback:
            try:
                self._keyring.delete_password(self._service_name, key)
            except Exception:
                pass
        with self._lock:
            self._memory.pop(key, None)

    def get_jwt(self) -> str | None:
        return self._get(JWT_KEY)

    def set_jwt(self, token: str | None) -> None:
        self._set(JWT_KEY, token)

    def clear_jwt(self) -> None:
        self._delete(JWT_KEY)

    def get_session_token(self) -> str | None:
        return self._get(SESSION_TOKEN_KEY)

    def set_session_token(self, token: str | None) -> None:
        self._set(SESSION_TOKEN_KEY, token)

    def clear_session_token(self) -> None:
        self._delete(SESSION_TOKEN_KEY)

    def get_byok_groq_key(self) -> str | None:
        return self._get(BYOK_GROQ_KEY)

    def set_byok_groq_key(self, key: str | None) -> None:
        self._set(BYOK_GROQ_KEY, key)

    def clear_byok_groq_key(self) -> None:
        self._delete(BYOK_GROQ_KEY)

    def get_mode(self) -> str:
        """Read non-sensitive ``auth/mode`` from this store's QSettings instance."""
        if self.settings is not None:
            raw = self.settings.value(AUTH_MODE_KEY, DEFAULT_AUTH_MODE)
            mode = str(raw or DEFAULT_AUTH_MODE).strip().lower()
            return mode if mode in VALID_AUTH_MODES else DEFAULT_AUTH_MODE
        return get_auth_mode()

    def set_mode(self, mode: str) -> str:
        """Persist non-sensitive ``auth/mode`` to this store's QSettings instance."""
        clean = str(mode or DEFAULT_AUTH_MODE).strip().lower()
        if clean not in VALID_AUTH_MODES:
            raise ValueError(f"Unsupported auth mode {mode!r}; expected 'byok' or 'pro'.")
        if self.settings is not None:
            self.settings.setValue(AUTH_MODE_KEY, clean)
            if hasattr(self.settings, "sync"):
                self.settings.sync()
            return clean
        return set_auth_mode(clean)

    def clear(self) -> None:
        """Remove all stored auth tokens."""
        self._delete(JWT_KEY)
        self._delete(SESSION_TOKEN_KEY)
        self._delete(BYOK_GROQ_KEY)
