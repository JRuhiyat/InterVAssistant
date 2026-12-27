# copilot-lite

A lightweight, transparent, always-on-top PyQt6 desktop overlay for personal productivity, study, mock-interview practice, and on-demand screen Q&A.

## Features

- **Streaming LLM Q&A with named profiles** — OpenAI-compatible SSE streaming (`ollama`, `gemini`, `groq`, `custom`, or any custom endpoint) with multiple named LLM profiles, hot-reloadable prompt profiles (`profiles.json`), **Test Connection** (latency + `/models` or completion fallback), and live **Reload Models** caching.
- **Live system-audio STT (Windows 11)** — Non-blocking WASAPI loopback capture via `pyaudiowpatch` streamed to Deepgram live WebSocket (`nova-3`), with named STT profiles, **Test Connection**, rolling transcript buffer, and graceful reconnect when switching profiles.
- **On-demand screen capture & vision Q&A** — In-memory full-screen capture and DPI-aware drag-region snip (`mss` + `Pillow`, zero temp files) routed to your profile's optional `vision_model` (e.g., Groq `qwen/qwen3.8-27b` or Gemini `gemini-2.5-flash`). Includes pre-flight guards that block known text-only models (such as `openai/gpt-oss-20b`, `whisper`, or `embedding` models) and HTTP `400` `"content must be a string"` responses with actionable Settings guidance.
- **Stealth, transparency, and Ghost mode** — Adjustable `0%–100%` glass opacity with shadowed high-contrast `#F8FAFC` text, Win32 `WDA_EXCLUDEFROMCAPTURE` screen-capture exclusion, and true `WS_EX_TRANSPARENT` click-through (**Ghost** mode) toggled from the header bar or global hotkey.
- **Scrollable session history** — Persistent per-session Q&A logs with smart auto-scroll, a dark-themed **History** browser (`Load in Overlay` / `Delete`), and lightweight `[Screen Capture: WxH]` markers (no raw base64 image blobs stored).
- **Exact-match global hotkeys & cross-platform packaging** — Control actions, scrolling, font size, position, and size even while another app is focused, with native PyInstaller packaging for Windows (`.exe`), Linux, and macOS (`.app`).

## Hotkeys & Controls

Default global shortcuts defined in `backend/config_manager.py` and matched by exact key-set in `backend/hotkey_manager.py` (all editable and hot-reloadable in **Settings → Shortcuts**):

| Action | Hotkey | Notes |
| --- | --- | --- |
| Answer Last | `Ctrl+Shift+Space` | Sends and immediately flushes the rolling transcript buffer to the active LLM profile |
| Listen / Stop | `Ctrl+Shift+L` | Toggles system-audio capture and live STT |
| Show / Hide Overlay | `Ctrl+Shift+H` | Toggles overlay visibility (preserves stealth exclusion on Windows) |
| Toggle Ghost Mode | `Ctrl+Shift+G` | Toggles Windows click-through (`WS_EX_TRANSPARENT`) without stealing focus |
| Capture Full Screen | `Ctrl+Shift+S` | Briefly hides overlay, captures primary monitor in memory, restores state, streams vision answer |
| Capture Region (Snap) | `Ctrl+Shift+R` | Opens DPI-aware region-snip overlay; `Esc` or right-click cancels |
| New Session | `Ctrl+Shift+N` | Clears the view and starts a new session (previous session stays in History) |
| Scroll Up | `Ctrl+Shift+Up` | Scrolls the Q&A pane up by ~120 px (pauses smart auto-scroll) |
| Scroll Down | `Ctrl+Shift+Down` | Scrolls the Q&A pane down by ~120 px |
| Font Size Up | `Ctrl+Shift+=` | Increases Q&A font size by 1 pt (range `10–24 pt`) |
| Font Size Down | `Ctrl+Shift+-` | Decreases Q&A font size by 1 pt (range `10–24 pt`) |
| Move Up / Down | `Ctrl+Alt+Up` / `Ctrl+Alt+Down` | Moves overlay by 40 px, clamped to screen `availableGeometry()` |
| Move Left / Right | `Ctrl+Alt+Left` / `Ctrl+Alt+Right` | Moves overlay by 40 px, clamped to screen `availableGeometry()` |
| Resize Wider / Narrower | `Ctrl+Alt+Shift+Right` / `Left` | Adjusts width by 40 px (exact match, never triggers Move) |
| Resize Taller / Shorter | `Ctrl+Alt+Shift+Down` / `Up` | Adjusts height by 40 px (exact match, never triggers Move) |

