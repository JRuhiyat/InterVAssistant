"""Dark-themed Interview History browser dialog for copilot-lite."""

from __future__ import annotations

import ctypes
import html
import sys
from typing import Any

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from backend.history_manager import (
    delete_session,
    get_history_dir,
    list_sessions,
    load_session,
)

WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _format_timestamp_short(iso_ts: str) -> str:
    text = str(iso_ts or "").strip()
    if "T" in text:
        return text.replace("T", " ")[:19]
    return text[:19] if text else "Unknown time"


def _format_time_only(iso_ts: str) -> str:
    text = str(iso_ts or "").strip()
    if "T" in text:
        return text.split("T", 1)[1][:8]
    return text[:8]


def _render_session_html(session: dict[str, Any]) -> str:
    """Build clean dark-themed HTML preview for a session's Q&A entries."""
    entries = session.get("entries") or []
    if not entries:
        return (
            '<div style="color:#8A93A5; font-style:italic; padding:8px;">'
            "No Q&amp;A entries in this session."
            "</div>"
        )

    blocks: list[str] = []
    for idx, entry in enumerate(entries):
        if not isinstance(entry, dict):
            continue
        ts = html.escape(_format_time_only(str(entry.get("timestamp") or "")))
        q_text = html.escape(str(entry.get("question") or "")).replace("\n", "<br>")
        a_text = html.escape(str(entry.get("answer") or "")).replace("\n", "<br>")
        is_error = str(entry.get("status") or "ok") == "error"

        if idx > 0:
            blocks.append(
                '<hr style="border:none; border-top:1px solid #2C3240; margin:10px 0;">'
            )

        ts_html = f'<span style="color:#7D889D; font-weight:700;">[{ts}]</span> ' if ts else ""
        answer_color = "#FF8B8B" if is_error else "#E4E8F1"
        label_color = "#FF6B6B" if is_error else "#6FD19E"
        label_text = "A (error):" if is_error else "A:"

        blocks.append(
            f'<div style="margin-bottom:4px;">{ts_html}'
            f'<span style="color:#7AA7FF; font-weight:700;">Q:</span> '
            f'<span style="color:#F0F3F9; font-weight:600;">{q_text}</span></div>'
            f'<div style="color:{label_color}; font-weight:700; margin-top:2px;">{label_text}</div>'
            f'<div style="color:{answer_color}; white-space:pre-wrap; '
            f'font-family:Cascadia Code, Consolas, monospace; margin-top:2px;">{a_text}</div>'
        )
    return "".join(blocks)


