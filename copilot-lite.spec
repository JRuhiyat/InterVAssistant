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

datas = []
binaries = []
hiddenimports = [
    "dotenv",
    "websocket",
    "requests",
]

# Bundle read-only default prompt templates (never bundle .env or config.json).
profiles_dir = Path("profiles")
if profiles_dir.is_dir():
    datas.append((str(profiles_dir), "profiles"))

# Collect PyQt6, mss, and Pillow cleanly.
for pkg in ("PyQt6", "mss", "PIL"):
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

a = Analysis(
    ["main.py"],
    pathex=["."],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)

pyz = PYZ(a.pure)

if ONEFILE:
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
    if sys.platform == "darwin":
        app = BUNDLE(
            exe,
            name=f"{APP_NAME}.app",
            icon=None,
            bundle_identifier="com.copilotlite.app",
            info_plist={
                "CFBundleDisplayName": APP_NAME,
                "CFBundleShortVersionString": "1.0.0",
                "NSHighResolutionCapable": True,
                "NSMicrophoneUsageDescription": (
                    "copilot-lite captures audio for live speech-to-text transcription."
                ),
                "NSScreenCaptureUsageDescription": (
                    "copilot-lite captures screen regions on demand for vision Q&A."
                ),
            },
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
            name=f"{APP_NAME}.app",
            icon=None,
            bundle_identifier="com.copilotlite.app",
            info_plist={
                "CFBundleDisplayName": APP_NAME,
                "CFBundleShortVersionString": "1.0.0",
                "NSHighResolutionCapable": True,
                "NSMicrophoneUsageDescription": (
                    "copilot-lite captures audio for live speech-to-text transcription."
                ),
                "NSScreenCaptureUsageDescription": (
                    "copilot-lite captures screen regions on demand for vision Q&A."
                ),
            },
        )
