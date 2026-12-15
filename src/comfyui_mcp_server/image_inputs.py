"""Bounded inline image validation without an image decoder."""

import base64
import binascii

MAX_BYTES = 8 * 1024 * 1024
JPEG_FRAME = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def _jpeg_dimensions(data):
    offset = 2
    while offset + 4 <= len(data) and data[offset] == 0xFF:
        offset += 1
        marker = data[offset]
        if marker == 0xFF:
            continue
        if marker in (0xDA, 0xD9):
            break
        length = int.from_bytes(data[offset + 1:offset + 3])
        if length < 2 or offset + 1 + length > len(data):
            break
        if marker in JPEG_FRAME and length >= 8:
            height = int.from_bytes(data[offset + 4:offset + 6])
            width = int.from_bytes(data[offset + 6:offset + 8])
            return width, height
        offset += length + 1
    raise ValueError("invalid JPEG header")


def decode_image(value):
    if not isinstance(value, str) or len(value) > 4 * ((MAX_BYTES + 2) // 3):
        raise ValueError("image must be base64 PNG or JPEG up to 8 MB")
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("image must be base64 PNG or JPEG") from None
    if len(data) > MAX_BYTES:
        raise ValueError("image exceeds 8 MB")
    if data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") and len(data) >= 33:
        width, height = int.from_bytes(data[16:20]), int.from_bytes(data[20:24])
        extension = "png"
    elif data.startswith(b"\xff\xd8"):
        width, height = _jpeg_dimensions(data)
        extension = "jpg"
    else:
        raise ValueError("image must be PNG or JPEG")
    if min(width, height) < 1 or max(width, height) > 4096 or width * height > 16_000_000:
        raise ValueError("image exceeds dimension limits or has invalid dimensions")
    return data, extension, width, height
