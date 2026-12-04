# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- `pcrun process open_building_map_stats`: per-pixel building statistics from Open Building Map footprints, a 40 m (and 100 m) recreation of WorldPop's "Gridded maps of building patterns". There are two methods. `portion` (WorldPop's PIB) gives each pixel the piece of every building inside it, with its area and the walls inside the pixel. `overlap` gives each pixel every building it overlaps, whole. For footprint area and perimeter, each method writes the building count (in total and by OBM source), the per-pixel sum, mean, median and sample SD, and the additive moments needed to average over neighbourhoods. Written to `covariates/open_building_map_stats/<version>/<resolution>m/<block_key>/<method>/`, with a `summary.parquet` of footprint accounting per block.

### Changed

- Lowered the test coverage threshold (`fail_under`) from 100% to 60%. The old gate only passed because no test imported the package; the OBM stats tests now measure all of `src/` (63% total).
