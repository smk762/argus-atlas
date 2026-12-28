"""Pydantic wire types for argus-atlas — the job sidecar is the API contract.

``job.json`` (:class:`JobSidecar`) is the **georeferencing authority** for a
bake: the diffusion model paints pixels whose geotransform was fixed here before
generation and is checked against it afterwards (:mod:`argus_atlas.georef`).
The control PNGs handed to the model carry no georeferencing of their own.

Everything a later reader needs to trust the overlay is pinned in the sidecar:
the DEM's SHA256, the exact GDAL argv arrays that were run, the canvas grid, the
checkpoint/LoRA digests of the bake, and the zoom range of the tile archive.
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Sidecar schema version. Bump the minor for additive fields, the major for a
# breaking change to what a reader must understand. 0.2 added chunk, recipe and timings; 0.3 labels;
# 0.4 generator (the argus-atlas package version and git commit that wrote the job and the bake);
# 0.5 sources (what each input is and how it must be attributed) and the tiles' attribution.
ATLAS_VERSION = "0.5"

CRS = "EPSG:3857"
EPSG_CODE = 3857

# Canvas sizing. The long side defaults to 1024 and is hard-capped at 1536 in v0;
# both sides are rounded up to a multiple of 64 (SDXL latent alignment).
DEFAULT_LONG_SIDE = 1024
MAX_LONG_SIDE = 1536
SIDE_MULTIPLE = 64

# Generation defaults (overridable by CLI flags / request bodies).
DEFAULT_DENOISE = 0.55  # high enough to restyle, low enough that relief survives
DEFAULT_STEPS = 30
DEFAULT_CFG = 6.0
DEFAULT_LORA_WEIGHT = 0.8
# Height scaling before hillshade and slope: "auto" corrects for Web Mercator's horizontal stretch
# (1/cos(latitude)); a number is the factor itself, and 1 is the uncorrected behaviour before 0.3.0.
Z_FACTOR_AUTO = "auto"
ZFactor = Literal["auto"] | float


def check_z_factor(value: ZFactor) -> ZFactor:
    """A positive finite factor, or ``"auto"``."""
    if value == Z_FACTOR_AUTO:
        return value
    if isinstance(value, str) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"z_factor must be 'auto' or a positive number, got {value!r}")
    return float(value)


DEFAULT_SAMPLER = "dpmpp_2m"
DEFAULT_SCHEDULER = "karras"
# Labels and compass roses fight georeferencing and tile seams, so they are
# prompted away by default.
DEFAULT_PROMPT = (
    "antique fantasy map, ink coastlines, parchment, illustrated relief, no text, no labels, no compass rose"
)
DEFAULT_NEGATIVE = "text, watermark, letters, words, frame, border, photograph, satellite"

# Tile pyramid: native-ZOOM_SPAN .. native, clipped to [0, MAX_ZOOM]. Never a
# zoom finer than the canvas.
ZOOM_SPAN = 2
MAX_ZOOM = 14

# Corner coordinates of the stamped GeoTIFF must match the sidecar this closely
# (map units, metres in EPSG:3857).
ALIGN_TOLERANCE = 1e-3

# Web Mercator is undefined at the poles; this is the conventional latitude cap.
MAX_LATITUDE = 85.05112878

SIDECAR_NAME = "job.json"

# Controls the DEM always yields, plus the painted composite; any other control is a
# vector layer the operator supplied (``--layer name=path`` / ``--land``), named by them.
BASE_CONTROL_KINDS: tuple[str, ...] = ("hillshade", "slope")
COMPOSITE_KIND = "composite"
# A water mask derived from the DEM (everything at or below --sea-level), for coasts: OSM has no ocean polygons.
SEA_KIND = "sea"
# Seam controls of a chunk job: the init image with already-baked neighbours pasted into the margin,
# and the inpaint mask (255 = paint, 0 = keep the neighbour's pixels).
SEAM_INIT_KIND = "seam_init"
SEAM_MASK_KIND = "seam_mask"
# Names a layer may not take: they are produced by atlas itself.
RESERVED_CONTROL_KINDS: frozenset[str] = frozenset(
    {*BASE_CONTROL_KINDS, COMPOSITE_KIND, SEA_KIND, SEAM_INIT_KIND, SEAM_MASK_KIND, "fantasy"}
)
# Recipe names travel into job ids and seeds, so they share the job-id charset.
RECIPE_NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
LAYER_NAME_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"


class AtlasError(RuntimeError):
    """A user-facing failure: bad AOI, GDAL refused, alignment gate failed."""


class BBox(BaseModel):
    """A geographic AOI in EPSG:4326 degrees: ``west,south,east,north``."""

    west: float
    south: float
    east: float
    north: float

    @classmethod
    def parse(cls, text: str) -> BBox:
        """Parse ``"west,south,east,north"`` (the CLI / request-body spelling)."""
        parts = [p.strip() for p in text.split(",")]
        if len(parts) != 4:
            raise AtlasError(f"bbox must be west,south,east,north — got {text!r}")
        try:
            values = [float(p) for p in parts]
        except ValueError as exc:
            raise AtlasError(f"bbox must be four numbers — got {text!r}") from exc
        return cls.from_list(values)

    @classmethod
    def from_list(cls, values: list[float] | tuple[float, ...]) -> BBox:
        if len(values) != 4:
            raise AtlasError(f"bbox must have four values — got {len(values)}")
        try:
            return cls(west=values[0], south=values[1], east=values[2], north=values[3])
        except ValueError as exc:  # pydantic ValidationError is a ValueError
            raise AtlasError(f"invalid bbox: {exc}") from exc

    @model_validator(mode="after")
    def _check_order(self) -> BBox:
        if not (-180.0 <= self.west < self.east <= 180.0):
            raise ValueError(f"bbox longitudes must satisfy -180 <= west < east <= 180 (got {self.west}, {self.east})")
        if not (-MAX_LATITUDE <= self.south < self.north <= MAX_LATITUDE):
            raise ValueError(
                f"bbox latitudes must satisfy -{MAX_LATITUDE} <= south < north <= {MAX_LATITUDE} "
                f"(got {self.south}, {self.north})"
            )
        return self

    def as_list(self) -> list[float]:
        return [self.west, self.south, self.east, self.north]

    def as_text(self, digits: int = 6) -> str:
        return ",".join(f"{v:.{digits}f}" for v in self.as_list())


class Grid(BaseModel):
    """The north-up EPSG:3857 pixel grid of one canvas — the georeferencing authority.

    ``pixel_height`` is negative (north-up). ``ulx``/``uly`` are the outer edge
    of the top-left pixel, matching GDAL's geotransform convention.
    """

    crs: str = CRS
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    ulx: float
    uly: float
    pixel_width: float = Field(gt=0)
    pixel_height: float = Field(lt=0)

    @field_validator("crs")
    @classmethod
    def _crs_is_mercator(cls, value: str) -> str:
        if value.upper() != CRS:
            raise ValueError(f"grid CRS must be {CRS}, got {value!r}")
        return CRS

    @model_validator(mode="after")
    def _pixels_are_square(self) -> Grid:
        if not math.isclose(self.pixel_width, -self.pixel_height, rel_tol=1e-9):
            raise ValueError(f"grid pixels must be square, got {self.pixel_width} x {-self.pixel_height} m")
        return self

    @property
    def resolution(self) -> float:
        """Ground resolution in metres per pixel (pixels are square)."""
        return self.pixel_width

    @property
    def lrx(self) -> float:
        return self.ulx + self.width * self.pixel_width

    @property
    def lry(self) -> float:
        return self.uly + self.height * self.pixel_height

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """``(xmin, ymin, xmax, ymax)`` in EPSG:3857 metres."""
        return (self.ulx, self.lry, self.lrx, self.uly)

    @property
    def geotransform(self) -> tuple[float, float, float, float, float, float]:
        return (self.ulx, self.pixel_width, 0.0, self.uly, 0.0, self.pixel_height)

    @property
    def long_side(self) -> int:
        return max(self.width, self.height)

    def corners_match(self, ulx: float, uly: float, lrx: float, lry: float, tol: float = ALIGN_TOLERANCE) -> bool:
        return (
            math.isclose(ulx, self.ulx, abs_tol=tol)
            and math.isclose(uly, self.uly, abs_tol=tol)
            and math.isclose(lrx, self.lrx, abs_tol=tol)
            and math.isclose(lry, self.lry, abs_tol=tol)
        )


class FileRef(BaseModel):
    """A file pinned by content hash. ``path`` is relative to the job directory
    for job artifacts, absolute for external sources (the DEM, a land polygon)."""

    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class GdalCommand(BaseModel):
    """One GDAL invocation, recorded verbatim so a reader can replay the controls."""

    tool: str
    argv: list[str]


class ModelRef(BaseModel):
    """A checkpoint or LoRA, named as the engine loads it and pinned by SHA256."""

    name: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class BakeParams(BaseModel):
    """The generation knobs of one bake (what the operator chose)."""

    checkpoint: str
    lora: str | None = None
    lora_weight: float = DEFAULT_LORA_WEIGHT
    prompt: str = DEFAULT_PROMPT
    negative: str = DEFAULT_NEGATIVE
    seed: int = Field(ge=0)
    steps: int = Field(default=DEFAULT_STEPS, gt=0)
    cfg: float = Field(default=DEFAULT_CFG, gt=0)
    denoise: float = Field(default=DEFAULT_DENOISE, gt=0, le=1)
    sampler: str = DEFAULT_SAMPLER
    scheduler: str = DEFAULT_SCHEDULER
    # The style preset the prompt/negative/denoise came from, if any (see argus_atlas.presets).
    preset: str | None = None
    # The style recipe these params were resolved from, if any (see argus_atlas.recipes).
    recipe: str | None = None


class GeneratorRecord(BaseModel):
    """The argus-atlas build that wrote a record: package version (hatch-vcs, from git tags) and
    the full git commit, or ``None`` when the build could not see git."""

    package: str = "argus-atlas"
    version: str
    commit: str | None = None


class BakeRecord(BaseModel):
    """What the bake produced. ``aligned`` is the alignment-gate verdict; a
    failed gate keeps ``image`` (the PNG) and leaves ``geotiff`` unset. So does a
    chunk whose re-run failed to stamp: aligned, its crop still published, no canvas GeoTIFF."""

    params: BakeParams
    backend: str
    engine_version: str
    checkpoint: ModelRef
    lora: ModelRef | None = None
    workflow_sha256: str | None = None
    image: FileRef
    geotiff: FileRef | None = None
    aligned: bool
    error: str | None = None
    completed_at: str
    # The atlas build that baked (may differ from the one that built the controls). None: before 0.4.
    generator: GeneratorRecord | None = None


class SourceRecord(BaseModel):
    """One upstream dataset a job's pixels or labels came from, and how publishing them must credit it.

    ``key`` names a known source (``copernicus-glo30``, ``openstreetmap``, ``naturalearth``) or is
    ``unknown``: an operator's own file whose terms atlas cannot tell. An unknown source has no
    ``attribution``; whoever publishes the tiles must add it (``tiles`` and ``mosaic`` warn).
    """

    key: str
    name: str
    attribution: str | None = None
    license: str | None = None
    url: str | None = None
    used_for: list[str] = Field(default_factory=list)  # "dem", layer names, "labels"


class TilesRecord(BaseModel):
    """The PMTiles archive cut from the aligned GeoTIFF."""

    archive: FileRef
    min_zoom: int = Field(ge=0)
    max_zoom: int = Field(ge=0)
    native_zoom: int = Field(ge=0)
    n_tiles: int = Field(ge=0)
    tiler: str
    packer: str
    completed_at: str
    # The attribution written into the archive's metadata. None: tiles cut before 0.5.
    attribution: str | None = None

    @model_validator(mode="after")
    def _zooms_ordered(self) -> TilesRecord:
        if self.min_zoom > self.max_zoom:
            raise ValueError("min_zoom must be <= max_zoom")
        if self.max_zoom > self.native_zoom:
            raise ValueError("max_zoom must not exceed the canvas's native zoom")
        return self


class SeedScheme(BaseModel):
    """How a recipe picks the seed: ``tile`` hashes (recipe, base, z/x/y), ``fixed`` uses *base* for every chunk."""

    model_config = ConfigDict(extra="forbid")

    scheme: Literal["tile", "fixed"] = "tile"
    base: int = Field(default=0, ge=0)


class Recipe(BaseModel):
    """A style recipe: everything that makes one style look the same chunk after chunk.

    Unset prompt/negative/denoise/cfg/steps come from *preset*, else the package
    defaults (:func:`argus_atlas.presets.resolve_params`). *workflow* is a packaged
    template name or a path relative to the recipe file; unset, it is the packaged
    seam template with or without a LoRA slot, to match *lora*.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=RECIPE_NAME_PATTERN)
    preset: str | None = None
    checkpoint: str
    lora: str | None = None
    lora_weight: float = DEFAULT_LORA_WEIGHT
    workflow: str | None = None
    prompt: str | None = None
    negative: str | None = None
    denoise: float | None = Field(default=None, gt=0, le=1)
    cfg: float | None = Field(default=None, gt=0)
    steps: int | None = Field(default=None, gt=0)
    sampler: str = DEFAULT_SAMPLER
    scheduler: str = DEFAULT_SCHEDULER
    seed: SeedScheme = Field(default_factory=SeedScheme)
    # Relief: see ReliefRecord. Both are in the recipe digest, so chunks with other relief are not neighbours.
    z_factor: ZFactor = Z_FACTOR_AUTO
    vertical_exaggeration: float = Field(default=1.0, gt=0, allow_inf_nan=False)

    @field_validator("z_factor")
    @classmethod
    def _z_factor(cls, value: ZFactor) -> ZFactor:
        return check_z_factor(value)


