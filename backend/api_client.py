"""API client wrapper for optional Pro / Account mode backed by Neon Auth."""

from __future__ import annotations

import os
import threading
from typing import Any, Callable

import requests
# pyrefly: ignore [missing-import]
from PyQt6.QtCore import QObject, pyqtSignal

from backend.token_store import (
    API_BASE_URL_KEY,
    AUTH_BASE_URL_KEY,
    DEFAULT_API_BASE_URL,
    TokenStore,
    get_auth_pref,
)

__all__ = [
    "APIClientError",
    "AuthRequiredError",
    "InterVAssistantClient",
    "QuotaError",
    "QuotaExceededError",
    "TokenStore",
]


class APIClientError(RuntimeError):
    """Base error raised by InterVAssistantClient."""


class AuthRequiredError(APIClientError):
    """Raised when JWT authentication fails and single-flight refresh cannot recover."""


class QuotaError(APIClientError):
    """Raised when the Pro account hits its quota (HTTP 402)."""

    def __init__(self, quota_info: dict[str, Any]) -> None:
        self.quota_info: dict[str, Any] = dict(quota_info)
        self.plan_tier: str = str(self.quota_info.get("plan_tier") or "unknown")
        self.auto_answer_quota: Any = self.quota_info.get("auto_answer_quota", 0)
        self.used_this_period: Any = self.quota_info.get("used_this_period", 0)
        self.remaining: Any = self.quota_info.get("remaining", 0)
        self.current_period_end: Any = self.quota_info.get("current_period_end")
        self.upgrade_url: str = str(self.quota_info.get("upgrade_url") or "")
        super().__init__(
            f"Monthly quota exceeded on '{self.plan_tier}' plan "
            f"({self.used_this_period}/{self.auto_answer_quota} used)."
        )

    def get(self, key: str, default: Any = None) -> Any:
        return self.quota_info.get(key, default)

    def __getitem__(self, key: str) -> Any:
        return self.quota_info[key]


# Backwards-compatible alias used by ui/overlay.py.
QuotaExceededError = QuotaError


def _extract_error_detail(response: requests.Response) -> str:
    raw = (getattr(response, "text", "") or "").strip()
    if not raw:
        return getattr(response, "reason", None) or "Request failed"
    try:
        payload = response.json()
    except ValueError:
        return raw[:300]
    if isinstance(payload, dict):
        for key in ("message", "error", "detail"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict) and val.get("message"):
                return str(val["message"]).strip()
    return raw[:300]


def _parse_quota_payload(response: requests.Response) -> dict[str, Any]:
    """Extract normalized quota fields from an HTTP 402 response."""
    payload: dict[str, Any] = {}
    try:
        data = response.json()
        if isinstance(data, dict):
            payload = data
    except ValueError:
        payload = {}

    nested: dict[str, Any] = {}
    for container_key in ("quota", "usage", "data"):
        candidate = payload.get(container_key)
        if isinstance(candidate, dict):
            nested = candidate
            break

    def _pick(field: str, default: Any = None) -> Any:
        if field in payload:
            return payload[field]
        if field in nested:
            return nested[field]
        return default

    return {
        "plan_tier": str(_pick("plan_tier", "unknown") or "unknown"),
        "auto_answer_quota": _pick("auto_answer_quota", 0),
        "used_this_period": _pick("used_this_period", 0),
        "remaining": _pick("remaining", 0),
        "current_period_end": _pick("current_period_end", None),
        "upgrade_url": str(_pick("upgrade_url", "") or ""),
    }


def _extract_answer_text(payload: Any, fallback_text: str) -> str:
    if isinstance(payload, dict):
        for key in ("answer", "content", "text", "response"):
            val = payload.get(key)
            if isinstance(val, str):
                return val
        choices = payload.get("choices")
        if isinstance(choices, list) and choices:
            c0 = choices[0]
            if isinstance(c0, dict):
                msg = c0.get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    return msg["content"]
                if isinstance(c0.get("text"), str):
                    return c0["text"]
    return fallback_text


