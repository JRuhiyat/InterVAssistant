"""Lightweight frameless always-on-top PyQt6 overlay for copilot-lite."""

from __future__ import annotations

import ctypes
import html
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QPoint, QRect, Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QMouseEvent,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
)
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizeGrip,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from backend.api_client import (
    APIClientError,
    AuthRequiredError,
    InterVAssistantClient,
    QuotaExceededError,
)
from backend.audio_listener import AudioListenerWorker
from backend.config_manager import (
    DEFAULT_FONT_SIZE,
    DEFAULT_OPACITY,
    MAX_FONT_SIZE,
    MIN_FONT_SIZE,
    load_profiles,
    save_window_geometry,
    set_active_profile,
    update_settings_fields,
)
from backend.history_manager import append_entry, create_session, format_capture_marker
from backend.hotkey_manager import HotkeyManager
from backend.llm_client import LLMClientError, stream_chat, stream_vision_answer
from backend.screen_capture import capture_full_screen, capture_region
from backend.token_store import (
    API_BASE_URL_KEY,
    AUTH_BASE_URL_KEY,
    UPGRADE_URL_KEY,
    TokenStore,
    get_auth_pref,
    set_auth_mode,
    set_auth_pref,
)
from ui.history_dialog import HistoryDialog
from ui.quota_modal import (
    MANAGED_API_BASE_URL,
    compute_quota_counts,
    format_mode_badge,
    show_quota_exceeded_dialog,
    show_reauth_required_dialog,
)
from ui.settings_dialog import EntitlementsWorker, SettingsDialog
from ui.snip_overlay import SnipOverlay

DEFAULT_VISION_PROMPT = (
    "Analyze this screenshot carefully. If it shows a coding problem, multiple-choice "
    "question, system design diagram, or essay prompt, provide a direct, accurate, "
    "concise answer following the system profile instructions."
)

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020

AUTO_ANSWER_PREF_KEY = "ui/auto_answer_enabled"
DEFAULT_AUTO_ANSWER_DELAY_MS = 2500
MIN_AUTO_ANSWER_CHARS = 15
MIN_AUTO_ANSWER_WORDS = 3


def _parse_auto_answer_delay_ms(config: dict[str, Any]) -> int:
    """Read and clamp ``stt.auto_answer_delay_ms`` from config, defaulting to 2500 ms."""
    stt_cfg = config.get("stt")
    raw = stt_cfg.get("auto_answer_delay_ms") if isinstance(stt_cfg, dict) else None
    if raw is None:
        return DEFAULT_AUTO_ANSWER_DELAY_MS
    try:
        delay = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_AUTO_ANSWER_DELAY_MS
    return max(300, min(30000, delay))


def apply_window_click_through(hwnd: int, enabled: bool) -> tuple[bool, str]:
    """Toggle WS_EX_TRANSPARENT click-through mode on Windows."""
    if sys.platform != "win32":
        return False, "non-windows"
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = wintypes.LONG
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
        user32.SetWindowLongW.restype = wintypes.LONG

        ex_style = int(user32.GetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE))
        if enabled:
            new_style = ex_style | WS_EX_LAYERED | WS_EX_TRANSPARENT
        else:
            new_style = (ex_style | WS_EX_LAYERED) & ~WS_EX_TRANSPARENT
        user32.SetWindowLongW(wintypes.HWND(hwnd), GWL_EXSTYLE, new_style)
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


def set_capture_exclusion(hwnd: int, enabled: bool) -> tuple[bool, str]:
    """Enable or disable screen-capture exclusion on Windows 10 2004+ / Windows 11."""
    if sys.platform != "win32":
        return False, "non-windows"
    try:
        from ctypes import wintypes

        affinity = WDA_EXCLUDEFROMCAPTURE if enabled else WDA_NONE
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
        ok = user32.SetWindowDisplayAffinity(
            wintypes.HWND(hwnd),
            wintypes.DWORD(affinity),
        )
        if not ok:
            err_code = ctypes.get_last_error()
            return False, f"SetWindowDisplayAffinity failed (WinError {err_code})"
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


def apply_capture_exclusion(hwnd: int) -> tuple[bool, str]:
    """Exclude a window from screen capture on Windows 10 2004+ / Windows 11."""
    return set_capture_exclusion(hwnd, True)


