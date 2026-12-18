"""Property tests for the tile maths and the chunk addressing (#131).

``mercator`` and ``addressing`` decide which tiles a box covers and where a chunk's canvas sits; argus-realms
imports the addressing for its game rules. Example tests pin a few tiles; these generate the rest, and where a
second way to get the answer exists (``intersects`` over every tile of a small grid, a hand-written reading of
``z/x/y``) the property is agreement with it.
"""

from __future__ import annotations

import math

import pytest
from hypothesis import assume, example, given
from hypothesis import strategies as st

from argus_atlas.addressing import (
    CHUNK_SIZES,
    canvas_bbox,
    chunk_bbox,
    chunk_grids,
    neighbour_tiles,
    parse_tile,
    validate_chunk,
)
from argus_atlas.blocks import bbox_tiles
from argus_atlas.mercator import (
    ORIGIN_SHIFT,
    bbox_to_mercator,
    intersects,
    lonlat_to_mercator,
    mercator_to_bbox,
    mercator_to_lonlat,
    tile_bounds,
    tiles_covering,
)
from argus_atlas.models import MAX_LATITUDE, MAX_LONG_SIDE, MAX_ZOOM, SIDE_MULTIPLE, AtlasError

WORLD = 2 * ORIGIN_SHIFT


def tiles(max_zoom: int = MAX_ZOOM) -> st.SearchStrategy[tuple[int, int, int]]:
    """Any tile ``(z, x, y)`` of the XYZ grid down to *max_zoom*."""
    return st.integers(0, max_zoom).flatmap(
        lambda z: st.tuples(st.just(z), st.integers(0, (1 << z) - 1), st.integers(0, (1 << z) - 1))
    )


# ── tiles_covering ───────────────────────────────────────────────────────────


@given(tiles(22))
@example((3, 0, 0))  # was (0, 0, 1, 1): the tile's own east and south edges land a hair past the grid line
@example((3, 1, 4))
@example((3, 3, 0))
def test_a_tile_covers_exactly_itself(tile: tuple[int, int, int]) -> None:
    z, x, y = tile
    assert tiles_covering(tile_bounds(z, x, y), z) == (x, y, x, y)


@given(tiles())
@example((3, 0, 0))
@example((0, 0, 0))
@example((MAX_ZOOM, (1 << MAX_ZOOM) - 1, (1 << MAX_ZOOM) - 1))
def test_the_lonlat_box_of_a_tile_is_a_block_of_that_one_tile(tile: tuple[int, int, int]) -> None:
    # What `block --bbox` does with a box drawn on tile edges: no extra row or column of chunks.
    z, x, y = tile
    assert bbox_tiles(chunk_bbox(z, x, y), z) == [(z, x, y)]


@st.composite
def _edge_boxes(draw: st.DrawFn) -> tuple[int, tuple[float, float, float, float]]:
    """A zoom and a box whose sides sit on, a hair off, or well off the tile edges of that zoom.

    Never within a few nanometres of ``EDGE_EPS`` itself off an edge: there the two implementations may round
    the comparison differently, and neither answer is wrong.
    """
    z = draw(st.integers(0, 4))
    n = 1 << z
    size = WORLD / n
    offset = st.one_of(
        st.just(0.0),
        st.floats(-1e-8, 1e-8),
        st.floats(1e-3, size / 2),
        st.floats(-size / 2, -1e-3),
    )

    def side() -> float:
        return draw(st.integers(0, n)) * size - ORIGIN_SHIFT + draw(offset)

    xs, ys = sorted((side(), side())), sorted((side(), side()))
    return z, (xs[0], ys[0], xs[1], ys[1])


@given(_edge_boxes())
def test_tiles_covering_is_exactly_the_tiles_the_box_intersects(case: tuple[int, tuple[float, ...]]) -> None:
    z, box = case
    n = 1 << z
    want = {(x, y) for x in range(n) for y in range(n) if intersects(tile_bounds(z, x, y), box)}
    assume(want)  # a sliver on an edge, or a box off the world: no tile to name
    x0, y0, x1, y1 = tiles_covering(box, z)
    assert {(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)} == want


