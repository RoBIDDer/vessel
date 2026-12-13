"""Bilibili WBI query signing. API references: c1overzz/dsh-bili-scroll and
AGI_Ananas/bilibili-mcp (both MIT).
"""

import hashlib
import re
from urllib.parse import quote, urlencode, urlsplit


MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)


def extract_key(url: str) -> str:
    if not isinstance(url, str):
        raise ValueError("Invalid WBI key URL")
    key = urlsplit(url).path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if not re.fullmatch(r"[A-Za-z0-9]{32}", key):
        raise ValueError("Invalid WBI key")
    return key


def mixin_key(img_key: str, sub_key: str) -> str:
    if len(img_key) != 32 or len(sub_key) != 32:
        raise ValueError("Invalid WBI key length")
    combined = img_key + sub_key
    return "".join(combined[i] for i in MIXIN_KEY_ENC_TAB[:32])


def sign_params(params: dict[str, str | int], img_key: str, sub_key: str, wts: int) -> str:
    values = {**params, "wts": str(wts)}
    exclude = str.maketrans("", "", "!'()*")
    query = urlencode([(key, str(values[key]).translate(exclude)) for key in sorted(values)], quote_via=quote)
    digest = hashlib.md5((query + mixin_key(img_key, sub_key)).encode("utf-8")).hexdigest()
    return f"{query}&w_rid={digest}"
