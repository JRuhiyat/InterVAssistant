"""OpenAI-compatible SSE streaming client for copilot-lite."""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Generator
from urllib.parse import urlsplit, urlunsplit

import requests

PLACEHOLDER_KEYS = {
    "YOUR_GEMINI_API_KEY",
    "YOUR_GROQ_API_KEY",
    "YOUR_CUSTOM_API_KEY",
    "YOUR_API_KEY",
}


class LLMClientError(RuntimeError):
    """Raised when a streaming LLM request fails, times out, or is misconfigured."""


def _extract_error_message(response: requests.Response) -> str:
    """Extract a concise error message from a non-2xx HTTP response."""
    raw = (response.text or "").strip()
    if raw:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return raw[:300]
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err)
            if err:
                return str(err)
            if "message" in payload:
                return str(payload["message"])
        return raw[:300]
    return response.reason or "Unknown HTTP error"


def _extract_delta_text(payload: dict[str, Any]) -> str:
    """Extract streamed text content from an OpenAI-compatible SSE JSON chunk."""
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    choice = choices[0]
    if not isinstance(choice, dict):
        return ""
    delta = choice.get("delta")
    if not isinstance(delta, dict):
        return ""
    content = delta.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def stream_chat(
    provider_cfg: dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    timeout_sec: float = 12,
) -> Generator[str, None, None]:
    """Yield streamed text tokens from an OpenAI-compatible chat completions endpoint.

    This generator is intentionally stateless: it stores no conversation history,
    so failed or timed-out requests never pollute prior turns.

    Args:
        provider_cfg: Dictionary with ``url`` (or ``endpoint``), ``model``, and
            optional ``api_key``, ``temperature``, ``max_tokens``, and ``headers``.
        system_prompt: System instruction text.
        user_prompt: User message text.
        timeout_sec: Connect and per-read timeout in seconds.

    Yields:
        Incremental text chunks as they arrive over SSE.

    Raises:
        LLMClientError: On invalid configuration, timeouts, connection failures,
            HTTP errors, or malformed SSE error payloads.
    """
    if not isinstance(provider_cfg, dict):
        raise LLMClientError("Invalid provider configuration: expected a JSON object.")

    url = str(provider_cfg.get("url") or provider_cfg.get("endpoint") or "").strip()
    model = str(provider_cfg.get("model") or "").strip()
    api_key = str(provider_cfg.get("api_key") or "").strip()

    if not url:
        raise LLMClientError("Provider configuration is missing 'url'.")
    if not model:
        raise LLMClientError("Provider configuration is missing 'model'.")
    if api_key in PLACEHOLDER_KEYS:
        raise LLMClientError(
            "Placeholder API key detected. Update 'api_key' in config.json before using this provider."
        )

    try:
        timeout = float(timeout_sec)
    except (TypeError, ValueError) as exc:
        raise LLMClientError(f"Invalid timeout_sec value: {timeout_sec!r}") from exc
    if timeout <= 0:
        raise LLMClientError("timeout_sec must be greater than 0.")

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    extra_headers = provider_cfg.get("headers")
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            headers[str(key)] = str(value)

    messages: list[dict[str, str]] = []
    if system_prompt and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})
    messages.append({"role": "user", "content": user_prompt})

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": True,
    }
    if "temperature" in provider_cfg:
        body["temperature"] = provider_cfg["temperature"]
    if "max_tokens" in provider_cfg:
        body["max_tokens"] = provider_cfg["max_tokens"]

    try:
        with requests.post(
            url,
            headers=headers,
            json=body,
            stream=True,
            timeout=timeout,
        ) as response:
            if response.status_code >= 400:
                detail = _extract_error_message(response)
                raise LLMClientError(f"HTTP {response.status_code}: {detail}")

            if not response.encoding or response.encoding.lower() == "iso-8859-1":
                response.encoding = "utf-8"

            for raw_line in response.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue

                data = line[5:].strip()
                if not data:
                    continue
                if data == "[DONE]":
                    return

                try:
                    payload = json.loads(data)
                except json.JSONDecodeError as exc:
                    raise LLMClientError(f"Malformed SSE JSON chunk: {data[:200]}") from exc

                if not isinstance(payload, dict):
                    continue

                if "error" in payload and payload["error"]:
                    err = payload["error"]
                    msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise LLMClientError(f"Provider error: {msg}")

                chunk = _extract_delta_text(payload)
                if chunk:
                    yield chunk
    except LLMClientError:
        raise
    except requests.exceptions.Timeout as exc:
        raise LLMClientError(f"Request timed out after {timeout:g}s.") from exc
    except requests.exceptions.ConnectionError as exc:
        raise LLMClientError(f"Could not connect to {url}.") from exc
    except requests.exceptions.RequestException as exc:
        raise LLMClientError(f"Network error: {exc}") from exc


