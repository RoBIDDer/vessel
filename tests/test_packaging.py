from __future__ import annotations

from pathlib import Path

import vessel.core.lifecycle as lifecycle
from tests.conftest import ROOT


def test_runtime_updates_file_is_present() -> None:
    # lifecycle reads UPDATES.md next to the package; this also runs inside the built image.
    assert (Path(lifecycle.__file__).resolve().parents[2] / "UPDATES.md").is_file()


def test_image_build_ships_updates_file() -> None:
    # The dev service mounts the repository, so the check above alone cannot catch a bad Dockerfile there.
    dockerfile = ROOT / "Dockerfile"
    if not dockerfile.exists():  # running inside the image, where the test above already covers it
        return
    assert "COPY UPDATES.md ./" in dockerfile.read_text(encoding="utf-8")
    assert "!UPDATES.md" in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()


def test_image_build_ships_license_before_install() -> None:
    dockerfile = ROOT / "Dockerfile"
    if not dockerfile.exists():
        return
    content = dockerfile.read_text(encoding="utf-8")
    copy = "COPY pyproject.toml README.md LICENSE ./"
    assert copy in content
    assert content.index(copy) < content.index("RUN pip install")
    ignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "!LICENSE" in ignore and "!NOTICE" in ignore
