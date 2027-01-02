"""The must-nevers in INVARIANTS.md that no behavioural test elsewhere covers (#55).

Each test names the rule it checks; INVARIANTS.md's table points here. They read the repo
(pyproject, uv.lock, compose, Dockerfile, docs, workflows) or the app's routes, so a change that breaks a rule fails
CI instead of relying on someone to remember the prose.
"""

from __future__ import annotations

import ast
import os
import re
import shlex
import tomllib
from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel

from argus_atlas import config
from argus_atlas.server import create_app
from tests.conftest import TEST_BBOX, TEST_LONG_SIDE, requires_gdal
from tests.fakebackend import FakeBackend

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "argus_atlas"


# --- GDAL is a system package, never pip; rasterio is not a dependency -----------------------------------------

# Wheels that bundle or bind their own GDAL: a second libgdal next to the system one, or the binding the image
# deliberately leaves to the system python3-gdal.
BANNED_PACKAGES = {"gdal", "pygdal", "gdal-utils", "rasterio", "fiona", "osgeo"}


def test_no_gdal_wheel_or_rasterio_is_a_dependency() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    locked = {pkg["name"].lower() for pkg in lock["package"]}
    assert not locked & BANNED_PACKAGES, sorted(locked & BANNED_PACKAGES)
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    declared = list(project["dependencies"]) + [d for ds in project["optional-dependencies"].values() for d in ds]
    names = {re.split(r"[\[<>=!~ ;]", d, maxsplit=1)[0].lower() for d in declared}
    assert not names & BANNED_PACKAGES, sorted(names & BANNED_PACKAGES)


# --- .env.example turns nothing on -------------------------------------------------------------------------------


def test_the_example_env_file_switches_no_safety_flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """Uncommented wholesale, .env.example leaves baking, the server's OSM fetch and purging off."""
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    shown = dict(re.findall(r"^#? ?(ARGUS_ATLAS_ALLOW_\w+)=(.*)$", text, flags=re.MULTILINE))
    allowed = {
        "ARGUS_ATLAS_ALLOW_BAKE": config.bake_allowed,
        "ARGUS_ATLAS_ALLOW_OSM": config.osm_allowed,
        "ARGUS_ATLAS_ALLOW_DELETE": config.delete_allowed,
    }
    assert set(shown) == set(allowed)  # a new flag needs a row here
    for name, value in shown.items():
        monkeypatch.setenv(name, value)
    assert [name for name, is_on in allowed.items() if is_on()] == []


# --- docs/ has no machine names, host paths, LAN addresses or emails -------------------------------------------

# Studio and Realms import docs/ verbatim, and README/CHANGELOG are published on PyPI and GitHub Releases. The same
# gate as their importers: private IPs, home and mount paths, emails, plus the private names (the suite's GPU hosts and
# the like) in OPSEC_DENYLIST. The names are never committed, not even in this gate: CI fills OPSEC_DENYLIST from the
# Actions secret of the same name, and a local run reads it from the environment or the untracked `.opsec-denylist`
# file (gitignored). Comma- or newline-separated, matched case-insensitively as whole words. With neither set, the
# name check is skipped (with one notice) and the other checks still run.
OPSEC_FILES = sorted({*ROOT.glob("docs/**/*.md"), ROOT / "README.md", ROOT / "CHANGELOG.md", ROOT / ".env.example"})
OPSEC_PATTERNS = {
    "private IPv4": re.compile(
        r"\b(?:10\.\d{1,3}|192\.168|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}\b"
    ),
    "home or mount path": re.compile(r"(?:/home/|/Users/|/root/|/mnt/|/media/|[A-Z]:\\Users\\)[\w.-]+"),
    "email": re.compile(r"\b[\w.%+-]+@(?!example\.(?:com|org)\b)[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b"),
}
ALLOWED_EMAILS = {"noreply@anthropic.com"}
OPSEC_DENYLIST_FILE = ROOT / ".opsec-denylist"


def _denylist(file: Path | None = None) -> list[str]:
    file = OPSEC_DENYLIST_FILE if file is None else file
    raw = os.environ.get("OPSEC_DENYLIST", "")
    if file.is_file():
        raw += "\n" + file.read_text(encoding="utf-8")
    return [term.strip() for term in re.split(r"[,\n]", raw) if term.strip()]


