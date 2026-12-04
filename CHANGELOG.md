# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- `pcrun process open_building_map_stats`: per-pixel building statistics from Open Building Map footprints, a 40 m (and 100 m) recreation of WorldPop's "Gridded maps of building patterns". There are two methods. `portion` (WorldPop's PIB) gives each pixel the piece of every building inside it, with its area and the walls inside the pixel. `overlap` gives each pixel every building it overlaps, whole. For footprint area and perimeter, each method writes the building count (in total and by OBM source), the per-pixel sum, mean, median and sample SD, and the additive moments needed to average over neighbourhoods. Written to `covariates/open_building_map_stats/<version>/<resolution>m/<block_key>/<method>/`, with a `summary.parquet` of footprint accounting per block.

### Changed

- Test coverage now measures the package. The 100% gate (`fail_under`) only passed before because no test imported the package, so nothing under `src/` was measured. It stays at 100%. The older pipeline modules with no tests yet (`cli.py`, `extract/`, `process/open_building_map.py`, `process/overture_roads.py`, `process/overture_water.py`) are omitted from coverage until they get tests. New tests cover `data.py` and `cli_options.py`.
