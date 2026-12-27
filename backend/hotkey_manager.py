"""Global hotkey listener for copilot-lite using pynput."""

from __future__ import annotations

import threading
from typing import Any

from PyQt6.QtCore import QObject, pyqtSignal

from backend.config_manager import DEFAULT_HOTKEYS

_SPECIAL_KEY_MAP: dict[str, str] = {
    "ctrl": "<ctrl>",
    "control": "<ctrl>",
    "alt": "<alt>",
    "option": "<alt>",
    "shift": "<shift>",
    "cmd": "<cmd>",
    "win": "<cmd>",
    "windows": "<cmd>",
    "super": "<cmd>",
    "meta": "<cmd>",
    "up": "<up>",
    "down": "<down>",
    "left": "<left>",
    "right": "<right>",
    "enter": "<enter>",
    "return": "<enter>",
    "esc": "<esc>",
    "escape": "<esc>",
    "space": "<space>",
    "tab": "<tab>",
    "backspace": "<backspace>",
    "del": "<delete>",
    "delete": "<delete>",
    "home": "<home>",
    "end": "<end>",
    "pgup": "<page_up>",
    "pageup": "<page_up>",
    "page_up": "<page_up>",
    "pgdn": "<page_down>",
    "pagedown": "<page_down>",
    "page_down": "<page_down>",
    "insert": "<insert>",
    "equal": "=",
    "equals": "=",
    "plus": "=",
    "minus": "-",
    "dash": "-",
    "underscore": "-",
}
for _fn in range(1, 13):
    _SPECIAL_KEY_MAP[f"f{_fn}"] = f"<f{_fn}>"

_DISPLAY_TOKEN_MAP: dict[str, str] = {
    "<ctrl>": "Ctrl",
    "<alt>": "Alt",
    "<shift>": "Shift",
    "<cmd>": "Win",
    "<up>": "Up",
    "<down>": "Down",
    "<left>": "Left",
    "<right>": "Right",
    "<enter>": "Enter",
    "<esc>": "Esc",
    "<space>": "Space",
    "<tab>": "Tab",
    "<backspace>": "Backspace",
    "<delete>": "Delete",
    "<home>": "Home",
    "<end>": "End",
    "<page_up>": "PageUp",
    "<page_down>": "PageDown",
    "<insert>": "Insert",
}
for _fn in range(1, 13):
    _DISPLAY_TOKEN_MAP[f"<f{_fn}>"] = f"F{_fn}"


def normalize_hotkey(combo: str) -> str:
    """Normalize a human-friendly shortcut (e.g. ``Ctrl+Shift+Up``) for pynput.

    Examples:
        >>> normalize_hotkey("Ctrl+Shift+Up")
        '<ctrl>+<shift>+<up>'
        >>> normalize_hotkey("<ctrl>+<shift>+<down>")
        '<ctrl>+<shift>+<down>'
    """
    raw = str(combo or "").strip()
    if not raw:
        raise ValueError("Hotkey cannot be empty.")

    tokens = [part.strip() for part in raw.split("+") if part.strip()]
    if not tokens:
        raise ValueError(f"Invalid hotkey: {combo!r}")

    normalized: list[str] = []
    for token in tokens:
        low = token.lower()
        if low.startswith("<") and low.endswith(">"):
            inner = low[1:-1].strip()
            mapped = _SPECIAL_KEY_MAP.get(inner)
            normalized.append(mapped if mapped else f"<{inner}>")
        elif low in _SPECIAL_KEY_MAP:
            normalized.append(_SPECIAL_KEY_MAP[low])
        elif len(low) == 1:
            normalized.append(low)
        else:
            raise ValueError(f"Unsupported key token {token!r} in hotkey {combo!r}.")

    return "+".join(normalized)


def format_hotkey_display(combo: str) -> str:
    """Format a pynput hotkey string (e.g. ``<ctrl>+<shift>+<up>``) for display."""
    raw = str(combo or "").strip()
    if not raw:
        return ""
    parts: list[str] = []
    for token in raw.split("+"):
        clean = token.strip().lower()
        if not clean:
            continue
        if clean in _DISPLAY_TOKEN_MAP:
            parts.append(_DISPLAY_TOKEN_MAP[clean])
        elif clean.startswith("<") and clean.endswith(">"):
            parts.append(clean[1:-1].capitalize())
        else:
            parts.append(clean.upper() if len(clean) == 1 else clean.capitalize())
    return "+".join(parts)