## Quick Start & Safe Configuration

### Local Setup

```bash
python3 -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

On Windows 11, you can also run the helper script directly:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\run_windows.ps1
```

Copy `.env.example` into your per-user config directory as `.env` (or enter keys directly in **Settings**, which writes `.env` automatically), then launch:

```bash
python main.py
```

*(Note: Live WASAPI loopback audio capture uses `pyaudiowpatch` and is Windows-only; `requirements.txt` scopes it with `; sys_platform == "win32"`.)*

### Persistent Per-OS Config Directories

All user settings, secrets, prompt profiles, caches, and session logs live **outside** the repository and executable bundle:

- **Windows:** `%APPDATA%\copilot-lite\`
- **macOS:** `~/Library/Application Support/copilot-lite/`
- **Linux:** `$XDG_CONFIG_HOME/copilot-lite/` (or `~/.config/copilot-lite/`)

Files stored there: `settings.json`, `.env`, `profiles.json`, `models_cache.json`, and `history/`.

### Vision Model Note

Text-only models (such as `openai/gpt-oss-20b`, or any model containing `gpt-oss`, `whisper`, or `embedding`) cannot process screen captures and are blocked before making an HTTP request. Open **Settings → Providers** and set a vision-capable **Vision Model** (or switch to a multimodal profile such as Gemini Flash) before using **Snap** or `Ctrl+Shift+S`.

### Contributor Secret Protection

After cloning or initializing the repo, enable the local pre-commit hook so `.env`, runtime config JSONs, `history/`, build artifacts, and common API key patterns cannot be committed accidentally:

```bash
git config core.hooksPath .githooks
```

Never commit `.env`, `config.json`, `settings.json`, `profiles.json`, `models_cache.json`, or `history/`.

## Cross-Platform Building & Releases

PyInstaller **cannot cross-compile**—build each executable natively on its target OS (defaults to `--onedir`; set `ONEFILE=1` for a single-file binary):

- **Windows (`.exe`)** — run in native Windows PowerShell:
  ```powershell
  .\scripts\build_windows.ps1
  # Output: dist\copilot-lite\copilot-lite.exe

  $env:ONEFILE = "1"
  .\scripts\build_windows.ps1
  # Output: dist\copilot-lite.exe
  ```
- **Linux (native binary)** — run in Linux / WSL:
  ```bash
  ./scripts/build_unix.sh
  # Output: dist/copilot-lite/copilot-lite (or ONEFILE=1 -> dist/copilot-lite)
  ```
- **macOS (`.app` bundle)** — run on macOS:
  ```bash
  ./scripts/build_unix.sh
  # Output: dist/copilot-lite.app
  ```

### Automated GitHub Releases

`.github/workflows/release.yml` runs on every `v*` tag push (and supports manual `workflow_dispatch` with an optional `tag` input). It runs a headless import and `main.py --help` smoke test, builds with `copilot-lite.spec` across `windows-latest` (`windows-x64` `.zip`), `ubuntu-latest` (`linux-x64` `.tar.gz`), and `macos-latest` (`macos-arm64` `.zip`), and attaches all three archives to the GitHub Release.

## Responsible Use

This tool is intended for personal productivity, study, and mock-interview practice—not for use in proctored assessments or environments where external assistance is prohibited.
