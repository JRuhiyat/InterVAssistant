"""Persistent, secret-separated configuration manager for copilot-lite.

Stores non-secret settings in ``settings.json`` and API keys in ``.env`` inside
``%APPDATA%\\copilot-lite\\`` on Windows (or ``~/.copilot-lite/`` on non-Windows).
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from dotenv import dotenv_values, set_key

APP_DIR_NAME = "copilot-lite"
SETTINGS_FILENAME = "settings.json"
ENV_FILENAME = ".env"
MODELS_CACHE_FILENAME = "models_cache.json"
PROFILES_FILENAME = "profiles.json"

DEFAULT_PROFILE_NAME = "Backend Q&A"
DEFAULT_BACKEND_PROMPT = (
    "You are a concise senior backend engineering assistant.\n\n"
    "Rules:\n"
    "- Answer in 3-4 crisp, natural, conversational points.\n"
    "- Do not use Markdown asterisks or bold formatting.\n"
    "- Leave a blank line between each point so it is easy to scan while speaking.\n"
    "- Lead each point with the direct takeaway, followed by concrete technical specifics.\n"
    "- Never invent metrics, percentages, latency numbers, or personal experience.\n"
    "- Focus on Python (Flask), NestJS, PostgreSQL, REST/API design, and microservices.\n"
    "- No greetings, filler, or closing sentences."
)

PROVIDER_SECRET_ENV_MAP: dict[str, str] = {
    "gemini": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
    "custom": "CUSTOM_API_KEY",
}
STT_SECRET_ENV_KEY = "DEEPGRAM_API_KEY"
ALL_SECRET_ENV_KEYS: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "GROQ_API_KEY",
    "DEEPGRAM_API_KEY",
    "CUSTOM_API_KEY",
)

PLACEHOLDER_SECRETS: set[str] = {
    "YOUR_GEMINI_API_KEY",
    "YOUR_GROQ_API_KEY",
    "YOUR_DEEPGRAM_API_KEY",
    "YOUR_CUSTOM_API_KEY",
    "YOUR_API_KEY",
}

DEFAULT_PROVIDERS: dict[str, dict[str, str]] = {
    "ollama": {
        "url": "http://localhost:11434/v1/chat/completions",
        "model": "qwen2.5-coder:7b",
    },
    "gemini": {
        "url": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "model": "gemini-2.5-flash",
    },
    "groq": {
        "url": "https://api.groq.com/openai/v1/chat/completions",
        "model": "qwen/qwen3.8-27b",
    },
    "custom": {
        "url": "http://localhost:8000/v1/chat/completions",
        "model": "default",
    },
}

DEFAULT_STT: dict[str, Any] = {
    "active_stt": "deepgram",
    "endpoint": "wss://api.deepgram.com/v1/listen",
    "model": "nova-3",
    "language": "en",
    "max_transcript_lines": 5,
}

_PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    "ollama": "Ollama Local",
    "gemini": "Gemini",
    "groq": "Groq",
    "custom": "Custom",
}


def _sanitize_env_suffix(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", str(name or "").strip()).strip("_").upper()
    return cleaned or "DEFAULT"


def make_llm_env_key(profile_name: str) -> str:
    """Derive a safe `.env` variable name for a named LLM provider profile."""
    return f"LLM_KEY_{_sanitize_env_suffix(profile_name)}"


def make_stt_env_key(profile_name: str) -> str:
    """Derive a safe `.env` variable name for a named STT profile."""
    return f"STT_KEY_{_sanitize_env_suffix(profile_name)}"

DEFAULT_HOTKEYS: dict[str, str] = {
    "answer_last": "<ctrl>+<shift>+<space>",
    "toggle_listen": "<ctrl>+<shift>+l",
    "toggle_overlay": "<ctrl>+<shift>+h",
    "toggle_click_through": "<ctrl>+<shift>+g",
    "capture_screen": "<ctrl>+<shift>+s",
    "capture_region": "<ctrl>+<shift>+r",
    "new_session": "<ctrl>+<shift>+n",
    "scroll_up": "<ctrl>+<shift>+<up>",
    "scroll_down": "<ctrl>+<shift>+<down>",
    "font_size_up": "<ctrl>+<shift>+=",
    "font_size_down": "<ctrl>+<shift>+-",
    "move_up": "<ctrl>+<alt>+<up>",
    "move_down": "<ctrl>+<alt>+<down>",
    "move_left": "<ctrl>+<alt>+<left>",
    "move_right": "<ctrl>+<alt>+<right>",
    "resize_wider": "<ctrl>+<alt>+<shift>+<right>",
    "resize_narrower": "<ctrl>+<alt>+<shift>+<left>",
    "resize_taller": "<ctrl>+<alt>+<shift>+<down>",
    "resize_shorter": "<ctrl>+<alt>+<shift>+<up>",
}

DEFAULT_OPACITY = 0.85
MIN_OPACITY = 0.0
MAX_OPACITY = 1.0

DEFAULT_FONT_SIZE = 13
MIN_FONT_SIZE = 10
MAX_FONT_SIZE = 24


def resource_path(relative_path: str) -> Path:
    """Resolve a bundled static asset path for both source and PyInstaller builds."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
    return base / relative_path


