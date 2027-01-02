# INVARIANTS.md — argus-atlas

What must never happen in argus-atlas, and the check that fails when it does: a failing test names its row.
[CLAUDE.md](CLAUDE.md) keeps only what no check catches. A rule about code shape (a banned import or API) can go in
argus-ci's suite-rules catalogue (smk762/argus-ci#16) instead of a test here.

| Never | Enforced by |
|---|---|
| The model's output defines the geotransform, or a `fantasy.tif` exists before `verify_alignment` passes | `test_georef::test_one_pixel_off_fails_gate_without_geotiff`, `test_bake::test_off_by_one_fails_gate_keeps_png_records_failure` |
| `argus_atlas.addressing` (imported by argus-realms' deterministic rules) loading a network client, GDAL or the bake stack | `test_addressing::test_addressing_imports_no_network_client_gdal_or_bake_stack` |
| Tiles above native zoom | `test_cli::test_tiles_above_native_zoom_are_refused` |
| A chunk tiles coarser than its own zoom (it would spill into its neighbours) | `test_chunks::test_tiles_never_start_coarser_than_the_chunk` |
| The blend touches `fantasy.tif` | `test_chunks::test_blend_closes_the_seam_and_keeps_the_painted_canvas` |
| A tampered control is painted | `test_bake::test_tampered_control_is_refused` |
| An output image without its request embedded | `test_bake::test_bake_embeds_payload_in_png_and_geotiff` |
| Neighbours or one mosaic mixing relief (`relief_key`) | `test_relief::test_chunks_of_other_relief_are_not_neighbours_or_one_mosaic` |
| A mosaic mixing two recipes, or overwriting a chunk tile another archive disagrees on | `test_mosaic::test_mosaic_refuses_a_second_recipe_a_changed_archive_and_a_file_out`, `::test_merge_refuses_a_tile_two_archives_disagree_on` |
| A tile's own bounds, or a lon/lat box drawn on tile edges, covering more than that tile | `test_tile_properties::test_a_tile_covers_exactly_itself`, `::test_the_lonlat_box_of_a_tile_is_a_block_of_that_one_tile`, `::test_tiles_covering_is_exactly_the_tiles_the_box_intersects` |
| A chunk canvas off its tile's pixel grid or not exactly one margin around it, or `parse_tile` taking anything but an in-grid `z/x/y` | `test_tile_properties::test_the_canvas_is_the_tile_plus_its_margin_on_one_pixel_grid`, `::test_parse_tile_reads_a_tile_or_raises_atlas_error` |
| Embedding metadata changes an image chunk or leaves two copies, or a reader raises on (or returns a non-dict from) a file it did not write | `test_metadata_properties::test_embedding_twice_replaces_the_metadata_and_keeps_the_image`, `::test_read_png_payload_gives_a_dict_or_none_or_says_it_is_not_a_png`, `::test_parse_exif_description_never_raises` |
| `resolve_under_root` returns a path outside its root, symlinks followed, or fails with anything but `AtlasError` | `test_input_properties::test_resolve_under_root_stays_under_the_root_or_raises_atlas_error` |
| An OSM tag or value that is not a plain token reaches an Overpass or OGR filter, or a filter matches more than its tag and values | `test_input_properties::test_only_plain_tokens_reach_a_filter`, `::test_the_overpass_filter_matches_exactly_the_tag_and_values`, `::test_the_sql_filter_selects_exactly_the_tag_and_values` |
| An upload's field name or filename changes the multipart body's structure | `test_input_properties::test_a_multipart_body_parses_back_to_its_fields_filename_and_bytes` |
| A job copy carries a bake or tiles, merges into an existing job or leaves a half-made directory; the job listing or a status disagrees with the files | `test_jobs_model::TestNoSequenceOfJobOperationsBreaksTheStore` |
| Bake, server OSM fetch or purge without its opt-in flag | `test_cli::test_bake_refuses_without_allow_flag`, `test_server::test_bake_stream_403_when_disabled_but_jobs_readable`, `::test_osm_403_when_disabled_and_inputs_lists_dem_dir`, `::test_purge_403_when_disabled` |
| `.env.example` showing a safety flag (bake, server OSM fetch, purge) switched on | `test_rules::test_the_example_env_file_switches_no_safety_flag_on` |
| A request, reads included, answered under a `Host` nobody listed (DNS rebinding), or the suite's own names, `atlas` and `argus-atlas`, refused | `test_server::test_a_rebound_host_reads_nothing` |
| A write from an untrusted cross-site Origin, or a same-host write by a DNS name that is not trusted | `test_server::test_cross_site_writes_and_rebound_hosts_are_refused` |
| A guide opens CORS to every origin (`*`), or turns on the write flags without saying they have no login | `test_rules::test_no_guide_opens_cors_to_every_origin`, `::test_the_browser_guides_say_the_write_flags_have_no_login` |
| A guide serves the whole checkout (`.env` included), or serves it to the network | `test_rules::test_every_http_server_in_a_guide_is_loopback_and_examples_only` |
| `examples/flow.html` shows a server's value, or an address from its link, as markup | `test_flow_page::test_names_from_the_server_are_shown_as_text`, `::test_a_server_address_from_the_link_cannot_add_markup` |
| `examples/flow.html?lock=1` sends free text (prompt, negative, denoise, steps, cfg) | `test_flow_page::test_a_locked_page_bakes_an_offered_preset_and_sends_no_free_text`, `::test_a_locked_page_with_no_preset_to_offer_refuses_to_bake` |
| `examples/viewer.html` draws one job's layers over another's | `test_viewer_page::test_a_late_answer_never_draws_over_the_job_picked_since` |
| A failed or interrupted bake leaves `job.json` naming a canvas or GeoTIFF that is gone | `test_bake::test_an_interrupted_stamp_leaves_no_record_of_the_old_bake`, `test_chunks::test_a_rerun_that_fails_to_stamp_keeps_the_crop_without_the_geotiff` |
| The ComfyUI transport follows a redirect to another origin | `test_comfyui::test_the_transport_follows_a_redirect_only_within_its_own_origin` |
| A DEM HEAD follows a redirect to `file:` or `ftp:` | `test_dem::test_tile_exists_refuses_a_redirect_off_http` |
| A seam re-run appends another copy of its commands | `test_chunks::test_a_seam_rerun_keeps_one_set_of_seam_commands` |
| A job left busy after its bake's client disconnects, even while the bake is still queued | `test_server::test_a_client_gone_while_its_bake_is_queued_does_not_leave_the_job_busy` |
| `chunks` reusing a cached DEM from another source, or one with filled gaps without `--allow-missing` | `test_blocks::test_a_cached_dem_is_reused_only_for_its_source_and_its_gaps_only_when_allowed` |
| Purge outside the jobs root, or of a job that is baking | `test_server::test_purge_stays_inside_the_jobs_dir`, `::test_purge_refuses_a_job_that_is_baking` |
| A route takes a filesystem path | `test_rules::test_no_route_accepts_a_field_nobody_has_reviewed_for_paths` (every body field and path param is listed), `::test_every_file_naming_field_is_held_to_its_root`, `test_server::test_controls_path_escape_is_400` |
| A server route for `dem` | `test_dem::test_server_has_no_dem_route` |
| A route builds labels, or place names reach the model | `test_rules::test_no_route_builds_labels`, `::test_place_names_never_reach_the_model` |
| GDAL from pip, or rasterio as a dependency | `test_rules::test_no_gdal_wheel_or_rasterio_is_a_dependency` (uv.lock and pyproject) |
| Machine names, host paths, LAN addresses or emails in `docs/`, README, CHANGELOG or `.env.example` (Studio and Realms import `docs/`) | `test_rules::test_published_docs_pass_the_opsec_gate` (IPs, paths, emails always; machine names from `OPSEC_DENYLIST`: the CI secret, the env or the gitignored `.opsec-denylist`, never committed; unset, the name check is skipped with a notice), `::test_the_denylist_matches_whole_words_case_insensitively_and_never_echoes_a_term` |
| A geocache source read without `opencaching.allow_reuse` | `test_rules::test_every_geocache_source_goes_through_the_licence_gate` |
| Weights copied into the image, or compose writing the checkout as root | `test_rules::test_weights_are_mounted_read_only_and_never_copied_into_the_image`, `::test_compose_never_runs_as_root_on_the_mounts`. A hand-typed `docker run` as root can't be checked: don't (it leaves root-owned `__pycache__`). |
| An image whose default user is root | `test_rules::test_the_image_never_runs_as_root` |
| A failed bake reported to the GPU broker as `ok`, or a yielded block re-queued on another node | `test_gpu::test_a_failed_bake_is_reported_to_the_broker_as_failed`, `::test_a_block_holds_one_lease_and_requeues_on_the_same_node_when_asked` |
| Published tiles without the Copernicus and OSM (ODbL) attribution | `test_attribution::test_tiles_and_mosaic_carry_copernicus_and_osm_attribution`, `::test_a_dem_of_unknown_origin_is_published_with_a_warning` |
| A release published from a tag whose commit is not on `main` (a pre-release: `dev` or `main`) | `test_release_workflow::test_a_tag_is_published_only_from_its_branch`, `::test_every_release_job_waits_for_the_tag_guard` |
| `docs/cli.md` out of step with the CLI | CI `docs` job (`make docs-check`) |
| A dependency change without `make lock` | CI `uv sync --locked` (`docs` and `test` jobs) |
| A release tag without its own CHANGELOG heading | `release.yml` `github-release` job |
| An rc or alpha tag moves `:latest` | `test_rules::test_only_a_final_release_moves_latest` |
| A push to `main` that didn't come through `dev`, or `main` holding anything `dev` lacks | branch protection on `main`; CI `main-not-ahead` job |
