"""Property tests for the code that takes a caller's path, a tag for an OSM query, or a name for an upload (#131).

Each is compared with a second implementation: ``os.path.realpath`` and ``commonpath`` for the path root,
SQLite and ``re`` for the two OSM filters, and python-multipart (the parser the server side of an upload
uses) for the multipart body.
"""

from __future__ import annotations

import errno
import os
import re
import sqlite3
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from python_multipart import MultipartParser

from argus_atlas.backends.http import _quoted, encode_multipart
from argus_atlas.config import resolve_under_root
from argus_atlas.models import AtlasError
from argus_atlas.osm import LAYER_PRESETS, _check_tokens, _overpass_filter, _sql_filter

tmp_ok = settings(suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)

# ── resolve_under_root ───────────────────────────────────────────────────────

SEGMENTS = st.sampled_from(
    [
        "a",
        "b",
        "f.txt",
        "new",
        "in",
        "out",
        "abs_out",
        "up",
        "back",
        "loop",
        "l1",
        "dangling",
        "dangle_out",
        "hop1",
        "hop2",
    ]
    + ["..", "..", ".", "", "~"]
)
NO_SUCH_USER = "~no-such-user-argus-atlas"


def _tree(base: Path) -> tuple[Path, Path]:
    """``(root, outside)``: a root with files, and links that stay in, lead out, dangle and loop."""
    root, outside = base / "root", base / "outside"
    if root.exists():
        return root, outside
    (root / "a").mkdir(parents=True)
    (root / "b").mkdir()
    (root / "a" / "f.txt").write_text("in")
    outside.mkdir()
    (outside / "secret.txt").write_text("out")
    (root / "in").symlink_to("a")
    (root / "out").symlink_to("../outside")
    (root / "abs_out").symlink_to(outside)
    (root / "up").symlink_to("..")
    (root / "a" / "back").symlink_to("../b")
    (root / "b" / "out").symlink_to("../../outside/secret.txt")
    (root / "loop").symlink_to("loop")
    (root / "l1").symlink_to("l2")
    (root / "l2").symlink_to("l1")
    (root / "hop1").symlink_to("loop/../hop2")
    (root / "hop2").symlink_to("loop/../out")
    (root / "dangling").symlink_to("nowhere/x")
    (root / "dangle_out").symlink_to("../outside/nope")
    return root, outside


def _loops(path: str) -> bool:
    try:
        os.stat(path)
    except OSError as exc:
        return exc.errno == errno.ELOOP
    return False


def _realpath(path: str) -> str:
    """``os.path.realpath`` until it settles: across a symlink loop one pass leaves links unfollowed."""
    for _ in range(50):
        path, before = os.path.realpath(path), path
        if path == before:
            break
    return path


@st.composite
def _candidates(draw: st.DrawFn) -> tuple[str, str]:
    """``(prefix kind, path)``: segments of the tree joined up, relative or under an absolute prefix."""
    rel = "/".join(draw(st.lists(SEGMENTS, max_size=6)))
    kind = draw(st.sampled_from(["rel", "rel", "rel", "root", "outside", "base", "slash", "nouser"]))
    return kind, rel


@tmp_ok
@given(case=st.one_of(_candidates(), st.text(max_size=30).map(lambda t: ("rel", t))))
@example(case=("rel", "loop"))  # a RuntimeError before Python 3.13
@example(case=("rel", "a/../l1/x"))
@example(case=("rel", "loop/../out"))  # came back as root/out, a link that leaves the root
@example(case=("rel", "l1/../b/out"))
@example(case=("rel", "hop1/secret.txt"))
@example(case=("rel", "back/../loop"))
@example(case=("nouser", "x"))  # a RuntimeError: no such user to expand
@example(case=("rel", "out/secret.txt"))
@example(case=("rel", "b/out"))
@example(case=("rel", "up/root/a/f.txt"))
@example(case=("root", "in/back/../a/f.txt"))
@example(case=("rel", "dangle_out"))
@example(case=("rel", "a\x00b"))
@example(case=("rel", ""))
def test_resolve_under_root_stays_under_the_root_or_raises_atlas_error(tmp_path: Path, case: tuple[str, str]) -> None:
    root, outside = _tree(tmp_path)
    kind, rel = case
    candidate = {
        "rel": rel,
        "root": f"{root}/{rel}",
        "outside": f"{outside}/{rel}",
        "base": f"{tmp_path}/{rel}",
        "slash": f"/{rel}",
        "nouser": f"{NO_SUCH_USER}/{rel}",
    }[kind]
    real_root = os.path.realpath(root)
    try:
        got = resolve_under_root(root, candidate)
    except AtlasError:
        got = None
    else:
        # Whatever else: a returned path is the real root or below it, links followed.
        assert os.path.commonpath([real_root, _realpath(str(got))]) == real_root, candidate
        assert got.is_absolute()

    if not candidate or "\x00" in candidate or "\\" in candidate:
        # Backslashes are refused by argus_cortex.fs.safe_join (Windows separator).
        assert got is None
        return
    if Path(candidate).parts[:1] and Path(candidate).parts[0].startswith("~"):
        # `~` and `~user` name a home directory, never a file under the root.
        assert got is None, candidate
        return
    joined = candidate if os.path.isabs(candidate) else os.path.join(real_root, candidate)
    want = _realpath(joined)
    if _loops(want):
        assert got is None, f"{candidate!r} ends in a symlink loop, so {got} still holds an unfollowed link"
        return
    if _loops(joined):
        return  # the loop is crossed and left again (loop/../a): the OS refuses the path, so either answer is safe
    if os.path.commonpath([real_root, want]) == real_root:
        assert got == Path(want), candidate
    else:
        assert got is None, f"{candidate!r} resolves to {want}, outside the root"