class RecipeRecord(BaseModel):
    """The recipe a chunk was baked with, and the digest of its canonical JSON."""

    recipe: Recipe
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ChunkNeighbour(BaseModel):
    """An already-baked neighbour whose pixels were pasted into this chunk's margin."""

    tile: str
    job_id: str
    image: FileRef  # its fantasy_chunk.tif, absolute path + digest


class SeamBlend(BaseModel):
    """How a chunk's painted canvas was matched to its neighbours before the crop.

    ``offset`` is the per-band (RGB) tone shift applied to the whole canvas so its
    strip along the neighbours matches theirs; ``feather`` is how far into the tile
    the remaining difference at the seam was faded out. ``image`` is the matched
    canvas the crop was cut from (``fantasy.tif`` itself stays as painted).
    """

    offset: list[float]
    feather: int = Field(ge=0)
    image: FileRef


class ChunkRecord(BaseModel):
    """A job baked as one XYZ tile: the canvas is the tile plus *margin* px on every side.

    ``inner`` is the tile's own grid. The sidecar grid (the canvas) is what the model
    paints and the alignment gate checks; the crop to ``inner`` is gated again and is
    what gets tiled, so neighbouring chunks never overlap.
    """

    z: int = Field(ge=0)
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    size: int = Field(gt=0)
    margin: int = Field(ge=0)
    inner: Grid
    neighbours: list[ChunkNeighbour] = Field(default_factory=list)
    image: FileRef | None = None
    # Seam settings: px the seam mask fades over on the neighbours' side (0 = hard edge), px the
    # pixel correction fades over into the tile (0 = none), and whether the tone is matched.
    mask_feather: int = Field(default=32, ge=0)
    feather: int = Field(default=64, ge=0)
    tone: bool = True
    blend: SeamBlend | None = None

    @property
    def tile(self) -> str:
        return f"{self.z}/{self.x}/{self.y}"