_MODIFIER_ALIASES: dict[str, str] = {
    "ctrl": "ctrl",
    "ctrl_l": "ctrl",
    "ctrl_r": "ctrl",
    "alt": "alt",
    "alt_l": "alt",
    "alt_r": "alt",
    "alt_gr": "alt",
    "shift": "shift",
    "shift_l": "shift",
    "shift_r": "shift",
    "cmd": "cmd",
    "cmd_l": "cmd",
    "cmd_r": "cmd",
}

_ONE_SHOT_ACTIONS: frozenset[str] = frozenset(
    {
        "answer_last",
        "toggle_listen",
        "toggle_overlay",
        "toggle_click_through",
        "capture_screen",
        "capture_region",
        "new_session",
    }
)


def _hotkey_to_keyset(combo: str) -> frozenset[str]:
    """Convert a hotkey string to a canonical ``frozenset`` of key tokens."""
    normalized = normalize_hotkey(combo)
    tokens: set[str] = set()
    for part in normalized.split("+"):
        token = part.strip().lower()
        if token.startswith("<") and token.endswith(">"):
            token = token[1:-1].strip()
        token = _MODIFIER_ALIASES.get(token, token)
        if token:
            tokens.add(token)
    if not tokens:
        raise ValueError(f"Invalid hotkey: {combo!r}")
    return frozenset(tokens)


def _canonicalize_key(key: Any) -> str | None:
    """Normalize a pynput key object into a canonical string token.

    Maps left/right modifiers (``ctrl_l``/``ctrl_r`` -> ``ctrl``,
    ``alt_l``/``alt_r``/``alt_gr`` -> ``alt``, ``shift_l``/``shift_r`` -> ``shift``,
    ``cmd_l``/``cmd_r`` -> ``cmd``) and handles Windows ``Ctrl+<letter>`` control
    character codes via virtual-key codes.
    """
    # Special keys (pynput.keyboard.Key enum members or duck-typed objects with .name).
    name = getattr(key, "name", None)
    if isinstance(name, str) and name:
        low = name.lower()
        if low in _MODIFIER_ALIASES:
            return _MODIFIER_ALIASES[low]
        mapped = _SPECIAL_KEY_MAP.get(low)
        if mapped:
            return mapped[1:-1]
        return low

    # Virtual-key codes reliably identify A-Z, 0-9, and OEM +/- even with Ctrl/Shift.
    vk = getattr(key, "vk", None)
    if isinstance(vk, int):
        if 0x41 <= vk <= 0x5A or 0x30 <= vk <= 0x39:
            return chr(vk).lower()
        if vk == 0xBB:  # VK_OEM_PLUS (= / +)
            return "="
        if vk == 0xBD:  # VK_OEM_MINUS (- / _)
            return "-"

    # Fallback to KeyCode.char.
    char = getattr(key, "char", None)
    if isinstance(char, str) and char:
        code = ord(char)
        if 1 <= code <= 26:
            return chr(code + 96)
        if char == "_":
            return "-"
        return char.lower()

    return None


