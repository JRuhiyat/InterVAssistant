"""Windows WASAPI loopback capture and real-time Deepgram STT worker."""

from __future__ import annotations

import array
import collections
import json
import queue
import sys
import threading
import time
from typing import Any
from urllib.parse import urlencode

from PyQt6.QtCore import QThread, pyqtSignal

DEEPGRAM_WS_BASE = "wss://api.deepgram.com/v1/listen"
TARGET_SAMPLE_RATE = 16000
TARGET_CHANNELS = 1
KEEPALIVE_INTERVAL_SEC = 5.0
PLACEHOLDER_STT_KEYS = {"YOUR_DEEPGRAM_API_KEY", "YOUR_API_KEY"}


def pcm16_to_mono_16k(raw_bytes: bytes, src_rate: int, src_channels: int) -> bytes:
    """Downmix and resample signed 16-bit PCM bytes to 16 kHz mono without NumPy.

    Handles common Windows WASAPI rates (e.g. 48 kHz / 44.1 kHz / 96 kHz) and
    multi-channel layouts using pure stdlib ``array`` operations.
    """
    if not raw_bytes:
        return b""
    if src_channels < 1 or src_rate < 1:
        raise ValueError(f"Invalid PCM parameters: rate={src_rate}, channels={src_channels}")

    # Ensure even byte count (16-bit samples) and full frames.
    frame_bytes = 2 * src_channels
    usable = (len(raw_bytes) // frame_bytes) * frame_bytes
    if usable == 0:
        return b""
    if usable != len(raw_bytes):
        raw_bytes = raw_bytes[:usable]

    samples = array.array("h")
    samples.frombytes(raw_bytes)
    if sys.byteorder != "little":
        samples.byteswap()

    frame_count = len(samples) // src_channels

    # Downmix to mono.
    if src_channels == 1:
        mono = samples
    elif src_channels == 2:
        left = samples[0::2]
        right = samples[1::2]
        mono = array.array("h", (((l + r) >> 1) for l, r in zip(left, right)))
    else:
        mono = array.array("h")
        for idx in range(0, len(samples), src_channels):
            mono.append(sum(samples[idx : idx + src_channels]) // src_channels)

    # Resample to 16 kHz.
    if src_rate == TARGET_SAMPLE_RATE:
        out = mono
    elif src_rate % TARGET_SAMPLE_RATE == 0:
        # Fast exact-ratio decimation with box averaging (e.g. 48k -> 16k = 3, 96k -> 16k = 6).
        factor = src_rate // TARGET_SAMPLE_RATE
        out_len = frame_count // factor
        if out_len == 0:
            return b""
        if factor == 3:
            s0 = mono[0 : out_len * 3 : 3]
            s1 = mono[1 : out_len * 3 : 3]
            s2 = mono[2 : out_len * 3 : 3]
            out = array.array("h", (((a + b + c) // 3) for a, b, c in zip(s0, s1, s2)))
        else:
            out = array.array(
                "h",
                (
                    sum(mono[i * factor : (i + 1) * factor]) // factor
                    for i in range(out_len)
                ),
            )
    else:
        # Linear interpolation for non-integer ratios (e.g. 44100 Hz -> 16000 Hz).
        ratio = src_rate / TARGET_SAMPLE_RATE
        out_len = int(frame_count / ratio)
        if out_len == 0:
            return b""
        max_idx = frame_count - 1
        out = array.array("h")
        for i in range(out_len):
            pos = i * ratio
            idx = int(pos)
            if idx >= max_idx:
                out.append(mono[max_idx])
            else:
                frac = pos - idx
                val = mono[idx] + (mono[idx + 1] - mono[idx]) * frac
                out.append(int(val))

    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def build_deepgram_url(stt_cfg: dict[str, Any]) -> str:
    """Build Deepgram live streaming WebSocket URL from config."""
    base = str(stt_cfg.get("endpoint") or DEEPGRAM_WS_BASE).strip() or DEEPGRAM_WS_BASE
    base = base.split("?", 1)[0]
    model = str(stt_cfg.get("model") or "nova-3").strip()
    language = str(stt_cfg.get("language") or "en").strip()
    params: dict[str, str] = {
        "model": model,
        "encoding": "linear16",
        "sample_rate": str(TARGET_SAMPLE_RATE),
        "channels": str(TARGET_CHANNELS),
        "interim_results": "true",
        "punctuate": "true",
    }
    if language:
        params["language"] = language
    return f"{base}?{urlencode(params)}"


def test_stt_connection(
    stt_cfg: dict[str, Any],
    timeout_sec: float = 8,
) -> tuple[bool, str]:
    """Test STT endpoint connectivity and auth using unsaved dialog fields.

    For Deepgram cloud endpoints (``api.deepgram.com``), performs a lightweight
    authenticated ``GET /v1/projects`` check. For custom endpoints, performs a
    quick WebSocket open/close handshake.
    """
    if not isinstance(stt_cfg, dict):
        return False, "Invalid STT configuration."

    provider = str(stt_cfg.get("provider") or "deepgram").strip().lower()
    endpoint = str(stt_cfg.get("endpoint") or DEEPGRAM_WS_BASE).strip()
    api_key = str(stt_cfg.get("api_key") or "").strip()

    if not endpoint or not endpoint.startswith(("wss://", "ws://", "https://", "http://")):
        return False, "Endpoint URL must start with wss://, ws://, https://, or http://."
    if not api_key or api_key in PLACEHOLDER_STT_KEYS:
        return False, "Enter a valid STT API key before testing."

    try:
        timeout = float(timeout_sec)
    except (TypeError, ValueError):
        timeout = 8.0
    if timeout <= 0:
        timeout = 8.0

    # Deepgram cloud: fast authenticated HTTP check.
    if provider == "deepgram" and "api.deepgram.com" in endpoint.lower():
        try:
            import requests
        except ImportError:
            return False, "requests package is not installed."

        started = time.monotonic()
        try:
            with requests.get(
                "https://api.deepgram.com/v1/projects",
                headers={"Authorization": f"Token {api_key}", "Accept": "application/json"},
                timeout=timeout,
            ) as resp:
                elapsed_ms = int(round((time.monotonic() - started) * 1000))
                if 200 <= resp.status_code < 300:
                    return True, f"Connected ({elapsed_ms} ms) — Deepgram auth OK"
                if resp.status_code in (401, 403):
                    return False, f"Invalid Deepgram API key (HTTP {resp.status_code})."
                return False, f"HTTP {resp.status_code}: {resp.reason or 'Request failed'}"
        except requests.exceptions.Timeout:
            return False, f"Timed out after {timeout:g}s."
        except requests.exceptions.ConnectionError:
            return False, "Could not reach api.deepgram.com (DNS or network error)."
        except requests.exceptions.RequestException as exc:
            return False, f"Network error: {exc}"

    # Custom endpoint: quick WebSocket open/close handshake.
    try:
        import websocket
    except ImportError:
        return False, "websocket-client is not installed."

    ws_url = build_deepgram_url(stt_cfg)
    ws = None
    started = time.monotonic()
    try:
        ws = websocket.create_connection(
            ws_url,
            header=[f"Authorization: Token {api_key}"],
            timeout=timeout,
        )
        elapsed_ms = int(round((time.monotonic() - started) * 1000))
        return True, f"Connected ({elapsed_ms} ms) — WebSocket handshake OK"
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        if status in (401, 403):
            return False, f"Invalid API key (HTTP {status})."
        if status == 404:
            return False, "Endpoint not found (HTTP 404) — check Endpoint URL."
        return False, f"Connection failed: {exc}"
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


def find_default_loopback_device(pyaudio_instance: Any, pyaudio_mod: Any) -> dict[str, Any]:
    """Locate the default Windows WASAPI loopback device via PyAudioWPatch."""
    if hasattr(pyaudio_instance, "get_default_wasapi_loopback"):
        try:
            dev = pyaudio_instance.get_default_wasapi_loopback()
            if dev:
                return dict(dev)
        except Exception:
            pass

    wasapi_info = pyaudio_instance.get_host_api_info_by_type(pyaudio_mod.paWASAPI)
    default_out_idx = wasapi_info.get("defaultOutputDevice")
    default_speakers = pyaudio_instance.get_device_info_by_index(default_out_idx)
    if default_speakers.get("isLoopbackDevice"):
        return dict(default_speakers)

    speaker_name = str(default_speakers.get("name") or "")
    first_loopback: dict[str, Any] | None = None
    for loopback in pyaudio_instance.get_loopback_device_info_generator():
        if first_loopback is None:
            first_loopback = dict(loopback)
        if speaker_name and speaker_name in str(loopback.get("name") or ""):
            return dict(loopback)

    if first_loopback is not None:
        return first_loopback
    raise RuntimeError("No Windows WASAPI loopback audio device was found.")


class AudioListenerWorker(QThread):
    """Captures WASAPI loopback audio and streams PCM to Deepgram STT on a background thread."""

    interim_received = pyqtSignal(str)
    final_received = pyqtSignal(str)
    transcript_updated = pyqtSignal(list)
    status_changed = pyqtSignal(str)
    error_occurred = pyqtSignal(str)
    listening_stopped = pyqtSignal()

    def __init__(self, stt_config: dict[str, Any], parent: Any = None) -> None:
        super().__init__(parent)
        self._stt_config = dict(stt_config)
        max_lines_raw = stt_config.get("max_transcript_lines", 5)
        try:
            max_lines = max(1, int(max_lines_raw))
        except (TypeError, ValueError):
            max_lines = 5

        self._max_lines = max_lines
        self._buffer: collections.deque[str] = collections.deque(maxlen=max_lines)
        self._pending_finals: list[str] = []
        self._lock = threading.Lock()

        self._stop_event = threading.Event()
        self._ws_ready = threading.Event()
        self._audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=32)
        self._ws_app: Any = None
        self._ws_failed = False
        self._had_error = False

    def request_stop(self) -> None:
        """Non-blocking stop signal safe to call from the PyQt UI thread."""
        self._stop_event.set()
        ws_app = self._ws_app
        if ws_app is not None:
            try:
                ws_app.close()
            except Exception:
                pass

    def clear_transcript(self) -> None:
        """Clear finalized and in-flight transcript lines."""
        with self._lock:
            self._buffer.clear()
            self._pending_finals.clear()
        self.transcript_updated.emit([])

    def get_transcript_lines(self) -> list[str]:
        """Return a thread-safe snapshot of the rolling transcript buffer."""
        with self._lock:
            lines = list(self._buffer)
            if self._pending_finals:
                lines.append(" ".join(self._pending_finals))
            return lines[-self._max_lines :]

    def get_transcript_text(self) -> str:
        """Return the rolling transcript buffer joined into a single prompt string."""
        return "\n".join(self.get_transcript_lines()).strip()

    def _validate_config(self) -> tuple[str, str]:
        if sys.platform != "win32":
            raise RuntimeError("WASAPI loopback audio capture requires Windows (win32).")

        active_stt = str(self._stt_config.get("active_stt") or "deepgram").strip()
        if active_stt != "deepgram":
            raise RuntimeError(f"Unsupported STT backend: {active_stt!r}")

        provider_cfg = self._stt_config.get("deepgram")
        if not isinstance(provider_cfg, dict):
            raise RuntimeError("Missing 'stt.deepgram' configuration in config.json.")

        api_key = str(provider_cfg.get("api_key") or "").strip()
        if not api_key or api_key in PLACEHOLDER_STT_KEYS:
            raise RuntimeError(
                "Set your Deepgram API key in config.json under stt.deepgram.api_key."
            )

        url = build_deepgram_url(provider_cfg)
        return url, api_key

    def _handle_deepgram_message(self, raw_message: str) -> None:
        try:
            payload = json.loads(raw_message)
        except json.JSONDecodeError:
            return
        if not isinstance(payload, dict):
            return

        msg_type = payload.get("type")
        if msg_type == "Error" or payload.get("err_code"):
            err_msg = str(
                payload.get("description")
                or payload.get("message")
                or payload.get("err_msg")
                or "Deepgram STT error"
            )
            self._had_error = True
            self.error_occurred.emit(err_msg)
            return

        if msg_type != "Results":
            return

        channel = payload.get("channel")
        if not isinstance(channel, dict):
            return
        alternatives = channel.get("alternatives")
        if not isinstance(alternatives, list) or not alternatives:
            return
        alt0 = alternatives[0]
        if not isinstance(alt0, dict):
            return

        transcript = str(alt0.get("transcript") or "").strip()
        is_final = bool(payload.get("is_final", False))
        speech_final = bool(payload.get("speech_final", False))

        if not transcript:
            if speech_final:
                self._commit_pending_sentence()
            return

        if is_final:
            with self._lock:
                self._pending_finals.append(transcript)
                in_flight = " ".join(self._pending_finals)
            if speech_final:
                self._commit_pending_sentence()
            else:
                self.interim_received.emit(in_flight)
        else:
            with self._lock:
                prefix = " ".join(self._pending_finals)
            display = f"{prefix} {transcript}".strip() if prefix else transcript
            self.interim_received.emit(display)

    def _commit_pending_sentence(self) -> None:
        with self._lock:
            if not self._pending_finals:
                return
            sentence = " ".join(self._pending_finals).strip()
            self._pending_finals.clear()
            if sentence:
                self._buffer.append(sentence)
            snapshot = list(self._buffer)
        if sentence:
            self.final_received.emit(sentence)
            self.transcript_updated.emit(snapshot)

    def _enqueue_audio(self, data: bytes) -> None:
        if self._stop_event.is_set():
            return
        try:
            self._audio_queue.put_nowait(data)
        except queue.Full:
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._audio_queue.put_nowait(data)
            except queue.Full:
                pass

    def run(self) -> None:
        pa_instance: Any = None
        stream: Any = None
        ws_thread: threading.Thread | None = None
        ws_app: Any = None

        try:
            url, api_key = self._validate_config()

            try:
                import pyaudiowpatch as pyaudio
            except ImportError as exc:
                raise RuntimeError(
                    "pyaudiowpatch is not installed. Run run_windows.ps1 to install requirements."
                ) from exc

            try:
                import websocket
            except ImportError as exc:
                raise RuntimeError(
                    "websocket-client is not installed. Run run_windows.ps1 to install requirements."
                ) from exc

            self.status_changed.emit("Connecting STT...")

            pa_instance = pyaudio.PyAudio()
            device = find_default_loopback_device(pa_instance, pyaudio)
            src_rate = int(device.get("defaultSampleRate") or TARGET_SAMPLE_RATE)
            src_channels = max(1, int(device.get("maxInputChannels") or 1))
            device_index = int(device["index"])
            frames_per_buffer = max(512, int(src_rate * 0.1))

            def on_open(_ws: Any) -> None:
                self._ws_ready.set()
                self.status_changed.emit("Listening")

            def on_message(_ws: Any, message: str) -> None:
                if not self._stop_event.is_set():
                    self._handle_deepgram_message(message)

            def on_error(_ws: Any, error: Any) -> None:
                if self._stop_event.is_set():
                    return
                self._ws_failed = True
                self._had_error = True
                self.error_occurred.emit(f"STT connection error: {error}")

            def on_close(_ws: Any, _code: Any, _msg: Any) -> None:
                self._stop_event.set()
                self._ws_ready.set()

            ws_app = websocket.WebSocketApp(
                url,
                header=[f"Authorization: Token {api_key}"],
                on_open=on_open,
                on_message=on_message,
                on_error=on_error,
                on_close=on_close,
            )
            self._ws_app = ws_app

            ws_thread = threading.Thread(
                target=lambda: ws_app.run_forever(ping_interval=15, ping_timeout=5),
                name="deepgram-ws",
                daemon=True,
            )
            ws_thread.start()

            if not self._ws_ready.wait(timeout=8.0):
                raise RuntimeError("Timed out connecting to Deepgram STT WebSocket.")
            if self._stop_event.is_set() or self._ws_failed:
                return

            def audio_callback(
                in_data: bytes,
                _frame_count: int,
                _time_info: Any,
                _status_flags: int,
            ) -> tuple[None, int]:
                if self._stop_event.is_set():
                    return (None, pyaudio.paComplete)
                if in_data:
                    self._enqueue_audio(in_data)
                return (None, pyaudio.paContinue)

            stream = pa_instance.open(
                format=pyaudio.paInt16,
                channels=src_channels,
                rate=src_rate,
                input=True,
                input_device_index=device_index,
                frames_per_buffer=frames_per_buffer,
                stream_callback=audio_callback,
            )
            stream.start_stream()

            last_send_time = time.monotonic()
            while not self._stop_event.is_set():
                try:
                    raw_pcm = self._audio_queue.get(timeout=0.2)
                except queue.Empty:
                    if time.monotonic() - last_send_time >= KEEPALIVE_INTERVAL_SEC:
                        try:
                            ws_app.send('{"type": "KeepAlive"}')
                            last_send_time = time.monotonic()
                        except Exception:
                            break
                    continue

                pcm_16k = pcm16_to_mono_16k(raw_pcm, src_rate=src_rate, src_channels=src_channels)
                if not pcm_16k:
                    continue

                try:
                    ws_app.send(pcm_16k, opcode=websocket.ABNF.OPCODE_BINARY)
                    last_send_time = time.monotonic()
                except Exception as exc:
                    if not self._stop_event.is_set():
                        self._had_error = True
                        self.error_occurred.emit(f"Failed to send audio: {exc}")
                    break

        except Exception as exc:
            if not self._stop_event.is_set():
                self._had_error = True
                self.error_occurred.emit(str(exc))
        finally:
            self._stop_event.set()

            if stream is not None:
                try:
                    if stream.is_active():
                        stream.stop_stream()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass

            if pa_instance is not None:
                try:
                    pa_instance.terminate()
                except Exception:
                    pass

            if ws_app is not None:
                try:
                    ws_app.send('{"type": "CloseStream"}')
                except Exception:
                    pass
                try:
                    ws_app.close()
                except Exception:
                    pass

            if ws_thread is not None and ws_thread.is_alive():
                ws_thread.join(timeout=1.5)

            self._ws_app = None
            # Flush any trailing finalized phrase that did not receive speech_final.
            self._commit_pending_sentence()
            if not self._had_error:
                self.status_changed.emit("Stopped")
            self.listening_stopped.emit()
