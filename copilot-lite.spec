# -*- mode: python ; coding: utf-8 -*-
"""Cross-platform PyInstaller spec for copilot-lite.

Usage:
    pyinstaller --noconfirm --clean copilot-lite.spec
    ONEFILE=1 pyinstaller --noconfirm --clean copilot-lite.spec
"""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

APP_NAME = "copilot-lite"
ONEFILE = os.environ.get("ONEFILE", "0").strip() == "1"
# On macOS, always wrap COLLECT inside BUNDLE (never pass a --onefile EXE directly).
USE_ONEFILE = ONEFILE and sys.platform != "darwin"

datas = []
binaries = []
hiddenimports = [
    "dotenv",
    "websocket",
    "requests",
    "PyQt6.QtCore",
    "PyQt6.QtGui",
    "PyQt6.QtWidgets",
    "PyQt6.QtNetwork",
]

# Bundle read-only default prompt templates (never bundle .env or config.json).
profiles_dir = Path("profiles")
if profiles_dir.is_dir():
    datas.append((str(profiles_dir), "profiles"))

# Collect mss and Pillow cleanly; rely on PyInstaller's targeted PyQt6 hooks.
for pkg in ("mss", "PIL"):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

# OS-specific pynput backends (and Windows WASAPI loopback package).
if sys.platform == "win32":
    hiddenimports += [
        "pynput.keyboard._win32",
        "pynput.mouse._win32",
        "pyaudiowpatch",
    ]
elif sys.platform == "darwin":
    hiddenimports += [
        "pynput.keyboard._darwin",
        "pynput.mouse._darwin",
    ]
else:
    hiddenimports += [
        "pynput.keyboard._xorg",
        "pynput.mouse._xorg",
    ]

excludes = [
    "PyQt6.Qt3DCore",
    "PyQt6.Qt3DRender",
    "PyQt6.Qt3DInput",
    "PyQt6.Qt3DLogic",
    "PyQt6.Qt3DAnimation",
    "PyQt6.Qt3DExtras",
    "PyQt6.QtQml",
    "PyQt6.QtQuick",
    "PyQt6.QtQuick3D",
    "PyQt6.QtWebSockets",
    "PyQt6.QtWebChannel",
    "PyQt6.QtBluetooth",
    "PyQt6.QtNfc",
    "PyQt6.QtPositioning",
    "PyQt6.QtSensors",
    "PyQt6.QtSerialPort",
    "PyQt6.QtSpatialAudio",
    "PyQt6.QtSql",
    "PyQt6.QtTest",
    "PyQt6.QtXml",
    "PyQt6.QtDesigner",
    "PyQt6.QtHelp",
    "PyQt6.QtMultimedia",
    "PyQt6.QtMultimediaWidgets",
    "PyQt6.QtOpenGL",
    "PyQt6.QtOpenGLWidgets",
    "PyQt6.QtPrintSupport",
    "PyQt6.QtSvg",
    "PyQt6.QtSvgWidgets",
]

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
)

pyz = PYZ(a.pure)

if USE_ONEFILE:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name=APP_NAME,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name=APP_NAME,
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name=APP_NAME,
    )
    if sys.platform == "darwin":
        app = BUNDLE(
            coll,
            name="copilot-lite.app",
            icon=None,
            bundle_identifier="com.jruhiyat.intervassistant",
            info_plist={
                "CFBundleShortVersionString": "0.1.0",
                "NSMicrophoneUsageDescription": "Audio input for interview practice.",
                "NSScreenCaptureUsageDescription": "Screen capture for snap-to-answer.",
                "LSUIElement": False,
            },
        )
