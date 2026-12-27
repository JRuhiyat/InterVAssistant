"""Dark-themed settings dialog for copilot-lite with hot-reload support."""

from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt, QThread, pyqtSignal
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

from backend.audio_listener import test_stt_connection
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


class SettingsDialog(QDialog):
    """Three-tab dark settings dialog persisting to %APPDATA%\\copilot-lite\\."""

    settings_saved = pyqtSignal(dict)

    def __init__(self, base_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._base_dir = base_dir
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

    def _build_providers_tab(self) -> QWidget:
        tab = QWidget(self)
        form = QFormLayout(tab)
        form.setContentsMargins(10, 12, 10, 10)
        form.setSpacing(8)

        self._prov_profile_combo = QComboBox(tab)
        self._prov_profile_combo.currentTextChanged.connect(self._on_prov_profile_selected)
        form.addRow("Profile:", self._prov_profile_combo)

        self._prov_name_edit = QLineEdit(tab)
        self._prov_name_edit.setPlaceholderText("e.g. Groq Fast")
        form.addRow("Profile name:", self._prov_name_edit)

        self._prov_url_edit = QLineEdit(tab)
        self._prov_url_edit.setPlaceholderText("https://.../v1/chat/completions")
        form.addRow("Base URL:", self._prov_url_edit)

        model_row = QWidget(tab)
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

        vision_col = QWidget(tab)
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
            parent=tab,
        )
        form.addRow("API Key:", key_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(6)
        new_btn = QPushButton("New", tab)
        new_btn.setObjectName("toggleBtn")
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.clicked.connect(self._on_new_prov_profile)
        btn_row.addWidget(new_btn)

        save_btn = QPushButton("Save Profile", tab)
        save_btn.setObjectName("toggleBtn")
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.clicked.connect(self._on_save_prov_profile)
        btn_row.addWidget(save_btn)

        self._prov_test_btn = QPushButton("Test Connection", tab)
        self._prov_test_btn.setObjectName("toggleBtn")
        self._prov_test_btn.setToolTip("Test connectivity and API key using current fields")
        self._prov_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prov_test_btn.clicked.connect(self._on_test_llm_connection)
        btn_row.addWidget(self._prov_test_btn)

        self._prov_delete_btn = QPushButton("Delete", tab)
        self._prov_delete_btn.setObjectName("deleteProfileBtn")
        self._prov_delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._prov_delete_btn.clicked.connect(self._on_delete_prov_profile)
        btn_row.addWidget(self._prov_delete_btn)
        btn_row.addStretch(1)
        form.addRow("", btn_row)

        self._prov_status_label = QLabel("", tab)
        self._prov_status_label.setObjectName("providerStatusLabel")
        self._prov_status_label.setWordWrap(True)
        self._prov_status_label.hide()
        form.addRow("", self._prov_status_label)

        self._populate_prov_profile_combo(
            select_name=str(self._settings.get("active_provider_profile") or "")
        )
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

        ok, msg = self._commit_prov_profile_editor()
        if not ok:
            self._show_error(msg, 0)
            return
        active_provider_profile = msg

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

        try:
            save_profiles(self._working_profiles)
            merged_config = save_config(new_settings, new_secrets)
        except (OSError, ValueError) as exc:
            self._show_error(f"Failed to save settings: {exc}", self._tabs.currentIndex())
            return

        self._stop_fetch_workers()
        self.settings_saved.emit(merged_config)
        self.accept()

    def reject(self) -> None:
        self._stop_fetch_workers()
        super().reject()

    def closeEvent(self, event: Any) -> None:
        self._stop_fetch_workers()
        super().closeEvent(event)