# ── OSM filters ──────────────────────────────────────────────────────────────

_TOKEN_CHARS = "abcXYZ019_:-"
tokens = st.text(_TOKEN_CHARS, min_size=1, max_size=8)
# Mostly tokens, with what must never get through mixed in.
_wild = st.one_of(tokens, tokens, st.text(max_size=8), st.text(_TOKEN_CHARS + "\"'|)(\\\n ;=~]", max_size=8))


def _is_token(value: object) -> bool:
    """The test's own copy of the rule: ASCII letters, digits, ``_``, ``:`` or ``-``, and at least one."""
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_:-")
    return isinstance(value, str) and bool(value) and not set(value) - allowed


@given(_wild, st.none() | st.lists(_wild | st.integers() | st.none(), max_size=4))
@example("highway", ["primary\n"])
@example("name:en", None)
@example('a"]', None)
@example("k", ["a'b"])
@example("k", ["a|b"])
@example("ké", None)
@example("", None)
def test_only_plain_tokens_reach_a_filter(tag: str, values: list | None) -> None:
    ok = _is_token(tag) and all(_is_token(v) for v in values or [])
    for build in (_check_tokens, _overpass_filter, _sql_filter):
        if ok:
            build(tag, values)
        else:
            with pytest.raises(AtlasError):
                build(tag, values)


def _parse_overpass(flt: str) -> tuple[str, set[str] | re.Pattern[str] | None]:
    """An Overpass QL tag filter read back: ``(key, None | {value} | compiled regex)``."""
    if m := re.fullmatch(r'\["([^"\\]*)"\]', flt):
        return m[1], None
    if m := re.fullmatch(r'\["([^"\\]*)"="([^"\\]*)"\]', flt):
        return m[1], {m[2]}
    m = re.fullmatch(r'\["([^"\\]*)"~"([^"\\]*)"\]', flt)
    assert m, flt
    return m[1], re.compile(m[2])


@given(tokens, st.none() | st.lists(tokens, min_size=1, max_size=5), st.lists(tokens, max_size=8))
@example("highway", ["a", "ab"], ["b", "aab", "a-", "-a"])
@example("a:b-c", ["x-y", "x"], ["y", "x-", "xy"])
def test_the_overpass_filter_matches_exactly_the_tag_and_values(
    tag: str, values: list[str] | None, others: list[str]
) -> None:
    key, matcher = _parse_overpass(_overpass_filter(tag, values))
    assert key == tag
    if values is None:
        assert matcher is None
        return
    probes = set(values) | set(others) | {v + "x" for v in values} | {"x" + v for v in values} | {""}
    if isinstance(matcher, set):
        matched = probes & matcher
    else:
        assert matcher is not None
        matched = {p for p in probes if matcher.search(p)}  # Overpass matches a regex anywhere in the value
    assert matched == set(values)


@given(tokens, st.none() | st.lists(tokens, min_size=1, max_size=5), st.lists(tokens, max_size=8))
@example("name:en", None, ["x"])
@example("a-b", ["x", "X"], ["x ", "y"])
@example("id", ["x"], ["y"])  # the row key's own name must not collide with the tag's
@example("ID", None, ["y"])
def test_the_sql_filter_selects_exactly_the_tag_and_values(
    tag: str, values: list[str] | None, others: list[str]
) -> None:
    # SQLite reads the filter (OGR's -where takes the same quoted identifiers and string literals). The tag is the
    # only named column: any other could be the same column to SQLite, which ignores case.
    db = sqlite3.connect(":memory:")
    try:
        db.execute(f'CREATE TABLE t ("{tag}" TEXT)')
        rows = [None, *sorted(set(values or []) | set(others) | {v + "x" for v in values or []})]
        db.executemany("INSERT INTO t VALUES (?)", [(row,) for row in rows])
        got = [value for (value,) in db.execute(f'SELECT "{tag}" FROM t WHERE {_sql_filter(tag, values)}')]
    finally:
        db.close()
    assert None not in got
    assert set(got) == ({r for r in rows if r is not None} if values is None else set(values))