def _denylist_pattern(terms: list[str]) -> re.Pattern[str] | None:
    """Every term as a whole word, case-insensitively; None when there are none."""
    if not terms:
        return None
    alternatives = "|".join(re.escape(term) for term in sorted(set(terms), key=len, reverse=True))
    return re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)


def _opsec_findings(text: str, terms: list[str]) -> list[str]:
    found = [
        f"{label}: {m.group(0)!r}"
        for label, pattern in OPSEC_PATTERNS.items()
        for m in pattern.finditer(text)
        if not (label == "email" and m.group(0).lower() in ALLOWED_EMAILS)
    ]
    denied = _denylist_pattern(terms)
    hits = {m.group(0).lower() for m in denied.finditer(text)} if denied else set()
    found += ["OPSEC_DENYLIST term"] * len(hits)  # one per term found, never echoing it
    return found


def test_the_opsec_denylist_is_configured() -> None:
    """The one notice that the machine-name check is off: skipped, never failed, so a fork's PR (no secrets) passes."""
    if not _denylist():
        pytest.skip(
            "OPSEC_DENYLIST is not configured (env, Actions secret or .opsec-denylist): machine names unchecked"
        )


@pytest.mark.parametrize("path", OPSEC_FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_published_docs_pass_the_opsec_gate(path: Path) -> None:
    found = _opsec_findings(path.read_text(encoding="utf-8"), _denylist())
    assert not found, f"{path.relative_to(ROOT)}: {found}"


def test_the_opsec_gate_catches_what_it_is_for() -> None:
    hits = {
        label
        for label, pattern in OPSEC_PATTERNS.items()
        for sample in ("http://192.168.200.20:8188", "/home/someone/models", "ops@corp.io")
        if pattern.search(sample)
    }
    assert hits == set(OPSEC_PATTERNS)
    clean = "http://<GPU_HOST>:8188 dragonhound.dev 127.0.0.1 /data/models user@example.com"
    assert not any(pattern.search(clean) for pattern in OPSEC_PATTERNS.values())


# Obviously fake names: the real ones live only in the secret.
FAKE_TERMS = ["examplehost", "Other-Box"]


def test_the_denylist_matches_whole_words_case_insensitively_and_never_echoes_a_term() -> None:
    for text in ("ssh examplehost", "http://EXAMPLEHOST:8188/", "on examplehost.", "via other-box today"):
        assert _opsec_findings(text, FAKE_TERMS) == ["OPSEC_DENYLIST term"], text
    for text in ("examplehosts", "myexamplehost", "examplehost_2", "other-boxes", "another-box"):
        assert _opsec_findings(text, FAKE_TERMS) == [], text  # a term inside a longer word is not that name
    assert not any("examplehost" in f.lower() for f in _opsec_findings("examplehost", FAKE_TERMS))
    assert _opsec_findings("examplehost, EXAMPLEHOST", FAKE_TERMS) == ["OPSEC_DENYLIST term"]  # per term, not per hit


def test_the_denylist_comes_from_the_env_and_the_untracked_file(tmp_path: Path, monkeypatch) -> None:
    missing = tmp_path / "absent"
    monkeypatch.delenv("OPSEC_DENYLIST", raising=False)
    assert _denylist(missing) == []
    assert _opsec_findings("ssh examplehost from 127.0.0.1", _denylist(missing)) == []  # unconfigured: skipped
    assert _opsec_findings("ssh examplehost at 10.0.0.5", _denylist(missing)) == ["private IPv4: '10.0.0.5'"]

    monkeypatch.setenv("OPSEC_DENYLIST", " examplehost ,\nOther-Box\n")
    assert _denylist(missing) == ["examplehost", "Other-Box"]
    file = tmp_path / ".opsec-denylist"
    file.write_text("filehost\n", encoding="utf-8")
    assert _denylist(file) == ["examplehost", "Other-Box", "filehost"]


def test_the_denylist_file_is_never_committed() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert OPSEC_DENYLIST_FILE.name in ignored or f"/{OPSEC_DENYLIST_FILE.name}" in ignored


# --- No route takes a filesystem path ----------------------------------------------------------------------------

# Every field a client can send, by request model. A new one fails here until someone decides whether it names a file
# and, if it does, resolves it under a root (config.resolve_under_root) or by (job_id, kind) and adds an escape test.
REQUEST_FIELDS = {
    "BakeStreamRequest": {
        "job_id", "checkpoint", "lora", "lora_weight", "preset", "prompt", "negative", "seed", "steps", "cfg", "denoise",
    },
    "ControlsRequest": {
        "dem", "bbox", "land", "layers", "sea_level", "composite", "resampling", "long_side", "resolution", "job_id",
        "z_factor", "vertical_exaggeration",
    },
    "OsmRequest": {"name", "bbox", "zoom", "layers"},
    "TilesRequest": {"job_id", "min_zoom", "max_zoom"},
}  # fmt: skip
PATH_PARAMS = {"job_id", "kind"}  # job ids match the safe-id rule; kinds are looked up, never joined as paths


def _refs(schema: object) -> set[str]:
    """Every component a schema points at, at any depth (array items, unions, nested properties)."""
    if isinstance(schema, dict):
        found = {schema["$ref"].rsplit("/", 1)[-1]} if isinstance(schema.get("$ref"), str) else set()
        return found.union(*(_refs(v) for v in schema.values()))
    if isinstance(schema, list):
        return set().union(*(_refs(v) for v in schema))
    return set()


def _assert_request_models_are_reviewed(spec: dict, fields: dict[str, set[str]]) -> None:
    """Every request body is a reviewed model, and every model those bodies reach is too.

    Top-level bodies are a subset of ``fields``: a nested model is not itself a body, so it can be
    listed in ``fields`` without being one of the bodies. The walk then requires the reviewed set
    to be exactly the reached models that have properties, and each model's fields to match.
    """
    components = spec.get("components", {}).get("schemas", {})
    bodies: set[str] = set()
    for path, item in spec["paths"].items():
        for method, op in item.items():
            # Every content type (JSON, form, multipart), not only application/json: an upload or form
            # field names files as readily as a JSON one does.
            for media, content in op.get("requestBody", {}).get("content", {}).items():
                schema = content.get("schema", {})
                assert set(schema) == {"$ref"}, f"{method.upper()} {path} {media}: body is not one named model"
                bodies.add(schema["$ref"].rsplit("/", 1)[-1])
    assert bodies <= set(fields)
    reached, todo = set(), set(bodies)
    while todo:
        name = todo.pop()
        reached.add(name)
        todo |= _refs(components[name]) - reached
    assert {n for n in reached if "properties" in components[n]} == set(fields)
    for name, want in fields.items():
        assert set(components[name]["properties"]) == want, name


def test_no_route_accepts_a_field_nobody_has_reviewed_for_paths() -> None:
    spec = create_app().openapi()
    _assert_request_models_are_reviewed(spec, REQUEST_FIELDS)
    params = {p["name"] for item in spec["paths"].values() for op in item.values() for p in op.get("parameters", [])}
    assert params <= PATH_PARAMS, params - PATH_PARAMS


def test_a_reviewed_nested_model_can_be_registered() -> None:
    spec = {
        "paths": {
            "/x": {
                "post": {
                    "requestBody": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Outer"}}}}
                }
            }
        },
        "components": {
            "schemas": {
                "Outer": {"type": "object", "properties": {"inner": {"$ref": "#/components/schemas/Inner"}}},
                "Inner": {"type": "object", "properties": {"path": {"type": "string"}}},
            }
        },
    }
    _assert_request_models_are_reviewed(spec, {"Outer": {"inner"}, "Inner": {"path"}})


class _Inner(BaseModel):
    path: str


class _Outer(BaseModel):
    inner: _Inner


def test_the_review_guard_sees_form_array_and_nested_bodies() -> None:
    from fastapi import FastAPI, Form

    app = FastAPI()

    @app.post("/form")
    def form(name: str = Form(...)) -> None: ...

    @app.post("/many")
    def many(items: list[_Outer]) -> None: ...

    spec = app.openapi()
    form_body = spec["paths"]["/form"]["post"]["requestBody"]["content"]
    assert "application/json" not in form_body  # what the old guard read, and so missed
    many_body = spec["paths"]["/many"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert set(many_body) != {"$ref"}  # refused as "not one named model"
    assert _refs(many_body) == {"_Outer"} and _refs(spec["components"]["schemas"]["_Outer"]) == {"_Inner"}


def test_every_file_naming_field_is_held_to_its_root(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    jobs, dem = tmp_path / "jobs", tmp_path / "dem"
    jobs.mkdir()
    dem.mkdir()
    (dem / "dem.tif").write_bytes(b"x")
    client = TestClient(create_app(jobs_dir=jobs, dem_dir=dem))
    body = {"dem": "dem.tif", "bbox": [10.02, 45.01, 10.18, 45.09]}
    for escape in ("../outside.tif", "/etc/hosts"):
        for field in ({"dem": escape}, {"land": escape}, {"layers": {"water": escape}}):
            resp = client.post("/controls", json={**body, **field})
            assert resp.status_code == 400, (field, resp.json())
    # Model names never leave the models root either (the bake resolves them through it).
    from argus_atlas.backends.base import make_dir_resolver

    models = tmp_path / "models"
    (models / "checkpoints").mkdir(parents=True)  # a real root, so only containment can refuse a name
    (models / "checkpoints" / "real.safetensors").write_bytes(b"weights")
    resolve = make_dir_resolver(models)
    assert resolve("real.safetensors") == models / "checkpoints" / "real.safetensors"
    for name in ("../dem/dem.tif", "checkpoints/../../dem/dem.tif", "/etc/hosts", str(dem / "dem.tif")):
        with pytest.raises(FileNotFoundError):
            resolve(name)


# --- No route builds labels; place names never reach the model ---------------------------------------------------


def test_the_readme_names_every_route_as_the_app_does() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    table = set(re.findall(r"^\| `(GET|POST) (/[^`?\s]*)", readme, re.MULTILINE))
    app = create_app()
    routes = {(method.upper(), path) for path, operations in app.openapi()["paths"].items() for method in operations}
    routes.add(("GET", "/health"))  # from argus-cortex, left out of the schema
    assert table == routes, {"undocumented": sorted(routes - table), "not served": sorted(table - routes)}


def test_no_guide_opens_cors_to_every_origin() -> None:
    """A copied `*` lets any site the reader visits list and read the server's jobs (writes stay refused)."""
    guides = [
        ROOT / "README.md",
        *ROOT.glob("docs/**/*.md"),
        *ROOT.glob("examples/*.md"),
        *ROOT.glob("examples/*.html"),
    ]
    open_cors = re.compile(r"CORS_ORIGINS=['\"]?\*")
    assert not [path.name for path in guides if open_cors.search(path.read_text(encoding="utf-8"))]


def _shares_only_examples_on_loopback(command: str) -> bool:
    """Whether an ``http.server`` command, run from the repo root, binds loopback and serves ``examples/`` alone.

    Read as argparse reads it: ``--flag value`` or ``--flag=value``, a prefix or ``-b``/``-d`` for the long name.
    Each flag must be given exactly once, since the last one wins.
    """
    words = shlex.split(command)
    given: dict[str, list[str]] = {"--bind": [], "--directory": []}
    for i, word in enumerate(words):
        flag, eq, value = word.partition("=")
        for name in given:
            if len(flag) > 2 and name.startswith(flag):
                given[name].append(value if eq else "".join(words[i + 1 : i + 2]))
            elif word.startswith(name[1:3]):
                given[name].append(word[2:] or "".join(words[i + 1 : i + 2]))
    return given["--bind"] == ["127.0.0.1"] and [(ROOT / d).resolve() for d in given["--directory"]] == [
        (ROOT / "examples").resolve()
    ]


@pytest.mark.parametrize(
    ("flags", "safe"),
    [
        ("--bind 127.0.0.1 --directory examples", True),
        ("--directory=examples/ --bind=127.0.0.1", True),
        ("-b 127.0.0.1 -d examples", True),
        ("--bind 127.0.0.1 --bind 0.0.0.0 --directory examples", False),
        ("--bind 127.0.0.1 -b 0.0.0.0 --directory examples", False),
        ("--bind 127.0.0.1 --bin=0.0.0.0 --directory examples", False),
        ("--bind 127.0.0.10 --directory examples", False),
        ("--bind 127.0.0.1 --directory examples/..", False),
        ("--bind 127.0.0.1 --directory examples --dir .", False),
        ("--bind 127.0.0.1 --directory examples -d.", False),
        ("--bind 127.0.0.1", False),
        ("--directory examples", False),
    ],
)
def test_the_http_server_check_reads_flags_as_argparse_does(flags: str, safe: bool) -> None:
    assert _shares_only_examples_on_loopback(f"-m http.server 8106 {flags}") is safe


def test_every_http_server_in_a_guide_is_loopback_and_examples_only() -> None:
    """Run from the repo root without these, it hands the whole checkout, `.env` included, to the network."""
    guides = [
        ROOT / "README.md",
        *ROOT.glob("docs/**/*.md"),
        *ROOT.glob("examples/*.md"),
        *ROOT.glob("examples/*.html"),
    ]
    commands = [
        (path.name, match)
        for path in guides
        for match in re.findall(r"-m http\.server[^`#\n]*", path.read_text(encoding="utf-8"))
    ]
    assert commands
    assert not [c for c in commands if not _shares_only_examples_on_loopback(c[1])]


def test_the_browser_guides_say_the_write_flags_have_no_login() -> None:
    for name in ("docs/your-first-bake.md", "examples/README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "ARGUS_ATLAS_ALLOW_BAKE=1" in text and re.search(r"no (?:login|authentication)", text), name
        assert "127.0.0.1" in text and "http://<host>:8105" not in text, name


def test_no_guide_expands_a_local_variable_in_a_path_on_another_host() -> None:
    """The reader's shell fills it in, or drops it: `<GPU_HOST>:"$ATLAS_MODELS_HOST"/loras/` became `:/loras/`."""
    guides = [ROOT / "README.md", *ROOT.glob("docs/**/*.md"), *ROOT.glob("examples/*.md")]
    remote = re.compile(r"""<\w*HOST>:['"]?\$""")
    assert not [path.name for path in guides if remote.search(path.read_text(encoding="utf-8"))]


def test_no_route_builds_labels() -> None:
    labelled = [
        (method, route.path)
        for route in create_app().routes
        if "label" in getattr(route, "path", "")
        for method in getattr(route, "methods", set())
    ]
    assert labelled and all(method in {"GET", "HEAD"} for method, _ in labelled), labelled


@requires_gdal
def test_place_names_never_reach_the_model(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    import json

    from argus_atlas.bake import run_bake
    from argus_atlas.controls import build_controls
    from argus_atlas.labels import LABELS_NAME, label_job
    from argus_atlas.models import BakeParams

    place = "Zqxville Argusmere"  # distinctive, so a match is a leak and never a coincidence
    places = tmp_path / "places.geojson"
    point = {"type": "Point", "coordinates": [10.10, 45.05]}
    feature = {"type": "Feature", "properties": {"NAME": place, "SCALERANK": 2}, "geometry": point}
    places.write_text(json.dumps({"type": "FeatureCollection", "features": [feature]}), encoding="utf-8")
    job_dir = tmp_path / "aoi-1"
    build_controls(dem, TEST_BBOX, job_dir, long_side=TEST_LONG_SIDE)
    assert label_job(job_dir, places, zoom=6).count == 1

    backend = FakeBackend()
    sidecar = run_bake(
        job_dir, BakeParams(checkpoint="sd_xl_base_1.0.safetensors", seed=1), backend, models_root=models_dir
    )
    assert not {"labels", "places"} & set(sidecar.controls)
    [request] = backend.requests
    assert all(path.name != LABELS_NAME and path.suffix == ".png" for path in request.controls.values())
    # Nor any text of the request: prompt, negative prompt or anything else it carries.
    sent = json.dumps(vars(request), default=str)
    assert request.params.prompt and place not in sent and place.split()[0] not in sent
    assert place in (job_dir / LABELS_NAME).read_text(encoding="utf-8")  # the name was really there to leak


# --- A future geocache fetch calls allow_reuse ---------------------------------------------------------------------


def test_every_geocache_source_goes_through_the_licence_gate() -> None:
    """Any module that mentions a geocache source must call ``allow_reuse`` (opencaching.py is the gate itself)."""
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "opencaching.py":
            continue
        text = path.read_text(encoding="utf-8")
        if not re.search(r"geocach|opencach", text, re.IGNORECASE):
            continue
        calls = {
            node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", None)
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.Call)
        }
        assert "allow_reuse" in calls, f"{path.relative_to(ROOT)} touches a geocache source without allow_reuse"


# --- Weights are mounted, never copied; the checkout is never written as root ------------------------------------


def _compose() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))


def test_weights_are_mounted_read_only_and_never_copied_into_the_image() -> None:
    services = _compose()["services"]
    for name in ("atlas", "serve"):
        [models] = [v for v in services[name]["volumes"] if isinstance(v, dict) and v["target"] == "/data/models"]
        assert models["read_only"] is True, name
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    for line in dockerfile.splitlines():
        if re.match(r"\s*(COPY|ADD)\b", line, re.IGNORECASE):
            assert not re.search(r"models|\.safetensors|\.ckpt|\.pt\b|\.bin\b", line, re.IGNORECASE), line
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "data/*/*" in ignored  # ./data/models, the default models mount, stays out of `COPY . .`


_COMPOSE_USER_RE = re.compile(r"^\$\{UID:-([^}]+)\}:\$\{GID:-([^}]+)\}$")


def _compose_user_is_non_root(user: str) -> bool:
    match = _COMPOSE_USER_RE.fullmatch(user)
    if not match:
        return False
    uid_default, gid_default = match.group(1), match.group(2)
    return uid_default.isdigit() and int(uid_default) > 0 and gid_default.isdigit() and int(gid_default) > 0


def test_compose_never_runs_as_root_on_the_mounts() -> None:
    services = _compose()["services"]
    for name in ("atlas", "serve", "test"):
        user = str(services[name].get("user", ""))
        assert _compose_user_is_non_root(user), (name, user)
    assert services["test"]["environment"]["PYTHONDONTWRITEBYTECODE"] == "1"


def test_compose_user_guard_rejects_root_fallbacks() -> None:
    assert _compose_user_is_non_root("${UID:-1000}:${GID:-1000}")
    assert not _compose_user_is_non_root("${UID:-0}:${GID:-0}")
    assert not _compose_user_is_non_root("${UID:-0}:${GID:-1000}")
    assert not _compose_user_is_non_root("${UID:-root}:${GID:-root}")


def _final_stage_user(dockerfile: str) -> str | None:
    """The user the shipped image runs as: the last USER after the last FROM, since USER does not cross a FROM."""
    stages = re.split(r"^\s*FROM\s", dockerfile, flags=re.IGNORECASE | re.MULTILINE)
    users = re.findall(r"^\s*USER\s+(\S+)", stages[-1], re.IGNORECASE | re.MULTILINE)
    return users[-1] if users else None


def test_the_image_never_runs_as_root() -> None:
    user = _final_stage_user((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    assert user, "the Dockerfile's final stage sets no USER, so the image runs as root"
    assert user.split(":")[0] not in {"root", "0"}, user


def test_the_root_check_reads_only_the_final_stage() -> None:
    builder_only = "FROM python AS build\nUSER 1000\nRUN make\nFROM debian\nCOPY --from=build /app /app\n"
    assert _final_stage_user(builder_only) is None, "a builder stage's USER does not carry into the final image"
    back_to_root = "FROM debian\nUSER 1000:1000\nRUN make\nUSER root\n"
    assert _final_stage_user(back_to_root) == "root"
    assert _final_stage_user("FROM a AS b\nUSER root\nfrom debian\n  user 1000:1000\n") == "1000:1000"


def test_compose_turns_each_opt_in_flag_on_only_by_its_own_variable() -> None:
    env = _compose()["services"]["serve"]["environment"]
    for flag in ("ALLOW_BAKE", "ALLOW_OSM", "ALLOW_DELETE"):
        # Its own variable, or the name it had before: never DEVMODE or any other variable.
        assert env[f"ARGUS_ATLAS_{flag}"] == f"${{ARGUS_ATLAS_{flag}:-${{ATLAS_{flag}:-}}}}", (
            flag,
            env[f"ARGUS_ATLAS_{flag}"],
        )  # no fallback to DEVMODE or any other variable


# --- Release candidates never move :latest -----------------------------------------------------------------------


def test_only_a_final_release_moves_latest() -> None:
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    release = "\n".join(line.split(" #", 1)[0] for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert re.search(r"^\s*latest=auto\s*$", release, re.MULTILINE)
    assert not re.search(r"latest=true|value=latest|:latest\b", release)
    tags = re.findall(r"type=(\w+),(?:pattern|value)=", release)  # image tags, not the gha build cache
    assert tags and set(tags) == {"pep440"}  # pep440 + latest=auto: alphas and rcs get their version tag only


def _workflow(name: str) -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"))


def test_a_push_to_main_is_never_cancelled_by_the_next_one() -> None:
    # main-not-ahead looks at one push: cancelled (or dropped while queued), that push is never checked.
    concurrency = _workflow("ci.yml")["concurrency"]
    assert concurrency["group"] == "ci-${{ github.ref == 'refs/heads/main' && github.sha || github.ref }}"


def test_only_the_testpypi_rehearsal_skips_files_already_uploaded() -> None:
    # PyPI accepts the same bytes again and refuses different ones. Skipping that refusal would let github-release
    # replace its assets with files that are not the ones on PyPI.
    jobs = _workflow("release.yml")["jobs"]
    for job, skips in (("publish-testpypi", True), ("publish-pypi", False)):
        (upload,) = [s for s in jobs[job]["steps"] if s.get("uses", "").startswith("pypa/gh-action-pypi-publish@")]
        assert upload["with"].get("skip-existing", False) is skips, job


def test_a_testpypi_failure_does_not_withhold_the_github_release() -> None:
    # An `if` without a status function gets an implicit success(), which looks at every job before this one.
    job = _workflow("release.yml")["jobs"]["github-release"]
    assert job["needs"] == "publish-pypi"
    assert job.get("if") == "!cancelled() && needs.publish-pypi.result == 'success'"


def test_the_fork_pr_gap_in_the_name_check_is_written_down() -> None:
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    assert "before merging a fork PR, run" in text and "pytest tests/test_rules.py -k opsec" in text


def test_terraform_json_tfvars_are_ignored() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "deploy/gcp/**/*.tfvars.json" in ignored


def test_first_bake_does_not_pass_civitai_token_inline() -> None:
    text = (ROOT / "docs" / "your-first-bake.md").read_text(encoding="utf-8")
    assert "CIVITAI_TOKEN=..." not in text
    assert "read -rs" in text and "export CIVITAI_TOKEN" in text


def test_first_bake_documents_cross_site_localhost_risk() -> None:
    text = (ROOT / "docs" / "your-first-bake.md").read_text(encoding="utf-8")
    assert "cross-site" in text.lower()
    assert "Origin" in text and "POST /bake/stream" in text and "POST /osm" in text
    assert "only while" in text.lower()


def _md_section(text: str, heading: str) -> str:
    """Return the body of a level-2 markdown section without truncating at `###` subsections."""
    match = re.search(rf"^## {re.escape(heading)}[ \t]*$", text, flags=re.MULTILINE)
    assert match is not None, f"missing section: ## {heading}"
    rest = text[match.end() :]
    return re.split(r"^## ", rest, maxsplit=1, flags=re.MULTILINE)[0]


def test_md_section_keeps_h3_subsections() -> None:
    sample = "## Target\nintro\n### Sub\nkept-token\n## Next\nexcluded-token\n"
    section = _md_section(sample, "Target")
    assert "kept-token" in section
    assert "excluded-token" not in section


def test_first_bake_patches_lora_template() -> None:
    text = (ROOT / "docs" / "your-first-bake.md").read_text(encoding="utf-8")
    patch_section = _md_section(text, "Point a template at your ControlNet")
    assert "EXAMPLE_TEMPLATE" in patch_section
    assert "atlas-lora.json" in patch_section
    lora_section = _md_section(text, "A cartography LoRA")
    assert "--workflow /data/recipes/atlas-lora.json" in lora_section


# Only scratch/temp-dir helpers and the test-only PNG writer may bypass write_atomic.
_IN_PLACE_WRITE_ALLOWLIST: frozenset[str] = frozenset(
    {
        "src/argus_atlas/chunks.py",  # temp-dir footprints GeoJSON for gdal_rasterize
        "src/argus_atlas/mosaic.py",  # temp-dir unpacked XYZ tile before packing/replace
        "src/argus_atlas/png.py",  # test-only PNG writer helper
    }
)


def test_product_files_use_write_atomic_not_in_place_writes() -> None:
    offenders: list[str] = []
    for path in sorted((ROOT / "src" / "argus_atlas").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel in _IN_PLACE_WRITE_ALLOWLIST:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("write_text", "write_bytes")
            ):
                offenders.append(f"{rel}:{node.lineno}: .{node.func.attr}()")
    assert offenders == [], "use argus_cortex.fs.write_atomic for product files: " + ", ".join(offenders)


_TRUSTED_PUSH_IF = "github.event_name == 'push' && (github.ref == 'refs/heads/dev' || github.ref == 'refs/heads/main')"


def _assert_opsec_denylist_protected(workflow: dict) -> None:
    top_env = workflow.get("env") or {}
    assert "OPSEC_DENYLIST" not in top_env, "OPSEC_DENYLIST must not be in workflow-level env"
    assert "OPSEC_DENYLIST" not in yaml.safe_dump(top_env), "OPSEC_DENYLIST secret must not be in workflow-level env"

    jobs = workflow["jobs"]
    test_job = jobs["test"]
    assert "OPSEC_DENYLIST" not in (test_job.get("env") or {})
    for step in test_job.get("steps") or []:
        assert "OPSEC_DENYLIST" not in (step.get("env") or {})
    assert "OPSEC_DENYLIST" not in yaml.safe_dump(test_job)

    secret_jobs = [name for name, job in jobs.items() if "OPSEC_DENYLIST" in yaml.safe_dump(job)]
    assert secret_jobs, "OPSEC_DENYLIST check must still run on trusted pushes"
    for name in secret_jobs:
        assert jobs[name].get("if") == _TRUSTED_PUSH_IF, name


def test_opsec_denylist_is_never_exposed_to_pr_test_job() -> None:
    _assert_opsec_denylist_protected(_workflow("ci.yml"))


def test_opsec_denylist_guard_rejects_workflow_step_and_unscoped_push_exposure() -> None:
    base = _workflow("ci.yml")

    with_top_env = {**base, "env": {"OPSEC_DENYLIST": "${{ secrets.OPSEC_DENYLIST }}"}}
    with pytest.raises(AssertionError):
        _assert_opsec_denylist_protected(with_top_env)

    test_with_step_env = {
        **base["jobs"]["test"],
        "steps": [
            *(base["jobs"]["test"].get("steps") or []),
            {"run": "echo hi", "env": {"OPSEC_DENYLIST": "${{ secrets.OPSEC_DENYLIST }}"}},
        ],
    }
    with_step_env = {**base, "jobs": {**base["jobs"], "test": test_with_step_env}}
    with pytest.raises(AssertionError):
        _assert_opsec_denylist_protected(with_step_env)

    unscoped = {
        **base,
        "jobs": {
            **base["jobs"],
            "opsec-denylist": {**base["jobs"]["opsec-denylist"], "if": "github.event_name == 'push'"},
        },
    }
    with pytest.raises(AssertionError, match="opsec-denylist"):
        _assert_opsec_denylist_protected(unscoped)


def test_release_checks_image_health_before_pushing() -> None:
    steps = _workflow("release.yml")["jobs"]["publish-image"]["steps"]
    build_indices = [i for i, s in enumerate(steps) if s.get("uses", "").startswith("docker/build-push-action@")]
    assert len(build_indices) == 1, build_indices
    load_idx = build_indices[0]
    assert steps[load_idx].get("with", {}).get("load") is True
    assert steps[load_idx].get("with", {}).get("push") is False
    check_idx = next(i for i, s in enumerate(steps) if "/health" in s.get("name", ""))
    push_idx = next(i for i, s in enumerate(steps) if "docker push" in s.get("run", ""))
    assert load_idx < check_idx < push_idx, (load_idx, check_idx, push_idx)


# --- The suite can find the service: discovery labels, and a suite file that is optional --------------------------


def test_serve_carries_the_discovery_labels_and_the_suite_directory_is_mounted() -> None:
    from argus_cortex import service as cortex_service
    from argus_cortex.peers import PEER_NAME_PATTERN
    from argus_cortex.settings import SUITE_GID

    from argus_atlas.config import DEFAULT_PORT

    services = _compose()["services"]
    labels = services["serve"]["labels"]
    assert labels == {
        cortex_service.PEER_LABEL: "atlas",
        cortex_service.SERVICE_LABEL: "argus-atlas",
        cortex_service.HEALTH_LABEL: "/health",
        cortex_service.PORT_LABEL: str(DEFAULT_PORT),
    }
    assert re.fullmatch(PEER_NAME_PATTERN, labels[cortex_service.PEER_LABEL])
    assert "labels" not in services["atlas"] and "labels" not in services["test"]  # one-shots are not services
    # The directory, not the file, and gid 8120 so the mode-640 suite file is readable.
    for name in ("atlas", "serve"):
        volumes = [str(v) for v in services[name]["volumes"]]
        assert "/etc/argus:/etc/argus:ro" in volumes
        assert not any(str(v).endswith("/etc/argus/suite.env") or "/etc/argus/suite.env:" in str(v) for v in volumes)
        assert [str(g) for g in services[name]["group_add"]] == [str(SUITE_GID)]
    suite = yaml.safe_load((ROOT / "compose.suite.yaml").read_text(encoding="utf-8"))["services"]
    for name in ("atlas", "serve"):
        assert suite[name]["volumes"] == ["/etc/argus:/etc/argus:ro"]
        assert "group_add" not in suite[name]