class HistoryDialog(QDialog):
    """Browse, preview, load, and delete past interview sessions."""

    session_selected = pyqtSignal(dict)

    def __init__(self, stealth_mode: bool = True, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._stealth_mode = stealth_mode
        self._affinity_applied = False
        self._sessions: list[dict[str, Any]] = []
        self._current_session: dict[str, Any] | None = None

        self.setWindowTitle("copilot-lite — Interview History")
        self.setModal(True)
        self.resize(680, 440)
        self.setMinimumSize(540, 340)

        self._build_ui()
        self._apply_styles()
        self._refresh_sessions()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # Top summary bar
        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(0, 0, 0, 0)
        summary_row.setSpacing(8)

        self._summary_label = QLabel("Total Interviews: 0", self)
        self._summary_label.setObjectName("summaryLabel")
        summary_row.addWidget(self._summary_label)

        summary_row.addStretch(1)

        path_label = QLabel(str(get_history_dir()), self)
        path_label.setObjectName("pathLabel")
        path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        summary_row.addWidget(path_label)

        root.addLayout(summary_row)

        # Split pane: session list (left) + preview (right)
        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)

        self._list = QListWidget(splitter)
        self._list.setObjectName("sessionList")
        self._list.setMinimumWidth(210)
        self._list.currentRowChanged.connect(self._on_row_changed)
        self._list.itemDoubleClicked.connect(lambda _item: self._on_load_clicked())
        splitter.addWidget(self._list)

        self._preview = QTextEdit(splitter)
        self._preview.setObjectName("previewBox")
        self._preview.setReadOnly(True)
        self._preview.setPlaceholderText("Select a session to preview its Q&A log...")
        splitter.addWidget(self._preview)

        splitter.setSizes([240, 420])
        root.addWidget(splitter, stretch=1)

        # Bottom action buttons
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(8)

        self._load_btn = QPushButton("Load in Overlay", self)
        self._load_btn.setObjectName("loadBtn")
        self._load_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._load_btn.clicked.connect(self._on_load_clicked)
        btn_row.addWidget(self._load_btn)

        self._delete_btn = QPushButton("Delete", self)
        self._delete_btn.setObjectName("deleteBtn")
        self._delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delete_btn.clicked.connect(self._on_delete_clicked)
        btn_row.addWidget(self._delete_btn)

        btn_row.addStretch(1)

        close_btn = QPushButton("Close", self)
        close_btn.setObjectName("closeBtn")
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.clicked.connect(self.reject)
        btn_row.addWidget(close_btn)

        root.addLayout(btn_row)

    def _apply_styles(self) -> None:
        self.setStyleSheet(
            """
            QDialog {
                background-color: #161920;
                color: #E4E8F1;
                font-family: "Segoe UI", system-ui, sans-serif;
                font-size: 12px;
            }
            QLabel#summaryLabel {
                color: #F0F3F9;
                font-size: 13px;
                font-weight: 600;
            }
            QLabel#pathLabel {
                color: #7D8698;
                font-size: 10px;
            }
            QListWidget#sessionList {
                background-color: #1C2029;
                color: #DCE2EE;
                border: 1px solid rgba(255, 255, 255, 22);
                border-radius: 6px;
                padding: 4px;
                outline: none;
            }
            QListWidget#sessionList::item {
                padding: 6px 8px;
                border-radius: 4px;
                margin-bottom: 2px;
            }
            QListWidget#sessionList::item:hover {
                background-color: #252B38;
            }
            QListWidget#sessionList::item:selected {
                background-color: #2E4B7A;
                color: #FFFFFF;
            }
            QTextEdit#previewBox {
                background-color: #12141A;
                color: #E4E8F1;
                border: 1px solid rgba(255, 255, 255, 22);
                border-radius: 6px;
                padding: 8px;
                font-size: 12px;
                selection-background-color: #2E4B7A;
            }
            QPushButton#loadBtn {
                background-color: #3B76E0;
                color: #FFFFFF;
                border: none;
                border-radius: 5px;
                padding: 5px 14px;
                font-size: 12px;
                font-weight: 600;
            }
            QPushButton#loadBtn:hover {
                background-color: #4C86F0;
            }
            QPushButton#loadBtn:disabled {
                background-color: rgba(59, 118, 224, 90);
                color: rgba(255, 255, 255, 140);
            }
            QPushButton#deleteBtn {
                background-color: rgba(160, 48, 48, 190);
                color: #FFFFFF;
                border: 1px solid rgba(255, 120, 120, 80);
                border-radius: 5px;
                padding: 5px 12px;
                font-size: 12px;
            }
            QPushButton#deleteBtn:hover {
                background-color: rgba(196, 58, 58, 230);
            }
            QPushButton#deleteBtn:disabled {
                background-color: rgba(160, 48, 48, 70);
                color: rgba(255, 255, 255, 120);
            }
            QPushButton#closeBtn {
                background-color: #2A2E3A;
                color: #D0D7E5;
                border: 1px solid rgba(255, 255, 255, 24);
                border-radius: 5px;
                padding: 5px 14px;
                font-size: 12px;
            }
            QPushButton#closeBtn:hover {
                background-color: #383E4E;
                color: #FFFFFF;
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

    def _refresh_sessions(self) -> None:
        self._sessions = list_sessions()
        self._list.clear()
        self._current_session = None
        self._preview.clear()

        total = len(self._sessions)
        self._summary_label.setText(f"Total Interviews: {total}")

        if total == 0:
            self._preview.setHtml(
                '<div style="color:#8A93A5; font-style:italic; padding:8px;">'
                "No interview sessions recorded yet."
                "</div>"
            )
            self._load_btn.setEnabled(False)
            self._delete_btn.setEnabled(False)
            return

        for meta in self._sessions:
            when = _format_timestamp_short(meta.get("started_at", ""))
            profile = meta.get("profile", "backend.md")
            count = int(meta.get("entry_count", 0))
            noun = "Q&A" if count == 1 else "Q&As"
            item = QListWidgetItem(f"{when}\n{profile}  •  {count} {noun}")
            item.setData(Qt.ItemDataRole.UserRole, meta["id"])
            self._list.addItem(item)

        self._list.setCurrentRow(0)

    def _on_row_changed(self, row: int) -> None:
        if row < 0 or row >= len(self._sessions):
            self._current_session = None
            self._preview.clear()
            self._load_btn.setEnabled(False)
            self._delete_btn.setEnabled(False)
            return

        session_id = self._sessions[row]["id"]
        try:
            session = load_session(session_id)
        except (OSError, ValueError) as exc:
            self._current_session = None
            self._preview.setPlainText(f"Failed to load session: {exc}")
            self._load_btn.setEnabled(False)
            self._delete_btn.setEnabled(True)
            return

        self._current_session = session
        self._preview.setHtml(_render_session_html(session))
        self._load_btn.setEnabled(True)
        self._delete_btn.setEnabled(True)

    def _on_load_clicked(self) -> None:
        if self._current_session is None:
            return
        self.session_selected.emit(self._current_session)
        self.accept()

    def _on_delete_clicked(self) -> None:
        row = self._list.currentRow()
        if row < 0 or row >= len(self._sessions):
            return
        session_id = self._sessions[row]["id"]
        when = _format_timestamp_short(self._sessions[row].get("started_at", ""))

        reply = QMessageBox.question(
            self,
            "Delete Session",
            f"Delete interview session from {when}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        delete_session(session_id)
        self._refresh_sessions()
