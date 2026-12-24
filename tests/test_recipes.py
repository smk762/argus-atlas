from __future__ import annotations

import json
from pathlib import Path

import pytest

from argus_atlas.backends import backend_from_env
from argus_atlas.backends.workflow import (
    EXAMPLE_TEMPLATE_SEAM,
    EXAMPLE_TEMPLATE_SEAM_NOLORA,
    REQUIRED_PLACEHOLDERS,
    example_template,
    placeholders_used,
)
from argus_atlas.models import AtlasError, Recipe, SeedScheme
from argus_atlas.presets import get_preset
from argus_atlas.recipes import (
    load_recipe,
    recipe_digest,
    recipe_params,
    recipe_record,
    recipe_seed,
    recipe_workflow,
)


def _write(path: Path, **fields: object) -> Path:
    path.write_text(json.dumps({"name": "antique", "checkpoint": "juggernaut.safetensors", **fields}), "utf-8")
    return path


def test_load_by_path_and_by_name(tmp_path: Path) -> None:
    path = _write(tmp_path / "antique.json", preset="antique")
    recipe, source = load_recipe(path, allow_path=True)
    assert recipe.name == "antique" and source == path
    by_name, source = load_recipe("antique", recipes_root=tmp_path)
    assert by_name == recipe and source == path
    with pytest.raises(AtlasError, match="no recipe named"):
        load_recipe("missing", recipes_root=tmp_path)
    with pytest.raises(AtlasError, match="no recipe named"):
        load_recipe("../antique", recipes_root=tmp_path)
    with pytest.raises(AtlasError, match="recipe file not found"):
        load_recipe("../antique", recipes_root=tmp_path, allow_path=True)
    for name in ("~nosuchuser-atlas", "~nosuchuser-atlas/antique.json"):  # never expanded as a name
        with pytest.raises(AtlasError, match="no recipe named"):
            load_recipe(name, recipes_root=tmp_path)
        with pytest.raises(AtlasError, match="recipe file not found"):
            load_recipe(name, recipes_root=tmp_path, allow_path=True)


def test_bad_recipes_fail_on_load(tmp_path: Path) -> None:
    with pytest.raises(AtlasError, match="unknown preset"):
        load_recipe(_write(tmp_path / "a.json", preset="nope"), allow_path=True)
    with pytest.raises(AtlasError, match="invalid recipe"):
        load_recipe(_write(tmp_path / "b.json", colour="red"), allow_path=True)  # extra fields are refused, not ignored
    with pytest.raises(AtlasError, match="invalid recipe"):
        load_recipe(_write(tmp_path / "c.json", name="has space"), allow_path=True)


def test_seed_per_tile_is_stable_and_distinct() -> None:
    recipe = Recipe(name="antique", checkpoint="c")
    assert recipe_seed(recipe, 10, 1, 2) == recipe_seed(recipe, 10, 1, 2)
    assert recipe_seed(recipe, 10, 1, 2) != recipe_seed(recipe, 10, 2, 1)
    other = Recipe(name="neon", checkpoint="c")
    assert recipe_seed(recipe, 10, 1, 2) != recipe_seed(other, 10, 1, 2)
    fixed = Recipe(name="antique", checkpoint="c", seed=SeedScheme(scheme="fixed", base=42))
    assert recipe_seed(fixed, 10, 1, 2) == recipe_seed(fixed, 3, 0, 0) == 42


def test_params_take_recipe_then_preset_then_defaults() -> None:
    preset = get_preset("tolkien")
    params = recipe_params(Recipe(name="ink", preset="tolkien", checkpoint="c", cfg=4.5), seed=9)
    assert params.prompt == preset.prompt and params.denoise == preset.denoise
    assert params.cfg == 4.5 and params.seed == 9
    assert params.recipe == "ink" and params.preset == "tolkien"


def test_workflow_defaults_follow_the_lora(tmp_path: Path) -> None:
    nolora = recipe_workflow(Recipe(name="a", checkpoint="c"))
    assert nolora.is_absolute() and nolora.is_file() and nolora.name == EXAMPLE_TEMPLATE_SEAM_NOLORA
    assert recipe_workflow(Recipe(name="a", checkpoint="c", lora="map.safetensors")).name == EXAMPLE_TEMPLATE_SEAM
    graph = tmp_path / "graphs" / "mine.json"
    graph.parent.mkdir()
    graph.write_text("{}", "utf-8")
    recipe_file = tmp_path / "a.json"
    assert recipe_workflow(Recipe(name="a", checkpoint="c", workflow="graphs/mine.json"), recipe_file) == graph
    with pytest.raises(AtlasError, match="not found"):
        recipe_workflow(Recipe(name="a", checkpoint="c", workflow="nope.json"), recipe_file)


def test_digest_covers_defaults() -> None:
    a = Recipe(name="antique", checkpoint="c")
    assert recipe_digest(a) == recipe_digest(Recipe.model_validate_json(a.model_dump_json()))
    assert recipe_digest(a) != recipe_digest(a.model_copy(update={"steps": 31}))
    assert recipe_record(a).recipe == a


