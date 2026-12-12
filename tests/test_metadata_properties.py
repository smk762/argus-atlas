"""Property tests for the payload an output image carries (#131).

``metadata`` writes a bake's request into the PNG and reads it back, from files this package wrote and from
files it did not. The properties: what goes in comes out, embedding again replaces rather than piles up and
never touches the image chunks, and a reader given any bytes answers with its documented type, ``None``, or
(for something that is not a PNG) :class:`AtlasError`.
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from argus_atlas.metadata import (
    TEXT_KEY,
    build_exif,
    embed_png,
    parse_exif_description,
    payload_json,
    read_png_payload,
)
from argus_atlas.models import AtlasError
from argus_atlas.png import png_size, write_png

SIGNATURE = b"\x89PNG\r\n\x1a\n"
OURS = TEXT_KEY.encode() + b"\x00"
tmp_ok = settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)

json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False) | st.text(max_size=20),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner, max_size=4),
    max_leaves=12,
)
payloads = st.dictionaries(st.text(max_size=12), json_values, max_size=6)


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)


def _read_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    """The test's own chunk reader, CRC checked, for a PNG it expects to be well formed."""
    assert data[:8] == SIGNATURE
    out, pos = [], 8
    while pos < len(data):
        (length,) = struct.unpack(">I", data[pos : pos + 4])
        kind, body = data[pos + 4 : pos + 8], data[pos + 8 : pos + 8 + length]
        (crc,) = struct.unpack(">I", data[pos + 8 + length : pos + 12 + length])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF, kind
        out.append((kind, body))
        pos += 12 + length
    assert out[-1][0] == b"IEND"
    return out


def _is_metadata(kind: bytes, body: bytes) -> bool:
    return kind == b"eXIf" or (kind == b"tEXt" and body.startswith(OURS))


# Chunks another tool (or an earlier embed) may have left before the image data.
_other_chunks = st.lists(
    st.one_of(
        st.tuples(st.just(b"tEXt"), st.binary(max_size=30).map(lambda b: b"Comment\x00" + b)),
        st.tuples(st.just(b"tEXt"), st.binary(max_size=30).map(lambda b: OURS + b)),
        st.tuples(st.just(b"eXIf"), st.binary(max_size=40)),
        st.tuples(st.just(b"eXIf"), st.text(max_size=20).map(build_exif)),
        st.tuples(st.sampled_from([b"pHYs", b"gAMA", b"zTXt", b"tIME"]), st.binary(max_size=20)),
    ),
    max_size=4,
)


def _png_with(path: Path, extra: list[tuple[bytes, bytes]], width: int = 3, height: int = 2) -> bytes:
    """A real small PNG with *extra* chunks between IHDR and IDAT."""
    write_png(path, width, height)
    ihdr, *rest = _read_chunks(path.read_bytes())
    data = SIGNATURE + b"".join(_chunk(k, b) for k, b in [ihdr, *extra, *rest])
    path.write_bytes(data)
    return data


# ── EXIF ─────────────────────────────────────────────────────────────────────


@given(st.text(max_size=200), st.text(max_size=40))
@example("", "")
@example("abc", "s")  # with its NUL, four bytes: stored in the entry itself
@example("abcd", "abcd")
@example("café", "x")
@example("ends in nul\x00", "x")
def test_exif_description_round_trips(description: str, software: str) -> None:
    # EXIF ASCII: anything else is written as '?', and the value ends at its trailing NULs.
    want = description.encode("ascii", "replace").decode("ascii").rstrip("\x00")
    assert parse_exif_description(build_exif(description, software)) == want


@given(payloads)
def test_a_payload_survives_exif_exactly(payload: dict) -> None:
    text = payload_json(payload)
    assert parse_exif_description(build_exif(text)) == text
    assert json.loads(text) == payload


_exif_like = st.one_of(
    st.binary(max_size=120),
    st.builds(lambda head, rest: head + rest, st.sampled_from([b"II*\x00", b"MM\x00*"]), st.binary(max_size=120)),
    # One of ours, cut short or with bytes changed.
    st.builds(
        lambda blob, cut, edits: bytes((edits.get(i, b)) for i, b in enumerate(blob[: max(0, len(blob) - cut)])),
        st.text(max_size=30).map(build_exif),
        st.integers(0, 80),
        st.dictionaries(st.integers(0, 120), st.integers(0, 255), max_size=6),
    ),
)


@given(_exif_like)
@example(b"II*\x00\xff\xff\xff\xff")
@example(b"II*\x00\x08\x00\x00\x00\xff\xff")  # claims 65535 entries
@example(b"MM\x00*\x00\x00\x00\x08\x00\x01\x01\x0e\x00\x02\xff\xff\xff\xff\xff\xff\xff\xff")
def test_parse_exif_description_never_raises(blob: bytes) -> None:
    got = parse_exif_description(blob)
    assert got is None or isinstance(got, str)


# ── embed, then read ─────────────────────────────────────────────────────────


