# Changelog
All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased

### Added

- `pcrun process open_building_map_stats`: per-pixel building statistics from Open Building Map footprints, the OBM analogue of WorldPop's "Gridded maps of building patterns" (Microsoft, BCB). Each footprint goes whole to the pixel holding its centroid. For footprint area and perimeter, each block gets the building count (in total and by OBM source), the additive moments needed to average over neighbourhoods (sum, sum of squares, and the same for logs), and the per-pixel mean, median and sample SD. Written to `covariates/open_building_map_stats/<version>/<resolution>m/<block_key>/`, with a `summary.parquet` of footprint accounting per block.