class ReliefRecord(BaseModel):
    """How the DEM's heights were scaled for ``gdaldem hillshade`` and ``gdaldem slope``.

    Web Mercator stretches horizontal distances by 1/cos(latitude), so on the EPSG:3857
    canvas the same hill is wider and flatter the further it is from the equator. ``auto``
    multiplies heights by that factor at the canvas centre (*base*), which restores the
    true slope; a fixed *z_factor* is used as given (1 = no correction). The user's
    *vertical_exaggeration* applies on top: ``z_factor = base * vertical_exaggeration``,
    passed to hillshade as ``-z`` and to slope as ``-s 1/z``.
    """

    mode: Literal["auto", "fixed"]
    latitude: float
    base: float = Field(gt=0)
    vertical_exaggeration: float = Field(gt=0)
    z_factor: float = Field(gt=0)


def relief_key(relief: ReliefRecord | None) -> tuple[str, float]:
    """What must match for chunks to share seams or a mosaic: ``auto`` and its exaggeration
    (the base follows each chunk's latitude), or the fixed factor. None is a pre-0.3.0 job, fixed 1."""
    if relief is None:
        return ("fixed", 1.0)
    if relief.mode == "auto":
        return ("auto", round(relief.vertical_exaggeration, 6))
    return ("fixed", round(relief.z_factor, 6))


