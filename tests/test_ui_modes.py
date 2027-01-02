from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

if "PyQt6" not in sys.modules:
    qtcore = types.ModuleType("PyQt6.QtCore")

    class _DummyQObject:
        def __init__(self, *args, **kwargs) -> None:
            pass

    class _DummyQSettings:
        def __init__(self, *args, **kwargs) -> None:
            self._data: dict[str, object] = {}

        def value(self, key: str, default=None, type=None):
            return self._data.get(key, default)

        def setValue(self, key: str, value) -> None:
            self._data[key] = value

        def sync(self) -> None:
            pass

    def _pyqt_signal(*args, **kwargs):
        class _Descriptor:
            def __set_name__(self, owner, name):
                self.name = name

            def __get__(self, instance, owner):
                if instance is None:
                    return self
                emitter = instance.__dict__.get(self.name)
                if emitter is None:
                    emitter = MagicMock()
                    instance.__dict__[self.name] = emitter
                return emitter

        return _Descriptor()

    qtcore.QObject = _DummyQObject
    qtcore.QSettings = _DummyQSettings
    qtcore.pyqtSignal = _pyqt_signal
    qtcore.QUrl = MagicMock()
    qtgui = types.ModuleType("PyQt6.QtGui")
    qtgui.QDesktopServices = MagicMock()
    qtwidgets = types.ModuleType("PyQt6.QtWidgets")
    qtwidgets.QMessageBox = MagicMock()
    qtwidgets.QWidget = object
    pyqt6 = types.ModuleType("PyQt6")
    pyqt6.QtCore = qtcore
    pyqt6.QtGui = qtgui
    pyqt6.QtWidgets = qtwidgets
    sys.modules["PyQt6"] = pyqt6
    sys.modules["PyQt6.QtCore"] = qtcore
    sys.modules["PyQt6.QtGui"] = qtgui
    sys.modules["PyQt6.QtWidgets"] = qtwidgets
else:
    if not hasattr(sys.modules["PyQt6.QtCore"], "QUrl"):
        sys.modules["PyQt6.QtCore"].QUrl = MagicMock()
    if "PyQt6.QtGui" not in sys.modules:
        qtgui = types.ModuleType("PyQt6.QtGui")
        qtgui.QDesktopServices = MagicMock()
        sys.modules["PyQt6.QtGui"] = qtgui
        sys.modules["PyQt6"].QtGui = qtgui
    if "PyQt6.QtWidgets" not in sys.modules:
        qtwidgets = types.ModuleType("PyQt6.QtWidgets")
        qtwidgets.QMessageBox = MagicMock()
        qtwidgets.QWidget = object
        sys.modules["PyQt6.QtWidgets"] = qtwidgets
        sys.modules["PyQt6"].QtWidgets = qtwidgets

from ui.quota_modal import (
    MANAGED_API_BASE_URL,
    compute_quota_counts,
    format_mode_badge,
    parse_me_profile,
)


def test_managed_api_base_url_default():
    assert MANAGED_API_BASE_URL == "https://intervassistant-api.jajangruhiyatif.workers.dev"


def test_parse_me_profile_flat_and_nested():
    assert parse_me_profile({"email": "a@b.com", "name": "Alice"}) == {
        "email": "a@b.com",
        "name": "Alice",
    }
    assert parse_me_profile({"user": {"email": "c@d.com", "display_name": "Charlie"}}) == {
        "email": "c@d.com",
        "name": "Charlie",
    }
    assert parse_me_profile(None) == {"email": "", "name": ""}


def test_compute_quota_counts_explicit_and_derived():
    assert compute_quota_counts({"auto_answer_quota": 20, "remaining": 7}) == (7, 20)
    assert compute_quota_counts({"auto_answer_quota": 20, "used_this_period": 15}) == (5, 20)
    assert compute_quota_counts({"auto_answer_quota": 5, "used_this_period": 9}) == (0, 5)
    assert compute_quota_counts({}) == (None, None)


def test_format_mode_badge_states():
    assert format_mode_badge("byok", remaining=10, signed_in=True) == "BYOK"
    assert format_mode_badge("pro", remaining=None, signed_in=False) == "Pro · Sign in"
    assert format_mode_badge("pro", remaining=None, signed_in=True) == "Pro"
    assert format_mode_badge("pro", remaining=12, signed_in=True) == "Pro · 12 left"
    assert format_mode_badge("pro", remaining=0, signed_in=True) == "Pro · 0 left"
