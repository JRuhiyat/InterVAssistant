#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -f "$REPO_ROOT/.venv/bin/activate" ]]; then
    echo "[build] Activating .venv..."
    # shellcheck disable=SC1091
    source "$REPO_ROOT/.venv/bin/activate"
fi

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    PYTHON_BIN="python"
fi

echo "[build] Installing runtime and build dependencies..."
"$PYTHON_BIN" -m pip install --disable-pip-version-check -r "$REPO_ROOT/requirements.txt"
"$PYTHON_BIN" -m pip install --disable-pip-version-check -r "$REPO_ROOT/requirements-dev.txt"

echo "[build] Running PyInstaller..."
"$PYTHON_BIN" -m PyInstaller --noconfirm --clean "$REPO_ROOT/copilot-lite.spec"

OS_NAME="$(uname -s)"
if [[ "$OS_NAME" == "Darwin" ]]; then
    OUT_PATH="$REPO_ROOT/dist/copilot-lite.app"
elif [[ "${ONEFILE:-0}" == "1" ]]; then
    OUT_PATH="$REPO_ROOT/dist/copilot-lite"
else
    OUT_PATH="$REPO_ROOT/dist/copilot-lite/copilot-lite"
fi

echo "[build] Done! Output: $OUT_PATH"
