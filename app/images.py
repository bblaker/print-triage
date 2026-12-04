"""Image normalization and camera snapshot capture."""

from __future__ import annotations

import base64
import io
import uuid
from urllib.parse import urlparse

import httpx2
from PIL import Image, ImageOps, UnidentifiedImageError

from . import config, db

MAX_EDGE = 1568  # longest edge sent to the model; larger only costs tokens
MAX_CAMERA_BYTES = 15 * 1024 * 1024


class ImageError(ValueError):
    pass


def normalize(data: bytes) -> bytes:
    """Decode any Pillow-readable image, fix rotation, downscale, re-encode as JPEG."""
    try:
        img = Image.open(io.BytesIO(data))
        img = ImageOps.exif_transpose(img)
    except (UnidentifiedImageError, OSError) as e:
        raise ImageError("File is not a readable image.") from e
    img = img.convert("RGB")
    img.thumbnail((MAX_EDGE, MAX_EDGE))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return out.getvalue()


def save_image(case_id: int | None, data: bytes, source: str) -> int:
    jpeg = normalize(data)
    filename = f"{uuid.uuid4().hex}.jpg"
    (config.IMAGE_DIR / filename).write_bytes(jpeg)
    return db.execute(
        "INSERT INTO images (case_id, filename, source, created_at) VALUES (?, ?, ?, ?)",
        (case_id, filename, source, db.now()),
    )


def image_path(image_id: int):
    img = db.row("SELECT * FROM images WHERE id = ?", (image_id,))
    if not img:
        return None
    return config.IMAGE_DIR / img["filename"]


def image_block(image_id: int) -> dict:
    """API content block for a stored image (base64 JPEG)."""
    path = image_path(image_id)
    if path is None or not path.exists():
        return {"type": "text", "text": f"[image {image_id} is no longer available]"}
    data = base64.standard_b64encode(path.read_bytes()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}


def _extract_jpeg_frame(buf: bytes) -> bytes | None:
    start = buf.find(b"\xff\xd8")
    if start == -1:
        return None
    end = buf.find(b"\xff\xd9", start + 2)
    if end == -1:
        return None
    return buf[start:end + 2]


async def fetch_camera_snapshot(url: str) -> bytes:
    """Grab one frame from a snapshot URL (image/*) or an MJPEG stream.

    Works with OctoPrint/Mainsail/Fluidd webcam URLs, PrusaLink/Prusa Connect
    snapshot URLs, and most IP cameras that expose JPEG snapshots or MJPEG.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ImageError("Camera URL must be an http:// or https:// URL.")
    try:
        async with httpx2.AsyncClient(timeout=config.CAMERA_TIMEOUT_SECONDS, follow_redirects=True) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code >= 400:
                    raise ImageError(f"Camera returned HTTP {resp.status_code}.")
                ctype = resp.headers.get("content-type", "").lower()
                buf = b""
                async for chunk in resp.aiter_bytes():
                    buf += chunk
                    if "multipart" in ctype:
                        frame = _extract_jpeg_frame(buf)
                        if frame:
                            return frame
                    if len(buf) > MAX_CAMERA_BYTES:
                        raise ImageError("Camera response too large or no frame found.")
                if "multipart" in ctype:
                    raise ImageError("MJPEG stream ended before a full frame arrived.")
                return buf
    except httpx2.HTTPError as e:
        raise ImageError(f"Could not reach camera: {e.__class__.__name__}: {e}") from e