def test_every_preset_filter_reads_back_as_its_own_tags() -> None:
    for preset in LAYER_PRESETS.values():
        for rules in preset.rules.values():
            for tag, values in rules.items():
                key, matcher = _parse_overpass(_overpass_filter(tag, values))
                assert key == tag
                if values is not None and not isinstance(matcher, set):
                    assert matcher is not None
                    assert all(matcher.search(v) for v in values) and not matcher.search("x".join(values) + "x")


# ── multipart ────────────────────────────────────────────────────────────────


def _parse_multipart(body: bytes, boundary: str) -> list[tuple[dict[bytes, bytes], bytes]]:
    """``[(headers, data)]`` as python-multipart reads the body."""
    parts: list[tuple[dict[bytes, bytes], bytes]] = []
    state: dict[str, bytearray] = {}

    def begin() -> None:
        state.update(field=bytearray(), value=bytearray(), data=bytearray())
        parts.append(({}, b""))

    def header_end() -> None:
        parts[-1][0][bytes(state["field"]).lower()] = bytes(state["value"])
        state.update(field=bytearray(), value=bytearray())

    def part_end() -> None:
        parts[-1] = (parts[-1][0], bytes(state["data"]))

    ended: list[bool] = []
    parser = MultipartParser(
        boundary,
        {
            "on_part_begin": begin,
            "on_header_field": lambda d, s, e: state["field"].extend(d[s:e]),
            "on_header_value": lambda d, s, e: state["value"].extend(d[s:e]),
            "on_header_end": header_end,
            "on_part_data": lambda d, s, e: state["data"].extend(d[s:e]),
            "on_part_end": part_end,
            "on_end": lambda: ended.append(True),
        },
    )
    parser.write(body)
    parser.finalize()
    assert ended == [True], "the closing boundary was read"
    return parts


_DISPOSITION = re.compile(rb'form-data; name="([^"]*)"(?:; filename="([^"]*)")?')
names = st.one_of(st.text(max_size=20), st.text('ab"\r\n%;= \\\x00', max_size=12))


@given(
    field=names,
    filename=names,
    data=st.binary(max_size=300),
    fields=st.dictionaries(names, st.text(max_size=40), max_size=4),
)
@example(field="image", filename='a".png', data=b"\x89PNG", fields={"overwrite": "true"})
@example(field="image", filename='x"\r\nContent-Type: text/html\r\n\r\n', data=b"", fields={})
@example(field="a\r\n\r\nb", filename="f", data=b"\r\n--", fields={'k"; filename="g': "v\r\n--v"})
@example(field="é", filename="карта.png", data=b"\x00\xff", fields={"": ""})
def test_a_multipart_body_parses_back_to_its_fields_filename_and_bytes(
    field: str, filename: str, data: bytes, fields: dict[str, str]
) -> None:
    body, boundary = encode_multipart(field=field, filename=filename, data=data, fields=fields)
    parts = _parse_multipart(body, boundary)
    assert len(parts) == len(fields) + 1

    def disposition(headers: dict[bytes, bytes]) -> tuple[str, str | None]:
        m = _DISPOSITION.fullmatch(headers[b"content-disposition"])
        assert m, headers
        return m[1].decode(), None if m[2] is None else m[2].decode()

    # Names arrive in their WHATWG form-data spelling: a quote, CR or LF percent-escaped, the rest as given.
    for (headers, value), (name, want) in zip(parts[:-1], fields.items(), strict=True):
        assert set(headers) == {b"content-disposition"}
        assert disposition(headers) == (_quoted(name), None)
        assert value == want.encode()
    headers, value = parts[-1]
    assert set(headers) == {b"content-disposition", b"content-type"}
    assert disposition(headers) == (_quoted(field), _quoted(filename))
    assert headers[b"content-type"] == b"image/png"
    assert value == data


@given(st.text(max_size=40))
@example('"\r\n')
@example("%22")
@example('100%"\r\n%0A')
def test_quoted_leaves_nothing_that_ends_a_quoted_parameter(value: str) -> None:
    quoted = _quoted(value)
    assert not set(quoted) & set('"\r\n')
    expected = "".join({"\n": "%0A", "\r": "%0D", '"': "%22"}.get(ch, ch) for ch in value)
    assert quoted == expected
    if not set(value) & set('"\r\n'):
        assert quoted == value