def derive_models_url(endpoint_url: str) -> str:
    """Derive an OpenAI-compatible ``/models`` URL from a chat completions endpoint."""
    raw = str(endpoint_url or "").strip()
    if not raw or not (raw.startswith("http://") or raw.startswith("https://")):
        raise LLMClientError("Provider URL must start with http:// or https://.")

    parts = urlsplit(raw)
    path = parts.path.rstrip("/")
    if path.endswith("/chat/completions"):
        models_path = path[: -len("/chat/completions")] + "/models"
    elif path.endswith("/completions"):
        models_path = path[: -len("/completions")] + "/models"
    elif path.endswith("/models"):
        models_path = path
    elif path.endswith("/v1") or path.endswith("/openai"):
        models_path = path + "/models"
    else:
        models_path = path + "/models"

    return urlunsplit((parts.scheme, parts.netloc, models_path, "", ""))


def fetch_models(provider_cfg: dict[str, Any], timeout_sec: float = 8) -> list[str]:
    """Fetch sorted, deduplicated model IDs from an OpenAI-compatible ``/models`` endpoint.

    Args:
        provider_cfg: Dictionary with ``url`` (or ``endpoint``) and optional
            ``api_key`` and ``headers``.
        timeout_sec: Request timeout in seconds.

    Returns:
        Sorted list of unique model ID strings.

    Raises:
        LLMClientError: On invalid configuration, auth failure, timeout, or bad response.
    """
    if not isinstance(provider_cfg, dict):
        raise LLMClientError("Invalid provider configuration: expected a JSON object.")

    url = str(provider_cfg.get("url") or provider_cfg.get("endpoint") or "").strip()
    api_key = str(provider_cfg.get("api_key") or "").strip()
    models_url = derive_models_url(url)

    if api_key in PLACEHOLDER_KEYS:
        raise LLMClientError("Enter a real API key before loading models.")

    try:
        timeout = float(timeout_sec)
    except (TypeError, ValueError) as exc:
        raise LLMClientError(f"Invalid timeout value: {timeout_sec!r}") from exc
    if timeout <= 0:
        raise LLMClientError("timeout_sec must be greater than 0.")

    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    extra_headers = provider_cfg.get("headers")
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            headers[str(key)] = str(value)

    try:
        with requests.get(models_url, headers=headers, timeout=timeout) as response:
            if response.status_code in (401, 403):
                detail = _extract_error_message(response)
                raise LLMClientError(
                    f"Authentication failed (HTTP {response.status_code}): {detail}"
                )
            if response.status_code >= 400:
                detail = _extract_error_message(response)
                raise LLMClientError(f"HTTP {response.status_code}: {detail}")

            try:
                payload = response.json()
            except ValueError as exc:
                raise LLMClientError("Endpoint returned invalid JSON for /models.") from exc
    except LLMClientError:
        raise
    except requests.exceptions.Timeout as exc:
        raise LLMClientError(f"Timed out after {timeout:g}s loading models.") from exc
    except requests.exceptions.ConnectionError as exc:
        raise LLMClientError(f"Could not connect to {models_url}.") from exc
    except requests.exceptions.RequestException as exc:
        raise LLMClientError(f"Network error: {exc}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise LLMClientError("Unexpected /models response format (missing 'data' list).")

    model_ids: set[str] = set()
    for item in payload["data"]:
        if isinstance(item, dict):
            mid = str(item.get("id") or "").strip()
            if mid:
                model_ids.add(mid)

    if not model_ids:
        raise LLMClientError("No models returned by this endpoint.")

    return sorted(model_ids)


_KNOWN_TEXT_ONLY_MODELS: frozenset[str] = frozenset(
    {
        "openai/gpt-oss-20b",
        "gpt-oss-20b",
    }
)
_TEXT_ONLY_SUBSTRINGS: tuple[str, ...] = (
    "gpt-oss",
    "whisper",
    "embedding",
)
_VISION_ERROR_HINTS: tuple[str, ...] = (
    "vision",
    "image",
    "multimodal",
    "image_url",
    "not support",
    "unsupported",
    "invalid content",
    "content must be a string",
)


def _is_known_text_only_model(model_name: str) -> bool:
    low = model_name.strip().lower()
    if not low:
        return True
    if low in _KNOWN_TEXT_ONLY_MODELS:
        return True
    return any(sub in low for sub in _TEXT_ONLY_SUBSTRINGS)


def _vision_disabled_message(effective_model: str, base_url: str = "") -> str:
    label = effective_model or "(none configured)"
    msg = (
        f"[Vision Disabled] '{label}' is text-only and does not support screen captures. "
        "Open Settings -> LLM Providers and set a vision-capable Vision Model "
        "(e.g., a Llama 4 vision model or Gemini multimodal profile), then try Snap again."
    )
    if base_url:
        msg += f" (Endpoint: {base_url})"
    return msg


def stream_vision_answer(
    provider_cfg: dict[str, Any],
    system_prompt: str,
    jpeg_bytes: bytes,
    user_prompt: str,
    timeout_sec: float = 20,
) -> Generator[str, None, None]:
    """Yield streamed text chunks from an OpenAI-compatible vision chat request.

    Performs a pre-flight check against blank or known text-only models before
    sending any HTTP request with ``image_url`` content arrays.
    """
    if not isinstance(provider_cfg, dict):
        raise LLMClientError("Invalid provider configuration: expected a JSON object.")

    vision_model = (provider_cfg.get("vision_model") or "").strip()
    fallback_model = (provider_cfg.get("model") or "").strip()
    effective_model = vision_model or fallback_model

    url = str(
        provider_cfg.get("base_url")
        or provider_cfg.get("url")
        or provider_cfg.get("endpoint")
        or ""
    ).strip()

    # Pre-flight guard: never send image_url arrays to blank or known text-only models.
    if (not vision_model and not fallback_model) or _is_known_text_only_model(effective_model):
        yield _vision_disabled_message(effective_model)
        return

    if not jpeg_bytes:
        raise LLMClientError("Screen capture returned empty image data.")

    api_key = str(provider_cfg.get("api_key") or "").strip()
    if not url:
        raise LLMClientError("Provider configuration is missing 'url'.")
    if api_key in PLACEHOLDER_KEYS:
        raise LLMClientError(
            "Placeholder API key detected. Update your API key in Settings before using Vision."
        )

    try:
        timeout = float(timeout_sec)
    except (TypeError, ValueError) as exc:
        raise LLMClientError(f"Invalid timeout_sec value: {timeout_sec!r}") from exc
    if timeout <= 0:
        raise LLMClientError("timeout_sec must be greater than 0.")

    b64 = base64.b64encode(jpeg_bytes).decode("ascii")
    data_url = f"data:image/jpeg;base64,{b64}"

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    extra_headers = provider_cfg.get("headers")
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            headers[str(key)] = str(value)

    messages: list[dict[str, Any]] = []
    if system_prompt and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt.strip()})
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "text", "text": user_prompt},
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        }
    )

    body: dict[str, Any] = {
        "model": effective_model,
        "messages": messages,
        "stream": True,
    }
    if "temperature" in provider_cfg:
        body["temperature"] = provider_cfg["temperature"]
    if "max_tokens" in provider_cfg:
        body["max_tokens"] = provider_cfg["max_tokens"]

    try:
        with requests.post(
            url,
            headers=headers,
            json=body,
            stream=True,
            timeout=timeout,
        ) as response:
            if response.status_code >= 400:
                detail = _extract_error_message(response)
                low_detail = detail.lower()
                if response.status_code == 400 and "content must be a string" in low_detail:
                    raise LLMClientError(_vision_disabled_message(effective_model, base_url=url))
                if response.status_code in (400, 404, 422) and any(
                    hint in low_detail for hint in _VISION_ERROR_HINTS
                ):
                    raise LLMClientError(
                        f"{_vision_disabled_message(effective_model, base_url=url)} ({detail})"
                    )
                raise LLMClientError(f"HTTP {response.status_code}: {detail}")

            if not response.encoding or response.encoding.lower() == "iso-8859-1":
                response.encoding = "utf-8"

            for raw_line in response.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if line.startswith(":") or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data:
                    continue
                if data == "[DONE]":
                    return
                try:
                    payload = json.loads(data)
                except json.JSONDecodeError as exc:
                    raise LLMClientError(f"Malformed SSE JSON chunk: {data[:200]}") from exc
                if not isinstance(payload, dict):
                    continue
                if "error" in payload and payload["error"]:
                    err = payload["error"]
                    msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                    raise LLMClientError(f"Provider error: {msg}")
                chunk = _extract_delta_text(payload)
                if chunk:
                    yield chunk
    except LLMClientError:
        raise
    except requests.exceptions.Timeout as exc:
        raise LLMClientError(f"Vision request timed out after {timeout:g}s.") from exc
    except requests.exceptions.ConnectionError as exc:
        raise LLMClientError(f"Could not connect to {url}.") from exc
    except requests.exceptions.RequestException as exc:
        raise LLMClientError(f"Network error: {exc}") from exc


