"""Dark-themed PyQt6 modal displayed when a Pro account hits HTTP 402 quota."""

from __future__ import annotations

from typing import Any

# pyrefly: ignore [missing-import]
from PyQt6.QtCore import QUrl
# pyrefly: ignore [missing-import]
from PyQt6.QtGui import QDesktopServices
# pyrefly: ignore [missing-import]
from PyQt6.QtWidgets import QMessageBox, QWidget

MANAGED_API_BASE_URL = "https://intervassistant-api.jajangruhiyatif.workers.dev"


def parse_me_profile(payload: Any) -> dict[str, str]:
    """Extract normalized ``email`` and ``name`` strings from a ``GET /v1/me`` response."""
    if not isinstance(payload, dict):
        return {"email": "", "name": ""}

    nested: dict[str, Any] = {}
    for key in ("user", "data", "profile"):
        candidate = payload.get(key)
        if isinstance(candidate, dict):
            nested = candidate
            break

    def _pick(field: str) -> str:
        val = payload.get(field)
        if val in (None, ""):
            val = nested.get(field)
        return str(val or "").strip()

    email = _pick("email")
    name = _pick("name") or _pick("display_name") or _pick("full_name")
    return {"email": email, "name": name}


def compute_quota_counts(entitlements: dict[str, Any] | None) -> tuple[int | None, int | None]:
    """Return ``(remaining, auto_answer_quota)`` ints from entitlements, or ``(None, None)``."""
    if not isinstance(entitlements, dict):
        return None, None

    raw_quota = entitlements.get("auto_answer_quota")
    raw_used = entitlements.get("used_this_period")
    raw_rem = entitlements.get("remaining")

    quota: int | None = None
    if raw_quota is not None:
        try:
            quota = max(0, int(raw_quota))
        except (TypeError, ValueError):
            quota = None

    remaining: int | None = None
    if raw_rem is not None:
        try:
            remaining = max(0, int(raw_rem))
        except (TypeError, ValueError):
            remaining = None
    elif quota is not None and raw_used is not None:
        try:
            used = max(0, int(raw_used))
            remaining = max(0, quota - used)
        except (TypeError, ValueError):
            remaining = None

    return remaining, quota


def format_mode_badge(
    mode: str,
    remaining: int | None = None,
    signed_in: bool = False,
) -> str:
    """Format the compact overlay header mode badge text."""
    if str(mode or "byok").strip().lower() != "pro":
        return "BYOK"
    if not signed_in:
        return "Pro · Sign in"
    if remaining is not None:
        return f"Pro · {max(0, int(remaining))} left"
    return "Pro"


def show_quota_exceeded_dialog(
    parent: QWidget | None,
    quota_info: dict[str, Any],
    upgrade_url: str = "",
) -> str:
    """Display the HTTP 402 quota usage modal.

    Returns:
        ``"switch_to_byok"``, ``"upgrade"``, or ``"close"``.
    """
    plan_tier = str(quota_info.get("plan_tier") or "unknown")
    quota = quota_info.get("auto_answer_quota", 0)
    used = quota_info.get("used_this_period", 0)
    remaining = quota_info.get("remaining", 0)
    period_end = str(quota_info.get("current_period_end") or "N/A")
    effective_upgrade_url = str(quota_info.get("upgrade_url") or upgrade_url or "").strip()

    msg = QMessageBox(parent)
    msg.setWindowTitle("Pro Quota Exceeded")
    msg.setIcon(QMessageBox.Icon.Warning)
    msg.setText(f"You've reached your auto-answer quota for the <b>{plan_tier}</b> plan.")
    msg.setInformativeText(
        f"Used this period: {used} / {quota}\n"
        f"Remaining: {remaining}\n"
        f"Resets: {period_end}\n\n"
        "Your local BYOK key was not used."
    )
    msg.setStyleSheet(
        """
        QMessageBox {
            background-color: #161920;
            color: #F8FAFC;
            font-family: "Segoe UI", system-ui, sans-serif;
            font-size: 12px;
        }
        QLabel {
            color: #E2E8F0;
        }
        QPushButton {
            background-color: #2A2E3A;
            color: #F8FAFC;
            border: 1px solid rgba(148, 163, 184, 80);
            border-radius: 5px;
            padding: 5px 12px;
            font-size: 11px;
            font-weight: 600;
        }
        QPushButton:hover {
            background-color: #3B4254;
        }
        """
    )

    switch_btn = msg.addButton("Switch to BYOK", QMessageBox.ButtonRole.ActionRole)
    upgrade_btn = msg.addButton("Upgrade Plan", QMessageBox.ButtonRole.ActionRole)
    msg.addButton("Close", QMessageBox.ButtonRole.RejectRole)

    msg.exec()
    clicked = msg.clickedButton()
    if clicked is switch_btn:
        return "switch_to_byok"
    if clicked is upgrade_btn:
        if effective_upgrade_url.startswith(("http://", "https://")):
            QDesktopServices.openUrl(QUrl(effective_upgrade_url))
        return "upgrade"
    return "close"


def show_reauth_required_dialog(
    parent: QWidget | None,
    reason: str,
) -> str:
    """Display a non-crashing prompt when Pro auth expires or requires re-sign-in.

    Returns:
        ``"open_settings"``, ``"switch_to_byok"``, or ``"close"``.
    """
    msg = QMessageBox(parent)
    msg.setWindowTitle("Pro Sign-In Required")
    msg.setIcon(QMessageBox.Icon.Information)
    msg.setText("Session expired — please sign in again.")
    msg.setInformativeText(
        f"{reason}\n\n"
        "Open the Account panel to re-authenticate with your browser, "
        "or switch back to BYOK (Local Keys)."
    )
    msg.setStyleSheet(
        """
        QMessageBox {
            background-color: #161920;
            color: #F8FAFC;
            font-family: "Segoe UI", system-ui, sans-serif;
            font-size: 12px;
        }
        QLabel {
            color: #E2E8F0;
        }
        QPushButton {
            background-color: #2A2E3A;
            color: #F8FAFC;
            border: 1px solid rgba(148, 163, 184, 80);
            border-radius: 5px;
            padding: 5px 12px;
            font-size: 11px;
            font-weight: 600;
        }
        QPushButton:hover {
            background-color: #3B4254;
        }
        """
    )

    open_settings_btn = msg.addButton("Open Account", QMessageBox.ButtonRole.ActionRole)
    switch_btn = msg.addButton("Switch to BYOK", QMessageBox.ButtonRole.ActionRole)
    msg.addButton("Close", QMessageBox.ButtonRole.RejectRole)

    msg.exec()
    clicked = msg.clickedButton()
    if clicked is open_settings_btn:
        return "open_settings"
    if clicked is switch_btn:
        return "switch_to_byok"
    return "close"