def get_config_dir() -> Path:
    """Return the persistent per-user configuration directory for the current OS."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / APP_DIR_NAME
        return Path.home() / "AppData" / "Roaming" / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    xdg_config = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config:
        return Path(xdg_config) / APP_DIR_NAME
    return Path.home() / ".config" / APP_DIR_NAME


def get_settings_path() -> Path:
    return get_config_dir() / SETTINGS_FILENAME


def get_env_path() -> Path:
    return get_config_dir() / ENV_FILENAME


def get_models_cache_path() -> Path:
    return get_config_dir() / MODELS_CACHE_FILENAME


def get_profiles_path() -> Path:
    return get_config_dir() / PROFILES_FILENAME


def list_available_profiles(base_dir: Path | None = None) -> list[str]:
    """List saved profile names from ``profiles.json``."""
    repo_profiles_dir = (base_dir / "profiles") if base_dir is not None else None
    return list(load_profiles(repo_profiles_dir=repo_profiles_dir).keys())


def load_profiles(repo_profiles_dir: Path | None = None) -> dict[str, str]:
    """Load prompt profiles from ``profiles.json`` outside the repo.

    If ``profiles.json`` does not exist yet, seeds it once from
    ``profiles/backend.md`` as ``"Backend Q&A"`` (or clean built-in defaults).
    Never overwrites existing user profiles.
    """
    profiles_path = get_profiles_path()
    if profiles_path.is_file():
        try:
            raw = _read_json_dict(profiles_path)
            cleaned = {
                str(name).strip(): str(prompt).strip()
                for name, prompt in raw.items()
                if str(name).strip()
            }
            if cleaned:
                return cleaned
        except (OSError, ValueError, json.JSONDecodeError):
            pass
        return {DEFAULT_PROFILE_NAME: DEFAULT_BACKEND_PROMPT}

    # First-time seeding only.
    if repo_profiles_dir is None:
        repo_profiles_dir = resource_path("profiles")

    seed_prompt = DEFAULT_BACKEND_PROMPT
    backend_md = repo_profiles_dir / "backend.md"
    if backend_md.is_file():
        try:
            text = backend_md.read_text(encoding="utf-8").strip()
            if text:
                seed_prompt = text
        except OSError:
            pass

    profiles = {DEFAULT_PROFILE_NAME: seed_prompt}
    _atomic_write_json(profiles_path, profiles)
    return profiles


def save_profiles(profiles_dict: dict[str, str]) -> dict[str, str]:
    """Atomically save prompt profiles to ``profiles.json``."""
    if not isinstance(profiles_dict, dict):
        raise ValueError("profiles_dict must be a dictionary.")

    cleaned: dict[str, str] = {}
    for name, prompt in profiles_dict.items():
        clean_name = str(name).strip()
        if not clean_name:
            continue
        cleaned[clean_name] = str(prompt or "").strip()

    if not cleaned:
        raise ValueError("At least one profile is required.")

    _atomic_write_json(get_profiles_path(), cleaned)
    return cleaned


def _clean_secret(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if text in PLACEHOLDER_SECRETS:
        return ""
    return text


def _normalize_settings(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize settings dict, stripping any secrets and ensuring built-in defaults exist."""
    raw_providers = raw.get("providers")
    providers: dict[str, dict[str, str]] = {}

    if isinstance(raw_providers, dict):
        for name, cfg in raw_providers.items():
            if not isinstance(cfg, dict):
                continue
            key = str(name).strip()
            if not key:
                continue
            url = str(cfg.get("url") or cfg.get("endpoint") or "").strip()
            model = str(cfg.get("model") or "").strip()
            providers[key] = {"url": url, "model": model}

    # Ensure built-in providers (including groq) exist without overwriting user edits.
    for name, default_cfg in DEFAULT_PROVIDERS.items():
        if name not in providers:
            providers[name] = dict(default_cfg)
        else:
            if not providers[name].get("url"):
                providers[name]["url"] = default_cfg["url"]
            if not providers[name].get("model"):
                providers[name]["model"] = default_cfg["model"]

    active_provider = str(raw.get("active_provider") or "ollama").strip()
    if active_provider not in providers:
        active_provider = next(iter(providers.keys()))

    active_profile = str(raw.get("active_profile") or DEFAULT_PROFILE_NAME).strip()
    if not active_profile or active_profile in ("backend", "backend.md"):
        active_profile = DEFAULT_PROFILE_NAME

    try:
        timeout_sec = float(raw.get("timeout_sec", 12))
    except (TypeError, ValueError):
        timeout_sec = 12.0
    if timeout_sec <= 0:
        timeout_sec = 12.0
    # Store integer JSON value when whole (e.g. 12 instead of 12.0).
    timeout_val: int | float = int(timeout_sec) if timeout_sec.is_integer() else timeout_sec

    stealth_mode = bool(raw.get("stealth_mode", True))
    click_through = bool(raw.get("click_through", False))

    try:
        opacity = float(raw.get("opacity", DEFAULT_OPACITY))
    except (TypeError, ValueError):
        opacity = DEFAULT_OPACITY
    opacity = round(max(MIN_OPACITY, min(MAX_OPACITY, opacity)), 2)

    try:
        font_size = int(raw.get("font_size", DEFAULT_FONT_SIZE))
    except (TypeError, ValueError):
        font_size = DEFAULT_FONT_SIZE
    font_size = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, font_size))

    raw_stt = raw.get("stt")
    stt_dict = raw_stt if isinstance(raw_stt, dict) else {}
    deepgram_nested = stt_dict.get("deepgram") if isinstance(stt_dict.get("deepgram"), dict) else {}

    active_stt = str(stt_dict.get("active_stt") or DEFAULT_STT["active_stt"]).strip() or "deepgram"
    stt_model = str(
        stt_dict.get("model") or deepgram_nested.get("model") or DEFAULT_STT["model"]
    ).strip() or DEFAULT_STT["model"]
    stt_language = str(
        stt_dict.get("language")
        if "language" in stt_dict
        else deepgram_nested.get("language", DEFAULT_STT["language"])
    ).strip()

    try:
        max_lines = int(stt_dict.get("max_transcript_lines", DEFAULT_STT["max_transcript_lines"]))
    except (TypeError, ValueError):
        max_lines = DEFAULT_STT["max_transcript_lines"]
    max_lines = max(1, max_lines)

    # Named LLM provider profiles (seeded once from legacy `providers` if absent).
    raw_prov_profiles = raw.get("provider_profiles")
    provider_profiles: dict[str, dict[str, str]] = {}
    if isinstance(raw_prov_profiles, dict):
        for pname, pcfg in raw_prov_profiles.items():
            clean_name = str(pname).strip()
            if not clean_name or not isinstance(pcfg, dict):
                continue
            base_url = str(
                pcfg.get("base_url") or pcfg.get("url") or pcfg.get("endpoint") or ""
            ).strip()
            model = str(pcfg.get("model") or "").strip()
            vision_model = str(pcfg.get("vision_model") or "").strip()
            api_key_env = str(pcfg.get("api_key_env") or "").strip()
            provider_profiles[clean_name] = {
                "base_url": base_url,
                "model": model,
                "vision_model": vision_model,
                "api_key_env": api_key_env,
            }

    legacy_to_profile: dict[str, str] = {}
    if not provider_profiles:
        for legacy_key, pcfg in providers.items():
            display_name = _PROVIDER_DISPLAY_NAMES.get(legacy_key, legacy_key.title())
            env_key = PROVIDER_SECRET_ENV_MAP.get(legacy_key, "")
            provider_profiles[display_name] = {
                "base_url": str(pcfg.get("url") or ""),
                "model": str(pcfg.get("model") or ""),
                "vision_model": "",
                "api_key_env": env_key,
            }
            legacy_to_profile[legacy_key] = display_name

    active_provider_profile = str(raw.get("active_provider_profile") or "").strip()
    if active_provider_profile not in provider_profiles:
        mapped = legacy_to_profile.get(active_provider)
        if mapped and mapped in provider_profiles:
            active_provider_profile = mapped
        else:
            active_provider_profile = next(iter(provider_profiles.keys()))

    # Named STT profiles (seeded once from legacy `stt` if absent).
    raw_stt_profiles = raw.get("stt_profiles")
    stt_profiles: dict[str, dict[str, str]] = {}
    if isinstance(raw_stt_profiles, dict):
        for sname, scfg in raw_stt_profiles.items():
            clean_name = str(sname).strip()
            if not clean_name or not isinstance(scfg, dict):
                continue
            s_provider = str(scfg.get("provider") or "deepgram").strip() or "deepgram"
            s_endpoint = str(
                scfg.get("endpoint") or scfg.get("url") or DEFAULT_STT["endpoint"]
            ).strip()
            s_model = str(scfg.get("model") or DEFAULT_STT["model"]).strip() or DEFAULT_STT["model"]
            s_lang = str(scfg.get("language") if "language" in scfg else DEFAULT_STT["language"]).strip()
            s_env = str(scfg.get("api_key_env") or "").strip()
            stt_profiles[clean_name] = {
                "provider": s_provider,
                "endpoint": s_endpoint,
                "model": s_model,
                "language": s_lang,
                "api_key_env": s_env,
            }

    if not stt_profiles:
        lang_tag = (stt_language or "multi").upper()
        seed_stt_name = f"{active_stt.title()} {stt_model.title()} {lang_tag}"
        stt_profiles[seed_stt_name] = {
            "provider": active_stt,
            "endpoint": str(stt_dict.get("endpoint") or DEFAULT_STT["endpoint"]).strip(),
            "model": stt_model,
            "language": stt_language,
            "api_key_env": STT_SECRET_ENV_KEY,
        }

    active_stt_profile = str(raw.get("active_stt_profile") or "").strip()
    if active_stt_profile not in stt_profiles:
        active_stt_profile = next(iter(stt_profiles.keys()))

    raw_hotkeys = raw.get("hotkeys")
    hotkeys: dict[str, str] = {}
    if isinstance(raw_hotkeys, dict):
        for hk_name, hk_val in raw_hotkeys.items():
            clean_name = str(hk_name).strip()
            clean_val = str(hk_val).strip() if hk_val is not None else ""
            if clean_name:
                hotkeys[clean_name] = clean_val
    for hk_name, default_val in DEFAULT_HOTKEYS.items():
        if hk_name not in hotkeys:
            hotkeys[hk_name] = default_val

    result: dict[str, Any] = {
        "active_provider": active_provider,
        "active_provider_profile": active_provider_profile,
        "active_stt_profile": active_stt_profile,
        "active_profile": active_profile,
        "timeout_sec": timeout_val,
        "stealth_mode": stealth_mode,
        "opacity": opacity,
        "font_size": font_size,
        "click_through": click_through,
        "providers": providers,
        "provider_profiles": provider_profiles,
        "stt_profiles": stt_profiles,
        "stt": {
            "active_stt": active_stt,
            "model": stt_model,
            "language": stt_language,
            "max_transcript_lines": max_lines,
        },
        "hotkeys": hotkeys,
    }

    # Optional persisted window geometry.
    for gkey in ("window_x", "window_y", "window_w", "window_h"):
        if gkey in raw and raw[gkey] is not None:
            try:
                gval = int(raw[gkey])
            except (TypeError, ValueError):
                continue
            if gkey == "window_w" and gval < 360:
                gval = 360
            elif gkey == "window_h" and gval < 220:
                gval = 220
            result[gkey] = gval

    return result


