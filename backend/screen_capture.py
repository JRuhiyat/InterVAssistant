"""In-memory screen and region capture engine for copilot-lite using mss + Pillow."""

from __future__ import annotations

import io
from typing import Any


def _encode_rgb_to_jpeg(
    rgb_bytes: bytes,
    size: tuple[int, int],
    max_width: int = 1600,
    quality: int = 80,
) -> tuple[bytes, int, int]:
    """Convert raw RGB bytes into a proportionally downscaled in-memory JPEG."""
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError(
            "Pillow is not installed. Run run_windows.ps1 to install requirements."
        ) from exc

    img = Image.frombytes("RGB", size, rgb_bytes)
    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS")

    if max_width > 0 and img.width > max_width:
        scale = max_width / float(img.width)
        new_height = max(1, int(round(img.height * scale)))
        img = img.resize((int(max_width), new_height), resample)

    if img.mode != "RGB":
        img = img.convert("RGB")

    clamped_quality = max(10, min(95, int(quality)))
    buffer = io.BytesIO()
    img.save(buffer, format="JPEG", quality=clamped_quality, optimize=True)
    return buffer.getvalue(), img.width, img.height


def capture_full_screen(
    monitor_index: int = 1,
    max_width: int = 1600,
    quality: int = 80,
) -> tuple[bytes, int, int]:
    """Capture a full monitor strictly in memory and return ``(jpeg_bytes, width, height)``."""
    try:
        import mss
    except ImportError as exc:
        raise RuntimeError(
            "mss is not installed. Run run_windows.ps1 to install requirements."
        ) from exc

    with mss.mss() as sct:
        monitors: list[dict[str, Any]] = sct.monitors
        if not monitors:
            raise RuntimeError("No display monitors detected.")
        idx = int(monitor_index)
        if idx < 0 or idx >= len(monitors):
            idx = 1 if len(monitors) > 1 else 0
        shot = sct.grab(monitors[idx])
        return _encode_rgb_to_jpeg(
            shot.rgb,
            shot.size,
            max_width=max_width,
            quality=quality,
        )


def capture_region(
    x: int,
    y: int,
    w: int,
    h: int,
    max_width: int = 1600,
    quality: int = 80,
) -> tuple[bytes, int, int]:
    """Capture a physical-pixel rectangle strictly in memory as JPEG."""
    width = int(w)
    height = int(h)
    if width < 1 or height < 1:
        raise ValueError(f"Invalid capture region size: {width}x{height}")

    try:
        import mss
    except ImportError as exc:
        raise RuntimeError(
            "mss is not installed. Run run_windows.ps1 to install requirements."
        ) from exc

    region = {
        "left": int(x),
        "top": int(y),
        "width": width,
        "height": height,
    }
    with mss.mss() as sct:
        shot = sct.grab(region)
        return _encode_rgb_to_jpeg(
            shot.rgb,
            shot.size,
            max_width=max_width,
            quality=quality,
        )