class HotkeyManager(QObject):
    """Manages global system hotkeys with exact key-set matching via pynput Listener."""

    answer_last_triggered = pyqtSignal()
    toggle_listen_triggered = pyqtSignal()
    toggle_overlay_triggered = pyqtSignal()
    toggle_click_through_triggered = pyqtSignal()
    capture_screen_triggered = pyqtSignal()
    capture_region_triggered = pyqtSignal()
    new_session_triggered = pyqtSignal()
    scroll_up_triggered = pyqtSignal()
    scroll_down_triggered = pyqtSignal()
    font_size_up_triggered = pyqtSignal()
    font_size_down_triggered = pyqtSignal()
    move_up_triggered = pyqtSignal()
    move_down_triggered = pyqtSignal()
    move_left_triggered = pyqtSignal()
    move_right_triggered = pyqtSignal()
    resize_wider_triggered = pyqtSignal()
    resize_narrower_triggered = pyqtSignal()
    resize_taller_triggered = pyqtSignal()
    resize_shorter_triggered = pyqtSignal()
    error_occurred = pyqtSignal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._listener: Any = None
        self._lock = threading.Lock()
        self._pressed: set[str] = set()
        self._bindings: dict[frozenset[str], tuple[str, Any]] = {}
        self._active_hotkeys: dict[str, str] = {}

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._listener is not None

    def _action_callbacks(self) -> dict[str, Any]:
        return {
            "answer_last": self.answer_last_triggered.emit,
            "toggle_listen": self.toggle_listen_triggered.emit,
            "toggle_overlay": self.toggle_overlay_triggered.emit,
            "toggle_click_through": self.toggle_click_through_triggered.emit,
            "capture_screen": self.capture_screen_triggered.emit,
            "capture_region": self.capture_region_triggered.emit,
            "new_session": self.new_session_triggered.emit,
            "scroll_up": self.scroll_up_triggered.emit,
            "scroll_down": self.scroll_down_triggered.emit,
            "font_size_up": self.font_size_up_triggered.emit,
            "font_size_down": self.font_size_down_triggered.emit,
            "move_up": self.move_up_triggered.emit,
            "move_down": self.move_down_triggered.emit,
            "move_left": self.move_left_triggered.emit,
            "move_right": self.move_right_triggered.emit,
            "resize_wider": self.resize_wider_triggered.emit,
            "resize_narrower": self.resize_narrower_triggered.emit,
            "resize_taller": self.resize_taller_triggered.emit,
            "resize_shorter": self.resize_shorter_triggered.emit,
        }

    def _build_mapping(
        self, hotkeys_dict: dict[str, str]
    ) -> tuple[dict[frozenset[str], tuple[str, Any]], list[str]]:
        mapping: dict[frozenset[str], tuple[str, Any]] = {}
        warnings: list[str] = []
        for action_name, callback in self._action_callbacks().items():
            raw_combo = hotkeys_dict.get(action_name, "")
            if not raw_combo or not str(raw_combo).strip():
                continue
            try:
                keyset = _hotkey_to_keyset(str(raw_combo))
            except ValueError as exc:
                warnings.append(f"Skipped '{action_name}': {exc}")
                continue
            if keyset in mapping:
                existing_action = mapping[keyset][0]
                warnings.append(
                    f"Skipped '{action_name}': duplicate binding with '{existing_action}'"
                )
                continue
            mapping[keyset] = (action_name, callback)
        return mapping, warnings

    def _on_press(self, key: Any) -> None:
        token = _canonicalize_key(key)
        if token is None:
            return

        callback_to_fire: Any = None
        with self._lock:
            was_pressed = token in self._pressed
            self._pressed.add(token)
            entry = self._bindings.get(frozenset(self._pressed))
            if entry is not None:
                action_name, callback = entry
                if not (was_pressed and action_name in _ONE_SHOT_ACTIONS):
                    callback_to_fire = callback

        if callback_to_fire is not None:
            callback_to_fire()

    def _on_release(self, key: Any) -> None:
        token = _canonicalize_key(key)
        if token is None:
            return
        with self._lock:
            self._pressed.discard(token)

    def start(self, hotkeys_dict: dict[str, str] | None = None) -> bool:
        """Start listening for configured global hotkeys using exact key-set matching.

        Empty, invalid, or duplicate bindings are skipped with a warning so one
        typo never breaks the remaining shortcuts.
        """
        self.stop()

        merged = dict(DEFAULT_HOTKEYS)
        if isinstance(hotkeys_dict, dict):
            for key, value in hotkeys_dict.items():
                if str(key).strip() and value is not None:
                    merged[str(key).strip()] = str(value).strip()

        mapping, warnings = self._build_mapping(merged)
        for warning in warnings:
            self.error_occurred.emit(warning)

        if not mapping:
            return False

        try:
            from pynput import keyboard
        except ImportError:
            self.error_occurred.emit(
                "pynput is not installed. Run run_windows.ps1 to enable global hotkeys."
            )
            return False

        with self._lock:
            self._bindings = mapping
            self._pressed.clear()
            self._active_hotkeys = merged

        try:
            listener = keyboard.Listener(
                on_press=self._on_press,
                on_release=self._on_release,
            )
            listener.start()
        except Exception as exc:
            with self._lock:
                self._bindings = {}
                self._pressed.clear()
            self.error_occurred.emit(f"Failed to register global hotkeys: {exc}")
            return False

        with self._lock:
            self._listener = listener
        return True

    def reload(self, hotkeys_dict: dict[str, str] | None = None) -> bool:
        """Stop the current listener and reload global hotkey bindings immediately."""
        return self.start(hotkeys_dict)

    def update_hotkeys(self, hotkeys_dict: dict[str, str]) -> bool:
        """Alias for ``reload()`` to keep existing callers working."""
        return self.reload(hotkeys_dict)

    def stop(self) -> None:
        """Stop the global hotkey listener and clear pressed key state."""
        with self._lock:
            listener = self._listener
            self._listener = None
            self._pressed.clear()
            self._bindings = {}
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass
