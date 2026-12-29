"""Image preprocessing and EXIF-stripping JPEG compression using Pillow."""

from __future__ import annotations

import io

from PIL import Image, ImageOps

OCR_MAX_WIDTH = 1800
OCR_QUALITY = 85
ATTACHMENT_DEFAULT_MAX_BYTES = 280_000


def _load_rgb_stripped(raw_bytes: bytes) -> Image.Image:
    """Open image bytes, apply EXIF orientation, and return clean RGB image without metadata."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        transposed = ImageOps.exif_transpose(img)
        if transposed.mode != "RGB":
            transposed = transposed.convert("RGB")
        # Copy pixel data into a fresh Image instance to drop all EXIF/ICC/comment metadata.
        clean = Image.new("RGB", transposed.size)
        clean.paste(transposed)
        return clean


def _resize_max_width(img: Image.Image, max_width: int) -> Image.Image:
    width, height = img.size
    if width <= max_width:
        return img
    ratio = max_width / float(width)
    new_size = (max_width, max(1, int(round(height * ratio))))
    return img.resize(new_size, Image.Resampling.LANCZOS)


def _encode_jpeg(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def prepare_for_ocr(raw_bytes: bytes) -> bytes:
    """Normalize uploaded image for Gemini OCR (upright, RGB, stripped EXIF, <=1800px wide)."""
    img = _load_rgb_stripped(raw_bytes)
    img = _resize_max_width(img, OCR_MAX_WIDTH)
    return _encode_jpeg(img, OCR_QUALITY)


def compress_for_attachment(
    raw_bytes: bytes,
    target_max_bytes: int = ATTACHMENT_DEFAULT_MAX_BYTES,
) -> bytes:
    """Compress receipt image to ~200-280 KB JPEG without EXIF for Firefly III attachment storage."""
    base = _load_rgb_stripped(raw_bytes)
    best = b""
    for max_width in (1600, 1280, 1024):
        resized = _resize_max_width(base, max_width)
        for quality in (82, 72, 62, 52):
            encoded = _encode_jpeg(resized, quality)
            best = encoded
            if len(encoded) <= target_max_bytes:
                return encoded
    return best
