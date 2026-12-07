"""Scan public source inputs only; never traverse private instance directories."""

from __future__ import annotations

from pathlib import Path
import re

from tests.conftest import ROOT

LONG_ID = re.compile(r"(?<![0-9])[0-9]{15,}(?![0-9])")
PRIVATE_URI = re.compile(r"viking://user/(?!example(?:/|\b))[a-zA-Z0-9_-]+")
HAN = re.compile(
    r"[\u2e80-\u2e99\u2e9b-\u2ef3\u2f00-\u2fd5\u3005\u3007"
    r"\u3021-\u3029\u3038-\u303b\u3400-\u4dbf\u4e00-\u9fff"
    r"\uf900-\ufa6d\ufa70-\ufad9\U00016fe2-\U00016fe3\U00016ff0-\U00016ff1"
    r"\U00020000-\U0002a6df\U0002a700-\U0002b739\U0002b740-\U0002b81d"
    r"\U0002b820-\U0002cea1\U0002ceb0-\U0002ebe0\U0002ebf0-\U0002ee5d"
    r"\U0002f800-\U0002fa1d\U00030000-\U0003134a\U00031350-\U000323af]"
)
GENDERED_PRONOUN = re.compile(r"\b(she|her|hers|herself|he|him|his|himself)\b", re.IGNORECASE)


def public_text_files() -> list[Path]:
    roots = [ROOT / name for name in ("vessel", "tests", "docs", "instances/example")]
    files = [path for path in ROOT.iterdir() if path.is_file() and path.suffix in {".md", ".toml", ".yaml"}]
    files.extend(ROOT / name for name in ("Dockerfile", ".dockerignore", ".gitignore", ".gitattributes") if (ROOT / name).is_file())
    for directory in roots:
        if directory.exists():
            files.extend(path for path in directory.rglob("*") if path.is_file() and path.suffix in {".py", ".md", ".yaml", ".toml"}
                         and "__pycache__" not in path.parts and "data" not in path.relative_to(directory).parts)
    return files


def test_public_sources_have_no_real_looking_account_ids_or_memory_users() -> None:
    for path in public_text_files():
        text = path.read_text(encoding="utf-8")
        assert not LONG_ID.search(text), f"Long account-like ID in {path.relative_to(ROOT)}"
        assert not PRIVATE_URI.search(text), f"Private memory user in {path.relative_to(ROOT)}"


def test_scanner_detects_forbidden_forms() -> None:
    assert LONG_ID.search("1" * 19)
    assert PRIVATE_URI.search("viking://" + "user/" + "other/memories/a.md")
    assert not PRIVATE_URI.search("viking://user/example/memories/a.md")


def test_text_encoding_and_line_endings() -> None:
    for path in public_text_files():
        content = path.read_bytes()
        assert not content.startswith(bytes([239, 187, 191])), f"UTF-8 BOM: {path.relative_to(ROOT)}"
        assert b"\r" not in content, f"Non-LF newline: {path.relative_to(ROOT)}"
        content.decode("utf-8")


def test_runtime_sources_have_no_han_or_gendered_pronouns() -> None:
    sources = sorted((ROOT / "vessel").rglob("*.py"))
    assert sources, "No runtime Python sources found"
    for path in sources:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            location = f"{path.relative_to(ROOT)}:{number}"
            assert not HAN.search(line), f"Han character: {location}"
            assert not GENDERED_PRONOUN.search(line), f"Gendered pronoun: {location}"