@given(
    st.integers(0, 22),
    st.tuples(*[st.floats(-3 * ORIGIN_SHIFT, 3 * ORIGIN_SHIFT)] * 4),
)
def test_tiles_covering_always_names_a_range_inside_the_grid(z: int, box: tuple[float, ...]) -> None:
    x0, y0, x1, y1 = tiles_covering(box, z)
    assert 0 <= x0 <= x1 < (1 << z) and 0 <= y0 <= y1 < (1 << z)


# ── projection ───────────────────────────────────────────────────────────────

lons = st.floats(-180.0, 180.0)
lats = st.floats(-MAX_LATITUDE, MAX_LATITUDE)


@given(lons, lats)
@example(180.0, MAX_LATITUDE)
@example(-180.0, -MAX_LATITUDE)
@example(0.0, 0.0)
def test_lonlat_round_trips_through_mercator(lon: float, lat: float) -> None:
    x, y = lonlat_to_mercator(lon, lat)
    # The latitude cap is the 8-decimal constant: its y is a quarter of a millimetre past the square world.
    assert abs(x) <= ORIGIN_SHIFT + 1e-6 and abs(y) <= ORIGIN_SHIFT + 1e-3
    back_lon, back_lat = mercator_to_lonlat(x, y)
    assert abs(back_lon - lon) <= 1e-9 and abs(back_lat - lat) <= 1e-9


@given(lons, st.floats(-90.0, 90.0))
def test_a_latitude_past_the_cap_projects_as_the_cap(lon: float, lat: float) -> None:
    capped = max(-MAX_LATITUDE, min(MAX_LATITUDE, lat))
    assert lonlat_to_mercator(lon, lat) == lonlat_to_mercator(lon, capped)


@st.composite
def _extents(draw: st.DrawFn, pad: float = 0.0) -> tuple[float, float, float, float]:
    """A metre extent at least a millimetre each way: inside the world, or reaching up to *pad* past it."""
    lo, hi = -ORIGIN_SHIFT - pad, ORIGIN_SHIFT + pad
    xmin = draw(st.floats(lo, ORIGIN_SHIFT - 1e-3))
    ymin = draw(st.floats(lo, ORIGIN_SHIFT - 1e-3))
    xmax = draw(st.floats(max(xmin, -ORIGIN_SHIFT) + 1e-3, hi))
    ymax = draw(st.floats(max(ymin, -ORIGIN_SHIFT) + 1e-3, hi))
    return xmin, ymin, xmax, ymax


@given(_extents())
@example((-ORIGIN_SHIFT, -ORIGIN_SHIFT, ORIGIN_SHIFT, ORIGIN_SHIFT))
def test_mercator_to_bbox_takes_any_extent_inside_the_world_and_gives_it_back(extent: tuple[float, ...]) -> None:
    bbox = mercator_to_bbox(*extent)  # BBox refuses an unordered or out-of-range box: never here
    # To a millimetre: the latitude cap (8 decimals) is a quarter of a millimetre off the square world's edge.
    for got, want in zip(bbox_to_mercator(bbox), extent, strict=True):
        assert abs(got - want) <= 1e-3


@given(_extents(pad=WORLD))
def test_mercator_to_bbox_clamps_an_extent_that_reaches_past_the_world(extent: tuple[float, ...]) -> None:
    bbox = mercator_to_bbox(*extent)
    assert -180.0 <= bbox.west < bbox.east <= 180.0
    assert -MAX_LATITUDE <= bbox.south < bbox.north <= MAX_LATITUDE


boxes = st.tuples(*[st.floats(-WORLD, WORLD)] * 4)