@tmp_ok
@given(payload=payloads, extra=_other_chunks)
@example(payload={}, extra=[])
@example(payload={"prompt": "ünïcode ✓", "seed": 7}, extra=[(b"tEXt", OURS + b"stale")])
def test_embed_then_read_returns_the_payload(tmp_path: Path, payload: dict, extra: list) -> None:
    path = tmp_path / "fantasy.png"
    before = _read_chunks(_png_with(path, extra))
    embed_png(path, payload)
    assert read_png_payload(path) == payload
    assert png_size(path) == (3, 2)
    after = _read_chunks(path.read_bytes())
    kinds = [k for k, _ in after]
    # One of each, ahead of the image data; everything that was not metadata is byte for byte what it was.
    assert kinds.count(b"eXIf") == 1 and sum(1 for k, b in after if k == b"tEXt" and b.startswith(OURS)) == 1
    assert kinds.index(b"eXIf") < kinds.index(b"IDAT")
    assert next(i for i, (k, b) in enumerate(after) if _is_metadata(k, b) and k == b"tEXt") < kinds.index(b"IDAT")
    assert [c for c in after if not _is_metadata(*c)] == [c for c in before if not _is_metadata(*c)]
    assert parse_exif_description(dict(after)[b"eXIf"]) == payload_json(payload)


@tmp_ok
@given(first=payloads, second=payloads, extra=_other_chunks)
def test_embedding_twice_replaces_the_metadata_and_keeps_the_image(
    tmp_path: Path, first: dict, second: dict, extra: list
) -> None:
    path = tmp_path / "fantasy.png"
    before = _read_chunks(_png_with(path, extra))
    embed_png(path, first)
    once = path.read_bytes()
    embed_png(path, first)
    assert path.read_bytes() == once, "the same payload again changes nothing"
    embed_png(path, second)
    after = _read_chunks(path.read_bytes())
    assert sum(1 for k, _ in after if k == b"eXIf") == 1
    assert sum(1 for k, b in after if k == b"tEXt" and b.startswith(OURS)) == 1
    assert [c for c in after if not _is_metadata(*c)] == [c for c in before if not _is_metadata(*c)]
    assert read_png_payload(path) == second


# ── reading anything ─────────────────────────────────────────────────────────

_any_chunks = st.lists(
    st.one_of(
        st.tuples(st.just(b"tEXt"), st.binary(max_size=40).map(lambda b: OURS + b)),
        st.tuples(st.just(b"tEXt"), json_values.map(lambda v: OURS + json.dumps(v).encode("latin-1", "replace"))),
        st.tuples(st.just(b"eXIf"), _exif_like),
        st.tuples(st.just(b"eXIf"), json_values.map(lambda v: build_exif(json.dumps(v)))),
        st.tuples(st.sampled_from([b"IHDR", b"IDAT", b"IEND", b"tEXt"]), st.binary(max_size=20)),
        st.tuples(st.binary(min_size=4, max_size=4), st.binary(max_size=20)),
    ),
    max_size=6,
)
_any_file = st.one_of(
    st.binary(max_size=200),
    st.binary(max_size=200).map(lambda b: SIGNATURE + b),
    # Well-framed chunks of any kind, sometimes cut short.
    st.builds(
        lambda chunks, cut: (SIGNATURE + b"".join(_chunk(k, b) for k, b in chunks))[: -cut or None],
        _any_chunks,
        st.integers(0, 12),
    ),
)


@tmp_ok
@given(data=_any_file)
@example(data=SIGNATURE + _chunk(b"tEXt", OURS + b"not json"))  # raised a JSON error
@example(data=SIGNATURE + _chunk(b"tEXt", OURS + b"[1, 2]"))  # returned a list
@example(data=SIGNATURE + _chunk(b"tEXt", OURS + b"7"))
@example(data=SIGNATURE + _chunk(b"tEXt", OURS))
@example(data=SIGNATURE + _chunk(b"eXIf", build_exif("[1]")))
@example(data=b"")
def test_read_png_payload_gives_a_dict_or_none_or_says_it_is_not_a_png(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "any.png"
    path.write_bytes(data)
    try:
        got = read_png_payload(path)
    except AtlasError:
        return  # no signature, or a chunk cut short
    assert got is None or isinstance(got, dict)


@tmp_ok
@given(payload=payloads, junk=st.one_of(st.binary(max_size=30), json_values.map(lambda v: json.dumps(v).encode())))
@example(payload={"seed": 1}, junk=b"not json")
@example(payload={"seed": 1}, junk=b"[1]")
def test_an_unreadable_text_chunk_falls_back_to_the_exif_payload(tmp_path: Path, payload: dict, junk: bytes) -> None:
    try:
        broken = not isinstance(json.loads(junk.decode("latin-1")), dict)
    except ValueError:
        broken = True
    path = tmp_path / "any.png"
    path.write_bytes(SIGNATURE + _chunk(b"eXIf", build_exif(payload_json(payload))) + _chunk(b"tEXt", OURS + junk))
    got = read_png_payload(path)
    assert got == (payload if broken else json.loads(junk.decode("latin-1")))


def test_a_file_that_is_not_a_png_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "not.png"
    path.write_bytes(b"GIF89a")
    with pytest.raises(AtlasError):
        read_png_payload(path)