def _upstream_placeholders(graph: dict[str, dict], link: object) -> set[str]:
    """Collect every ``$placeholder`` string feeding a ComfyUI node input link."""
    if not (isinstance(link, list) and link and isinstance(link[0], str) and link[0] in graph):
        return set()
    found: set[str] = set()
    seen: set[str] = set()
    stack = [link[0]]
    while stack:
        node_id = stack.pop()
        if node_id in seen:
            continue
        seen.add(node_id)
        for val in graph[node_id].get("inputs", {}).values():
            if isinstance(val, str) and val.startswith("$"):
                found.add(val)
            elif isinstance(val, list) and val and isinstance(val[0], str) and val[0] in graph:
                stack.append(val[0])
    return found


def _assert_seam_mask_wiring(graph: dict[str, dict]) -> None:
    sampler = next(n for n in graph.values() if n["class_type"] == "KSampler")
    mask_node = graph[sampler["inputs"]["latent_image"][0]]
    assert mask_node["class_type"] == "SetLatentNoiseMask"
    samples_placeholders = _upstream_placeholders(graph, mask_node["inputs"].get("samples"))
    mask_placeholders = _upstream_placeholders(graph, mask_node["inputs"].get("mask"))
    assert "$seam_init" in samples_placeholders and "$seam_mask" not in samples_placeholders, samples_placeholders
    assert "$seam_mask" in mask_placeholders and "$seam_init" not in mask_placeholders, mask_placeholders


@pytest.mark.parametrize("name", [EXAMPLE_TEMPLATE_SEAM, EXAMPLE_TEMPLATE_SEAM_NOLORA])
def test_seam_templates_mask_the_latent(name: str) -> None:
    graph = example_template(name)
    used = placeholders_used(graph)
    assert set(REQUIRED_PLACEHOLDERS) <= used and {"$seam_init", "$seam_mask"} <= used
    assert ("$lora" in used) == (name == EXAMPLE_TEMPLATE_SEAM)
    _assert_seam_mask_wiring(graph)
    sampler = next(n for n in graph.values() if n["class_type"] == "KSampler")
    knobs = (sampler["inputs"]["sampler_name"], sampler["inputs"]["scheduler"])
    assert knobs == ("$sampler", "$scheduler"), "the recipe's sampler and scheduler reach the graph"


def test_seam_mask_wiring_check_catches_swapped_inputs() -> None:
    graph = json.loads(json.dumps(example_template(EXAMPLE_TEMPLATE_SEAM)))
    mask_node = next(n for n in graph.values() if n["class_type"] == "SetLatentNoiseMask")
    mask_node["inputs"]["samples"], mask_node["inputs"]["mask"] = (
        mask_node["inputs"]["mask"],
        mask_node["inputs"]["samples"],
    )
    with pytest.raises(AssertionError):
        _assert_seam_mask_wiring(graph)


EXAMPLE_RECIPES = sorted(
    p
    for p in (Path(__file__).parents[1] / "examples" / "recipes").glob("*.json")
    if "checkpoint" in json.loads(p.read_text("utf-8"))  # the rest are the workflow graphs they name
)


@pytest.mark.parametrize("path", EXAMPLE_RECIPES, ids=lambda p: p.stem)
def test_example_recipes_load_and_their_workflow_is_a_seam_graph(path: Path) -> None:
    recipe, _ = load_recipe(path, allow_path=True)
    assert recipe.name == path.stem, "a bare --recipe name finds the file of the same name"
    graph = json.loads(recipe_workflow(recipe, path).read_text("utf-8"))
    used = placeholders_used(graph)
    assert set(REQUIRED_PLACEHOLDERS) <= used and {"$seam_init", "$seam_mask"} <= used
    assert ("$lora" in used) == (recipe.lora is not None)
    sampler = next(n for n in graph.values() if n["class_type"] == "KSampler")
    assert graph[sampler["inputs"]["latent_image"][0]]["class_type"] == "SetLatentNoiseMask"
    assert (sampler["inputs"]["sampler_name"], sampler["inputs"]["scheduler"]) == ("$sampler", "$scheduler")


def test_a_file_in_the_cwd_cannot_replace_the_packaged_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packaged = example_template(EXAMPLE_TEMPLATE_SEAM_NOLORA)  # read before the cwd holds a file of that name
    stub = {"1": {"class_type": "Stub", "inputs": {}}}
    (tmp_path / EXAMPLE_TEMPLATE_SEAM_NOLORA).write_text(json.dumps(stub), "utf-8")
    monkeypatch.chdir(tmp_path)
    backend = backend_from_env(workflow=recipe_workflow(Recipe(name="a", checkpoint="c")))
    template = backend.template  # type: ignore[attr-defined]
    assert template == packaged and template != stub
    assert all(node["class_type"] != "Stub" for node in template.values())


def test_a_name_is_never_a_path(tmp_path: Path) -> None:
    secret = _write(tmp_path / "secret.json", colour="token-abc123")
    for ref in (str(secret), "~/x.json", "../secret"):
        with pytest.raises(AtlasError, match="no recipe named"):
            load_recipe(ref, recipes_root=tmp_path / "recipes")
    with pytest.raises(AtlasError) as info:
        load_recipe(secret, allow_path=True)
    assert "token-abc123" not in str(info.value) and "colour" in str(info.value)
