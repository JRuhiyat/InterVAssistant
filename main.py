"""Entry point for copilot-lite."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from PyQt6.QtWidgets import QApplication

from backend.config_manager import load_config, resource_path
from ui.overlay import OverlayWindow

BASE_DIR = resource_path(".")
REPO_CONFIG_PATH = BASE_DIR / "config.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="copilot-lite",
        description="Lightweight always-on-top PyQt6 interview assistant overlay.",
    )
    parser.parse_args(argv)

    try:
        config = load_config(repo_config_path=REPO_CONFIG_PATH)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[copilot-lite] Failed to load configuration: {exc}", file=sys.stderr)
        return 1

    app = QApplication(sys.argv)
    app.setApplicationName("copilot-lite")
    app.setQuitOnLastWindowClosed(True)

    window = OverlayWindow(config=config, base_dir=BASE_DIR)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