def _extract_seed_secrets(raw_repo_cfg: dict[str, Any]) -> dict[str, str]:
    """Extract non-placeholder API keys from a legacy repo config.json for one-time seeding."""
    secrets: dict[str, str] = {key: "" for key in ALL_SECRET_ENV_KEYS}

    providers = raw_repo_cfg.get("providers")
    if isinstance(providers, dict):
        for provider_name, env_key in PROVIDER_SECRET_ENV_MAP.items():
            cfg = providers.get(provider_name)
            if isinstance(cfg, dict):
                secrets[env_key] = _clean_secret(cfg.get("api_key"))

    stt = raw_repo_cfg.get("stt")
    if isinstance(stt, dict):
        deepgram = stt.get("deepgram")
        if isinstance(deepgram, dict):
            secrets[STT_SECRET_ENV_KEY] = _clean_secret(deepgram.get("api_key"))

    return secrets


def _atomic_write_text(path: Path, content: str) -> None:
    """Atomically write UTF-8 text to ``path`` via temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def _write_env_keys(path: Path, updates: dict[str, str]) -> None:
    """Update specific keys in ``.env`` atomically while preserving unrelated entries."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_text = path.read_text(encoding="utf-8") if path.is_file() else ""

    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(existing_text)

        for key, value in updates.items():
            clean_key = str(key).strip()
            if not clean_key:
                continue
            set_key(tmp_name, clean_key, _clean_secret(value), quote_mode="auto")

        os.replace(tmp_name, path)
        tmp_name = None

        if sys.platform != "win32":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    finally:
        if tmp_name and os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _read_json_dict(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a top-level JSON object.")
    return data


def _merge_runtime_config(
    settings: dict[str, Any],
    secrets: dict[str, str],
    profiles: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Merge non-secret settings, ``.env`` secrets, and ``profiles.json`` into runtime config."""
    runtime_providers: dict[str, dict[str, str]] = {}
    for name, cfg in settings.get("providers", {}).items():
        env_key = PROVIDER_SECRET_ENV_MAP.get(name)
        api_key = _clean_secret(secrets.get(env_key, "")) if env_key else ""
        runtime_providers[name] = {
            "url": str(cfg.get("url") or ""),
            "model": str(cfg.get("model") or ""),
            "api_key": api_key,
        }

    loaded_profiles = dict(profiles) if profiles is not None else load_profiles()
    active_profile = str(settings.get("active_profile") or DEFAULT_PROFILE_NAME).strip()
    if active_profile not in loaded_profiles:
        if DEFAULT_PROFILE_NAME in loaded_profiles:
            active_profile = DEFAULT_PROFILE_NAME
        else:
            active_profile = next(iter(loaded_profiles.keys()))

    runtime_provider_profiles: dict[str, dict[str, str]] = {}
    for pname, pcfg in settings.get("provider_profiles", {}).items():
        env_key = str(pcfg.get("api_key_env") or "").strip()
        api_key = _clean_secret(secrets.get(env_key, "")) if env_key else ""
        runtime_provider_profiles[pname] = {
            "base_url": str(pcfg.get("base_url") or ""),
            "url": str(pcfg.get("base_url") or ""),
            "model": str(pcfg.get("model") or ""),
            "vision_model": str(pcfg.get("vision_model") or ""),
            "api_key_env": env_key,
            "api_key": api_key,
        }

    active_provider_profile = str(settings.get("active_provider_profile") or "").strip()
    if active_provider_profile not in runtime_provider_profiles and runtime_provider_profiles:
        active_provider_profile = next(iter(runtime_provider_profiles.keys()))

    active_provider_cfg = runtime_provider_profiles.get(active_provider_profile, {})

    runtime_stt_profiles: dict[str, dict[str, str]] = {}
    for sname, scfg in settings.get("stt_profiles", {}).items():
        s_env = str(scfg.get("api_key_env") or "").strip()
        s_key = _clean_secret(secrets.get(s_env, "")) if s_env else ""
        runtime_stt_profiles[sname] = {
            "provider": str(scfg.get("provider") or "deepgram"),
            "endpoint": str(scfg.get("endpoint") or DEFAULT_STT["endpoint"]),
            "model": str(scfg.get("model") or DEFAULT_STT["model"]),
            "language": str(scfg.get("language") or ""),
            "api_key_env": s_env,
            "api_key": s_key,
        }

    active_stt_profile = str(settings.get("active_stt_profile") or "").strip()
    if active_stt_profile not in runtime_stt_profiles and runtime_stt_profiles:
        active_stt_profile = next(iter(runtime_stt_profiles.keys()))

    active_stt_cfg = runtime_stt_profiles.get(active_stt_profile, {})
    stt = settings.get("stt", {})
    runtime: dict[str, Any] = {
        "active_provider": settings.get("active_provider", "ollama"),
        "active_provider_profile": active_provider_profile,
        "active_provider_cfg": dict(active_provider_cfg),
        "active_stt_profile": active_stt_profile,
        "active_profile": active_profile,
        "active_profile_prompt": loaded_profiles.get(active_profile, ""),
        "profiles": loaded_profiles,
        "timeout_sec": settings.get("timeout_sec", 12),
        "stealth_mode": bool(settings.get("stealth_mode", True)),
        "opacity": float(settings.get("opacity", DEFAULT_OPACITY)),
        "font_size": int(settings.get("font_size", DEFAULT_FONT_SIZE)),
        "click_through": bool(settings.get("click_through", False)),
        "providers": runtime_providers,
        "provider_profiles": runtime_provider_profiles,
        "stt_profiles": runtime_stt_profiles,
        "stt": {
            "active_stt": active_stt_cfg.get("provider") or stt.get("active_stt", "deepgram"),
            "deepgram": {
                "api_key": active_stt_cfg.get(
                    "api_key", _clean_secret(secrets.get(STT_SECRET_ENV_KEY, ""))
                ),
                "endpoint": active_stt_cfg.get("endpoint") or DEFAULT_STT["endpoint"],
                "model": active_stt_cfg.get("model") or stt.get("model", DEFAULT_STT["model"]),
                "language": active_stt_cfg.get("language")
                if "language" in active_stt_cfg
                else stt.get("language", DEFAULT_STT["language"]),
            },
            "max_transcript_lines": int(stt.get("max_transcript_lines", 5)),
        },
        "hotkeys": dict(settings.get("hotkeys") or DEFAULT_HOTKEYS),
    }
    for gkey in ("window_x", "window_y", "window_w", "window_h"):
        if gkey in settings:
            runtime[gkey] = settings[gkey]
    return runtime


def load_secrets() -> dict[str, str]:
    """Load secrets from ``.env`` inside the user config directory."""
    env_path = get_env_path()
    secrets: dict[str, str] = {key: "" for key in ALL_SECRET_ENV_KEYS}
    if env_path.is_file():
        values = dotenv_values(str(env_path), encoding="utf-8")
        for key, value in values.items():
            if value is not None:
                secrets[str(key)] = str(value).strip()
    return secrets


def load_settings(repo_config_path: Path | None = None) -> dict[str, Any]:
    """Load persistent non-secret settings without overwriting existing user settings.

    On first run (when ``settings.json`` does not exist yet), seeds it once from
    ``repo_config_path`` (excluding secrets) and creates/seeds ``.env``.
    """
    settings_path = get_settings_path()
    env_path = get_env_path()

    if settings_path.is_file():
        existing = _read_json_dict(settings_path)
        settings = _normalize_settings(existing)
        if not env_path.is_file():
            _write_env_keys(env_path, {key: "" for key in ALL_SECRET_ENV_KEYS})
        return settings

    # First-time initialization only.
    seed_raw: dict[str, Any] = {}
    if repo_config_path is not None and repo_config_path.is_file():
        try:
            seed_raw = _read_json_dict(repo_config_path)
        except (OSError, ValueError, json.JSONDecodeError):
            seed_raw = {}

    settings = _normalize_settings(seed_raw)
    _atomic_write_json(settings_path, settings)

    if not env_path.is_file():
        seed_secrets = _extract_seed_secrets(seed_raw)
        _write_env_keys(env_path, seed_secrets)

    return settings


def load_config(repo_config_path: Path | None = None) -> dict[str, Any]:
    """Load merged runtime config (``settings.json`` + ``.env`` + ``profiles.json``)."""
    settings = load_settings(repo_config_path=repo_config_path)
    secrets = load_secrets()
    repo_profiles_dir = (
        repo_config_path.parent / "profiles" if repo_config_path is not None else None
    )
    profiles = load_profiles(repo_profiles_dir=repo_profiles_dir)
    return _merge_runtime_config(settings, secrets, profiles=profiles)


def set_active_profile(profile_name: str) -> dict[str, Any]:
    """Persist ``active_profile`` in ``settings.json`` without touching ``.env``."""
    settings = load_settings()
    settings["active_profile"] = str(profile_name).strip() or DEFAULT_PROFILE_NAME
    normalized = _normalize_settings(settings)
    _atomic_write_json(get_settings_path(), normalized)
    return normalized


def save_window_geometry(x: int, y: int, w: int, h: int) -> None:
    """Persist overlay window geometry in ``settings.json`` without touching ``.env``."""
    settings = load_settings()
    settings["window_x"] = int(x)
    settings["window_y"] = int(y)
    settings["window_w"] = max(360, int(w))
    settings["window_h"] = max(220, int(h))
    normalized = _normalize_settings(settings)
    _atomic_write_json(get_settings_path(), normalized)


def update_settings_fields(updates: dict[str, Any]) -> dict[str, Any]:
    """Atomically update non-secret top-level keys in ``settings.json``."""
    settings = load_settings()
    settings.update(updates)
    normalized = _normalize_settings(settings)
    _atomic_write_json(get_settings_path(), normalized)
    return normalized


def save_provider_profile(
    name: str,
    cfg: dict[str, Any],
    api_key: str | None = None,
) -> dict[str, str]:
    """Save a named LLM provider profile to ``settings.json`` and optional key to ``.env``."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("Provider profile name cannot be empty.")

    base_url = str(cfg.get("base_url") or cfg.get("url") or cfg.get("endpoint") or "").strip()
    model = str(cfg.get("model") or "").strip()
    if not base_url or not (base_url.startswith("http://") or base_url.startswith("https://")):
        raise ValueError("Base URL must start with http:// or https://.")
    if not model:
        raise ValueError("Model name cannot be empty.")

    env_key = str(cfg.get("api_key_env") or "").strip()
    if api_key is not None and str(api_key).strip() and not env_key:
        env_key = make_llm_env_key(clean_name)

    entry = {
        "base_url": base_url,
        "model": model,
        "vision_model": str(cfg.get("vision_model") or "").strip(),
        "api_key_env": env_key,
    }

    settings = load_settings()
    profiles = dict(settings.get("provider_profiles") or {})
    profiles[clean_name] = entry
    settings["provider_profiles"] = profiles
    if not settings.get("active_provider_profile"):
        settings["active_provider_profile"] = clean_name
    normalized = _normalize_settings(settings)
    _atomic_write_json(get_settings_path(), normalized)

    if api_key is not None and env_key:
        _write_env_keys(get_env_path(), {env_key: api_key})

    return dict(entry)


def delete_provider_profile(name: str) -> bool:
    """Delete a named LLM provider profile (refuses to delete the last remaining one)."""
    clean_name = str(name or "").strip()
    settings = load_settings()
    profiles = dict(settings.get("provider_profiles") or {})
    if clean_name not in profiles:
        return False
    if len(profiles) <= 1:
        raise ValueError("Cannot delete the last remaining LLM profile.")
    del profiles[clean_name]
    settings["provider_profiles"] = profiles
    if settings.get("active_provider_profile") == clean_name:
        settings["active_provider_profile"] = next(iter(profiles.keys()))
    normalized = _normalize_settings(settings)
    _atomic_write_json(get_settings_path(), normalized)
    return True


def save_stt_profile(
    name: str,
    cfg: dict[str, Any],
    api_key: str | None = None,
) -> dict[str, str]:
    """Save a named STT profile to ``settings.json`` and optional key to ``.env``."""
    clean_name = str(name or "").strip()
    if not clean_name:
        raise ValueError("STT profile name cannot be empty.")

    provider = str(cfg.get("provider") or "deepgram").strip() or "deepgram"
    endpoint = str(cfg.get("endpoint") or cfg.get("url") or DEFAULT_STT["endpoint"]).strip()
    model = str(cfg.get("model") or "").strip()
    language = str(cfg.get("language") or "").strip()
    if not model:
        raise ValueError("STT model cannot be empty.")

    env_key = str(cfg.get("api_key_env") or "").strip()
    if api_key is not None and str(api_key).strip() and not env_key:
        env_key = make_stt_env_key(clean_name)

    entry = {
        "provider": provider,
        "endpoint": endpoint,
        "model": model,
        "language": language,
        "api_key_env": env_key,
    }

    settings = load_settings()
    profiles = dict(settings.get("stt_profiles") or {})
    profiles[clean_name] = entry
    settings["stt_profiles"] = profiles
    if not settings.get("active_stt_profile"):
        settings["active_stt_profile"] = clean_name
    normalized = _normalize_settings(settings)
    _atomic_write_json(get_settings_path(), normalized)

    if api_key is not None and env_key:
        _write_env_keys(get_env_path(), {env_key: api_key})

    return dict(entry)


def delete_stt_profile(name: str) -> bool:
    """Delete a named STT profile (refuses to delete the last remaining one)."""
    clean_name = str(name or "").strip()
    settings = load_settings()
    profiles = dict(settings.get("stt_profiles") or {})
    if clean_name not in profiles:
        return False
    if len(profiles) <= 1:
        raise ValueError("Cannot delete the last remaining STT profile.")
    del profiles[clean_name]
    settings["stt_profiles"] = profiles
    if settings.get("active_stt_profile") == clean_name:
        settings["active_stt_profile"] = next(iter(profiles.keys()))
    normalized = _normalize_settings(settings)
    _atomic_write_json(get_settings_path(), normalized)
    return True


def save_config(settings_dict: dict[str, Any], secrets_dict: dict[str, str]) -> dict[str, Any]:
    """Atomically save non-secret settings and update ``.env`` secrets.

    Returns the freshly merged runtime configuration dictionary.
    """
    normalized_settings = _normalize_settings(settings_dict)
    _atomic_write_json(get_settings_path(), normalized_settings)
    _write_env_keys(get_env_path(), secrets_dict)
    merged_secrets = load_secrets()
    profiles = load_profiles()
    return _merge_runtime_config(normalized_settings, merged_secrets, profiles=profiles)


def load_models_cache() -> dict[str, list[str]]:
    """Load cached per-provider model lists from ``models_cache.json``."""
    cache_path = get_models_cache_path()
    if not cache_path.is_file():
        return {}
    try:
        raw = _read_json_dict(cache_path)
    except (OSError, ValueError, json.JSONDecodeError):
        return {}

    cleaned: dict[str, list[str]] = {}
    for provider, models in raw.items():
        if not isinstance(models, list):
            continue
        unique = sorted({str(m).strip() for m in models if str(m).strip()})
        if unique:
            cleaned[str(provider).strip()] = unique
    return cleaned


def save_models_cache(cache_dict: dict[str, list[str]]) -> None:
    """Atomically save per-provider model lists without touching ``settings.json``."""
    normalized: dict[str, list[str]] = {}
    for provider, models in cache_dict.items():
        key = str(provider).strip()
        if not key or not isinstance(models, list):
            continue
        unique = sorted({str(m).strip() for m in models if str(m).strip()})
        if unique:
            normalized[key] = unique
    _atomic_write_json(get_models_cache_path(), normalized)
