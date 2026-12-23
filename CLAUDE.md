# CLAUDE.md — argus-atlas

This file holds only what no check catches. Rules a check enforces are in [INVARIANTS.md](INVARIANTS.md): a failing
test there names its row. How a module works is in its docstring. Human-facing usage is in [README.md](README.md).

## What this is

The stage after `argus-proof`: take a scored cartography LoRA and **bake one georeferenced fantasy-map overlay from real terrain**. GDAL does the geodata work; the diffusion model only paints pixels whose geotransform was fixed *before* generation and is checked *after* it.

```
argus-quarry -> argus-curator -> argus-lens -> argus-forge -> trainer -> argus-proof -> argus-atlas
  acquire        curate           caption       configs                   evaluate       bake a map
```

v0 bakes **one** Web Mercator canvas (long side <= 1536 px, both sides multiples of 64) from a caller-supplied DEM + AOI, or one **chunk**: an XYZ tile plus a margin, continuing the chunks of the same recipe already baked around it. No worldwide pyramid (`mosaic` joins one style's chunks, nothing more), no DEM download on the server (the `dem` CLI command fetches Copernicus GLO-30), no game (claims, PostGIS, Leaflet, GeoServer are out of scope; the game demo is its own repo and wraps `argus-atlas chunk`). Studio stays a thin shell; no bake logic lives there.

## Argus suite
<!-- argus-suite: keep this block; argus-ci checks for it -->
This repo is part of the Argus suite. The suite map below lists every sibling and what it owns; check it before
building something a sibling may already do. **On every release, update this repo's row and capabilities in
argus-cortex's SUITE.md** (a PR to argus-cortex in the same release).

@../argus-core/SUITE.md

Not checked out? Read https://github.com/smk762/argus-cortex/blob/main/SUITE.md

## Must never happen

Moved to [INVARIANTS.md](INVARIANTS.md), one row per rule with the check that enforces it. A rule with no check yet
gets a check and a row there, not more prose here.

## Judgment calls

- **`job.json` (`JobSidecar`) is the API contract and the georeferencing authority.** The grid is fixed there before
  generation; the GeoTIFF is checked against it, never the other way round.
- **Opsec deny terms are never committed.** The machine names the docs gate refuses come only from `OPSEC_DENYLIST`
  (the repository secret in CI, the environment or the gitignored `.opsec-denylist` file locally). Never write them
  into the gate, a test, a fixture, a comment or a commit message; tests use fake terms. Fork PRs get no secrets, so
  there the name check is skipped (one notice) while the rest of the gate runs. The first run that checks a fork PR's
  names is then the push to `dev`, after Studio and Realms can already import it. So **before merging a fork PR, run
  `dev`'s gate over its docs with the denylist set**. Never run the fork's head: its `conftest.py` and tests are its
  own code, and could read the denylist or pass anything. In a fresh worktree of `origin/dev`, take only its text:
  `git fetch origin pull/<n>/head && git checkout FETCH_HEAD -- docs README.md CHANGELOG.md .env.example`, then
  `pytest tests/test_rules.py -k opsec` with `OPSEC_DENYLIST` set (a skipped test means it isn't).
- `docs/` is imported by Studio and Realms at `dev` HEAD: `docs/your-first-bake.md` uses `.env` placeholders
  (`<GPU_HOST>`, `$ATLAS_*_HOST`), never real hosts. The v0 product spec isn't committed; **What this is** and the
  README summarise it.
- A wheel or image must carry its commit (`provenance.py`): Realms compares it with its docs record.
- Don't hand-type a `docker run` as root against the checkout (it leaves root-owned `__pycache__`); compose runs as
  your uid.
- Studio stays a thin shell: no bake logic lives there. ControlNet name and weight stay hard-coded in `templates/`.
- **CI is standalone**, not the shared argus-ci workflow: it apt-installs `gdal-bin python3-gdal`, which argus-ci has
  no hook for. `copier update` from `argus-pkg-template` still pulls tooling changes.

## Commands

`make help` lists the targets. GDAL-backed tests skip when `gdalinfo` is absent; CI sets `ATLAS_TEST_REQUIRE_GDAL=1` so they fail instead. With no GDAL on the dev box, run the suite in the image against the checkout, as your uid:

```bash
docker compose --profile test run --rm test
```

`compose.yaml` also runs the CLI (`docker compose run --rm atlas <command>`, container paths under `/data`) and the API (`docker compose up -d serve`), with host paths, UID/GID and flags from `.env`. It never manages ComfyUI; argus-studio's compose stays the deployment.

## Branches

- **Branches and tags.** Branch from `origin/dev`; feature PRs go to `dev`, and `main` only takes `dev` → `main` release PRs. Don't merge `main` back into `dev`. Release candidates are tagged `vX.Y.ZrcN` on the PR head and finals `vX.Y.Z` on `main` (README → Develop).
