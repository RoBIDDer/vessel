"""Shared image HTTP handling, sanitized failures and usage settlement."""

from __future__ import annotations

import base64
import binascii
import json
import math
import struct

from vessel.http import Transport, TransportError, UrllibTransport
from vessel.providers.base import retry_until
from vessel.types import ImageError, ImageResult, Json

NO_IMAGE = "no image was generated (possibly filtered by the vendor)"
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def redact(text: str, secrets: list[str]) -> str:
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = text.replace(secret, "[redacted]")
    return text[:2000]


def checked_image(data: bytes) -> str:
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Image exceeds 5 MB")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("Only JPEG, PNG and WebP images are supported")


def dimensions(data: bytes) -> tuple[int, int]:
    """Read PNG, JPEG and all three WebP frame headers without an image library."""
    if data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR" and len(data) >= 24:
        return struct.unpack(">II", data[16:24])
    if data.startswith(b"\xff\xd8"):
        offset = 2
        while offset + 4 <= len(data):
            if data[offset] != 0xFF:
                break
            while offset < len(data) and data[offset] == 0xFF:
                offset += 1
            if offset >= len(data):
                break
            marker = data[offset]
            offset += 1
            if marker in {0xD8, 0xD9, 0x01, *range(0xD0, 0xD8)}:
                continue
            if offset + 2 > len(data):
                break
            length = int.from_bytes(data[offset:offset + 2], "big")
            if length < 2 or offset + length > len(data):
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF} and length >= 7:
                height, width = struct.unpack(">HH", data[offset + 3:offset + 7])
                return width, height
            offset += length
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        if data[12:16] == b"VP8X" and len(data) >= 30:
            return 1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little")
        if data[12:16] == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            width, height = struct.unpack("<HH", data[26:30])
            return width & 0x3FFF, height & 0x3FFF
        if data[12:16] == b"VP8L" and len(data) >= 25 and data[20] == 0x2F:
            bits = int.from_bytes(data[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    return 0, 0


def image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def reported_cost(data: Json) -> float | None:
    usage = data.get("usage")
    ticks = usage.get("cost_in_usd_ticks") if isinstance(usage, dict) else None
    if isinstance(ticks, (int, float)) and not isinstance(ticks, bool) and math.isfinite(ticks) and ticks >= 0:
        return ticks / 1e10
    return None


def token_cost(data: Json, config: Json, protocol: str) -> float | None:
    prices = config.get("token_prices")
    usage = data.get("usageMetadata" if protocol == "gemini_images" else "usage")
    if not isinstance(prices, dict) or not isinstance(usage, dict):
        return None

    def count(key: str, source: Json = usage) -> int:
        value = source.get(key)
        return value if type(value) is int and value >= 0 else 0

    keys = ({"promptTokenCount", "candidatesTokenCount", "thoughtsTokenCount"}
            if protocol == "gemini_images" else {"input_tokens", "output_tokens"})
    if not any(type(usage.get(key)) is int and usage[key] >= 0 for key in keys):
        return None
    if protocol == "gemini_images":
        total = (count("promptTokenCount") * prices["in_per_mtok"]
                 + (count("candidatesTokenCount") + count("thoughtsTokenCount")) * prices["out_per_mtok"])
    else:
        details = usage.get("input_tokens_details")
        image_tokens = count("image_tokens", details) if isinstance(details, dict) else 0
        total = (image_tokens * prices.get("image_in_per_mtok", prices["in_per_mtok"])
                 + (count("input_tokens") - image_tokens) * prices["in_per_mtok"]
                 + count("output_tokens") * prices["out_per_mtok"])
    return total / 1e6


class BaseImageProvider:
    def __init__(self, config: Json, api_key: str, transport: Transport | None = None) -> None:
        self.config = config
        self.api_key = api_key
        self.transport = transport if transport is not None else UrllibTransport()

    def estimate(self, references: int, option: Json) -> float:
        return float(option["price_per_image"]) + references * float(self.config.get("reference_price", 0))

    def request(self, path: str, body: Json, headers: dict[str, str] | None = None) -> Json:
        headers = {"Authorization": "Bearer " + self.api_key} if headers is None else headers
        try:
            response = self.transport.request("POST", self.config["base_url"].rstrip("/") + path,
                {**headers, "Content-Type": "application/json"},
                json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8"), self.config.get("timeout_seconds", 120))
        except TransportError:
            raise ImageError(None, "no response from image vendor", kind="unknown") from None
        if not 200 <= response.status < 300:
            says = redact(response.body.decode("utf-8", errors="replace"), [self.api_key])[:500]
            kind = "rate_limited" if response.status == 429 else ("auth" if response.status in {401, 402, 403} else "rejected")
            raise ImageError(response.status, says, kind=kind,
                             until=retry_until(response.headers.get("retry-after")) if kind == "rate_limited" else None)
        try:
            result = json.loads(response.body)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except (ValueError, UnicodeError):
            raise ImageError(200, "unparsable response from image vendor", kind="unknown") from None

    def cost(self, result: Json, protocol: str) -> float | None:
        reported = reported_cost(result)
        return reported if reported is not None else token_cost(result, self.config, protocol)

    def image(self, encoded: object, mime: object, cost: float | None, says: str = NO_IMAGE) -> ImageResult:
        try:
            data = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
        except (ValueError, binascii.Error):
            data = b""
        if not data:
            raise ImageError(200, redact(says, [self.api_key])[:500], cost_usd=cost)
        if not isinstance(mime, str) or mime not in ("image/png", "image/jpeg", "image/webp"):
            mime = image_mime(data)
        return ImageResult(data, mime, cost)


def first_image(result: Json) -> Json:
    images = result.get("data")
    return images[0] if isinstance(images, list) and images and isinstance(images[0], dict) else {}