def _close_quietly(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


class InterVAssistantClient(QObject):
    """Client for ``POST /v1/ai/auto-answer`` with single-flight Neon Auth refresh."""

    reauth_required = pyqtSignal(str)
    quota_exceeded = pyqtSignal(object)
    fell_back_to_byok = pyqtSignal(str)

    def __init__(
        self,
        token_store: TokenStore | None = None,
        api_base_url: str | None = None,
        auth_base_url: str | None = None,
        byok_auto_answer_fn: Callable[[str, str | None], dict[str, Any]] | None = None,
        timeout_sec: float = 20.0,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._token_store = token_store or TokenStore()
        self._api_base_url = (
            api_base_url
            or os.environ.get("API_BASE_URL")
            or get_auth_pref(API_BASE_URL_KEY, DEFAULT_API_BASE_URL)
            or DEFAULT_API_BASE_URL
        ).rstrip("/")
        self._auth_base_url = (
            auth_base_url
            or os.environ.get("AUTH_BASE_URL")
            or get_auth_pref(AUTH_BASE_URL_KEY, "")
        ).rstrip("/")
        self._byok_auto_answer_fn = byok_auto_answer_fn
        self._timeout_sec = float(timeout_sec)
        self._refresh_lock = threading.Lock()
        self._refresh_generation = 0
        # Convenience alias so callers/tests can access client.signals.* or client.*
        self.signals = self

    @property
    def api_base_url(self) -> str:
        return self._api_base_url

    @property
    def auth_base_url(self) -> str:
        return self._auth_base_url

    @property
    def token_store(self) -> TokenStore:
        return self._token_store

    def configure(
        self,
        api_base_url: str | None = None,
        auth_base_url: str | None = None,
        timeout_sec: float | None = None,
    ) -> None:
        """Hot-update endpoint URLs and timeout without recreating the client."""
        if api_base_url is not None:
            resolved = (
                api_base_url
                or os.environ.get("API_BASE_URL")
                or get_auth_pref(API_BASE_URL_KEY, DEFAULT_API_BASE_URL)
                or DEFAULT_API_BASE_URL
            ).strip().rstrip("/")
            self._api_base_url = resolved
        if auth_base_url is not None:
            resolved_auth = (
                auth_base_url
                or os.environ.get("AUTH_BASE_URL")
                or get_auth_pref(AUTH_BASE_URL_KEY, "")
            ).strip().rstrip("/")
            self._auth_base_url = resolved_auth
        if timeout_sec is not None:
            self._timeout_sec = max(1.0, float(timeout_sec))

    def refresh_token(
        self,
        failed_jwt: str | None = None,
        observed_generation: int | None = None,
    ) -> str | None:
        """Single-flight refresh against ``GET {AUTH_BASE_URL}/token``.

        Uses a lock and generation counter so concurrent 401 responses share a
        single refresh request; returns the refreshed JWT or ``None`` on failure.
        """
        with self._refresh_lock:
            current_jwt = self._token_store.get_jwt()
            if (
                observed_generation is not None
                and self._refresh_generation != observed_generation
                and current_jwt
            ):
                return current_jwt
            if failed_jwt and current_jwt and current_jwt != failed_jwt:
                return current_jwt

            if not self._auth_base_url:
                return None

            session_token = self._token_store.get_session_token()
            headers: dict[str, str] = {"Accept": "application/json"}
            cookies: dict[str, str] | None = None
            if session_token:
                headers["Authorization"] = f"Bearer {session_token}"
                cookies = {"__Secure-neon-auth.session_token": session_token}

            token_url = f"{self._auth_base_url}/token"
            resp = None
            try:
                resp = requests.get(
                    token_url,
                    headers=headers,
                    cookies=cookies,
                    timeout=self._timeout_sec,
                )
                if resp.status_code != 200:
                    # Only clear the long-lived session_token when the auth server explicitly rejects it.
                    if resp.status_code in (401, 403):
                        self._token_store.clear_session_token()
                    return None

                new_jwt = ""
                resp_headers = getattr(resp, "headers", None) or {}
                if isinstance(resp_headers, dict):
                    header_jwt = resp_headers.get("set-auth-jwt") or resp_headers.get(
                        "Set-Auth-Jwt"
                    )
                    if isinstance(header_jwt, str) and header_jwt.strip():
                        new_jwt = header_jwt.strip()

                if not new_jwt:
                    try:
                        data = resp.json()
                    except ValueError:
                        data = None
                    if isinstance(data, dict):
                        for key in ("token", "jwt", "access_token"):
                            val = data.get(key)
                            if isinstance(val, str) and val.strip():
                                new_jwt = val.strip()
                                break

                if not new_jwt:
                    return None

                self._token_store.set_jwt(new_jwt)
                self._refresh_generation += 1
                return new_jwt
            except requests.exceptions.RequestException:
                return None
            finally:
                if resp is not None:
                    _close_quietly(resp)

    def _post_auto_answer(
        self,
        jwt: str,
        prompt: str,
        model_hint: str | None,
    ) -> requests.Response:
        url = f"{self._api_base_url}/v1/ai/auto-answer"
        headers = {
            "Authorization": f"Bearer {jwt}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        body: dict[str, Any] = {
            "prompt": prompt,
        }
        if model_hint in ("fast", "reasoning"):
            body["model_hint"] = model_hint
        return requests.post(
            url,
            headers=headers,
            json=body,
            timeout=self._timeout_sec,
        )

    def _handle_auth_failure(
        self,
        prompt: str,
        model_hint: str | None,
        reason: str,
        allow_byok_fallback: bool,
    ) -> dict[str, Any]:
        self._token_store.clear_jwt()
        self.reauth_required.emit(reason)

        has_local_key = bool((self._token_store.get_byok_groq_key() or "").strip())
        if allow_byok_fallback and has_local_key and self._byok_auto_answer_fn is not None:
            self._token_store.set_mode("byok")
            self.fell_back_to_byok.emit(reason)
            return self._byok_auto_answer_fn(prompt, model_hint)

        raise AuthRequiredError(reason)

    def fetch_entitlements(self) -> dict[str, Any]:
        """Fetch ``GET /v1/me/entitlements`` with single-flight 401 JWT refresh."""
        jwt = self._token_store.get_jwt()
        if not jwt and self._token_store.get_session_token():
            jwt = self.refresh_token()
        if not jwt:
            raise AuthRequiredError("Not signed in.")

        url = f"{self._api_base_url}/v1/me/entitlements"
        observed_gen = self._refresh_generation

        def _do_get(token: str) -> requests.Response:
            return requests.get(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
                timeout=self._timeout_sec,
            )

        resp = None
        try:
            resp = _do_get(jwt)
        except requests.exceptions.Timeout as exc:
            raise APIClientError(
                f"Entitlements request timed out after {self._timeout_sec:g}s."
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            raise APIClientError(f"Could not connect to {self._api_base_url}.") from exc
        except requests.exceptions.RequestException as exc:
            raise APIClientError(f"Entitlements network error: {exc}") from exc

        if resp.status_code == 401:
            _close_quietly(resp)
            refreshed = self.refresh_token(
                failed_jwt=jwt,
                observed_generation=observed_gen,
            )
            if not refreshed:
                self._token_store.clear_jwt()
                self.reauth_required.emit("Session expired. Please sign in again.")
                raise AuthRequiredError("Session expired. Please sign in again.")
            try:
                resp = _do_get(refreshed)
            except requests.exceptions.RequestException as exc:
                raise APIClientError(f"Entitlements retry failed: {exc}") from exc
            if resp.status_code == 401:
                _close_quietly(resp)
                self._token_store.clear_jwt()
                self.reauth_required.emit("Authentication rejected. Please sign in again.")
                raise AuthRequiredError("Authentication rejected. Please sign in again.")

        try:
            if resp.status_code >= 400:
                detail = _extract_error_detail(resp)
                raise APIClientError(f"HTTP {resp.status_code}: {detail}")

            try:
                payload = resp.json()
            except ValueError as exc:
                raise APIClientError("Invalid JSON from /v1/me/entitlements.") from exc

            if not isinstance(payload, dict):
                raise APIClientError("Unexpected /v1/me/entitlements payload.")

            # Normalize nested or flat payload cleanly.
            nested: dict[str, Any] = {}
            for container_key in ("quota", "usage", "entitlements", "data"):
                candidate = payload.get(container_key)
                if isinstance(candidate, dict):
                    nested = candidate
                    break

            def _pick(field: str, default: Any = None) -> Any:
                if field in payload:
                    return payload[field]
                if field in nested:
                    return nested[field]
                return default

            user_obj = payload.get("user") if isinstance(payload.get("user"), dict) else {}
            email = str(_pick("email", "") or user_obj.get("email") or "").strip()

            return {
                "plan_tier": str(_pick("plan_tier", "free") or "free").strip().lower(),
                "auto_answer_quota": _pick("auto_answer_quota", 0),
                "used_this_period": _pick("used_this_period", 0),
                "remaining": _pick("remaining", 0),
                "current_period_end": _pick("current_period_end", None),
                "email": email,
                "upgrade_url": str(_pick("upgrade_url", "") or "").strip(),
            }
        finally:
            _close_quietly(resp)

    def auto_answer(
        self,
        prompt: str,
        model_hint: str | None = None,
        allow_byok_fallback: bool = False,
    ) -> dict[str, Any]:
        """Request an auto-answer in Pro mode with single-flight 401 refresh and 402 handling."""
        jwt = self._token_store.get_jwt()
        if not jwt and self._token_store.get_session_token():
            jwt = self.refresh_token()
        if not jwt:
            return self._handle_auth_failure(
                prompt,
                model_hint,
                "No Pro account token found. Please sign in again.",
                allow_byok_fallback,
            )

        observed_gen = self._refresh_generation
        resp = None
        try:
            resp = self._post_auto_answer(jwt, prompt, model_hint)
        except requests.exceptions.Timeout as exc:
            raise APIClientError(
                f"Pro API request timed out after {self._timeout_sec:g}s."
            ) from exc
        except requests.exceptions.ConnectionError as exc:
            raise APIClientError(f"Could not connect to {self._api_base_url}.") from exc
        except requests.exceptions.RequestException as exc:
            raise APIClientError(f"Pro API network error: {exc}") from exc

        # Handle 401 with single-flight refresh and exactly one retry.
        if resp.status_code == 401:
            _close_quietly(resp)
            refreshed = self.refresh_token(
                failed_jwt=jwt,
                observed_generation=observed_gen,
            )
            if not refreshed:
                return self._handle_auth_failure(
                    prompt,
                    model_hint,
                    "Session expired and token refresh failed. Please sign in again.",
                    allow_byok_fallback,
                )

            try:
                resp = self._post_auto_answer(refreshed, prompt, model_hint)
            except requests.exceptions.RequestException as exc:
                raise APIClientError(f"Pro API retry failed: {exc}") from exc

            if resp.status_code == 401:
                _close_quietly(resp)
                return self._handle_auth_failure(
                    prompt,
                    model_hint,
                    "Authentication rejected after token refresh. Please sign in again.",
                    allow_byok_fallback,
                )

        try:
            # Handle 402 explicitly — NEVER fall back to BYOK silently.
            if resp.status_code == 402:
                quota_info = _parse_quota_payload(resp)
                quota_err = QuotaError(quota_info)
                self.quota_exceeded.emit(quota_err)
                raise quota_err

            if resp.status_code >= 400:
                detail = _extract_error_detail(resp)
                raise APIClientError(f"HTTP {resp.status_code}: {detail}")

            try:
                payload = resp.json()
            except ValueError:
                payload = None

            answer_text = _extract_answer_text(
                payload, (getattr(resp, "text", "") or "").strip()
            )
            result: dict[str, Any] = {"answer": answer_text, "raw": payload}
            if isinstance(payload, dict):
                for key in ("model", "used_this_period", "remaining", "plan_tier"):
                    if key in payload:
                        result[key] = payload[key]
            return result
        finally:
            _close_quietly(resp)
