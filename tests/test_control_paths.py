"""Layer names joined under a controls job stay inside that directory.

``tests/test_controls.py`` is skipped without GDAL. These tests stub the GDAL runner so the
join itself can be checked wherever the suite runs.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from argus_atlas.controls import build_controls
from argus_atlas.models import AtlasError, GdalCommand
from tests.conftest import TEST_BBOX


def test_build_controls_does_not_unlink_outside_the_job_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """build_controls unlinks ``<layer>_3857.geojson`` under the job dir before ogr2ogr.

    check_inputs rejects a bad layer name first. With that stubbed, a name that leaves the job
    dir must still be refused before the file outside is deleted.
    """
    from argus_cortex.fs import PathRefused

    outside = tmp_path / "pwn_3857.geojson"
    outside.write_text("keep")
    dem = tmp_path / "dem.tif"
    dem.write_bytes(b"not-a-tif")
    out = tmp_path / "job-1"

    def stop(*_a: object, **_k: object) -> None:
        raise AtlasError("past the join")

    monkeypatch.setattr("argus_atlas.controls.gdal_ops.require_gdal", lambda: None)
    monkeypatch.setattr(
        "argus_atlas.controls.gdal_ops.run",
        lambda argv: GdalCommand(tool=str(argv[0]), argv=[str(arg) for arg in argv]),
    )
    monkeypatch.setattr("argus_atlas.controls.verify_raster_grid", stop)
    monkeypatch.setattr(
        "argus_atlas.controls.check_inputs",
        lambda dem, land=None, layers=None: (dem, {"../pwn": dem}),
    )
    refused = False
    try:
        build_controls(dem, TEST_BBOX, out, long_side=256, resampling="bilinear", layers={"../pwn": dem})
    except PathRefused:
        refused = True
    except AtlasError as exc:
        assert "past the join" in str(exc)
    assert outside.read_text() == "keep"
    assert refused


def test_build_controls_clips_a_known_layer_inside_the_job_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dem = tmp_path / "dem.tif"
    dem.write_bytes(b"not-a-tif")
    layer = tmp_path / "roads.geojson"
    layer.write_text("{}")
    out = tmp_path / "job-1"
    recorded: list[str] = []

    def fake_run(argv: list[str]) -> GdalCommand:
        recorded.extend(str(arg) for arg in argv)
        return GdalCommand(tool=str(argv[0]), argv=[str(arg) for arg in argv])

    def stop(*_a: object, **_k: object) -> None:
        raise AtlasError("stop")

    monkeypatch.setattr("argus_atlas.controls.gdal_ops.require_gdal", lambda: None)
    monkeypatch.setattr("argus_atlas.controls.gdal_ops.run", fake_run)
    monkeypatch.setattr("argus_atlas.controls.verify_raster_grid", stop)
    with pytest.raises(AtlasError, match="stop"):
        build_controls(
            dem, TEST_BBOX, out, long_side=256, resampling="bilinear", composite=False, layers={"roads": layer}
        )
    clipped = [path for path in recorded if path.endswith("roads_3857.geojson")]
    assert clipped and Path(clipped[0]).is_relative_to(out.resolve())