class StreamWorker(QThread):
    """Background worker that consumes stream_chat without blocking the UI thread."""

    chunk_received = pyqtSignal(str)
    stream_finished = pyqtSignal(str)
    stream_failed = pyqtSignal(str)

    def __init__(
        self,
        provider_cfg: dict[str, Any],
        system_prompt: str,
        user_prompt: str,
        timeout_sec: float,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._provider_cfg = provider_cfg
        self._system_prompt = system_prompt
        self._user_prompt = user_prompt
        self._timeout_sec = timeout_sec
        self._cancelled = False

    def cancel(self) -> None:
        """Request cooperative cancellation of the active stream."""
        self._cancelled = True

    def run(self) -> None:
        collected: list[str] = []
        gen = stream_chat(
            provider_cfg=self._provider_cfg,
            system_prompt=self._system_prompt,
            user_prompt=self._user_prompt,
            timeout_sec=self._timeout_sec,
        )
        try:
            for chunk in gen:
                if self._cancelled:
                    return
                collected.append(chunk)
                self.chunk_received.emit(chunk)
        except LLMClientError as exc:
            if not self._cancelled:
                self.stream_failed.emit(str(exc))
            return
        except Exception as exc:
            if not self._cancelled:
                self.stream_failed.emit(f"Unexpected error: {exc}")
            return
        finally:
            try:
                gen.close()
            except Exception:
                pass

        if not self._cancelled:
            self.stream_finished.emit("".join(collected))


class ProAnswerWorker(QThread):
    """Background worker that calls InterVAssistantClient.auto_answer in Pro mode."""

    chunk_received = pyqtSignal(str)
    stream_finished = pyqtSignal(str)
    stream_failed = pyqtSignal(str)
    auth_fallback_needed = pyqtSignal(str, str)  # (prompt, reason)
    quota_blocked = pyqtSignal(dict)
    usage_updated = pyqtSignal(dict)

    def __init__(
        self,
        api_client: InterVAssistantClient,
        prompt: str,
        model_hint: str | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api_client = api_client
        self._prompt = prompt
        self._model_hint = model_hint
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        try:
            result = self._api_client.auto_answer(
                prompt=self._prompt,
                model_hint=self._model_hint,
            )
        except QuotaExceededError as exc:
            if not self._cancelled:
                self.quota_blocked.emit(exc.quota_info)
            return
        except AuthRequiredError as exc:
            if not self._cancelled:
                self.auth_fallback_needed.emit(self._prompt, str(exc))
            return
        except APIClientError as exc:
            if not self._cancelled:
                self.stream_failed.emit(str(exc))
            return
        except Exception as exc:
            if not self._cancelled:
                self.stream_failed.emit(f"Unexpected error: {exc}")
            return

        if self._cancelled:
            return
        self.usage_updated.emit(dict(result))
        answer = str(result.get("answer") or "")
        if answer:
            self.chunk_received.emit(answer)
        self.stream_finished.emit(answer)


class VisionStreamWorker(QThread):
    """Background worker that streams vision responses from stream_vision_answer."""

    chunk_received = pyqtSignal(str)
    stream_finished = pyqtSignal(str)
    stream_failed = pyqtSignal(str)

    def __init__(
        self,
        provider_cfg: dict[str, Any],
        system_prompt: str,
        jpeg_bytes: bytes,
        user_prompt: str,
        timeout_sec: float,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._provider_cfg = provider_cfg
        self._system_prompt = system_prompt
        self._jpeg_bytes = jpeg_bytes
        self._user_prompt = user_prompt
        self._timeout_sec = timeout_sec
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:
        collected: list[str] = []
        gen = stream_vision_answer(
            provider_cfg=self._provider_cfg,
            system_prompt=self._system_prompt,
            jpeg_bytes=self._jpeg_bytes,
            user_prompt=self._user_prompt,
            timeout_sec=self._timeout_sec,
        )
        try:
            for chunk in gen:
                if self._cancelled:
                    return
                collected.append(chunk)
                self.chunk_received.emit(chunk)
        except LLMClientError as exc:
            if not self._cancelled:
                self.stream_failed.emit(str(exc))
            return
        except Exception as exc:
            if not self._cancelled:
                self.stream_failed.emit(f"Unexpected error: {exc}")
            return
        finally:
            try:
                gen.close()
            except Exception:
                pass

        if not self._cancelled:
            self.stream_finished.emit("".join(collected))


class OverlayWindow(QWidget):
    """Semi-transparent dark overlay with provider switching and profile hot-reload."""

    def __init__(self, config: dict[str, Any], base_dir: Path) -> None:
        super().__init__()
        self._config = config
        self._base_dir = base_dir
        self._providers: dict[str, dict[str, Any]] = dict(config.get("providers") or {})
        self._provider_profiles: dict[str, dict[str, Any]] = dict(
            config.get("provider_profiles") or {}
        )
        self._stt_profiles: dict[str, dict[str, Any]] = dict(
            config.get("stt_profiles") or {}
        )
        self._profiles_map: dict[str, str] = dict(
            config.get("profiles") or load_profiles(repo_profiles_dir=base_dir / "profiles")
        )
        self._timeout_sec = float(config.get("timeout_sec", 12))
        self._stealth_mode = bool(config.get("stealth_mode", True))
        self._opacity = max(0.0, min(1.0, float(config.get("opacity", DEFAULT_OPACITY))))
        self._font_size = max(
            MIN_FONT_SIZE,
            min(MAX_FONT_SIZE, int(config.get("font_size", DEFAULT_FONT_SIZE))),
        )
        self._click_through = bool(config.get("click_through", False))
        self._affinity_applied = False
        self._click_through_applied = False
        self._drag_offset: QPoint | None = None
        self._worker: QThread | None = None
        self._listener: AudioListenerWorker | None = None
        self._snip_overlay: SnipOverlay | None = None
        self._pre_capture_visible = True
        self._pre_capture_click_through = False
        self._restart_listener_on_stop = False
        self._transcript_lines: list[str] = []
        self._pending_prompt: str | None = None
        self._pending_chunks: list[str] = []
        self._current_session_id: str | None = None
        self._has_rendered_turns = False
        self._auto_answer_enabled = get_auth_pref(
            AUTO_ANSWER_PREF_KEY, "false"
        ).lower() in {"1", "true", "yes", "on"}
        self._auto_answer_delay_ms = _parse_auto_answer_delay_ms(config)

        self._init_window()
        self._build_ui()
        self._apply_styles()
        self._restore_window_geometry()

        self._auto_answer_timer = QTimer(self)
        self._auto_answer_timer.setSingleShot(True)
        self._auto_answer_timer.setInterval(self._auto_answer_delay_ms)
        self._auto_answer_timer.timeout.connect(self._on_auto_answer_timeout)

        self._geometry_save_timer = QTimer(self)
        self._geometry_save_timer.setSingleShot(True)
        self._geometry_save_timer.setInterval(600)
        self._geometry_save_timer.timeout.connect(self._persist_window_geometry)

        self._font_save_timer = QTimer(self)
        self._font_save_timer.setSingleShot(True)
        self._font_save_timer.setInterval(500)
        self._font_save_timer.timeout.connect(self._persist_font_size)

        self._token_store = TokenStore()
        self._reauth_dialog_open = False
        self._pro_remaining: int | None = None
        self._pro_quota: int | None = None
        self._entitlements_worker: EntitlementsWorker | None = None
        resolved_api_url = (
            os.environ.get("API_BASE_URL")
            or get_auth_pref(API_BASE_URL_KEY, "")
            or MANAGED_API_BASE_URL
        )
        self._api_client = InterVAssistantClient(
            token_store=self._token_store,
            api_base_url=resolved_api_url,
            byok_auto_answer_fn=self._run_local_byok_answer,
            timeout_sec=max(15.0, self._timeout_sec),
            parent=self,
        )
        self._api_client.reauth_required.connect(self._on_reauth_required)
        self._api_client.quota_exceeded.connect(self._on_quota_exceeded)
        self._refresh_mode_badge()
        if self._has_pro_auth():
            self._fetch_overlay_entitlements()

        self._hotkey_manager = HotkeyManager(parent=self)
        self._hotkey_manager.answer_last_triggered.connect(self.answer_last)
        self._hotkey_manager.toggle_listen_triggered.connect(self._on_toggle_listen)
        self._hotkey_manager.toggle_overlay_triggered.connect(self.toggle_visibility)
        self._hotkey_manager.toggle_click_through_triggered.connect(
            self.toggle_click_through
        )
        self._hotkey_manager.capture_screen_triggered.connect(
            self.capture_full_screen_and_answer
        )
        self._hotkey_manager.capture_region_triggered.connect(self.start_region_snip)
        self._hotkey_manager.new_session_triggered.connect(self._on_clear)
        self._hotkey_manager.scroll_up_triggered.connect(lambda: self.scroll_output(-120))
        self._hotkey_manager.scroll_down_triggered.connect(lambda: self.scroll_output(120))
        self._hotkey_manager.font_size_up_triggered.connect(lambda: self.adjust_font_size(1))
        self._hotkey_manager.font_size_down_triggered.connect(lambda: self.adjust_font_size(-1))
        self._hotkey_manager.move_up_triggered.connect(lambda: self.move_window_by(0, -40))
        self._hotkey_manager.move_down_triggered.connect(lambda: self.move_window_by(0, 40))
        self._hotkey_manager.move_left_triggered.connect(lambda: self.move_window_by(-40, 0))
        self._hotkey_manager.move_right_triggered.connect(lambda: self.move_window_by(40, 0))
        self._hotkey_manager.resize_wider_triggered.connect(lambda: self.resize_window_by(40, 0))
        self._hotkey_manager.resize_narrower_triggered.connect(lambda: self.resize_window_by(-40, 0))
        self._hotkey_manager.resize_taller_triggered.connect(lambda: self.resize_window_by(0, 40))
        self._hotkey_manager.resize_shorter_triggered.connect(lambda: self.resize_window_by(0, -40))
        self._hotkey_manager.error_occurred.connect(self._on_hotkey_error)
        self._hotkey_manager.start(self._config.get("hotkeys"))

    def _init_window(self) -> None:
        self.setWindowTitle("copilot-lite")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.resize(740, 370)
        self.setMinimumSize(460, 220)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        self._card = QFrame(self)
        self._card.setObjectName("card")
        outer.addWidget(self._card)

        layout = QVBoxLayout(self._card)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        # Professional single-row header bar
        self._header = QWidget(self._card)
        self._header.setObjectName("header")
        header_layout = QHBoxLayout(self._header)
        header_layout.setContentsMargins(4, 2, 2, 4)
        header_layout.setSpacing(6)

        # Left group: live status dot, compact title, GHOST badge, muted status
        self._status_dot = QLabel(self._header)
        self._status_dot.setObjectName("statusDot")
        self._status_dot.setFixedSize(8, 8)
        self._status_dot.setProperty("state", "idle")
        header_layout.addWidget(self._status_dot)

        self._title_label = QLabel("copilot-lite", self._header)
        self._title_label.setObjectName("titleLabel")
        header_layout.addWidget(self._title_label)

        self._ghost_badge = QLabel("GHOST", self._header)
        self._ghost_badge.setObjectName("ghostBadge")
        self._ghost_badge.setVisible(self._click_through)
        self._ghost_badge.setToolTip("Click-through mode active (Ctrl+Shift+G to toggle)")
        header_layout.addWidget(self._ghost_badge)

        self._mode_badge = QLabel("BYOK", self._header)
        self._mode_badge.setObjectName("modeBadge")
        self._mode_badge.setProperty("mode", "byok")
        self._mode_badge.setToolTip("Active Auto-Answer mode")
        header_layout.addWidget(self._mode_badge)

        self._status_label = QLabel("Ready", self._header)
        self._status_label.setObjectName("statusLabel")
        header_layout.addWidget(self._status_label, stretch=1)

        # Center group: compact dark pill dropdowns for Prompt, LLM, and STT profiles
        self._profile_combo = QComboBox(self._header)
        self._profile_combo.setObjectName("profileCombo")
        self._profile_combo.setToolTip("Prompt profile (profiles.json)")
        profile_names = list(self._profiles_map.keys())
        self._profile_combo.addItems(profile_names)
        active_profile = str(self._config.get("active_profile") or "")
        if active_profile in profile_names:
            self._profile_combo.setCurrentText(active_profile)
        self._profile_combo.currentTextChanged.connect(self._on_profile_changed)
        header_layout.addWidget(self._profile_combo)

        self._provider_combo = QComboBox(self._header)
        self._provider_combo.setObjectName("providerCombo")
        self._provider_combo.setToolTip("LLM provider profile")
        prov_prof_names = list(self._provider_profiles.keys()) or list(self._providers.keys())
        self._provider_combo.addItems(prov_prof_names)
        active_prov_prof = str(
            self._config.get("active_provider_profile")
            or self._config.get("active_provider")
            or ""
        )
        if active_prov_prof in prov_prof_names:
            self._provider_combo.setCurrentText(active_prov_prof)
        self._provider_combo.currentTextChanged.connect(self._on_provider_changed)
        header_layout.addWidget(self._provider_combo)

        self._stt_combo = QComboBox(self._header)
        self._stt_combo.setObjectName("sttCombo")
        self._stt_combo.setToolTip("STT audio profile")
        stt_prof_names = list(self._stt_profiles.keys())
        self._stt_combo.addItems(stt_prof_names)
        active_stt_prof = str(self._config.get("active_stt_profile") or "")
        if active_stt_prof in stt_prof_names:
            self._stt_combo.setCurrentText(active_stt_prof)
        self._stt_combo.currentTextChanged.connect(self._on_stt_profile_changed)
        header_layout.addWidget(self._stt_combo)

        # Right group: uniform 28x28 square icon-style action buttons
        self._listen_btn = QPushButton("●", self._header)
        self._listen_btn.setObjectName("listenBtn")
        self._listen_btn.setFixedSize(28, 28)
        self._listen_btn.setProperty("listening", False)
        self._listen_btn.setToolTip("Listen / Stop (Ctrl+Shift+L)")
        self._listen_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._listen_btn.clicked.connect(self._on_toggle_listen)
        header_layout.addWidget(self._listen_btn)

        self._answer_last_btn = QPushButton("↵", self._header)
        self._answer_last_btn.setObjectName("answerIconBtn")
        self._answer_last_btn.setFixedSize(28, 28)
        self._answer_last_btn.setToolTip("Answer Last transcript (Ctrl+Shift+Space)")
        self._answer_last_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._answer_last_btn.clicked.connect(self._on_answer_last)
        header_layout.addWidget(self._answer_last_btn)

        self._auto_answer_btn = QPushButton("Auto", self._header)
        self._auto_answer_btn.setObjectName("autoBtn")
        self._auto_answer_btn.setCheckable(True)
        self._auto_answer_btn.setChecked(self._auto_answer_enabled)
        self._auto_answer_btn.setFixedHeight(28)
        self._auto_answer_btn.setToolTip(self._auto_answer_tooltip())
        self._auto_answer_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._auto_answer_btn.toggled.connect(self._on_auto_answer_toggled)
        header_layout.addWidget(self._auto_answer_btn)

        self._snap_btn = QPushButton("Snap", self._header)
        self._snap_btn.setObjectName("snapBtn")
        self._snap_btn.setFixedHeight(28)
        self._snap_btn.setToolTip(
            "Capture Region (Ctrl+Shift+R) | Full Screen (Ctrl+Shift+S)"
        )
        self._snap_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._snap_btn.clicked.connect(self.start_region_snip)
        header_layout.addWidget(self._snap_btn)

        self._clear_btn = QPushButton("+", self._header)
        self._clear_btn.setObjectName("iconBtn")
        self._clear_btn.setFixedSize(28, 28)
        self._clear_btn.setToolTip("New Session / Clear view (Ctrl+Shift+N)")
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.clicked.connect(self._on_clear)
        header_layout.addWidget(self._clear_btn)

        self._history_btn = QPushButton("◷", self._header)
        self._history_btn.setObjectName("iconBtn")
        self._history_btn.setFixedSize(28, 28)
        self._history_btn.setToolTip("Interview History")
        self._history_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._history_btn.clicked.connect(self._open_history)
        header_layout.addWidget(self._history_btn)

        self._ghost_btn = QPushButton("Ghost", self._header)
        self._ghost_btn.setObjectName("ghostBtn")
        self._ghost_btn.setCheckable(True)
        self._ghost_btn.setChecked(self._click_through)
        self._ghost_btn.setFixedHeight(28)
        self._ghost_btn.setToolTip("Toggle Click-Through / Ghost Mode (Ctrl+Shift+G)")
        self._ghost_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ghost_btn.toggled.connect(lambda checked: self.set_click_through(checked, persist=True))
        header_layout.addWidget(self._ghost_btn)

        self._settings_btn = QPushButton("⚙", self._header)
        self._settings_btn.setObjectName("iconBtn")
        self._settings_btn.setFixedSize(28, 28)
        self._settings_btn.setToolTip("Settings")
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.clicked.connect(lambda: self._open_settings(initial_tab=0))
        header_layout.addWidget(self._settings_btn)

        self._close_btn = QPushButton("×", self._header)
        self._close_btn.setObjectName("closeBtn")
        self._close_btn.setFixedSize(28, 28)
        self._close_btn.setToolTip("Close")
        self._close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._close_btn.clicked.connect(self.close)
        header_layout.addWidget(self._close_btn)

        layout.addWidget(self._header)

        # Compact live transcript strip
        self._transcript_label = QLabel("Transcript: idle", self._card)
        self._transcript_label.setObjectName("transcriptLabel")
        self._transcript_label.setWordWrap(True)
        self._transcript_label.setMaximumHeight(40)
        self._transcript_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        layout.addWidget(self._transcript_label)

        # Read-only scrollable streaming output area with subtle text drop shadow
        self._output = QTextEdit(self._card)
        self._output.setObjectName("outputBox")
        self._output.setReadOnly(True)
        self._output.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._output.setPlaceholderText("Responses stream here...")

        self._output_shadow = QGraphicsDropShadowEffect(self._output.viewport())
        self._output_shadow.setBlurRadius(6)
        self._output_shadow.setOffset(0, 1)
        self._output_shadow.setColor(QColor(0, 0, 0, 220))
        self._output.viewport().setGraphicsEffect(self._output_shadow)

        layout.addWidget(self._output, stretch=1)

        # Input bar
        input_row = QHBoxLayout()
        input_row.setContentsMargins(0, 0, 0, 0)
        input_row.setSpacing(6)

        self._input = QLineEdit(self._card)
        self._input.setObjectName("inputBox")
        self._input.setPlaceholderText("Ask a question... (Enter to send)")
        self._input.returnPressed.connect(self._on_ask)
        input_row.addWidget(self._input, stretch=1)

        self._ask_btn = QPushButton("Ask", self._card)
        self._ask_btn.setObjectName("askBtn")
        self._ask_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ask_btn.clicked.connect(self._on_ask)
        input_row.addWidget(self._ask_btn)

        self._grip = QSizeGrip(self._card)
        self._grip.setFixedSize(12, 12)
        input_row.addWidget(
            self._grip,
            alignment=Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom,
        )

        layout.addLayout(input_row)

    def _apply_styles(self) -> None:
        alpha = max(0, min(255, int(round(self._opacity * 255))))
        text_alpha = max(0, min(225, int(round(self._opacity * 210))))
        card_border_alpha = max(0, min(72, int(round(self._opacity * 72))))
        inner_border_alpha = max(0, min(52, int(round(self._opacity * 52))))
        # Keep subtle translucent pill backing only on individual controls/buttons.
        control_alpha = max(95, min(225, int(round(95 + self._opacity * 125))))

        text_bg = f"rgba(15, 23, 42, {text_alpha})"
        transcript_bg = f"rgba(15, 23, 42, {text_alpha})"

        if hasattr(self, "_output_shadow"):
            if self._opacity < 0.35:
                self._output_shadow.setBlurRadius(8)
                self._output_shadow.setOffset(0, 1)
                self._output_shadow.setColor(QColor(0, 0, 0, 245))
            else:
                self._output_shadow.setBlurRadius(6)
                self._output_shadow.setOffset(0, 1)
                self._output_shadow.setColor(QColor(0, 0, 0, 200))

        self.setStyleSheet(
            f"""
            QFrame#card {{
                background-color: rgba(15, 23, 42, {alpha});
                border: 1px solid rgba(148, 163, 184, {card_border_alpha});
                border-radius: 12px;
            }}
            QLabel#statusDot {{
                border-radius: 4px;
                background-color: #22C55E;
            }}
            QLabel#statusDot[state="listening"] {{
                background-color: #EF4444;
            }}
            QLabel#statusDot[state="busy"] {{
                background-color: #F59E0B;
            }}
            QLabel#titleLabel {{
                color: #F8FAFC;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 12px;
                font-weight: 700;
            }}
            QLabel#ghostBadge {{
                background-color: rgba(139, 92, 246, 220);
                color: #F8FAFC;
                border: 1px solid rgba(196, 181, 253, 160);
                border-radius: 6px;
                padding: 1px 6px;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 9px;
                font-weight: 700;
                letter-spacing: 0.5px;
            }}
            QLabel#modeBadge {{
                background-color: rgba(51, 65, 85, 210);
                color: #CBD5E1;
                border: 1px solid rgba(148, 163, 184, 90);
                border-radius: 6px;
                padding: 1px 6px;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 9px;
                font-weight: 700;
                letter-spacing: 0.3px;
            }}
            QLabel#modeBadge[mode="pro"] {{
                background-color: rgba(13, 148, 136, 215);
                color: #F8FAFC;
                border: 1px solid rgba(94, 234, 212, 165);
            }}
            QLabel#modeBadge[mode="warn"] {{
                background-color: rgba(180, 83, 9, 220);
                color: #FEF3C7;
                border: 1px solid rgba(251, 191, 36, 165);
            }}
            QLabel#statusLabel {{
                color: #CBD5E1;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 11px;
                padding-left: 2px;
            }}
            QComboBox#profileCombo, QComboBox#providerCombo, QComboBox#sttCombo {{
                background-color: rgba(30, 41, 59, {control_alpha});
                color: #F1F5F9;
                border: 1px solid rgba(148, 163, 184, 70);
                border-radius: 12px;
                padding: 3px 9px;
                font-size: 11px;
                font-weight: 600;
                min-width: 72px;
                max-width: 132px;
            }}
            QComboBox#profileCombo:hover, QComboBox#providerCombo:hover, QComboBox#sttCombo:hover {{
                background-color: rgba(51, 65, 85, 235);
                border: 1px solid rgba(148, 163, 184, 130);
            }}
            QComboBox#profileCombo::drop-down, QComboBox#providerCombo::drop-down, QComboBox#sttCombo::drop-down {{
                border: none;
                width: 14px;
            }}
            QComboBox#profileCombo QAbstractItemView, QComboBox#providerCombo QAbstractItemView, QComboBox#sttCombo QAbstractItemView {{
                background-color: #0F172A;
                color: #F8FAFC;
                selection-background-color: #2563EB;
                border: 1px solid rgba(148, 163, 184, 90);
            }}
            QPushButton#listenBtn, QPushButton#answerIconBtn, QPushButton#autoBtn, QPushButton#snapBtn, QPushButton#iconBtn, QPushButton#ghostBtn, QPushButton#closeBtn {{
                background-color: rgba(30, 41, 59, {control_alpha});
                color: #E2E8F0;
                border: 1px solid rgba(148, 163, 184, 58);
                border-radius: 7px;
                padding: 0px;
                font-size: 13px;
                font-weight: 600;
            }}
            QPushButton#autoBtn {{
                padding: 0px 8px;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 10px;
                font-weight: 700;
            }}
            QPushButton#autoBtn:hover {{
                background-color: rgba(15, 118, 110, 210);
                color: #FFFFFF;
                border: 1px solid rgba(94, 234, 212, 160);
            }}
            QPushButton#autoBtn:checked {{
                background-color: rgba(13, 148, 136, 225);
                color: #FFFFFF;
                border: 1px solid rgba(94, 234, 212, 195);
            }}
            QPushButton#snapBtn {{
                padding: 0px 8px;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 10px;
                font-weight: 700;
                color: #7DD3FC;
                border: 1px solid rgba(56, 189, 248, 110);
            }}
            QPushButton#snapBtn:hover {{
                background-color: rgba(14, 116, 144, 220);
                color: #FFFFFF;
                border: 1px solid rgba(125, 211, 252, 180);
            }}
            QPushButton#snapBtn:disabled {{
                color: rgba(125, 211, 252, 95);
            }}
            QPushButton#ghostBtn {{
                padding: 0px 8px;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 10px;
                font-weight: 700;
            }}
            QPushButton#ghostBtn:hover {{
                background-color: rgba(76, 56, 130, 230);
                color: #FFFFFF;
                border: 1px solid rgba(196, 181, 253, 150);
            }}
            QPushButton#ghostBtn:checked {{
                background-color: rgba(139, 92, 246, 230);
                color: #FFFFFF;
                border: 1px solid rgba(196, 181, 253, 190);
            }}
            QPushButton#listenBtn {{
                color: #4ADE80;
                font-size: 12px;
            }}
            QPushButton#listenBtn:hover, QPushButton#iconBtn:hover {{
                background-color: rgba(51, 65, 85, 235);
                color: #FFFFFF;
                border: 1px solid rgba(148, 163, 184, 130);
            }}
            QPushButton#listenBtn[listening="true"] {{
                background-color: rgba(220, 38, 38, 225);
                color: #FFFFFF;
                border: 1px solid rgba(252, 165, 165, 150);
            }}
            QPushButton#listenBtn[listening="true"]:hover {{
                background-color: rgba(239, 68, 68, 245);
            }}
            QPushButton#answerIconBtn {{
                background-color: rgba(16, 185, 129, 200);
                color: #FFFFFF;
                border: 1px solid rgba(110, 231, 183, 110);
            }}
            QPushButton#answerIconBtn:hover {{
                background-color: rgba(5, 150, 105, 240);
            }}
            QPushButton#answerIconBtn:disabled {{
                background-color: rgba(16, 185, 129, 75);
                color: rgba(255, 255, 255, 130);
            }}
            QPushButton#closeBtn:hover {{
                background-color: rgba(220, 38, 38, 230);
                color: #FFFFFF;
                border: 1px solid rgba(252, 165, 165, 140);
            }}
            QLabel#transcriptLabel {{
                background-color: {transcript_bg};
                color: #F1F5F9;
                border: 1px solid rgba(148, 163, 184, {inner_border_alpha});
                border-radius: 6px;
                padding: 4px 8px;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 11px;
                font-weight: 500;
            }}
            QTextEdit#outputBox {{
                background-color: {text_bg};
                color: #F8FAFC;
                border: 1px solid rgba(148, 163, 184, {inner_border_alpha});
                border-radius: 8px;
                padding: 8px;
                font-family: "Cascadia Code", "Consolas", monospace;
                font-size: {self._font_size}pt;
                font-weight: 500;
                selection-background-color: #2563EB;
            }}
            QLineEdit#inputBox {{
                background-color: rgba(15, 23, 42, {control_alpha});
                color: #F8FAFC;
                border: 1px solid rgba(148, 163, 184, 64);
                border-radius: 7px;
                padding: 5px 9px;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 12px;
            }}
            QLineEdit#inputBox:focus {{
                border: 1px solid rgba(96, 165, 250, 210);
            }}
            QPushButton#askBtn {{
                background-color: rgba(37, 99, 235, 230);
                color: #FFFFFF;
                border: none;
                border-radius: 7px;
                padding: 5px 15px;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 12px;
                font-weight: 600;
            }}
            QPushButton#askBtn:hover {{
                background-color: rgba(59, 130, 246, 245);
            }}
            QPushButton#askBtn:disabled {{
                background-color: rgba(37, 99, 235, 90);
                color: rgba(255, 255, 255, 140);
            }}
            """
        )

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._stealth_mode and not self._affinity_applied:
            self._affinity_applied = True
            ok, detail = apply_capture_exclusion(int(self.winId()))
            if ok:
                self._status_label.setText("Stealth ON")
            elif detail != "non-windows":
                self._status_label.setText("Stealth failed")
                print(f"[copilot-lite] {detail}", file=sys.stderr)
        if not self._click_through_applied:
            self._click_through_applied = True
            if self._click_through:
                self.set_click_through(True, persist=False)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            header_rect = QRect(self._header.mapTo(self, QPoint(0, 0)), self._header.size())
            if header_rect.contains(pos):
                self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
        super().mouseReleaseEvent(event)

    def _load_active_profile(self) -> str:
        """Hot-reload the active profile prompt from profiles.json on every request."""
        profiles = load_profiles(repo_profiles_dir=self._base_dir / "profiles")
        self._profiles_map = profiles
        active_name = self._profile_combo.currentText().strip() or str(
            self._config.get("active_profile") or ""
        )
        prompt = profiles.get(active_name)
        if prompt is None:
            if profiles:
                fallback_name = next(iter(profiles.keys()))
                prompt = profiles[fallback_name]
            else:
                raise LLMClientError("No prompt profiles configured.")
        if not prompt.strip():
            raise LLMClientError(f"Profile '{active_name}' has an empty prompt.")
        return prompt.strip()

    def _on_profile_changed(self, name: str) -> None:
        if not name:
            return
        self._config["active_profile"] = name
        self._config["active_profile_prompt"] = self._profiles_map.get(name, "")
        try:
            set_active_profile(name)
        except OSError as exc:
            print(f"[copilot-lite] Failed to persist active_profile: {exc}", file=sys.stderr)
        self._status_label.setText(f"Profile: {name}")

    def _on_provider_changed(self, name: str) -> None:
        if not name:
            return
        if name in self._provider_profiles:
            self._config["active_provider_profile"] = name
            self._config["active_provider_cfg"] = dict(self._provider_profiles[name])
            try:
                update_settings_fields({"active_provider_profile": name})
            except OSError as exc:
                print(f"[copilot-lite] Failed to persist active_provider_profile: {exc}", file=sys.stderr)
            self._status_label.setText(f"LLM: {name}")
        else:
            self._config["active_provider"] = name
            self._status_label.setText(f"Provider: {name}")

    def _on_stt_profile_changed(self, name: str) -> None:
        if not name or name not in self._stt_profiles:
            return
        self._config["active_stt_profile"] = name
        scfg = self._stt_profiles[name]
        max_lines = int((self._config.get("stt") or {}).get("max_transcript_lines", 5))
        self._config["stt"] = {
            "active_stt": scfg.get("provider", "deepgram"),
            "deepgram": {
                "api_key": scfg.get("api_key", ""),
                "endpoint": scfg.get("endpoint", "wss://api.deepgram.com/v1/listen"),
                "model": scfg.get("model", "nova-3"),
                "language": scfg.get("language", "en"),
            },
            "max_transcript_lines": max_lines,
            "auto_answer_delay_ms": self._auto_answer_delay_ms,
        }
        try:
            update_settings_fields({"active_stt_profile": name})
        except OSError as exc:
            print(f"[copilot-lite] Failed to persist active_stt_profile: {exc}", file=sys.stderr)

        if self._listener is not None and self._listener.isRunning():
            self._restart_listener_on_stop = True
            self._listen_btn.setEnabled(False)
            self._status_label.setText("Restarting STT...")
            self._listener.request_stop()
        else:
            self._status_label.setText(f"STT: {name}")

    def _set_busy(self, busy: bool) -> None:
        self._ask_btn.setEnabled(not busy)
        self._answer_last_btn.setEnabled(not busy)
        self._snap_btn.setEnabled(not busy)
        self._provider_combo.setEnabled(not busy)

    def _set_status_dot(self, state: str) -> None:
        self._status_dot.setProperty("state", state)
        self._status_dot.style().unpolish(self._status_dot)
        self._status_dot.style().polish(self._status_dot)

    def _set_listen_button_state(self, listening: bool) -> None:
        self._listen_btn.setText("■" if listening else "●")
        self._listen_btn.setProperty("listening", listening)
        self._listen_btn.style().unpolish(self._listen_btn)
        self._listen_btn.style().polish(self._listen_btn)
        self._set_status_dot("listening" if listening else "idle")

    def set_click_through(self, enabled: bool, persist: bool = True) -> None:
        """Enable or disable true Windows WS_EX_TRANSPARENT click-through mode."""
        self._click_through = bool(enabled)
        self._config["click_through"] = self._click_through
        self._ghost_badge.setVisible(self._click_through)
        self._ghost_btn.blockSignals(True)
        self._ghost_btn.setChecked(self._click_through)
        self._ghost_btn.blockSignals(False)

        hwnd = int(self.winId())
        ok, detail = apply_window_click_through(hwnd, self._click_through)
        if not ok and detail != "non-windows":
            print(f"[copilot-lite] Click-through error: {detail}", file=sys.stderr)
            self._status_label.setText("Ghost error")
        else:
            self._status_label.setText("Ghost ON" if self._click_through else "Ghost OFF")

        # Keep WDA_EXCLUDEFROMCAPTURE stealth mode intact when toggling WS_EX_TRANSPARENT.
        if self._stealth_mode:
            set_capture_exclusion(hwnd, True)

        if persist:
            try:
                update_settings_fields({"click_through": self._click_through})
            except OSError as exc:
                print(f"[copilot-lite] Failed to persist click_through: {exc}", file=sys.stderr)

    def toggle_click_through(self) -> None:
        """Toggle click-through (Ghost) mode without stealing window focus."""
        self.set_click_through(not self._click_through, persist=True)

    def _open_history(self) -> None:
        dialog = HistoryDialog(stealth_mode=self._stealth_mode, parent=self)
        dialog.session_selected.connect(self._on_session_loaded)
        dialog.exec()

    def _on_session_loaded(self, session: dict[str, Any]) -> None:
        """Render a previously saved session into the overlay for review."""
        self._stop_worker()
        self._pending_prompt = None
        self._pending_chunks.clear()
        self._set_busy(False)

        self._output.clear()
        self._has_rendered_turns = False
        self._current_session_id = str(session.get("id") or "") or None

        entries = session.get("entries") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            question = str(entry.get("question") or "")
            answer = str(entry.get("answer") or "")
            timestamp = str(entry.get("timestamp") or "")
            status = str(entry.get("status") or "ok")
            self._append_turn_header(question, iso_ts=timestamp, is_error=(status == "error"))
            self._append_stream_text(answer, is_error=(status == "error"))

        vbar = self._output.verticalScrollBar()
        vbar.setValue(vbar.maximum())
        profile = str(session.get("profile") or "")
        self._status_label.setText(f"Loaded {len(entries)} ({profile})" if profile else f"Loaded {len(entries)}")

    def _open_settings(
        self,
        initial_tab: int = 0,
        open_account_panel: bool = False,
    ) -> None:
        dialog = SettingsDialog(
            base_dir=self._base_dir,
            parent=self,
            token_store=self._token_store,
            api_client=self._api_client,
            initial_tab=initial_tab,
            open_account_panel=open_account_panel,
        )
        dialog.settings_saved.connect(self._on_settings_saved)
        dialog.auth_changed.connect(self._on_auth_changed)
        dialog.entitlements_updated.connect(self._on_overlay_entitlements_loaded)
        dialog.exec()

    def _refresh_mode_badge(self) -> None:
        if not hasattr(self, "_mode_badge"):
            return
        mode = self._token_store.get_mode()
        signed_in = self._has_pro_auth()
        text = format_mode_badge(mode, remaining=self._pro_remaining, signed_in=signed_in)
        self._mode_badge.setText(text)
        if mode != "pro":
            state = "byok"
            tip = "BYOK (Local Keys) — requests go directly via llm_client.py"
        elif not signed_in or (self._pro_remaining is not None and self._pro_remaining <= 0):
            state = "warn"
            tip = (
                "Pro Account — Quota reached — Upgrade or switch to BYOK"
                if signed_in
                else "Pro Account — sign in required"
            )
        else:
            state = "pro"
            tip = f"Pro Account (Managed) — {self._api_client.api_base_url}"
        self._mode_badge.setProperty("mode", state)
        self._mode_badge.setToolTip(tip)
        self._mode_badge.style().unpolish(self._mode_badge)
        self._mode_badge.style().polish(self._mode_badge)

    def _fetch_overlay_entitlements(self) -> None:
        if not self._has_pro_auth():
            self._pro_remaining = None
            self._pro_quota = None
            self._refresh_mode_badge()
            return
        if self._entitlements_worker is not None and self._entitlements_worker.isRunning():
            return
        worker = EntitlementsWorker(self._api_client, parent=self)
        worker.loaded.connect(self._on_overlay_entitlements_loaded)
        worker.failed.connect(self._on_overlay_entitlements_failed)
        worker.auth_expired.connect(self._on_overlay_entitlements_auth_expired)
        self._entitlements_worker = worker
        worker.start()

    def _cleanup_overlay_entitlements_worker(self) -> None:
        worker = self._entitlements_worker
        self._entitlements_worker = None
        if worker is not None:
            worker.deleteLater()

    def _on_overlay_entitlements_loaded(self, data: dict[str, Any]) -> None:
        self._cleanup_overlay_entitlements_worker()
        remaining, quota = compute_quota_counts(data)
        self._pro_remaining = remaining
        self._pro_quota = quota
        self._refresh_mode_badge()

    def _on_overlay_entitlements_failed(self, _message: str) -> None:
        self._cleanup_overlay_entitlements_worker()
        self._refresh_mode_badge()

    def _on_overlay_entitlements_auth_expired(self, message: str) -> None:
        self._cleanup_overlay_entitlements_worker()
        self._pro_remaining = None
        self._pro_quota = None
        self._refresh_mode_badge()
        self._on_reauth_required(message or "Session expired — please sign in again")

    def _on_pro_usage_updated(self, result: dict[str, Any]) -> None:
        remaining = result.get("remaining")
        if remaining is not None:
            try:
                self._pro_remaining = max(0, int(remaining))
            except (TypeError, ValueError):
                pass
        elif self._pro_remaining is not None and self._pro_remaining > 0:
            self._pro_remaining -= 1
        self._refresh_mode_badge()

    def _on_auth_changed(self) -> None:
        resolved_api_url = (
            get_auth_pref(API_BASE_URL_KEY, "")
            or os.environ.get("API_BASE_URL")
            or MANAGED_API_BASE_URL
        )
        self._api_client.configure(
            api_base_url=resolved_api_url,
            auth_base_url=get_auth_pref(AUTH_BASE_URL_KEY, ""),
            timeout_sec=max(15.0, self._timeout_sec),
        )
        if not self._has_pro_auth():
            self._pro_remaining = None
            self._pro_quota = None
            if self._auto_answer_enabled:
                self._set_auto_answer_enabled(False, persist=True)
            self._status_label.setText(
                "BYOK" if self._token_store.get_mode() != "pro" else "Sign in required"
            )
        else:
            self._status_label.setText("Signed in (Pro)")
            self._fetch_overlay_entitlements()
        self._refresh_mode_badge()

    def _on_settings_saved(self, new_config: dict[str, Any]) -> None:
        old_stt = self._config.get("stt")
        old_hotkeys = self._config.get("hotkeys")
        old_stealth = self._stealth_mode
        old_opacity = self._opacity
        old_font_size = self._font_size
        old_click_through = self._click_through

        self._config = new_config
        self._providers = dict(new_config.get("providers") or {})
        self._provider_profiles = dict(new_config.get("provider_profiles") or {})
        self._stt_profiles = dict(new_config.get("stt_profiles") or {})
        self._profiles_map = dict(
            new_config.get("profiles") or load_profiles(repo_profiles_dir=self._base_dir / "profiles")
        )
        self._timeout_sec = float(new_config.get("timeout_sec", 12))
        self._api_client.configure(
            api_base_url=(
                get_auth_pref(API_BASE_URL_KEY, "")
                or os.environ.get("API_BASE_URL")
                or MANAGED_API_BASE_URL
            ),
            auth_base_url=get_auth_pref(AUTH_BASE_URL_KEY, ""),
            timeout_sec=max(15.0, self._timeout_sec),
        )
        self._stealth_mode = bool(new_config.get("stealth_mode", True))
        self._opacity = max(0.0, min(1.0, float(new_config.get("opacity", DEFAULT_OPACITY))))
        new_font_size = max(
            MIN_FONT_SIZE,
            min(MAX_FONT_SIZE, int(new_config.get("font_size", DEFAULT_FONT_SIZE))),
        )
        new_click_through = bool(new_config.get("click_through", False))

        # Hot-apply translucent glass opacity and font size if changed.
        if self._opacity != old_opacity or new_font_size != old_font_size:
            if new_font_size != old_font_size:
                self.set_font_size(new_font_size, persist=False)
            else:
                self._apply_styles()

        if new_click_through != old_click_through:
            self.set_click_through(new_click_through, persist=False)

        # Refresh profile dropdown without emitting spurious change events.
        profile_names = list(self._profiles_map.keys())
        active_profile = str(new_config.get("active_profile") or "")
        self._profile_combo.blockSignals(True)
        self._profile_combo.clear()
        self._profile_combo.addItems(profile_names)
        if active_profile in profile_names:
            self._profile_combo.setCurrentText(active_profile)
        elif profile_names:
            self._profile_combo.setCurrentIndex(0)
        self._profile_combo.blockSignals(False)

        # Refresh LLM profile dropdown without emitting spurious change events.
        prov_prof_names = list(self._provider_profiles.keys()) or list(self._providers.keys())
        active_prov_prof = str(
            new_config.get("active_provider_profile")
            or new_config.get("active_provider")
            or ""
        )
        self._provider_combo.blockSignals(True)
        self._provider_combo.clear()
        self._provider_combo.addItems(prov_prof_names)
        if active_prov_prof in prov_prof_names:
            self._provider_combo.setCurrentText(active_prov_prof)
        elif prov_prof_names:
            self._provider_combo.setCurrentIndex(0)
        self._provider_combo.blockSignals(False)

        # Refresh STT profile dropdown without emitting spurious change events.
        stt_prof_names = list(self._stt_profiles.keys())
        active_stt_prof = str(new_config.get("active_stt_profile") or "")
        self._stt_combo.blockSignals(True)
        self._stt_combo.clear()
        self._stt_combo.addItems(stt_prof_names)
        if active_stt_prof in stt_prof_names:
            self._stt_combo.setCurrentText(active_stt_prof)
        elif stt_prof_names:
            self._stt_combo.setCurrentIndex(0)
        self._stt_combo.blockSignals(False)

        # Hot-apply stealth mode on Windows.
        if self._stealth_mode != old_stealth:
            ok, detail = set_capture_exclusion(int(self.winId()), self._stealth_mode)
            if not ok and detail != "non-windows":
                print(f"[copilot-lite] {detail}", file=sys.stderr)

        # Hot-reload global hotkeys if bindings changed.
        new_hotkeys = new_config.get("hotkeys")
        if new_hotkeys != old_hotkeys:
            self._hotkey_manager.reload(new_hotkeys or {})

        # Restart listener gracefully if currently active and STT settings changed.
        new_stt = new_config.get("stt")
        self._auto_answer_delay_ms = _parse_auto_answer_delay_ms(new_config)
        self._auto_answer_timer.setInterval(self._auto_answer_delay_ms)
        self._auto_answer_btn.setToolTip(self._auto_answer_tooltip())
        if (
            self._listener is not None
            and self._listener.isRunning()
            and new_stt != old_stt
        ):
            self._restart_listener_on_stop = True
            self._listen_btn.setEnabled(False)
            self._status_label.setText("Restarting STT...")
            self._listener.request_stop()
            return

        if sys.platform == "win32" and self._stealth_mode != old_stealth:
            self._status_label.setText("Stealth ON" if self._stealth_mode else "Stealth OFF")
        elif self._has_pro_auth():
            self._status_label.setText("Settings saved (Pro)")
        elif self._token_store.get_mode() == "pro":
            self._status_label.setText("Settings saved (Sign in required)")
        else:
            self._status_label.setText("Settings saved")

    def _has_pro_auth(self) -> bool:
        """Return True when Pro mode is active and a JWT or refresh session token exists."""
        if self._token_store.get_mode() != "pro":
            return False
        try:
            return bool(self._token_store.get_jwt() or self._token_store.get_session_token())
        except Exception as exc:
            print(f"[copilot-lite] Failed to read Pro auth tokens: {exc}", file=sys.stderr)
            return False

    def _set_auto_answer_enabled(self, enabled: bool, persist: bool = True) -> None:
        self._auto_answer_enabled = bool(enabled)
        self._auto_answer_btn.blockSignals(True)
        self._auto_answer_btn.setChecked(self._auto_answer_enabled)
        self._auto_answer_btn.blockSignals(False)
        self._auto_answer_btn.setToolTip(self._auto_answer_tooltip())
        if not self._auto_answer_enabled:
            self._auto_answer_timer.stop()
        if persist:
            set_auth_pref(
                AUTO_ANSWER_PREF_KEY,
                "true" if self._auto_answer_enabled else "false",
            )

    def _auto_answer_tooltip(self) -> str:
        delay_s = self._auto_answer_delay_ms / 1000.0
        state = "ON" if self._auto_answer_enabled else "OFF"
        return (
            f"Auto-Answer on silence ({state}, {delay_s:g}s pause). "
            "Requires Pro / Free Trial sign-in. "
            "Set stt.auto_answer_delay_ms in settings.json to customize."
        )

    def _on_auto_answer_toggled(self, checked: bool) -> None:
        if checked and not self._has_pro_auth():
            self._set_auto_answer_enabled(False, persist=True)
            self._status_label.setText("Sign in to enable Auto")
            self._open_settings(open_account_panel=True)
            return
        if checked and self._pro_remaining is not None and self._pro_remaining <= 0:
            self._set_auto_answer_enabled(False, persist=True)
            self._status_label.setText("Quota reached — Upgrade or switch to BYOK")
            self._refresh_mode_badge()
            return
        self._set_auto_answer_enabled(bool(checked), persist=True)
        if not self._auto_answer_enabled:
            self._status_label.setText("Auto-Answer OFF")
        else:
            delay_s = self._auto_answer_delay_ms / 1000.0
            self._status_label.setText(f"Auto-Answer ON ({delay_s:g}s)")

    def _is_worker_busy(self) -> bool:
        return self._worker is not None and self._worker.isRunning()

    def _schedule_auto_answer(self) -> None:
        if not self._auto_answer_enabled:
            return
        if self._listener is None or not self._listener.isRunning():
            return
        if self._is_worker_busy():
            return
        self._auto_answer_timer.start(self._auto_answer_delay_ms)

    def _on_auto_answer_timeout(self) -> None:
        if not self._auto_answer_enabled:
            return
        if self._listener is None or not self._listener.isRunning():
            return
        if self._is_worker_busy():
            return
        transcript = " ".join(self._transcript_lines).strip()
        if not transcript:
            return
        if len(transcript) < MIN_AUTO_ANSWER_CHARS and len(transcript.split()) < MIN_AUTO_ANSWER_WORDS:
            return
        self.answer_last()

    def _on_toggle_listen(self) -> None:
        if self._listener is not None and self._listener.isRunning():
            self._auto_answer_timer.stop()
            self._restart_listener_on_stop = False
            self._listen_btn.setEnabled(False)
            self._status_label.setText("Stopping...")
            self._listener.request_stop()
            return

        self._start_listener()

    def _start_listener(self) -> None:
        stt_cfg = self._config.get("stt")
        if not isinstance(stt_cfg, dict):
            self._status_label.setText("STT config missing")
            self._transcript_label.setText("Transcript error: missing 'stt' section in settings.json")
            return

        listener = AudioListenerWorker(stt_config=stt_cfg, parent=self)
        listener.interim_received.connect(self._on_interim_transcript)
        listener.final_received.connect(self._on_final_transcript)
        listener.transcript_updated.connect(self._on_transcript_updated)
        listener.status_changed.connect(self._on_listener_status)
        listener.error_occurred.connect(self._on_listener_error)
        listener.listening_stopped.connect(self._on_listening_stopped)

        self._listener = listener
        self._set_listen_button_state(True)
        self._transcript_label.setText("Listening for system audio...")
        listener.start()

    def _on_interim_transcript(self, text: str) -> None:
        if text:
            self._transcript_label.setText(f"… {text}")
            if (
                self._auto_answer_enabled
                and self._auto_answer_timer.isActive()
                and not self._is_worker_busy()
            ):
                self._auto_answer_timer.start(self._auto_answer_delay_ms)

    def _on_final_transcript(self, sentence: str) -> None:
        if sentence:
            self._transcript_label.setText(sentence)
            self._schedule_auto_answer()

    def _on_transcript_updated(self, lines: list[Any]) -> None:
        self._transcript_lines = [str(line) for line in lines if str(line).strip()]
        self._transcript_label.setToolTip("\n".join(self._transcript_lines))
        if self._transcript_lines:
            self._transcript_label.setText(self._transcript_lines[-1])
            self._schedule_auto_answer()

    def _on_listener_status(self, status: str) -> None:
        self._status_label.setText(status)

    def _on_listener_error(self, message: str) -> None:
        # Surface error cleanly without storing it in the rolling transcript buffer.
        self._status_label.setText("STT error")
        self._transcript_label.setText(f"[STT] {message}")

    def _on_listening_stopped(self) -> None:
        self._auto_answer_timer.stop()
        if self._listener is not None:
            listener = self._listener
            self._listener = None
            listener.deleteLater()
        self._listen_btn.setEnabled(True)
        if self._restart_listener_on_stop:
            self._restart_listener_on_stop = False
            self._start_listener()
            return
        self._set_listen_button_state(False)
        if not self._transcript_lines and self._transcript_label.text() == "Listening for system audio...":
            self._transcript_label.setText("Transcript: idle")

    def _stop_listener(self, wait_ms: int = 2000) -> None:
        self._auto_answer_timer.stop()
        if self._listener is not None:
            listener = self._listener
            self._listener = None
            listener.request_stop()
            for sig_slot in (
                (listener.interim_received, self._on_interim_transcript),
                (listener.final_received, self._on_final_transcript),
                (listener.transcript_updated, self._on_transcript_updated),
                (listener.status_changed, self._on_listener_status),
                (listener.error_occurred, self._on_listener_error),
                (listener.listening_stopped, self._on_listening_stopped),
            ):
                try:
                    sig_slot[0].disconnect(sig_slot[1])
                except TypeError:
                    pass
            if listener.isRunning():
                if not listener.wait(wait_ms):
                    listener.terminate()
                    listener.wait(500)
            listener.deleteLater()

    def _get_available_screen_geometry(self) -> QRect:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is not None:
            return screen.availableGeometry()
        return QRect(0, 0, 1920, 1080)

    def _clamp_position_to_screen(self, x: int, y: int, w: int, h: int) -> tuple[int, int]:
        avail = self._get_available_screen_geometry()
        max_x = max(avail.left(), avail.left() + avail.width() - w)
        max_y = max(avail.top(), avail.top() + avail.height() - h)
        clamped_x = max(avail.left(), min(max_x, x))
        clamped_y = max(avail.top(), min(max_y, y))
        return clamped_x, clamped_y

    def _restore_window_geometry(self) -> None:
        avail = self._get_available_screen_geometry()
        w = int(self._config.get("window_w") or self.width())
        h = int(self._config.get("window_h") or self.height())
        w = max(360, min(avail.width(), w))
        h = max(220, min(avail.height(), h))
        self.resize(w, h)

        if "window_x" in self._config and "window_y" in self._config:
            x, y = self._clamp_position_to_screen(
                int(self._config["window_x"]),
                int(self._config["window_y"]),
                w,
                h,
            )
            self.move(x, y)

    def _persist_window_geometry(self) -> None:
        try:
            save_window_geometry(self.x(), self.y(), self.width(), self.height())
        except OSError as exc:
            print(f"[copilot-lite] Failed to save window geometry: {exc}", file=sys.stderr)

    def move_window_by(self, dx: int, dy: int) -> None:
        """Move the overlay by ``(dx, dy)`` px, clamped inside the screen."""
        x, y = self._clamp_position_to_screen(
            self.x() + int(dx),
            self.y() + int(dy),
            self.width(),
            self.height(),
        )
        self.move(x, y)
        self._geometry_save_timer.start()

    def resize_window_by(self, dw: int, dh: int) -> None:
        """Resize the overlay by ``(dw, dh)`` px within screen and minimum bounds."""
        avail = self._get_available_screen_geometry()
        new_w = max(360, min(avail.width(), self.width() + int(dw)))
        new_h = max(220, min(avail.height(), self.height() + int(dh)))
        self.resize(new_w, new_h)
        x, y = self._clamp_position_to_screen(self.x(), self.y(), new_w, new_h)
        if x != self.x() or y != self.y():
            self.move(x, y)
        self._geometry_save_timer.start()

    def toggle_visibility(self) -> None:
        """Show or hide the overlay window via global hotkey."""
        if self.isVisible() and not self.isMinimized():
            self.hide()
            return
        self.show()
        self.raise_()
        self.activateWindow()
        if self._stealth_mode:
            set_capture_exclusion(int(self.winId()), True)

    def _persist_font_size(self) -> None:
        try:
            update_settings_fields({"font_size": self._font_size})
        except OSError as exc:
            print(f"[copilot-lite] Failed to save font_size: {exc}", file=sys.stderr)

    def _rescale_document_font(self, point_size: int) -> None:
        """Rescale existing text inside the Q&A pane while preserving scroll position."""
        vbar = self._output.verticalScrollBar()
        old_max = vbar.maximum()
        ratio = (vbar.value() / old_max) if old_max > 0 else 1.0

        doc = self._output.document()
        if not doc.isEmpty():
            cursor = QTextCursor(doc)
            cursor.select(QTextCursor.SelectionType.Document)
            fmt = QTextCharFormat()
            fmt.setFontPointSize(float(point_size))
            cursor.mergeCharFormat(fmt)

        new_max = vbar.maximum()
        vbar.setValue(int(round(ratio * new_max)) if new_max > 0 else 0)

    def set_font_size(self, size: int, persist: bool = True) -> None:
        """Set Q&A font size clamped to 10–24 pt, rescaling immediately."""
        clamped = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, int(size)))
        self._font_size = clamped
        self._config["font_size"] = clamped
        self._apply_styles()
        self._rescale_document_font(clamped)
        self._status_label.setText(f"Font: {clamped} pt")
        if persist:
            self._font_save_timer.start()

    def adjust_font_size(self, delta: int) -> None:
        """Adjust Q&A font size by ``delta`` pt (clamped to 10–24 pt)."""
        self.set_font_size(self._font_size + int(delta), persist=True)

    def scroll_output(self, delta_px: int) -> None:
        """Scroll the Q&A answer pane by ``delta_px``, clamped to scrollbar bounds."""
        vbar = self._output.verticalScrollBar()
        target = max(vbar.minimum(), min(vbar.maximum(), vbar.value() + int(delta_px)))
        vbar.setValue(target)

    def _on_hotkey_error(self, message: str) -> None:
        print(f"[copilot-lite] Hotkey warning: {message}", file=sys.stderr)
        self._status_label.setText("Hotkey warning")

    def _is_near_bottom(self, threshold_px: int = 24) -> bool:
        vbar = self._output.verticalScrollBar()
        return vbar.value() >= (vbar.maximum() - threshold_px)

    def _answer_char_format(self, is_error: bool = False) -> QTextCharFormat:
        fmt = QTextCharFormat()
        font = QFont("Cascadia Code")
        font.setPointSize(self._font_size)
        font.setWeight(QFont.Weight.Medium)
        fmt.setFont(font)
        fmt.setForeground(QColor("#FCA5A5" if is_error else "#F8FAFC"))
        return fmt

    def _answer_block_format(self) -> QTextBlockFormat:
        bfmt = QTextBlockFormat()
        bfmt.setLineHeight(128.0, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        return bfmt

    def _append_turn_header(
        self,
        question: str,
        iso_ts: str | None = None,
        is_error: bool = False,
    ) -> None:
        should_scroll = self._is_near_bottom()
        ts_str = iso_ts or datetime.now().isoformat(timespec="seconds")
        time_label = ts_str.split("T", 1)[1][:8] if "T" in ts_str else ts_str[:8]
        escaped_q = html.escape(question).replace("\n", "<br>")

        divider = ""
        if self._has_rendered_turns:
            divider = '<hr style="border:none; border-top:1px solid #2C3240; margin:8px 0;">'

        label_color = "#FF6B6B" if is_error else "#6FD19E"
        label_text = "A (error):" if is_error else "A:"
        header_html = (
            f"{divider}"
            f'<div style="margin-top:2px; margin-bottom:2px;">'
            f'<span style="color:#7D889D; font-weight:700; font-size:10px;">[{html.escape(time_label)}]</span> '
            f'<span style="color:#7AA7FF; font-weight:700;">Q:</span> '
            f'<span style="color:#F0F3F9; font-weight:600;">{escaped_q}</span>'
            f"</div>"
            f'<div style="color:{label_color}; font-weight:700; margin-top:2px;">{label_text}</div>'
        )

        cursor = QTextCursor(self._output.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        if self._has_rendered_turns:
            cursor.insertBlock()
        cursor.insertHtml(header_html)
        cursor.insertBlock(self._answer_block_format(), self._answer_char_format(is_error=is_error))
        self._has_rendered_turns = True

        if should_scroll:
            vbar = self._output.verticalScrollBar()
            vbar.setValue(vbar.maximum())

    def _append_stream_text(self, text: str, is_error: bool = False) -> None:
        if not text:
            return
        should_scroll = self._is_near_bottom()
        cursor = QTextCursor(self._output.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(text, self._answer_char_format(is_error=is_error))

        if should_scroll:
            vbar = self._output.verticalScrollBar()
            vbar.setValue(vbar.maximum())

    def _ensure_active_session(self, provider_name: str) -> str:
        if not self._current_session_id:
            profile_name = (
                self._profile_combo.currentText().strip()
                or str(self._config.get("active_profile") or "Backend Q&A")
            )
            session = create_session(profile=profile_name, provider=provider_name)
            self._current_session_id = session["id"]
        return self._current_session_id

    def _record_session_entry(
        self,
        question: str,
        answer: str,
        status: str,
        provider_name: str,
    ) -> None:
        try:
            session_id = self._ensure_active_session(provider_name)
            append_entry(session_id, question=question, answer=answer, status=status)
        except (OSError, ValueError, FileNotFoundError) as exc:
            print(f"[copilot-lite] Failed to save history entry: {exc}", file=sys.stderr)

    def _stop_worker(self, wait_ms: int = 1500, force_on_timeout: bool = False) -> None:
        if self._worker is not None:
            worker = self._worker
            self._worker = None
            worker.cancel()
            try:
                worker.chunk_received.disconnect(self._on_chunk)
                worker.stream_finished.disconnect(self._on_stream_finished)
                worker.stream_failed.disconnect(self._on_stream_failed)
            except TypeError:
                pass
            if worker.isRunning():
                if not worker.wait(wait_ms):
                    if force_on_timeout:
                        worker.terminate()
                        worker.wait(500)
                        worker.deleteLater()
                    else:
                        worker.finished.connect(worker.deleteLater)
                    return
            worker.deleteLater()

    def _run_local_byok_answer(
        self,
        prompt: str,
        model_hint: str | None = None,
    ) -> dict[str, Any]:
        """Execute the existing local BYOK provider (e.g. Groq) via stream_chat."""
        provider_name = self._provider_combo.currentText().strip()
        provider_cfg = dict(
            self._provider_profiles.get(provider_name)
            or self._providers.get(provider_name)
            or {}
        )
        if not provider_cfg:
            raise LLMClientError(f"Unknown local LLM profile: {provider_name!r}")
        if model_hint and not provider_cfg.get("model"):
            provider_cfg["model"] = model_hint
        system_prompt = self._load_active_profile()
        chunks = list(
            stream_chat(
                provider_cfg=provider_cfg,
                system_prompt=system_prompt,
                user_prompt=prompt,
                timeout_sec=self._timeout_sec,
            )
        )
        return {
            "answer": "".join(chunks),
            "model": str(provider_cfg.get("model") or provider_name),
        }

    def _has_local_byok_key(self, provider_cfg: dict[str, Any] | None) -> bool:
        if not provider_cfg:
            return False
        api_key = str(provider_cfg.get("api_key") or "").strip()
        if api_key and api_key not in {"YOUR_GEMINI_API_KEY", "YOUR_GROQ_API_KEY", "YOUR_CUSTOM_API_KEY", "YOUR_API_KEY"}:
            return True
        return False

    def _on_reauth_required(self, reason: str) -> None:
        if self._auto_answer_enabled:
            self._set_auto_answer_enabled(False, persist=True)
        self._pro_remaining = None
        self._refresh_mode_badge()
        self._status_label.setText("Session expired — please sign in again")
        print(f"[copilot-lite] Pro auth required: {reason}", file=sys.stderr)
        if self._reauth_dialog_open:
            return
        self._reauth_dialog_open = True
        try:
            action = show_reauth_required_dialog(
                self, "Session expired — please sign in again"
            )
            if action == "switch_to_byok":
                set_auth_mode("byok")
                self._status_label.setText("Switched to BYOK")
                self._refresh_mode_badge()
            elif action == "open_settings":
                self._open_settings(open_account_panel=True)
        except Exception as exc:
            print(f"[copilot-lite] Failed to display re-auth dialog: {exc}", file=sys.stderr)
        finally:
            self._reauth_dialog_open = False

    def _on_quota_exceeded(self, quota_info: dict[str, Any]) -> None:
        if self._auto_answer_enabled:
            self._set_auto_answer_enabled(False, persist=True)
        self._pro_remaining = 0
        self._refresh_mode_badge()
        upgrade_url = get_auth_pref(
            UPGRADE_URL_KEY,
            f"{self._api_client.api_base_url}/billing",
        )
        action = show_quota_exceeded_dialog(self, quota_info, upgrade_url=upgrade_url)
        if action == "switch_to_byok":
            set_auth_mode("byok")
            self._status_label.setText("Switched to BYOK")
            self._refresh_mode_badge()
        else:
            self._status_label.setText("Quota reached — Upgrade or switch to BYOK")

    def _on_pro_quota_blocked(self, quota_info: dict[str, Any]) -> None:
        self._auto_answer_timer.stop()
        if self._auto_answer_enabled:
            self._set_auto_answer_enabled(False, persist=True)
        self._pro_remaining = 0
        self._refresh_mode_badge()
        prompt = self._pending_prompt
        self._pending_prompt = None
        self._pending_chunks.clear()
        self._set_busy(False)
        self._status_label.setText("Quota reached — Upgrade or switch to BYOK")
        msg = "Quota reached — Upgrade or switch to BYOK"
        self._append_stream_text(msg, is_error=True)
        if prompt is not None:
            self._record_session_entry(prompt, msg, "error", "pro")
        self._cleanup_worker()

    def _on_pro_auth_fallback(self, prompt: str, reason: str) -> None:
        self._auto_answer_timer.stop()
        self._pending_prompt = None
        self._pending_chunks.clear()
        self._set_busy(False)
        self._cleanup_worker()

        if self._auto_answer_enabled:
            self._set_auto_answer_enabled(False, persist=True)
        self._status_label.setText("Session expired — please sign in again")
        err_msg = "Session expired — please sign in again"
        self._append_stream_text(err_msg, is_error=True)
        self._record_session_entry(prompt, err_msg, "error", "pro")

    def _start_byok_request(
        self,
        prompt: str,
        provider_name: str,
        provider_cfg: dict[str, Any],
    ) -> None:
        try:
            system_prompt = self._load_active_profile()
        except (OSError, LLMClientError) as exc:
            self._append_turn_header(prompt, is_error=True)
            err_msg = f"[Error] {exc}"
            self._append_stream_text(err_msg, is_error=True)
            self._record_session_entry(prompt, err_msg, "error", provider_name)
            self._status_label.setText("Profile error")
            return

        self._append_turn_header(prompt)
        self._pending_prompt = prompt
        self._pending_chunks = []
        self._set_busy(True)
        self._status_label.setText(f"Streaming ({provider_name})...")

        # Keep LLM context strictly [active_profile] + [current question]; never inject past errors.
        worker = StreamWorker(
            provider_cfg=dict(provider_cfg),
            system_prompt=system_prompt,
            user_prompt=prompt,
            timeout_sec=self._timeout_sec,
            parent=self,
        )
        worker.chunk_received.connect(self._on_chunk)
        worker.stream_finished.connect(self._on_stream_finished)
        worker.stream_failed.connect(self._on_stream_failed)
        self._worker = worker
        worker.start()

    def _start_llm_request(self, user_prompt: str) -> None:
        if self._worker is not None and self._worker.isRunning():
            return

        prompt = user_prompt.strip()
        if not prompt:
            return

        provider_name = self._provider_combo.currentText().strip()
        provider_cfg = self._provider_profiles.get(provider_name) or self._providers.get(provider_name)

        # Optional Pro / Account mode when explicitly enabled.
        if self._token_store.get_mode() == "pro":
            try:
                has_token = bool(
                    self._token_store.get_jwt() or self._token_store.get_session_token()
                )
            except Exception as exc:
                err_msg = f"[Pro Error] Could not read tokens from TokenStore: {exc}"
                print(f"[copilot-lite] {err_msg}", file=sys.stderr)
                self._status_label.setText("Pro token error")
                return

            if not has_token:
                if self._auto_answer_enabled:
                    self._set_auto_answer_enabled(False, persist=True)
                self._status_label.setText("Session expired — please sign in again")
                self._refresh_mode_badge()
                self._open_settings(open_account_panel=True)
                return

            if self._pro_remaining is not None and self._pro_remaining <= 0:
                if self._auto_answer_enabled:
                    self._set_auto_answer_enabled(False, persist=True)
                msg = "Quota reached — Upgrade or switch to BYOK"
                self._status_label.setText(msg)
                self._append_turn_header(prompt, is_error=True)
                self._append_stream_text(msg, is_error=True)
                self._record_session_entry(prompt, msg, "error", "pro")
                self._refresh_mode_badge()
                return

            try:
                self._auto_answer_timer.stop()
                model_hint = str((provider_cfg or {}).get("model") or "") or None
                self._append_turn_header(prompt)
                self._pending_prompt = prompt
                self._pending_chunks = []
                self._set_busy(True)
                self._status_label.setText("Streaming (Pro)...")
                print(
                    f"[copilot-lite] Dispatching ProAnswerWorker -> "
                    f"{self._api_client.api_base_url}/v1/ai/auto-answer",
                    file=sys.stderr,
                )

                worker = ProAnswerWorker(
                    api_client=self._api_client,
                    prompt=prompt,
                    model_hint=model_hint,
                    parent=self,
                )
                worker.chunk_received.connect(self._on_chunk)
                worker.stream_finished.connect(self._on_stream_finished)
                worker.stream_failed.connect(self._on_stream_failed)
                worker.auth_fallback_needed.connect(self._on_pro_auth_fallback)
                worker.quota_blocked.connect(self._on_pro_quota_blocked)
                worker.usage_updated.connect(self._on_pro_usage_updated)
                self._worker = worker
                worker.start()
                return
            except Exception as exc:
                self._pending_prompt = None
                self._pending_chunks.clear()
                self._set_busy(False)
                self._cleanup_worker()
                err_msg = f"[Pro Error] Failed to start ProAnswerWorker: {exc}"
                print(f"[copilot-lite] {err_msg}", file=sys.stderr)
                self._append_stream_text(err_msg, is_error=True)
                self._record_session_entry(prompt, err_msg, "error", "pro")
                self._status_label.setText("Pro dispatch error")
                return

        # Default BYOK flow — completely untouched.
        if not provider_cfg:
            self._append_turn_header(prompt, is_error=True)
            err_msg = f"[Error] Unknown LLM profile: {provider_name!r}"
            self._append_stream_text(err_msg, is_error=True)
            self._record_session_entry(prompt, err_msg, "error", provider_name)
            self._status_label.setText("Error")
            return

        self._start_byok_request(prompt, provider_name, provider_cfg)

    def _restore_after_capture(self) -> None:
        """Restore visibility, stealth exclusion, opacity, and Ghost state after capture."""
        if self._pre_capture_visible:
            self.show()
        self._apply_styles()
        if self._stealth_mode:
            set_capture_exclusion(int(self.winId()), True)
        if self._pre_capture_click_through:
            self.set_click_through(True, persist=False)
        else:
            self.set_click_through(False, persist=False)

    def capture_full_screen_and_answer(self) -> None:
        """Temporarily hide overlay, capture primary screen in memory, restore, and stream vision answer."""
        if self._worker is not None and self._worker.isRunning():
            self._status_label.setText("Busy streaming...")
            return
        if self._snip_overlay is not None:
            return

        self._pre_capture_visible = self.isVisible()
        self._pre_capture_click_through = self._click_through
        self._status_label.setText("Capturing screen...")
        self.hide()
        QApplication.processEvents()
        QTimer.singleShot(150, self._perform_full_screen_capture)

    def _perform_full_screen_capture(self) -> None:
        try:
            jpeg_bytes, width, height = capture_full_screen(
                monitor_index=1, max_width=1600, quality=80
            )
        except Exception as exc:
            self._restore_after_capture()
            self._append_turn_header("[Screen Capture Error]", is_error=True)
            self._append_stream_text(f"[Error] {exc}", is_error=True)
            self._status_label.setText("Capture failed")
            return

        self._restore_after_capture()
        self._start_vision_request(jpeg_bytes, width, height)

    def start_region_snip(self) -> None:
        """Open the DPI-aware region-snipping overlay and stream vision answer for the selection."""
        if self._worker is not None and self._worker.isRunning():
            self._status_label.setText("Busy streaming...")
            return
        if self._snip_overlay is not None:
            return

        self._pre_capture_visible = self.isVisible()
        self._pre_capture_click_through = self._click_through
        self.hide()
        QApplication.processEvents()

        snip = SnipOverlay()
        snip.region_selected.connect(self._on_snip_region_selected)
        snip.cancelled.connect(self._on_snip_cancelled)
        self._snip_overlay = snip
        snip.show()
        snip.raise_()
        snip.activateWindow()

    def _on_snip_cancelled(self) -> None:
        self._snip_overlay = None
        self._restore_after_capture()
        self._status_label.setText("Snip cancelled")

    def _on_snip_region_selected(self, x: int, y: int, w: int, h: int) -> None:
        self._snip_overlay = None
        QApplication.processEvents()
        QTimer.singleShot(
            80,
            lambda rx=x, ry=y, rw=w, rh=h: self._perform_region_capture(rx, ry, rw, rh),
        )

    def _perform_region_capture(self, x: int, y: int, w: int, h: int) -> None:
        try:
            jpeg_bytes, width, height = capture_region(
                x, y, w, h, max_width=1600, quality=80
            )
        except Exception as exc:
            self._restore_after_capture()
            self._append_turn_header("[Region Capture Error]", is_error=True)
            self._append_stream_text(f"[Error] {exc}", is_error=True)
            self._status_label.setText("Capture failed")
            return

        self._restore_after_capture()
        self._start_vision_request(jpeg_bytes, width, height)

    def _start_vision_request(self, jpeg_bytes: bytes, width: int, height: int) -> None:
        if self._worker is not None and self._worker.isRunning():
            return

        marker = format_capture_marker(width, height)
        provider_name = self._provider_combo.currentText().strip()
        provider_cfg = self._provider_profiles.get(provider_name) or self._providers.get(provider_name)
        if not provider_cfg:
            self._append_turn_header(marker, is_error=True)
            err_msg = f"[Error] Unknown LLM profile: {provider_name!r}"
            self._append_stream_text(err_msg, is_error=True)
            self._record_session_entry(marker, err_msg, "error", provider_name)
            self._status_label.setText("Error")
            return

        try:
            system_prompt = self._load_active_profile()
        except (OSError, LLMClientError) as exc:
            self._append_turn_header(marker, is_error=True)
            err_msg = f"[Error] {exc}"
            self._append_stream_text(err_msg, is_error=True)
            self._record_session_entry(marker, err_msg, "error", provider_name)
            self._status_label.setText("Profile error")
            return

        self._append_turn_header(marker)
        self._pending_prompt = marker
        self._pending_chunks = []
        self._set_busy(True)
        model_used = str(provider_cfg.get("vision_model") or provider_cfg.get("model") or provider_name)
        self._status_label.setText(f"Vision ({model_used})...")

        worker = VisionStreamWorker(
            provider_cfg=dict(provider_cfg),
            system_prompt=system_prompt,
            jpeg_bytes=jpeg_bytes,
            user_prompt=DEFAULT_VISION_PROMPT,
            timeout_sec=max(20.0, self._timeout_sec),
            parent=self,
        )
        worker.chunk_received.connect(self._on_chunk)
        worker.stream_finished.connect(self._on_stream_finished)
        worker.stream_failed.connect(self._on_stream_failed)
        self._worker = worker
        worker.start()

    def _on_ask(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return

        user_prompt = self._input.text().strip()
        if not user_prompt:
            return

        self._input.clear()
        self._start_llm_request(user_prompt)

    def answer_last(self) -> None:
        """Capture and immediately flush the rolling transcript buffer into the LLM."""
        self._auto_answer_timer.stop()
        if self._worker is not None and self._worker.isRunning():
            self._status_label.setText("Busy streaming...")
            return

        if self._listener is not None:
            transcript = self._listener.get_transcript_text()
        else:
            transcript = "\n".join(self._transcript_lines).strip()

        if not transcript:
            self._status_label.setText("No transcript yet")
            return

        # Flush rolling transcript buffer immediately upon capture.
        self._transcript_lines.clear()
        if self._listener is not None:
            self._listener.clear_transcript()
        self._transcript_label.setToolTip("")
        if self._listener is not None and self._listener.isRunning():
            self._transcript_label.setText("Listening for system audio...")
        else:
            self._transcript_label.setText("Transcript: idle")

        self._start_llm_request(transcript)

    def _on_answer_last(self) -> None:
        self.answer_last()

    def _on_chunk(self, chunk: str) -> None:
        self._pending_chunks.append(chunk)
        self._append_stream_text(chunk)

    def _on_stream_finished(self, full_response: str) -> None:
        self._auto_answer_timer.stop()
        prompt = self._pending_prompt
        provider_name = self._provider_combo.currentText().strip()
        self._pending_prompt = None
        self._pending_chunks.clear()
        self._set_busy(False)
        self._status_label.setText("Done")
        if prompt is not None and full_response.strip():
            self._record_session_entry(prompt, full_response, "ok", provider_name)
        self._cleanup_worker()

    def _on_stream_failed(self, error_message: str) -> None:
        self._auto_answer_timer.stop()
        prompt = self._pending_prompt
        partial = "".join(self._pending_chunks).strip()
        provider_name = self._provider_combo.currentText().strip()
        self._pending_prompt = None
        self._pending_chunks.clear()
        self._set_busy(False)
        self._status_label.setText("Error")

        prefix = "\n\n" if partial else ""
        self._append_stream_text(f"{prefix}[Error] {error_message}", is_error=True)

        if prompt is not None:
            saved_answer = f"{partial}\n\n[Error] {error_message}" if partial else f"[Error] {error_message}"
            self._record_session_entry(prompt, saved_answer, "error", provider_name)
        self._cleanup_worker()

    def _cleanup_worker(self) -> None:
        if self._worker is not None:
            worker = self._worker
            self._worker = None
            worker.deleteLater()

    def _on_clear(self) -> None:
        """Visual reset that starts a fresh session while preserving prior Q&As in History."""
        self._auto_answer_timer.stop()
        self._stop_worker()
        self._pending_prompt = None
        self._pending_chunks.clear()
        self._current_session_id = None
        self._has_rendered_turns = False
        self._transcript_lines.clear()
        if self._listener is not None:
            self._listener.clear_transcript()
        self._transcript_label.setToolTip("")
        if self._listener is not None and self._listener.isRunning():
            self._transcript_label.setText("Listening for system audio...")
        else:
            self._transcript_label.setText("Transcript: idle")
        self._output.clear()
        self._set_busy(False)
        self._status_label.setText("New session")
        self._input.setFocus()

    def closeEvent(self, event: Any) -> None:
        self._auto_answer_timer.stop()
        self._restart_listener_on_stop = False
        if self._snip_overlay is not None:
            snip = self._snip_overlay
            self._snip_overlay = None
            snip.close()
        self._geometry_save_timer.stop()
        if self._font_save_timer.isActive():
            self._font_save_timer.stop()
            self._persist_font_size()
        self._persist_window_geometry()
        self._hotkey_manager.stop()
        self._stop_listener(wait_ms=2000)
        self._stop_worker(wait_ms=500, force_on_timeout=True)
        if self._entitlements_worker is not None:
            ew = self._entitlements_worker
            self._entitlements_worker = None
            if ew.isRunning():
                if not ew.wait(500):
                    ew.terminate()
                    ew.wait(300)
            ew.deleteLater()
        super().closeEvent(event)