def test_provider_connection(
    provider_cfg: dict[str, Any],
    timeout_sec: float = 8,
) -> tuple[bool, str]:
    """Test an OpenAI-compatible provider endpoint using unsaved dialog fields.

    First tries ``GET /models``; if unsupported (HTTP 404/405/501), falls back
    to a minimal non-streaming completion request (``max_tokens: 1``).
    """
    if not isinstance(provider_cfg, dict):
        return False, "Invalid provider configuration."

    url = str(
        provider_cfg.get("base_url")
        or provider_cfg.get("url")
        or provider_cfg.get("endpoint")
        or ""
    ).strip()
    api_key = str(provider_cfg.get("api_key") or "").strip()
    model = str(provider_cfg.get("model") or "").strip()

    if not url or not (url.startswith("http://") or url.startswith("https://")):
        return False, "Base URL must start with http:// or https://."
    if api_key in PLACEHOLDER_KEYS:
        return False, "Enter a real API key before testing."

    try:
        timeout = float(timeout_sec)
    except (TypeError, ValueError):
        timeout = 8.0
    if timeout <= 0:
        timeout = 8.0

    headers: dict[str, str] = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    extra_headers = provider_cfg.get("headers")
    if isinstance(extra_headers, dict):
        for key, value in extra_headers.items():
            headers[str(key)] = str(value)

    try:
        models_url = derive_models_url(url)
    except LLMClientError as exc:
        return False, str(exc)

    started = time.monotonic()
    try:
        with requests.get(models_url, headers=headers, timeout=timeout) as resp:
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            if resp.status_code == 200:
                count_msg = ""
                try:
                    payload = resp.json()
                    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
                        count = len(payload["data"])
                        noun = "model" if count == 1 else "models"
                        count_msg = f" — {count} {noun} available"
                except ValueError:
                    pass
                return True, f"Connected ({elapsed_ms} ms){count_msg}"
            if resp.status_code in (401, 403):
                detail = _extract_error_message(resp)
                return False, f"Invalid API key (HTTP {resp.status_code}): {detail}"
            if resp.status_code not in (404, 405, 501):
                detail = _extract_error_message(resp)
                return False, f"HTTP {resp.status_code}: {detail}"
    except requests.exceptions.Timeout:
        return False, f"Timed out after {timeout:g}s."
    except requests.exceptions.ConnectionError:
        return False, f"Could not connect to {models_url} (DNS or host unreachable)."
    except requests.exceptions.RequestException as exc:
        return False, f"Network error: {exc}"

    # Fallback: minimal non-streaming POST completion when /models is unsupported.
    if not model:
        return False, "/models returned 404 — enter a Model name to test completion."

    post_headers = dict(headers)
    post_headers["Content-Type"] = "application/json"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    started = time.monotonic()
    try:
        with requests.post(url, headers=post_headers, json=body, timeout=timeout) as resp:
            elapsed_ms = int(round((time.monotonic() - started) * 1000))
            if 200 <= resp.status_code < 300:
                return True, f"Connected ({elapsed_ms} ms) — completion check OK"
            if resp.status_code in (401, 403):
                detail = _extract_error_message(resp)
                return False, f"Invalid API key (HTTP {resp.status_code}): {detail}"
            if resp.status_code == 404:
                return False, "Endpoint not found (HTTP 404) — check Base URL."
            detail = _extract_error_message(resp)
            return False, f"HTTP {resp.status_code}: {detail}"
    except requests.exceptions.Timeout:
        return False, f"Timed out after {timeout:g}s."
    except requests.exceptions.ConnectionError:
        return False, f"Could not connect to {url} (DNS or host unreachable)."
    except requests.exceptions.RequestException as exc:
        return False, f"Network error: {exc}"
