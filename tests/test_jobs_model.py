"""Model-based test of the job store (#131): hypothesis runs random sequences of create, bake, tile, copy and
purge against a small model of what each should leave on disk, and checks the store against it after every step.

Example tests cover each operation alone; this checks that no order of them breaks the rules:
- the listing is exactly the readable jobs, newest first, whatever else sits in the jobs root
- a job's status is the one its ``job.json`` implies: ``tiled`` once tiles are recorded, else ``baked`` or
  ``unaligned`` by the gate's verdict, else ``controls``
- a copy has its own id, the source's controls and no bake or tiles record, file or timing
- a copy onto itself, onto another job or onto anything that is not an empty directory is refused, and a
  refused copy changes nothing and leaves nothing behind
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from argus_atlas.jobs import SIDECAR_LOCK, JobStore, copy_job, digest
from argus_atlas.models import (
    SIDECAR_NAME,
    AtlasError,
    BakeParams,
    BakeRecord,
    BBox,
    FileRef,
    Grid,
    JobSidecar,
    ModelRef,
    TilesRecord,
)

IDS = ("job-a", "job-b", "job-c", "job-d", "job-e")
# Names in the jobs root that are not jobs, by what they are.
STRAYS = {"stray-empty": "empty", "stray-full": "full", "stray-broken": "broken", "stray-file": "file"}
UNSAFE = (".hidden", "a b", "-x")
SHA = "0" * 64
CONTROLS = ("hillshade.png", "slope.png")
BAKE_FILES = ("fantasy.png", "fantasy.tif")
TILE_FILE = "fantasy.pmtiles"

job_ids = st.sampled_from(IDS)
stamps = st.integers(0, 3599).map(lambda s: f"2026-01-01T00:{s // 60:02d}:{s % 60:02d}Z")


def _sidecar(job_id: str, created_at: str) -> JobSidecar:
    return JobSidecar(
        job_id=job_id,
        created_at=created_at,
        dem=FileRef(path="/data/dem/dem.tif", sha256=SHA),
        bbox=BBox(west=10.0, south=45.0, east=10.2, north=45.1),
        grid=Grid(width=256, height=128, ulx=0.0, uly=0.0, pixel_width=10.0, pixel_height=-10.0),
        resolution=10.0,
        native_zoom=14,
        zoom_range=(12, 14),
        controls={name.split(".")[0]: FileRef(path=name, sha256=SHA) for name in CONTROLS},
        timings={"controls": 1.0},
    )


def _bake(aligned: bool) -> BakeRecord:
    return BakeRecord(
        params=BakeParams(checkpoint="sd_xl_base_1.0.safetensors", seed=1),
        backend="fake",
        engine_version="0",
        checkpoint=ModelRef(name="sd_xl_base_1.0.safetensors", sha256=SHA),
        image=FileRef(path="fantasy.png", sha256=SHA),
        geotiff=FileRef(path="fantasy.tif", sha256=SHA) if aligned else None,
        aligned=aligned,
        completed_at="2026-01-02T00:00:00Z",
    )


def _tiles() -> TilesRecord:
    return TilesRecord(
        archive=FileRef(path=TILE_FILE, sha256=SHA),
        min_zoom=12,
        max_zoom=14,
        native_zoom=14,
        n_tiles=3,
        tiler="gdal2tiles",
        packer="pmtiles",
        completed_at="2026-01-03T00:00:00Z",
    )


class Job:
    """What the model knows of one job."""

    def __init__(self, created_at: str) -> None:
        self.created_at = created_at
        self.aligned: bool | None = None  # None: never baked
        self.tiled = False
        self.files: set[str] = set(CONTROLS)
        self.timings: set[str] = {"controls"}

    @property
    def status(self) -> str:
        # The model's own copy of the rule, not JobSidecar.status.
        if self.tiled:
            return "tiled"
        if self.aligned is None:
            return "controls"
        return "baked" if self.aligned else "unaligned"


class JobStoreMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.root = Path(tempfile.mkdtemp(prefix="atlas-jobs-model-")) / "jobs"
        self.store = JobStore(self.root)
        self.jobs: dict[str, Job] = {}
        self.strays: dict[str, str] = {}

    def teardown(self) -> None:
        shutil.rmtree(self.root.parent, ignore_errors=True)

    # ── rules ────────────────────────────────────────────────────────────────

    @rule(job_id=job_ids, created_at=stamps)
    def create(self, job_id: str, created_at: str) -> None:
        if job_id in self.jobs:
            return
        self.store.save(_sidecar(job_id, created_at))
        for name in CONTROLS:
            (self.store.dir(job_id) / name).write_bytes(b"control")
        self.jobs[job_id] = Job(created_at)

    @precondition(lambda self: self.jobs)
    @rule(data=st.data(), aligned=st.booleans())
    def save_bake(self, data: st.DataObject, aligned: bool) -> None:
        job_id = data.draw(st.sampled_from(sorted(self.jobs)))
        job = self.jobs[job_id]
        sidecar = self.store.load(job_id)
        sidecar.bake = _bake(aligned)
        sidecar.timings["generate"] = 2.0
        files = BAKE_FILES if aligned else BAKE_FILES[:1]
        for name in files:
            (self.store.dir(job_id) / name).write_bytes(b"painted")
        self.store.save(sidecar)
        job.aligned = aligned
        job.files |= set(files)
        job.timings.add("generate")

    @precondition(lambda self: any(j.aligned for j in self.jobs.values()))
    @rule(data=st.data())
    def save_tiles(self, data: st.DataObject) -> None:
        job_id = data.draw(st.sampled_from(sorted(k for k, j in self.jobs.items() if j.aligned)))
        sidecar = self.store.load(job_id)
        sidecar.tiles = _tiles()
        sidecar.timings["tiles"] = 3.0
        (self.store.dir(job_id) / TILE_FILE).write_bytes(b"archive")
        self.store.save(sidecar)
        self.jobs[job_id].tiled = True
        self.jobs[job_id].files.add(TILE_FILE)
        self.jobs[job_id].timings.add("tiles")

    @precondition(lambda self: self.jobs)
    @rule(data=st.data(), dst=st.sampled_from(IDS + tuple(STRAYS) + UNSAFE))
    def copy(self, data: st.DataObject, dst: str) -> None:
        src = data.draw(st.sampled_from(sorted(self.jobs)))
        source = self.jobs[src]
        free = dst not in self.jobs and dst not in UNSAFE and self.strays.get(dst, "empty") == "empty"
        if not free:
            with pytest.raises(AtlasError):
                copy_job(self.root / src, self.root / dst)
            return
        fresh = copy_job(self.root / src, self.root / dst)
        assert fresh.job_id == dst and fresh.bake is None and fresh.tiles is None
        assert fresh.status == "controls"
        self.strays.pop(dst, None)
        twin = Job(source.created_at)
        twin.files = {name for name in source.files if not name.startswith("fantasy")}
        self.jobs[dst] = twin

    @rule(src=st.sampled_from(IDS + tuple(STRAYS)), dst=job_ids)
    def copy_from_what_is_not_a_job(self, src: str, dst: str) -> None:
        if src in self.jobs:
            return
        # No job.json to read, or one that does not parse: nothing is copied.
        with pytest.raises((FileNotFoundError, AtlasError)):
            copy_job(self.root / src, self.root / dst)

    @precondition(lambda self: self.jobs)
    @rule(data=st.data())
    def purge(self, data: st.DataObject) -> None:
        # What POST /purge/{id} runs once it holds the job's claim.
        job_id = data.draw(st.sampled_from(sorted(self.jobs)))
        shutil.rmtree(self.store.dir(job_id))
        del self.jobs[job_id]

    @rule(name=st.sampled_from(sorted(STRAYS)))
    def leave_a_stray(self, name: str) -> None:
        if name in self.strays or name in self.jobs:
            return
        kind = STRAYS[name]
        path = self.root / name
        self.root.mkdir(parents=True, exist_ok=True)
        if kind == "file":
            path.write_text("not a job")
        else:
            path.mkdir()
            if kind == "full":
                (path / "notes.txt").write_text("someone's files")
            elif kind == "broken":
                (path / SIDECAR_NAME).write_text("{not json")
        self.strays[name] = kind

    @rule(name=st.sampled_from(UNSAFE + ("..", "a/b", "")))
    def an_unsafe_id_is_never_a_path(self, name: str) -> None:
        for call in (self.store.dir, self.store.exists, self.store.load):
            with pytest.raises(AtlasError):
                call(name)

    # ── invariants ───────────────────────────────────────────────────────────

    @invariant()
    def the_listing_is_the_jobs_newest_first(self) -> None:
        rows = self.store.list()
        assert sorted(row.job_id for row in rows) == sorted(self.jobs)
        stamps_listed = [row.created_at for row in rows]
        assert stamps_listed == sorted(stamps_listed, reverse=True)
        for row in rows:
            job = self.jobs[row.job_id]
            assert (row.created_at, row.status, row.has_archive) == (job.created_at, job.status, job.tiled), row
            assert row == digest(self.store.load(row.job_id))

    @invariant()
    def every_job_is_what_its_files_say(self) -> None:
        for job_id, job in self.jobs.items():
            assert self.store.exists(job_id)
            sidecar = self.store.load(job_id)
            assert sidecar.job_id == job_id
            assert sidecar.status == job.status
            assert (sidecar.bake is not None, sidecar.tiles is not None) == (job.aligned is not None, job.tiled)
            assert set(sidecar.timings) == job.timings
            on_disk = {p.name for p in self.store.dir(job_id).iterdir()}
            assert on_disk - {SIDECAR_LOCK} == job.files | {SIDECAR_NAME}, job_id
            if job.aligned is None:
                assert not any(name.startswith("fantasy") for name in on_disk), job_id

    @invariant()
    def the_root_holds_only_the_jobs_and_the_strays(self) -> None:
        # No half-made copy (`.name.xxxx.part`) outlives the call that made it.
        on_disk = {p.name for p in self.root.iterdir()} if self.root.is_dir() else set()
        assert on_disk == set(self.jobs) | set(self.strays)
        for job_id in IDS:
            assert self.store.exists(job_id) == (job_id in self.jobs)
        for name, kind in self.strays.items():
            path = self.root / name
            if kind == "file":
                assert path.read_text() == "not a job"
            else:
                want = {"empty": set(), "full": {"notes.txt"}, "broken": {SIDECAR_NAME}}[kind]
                assert {p.name for p in path.iterdir()} == want, name


JobStoreMachine.TestCase.settings = settings(
    max_examples=min(settings.default.max_examples, 400), stateful_step_count=30, deadline=None
)
TestNoSequenceOfJobOperationsBreaksTheStore = JobStoreMachine.TestCase
