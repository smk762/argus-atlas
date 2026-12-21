from __future__ import annotations

from pathlib import Path

import pytest
from argus_cortex import hashing as cortex_hashing
from argus_cortex.hashing import sha256_hex

from argus_atlas import hashing
from argus_atlas.hashing import sha256_cached, sha256_file


def test_atlas_hashing_is_cortexs() -> None:
    assert hashing.sha256_file is cortex_hashing.sha256_file
    assert hashing.sha256_cached is cortex_hashing.sha256_cached


def test_a_cached_digest_is_not_rehashed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cortex_hashing.clear_cache()
    path = tmp_path / "a.bin"
    path.write_bytes(b"abc")
    first = sha256_cached(path)
    monkeypatch.setattr(cortex_hashing, "sha256_file", lambda _path: pytest.fail("hashed twice"))
    assert sha256_cached(path) == first == sha256_hex(b"abc")
    monkeypatch.undo()
    assert sha256_file(path) == first
