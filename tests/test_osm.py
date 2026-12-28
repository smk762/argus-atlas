from __future__ import annotations

import json
from pathlib import Path

import pytest

from argus_atlas import osm
from argus_atlas.models import AtlasError, BBox
from tests.conftest import TEST_BBOX, requires_gdal

# A hand-written extract: a closed natural=water way, a trunk road, a residential
# road and a tiny multipolygon forest relation, all inside TEST_BBOX.
_OSM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="test">
<meta osm_base="2026-10-17T10:00:00Z"/>
<node id="1" lat="45.02" lon="10.02"/><node id="2" lat="45.02" lon="10.08"/>
<node id="3" lat="45.06" lon="10.08"/><node id="4" lat="45.06" lon="10.02"/>
<node id="5" lat="45.01" lon="10.01"/><node id="6" lat="45.09" lon="10.19"/>
<node id="7" lat="45.03" lon="10.12"/><node id="8" lat="45.04" lon="10.15"/>
<node id="9" lat="45.07" lon="10.12"/><node id="10" lat="45.07" lon="10.16"/>
<node id="11" lat="45.09" lon="10.16"/><node id="12" lat="45.09" lon="10.12"/>
<way id="100"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="1"/><tag k="natural" v="water"/></way>
<way id="101"><nd ref="5"/><nd ref="6"/><tag k="highway" v="trunk"/></way>
<way id="102"><nd ref="7"/><nd ref="8"/><tag k="highway" v="residential"/></way>
<way id="103"><nd ref="9"/><nd ref="10"/><nd ref="11"/><nd ref="12"/><nd ref="9"/></way>
<relation id="200"><member type="way" ref="103" role="outer"/><tag k="type" v="multipolygon"/><tag k="landuse" v="forest"/></relation>
</osm>
"""


def test_query_is_scale_aware() -> None:
    q9 = osm.build_query(TEST_BBOX, ["roads"], 9)
    q14 = osm.build_query(TEST_BBOX, ["roads"], 14)
    assert "motorway" in q9 and "residential" not in q9
    assert "residential" in q14
    assert q9.startswith("[out:xml]") and q9.endswith("(._;>;);out body;")  # nodes before ways, see build_query
    # polygons ask for relations too, lines do not
    assert "relation" in osm.build_query(TEST_BBOX, ["water"], 11)
    assert "relation" not in q9
    # bbox order is Overpass's (south,west,north,east)
    b = TEST_BBOX
    assert f"({b.south},{b.west},{b.north},{b.east})" in q9


def test_where_clause_and_unknown_layer() -> None:
    assert osm.where_clause("water", 11).startswith(""""natural" IN ('water'""")
    assert osm.where_clause("buildings", 13) == '"building" IS NOT NULL'
    with pytest.raises(AtlasError, match="empty below zoom 13"):
        osm.where_clause("buildings", 11)
    with pytest.raises(AtlasError, match="unknown OSM layer"):
        osm.build_query(TEST_BBOX, ["volcanoes"], 11)


def test_overpass_filter_shapes() -> None:
    assert osm._overpass_filter("building", None) == '["building"]'
    assert osm._overpass_filter("natural", ["water"]) == '["natural"="water"]'
    assert osm._overpass_filter("highway", ["a", "b"]) == '["highway"~"^(a|b)$"]'


@requires_gdal
def test_fetch_osm_splits_layers_and_writes_manifest(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def fake_fetch(query: str, url: str) -> bytes:
        calls.append((query, url))
        return _OSM_XML.encode("utf-8")

    out = tmp_path / "osm"
    manifest = osm.fetch_osm(
        TEST_BBOX, out, ["water", "roads", "forest", "buildings"], 11, url="http://overpass.test", fetcher=fake_fetch
    )
    assert calls and calls[0][1] == "http://overpass.test"
    assert (out / osm.EXTRACT_NAME).is_file() and (out / osm.MANIFEST_NAME).is_file()
    assert manifest["osm_base"] == "2026-10-17T10:00:00Z"
    assert manifest["skipped"] == ["buildings"]  # empty at zoom 11, so not written
    assert set(manifest["layers"]) == {"water", "roads", "forest"}
    for name, ref in manifest["layers"].items():
        features = json.loads((out / ref["path"]).read_text())["features"]
        assert features, name
    roads = json.loads((out / "roads.geojson").read_text())["features"]
    assert [f["properties"]["highway"] for f in roads] == ["trunk"]  # residential filtered out at zoom 11
    forest = json.loads((out / "forest.geojson").read_text())["features"]
    assert forest[0]["geometry"]["type"] in ("Polygon", "MultiPolygon")  # relation assembled by the OSM driver
    assert all(c["tool"] == "ogr2ogr" for c in manifest["commands"])


def test_bbox_parse_roundtrip() -> None:
    assert BBox.parse(TEST_BBOX.as_text()) == TEST_BBOX


@pytest.mark.parametrize("tag, values", [('name" OR 1=1 --', None), ("highway", ['a"];node(1);(']), ("x", ["a|.*"])])
def test_filters_refuse_anything_but_plain_tokens(tag: str, values: list[str] | None) -> None:
    with pytest.raises(AtlasError, match="must be letters"):
        osm._overpass_filter(tag, values)
    with pytest.raises(AtlasError, match="must be letters"):
        osm._sql_filter(tag, values)
    assert osm._sql_filter("name:en", None) == '"name:en" IS NOT NULL'


@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://host/x", "gopher://h", "http:///nohost"])
def test_overpass_fetch_refuses_non_http_urls(url: str) -> None:
    with pytest.raises(AtlasError, match="must be http"):
        osm.overpass_fetch("[out:xml];", url)


def test_overpass_runtime_error_in_a_200_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import io

    body = (
        b'<?xml version="1.0" encoding="UTF-8"?><osm version="0.6"><note>x</note>'
        b'<remark> runtime error: Query timed out in "query" at line 1 after 181 seconds. </remark></osm>'
    )

    class Resp(io.BytesIO):
        def __enter__(self):  # noqa: ANN204
            return self

        def __exit__(self, *a):  # noqa: ANN002, ANN204
            return False

    monkeypatch.setattr(osm._NO_REDIRECT, "open", lambda req, timeout: Resp(body))
    with pytest.raises(AtlasError, match="timed out"):
        osm.overpass_fetch("[out:xml];")
    monkeypatch.setattr(osm._NO_REDIRECT, "open", lambda req, timeout: Resp(b"<html>secret page</html>"))
    with pytest.raises(AtlasError) as info:
        osm.overpass_fetch("[out:xml];")
    assert "secret" not in str(info.value)
    ok = b'<?xml version="1.0"?><osm version="0.6"><remark>fine</remark><node id="1" lat="0" lon="0"/></osm>'
    monkeypatch.setattr(osm._NO_REDIRECT, "open", lambda req, timeout: Resp(ok))
    assert osm.overpass_fetch("[out:xml];") == ok


def test_an_osm_base_cut_off_by_the_read_is_no_timestamp(tmp_path: Path) -> None:
    extract = tmp_path / "x.osm"
    extract.write_text("<osm>" + " " * 2020 + '<meta osm_base="2026-10-17T10:00:00Z"/></osm>', encoding="utf-8")
    assert osm.osm_timestamp(extract) is None  # the closing quote is past the 2048 bytes read
    extract.write_text('<osm><meta osm_base="2026-10-17T10:00:00Z"/></osm>', encoding="utf-8")
    assert osm.osm_timestamp(extract) == "2026-10-17T10:00:00Z"
    extract.write_text("<osm/>", encoding="utf-8")
    assert osm.osm_timestamp(extract) is None


def test_extract_layers_does_not_unlink_outside_out_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """extract_layers joins the layer name under out_dir and unlinks that path before ogr2ogr.

    _preset rejects an unknown name first. With that allowlist stubbed, a name that leaves out_dir
    must still be refused before anything outside is deleted.
    """
    from argus_cortex.fs import PathRefused

    from argus_atlas.models import GdalCommand

    outside = tmp_path / "secret.geojson"
    outside.write_text("keep")
    out = tmp_path / "osm"
    out.mkdir()
    monkeypatch.setattr(osm, "_preset", lambda name: osm.LAYER_PRESETS["water"])
    monkeypatch.setattr(
        osm.gdal_ops,
        "run",
        lambda argv: GdalCommand(tool=str(argv[0]), argv=[str(arg) for arg in argv]),
    )
    refused = False
    try:
        osm.extract_layers(out / "extract.osm", out, ["../secret"], 14)
    except PathRefused:
        refused = True
    assert outside.read_text() == "keep"
    assert refused


def test_extract_layers_keeps_a_known_layer_inside_out_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from argus_atlas.models import GdalCommand

    captured: list[Path] = []

    def fake_run(argv: list[str]) -> GdalCommand:
        captured.extend(Path(str(arg)) for arg in argv)
        return GdalCommand(tool=str(argv[0]), argv=[str(arg) for arg in argv])

    monkeypatch.setattr(osm.gdal_ops, "run", fake_run)
    out = tmp_path / "osm"
    out.mkdir()
    written, _commands = osm.extract_layers(out / "extract.osm", out, ["water"], 14)
    assert written["water"].name == "water.geojson"
    assert written["water"].is_relative_to(out.resolve())
    assert any(path.name == "water.geojson" and path.is_relative_to(out.resolve()) for path in captured)


def test_a_layer_is_empty_below_its_min_zoom() -> None:
    preset = osm.LayerPreset("polygon", "multipolygons", {0: {"natural": ["water"]}, 10: {"natural": None}}, min_zoom=8)
    assert preset.tags_for(5) == {} and preset.tags_for(7) == {}
    assert preset.tags_for(8) == {"natural": ["water"]} and preset.tags_for(12) == {"natural": None}


def test_failed_osm_refetch_keeps_previous_extract_and_layers_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure mid-split must not overwrite extract.osm or layer files under the previous osm.json."""
    from argus_atlas import blocks
    from argus_atlas.models import GdalCommand

    box_a = BBox(west=10.0, south=45.0, east=11.0, north=46.0)
    box_b = BBox(west=20.0, south=50.0, east=21.0, north=51.0)
    sub_a = BBox(west=10.2, south=45.2, east=10.8, north=45.8)

    monkeypatch.setattr(osm.gdal_ops, "require_gdal", lambda: None)

    def run_for(tag: str, fail_on: str | None = None):  # noqa: ANN202
        def fake_run(argv: list[str]) -> GdalCommand:
            dst = Path(argv[5])
            if fail_on and dst.name == f"{fail_on}.geojson":
                raise osm.gdal_ops.GdalError("ogr2ogr failed on layer")
            dst.write_text(json.dumps({"box": tag, "layer": dst.stem}))
            return GdalCommand(tool=argv[0], argv=list(argv))

        return fake_run

    out = tmp_path / "osm"
    monkeypatch.setattr(osm.gdal_ops, "run", run_for("A"))
    monkeypatch.setattr(osm, "overpass_fetch", lambda q, u: b'<?xml version="1.0"?><osm box="A"/>')
    manifest_a = blocks.block_osm(box_a, tmp_path, ["water", "roads"], 14, url="http://overpass.test")
    assert manifest_a["bbox"] == box_a.as_text()

    # Refetch for disjoint box_b rewrites water, then fails on roads.
    monkeypatch.setattr(osm.gdal_ops, "run", run_for("B", fail_on="roads"))
    monkeypatch.setattr(osm, "overpass_fetch", lambda q, u: b'<?xml version="1.0"?><osm box="B"/>')
    with pytest.raises(osm.gdal_ops.GdalError, match="ogr2ogr failed"):
        blocks.block_osm(box_b, tmp_path, ["water", "roads"], 14, url="http://overpass.test")

    # Files on disk still match manifest_a (box A), never box B's partial write.
    assert (out / osm.EXTRACT_NAME).read_bytes() == b'<?xml version="1.0"?><osm box="A"/>'
    assert json.loads((out / "water.geojson").read_text()) == {"box": "A", "layer": "water"}
    assert json.loads((out / "roads.geojson").read_text()) == {"box": "A", "layer": "roads"}

    # Even if a layer file on disk were corrupted/replaced with B's bytes under A's osm.json,
    # block_osm notices the sha256 mismatch and refetches rather than reusing B's data for sub_a.
    reused = blocks.block_osm(sub_a, tmp_path, ["water"], 14, url="http://overpass.test")
    assert reused["bbox"] == box_a.as_text()
    (out / "water.geojson").write_text(json.dumps({"box": "B", "layer": "water"}))
    monkeypatch.setattr(osm.gdal_ops, "run", run_for("A-refetched"))
    monkeypatch.setattr(osm, "overpass_fetch", lambda q, u: b'<?xml version="1.0"?><osm box="A2"/>')
    refetched = blocks.block_osm(sub_a, tmp_path, ["water"], 14, url="http://overpass.test")
    assert json.loads((out / "water.geojson").read_text()) == {"box": "A-refetched", "layer": "water"}
    assert refetched["layers"]["water"]["sha256"] != manifest_a["layers"]["water"]["sha256"]
