from __future__ import annotations

import pytest

from vessel.core.isolation import authorize, authorize_prefix, canon
from vessel.types import Scope


@pytest.mark.parametrize("path", [
    "", "public", "Public/a.md", "public/A.md", "public/../private/a.md", "public/./a.md",
    "../public/a.md", "/public/a.md", "viking://public/a.md", "public\\a.md", "public//a.md",
    "public/a.md/", "ops/a.md", "ops/../public/a.md", "public/%2e%2e/a.md", "c:/public/a.md",
    "users/x-name/a.md", "users/x-1", "private//a.md", "public/a\x00.md", "public/ a.md",
    "public/.abstract.md", "public/.hidden/a.md", "users/x-1000002/.overview.md",
])
def test_canon_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises(ValueError):
        canon(path)


@pytest.mark.parametrize("path", ["public/a.md", "private/notes/a.md", "users/x-1000002/a.md"])
def test_canon_preserves_valid_paths(path: str) -> None:
    assert canon(path) == path


@pytest.mark.parametrize("write", [False, True])
@pytest.mark.parametrize("kind,is_owner", [("main", False), ("dm", False), ("dm", True)])
@pytest.mark.parametrize("bucket", ["public", "private", "users/x-1000002"])
def test_bucket_permission_matrix(kind: str, is_owner: bool, bucket: str, write: bool) -> None:
    scope = Scope(kind, "x", "c1", "1000002", is_owner)
    path = f"{bucket}/notes.md"
    assert authorize(path, scope, write=write) == path


def test_main_can_access_private_regardless_of_owner_flag() -> None:
    for owner in (False, True):
        assert authorize("private/a.md", Scope("main", is_owner=owner)) == "private/a.md"


@pytest.mark.parametrize("path", ["public/raw/a.json", "private/raw/a.json", "users/x-1000002/raw/a.json", "public/soul.md", "public/nested/raw/a.json"])
def test_raw_and_soul_are_read_only(path: str) -> None:
    scope = Scope("dm", "x", "c1", "1000002", True)
    assert authorize(path, scope) == path
    with pytest.raises(PermissionError):
        authorize(path, scope, write=True)


def test_other_users_and_prefixes_are_allowed_but_invalid_paths_are_denied() -> None:
    scope = Scope("dm", "x", "c1", "1000002")
    assert authorize_prefix("public/", scope) == "public/"
    for path in ["users/x-1000003/a.md", "users/y-1000002/a.md"]:
        assert authorize(path, scope) == path
    for prefix in ["private/", "users/x-1000003/", "users/"]:
        assert authorize_prefix(prefix, scope) == prefix
    for prefix in ["public//", "public/../private/", "users//", "users/x-name/"]:
        with pytest.raises(ValueError):
            authorize_prefix(prefix, scope)