def relief_key_for(z_factor: ZFactor, vertical_exaggeration: float) -> tuple[str, float]:
    """:func:`relief_key` of the relief these settings will produce."""
    if z_factor == Z_FACTOR_AUTO:
        return ("auto", round(vertical_exaggeration, 6))
    return ("fixed", round(float(z_factor) * vertical_exaggeration, 6))


class LabelsRecord(BaseModel):
    """Place names for the drape: a GeoJSON overlay the viewer draws over the raster.

    Names never enter the model, the GeoTIFF or the PMTiles. ``file`` holds the points inside
    the canvas (a chunk's tile) whose rank survives at ``zoom``; ``cutoff`` says which did.
    """

    source: FileRef  # the places file, absolute path + digest
    scheme: Literal["naturalearth", "osm"] | None  # None: nothing inside the canvas to tell by
    zoom: int = Field(ge=0)
    cutoff: str
    count: int = Field(ge=0)
    file: FileRef  # labels.geojson, relative to the job dir
    completed_at: str


JobStatus = Literal["controls", "baked", "unaligned", "tiled"]


class JobSidecar(BaseModel):
    """``job.json`` — everything about one canvas, from DEM to archive."""

    atlas_version: str = ATLAS_VERSION
    # The atlas build that wrote the controls. None: a job from before 0.4.
    generator: GeneratorRecord | None = None
    job_id: str
    created_at: str
    dem: FileRef
    land_source: FileRef | None = None
    # layer name -> the vector file it was burnt from (absolute path + digest); ``land`` included.
    layer_sources: dict[str, FileRef] = Field(default_factory=dict)
    bbox: BBox
    grid: Grid
    resolution: float = Field(gt=0)
    native_zoom: int = Field(ge=0)
    zoom_range: tuple[int, int]
    controls: dict[str, FileRef]
    commands: list[GdalCommand] = Field(default_factory=list)
    bake: BakeRecord | None = None
    tiles: TilesRecord | None = None
    chunk: ChunkRecord | None = None
    recipe: RecipeRecord | None = None
    labels: LabelsRecord | None = None
    # How heights were scaled for hillshade/slope. None: a job from before 0.3.0, unscaled (z 1).
    relief: ReliefRecord | None = None
    # Wall-clock seconds per stage (controls, seams, verify, generate, georeference, crop, tiles).
    timings: dict[str, float] = Field(default_factory=dict)
    # The DEM and layer datasets, as recorded when the controls were built. None: a job from before 0.5,
    # whose sources are worked out from the recorded paths when it is tiled. Labels are added at tiling.
    sources: list[SourceRecord] | None = None

    @property
    def status(self) -> JobStatus:
        if self.tiles is not None:
            return "tiled"
        if self.bake is not None:
            return "baked" if self.bake.aligned else "unaligned"
        return "controls"

    @property
    def has_land(self) -> bool:
        return "land" in self.controls

    @property
    def layers(self) -> list[str]:
        """The operator-supplied vector layers burnt into controls (not hillshade/slope/composite)."""
        return sorted(k for k in self.controls if k not in RESERVED_CONTROL_KINDS)


class JobDigest(BaseModel):
    """One row of ``GET /jobs`` — enough for a job browser, no paths."""

    job_id: str
    created_at: str
    status: JobStatus
    bbox: BBox
    width: int
    height: int
    resolution: float
    native_zoom: int
    has_land: bool
    layers: list[str] = Field(default_factory=list)
    has_composite: bool = False
    has_archive: bool
    has_labels: bool = False
    chunk: str | None = None  # "z/x/y" for a chunk job
    recipe: str | None = None


ProgressType = Literal["controls", "generate", "georeference", "tiles", "done", "error"]


class ProgressEvent(BaseModel):
    """One NDJSON line of ``POST /bake/stream``, in order: ``controls``,
    ``generate``, ``georeference``, then ``done`` or ``error``. The ``chunk``
    command adds ``tiles`` frames after the bake's ``done``."""

    job_id: str
    type: ProgressType
    message: str