@given(boxes, boxes, st.floats(0.0, 1e3))
def test_intersects_is_symmetric(a: tuple[float, ...], b: tuple[float, ...], eps: float) -> None:
    assert intersects(a, b, eps) == intersects(b, a, eps)
    assert intersects(a, b) == intersects(b, a)


@given(tiles(22))
def test_a_tile_intersects_itself_and_none_of_its_neighbours(tile: tuple[int, int, int]) -> None:
    z, x, y = tile
    own = tile_bounds(z, x, y)
    assert intersects(own, own)
    for neighbour in neighbour_tiles(z, x, y):
        assert not intersects(own, tile_bounds(*neighbour)), neighbour


# ── parse_tile ───────────────────────────────────────────────────────────────

_DIGITS = "0123456789"
_tile_like = st.builds(
    lambda pad, parts, sep, tail: pad + sep.join(parts) + tail,
    st.sampled_from(["", " ", "\n", "\t "]),
    st.lists(st.text(_DIGITS + "-+ ²٣.e", max_size=11), min_size=1, max_size=4),
    st.sampled_from(["/", "/", "/", "//", ",", " / "]),
    st.sampled_from(["", " ", "\n", "/", "x"]),
)


def _read_tile(text: str) -> tuple[int, int, int] | None:
    """The test's own reading of ``z/x/y``: three runs of ASCII digits (2, 9 and 9 at most), in the grid."""
    parts = text.strip().split("/")
    if len(parts) != 3 or any(not p or set(p) - set(_DIGITS) for p in parts):
        return None
    if len(parts[0]) > 2 or len(parts[1]) > 9 or len(parts[2]) > 9:
        return None
    z, x, y = (int(p) for p in parts)
    if z > MAX_ZOOM or x >= 2**z or y >= 2**z:
        return None
    return z, x, y


@given(st.one_of(st.text(max_size=40), _tile_like))
@example("1/1/1\n")
@example("²/0/0")  # str.isdigit() takes it, int() does not
@example("٣/0/0")
@example("99999999999999999999/0/0")
@example("15/0/0")
@example("0/1/0")
@example("-0/0/0")
@example("0/0/0/0")
def test_parse_tile_reads_a_tile_or_raises_atlas_error(text: str) -> None:
    want = _read_tile(text)
    if want is None:
        with pytest.raises(AtlasError):
            parse_tile(text)
    else:
        assert parse_tile(text) == want


@given(tiles(), st.sampled_from(["", " ", "\n"]))
def test_parse_tile_round_trips_every_tile(tile: tuple[int, int, int], pad: str) -> None:
    z, x, y = tile
    assert parse_tile(f"{pad}{z}/{x}/{y}{pad}") == tile


# ── chunks ───────────────────────────────────────────────────────────────────


def _chunk_is_valid(z: int, size: int, margin: int) -> bool:
    """The test's own copy of the rule: a known size, a margin on the 32 px lattice, a canvas the model can
    paint, and native tiles no finer than the zoom cap."""
    if size not in (256, 512, 1024) or margin < 0 or margin % 32:
        return False
    return size + 2 * margin <= 1536 and z + {256: 0, 512: 1, 1024: 2}[size] <= 14


@given(
    st.integers(0, 40),
    st.one_of(st.sampled_from(CHUNK_SIZES), st.integers(-2048, 4096)),
    st.one_of(st.integers(0, 24).map(lambda k: 32 * k), st.integers(-64, 1024)),
)
@example(12, 1024, 256)
@example(12, 1024, 288)
@example(13, 1024, 0)
def test_validate_chunk_refuses_exactly_what_breaks_the_lattice_or_a_cap(z: int, size: int, margin: int) -> None:
    if _chunk_is_valid(z, size, margin):
        validate_chunk(z, size, margin)
    else:
        with pytest.raises(AtlasError):
            validate_chunk(z, size, margin)


