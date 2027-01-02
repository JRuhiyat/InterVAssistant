"""Dark-themed settings dialog for copilot-lite with hot-reload support."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from typing import Any

import requests

from PyQt6.QtCore import Qt, QThread, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from backend.api_client import APIClientError, AuthRequiredError, InterVAssistantClient
from backend.audio_listener import test_stt_connection
from backend.browser_auth import BrowserAuthSession
from backend.config_manager import (
    DEFAULT_FONT_SIZE,
    DEFAULT_HOTKEYS,
    DEFAULT_OPACITY,
    DEFAULT_STT,
    MAX_FONT_SIZE,
    MIN_FONT_SIZE,
    delete_provider_profile,
    delete_stt_profile,
    get_config_dir,
    load_models_cache,
    load_profiles,
    load_secrets,
    load_settings,
    make_llm_env_key,
    make_stt_env_key,
    save_config,
    save_models_cache,
    save_profiles,
    save_provider_profile,
    save_stt_profile,
)
from backend.hotkey_manager import format_hotkey_display, normalize_hotkey
from backend.llm_client import LLMClientError, fetch_models, test_provider_connection
from backend.token_store import (
    ACCOUNT_EMAIL_KEY,
    API_BASE_URL_KEY,
    AUTH_BASE_URL_KEY,
    DEFAULT_WEB_APP_URL,
    LOGIN_URL_KEY,
    UPGRADE_URL_KEY,
    WEB_APP_URL_KEY,
    TokenStore,
    get_auth_pref,
    set_auth_mode,
    set_auth_pref,
)
from ui.quota_modal import (
    MANAGED_API_BASE_URL,
    compute_quota_counts,
    parse_me_profile,
)

WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _build_secret_row(
    initial_value: str,
    placeholder: str,
    parent: QWidget,
) -> tuple[QWidget, QLineEdit, QPushButton]:
    """Create a masked password line edit paired with a compact Show/Hide toggle."""
    container = QWidget(parent)
    row = QHBoxLayout(container)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(6)

    edit = QLineEdit(container)
    edit.setEchoMode(QLineEdit.EchoMode.Password)
    edit.setText(initial_value)
    edit.setPlaceholderText(placeholder)
    row.addWidget(edit, stretch=1)

    toggle = QPushButton("Show", container)
    toggle.setObjectName("toggleBtn")
    toggle.setCheckable(True)
    toggle.setFixedWidth(52)
    toggle.setCursor(Qt.CursorShape.PointingHandCursor)

    def _on_toggled(checked: bool) -> None:
        edit.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        toggle.setText("Hide" if checked else "Show")

    toggle.toggled.connect(_on_toggled)
    row.addWidget(toggle)
    return container, edit, toggle


class ModelFetchWorker(QThread):
    """Background worker that calls fetch_models without blocking the Settings dialog."""

    models_loaded = pyqtSignal(str, list)
    fetch_failed = pyqtSignal(str, str)

    def __init__(
        self,
        provider_name: str,
        provider_cfg: dict[str, Any],
        timeout_sec: float = 8,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._provider_name = provider_name
        self._provider_cfg = provider_cfg
        self._timeout_sec = timeout_sec

    def run(self) -> None:
        try:
            models = fetch_models(self._provider_cfg, timeout_sec=self._timeout_sec)
        except LLMClientError as exc:
            self.fetch_failed.emit(self._provider_name, str(exc))
            return
        except Exception as exc:
            self.fetch_failed.emit(self._provider_name, f"Unexpected error: {exc}")
            return
        self.models_loaded.emit(self._provider_name, models)


class ConnectionTestWorker(QThread):
    """Background worker running an LLM or STT connectivity check."""

    result_ready = pyqtSignal(bool, str)

    def __init__(self, check_fn: Any, cfg: dict[str, Any], timeout_sec: float = 8, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._check_fn = check_fn
        self._cfg = cfg
        self._timeout_sec = timeout_sec

    def run(self) -> None:
        try:
            ok, message = self._check_fn(self._cfg, timeout_sec=self._timeout_sec)
        except Exception as exc:
            self.result_ready.emit(False, f"Unexpected error: {exc}")
            return
        self.result_ready.emit(bool(ok), str(message))


class EntitlementsWorker(QThread):
    """Background worker fetching GET /v1/me and GET /v1/me/entitlements."""

    loaded = pyqtSignal(dict)
    failed = pyqtSignal(str)
    auth_expired = pyqtSignal(str)

    def __init__(
        self,
        api_client: InterVAssistantClient,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._api_client = api_client

    def run(self) -> None:
        token_store = self._api_client.token_store
        jwt = token_store.get_jwt()
        if not jwt and token_store.get_session_token():
            jwt = self._api_client.refresh_token()
        if not jwt:
            self.auth_expired.emit("Session expired — please sign in again")
            return

        me_info = {"email": "", "name": ""}
        me_url = f"{self._api_client.api_base_url}/v1/me"
        try:
            with requests.get(
                me_url,
                headers={
                    "Authorization": f"Bearer {jwt}",
                    "Accept": "application/json",
                },
                timeout=10,
            ) as resp:
                if resp.status_code == 401:
                    refreshed = self._api_client.refresh_token(failed_jwt=jwt)
                    if not refreshed:
                        token_store.clear_jwt()
                        self.auth_expired.emit("Session expired — please sign in again")
                        return
                    with requests.get(
                        me_url,
                        headers={
                            "Authorization": f"Bearer {refreshed}",
                            "Accept": "application/json",
                        },
                        timeout=10,
                    ) as retry_resp:
                        if retry_resp.status_code == 401:
                            token_store.clear_jwt()
                            self.auth_expired.emit("Session expired — please sign in again")
                            return
                        if retry_resp.status_code == 200:
                            try:
                                me_info = parse_me_profile(retry_resp.json())
                            except ValueError:
                                pass
                elif resp.status_code == 200:
                    try:
                        me_info = parse_me_profile(resp.json())
                    except ValueError:
                        pass
        except requests.exceptions.RequestException:
            # Proceed to /v1/me/entitlements so transient /v1/me issues don't hide quota.
            pass

        try:
            data = dict(self._api_client.fetch_entitlements())
        except AuthRequiredError:
            self.auth_expired.emit("Session expired — please sign in again")
            return
        except APIClientError as exc:
            self.failed.emit(str(exc))
            return
        except Exception as exc:
            self.failed.emit(f"Unexpected error: {exc}")
            return

        if me_info.get("email"):
            data["email"] = me_info["email"]
        if me_info.get("name"):
            data["name"] = me_info["name"]
        self.loaded.emit(data)


class SettingsDialog(QDialog):
    """Multi-tab dark settings dialog persisting to %APPDATA%\\copilot-lite\\."""

    settings_saved = pyqtSignal(dict)
    auth_changed = pyqtSignal()
    entitlements_updated = pyqtSignal(dict)

    def __init__(
        self,
        base_dir: Path,
        parent: QWidget | None = None,
        token_store: TokenStore | None = None,
        api_client: InterVAssistantClient | None = None,
        initial_tab: int = 0,
        open_account_panel: bool = False,
    ) -> None:
        super().__init__(parent)
        self._base_dir = base_dir
        self._token_store = token_store or TokenStore()
        self._api_client = api_client or InterVAssistantClient(
            token_store=self._token_store,
            parent=self,
        )
        self._initial_tab = int(initial_tab)
        self._open_account_panel = bool(open_account_panel)
        self._browser_auth: BrowserAuthSession | None = None
        self._entitlements_worker: EntitlementsWorker | None = None
        self._entitlements_cache: dict[str, Any] = {}
        self._upgrade_url: str = get_auth_pref(
            UPGRADE_URL_KEY,
            f"{get_auth_pref(WEB_APP_URL_KEY, DEFAULT_WEB_APP_URL).rstrip('/')}/dashboard",
        )
        self._settings = load_settings(repo_config_path=base_dir / "config.json")
        self._secrets = load_secrets()
        self._models_cache = load_models_cache()
        self._working_provider_profiles: dict[str, dict[str, str]] = {
            k: dict(v) for k, v in (self._settings.get("provider_profiles") or {}).items()
        }
        self._working_provider_keys: dict[str, str] = {}
        for pname, pcfg in self._working_provider_profiles.items():
            env_k = pcfg.get("api_key_env", "")
            self._working_provider_keys[pname] = str(self._secrets.get(env_k) or "") if env_k else ""
        self._selected_prov_prof_key: str | None = None

        self._working_stt_profiles: dict[str, dict[str, str]] = {
            k: dict(v) for k, v in (self._settings.get("stt_profiles") or {}).items()
        }
        self._working_stt_keys: dict[str, str] = {}
        for sname, scfg in self._working_stt_profiles.items():
            env_k = scfg.get("api_key_env", "")
            self._working_stt_keys[sname] = str(self._secrets.get(env_k) or "") if env_k else ""
        self._selected_stt_prof_key: str | None = None

        self._working_profiles: dict[str, str] = dict(
            load_profiles(repo_profiles_dir=base_dir / "profiles")
        )
        self._selected_profile_key: str | None = None
        self._stealth_mode = bool(self._settings.get("stealth_mode", True))
        self._affinity_applied = False

        self._hotkey_edits: dict[str, QLineEdit] = {}
        self._fetch_workers: dict[str, ModelFetchWorker] = {}
        self._llm_test_worker: ConnectionTestWorker | None = None
        self._stt_test_worker: ConnectionTestWorker | None = None

        self.setWindowTitle("copilot-lite — Settings")
        self.setModal(True)
        self.resize(560, 495)
        self.setMinimumWidth(480)

        self._build_ui()
        self._apply_styles()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 10)
        root.setSpacing(8)

        self._tabs = QTabWidget(self)
        self._tabs.addTab(self._build_providers_tab(), "Providers")
        self._tabs.addTab(self._build_stt_tab(), "Audio / STT")
        self._tabs.addTab(self._build_profiles_tab(), "Profiles")
        self._tabs.addTab(self._build_shortcuts_tab(), "Shortcuts")
        self._tabs.addTab(self._build_general_tab(), "General")
        self._account_tab_index = 0
        self._tabs.currentChanged.connect(self._on_tab_changed)
        if self._open_account_panel:
            self.show_account_panel()
        elif 0 <= self._initial_tab < self._tabs.count():
            self._tabs.setCurrentIndex(self._initial_tab)
        if (
            self._tabs.currentIndex() == 0
            and self._selected_auth_mode() == "pro"
            and self._is_signed_in()
        ):
            self._fetch_entitlements()
        root.addWidget(self._tabs, stretch=1)

        # Inline validation error label
        self._error_label = QLabel("", self)
        self._error_label.setObjectName("errorLabel")
        self._error_label.setWordWrap(True)
        self._error_label.hide()
        root.addWidget(self._error_label)

        # Storage path footer
        path_label = QLabel(f"Config path: {get_config_dir()}", self)
        path_label.setObjectName("pathLabel")
        path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(path_label)

        # Action buttons
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel", self)
        cancel_btn.setObjectName("cancelBtn")
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        save_btn = QPushButton("Save", self)
        save_btn.setObjectName("saveBtn")
        save_btn.setDefault(True)
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(save_btn)

        root.addLayout(btn_row)

    def show_account_panel(self) -> None:
        """Switch to the Providers tab and reveal the Pro Account & Quota panel."""
        self._tabs.setCurrentIndex(0)
        idx = self._mode_combo.findData("pro")
        if idx >= 0:
            self._mode_combo.setCurrentIndex(idx)
        self._providers_stack.setCurrentIndex(1)
        self._refresh_membership_card()
        if self._is_signed_in():
            self._fetch_entitlements()

    def _selected_auth_mode(self) -> str:
        return str(self._mode_combo.currentData() or "byok").strip().lower()

    def _on_mode_selector_changed(self, _index: int) -> None:
        is_pro = self._selected_auth_mode() == "pro"
        self._providers_stack.setCurrentIndex(1 if is_pro else 0)
        self._refresh_membership_card()
        if is_pro and self._is_signed_in():
            self._fetch_entitlements()

    def _build_providers_tab(self) -> QWidget:
        tab = QWidget(self)
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(10, 10, 10, 8)
        outer.setSpacing(8)

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(8)
        mode_label = QLabel("Mode:", tab)
        mode_label.setStyleSheet("font-weight: 600;")
        mode_row.addWidget(mode_label)

        self._mode_combo = QComboBox(tab)
        self._mode_combo.addItem("BYOK (Local Keys)", "byok")
        self._mode_combo.addItem("Pro Account (Managed)", "pro")
        current_mode = self._token_store.get_mode()
        idx = self._mode_combo.findData(current_mode)
        self._mode_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._mode_combo.currentIndexChanged.connect(self._on_mode_selector_changed)
        mode_row.addWidget(self._mode_combo, stretch=1)
        outer.addLayout(mode_row)

        self._providers_stack = QStackedWidget(tab)

        # Page 0: Existing BYOK provider profiles & raw API key inputs
        byok_page = QWidget(self._providers_stack)
        form = QFormLayout(byok_page)
        form.setContentsMargins(0, 4, 0, 0)
        form.setSpacing(8)

        self._prov_profile_combo = QComboBox(byok_page)
        self._prov_profile_combo.currentTextChanged.connect(self._on_prov_profile_selected)
        form.addRow("Profile:", self._prov_profile_combo)

        self._prov_name_edit = QLineEdit(byok_page)
        self._prov_name_edit.setPlaceholderText("e.g. Groq Fast")
        form.addRow("Profile name:", self._prov_name_edit)

        self._prov_url_edit = QLineEdit(byok_page)
        self._prov_url_edit.setPlaceholderText("https://.../v1/chat/completions")
        form.addRow("Base URL:", self._prov_url_edit)

        model_row = QWidget(byok_page)
        model_layout = QHBoxLayout(model_row)
        model_layout.setContentsMargins(0, 0, 0, 0)
        model_layout.setSpacing(6)

        self._prov_model_combo = QComboBox(model_row)
        self._prov_model_combo.setEditable(True)
        self._prov_model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._prov_model_combo.lineEdit().setPlaceholderText("Model name")
        model_layout.addWidget(self._prov_model_combo, stretch=1)

        self._prov_load_btn = QPushButton("Reload Models", model_row)
        self._prov_load_btn.setObjectName("toggleBtn")
        self._prov_load_btn.setFixedWidth(104)
        self._prov_load_btn.setToolTip("Force-refresh model list from endpoint")
        self._prov_load_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prov_load_btn.clicked.connect(self._on_load_models_clicked)
        model_layout.addWidget(self._prov_load_btn)
        form.addRow("Model:", model_row)

        vision_col = QWidget(byok_page)
        vis_layout = QVBoxLayout(vision_col)
        vis_layout.setContentsMargins(0, 0, 0, 0)
        vis_layout.setSpacing(2)

        self._prov_vision_model_combo = QComboBox(vision_col)
        self._prov_vision_model_combo.setEditable(True)
        self._prov_vision_model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._prov_vision_model_combo.lineEdit().setPlaceholderText(
            "Optional: leave blank to use main Model"
        )
        vis_layout.addWidget(self._prov_vision_model_combo)

        vis_hint = QLabel(
            "Optional: used for Screen Capture / Vision. Leave blank to use the main Model.",
            vision_col,
        )
        vis_hint.setObjectName("hintLabel")
        vis_hint.setWordWrap(True)
        vis_layout.addWidget(vis_hint)
        form.addRow("Vision Model:", vision_col)

        key_row, self._prov_key_edit, _ = _build_secret_row(
            initial_value="",
            placeholder="Stored safely in .env (optional for local Ollama)",
            parent=byok_page,
        )
        form.addRow("API Key:", key_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        new_btn = QPushButton("New", byok_page)
        new_btn.setObjectName("toggleBtn")
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.clicked.connect(self._on_new_prov_profile)
        btn_row.addWidget(new_btn)

        save_btn = QPushButton("Save Profile", byok_page)
        save_btn.setObjectName("toggleBtn")
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self._on_save_prov_profile)
        btn_row.addWidget(save_btn)

        self._prov_test_btn = QPushButton("Test Connection", byok_page)
        self._prov_test_btn.setObjectName("toggleBtn")
        self._prov_test_btn.setToolTip("Test connectivity and API key using current fields")
        self._prov_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prov_test_btn.clicked.connect(self._on_test_llm_connection)
        btn_row.addWidget(self._prov_test_btn)

        self._prov_delete_btn = QPushButton("Delete", byok_page)
        self._prov_delete_btn.setObjectName("deleteProfileBtn")
        self._prov_delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prov_delete_btn.clicked.connect(self._on_delete_prov_profile)
        btn_row.addWidget(self._prov_delete_btn)
        btn_row.addStretch(1)
        form.addRow("", btn_row)

        self._prov_status_label = QLabel("", byok_page)
        self._prov_status_label.setObjectName("providerStatusLabel")
        self._prov_status_label.setWordWrap(True)
        self._prov_status_label.hide()
        form.addRow("", self._prov_status_label)

        self._populate_prov_profile_combo(
            select_name=str(self._settings.get("active_provider_profile") or "")
        )
        self._providers_stack.addWidget(byok_page)

        # Page 1: Pro Account & Quota panel (raw API key inputs hidden in Pro mode)
        account_page = self._build_account_tab()
        self._providers_stack.addWidget(account_page)

        self._providers_stack.setCurrentIndex(1 if current_mode == "pro" else 0)
        outer.addWidget(self._providers_stack, stretch=1)
        return tab

    def _populate_prov_profile_combo(self, select_name: str = "") -> None:
        names = list(self._working_provider_profiles.keys())
        target = select_name if select_name in names else (names[0] if names else "")
        self._prov_profile_combo.blockSignals(True)
        self._prov_profile_combo.clear()
        self._prov_profile_combo.addItems(names)
        if target:
            self._prov_profile_combo.setCurrentText(target)
        self._prov_profile_combo.blockSignals(False)
        self._prov_delete_btn.setEnabled(len(names) > 1)
        if target:
            self._load_prov_profile_fields(target)

    def _load_prov_profile_fields(self, name: str) -> None:
        cfg = self._working_provider_profiles.get(name, {})
        self._selected_prov_prof_key = name
        self._prov_name_edit.setText(name)
        self._prov_url_edit.setText(str(cfg.get("base_url") or ""))
        self._prov_key_edit.setText(str(self._working_provider_keys.get(name) or ""))

        current_model = str(cfg.get("model") or "").strip()
        cached_models = self._models_cache.get(name, [])
        items: list[str] = []
        if current_model:
            items.append(current_model)
        for m in cached_models:
            if m not in items:
                items.append(m)
        self._prov_model_combo.blockSignals(True)
        self._prov_model_combo.clear()
        self._prov_model_combo.addItems(items)
        if current_model:
            self._prov_model_combo.setCurrentText(current_model)
        self._prov_model_combo.blockSignals(False)

        vision_model = str(cfg.get("vision_model") or "").strip()
        vis_items = [""]
        if vision_model and vision_model not in vis_items:
            vis_items.append(vision_model)
        for m in items:
            if m not in vis_items:
                vis_items.append(m)
        self._prov_vision_model_combo.blockSignals(True)
        self._prov_vision_model_combo.clear()
        self._prov_vision_model_combo.addItems(vis_items)
        self._prov_vision_model_combo.setCurrentText(vision_model)
        self._prov_vision_model_combo.blockSignals(False)

    def _set_prov_status(self, message: str, state: str = "info") -> None:
        self._prov_status_label.setProperty("state", state)
        self._prov_status_label.style().unpolish(self._prov_status_label)
        self._prov_status_label.style().polish(self._prov_status_label)
        self._prov_status_label.setText(message)
        self._prov_status_label.setVisible(bool(message))

    def _on_prov_profile_selected(self, name: str) -> None:
        if name and name in self._working_provider_profiles:
            self._load_prov_profile_fields(name)
            self._prov_status_label.hide()

    def _on_new_prov_profile(self) -> None:
        base = "New LLM Profile"
        candidate = base
        idx = 2
        while candidate in self._working_provider_profiles:
            candidate = f"{base} {idx}"
            idx += 1
        self._selected_prov_prof_key = None
        self._prov_name_edit.setText(candidate)
        self._prov_name_edit.selectAll()
        self._prov_name_edit.setFocus()
        self._prov_url_edit.setText("https://")
        self._prov_model_combo.clear()
        self._prov_model_combo.setCurrentText("")
        self._prov_vision_model_combo.clear()
        self._prov_vision_model_combo.setCurrentText("")
        self._prov_key_edit.clear()
        self._set_prov_status("Enter endpoint details and click Save Profile.", "info")

    def _commit_prov_profile_editor(self) -> tuple[bool, str]:
        name = self._prov_name_edit.text().strip()
        url = self._prov_url_edit.text().strip()
        model = self._prov_model_combo.currentText().strip()
        vision_model = self._prov_vision_model_combo.currentText().strip()
        api_key = self._prov_key_edit.text().strip()

        if not name:
            return False, "LLM profile name cannot be empty."
        if not url or not (url.startswith("http://") or url.startswith("https://")):
            return False, "Base URL must start with http:// or https://."
        if not model:
            return False, "Model name cannot be empty."

        old_key = self._selected_prov_prof_key
        old_cfg = self._working_provider_profiles.get(old_key or name, {})
        env_key = str(old_cfg.get("api_key_env") or "").strip()
        if api_key and not env_key:
            env_key = make_llm_env_key(name)

        entry = {
            "base_url": url,
            "model": model,
            "vision_model": vision_model,
            "api_key_env": env_key,
        }
        if old_key and old_key != name and old_key in self._working_provider_profiles:
            if name in self._working_provider_profiles:
                return False, f"LLM profile '{name}' already exists."
            rebuilt: dict[str, dict[str, str]] = {}
            for k, v in self._working_provider_profiles.items():
                rebuilt[name if k == old_key else k] = entry if k == old_key else v
            self._working_provider_profiles = rebuilt
            self._working_provider_keys.pop(old_key, None)
        else:
            self._working_provider_profiles[name] = entry

        self._working_provider_keys[name] = api_key
        self._selected_prov_prof_key = name
        self._populate_prov_profile_combo(select_name=name)
        return True, name

    def _on_save_prov_profile(self) -> None:
        ok, res = self._commit_prov_profile_editor()
        if not ok:
            self._set_prov_status(res, "error")
            return
        cfg = self._working_provider_profiles[res]
        api_key = self._working_provider_keys.get(res, "")
        try:
            saved = save_provider_profile(res, cfg, api_key=api_key if cfg.get("api_key_env") else None)
            self._working_provider_profiles[res] = saved
            self._set_prov_status(f"Saved LLM profile '{res}'.", "ok")
        except (OSError, ValueError) as exc:
            self._set_prov_status(f"Failed to save profile: {exc}", "error")

    def _on_delete_prov_profile(self) -> None:
        key = self._selected_prov_prof_key
        if not key or key not in self._working_provider_profiles:
            self._set_prov_status("Select a saved profile to delete.", "error")
            return
        if len(self._working_provider_profiles) <= 1:
            self._set_prov_status("Cannot delete the last remaining LLM profile.", "error")
            return
        try:
            delete_provider_profile(key)
        except (OSError, ValueError) as exc:
            self._set_prov_status(str(exc), "error")
            return
        self._working_provider_profiles.pop(key, None)
        self._working_provider_keys.pop(key, None)
        remaining = next(iter(self._working_provider_profiles.keys()))
        self._populate_prov_profile_combo(select_name=remaining)
        self._set_prov_status(f"Deleted LLM profile '{key}'.", "ok")

    def _build_stt_tab(self) -> QWidget:
        tab = QWidget(self)
        form = QFormLayout(tab)
        form.setContentsMargins(10, 12, 10, 10)
        form.setSpacing(8)

        stt_cfg = self._settings.get("stt", {})

        self._stt_profile_combo = QComboBox(tab)
        self._stt_profile_combo.currentTextChanged.connect(self._on_stt_profile_selected)
        form.addRow("STT profile:", self._stt_profile_combo)

        self._stt_name_edit = QLineEdit(tab)
        self._stt_name_edit.setPlaceholderText("e.g. Deepgram Nova-3 EN")
        form.addRow("Profile name:", self._stt_name_edit)

        self._stt_provider_combo = QComboBox(tab)
        self._stt_provider_combo.setEditable(True)
        self._stt_provider_combo.addItems(["deepgram"])
        form.addRow("Provider:", self._stt_provider_combo)

        self._stt_endpoint_edit = QLineEdit(tab)
        self._stt_endpoint_edit.setPlaceholderText(DEFAULT_STT["endpoint"])
        form.addRow("Endpoint URL:", self._stt_endpoint_edit)

        self._stt_model_combo = QComboBox(tab)
        self._stt_model_combo.setEditable(True)
        self._stt_model_combo.addItems(["nova-3", "nova-2", "enhanced", "base"])
        form.addRow("Model:", self._stt_model_combo)

        self._stt_lang_combo = QComboBox(tab)
        self._stt_lang_combo.setEditable(True)
        self._stt_lang_combo.addItems(["en", "id", "en-US", "en-GB", "vi", "multi"])
        form.addRow("Language:", self._stt_lang_combo)

        key_row, self._stt_key_edit, _ = _build_secret_row(
            initial_value="",
            placeholder="Stored safely in .env",
            parent=tab,
        )
        form.addRow("API Key:", key_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        new_btn = QPushButton("New", tab)
        new_btn.setObjectName("toggleBtn")
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.clicked.connect(self._on_new_stt_profile)
        btn_row.addWidget(new_btn)

        save_btn = QPushButton("Save Profile", tab)
        save_btn.setObjectName("toggleBtn")
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self._on_save_stt_profile)
        btn_row.addWidget(save_btn)

        self._stt_test_btn = QPushButton("Test Connection", tab)
        self._stt_test_btn.setObjectName("toggleBtn")
        self._stt_test_btn.setToolTip("Test STT endpoint and API key using current fields")
        self._stt_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stt_test_btn.clicked.connect(self._on_test_stt_connection)
        btn_row.addWidget(self._stt_test_btn)

        self._stt_delete_btn = QPushButton("Delete", tab)
        self._stt_delete_btn.setObjectName("deleteProfileBtn")
        self._stt_delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stt_delete_btn.clicked.connect(self._on_delete_stt_profile)
        btn_row.addWidget(self._stt_delete_btn)
        btn_row.addStretch(1)
        form.addRow("", btn_row)

        self._stt_status_label = QLabel("", tab)
        self._stt_status_label.setObjectName("providerStatusLabel")
        self._stt_status_label.setWordWrap(True)
        self._stt_status_label.hide()
        form.addRow("", self._stt_status_label)

        self._max_lines_spin = QSpinBox(tab)
        self._max_lines_spin.setRange(1, 50)
        self._max_lines_spin.setValue(int(stt_cfg.get("max_transcript_lines", 5)))
        form.addRow("Max transcript lines:", self._max_lines_spin)

        self._populate_stt_profile_combo(
            select_name=str(self._settings.get("active_stt_profile") or "")
        )
        return tab

    def _populate_stt_profile_combo(self, select_name: str = "") -> None:
        names = list(self._working_stt_profiles.keys())
        target = select_name if select_name in names else (names[0] if names else "")
        self._stt_profile_combo.blockSignals(True)
        self._stt_profile_combo.clear()
        self._stt_profile_combo.addItems(names)
        if target:
            self._stt_profile_combo.setCurrentText(target)
        self._stt_profile_combo.blockSignals(False)
        self._stt_delete_btn.setEnabled(len(names) > 1)
        if target:
            self._load_stt_profile_fields(target)

    def _load_stt_profile_fields(self, name: str) -> None:
        cfg = self._working_stt_profiles.get(name, {})
        self._selected_stt_prof_key = name
        self._stt_name_edit.setText(name)
        self._stt_provider_combo.setCurrentText(str(cfg.get("provider") or "deepgram"))
        self._stt_endpoint_edit.setText(str(cfg.get("endpoint") or DEFAULT_STT["endpoint"]))
        self._stt_model_combo.setCurrentText(str(cfg.get("model") or DEFAULT_STT["model"]))
        self._stt_lang_combo.setCurrentText(str(cfg.get("language") or "en"))
        self._stt_key_edit.setText(str(self._working_stt_keys.get(name) or ""))

    def _set_stt_status(self, message: str, state: str = "info") -> None:
        self._stt_status_label.setProperty("state", state)
        self._stt_status_label.style().unpolish(self._stt_status_label)
        self._stt_status_label.style().polish(self._stt_status_label)
        self._stt_status_label.setText(message)
        self._stt_status_label.setVisible(bool(message))

    def _on_stt_profile_selected(self, name: str) -> None:
        if name and name in self._working_stt_profiles:
            self._load_stt_profile_fields(name)
            self._stt_status_label.hide()

    def _on_new_stt_profile(self) -> None:
        base = "New STT Profile"
        candidate = base
        idx = 2
        while candidate in self._working_stt_profiles:
            candidate = f"{base} {idx}"
            idx += 1
        self._selected_stt_prof_key = None
        self._stt_name_edit.setText(candidate)
        self._stt_name_edit.selectAll()
        self._stt_name_edit.setFocus()
        self._stt_provider_combo.setCurrentText("deepgram")
        self._stt_endpoint_edit.setText(DEFAULT_STT["endpoint"])
        self._stt_model_combo.setCurrentText("nova-3")
        self._stt_lang_combo.setCurrentText("en")
        self._stt_key_edit.clear()
        self._set_stt_status("Enter STT settings and click Save Profile.", "info")

    def _commit_stt_profile_editor(self) -> tuple[bool, str]:
        name = self._stt_name_edit.text().strip()
        provider = self._stt_provider_combo.currentText().strip() or "deepgram"
        endpoint = self._stt_endpoint_edit.text().strip() or DEFAULT_STT["endpoint"]
        model = self._stt_model_combo.currentText().strip()
        language = self._stt_lang_combo.currentText().strip()
        api_key = self._stt_key_edit.text().strip()

        if not name:
            return False, "STT profile name cannot be empty."
        if not model:
            return False, "STT model cannot be empty."

        old_key = self._selected_stt_prof_key
        old_cfg = self._working_stt_profiles.get(old_key or name, {})
        env_key = str(old_cfg.get("api_key_env") or "").strip()
        if api_key and not env_key:
            env_key = make_stt_env_key(name)

        entry = {
            "provider": provider,
            "endpoint": endpoint,
            "model": model,
            "language": language,
            "api_key_env": env_key,
        }
        if old_key and old_key != name and old_key in self._working_stt_profiles:
            if name in self._working_stt_profiles:
                return False, f"STT profile '{name}' already exists."
            rebuilt: dict[str, dict[str, str]] = {}
            for k, v in self._working_stt_profiles.items():
                rebuilt[name if k == old_key else k] = entry if k == old_key else v
            self._working_stt_profiles = rebuilt
            self._working_stt_keys.pop(old_key, None)
        else:
            self._working_stt_profiles[name] = entry

        self._working_stt_keys[name] = api_key
        self._selected_stt_prof_key = name
        self._populate_stt_profile_combo(select_name=name)
        return True, name

    def _on_save_stt_profile(self) -> None:
        ok, res = self._commit_stt_profile_editor()
        if not ok:
            self._set_stt_status(res, "error")
            return
        cfg = self._working_stt_profiles[res]
        api_key = self._working_stt_keys.get(res, "")
        try:
            saved = save_stt_profile(res, cfg, api_key=api_key if cfg.get("api_key_env") else None)
            self._working_stt_profiles[res] = saved
            self._set_stt_status(f"Saved STT profile '{res}'.", "ok")
        except (OSError, ValueError) as exc:
            self._set_stt_status(f"Failed to save STT profile: {exc}", "error")

    def _on_delete_stt_profile(self) -> None:
        key = self._selected_stt_prof_key
        if not key or key not in self._working_stt_profiles:
            self._set_stt_status("Select a saved STT profile to delete.", "error")
            return
        if len(self._working_stt_profiles) <= 1:
            self._set_stt_status("Cannot delete the last remaining STT profile.", "error")
            return
        try:
            delete_stt_profile(key)
        except (OSError, ValueError) as exc:
            self._set_stt_status(str(exc), "error")
            return
        self._working_stt_profiles.pop(key, None)
        self._working_stt_keys.pop(key, None)
        remaining = next(iter(self._working_stt_profiles.keys()))
        self._populate_stt_profile_combo(select_name=remaining)
        self._set_stt_status(f"Deleted STT profile '{key}'.", "ok")

    def _build_profiles_tab(self) -> QWidget:
        tab = QWidget(self)
        root = QVBoxLayout(tab)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        splitter = QSplitter(Qt.Orientation.Horizontal, tab)
        splitter.setChildrenCollapsible(False)

        self._profile_list = QListWidget(splitter)
        self._profile_list.setObjectName("profileList")
        self._profile_list.setMinimumWidth(140)
        self._profile_list.setMaximumWidth(200)
        self._profile_list.currentTextChanged.connect(self._on_profile_selected)
        splitter.addWidget(self._profile_list)

        editor = QWidget(splitter)
        editor_layout = QVBoxLayout(editor)
        editor_layout.setContentsMargins(8, 0, 0, 0)
        editor_layout.setSpacing(6)

        name_row = QHBoxLayout()
        name_row.setSpacing(6)
        name_lbl = QLabel("Name:", editor)
        name_row.addWidget(name_lbl)
        self._profile_name_edit = QLineEdit(editor)
        self._profile_name_edit.setPlaceholderText("e.g. System Design")
        name_row.addWidget(self._profile_name_edit, stretch=1)
        editor_layout.addLayout(name_row)

        prompt_lbl = QLabel("Prompt context:", editor)
        editor_layout.addWidget(prompt_lbl)

        self._profile_prompt_edit = QTextEdit(editor)
        self._profile_prompt_edit.setObjectName("promptEdit")
        self._profile_prompt_edit.setPlaceholderText("System prompt instructions...")
        editor_layout.addWidget(self._profile_prompt_edit, stretch=1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)

        new_btn = QPushButton("New", editor)
        new_btn.setObjectName("toggleBtn")
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.clicked.connect(self._on_new_profile)
        btn_row.addWidget(new_btn)

        save_prof_btn = QPushButton("Save Profile", editor)
        save_prof_btn.setObjectName("toggleBtn")
        save_prof_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_prof_btn.clicked.connect(self._on_save_profile)
        btn_row.addWidget(save_prof_btn)

        self._delete_profile_btn = QPushButton("Delete", editor)
        self._delete_profile_btn.setObjectName("deleteProfileBtn")
        self._delete_profile_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delete_profile_btn.clicked.connect(self._on_delete_profile)
        btn_row.addWidget(self._delete_profile_btn)

        btn_row.addStretch(1)
        editor_layout.addLayout(btn_row)

        self._profile_status_label = QLabel("", editor)
        self._profile_status_label.setObjectName("providerStatusLabel")
        self._profile_status_label.setWordWrap(True)
        self._profile_status_label.hide()
        editor_layout.addWidget(self._profile_status_label)

        splitter.addWidget(editor)
        splitter.setSizes([155, 345])
        root.addWidget(splitter, stretch=1)

        self._populate_profile_list(
            select_name=str(self._settings.get("active_profile") or "")
        )
        return tab

    def _populate_profile_list(self, select_name: str = "") -> None:
        names = list(self._working_profiles.keys())
        self._profile_list.blockSignals(True)
        self._profile_list.clear()
        self._profile_list.addItems(names)
        target = select_name if select_name in names else (names[0] if names else "")
        if target:
            self._profile_list.setCurrentRow(names.index(target))
            self._selected_profile_key = target
            self._profile_name_edit.setText(target)
            self._profile_prompt_edit.setPlainText(self._working_profiles[target])
        else:
            self._selected_profile_key = None
            self._profile_name_edit.clear()
            self._profile_prompt_edit.clear()
        self._profile_list.blockSignals(False)
        self._delete_profile_btn.setEnabled(len(names) > 1)
        self._sync_general_profile_combo(preferred=target)

    def _sync_general_profile_combo(self, preferred: str = "") -> None:
        if not hasattr(self, "_profile_combo"):
            return
        names = list(self._working_profiles.keys())
        current = self._profile_combo.currentText().strip()
        self._profile_combo.blockSignals(True)
        self._profile_combo.clear()
        self._profile_combo.addItems(names)
        if current in names:
            self._profile_combo.setCurrentText(current)
        elif preferred in names:
            self._profile_combo.setCurrentText(preferred)
        elif names:
            self._profile_combo.setCurrentIndex(0)
        self._profile_combo.blockSignals(False)

    def _set_profile_status(self, message: str, state: str = "info") -> None:
        self._profile_status_label.setProperty("state", state)
        self._profile_status_label.style().unpolish(self._profile_status_label)
        self._profile_status_label.style().polish(self._profile_status_label)
        self._profile_status_label.setText(message)
        self._profile_status_label.setVisible(bool(message))

    def _on_profile_selected(self, name: str) -> None:
        if not name or name not in self._working_profiles:
            return
        self._selected_profile_key = name
        self._profile_name_edit.setText(name)
        self._profile_prompt_edit.setPlainText(self._working_profiles[name])
        self._profile_status_label.hide()

    def _on_new_profile(self) -> None:
        base = "New Profile"
        candidate = base
        idx = 2
        while candidate in self._working_profiles:
            candidate = f"{base} {idx}"
            idx += 1
        self._selected_profile_key = None
        self._profile_list.clearSelection()
        self._profile_name_edit.setText(candidate)
        self._profile_name_edit.selectAll()
        self._profile_name_edit.setFocus()
        self._profile_prompt_edit.clear()
        self._set_profile_status("Enter prompt context and click Save Profile.", "info")

    def _commit_profile_editor(self) -> tuple[bool, str]:
        name = self._profile_name_edit.text().strip()
        prompt = self._profile_prompt_edit.toPlainText().strip()
        if not name:
            return False, "Profile name cannot be empty."
        if not prompt:
            return False, "Prompt context cannot be empty."

        old_key = self._selected_profile_key
        if old_key and old_key != name and old_key in self._working_profiles:
            if name in self._working_profiles:
                return False, f"Profile '{name}' already exists."
            rebuilt: dict[str, str] = {}
            for k, v in self._working_profiles.items():
                if k == old_key:
                    rebuilt[name] = prompt
                else:
                    rebuilt[k] = v
            self._working_profiles = rebuilt
            if self._profile_combo.currentText() == old_key:
                self._sync_general_profile_combo(preferred=name)
                self._profile_combo.setCurrentText(name)
        else:
            self._working_profiles[name] = prompt

        self._selected_profile_key = name
        self._populate_profile_list(select_name=name)
        return True, name

    def _on_save_profile(self) -> None:
        ok, result = self._commit_profile_editor()
        if not ok:
            self._set_profile_status(result, "error")
            return
        try:
            save_profiles(self._working_profiles)
        except (OSError, ValueError) as exc:
            self._set_profile_status(f"Failed to save profiles: {exc}", "error")
            return
        self._set_profile_status(f"Saved profile '{result}'.", "ok")

    def _on_delete_profile(self) -> None:
        key = self._selected_profile_key
        if not key or key not in self._working_profiles:
            self._set_profile_status("Select a saved profile to delete.", "error")
            return
        if len(self._working_profiles) <= 1:
            self._set_profile_status("Cannot delete the last remaining profile.", "error")
            return
        del self._working_profiles[key]
        remaining = next(iter(self._working_profiles.keys()))
        self._populate_profile_list(select_name=remaining)
        try:
            save_profiles(self._working_profiles)
            self._set_profile_status(f"Deleted profile '{key}'.", "ok")
        except (OSError, ValueError) as exc:
            self._set_profile_status(f"Failed to save deletion: {exc}", "error")

    def _add_shortcut_row(
        self,
        form: QFormLayout,
        key: str,
        label: str,
        description: str,
        current_value: str,
        parent: QWidget,
    ) -> QLineEdit:
        container = QWidget(parent)
        col = QVBoxLayout(container)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(2)

        edit = QLineEdit(format_hotkey_display(current_value), container)
        edit.setPlaceholderText(format_hotkey_display(DEFAULT_HOTKEYS[key]))
        col.addWidget(edit)

        desc_lbl = QLabel(description, container)
        desc_lbl.setObjectName("hintLabel")
        col.addWidget(desc_lbl)

        form.addRow(f"{label}:", container)
        self._hotkey_edits[key] = edit
        return edit

    def _add_shortcut_section(self, form: QFormLayout, title: str, parent: QWidget) -> None:
        lbl = QLabel(title, parent)
        lbl.setObjectName("sectionHeader")
        form.addRow(lbl)

    def _build_shortcuts_tab(self) -> QWidget:
        tab = QWidget(self)
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(8, 8, 8, 8)
        outer.setSpacing(6)

        scroll = QScrollArea(tab)
        scroll.setObjectName("shortcutsScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)

        content = QWidget(scroll)
        content.setObjectName("shortcutsContent")
        form = QFormLayout(content)
        form.setContentsMargins(4, 2, 10, 6)
        form.setSpacing(7)

        hotkeys_cfg = self._settings.get("hotkeys")
        hotkeys = hotkeys_cfg if isinstance(hotkeys_cfg, dict) else {}

        def _val(key: str) -> str:
            return str(hotkeys.get(key) if key in hotkeys else DEFAULT_HOTKEYS[key])

        self._add_shortcut_section(form, "Actions", content)
        for key, label, desc in (
            ("answer_last", "Answer Last", "Send rolling transcript buffer to the active LLM"),
            ("toggle_listen", "Listen / Stop", "Toggle system audio capture & live STT"),
            ("toggle_overlay", "Show / Hide", "Toggle overlay visibility"),
            (
                "toggle_click_through",
                "Toggle Click-Through (Ghost Mode)",
                "Let mouse clicks pass through the overlay to windows underneath",
            ),
            ("capture_screen", "Capture Full Screen", "Hide overlay briefly, capture monitor, and ask vision model"),
            ("capture_region", "Capture Region", "Drag-select a screen region and ask vision model"),
            ("new_session", "New Session", "Clear view and start a fresh history session"),
        ):
            self._add_shortcut_row(form, key, label, desc, _val(key), content)

        self._add_shortcut_section(form, "Scrolling", content)
        for key, label, desc in (
            ("scroll_up", "Scroll Up", "Scroll the Q&A answer pane up by ~120 px"),
            ("scroll_down", "Scroll Down", "Scroll the Q&A answer pane down by ~120 px"),
        ):
            self._add_shortcut_row(form, key, label, desc, _val(key), content)

        self._add_shortcut_section(form, "Display / Text", content)
        for key, label, desc in (
            ("font_size_up", "Font Size Up", "Increase Q&A text size by 1 pt (10–24 pt)"),
            ("font_size_down", "Font Size Down", "Decrease Q&A text size by 1 pt (10–24 pt)"),
        ):
            self._add_shortcut_row(form, key, label, desc, _val(key), content)

        self._add_shortcut_section(form, "Window Position & Size", content)
        for key, label, desc in (
            ("move_up", "Move Up", "Move overlay up by 40 px"),
            ("move_down", "Move Down", "Move overlay down by 40 px"),
            ("move_left", "Move Left", "Move overlay left by 40 px"),
            ("move_right", "Move Right", "Move overlay right by 40 px"),
            ("resize_wider", "Resize Wider", "Increase overlay width by 40 px"),
            ("resize_narrower", "Resize Narrower", "Decrease overlay width by 40 px"),
            ("resize_taller", "Resize Taller", "Increase overlay height by 40 px"),
            ("resize_shorter", "Resize Shorter", "Decrease overlay height by 40 px"),
        ):
            self._add_shortcut_row(form, key, label, desc, _val(key), content)

        scroll.setWidget(content)
        outer.addWidget(scroll, stretch=1)

        note = QLabel(
            "Accepts formats like Ctrl+Shift+Space or <ctrl>+<alt>+<up>. "
            "Leave a shortcut blank to disable it.",
            tab,
        )
        note.setObjectName("hintLabel")
        note.setWordWrap(True)
        outer.addWidget(note)

        btn_row = QHBoxLayout()
        reset_btn = QPushButton("Reset Defaults", tab)
        reset_btn.setObjectName("toggleBtn")
        reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        reset_btn.clicked.connect(self._on_reset_shortcuts)
        btn_row.addWidget(reset_btn)
        btn_row.addStretch(1)
        outer.addLayout(btn_row)

        return tab

    def _on_reset_shortcuts(self) -> None:
        for key, default_combo in DEFAULT_HOTKEYS.items():
            edit = self._hotkey_edits.get(key)
            if edit is not None:
                edit.setText(format_hotkey_display(default_combo))

    def _build_general_tab(self) -> QWidget:
        tab = QWidget(self)
        form = QFormLayout(tab)
        form.setContentsMargins(10, 12, 10, 10)
        form.setSpacing(9)

        self._profile_combo = QComboBox(tab)
        profiles = list(self._working_profiles.keys())
        self._profile_combo.addItems(profiles)
        active_profile = str(self._settings.get("active_profile") or "")
        if active_profile in profiles:
            self._profile_combo.setCurrentText(active_profile)
        elif profiles:
            self._profile_combo.setCurrentIndex(0)
        form.addRow("Active profile:", self._profile_combo)

        self._timeout_spin = QDoubleSpinBox(tab)
        self._timeout_spin.setRange(1.0, 120.0)
        self._timeout_spin.setSingleStep(1.0)
        self._timeout_spin.setDecimals(1)
        self._timeout_spin.setSuffix(" s")
        self._timeout_spin.setValue(float(self._settings.get("timeout_sec", 12)))
        form.addRow("Request timeout:", self._timeout_spin)

        self._stealth_checkbox = QCheckBox(
            "Exclude overlay from screen capture (Windows 11)", tab
        )
        self._stealth_checkbox.setChecked(self._stealth_mode)
        form.addRow("Stealth mode:", self._stealth_checkbox)

        # Opacity / Transparency threshold slider (25% - 100%)
        opacity_col = QWidget(tab)
        op_vbox = QVBoxLayout(opacity_col)
        op_vbox.setContentsMargins(0, 0, 0, 0)
        op_vbox.setSpacing(2)

        opacity_row = QHBoxLayout()
        opacity_row.setContentsMargins(0, 0, 0, 0)
        opacity_row.setSpacing(8)

        initial_opacity = float(self._settings.get("opacity", DEFAULT_OPACITY))
        initial_pct = max(0, min(100, round(initial_opacity * 100)))

        self._opacity_slider = QSlider(Qt.Orientation.Horizontal, opacity_col)
        self._opacity_slider.setRange(0, 100)
        self._opacity_slider.setValue(initial_pct)
        self._opacity_slider.setTickPosition(QSlider.TickPosition.TicksBelow)
        self._opacity_slider.setTickInterval(20)
        opacity_row.addWidget(self._opacity_slider, stretch=1)

        self._opacity_value_label = QLabel(f"{initial_pct}%", opacity_col)
        self._opacity_value_label.setFixedWidth(40)
        self._opacity_value_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self._opacity_slider.valueChanged.connect(
            lambda val: self._opacity_value_label.setText(f"{val}%")
        )
        opacity_row.addWidget(self._opacity_value_label)
        op_vbox.addLayout(opacity_row)

        ticks_row = QHBoxLayout()
        ticks_row.setContentsMargins(0, 0, 44, 0)
        for text, align in (
            ("0% Clear", Qt.AlignmentFlag.AlignLeft),
            ("35% Subtle", Qt.AlignmentFlag.AlignCenter),
            ("70% Balanced", Qt.AlignmentFlag.AlignCenter),
            ("100% Solid", Qt.AlignmentFlag.AlignRight),
        ):
            lbl = QLabel(text, opacity_col)
            lbl.setObjectName("thresholdLabel")
            lbl.setAlignment(align)
            ticks_row.addWidget(lbl, stretch=1)
        op_vbox.addLayout(ticks_row)

        form.addRow("Opacity:", opacity_col)

        # Font Size control (10 - 24 pt)
        self._font_size_spin = QSpinBox(tab)
        self._font_size_spin.setRange(MIN_FONT_SIZE, MAX_FONT_SIZE)
        self._font_size_spin.setSuffix(" pt")
        self._font_size_spin.setValue(
            max(
                MIN_FONT_SIZE,
                min(MAX_FONT_SIZE, int(self._settings.get("font_size", DEFAULT_FONT_SIZE))),
            )
        )
        form.addRow("Font size:", self._font_size_spin)

        ghost_combo = format_hotkey_display(
            str((self._settings.get("hotkeys") or {}).get("toggle_click_through") or DEFAULT_HOTKEYS["toggle_click_through"])
        ) or "Ctrl+Shift+G"
        ghost_note = QLabel(
            f"Click-Through (Ghost Mode): Press {ghost_combo} at any time to toggle "
            "click-through on/off so you never get locked out of clicking the overlay.",
            tab,
        )
        ghost_note.setObjectName("hintLabel")
        ghost_note.setWordWrap(True)
        form.addRow("", ghost_note)

        note = QLabel(
            "Changes apply immediately when saved—no restart required.",
            tab,
        )
        note.setObjectName("hintLabel")
        note.setWordWrap(True)
        form.addRow("", note)

        return tab

    def _is_signed_in(self) -> bool:
        return bool(
            self._token_store.get_jwt() or self._token_store.get_session_token()
        )

    def _effective_api_url(self) -> str:
        return (
            self._api_base_url_edit.text().strip()
            or os.environ.get("API_BASE_URL")
            or get_auth_pref(API_BASE_URL_KEY, "")
            or MANAGED_API_BASE_URL
        ).rstrip("/")

    def _effective_auth_url(self) -> str:
        return (
            self._auth_base_url_edit.text().strip()
            or os.environ.get("AUTH_BASE_URL")
            or get_auth_pref(AUTH_BASE_URL_KEY, "")
        ).rstrip("/")

    def _effective_web_app_url(self) -> str:
        return (
            self._web_app_url_edit.text().strip()
            or os.environ.get("WEB_APP_URL")
            or get_auth_pref(WEB_APP_URL_KEY, "")
            or DEFAULT_WEB_APP_URL
        ).rstrip("/")

    def _effective_login_url(self) -> str:
        explicit = (
            os.environ.get("LOGIN_URL")
            or get_auth_pref(LOGIN_URL_KEY, "")
        ).strip()
        if explicit:
            return explicit
        return f"{self._effective_web_app_url()}/login"

    def _on_tab_changed(self, index: int) -> None:
        if (
            index == 0
            and self._selected_auth_mode() == "pro"
            and self._is_signed_in()
        ):
            self._fetch_entitlements()

    def _build_account_tab(self) -> QWidget:
        tab = QWidget(self)
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(0, 6, 0, 0)
        outer.setSpacing(10)

        # Clean 3-state Account & Quota Card
        card = QFrame(tab)
        card.setObjectName("membershipCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(10)

        self._account_stack = QStackedWidget(card)

        # State 0: Signed out
        signed_out = QWidget(self._account_stack)
        so_layout = QVBoxLayout(signed_out)
        so_layout.setContentsMargins(0, 0, 0, 0)
        so_layout.setSpacing(8)

        so_title = QLabel("Pro Account (Managed)", signed_out)
        so_title.setObjectName("cardTitle")
        so_layout.addWidget(so_title)

        so_pitch = QLabel(
            "Sign in to use managed Auto-Answer without managing API keys.\n"
            "Local STT stays on your device — only transcript text is sent.",
            signed_out,
        )
        so_pitch.setObjectName("cardSubtitle")
        so_pitch.setWordWrap(True)
        so_layout.addWidget(so_pitch)

        so_btns = QHBoxLayout()
        so_btns.setSpacing(8)
        self._signin_btn = QPushButton("Sign in with Browser", signed_out)
        self._signin_btn.setObjectName("primaryActionBtn")
        self._signin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._signin_btn.clicked.connect(self._on_sign_in_clicked)
        so_btns.addWidget(self._signin_btn)

        self._signin_cancel_btn = QPushButton("Cancel", signed_out)
        self._signin_cancel_btn.setObjectName("toggleBtn")
        self._signin_cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._signin_cancel_btn.clicked.connect(self._on_cancel_sign_in)
        self._signin_cancel_btn.hide()
        so_btns.addWidget(self._signin_cancel_btn)
        so_btns.addStretch(1)
        so_layout.addLayout(so_btns)
        so_layout.addStretch(1)
        self._account_stack.addWidget(signed_out)

        # State 1: Signed in (Free)
        trial_page = QWidget(self._account_stack)
        tr_layout = QVBoxLayout(trial_page)
        tr_layout.setContentsMargins(0, 0, 0, 0)
        tr_layout.setSpacing(8)

        tr_hdr = QHBoxLayout()
        tr_hdr.setSpacing(8)
        self._trial_email_label = QLabel("Signed in", trial_page)
        self._trial_email_label.setObjectName("cardTitle")
        tr_hdr.addWidget(self._trial_email_label)
        tr_hdr.addStretch(1)
        trial_badge = QLabel("Free", trial_page)
        trial_badge.setObjectName("trialBadge")
        tr_hdr.addWidget(trial_badge)
        tr_layout.addLayout(tr_hdr)

        self._trial_quota_label = QLabel("Checking quota...", trial_page)
        self._trial_quota_label.setObjectName("cardSubtitle")
        tr_layout.addWidget(self._trial_quota_label)

        self._trial_progress = QProgressBar(trial_page)
        self._trial_progress.setObjectName("quotaProgress")
        self._trial_progress.setTextVisible(False)
        self._trial_progress.setFixedHeight(8)
        self._trial_progress.setRange(0, 1)
        self._trial_progress.setValue(0)
        tr_layout.addWidget(self._trial_progress)

        tr_btns = QHBoxLayout()
        tr_btns.setSpacing(8)
        upgrade_btn = QPushButton("Upgrade to Pro", trial_page)
        upgrade_btn.setObjectName("primaryActionBtn")
        upgrade_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        upgrade_btn.clicked.connect(self._on_upgrade_clicked)
        tr_btns.addWidget(upgrade_btn)

        refresh_trial_btn = QPushButton("Refresh", trial_page)
        refresh_trial_btn.setObjectName("toggleBtn")
        refresh_trial_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        refresh_trial_btn.clicked.connect(self._fetch_entitlements)
        tr_btns.addWidget(refresh_trial_btn)

        tr_btns.addStretch(1)
        signout_trial_btn = QPushButton("Sign out", trial_page)
        signout_trial_btn.setObjectName("deleteProfileBtn")
        signout_trial_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        signout_trial_btn.clicked.connect(self._on_sign_out_clicked)
        tr_btns.addWidget(signout_trial_btn)
        tr_layout.addLayout(tr_btns)
        tr_layout.addStretch(1)
        self._account_stack.addWidget(trial_page)

        # State 2: Signed in (Pro)
        pro_page = QWidget(self._account_stack)
        pr_layout = QVBoxLayout(pro_page)
        pr_layout.setContentsMargins(0, 0, 0, 0)
        pr_layout.setSpacing(8)

        pr_hdr = QHBoxLayout()
        pr_hdr.setSpacing(8)
        self._pro_email_label = QLabel("Signed in", pro_page)
        self._pro_email_label.setObjectName("cardTitle")
        pr_hdr.addWidget(self._pro_email_label)
        pr_hdr.addStretch(1)
        pro_badge = QLabel("Pro", pro_page)
        pro_badge.setObjectName("proBadge")
        pr_hdr.addWidget(pro_badge)
        pr_layout.addLayout(pr_hdr)

        self._pro_quota_label = QLabel("Checking quota...", pro_page)
        self._pro_quota_label.setObjectName("cardSubtitle")
        pr_layout.addWidget(self._pro_quota_label)

        self._pro_progress = QProgressBar(pro_page)
        self._pro_progress.setObjectName("quotaProgress")
        self._pro_progress.setTextVisible(False)
        self._pro_progress.setFixedHeight(8)
        self._pro_progress.setRange(0, 1)
        self._pro_progress.setValue(0)
        pr_layout.addWidget(self._pro_progress)

        self._pro_renew_label = QLabel("Renewal: Active", pro_page)
        self._pro_renew_label.setObjectName("hintLabel")
        pr_layout.addWidget(self._pro_renew_label)

        pr_btns = QHBoxLayout()
        pr_btns.setSpacing(8)
        refresh_pro_btn = QPushButton("Refresh", pro_page)
        refresh_pro_btn.setObjectName("toggleBtn")
        refresh_pro_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        refresh_pro_btn.clicked.connect(self._fetch_entitlements)
        pr_btns.addWidget(refresh_pro_btn)

        pr_btns.addStretch(1)
        signout_pro_btn = QPushButton("Sign out", pro_page)
        signout_pro_btn.setObjectName("deleteProfileBtn")
        signout_pro_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        signout_pro_btn.clicked.connect(self._on_sign_out_clicked)
        pr_btns.addWidget(signout_pro_btn)
        pr_layout.addLayout(pr_btns)
        pr_layout.addStretch(1)
        self._account_stack.addWidget(pro_page)

        card_layout.addWidget(self._account_stack)
        outer.addWidget(card)

        self._auth_status_label = QLabel("", tab)
        self._auth_status_label.setObjectName("providerStatusLabel")
        self._auth_status_label.setWordWrap(True)
        self._auth_status_label.hide()
        outer.addWidget(self._auth_status_label)

        # Collapsible Advanced section (collapsed by default)
        self._adv_toggle_btn = QPushButton("▸ Advanced", tab)
        self._adv_toggle_btn.setObjectName("advToggleBtn")
        self._adv_toggle_btn.setCheckable(True)
        self._adv_toggle_btn.setChecked(False)
        self._adv_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._adv_toggle_btn.toggled.connect(self._on_adv_toggled)
        outer.addWidget(self._adv_toggle_btn, alignment=Qt.AlignmentFlag.AlignLeft)

        self._adv_panel = QWidget(tab)
        adv_form = QFormLayout(self._adv_panel)
        adv_form.setContentsMargins(6, 2, 6, 4)
        adv_form.setSpacing(6)

        default_api_url = (
            os.environ.get("API_BASE_URL")
            or get_auth_pref(API_BASE_URL_KEY, "")
            or MANAGED_API_BASE_URL
        )
        self._api_base_url_edit = QLineEdit(default_api_url, self._adv_panel)
        self._api_base_url_edit.setPlaceholderText(MANAGED_API_BASE_URL)
        adv_form.addRow("API Base URL:", self._api_base_url_edit)

        default_auth_url = (
            os.environ.get("AUTH_BASE_URL")
            or get_auth_pref(AUTH_BASE_URL_KEY, "")
        )
        self._auth_base_url_edit = QLineEdit(default_auth_url, self._adv_panel)
        self._auth_base_url_edit.setPlaceholderText("Optional: Neon Auth URL for 401 refresh")
        adv_form.addRow("Auth Base URL:", self._auth_base_url_edit)

        default_web_app_url = (
            os.environ.get("WEB_APP_URL")
            or get_auth_pref(WEB_APP_URL_KEY, "")
            or DEFAULT_WEB_APP_URL
        )
        self._web_app_url_edit = QLineEdit(default_web_app_url, self._adv_panel)
        self._web_app_url_edit.setPlaceholderText(DEFAULT_WEB_APP_URL)
        adv_form.addRow("Web App URL:", self._web_app_url_edit)

        self._adv_panel.hide()
        outer.addWidget(self._adv_panel)
        outer.addStretch(1)

        self._refresh_membership_card()
        return tab

    def _on_adv_toggled(self, checked: bool) -> None:
        self._adv_panel.setVisible(checked)
        self._adv_toggle_btn.setText(
            "▾ Advanced" if checked else "▸ Advanced"
        )

    def _set_auth_status(self, message: str, state: str = "info") -> None:
        if not message:
            self._auth_status_label.hide()
            return
        self._auth_status_label.setText(message)
        self._auth_status_label.setProperty("state", state)
        self._auth_status_label.style().unpolish(self._auth_status_label)
        self._auth_status_label.style().polish(self._auth_status_label)
        self._auth_status_label.show()

    def _refresh_membership_card(self) -> None:
        if not self._is_signed_in():
            self._account_stack.setCurrentIndex(0)
            return

        data = self._entitlements_cache
        name = str(data.get("name") or "").strip()
        email = str(data.get("email") or get_auth_pref(ACCOUNT_EMAIL_KEY, "") or "").strip()
        if name and email and name.lower() != email.lower():
            display_user = f"{name} ({email})"
        else:
            display_user = email or name or "Signed in"

        plan_tier = str(data.get("plan_tier") or "free").strip().lower()
        remaining, quota = compute_quota_counts(data)
        if remaining is not None and quota is not None:
            quota_text = f"{remaining} / {quota} Auto-Answers remaining"
        elif remaining is not None:
            quota_text = f"{remaining} Auto-Answers remaining"
        else:
            quota_text = "Checking quota..."

        if plan_tier in {"pro", "paid", "team", "enterprise"}:
            self._pro_email_label.setText(display_user)
            self._pro_quota_label.setText(quota_text)
            if quota is not None and remaining is not None:
                self._pro_progress.setRange(0, max(1, quota))
                self._pro_progress.setValue(min(remaining, max(1, quota)))
            period_end = data.get("current_period_end")
            self._pro_renew_label.setText(
                f"Renews: {str(period_end)[:10]}" if period_end else "Renewal: Active"
            )
            self._account_stack.setCurrentIndex(2)
        else:
            self._trial_email_label.setText(display_user)
            self._trial_quota_label.setText(quota_text)
            if quota is not None and remaining is not None:
                self._trial_progress.setRange(0, max(1, quota))
                self._trial_progress.setValue(min(remaining, max(1, quota)))
            self._account_stack.setCurrentIndex(1)

    def _fetch_entitlements(self) -> None:
        if not self._is_signed_in():
            self._refresh_membership_card()
            return
        if self._entitlements_worker is not None and self._entitlements_worker.isRunning():
            return

        self._api_client.configure(
            api_base_url=self._effective_api_url(),
            auth_base_url=self._effective_auth_url(),
        )
        worker = EntitlementsWorker(self._api_client, parent=self)
        worker.loaded.connect(self._on_entitlements_loaded)
        worker.failed.connect(self._on_entitlements_failed)
        worker.auth_expired.connect(self._on_entitlements_auth_expired)
        self._entitlements_worker = worker
        worker.start()

    def _cleanup_entitlements_worker(self) -> None:
        worker = self._entitlements_worker
        self._entitlements_worker = None
        if worker is not None:
            worker.deleteLater()

    def _on_entitlements_loaded(self, data: dict[str, Any]) -> None:
        self._cleanup_entitlements_worker()
        self._entitlements_cache = dict(data)
        email = str(data.get("email") or "").strip()
        if email:
            set_auth_pref(ACCOUNT_EMAIL_KEY, email)
        upgrade_url = str(data.get("upgrade_url") or "").strip()
        if upgrade_url:
            self._upgrade_url = upgrade_url
            set_auth_pref(UPGRADE_URL_KEY, upgrade_url)
        self._set_auth_status("")
        self._refresh_membership_card()
        self.entitlements_updated.emit(self._entitlements_cache)

    def _on_entitlements_failed(self, message: str) -> None:
        self._cleanup_entitlements_worker()
        self._set_auth_status(f"Could not refresh plan status: {message}", state="error")
        self._refresh_membership_card()

    def _on_entitlements_auth_expired(self, message: str) -> None:
        self._cleanup_entitlements_worker()
        self._entitlements_cache.clear()
        self._set_auth_status("Session expired — please sign in again", state="error")
        self._refresh_membership_card()
        self.auth_changed.emit()

    def _on_sign_in_clicked(self) -> None:
        if self._browser_auth is not None and self._browser_auth.is_running:
            return
        login_url = self._effective_login_url()
        try:
            self._api_client.configure(
                api_base_url=self._effective_api_url(),
                auth_base_url=self._effective_auth_url(),
            )
            session = BrowserAuthSession(token_store=self._token_store, parent=self)
            session.succeeded.connect(self._on_browser_auth_succeeded)
            session.failed.connect(self._on_browser_auth_failed)
            session.cancelled.connect(self._on_browser_auth_cancelled)
            self._browser_auth = session
            session.start(login_url=login_url, timeout_sec=180.0, open_browser=True)
        except Exception as exc:
            self._browser_auth = None
            self._set_auth_status(f"Could not start browser sign-in: {exc}", state="error")
            return

        self._signin_btn.setEnabled(False)
        self._signin_btn.setText("Waiting for browser sign-in...")
        self._signin_cancel_btn.show()
        self._set_auth_status("Waiting for browser sign-in...", state="info")

    def _on_cancel_sign_in(self) -> None:
        if self._browser_auth is not None:
            self._browser_auth.cancel(emit_signal=True)

    def _reset_signin_button(self) -> None:
        self._signin_btn.setEnabled(True)
        self._signin_btn.setText("Sign in with Browser")
        self._signin_cancel_btn.hide()

    def _on_browser_auth_succeeded(self, result: dict[str, Any]) -> None:
        self._browser_auth = None
        self._reset_signin_button()
        self._set_auth_status("Signed in successfully.", state="ok")
        self._refresh_membership_card()
        self._fetch_entitlements()
        self.auth_changed.emit()

    def _on_browser_auth_failed(self, message: str) -> None:
        self._browser_auth = None
        self._reset_signin_button()
        self._set_auth_status(message, state="error")

    def _on_browser_auth_cancelled(self) -> None:
        self._browser_auth = None
        self._reset_signin_button()
        self._set_auth_status("Sign-in cancelled.", state="info")

    def _on_upgrade_clicked(self) -> None:
        url = (
            str(self._upgrade_url or "").strip()
            or get_auth_pref(UPGRADE_URL_KEY, f"{self._effective_web_app_url()}/dashboard")
        )
        if url.startswith(("http://", "https://")):
            QDesktopServices.openUrl(QUrl(url))

    def _on_sign_out_clicked(self) -> None:
        if self._browser_auth is not None:
            self._browser_auth.cancel(emit_signal=False)
            self._browser_auth = None
        self._token_store.clear_jwt()
        self._token_store.clear_session_token()
        set_auth_pref(ACCOUNT_EMAIL_KEY, "")
        set_auth_mode("byok")
        self._entitlements_cache.clear()
        self._reset_signin_button()
        self._set_auth_status("Signed out.", state="info")
        self._refresh_membership_card()
        self.auth_changed.emit()

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QDialog {
                background-color: #161920;
                color: #E4E8F1;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 12px;
            }
            QTabWidget::pane {
                background-color: #1C2029;
                border: 1px solid rgba(255, 255, 255, 24);
                border-radius: 6px;
                top: -1px;
            }
            QTabBar::tab {
                background-color: #13161C;
                color: #9AA4B8;
                border: 1px solid rgba(255, 255, 255, 18);
                border-bottom: none;
                border-top-left-radius: 5px;
                border-top-right-radius: 5px;
                padding: 5px 14px;
                margin-right: 2px;
                font-size: 11px;
                font-weight: 600;
            }
            QTabBar::tab:selected {
                background-color: #1C2029;
                color: #F0F3F9;
            }
            QLabel {
                color: #D2D8E6;
                font-size: 12px;
            }
            QLabel#hintLabel {
                color: #8A93A5;
                font-size: 11px;
            }
            QLabel#thresholdLabel {
                color: #7D8698;
                font-size: 9px;
            }
            QLabel#sectionHeader {
                color: #7AA7FF;
                font-size: 11px;
                font-weight: 700;
                padding-top: 6px;
                padding-bottom: 2px;
            }
            QScrollArea#shortcutsScroll, QWidget#shortcutsContent {
                background-color: transparent;
                border: none;
            }
            QLabel#pathLabel {
                color: #7D8698;
                font-size: 10px;
            }
            QLabel#errorLabel {
                color: #FF7B7B;
                font-size: 11px;
            }
            QLabel#providerStatusLabel {
                color: #8A93A5;
                font-size: 11px;
            }
            QLabel#providerStatusLabel[state="ok"] {
                color: #6FD19E;
            }
            QLabel#providerStatusLabel[state="error"] {
                color: #FF7B7B;
            }
            QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit {
                background-color: #252A36;
                color: #F0F3F9;
                border: 1px solid rgba(255, 255, 255, 26);
                border-radius: 5px;
                padding: 4px 7px;
                font-size: 12px;
            }
            QListWidget#profileList {
                background-color: #161920;
                color: #DCE2EE;
                border: 1px solid rgba(255, 255, 255, 22);
                border-radius: 5px;
                padding: 3px;
                outline: none;
            }
            QListWidget#profileList::item {
                padding: 5px 7px;
                border-radius: 4px;
            }
            QListWidget#profileList::item:selected {
                background-color: #2E4B7A;
                color: #FFFFFF;
            }
            QTextEdit#promptEdit {
                font-family: "Cascadia Code", "Consolas", monospace;
                font-size: 11px;
            }
            QPushButton#deleteProfileBtn {
                background-color: rgba(160, 48, 48, 185);
                color: #FFFFFF;
                border: 1px solid rgba(255, 120, 120, 80);
                border-radius: 5px;
                padding: 4px 10px;
                font-size: 11px;
            }
            QPushButton#deleteProfileBtn:hover {
                background-color: rgba(196, 58, 58, 225);
            }
            QPushButton#deleteProfileBtn:disabled {
                background-color: rgba(160, 48, 48, 65);
                color: rgba(255, 255, 255, 120);
            }
            QComboBox QLineEdit {
                background-color: transparent;
                border: none;
                padding: 0px;
            }
            QLineEdit:focus, QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus {
                border: 1px solid rgba(98, 150, 255, 190);
            }
            QComboBox QAbstractItemView {
                background-color: #1C2029;
                color: #E2E6F0;
                selection-background-color: #2E4B7A;
                border: 1px solid rgba(255, 255, 255, 30);
            }
            QCheckBox {
                color: #DCE2EE;
                spacing: 6px;
            }
            QPushButton#toggleBtn, QPushButton#cancelBtn {
                background-color: #2A2E3A;
                color: #D0D7E5;
                border: 1px solid rgba(255, 255, 255, 24);
                border-radius: 5px;
                padding: 4px 10px;
                font-size: 11px;
            }
            QPushButton#toggleBtn:hover, QPushButton#cancelBtn:hover {
                background-color: #383E4E;
                color: #FFFFFF;
            }
            QPushButton#saveBtn {
                background-color: #3B76E0;
                color: #FFFFFF;
                border: none;
                border-radius: 5px;
                padding: 5px 16px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#saveBtn:hover {
                background-color: #4C86F0;
            }
            QFrame#membershipCard {
                background-color: #161B26;
                border: 1px solid rgba(148, 163, 184, 48);
                border-radius: 10px;
            }
            QLabel#cardTitle {
                color: #F8FAFC;
                font-size: 14px;
                font-weight: 700;
            }
            QLabel#cardSubtitle {
                color: #A7B3C8;
                font-size: 12px;
            }
            QLabel#trialBadge {
                background-color: rgba(59, 130, 246, 45);
                color: #93C5FD;
                border: 1px solid rgba(96, 165, 250, 120);
                border-radius: 9px;
                padding: 2px 9px;
                font-size: 10px;
                font-weight: 700;
            }
            QLabel#proBadge {
                background-color: rgba(16, 185, 129, 45);
                color: #6EE7B7;
                border: 1px solid rgba(52, 211, 153, 130);
                border-radius: 9px;
                padding: 2px 9px;
                font-size: 10px;
                font-weight: 700;
            }
            QProgressBar#quotaProgress {
                background-color: #252A36;
                border: none;
                border-radius: 4px;
            }
            QProgressBar#quotaProgress::chunk {
                background-color: #3B76E0;
                border-radius: 4px;
            }
            QPushButton#primaryActionBtn {
                background-color: #3B76E0;
                color: #FFFFFF;
                border: none;
                border-radius: 6px;
                padding: 6px 16px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#primaryActionBtn:hover {
                background-color: #4C86F0;
            }
            QPushButton#primaryActionBtn:disabled {
                background-color: rgba(59, 118, 224, 120);
                color: rgba(255, 255, 255, 180);
            }
            QPushButton#advToggleBtn {
                background-color: transparent;
                color: #8A93A5;
                border: none;
                padding: 2px 0px;
                font-size: 11px;
                font-weight: 600;
            }
            QPushButton#advToggleBtn:hover {
                color: #CBD5E1;
            }
            """
        )

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        if self._stealth_mode and not self._affinity_applied and sys.platform == "win32":
            self._affinity_applied = True
            try:
                from ctypes import wintypes

                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
                user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
                user32.SetWindowDisplayAffinity(
                    wintypes.HWND(int(self.winId())),
                    wintypes.DWORD(WDA_EXCLUDEFROMCAPTURE),
                )
            except Exception:
                pass

    def _on_load_models_clicked(self) -> None:
        profile_name = self._prov_name_edit.text().strip() or self._prov_profile_combo.currentText().strip() or "default"
        if profile_name in self._fetch_workers and self._fetch_workers[profile_name].isRunning():
            return

        url = self._prov_url_edit.text().strip()
        api_key = self._prov_key_edit.text().strip()

        if not url or not (url.startswith("http://") or url.startswith("https://")):
            self._set_prov_status(
                "Enter a valid http:// or https:// endpoint URL first.",
                state="error",
            )
            return

        self._prov_load_btn.setEnabled(False)
        self._prov_load_btn.setText("Reloading...")
        self._set_prov_status("Reloading models from endpoint...", state="info")

        worker = ModelFetchWorker(
            provider_name=profile_name,
            provider_cfg={"url": url, "api_key": api_key},
            timeout_sec=8,
            parent=self,
        )
        worker.models_loaded.connect(self._on_models_loaded)
        worker.fetch_failed.connect(self._on_models_fetch_failed)
        self._fetch_workers[profile_name] = worker
        worker.start()

    def _cleanup_fetch_worker(self, provider_name: str) -> None:
        self._prov_load_btn.setEnabled(True)
        self._prov_load_btn.setText("Reload Models")
        worker = self._fetch_workers.pop(provider_name, None)
        if worker is not None:
            worker.deleteLater()

    def _on_test_llm_connection(self) -> None:
        if self._llm_test_worker is not None and self._llm_test_worker.isRunning():
            return
        cfg = {
            "base_url": self._prov_url_edit.text().strip(),
            "model": self._prov_model_combo.currentText().strip(),
            "api_key": self._prov_key_edit.text().strip(),
        }
        self._prov_test_btn.setEnabled(False)
        self._prov_test_btn.setText("Testing...")
        self._set_prov_status("Testing connection...", state="info")
        worker = ConnectionTestWorker(test_provider_connection, cfg, timeout_sec=8, parent=self)
        worker.result_ready.connect(self._on_llm_test_finished)
        self._llm_test_worker = worker
        worker.start()

    def _on_llm_test_finished(self, ok: bool, message: str) -> None:
        self._prov_test_btn.setEnabled(True)
        self._prov_test_btn.setText("Test Connection")
        self._set_prov_status(message, state="ok" if ok else "error")
        if self._llm_test_worker is not None:
            w = self._llm_test_worker
            self._llm_test_worker = None
            w.deleteLater()

    def _on_test_stt_connection(self) -> None:
        if self._stt_test_worker is not None and self._stt_test_worker.isRunning():
            return
        cfg = {
            "provider": self._stt_provider_combo.currentText().strip() or "deepgram",
            "endpoint": self._stt_endpoint_edit.text().strip() or DEFAULT_STT["endpoint"],
            "model": self._stt_model_combo.currentText().strip() or DEFAULT_STT["model"],
            "language": self._stt_lang_combo.currentText().strip(),
            "api_key": self._stt_key_edit.text().strip(),
        }
        self._stt_test_btn.setEnabled(False)
        self._stt_test_btn.setText("Testing...")
        self._set_stt_status("Testing STT connection...", state="info")
        worker = ConnectionTestWorker(test_stt_connection, cfg, timeout_sec=8, parent=self)
        worker.result_ready.connect(self._on_stt_test_finished)
        self._stt_test_worker = worker
        worker.start()

    def _on_stt_test_finished(self, ok: bool, message: str) -> None:
        self._stt_test_btn.setEnabled(True)
        self._stt_test_btn.setText("Test Connection")
        self._set_stt_status(message, state="ok" if ok else "error")
        if self._stt_test_worker is not None:
            w = self._stt_test_worker
            self._stt_test_worker = None
            w.deleteLater()

    def _on_models_loaded(self, provider_name: str, models: list[Any]) -> None:
        clean_models = sorted({str(m).strip() for m in models if str(m).strip()})
        current_text = self._prov_model_combo.currentText().strip()
        self._prov_model_combo.blockSignals(True)
        self._prov_model_combo.clear()
        items = list(clean_models)
        if current_text and current_text not in items:
            items.insert(0, current_text)
        self._prov_model_combo.addItems(items)
        if current_text:
            self._prov_model_combo.setCurrentText(current_text)
        elif items:
            self._prov_model_combo.setCurrentIndex(0)
        self._prov_model_combo.blockSignals(False)

        current_vision = self._prov_vision_model_combo.currentText().strip()
        vis_items = [""]
        if current_vision and current_vision not in vis_items:
            vis_items.append(current_vision)
        for m in clean_models:
            if m not in vis_items:
                vis_items.append(m)
        self._prov_vision_model_combo.blockSignals(True)
        self._prov_vision_model_combo.clear()
        self._prov_vision_model_combo.addItems(vis_items)
        self._prov_vision_model_combo.setCurrentText(current_vision)
        self._prov_vision_model_combo.blockSignals(False)

        self._models_cache[provider_name] = clean_models
        try:
            save_models_cache(self._models_cache)
            self._set_prov_status(f"Loaded {len(clean_models)} models.", state="ok")
        except OSError as exc:
            self._set_prov_status(
                f"Loaded {len(clean_models)} models (cache save failed: {exc}).",
                state="error",
            )
        self._cleanup_fetch_worker(provider_name)

    def _on_models_fetch_failed(self, provider_name: str, error_message: str) -> None:
        self._set_prov_status(error_message, state="error")
        self._cleanup_fetch_worker(provider_name)

    def _stop_fetch_workers(self) -> None:
        for name in list(self._fetch_workers.keys()):
            worker = self._fetch_workers.pop(name, None)
            if worker is None:
                continue
            try:
                worker.models_loaded.disconnect(self._on_models_loaded)
                worker.fetch_failed.disconnect(self._on_models_fetch_failed)
            except TypeError:
                pass
            if worker.isRunning():
                if not worker.wait(500):
                    worker.terminate()
                    worker.wait(500)
            worker.deleteLater()

        if self._browser_auth is not None:
            self._browser_auth.cancel(emit_signal=False)
            self._browser_auth = None

        if self._entitlements_worker is not None:
            worker = self._entitlements_worker
            self._entitlements_worker = None
            for sig, slot in (
                (worker.loaded, self._on_entitlements_loaded),
                (worker.failed, self._on_entitlements_failed),
                (worker.auth_expired, self._on_entitlements_auth_expired),
            ):
                try:
                    sig.disconnect(slot)
                except TypeError:
                    pass
            if worker.isRunning():
                if not worker.wait(500):
                    worker.terminate()
                    worker.wait(500)
            worker.deleteLater()

        for attr, slot in (
            ("_llm_test_worker", self._on_llm_test_finished),
            ("_stt_test_worker", self._on_stt_test_finished),
        ):
            worker = getattr(self, attr, None)
            if worker is not None:
                setattr(self, attr, None)
                try:
                    worker.result_ready.disconnect(slot)
                except TypeError:
                    pass
                if worker.isRunning():
                    if not worker.wait(500):
                        worker.terminate()
                        worker.wait(500)
                worker.deleteLater()

    def _show_error(self, message: str, tab_index: int) -> None:
        self._tabs.setCurrentIndex(tab_index)
        self._error_label.setText(message)
        self._error_label.show()

    def _on_save(self) -> None:
        self._error_label.hide()

        selected_mode = self._selected_auth_mode()
        if selected_mode == "byok":
            ok, msg = self._commit_prov_profile_editor()
            if not ok:
                self._show_error(msg, 0)
                return
            active_provider_profile = msg
        else:
            active_provider_profile = (
                self._prov_profile_combo.currentText().strip()
                or str(self._settings.get("active_provider_profile") or "")
            )

        ok, msg = self._commit_stt_profile_editor()
        if not ok:
            self._show_error(msg, 1)
            return
        active_stt_profile = msg

        new_secrets: dict[str, str] = {}
        for pname, pcfg in self._working_provider_profiles.items():
            env_key = str(pcfg.get("api_key_env") or "").strip()
            raw_key = str(self._working_provider_keys.get(pname) or "").strip()
            if raw_key and not env_key:
                env_key = make_llm_env_key(pname)
                pcfg["api_key_env"] = env_key
            if env_key:
                new_secrets[env_key] = raw_key

        for sname, scfg in self._working_stt_profiles.items():
            env_key = str(scfg.get("api_key_env") or "").strip()
            raw_key = str(self._working_stt_keys.get(sname) or "").strip()
            if raw_key and not env_key:
                env_key = make_stt_env_key(sname)
                scfg["api_key_env"] = env_key
            if env_key:
                new_secrets[env_key] = raw_key

        # Commit any in-progress prompt profile edits before saving.
        if self._profile_name_edit.text().strip() or self._profile_prompt_edit.toPlainText().strip():
            ok, msg = self._commit_profile_editor()
            if not ok:
                self._show_error(msg, 2)
                return

        active_profile = self._profile_combo.currentText().strip()
        if not active_profile or active_profile not in self._working_profiles:
            if self._working_profiles:
                active_profile = next(iter(self._working_profiles.keys()))
            else:
                self._show_error("Please create at least one profile.", 2)
                return

        existing_hotkeys = self._settings.get("hotkeys")
        new_hotkeys: dict[str, str] = (
            dict(existing_hotkeys) if isinstance(existing_hotkeys, dict) else {}
        )
        seen_combos: dict[str, str] = {}
        for key, edit in self._hotkey_edits.items():
            raw_combo = edit.text().strip()
            if not raw_combo:
                new_hotkeys[key] = ""
                continue
            try:
                normalized = normalize_hotkey(raw_combo)
            except ValueError as exc:
                self._show_error(f"Invalid shortcut for '{key}': {exc}", 3)
                return
            if normalized in seen_combos:
                other = seen_combos[normalized]
                self._show_error(
                    f"Shortcut '{edit.text().strip()}' is assigned to both '{other}' and '{key}'.",
                    3,
                )
                return
            seen_combos[normalized] = key
            new_hotkeys[key] = normalized

        latest_settings = load_settings(repo_config_path=self._base_dir / "config.json")
        active_stt_cfg = self._working_stt_profiles[active_stt_profile]
        timeout_val = float(self._timeout_spin.value())
        new_settings: dict[str, Any] = {
            "active_provider": str(latest_settings.get("active_provider") or "ollama"),
            "active_provider_profile": active_provider_profile,
            "active_stt_profile": active_stt_profile,
            "active_profile": active_profile,
            "timeout_sec": int(timeout_val) if timeout_val.is_integer() else timeout_val,
            "stealth_mode": self._stealth_checkbox.isChecked(),
            "opacity": round(self._opacity_slider.value() / 100.0, 2),
            "font_size": int(self._font_size_spin.value()),
            "click_through": bool(latest_settings.get("click_through", False)),
            "providers": dict(latest_settings.get("providers") or {}),
            "provider_profiles": self._working_provider_profiles,
            "stt_profiles": self._working_stt_profiles,
            "stt": {
                "active_stt": active_stt_cfg.get("provider", "deepgram"),
                "model": active_stt_cfg.get("model", DEFAULT_STT["model"]),
                "language": active_stt_cfg.get("language", DEFAULT_STT["language"]),
                "max_transcript_lines": int(self._max_lines_spin.value()),
            },
            "hotkeys": new_hotkeys,
        }
        for gkey in ("window_x", "window_y", "window_w", "window_h"):
            if gkey in latest_settings:
                new_settings[gkey] = latest_settings[gkey]

        api_base_url = self._api_base_url_edit.text().strip()
        if api_base_url and not api_base_url.startswith(("http://", "https://")):
            self._show_error(
                "API Base URL must start with http:// or https://.",
                self._account_tab_index,
            )
            return
        auth_base_url = self._auth_base_url_edit.text().strip()
        if auth_base_url and not auth_base_url.startswith(("http://", "https://")):
            self._show_error(
                "Auth Base URL must start with http:// or https://.",
                self._account_tab_index,
            )
            return
        web_app_url = self._web_app_url_edit.text().strip()
        if web_app_url and not web_app_url.startswith(("http://", "https://")):
            self._show_error(
                "Web App URL must start with http:// or https://.",
                self._account_tab_index,
            )
            return

        set_auth_mode(selected_mode)
        set_auth_pref(API_BASE_URL_KEY, api_base_url or MANAGED_API_BASE_URL)
        set_auth_pref(AUTH_BASE_URL_KEY, auth_base_url)
        set_auth_pref(WEB_APP_URL_KEY, web_app_url or DEFAULT_WEB_APP_URL)

        try:
            save_profiles(self._working_profiles)
            merged_config = save_config(new_settings, new_secrets)
        except (OSError, ValueError) as exc:
            self._show_error(f"Failed to save settings: {exc}", self._tabs.currentIndex())
            return

        self._stop_fetch_workers()
        self.auth_changed.emit()
        self.settings_saved.emit(merged_config)
        self.accept()

    def reject(self) -> None:
        self._stop_fetch_workers()
        super().reject()

    def closeEvent(self, event: Any) -> None:
        self._stop_fetch_workers()
        super().closeEvent(event)