@st.composite
def chunks(draw: st.DrawFn) -> tuple[int, int, int, int, int]:
    """A tile with a size and margin ``validate_chunk`` accepts."""
    size = draw(st.sampled_from(CHUNK_SIZES))
    margin = 32 * draw(st.integers(0, (MAX_LONG_SIDE - size) // 64))
    z = draw(st.integers(0, MAX_ZOOM - {256: 0, 512: 1, 1024: 2}[size]))
    n = 1 << z
    return z, draw(st.integers(0, n - 1)), draw(st.integers(0, n - 1)), size, margin


@given(chunks())
@example((0, 0, 0, 1024, 256))
@example((12, 4095, 4095, 1024, 128))
def test_the_canvas_is_the_tile_plus_its_margin_on_one_pixel_grid(chunk: tuple[int, int, int, int, int]) -> None:
    z, x, y, size, margin = chunk
    canvas, inner = chunk_grids(z, x, y, size=size, margin=margin)
    assert (inner.width, inner.height) == (size, size)
    assert canvas.width == canvas.height == size + 2 * margin
    assert canvas.width % SIDE_MULTIPLE == 0 and canvas.width <= MAX_LONG_SIDE
    # One resolution, and the tile's own extent.
    res = inner.resolution
    assert canvas.resolution == res and canvas.pixel_height == inner.pixel_height == -res
    for got, want in zip(inner.bounds, tile_bounds(z, x, y), strict=True):
        assert math.isclose(got, want, abs_tol=res * 1e-6)
    # The inner grid starts exactly `margin` pixels into the canvas and ends `margin` pixels before its far
    # side (to a millionth of a pixel: the offsets are float metres).
    assert math.isclose((inner.ulx - canvas.ulx) / res, margin, abs_tol=1e-6)
    assert math.isclose((canvas.uly - inner.uly) / res, margin, abs_tol=1e-6)
    assert math.isclose((canvas.lrx - inner.lrx) / res, margin, abs_tol=1e-6)
    assert math.isclose((inner.lry - canvas.lry) / res, margin, abs_tol=1e-6)
    cx0, cy0, cx1, cy1 = canvas.bounds
    ix0, iy0, ix1, iy1 = inner.bounds
    assert cx0 <= ix0 < ix1 <= cx1 and cy0 <= iy0 < iy1 <= cy1


@given(chunks())
@example((0, 0, 0, 1024, 256))
def test_a_chunk_always_has_a_lonlat_box_and_its_canvas_box_holds_it(chunk: tuple[int, int, int, int, int]) -> None:
    z, x, y, size, margin = chunk
    tile, canvas = chunk_bbox(z, x, y), canvas_bbox(z, x, y, size=size, margin=margin)
    assert canvas.west <= tile.west + 1e-9 and tile.east <= canvas.east + 1e-9
    assert canvas.south <= tile.south + 1e-9 and tile.north <= canvas.north + 1e-9


# ── neighbours ───────────────────────────────────────────────────────────────


@given(tiles(22))
@example((0, 0, 0))
@example((1, 0, 0))
@example((2, 3, 3))
def test_neighbours_are_the_distinct_in_grid_tiles_one_step_away(tile: tuple[int, int, int]) -> None:
    z, x, y = tile
    n = 1 << z
    around = neighbour_tiles(z, x, y)
    assert len(around) == len(set(around)) <= 8 and tile not in around
    for nz, nx, ny in around:
        assert nz == z and 0 <= nx < n and 0 <= ny < n
        assert max(abs(nx - x), abs(ny - y)) == 1
    # Every in-grid tile one step away is there: 8 inland, fewer only on an edge of the world.
    columns = min(x + 1, n - 1) - max(x - 1, 0) + 1
    rows = min(y + 1, n - 1) - max(y - 1, 0) + 1
    assert len(around) == columns * rows - 1


@given(tiles(22))
def test_being_a_neighbour_is_mutual(tile: tuple[int, int, int]) -> None:
    for neighbour in neighbour_tiles(*tile):
        assert tile in neighbour_tiles(*neighbour)
