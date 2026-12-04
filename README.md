# RRA Population Covariates
---

**Documentation**: [https://ihmeuw.github.io/rra-population-covariates](https://ihmeuw.github.io/rra-population-covariates)

**Source Code**: [https://github.com/ihmeuw/rra-population-covariates](https://github.com/ihmeuw/rra-population-covariates)

---

Proccessing pipeline for population model covariates

## Pipeline stages

The pipeline has two stages, each a subpackage with its own CLI group:

- **`extract`** — [src/rra_population_covariates/extract/](src/rra_population_covariates/extract/) downloads raw source data into `…/01-raw-data/covariates/`. Run as `pcrun extract <source>`.
- **`process`** — [src/rra_population_covariates/process/](src/rra_population_covariates/process/) turns raw data into model-ready covariates under `…/02-processed-data/covariates/`. Run as `pcrun process <covariate>`.

Sources that are already staged on disk (Overture) have no extract step; sources we download ourselves (Open Building Map) do.

Covariates come in two output shapes:

- **Class-filtered GeoParquet** (Overture roads, water) — one vector file per class, consumed by whatever downstream step needs that layer.
- **Block rasters** (Open Building Map) — GeoTIFFs on the population model's modeling frame, directly stackable with the model's other features.

The Overture scripts share the same shape:

1. Read the relevant Overture partitions (`theme=<theme>` / `type=<theme_type>`).
2. Apply a predicate-pushdown filter on the `class` column using a class map defined in [constants.py](src/rra_population_covariates/constants.py).
3. Concatenate the filtered partitions.
4. Save a single GeoParquet to `…/covariates/overture/<covariate>/<class_key>.parquet` via `CovariateData.save_overture_covariate`.

Each script exposes two Click commands:

- `*_task` — the per-class worker (one class key in, one parquet out). Invoked as `pctask process <covariate> …`.
- `*` — the orchestrator that fans the task out across all class keys in parallel via `rra_tools.jobmon.run_parallel`. Invoked as `pcrun process <covariate> …`.

Both are registered through the entry points in [pyproject.toml](pyproject.toml) and wired up in [process/__init__.py](src/rra_population_covariates/process/__init__.py).

### Overture roads — [overture_roads.py](src/rra_population_covariates/process/overture_roads.py)

**Why.** Population-model covariates that depend on road presence, density, or accessibility need road segments split by functional class (motorway vs. residential vs. track behave very differently for accessibility modeling). Overture ships road segments tagged with a `class` attribute; this script materializes one GeoParquet per class so downstream covariate steps can pull the layer they need without re-filtering the full transportation dataset every time.

**How.** Reads Overture's `theme=transportation` / `type=segment` partitions, applies a predicate-pushdown filter on the `class` column using `DRIVABLE_CLASS_MAP` in [constants.py:10-21](src/rra_population_covariates/constants.py#L10-L21), drops the `class` column, concatenates partitions, and writes the result. Pure ETL — no geometry cleaning. Most classes map one-to-one to the Overture class; `residential` bundles `residential` + `living_street`.

**Run all road classes:**

```sh
# Fan out one job per road class via jobmon
pcrun process overture_roads --queue all.q
```

**Run a single class (debugging / re-runs):**

```sh
pctask process overture_roads --overture-class-key motorway
```

### Overture water — [overture_water.py](src/rra_population_covariates/process/overture_water.py)

**Why.** Different water-body types affect population differently (a coastal ocean shoreline, an inland lake, and a sewage ditch all matter for separate covariates). Overture's water layer also mixes points, lines, and polygons for the same real-world feature — e.g. a lake may appear as both a polygon and a centroid point — which inflates counts and breaks distance calculations downstream. This script produces one cleaned GeoParquet per water-body class so downstream covariates get a de-duplicated layer per water type.

**How.** Same ETL skeleton as roads — filter the `theme=base` / `type=water` partitions on `class` using `WATER_CLASS_MAP` in [constants.py:23-31](src/rra_population_covariates/constants.py#L23-L31), then concat and write. Each class bundles several Overture subclasses (e.g. `inland_water` = `lake,pond,oxbow,spring`; `manmade_freshwater` = `canal,basin,fishpond,reservoir`). On top of the ETL, two geometry-cleaning passes run:

- `remove_overlapping_points` — drops point features that fall inside any non-point geometry in the same class. De-duplicates places where a lake is represented as both a polygon and a centroid point.
- `filter_points_near_geometries` — for `river_water` only, drops isolated point features that are not within ~500m of any non-point geometry. Removes orphan river points with no associated river line/polygon.

**Run all water classes:**

```sh
# Fan out one job per water class via jobmon
pcrun process overture_water --queue all.q
```

**Run a single class (debugging / re-runs):**

```sh
pctask process overture_water --overture-class-key river_water
```

### Open Building Map — download — [extract/open_building_map.py](src/rra_population_covariates/extract/open_building_map.py)

**Why.** [Open Building Map](https://www.openbuildingmap.org/) (Oostwegel et al. 2025, [doi:10.5880/GFZ.LKUT.2025.002](https://doi.org/10.5880/GFZ.LKUT.2025.002)) is a global building inventory of ~2.7 billion footprints that combines OpenStreetMap with the Google and Microsoft ML footprint datasets, and — unlike those sources on their own — carries an **occupancy type** per building following the [GEM Building Taxonomy v2.0](https://github.com/gem/gem_taxonomy). That attribute is what lets us split building footprints into residential and non-residential covariates. It is published as 1,271 bz2-compressed GeoPackages, one per zoom-6 quadkey, totalling 284 GB compressed.

**How.** One jobmon task per tile, discovered by scraping the publisher's directory index. Each task streams the archive through `bz2.BZ2Decompressor` straight to a `.gpkg.tmp` and renames on success, so the compressed file is never written to disk (the largest single tile is 11 GB compressed) and an interrupted download cannot leave behind a truncated file that looks complete. Tiles are skipped if already present unless `--overwrite`. The runner also downloads the five reference tables published alongside the data, including the authoritative occupancy code list, into `…/open_building_map/<version>/reference/`.

Tile sizes span four orders of magnitude and cluster geographically, so the fan-out is one task per tile rather than per quadkey prefix, letting the scheduler balance the load. Concurrency is capped so the archive host sees a modest number of simultaneous connections.

**Output:** `…/01-raw-data/covariates/open_building_map/<version>/building.<quadkey>.gpkg`

**Run the full download:**

```sh
pcrun extract open_building_map --queue all.q
```

**Run a single tile (debugging / re-runs):**

```sh
pctask extract open_building_map --obm-quadkey 021230
```

### Open Building Map — rasterization — [process/open_building_map.py](src/rra_population_covariates/process/open_building_map.py)

**Why.** The population model consumes block rasters on its own modeling frame, so building polygons split by occupancy have to be rasterized onto that grid. The output is one raster per **parent building type** per block, valued as the **fraction of each pixel covered** by footprints of that type.

**How — grid and mask.** Each block is written onto the grid of a building-density tile loaded through `BuildingDensityData`, which supplies both the affine transform and the land mask. This guarantees the rasters are co-registered pixel-for-pixel with the model's existing features rather than merely close to them. `nan` means outside the modeled land area; `0` means land with no footprint of that type.

**How — harmonizing the two tilings.** Open Building Map tiles the world by Web Mercator quadkey; the modeling frame uses `ESRI:54034` blocks. Because 54034 is cylindrical (x depends only on longitude, y only on latitude), a block rectangle maps to an exact lon/lat rectangle, so the crosswalk is analytic and needs no lookup table. Each block resolves to the 1–4 quadkey GeoPackages it overlaps, which are then read with a bbox filter pushed into the GeoPackage's R-tree index. Blocks are processed one 512-pixel tile at a time: a block spans hundreds of kilometres and could otherwise hold tens of millions of footprints at once.

**How — fractional coverage.** A median footprint is 127 m², against 10,000 m² for a 100 m pixel and 1,600 m² for a 40 m pixel, so a binary rasterization is wrong either way. `all_touched=True` inflates every sub-pixel building to a whole pixel — roughly 79× too much area at 100 m — while pixel-centre rasterization silently discards buildings that contain no pixel centre, measured at **97.8% of buildings dropped at 100 m**, and discards them *size-selectively* so only large structures survive.

Instead each geometry group is rasterized onto a grid `OBM_SUPERSAMPLE_FACTOR` (10) times finer than the target and averaged back down, which yields the covered fraction directly. The factor is relative to the target resolution — 10 m subpixels at 100 m, 4 m at 40 m — so both products get 100 subcells per pixel and 0.01 precision. This is mass-preserving: total footprint area is identical at 4 m, 40 m and 100 m, and a full-tile check recovers 99.0% of the vector area, the shortfall being edge slivers lost to quantization.

**How — parent building types.** Occupancy codes are grouped into the parent types in [`OBM_PARENT_BUILDING_TYPES`](src/rra_population_covariates/constants.py#L140): `residential_mu`, `commercial`, `industrial`, `agriculture`, `government`, `education`, `assembly`, `unknown`. Codes follow their taxonomy prefix apart from `RES3`, which is GEM "Temporary lodging" (hotels, motels, guest lodges) and is grouped with commercial because it houses transient occupants rather than residents.

Mixed-use codes are not assigned wholly to one parent. A mixed-use building is part one use and part another, so its footprint is **split 75/25** between the two uses the taxonomy names, per [`OBM_MIXED_USE_SPLITS`](src/rra_population_covariates/constants.py#L187):

| code | GEM label | 75% | 25% |
|---|---|---|---|
| MIX1 | Mostly residential and commercial | `residential_mu` | `commercial` |
| MIX2 | Mostly commercial and residential | `commercial` | `residential_mu` |
| MIX3 | Mostly commercial and industrial | `commercial` | `industrial` |
| MIX4 | Mostly residential and industrial | `residential_mu` | `industrial` |
| MIX5 | Mostly industrial and commercial | `industrial` | `commercial` |
| MIX6 | Mostly industrial and residential | `industrial` | `residential_mu` |

Because the weights sum to 1, area is still conserved. Codes belonging wholly to one parent are rasterized together in a single pass so overlapping footprints of the same type are unioned rather than summed; only the mixed-use codes are rasterized individually and scaled.

**A note on values above 1.** Pixel values are fractions and normally fall in `[0, 1]`. A value above 1 means the same ground was counted twice, which happens when an OpenStreetMap building and an ML-derived footprint describe the same structure. It is *not* a signal of building density — several buildings in one pixel is the ordinary case and stays within `[0, 1]`. Measured on the densest test block (29.1M land pixels): zero pixels above 1 in any single layer, and 22 of 1,554,305 covered pixels (0.0014%, max 1.610) when summing all layers. These are left unclipped so the artifact stays visible in QA, which means **consumers must not assume a hard upper bound of 1**.

**Output:** `…/02-processed-data/covariates/open_building_map/<version>/<resolution>m/<block_key>/<parent_building_type>.tif` — float32, `nodata=nan`, `ESRI:54034`, ZSTD-compressed, tiled 512×512, matching the population model's own raster parameters.

**Run both resolutions:**

```sh
# Fan out one job per (resolution, block) via jobmon
pcrun process open_building_map --queue all.q
```

**Run a single resolution or block (debugging / re-runs):**

```sh
pcrun process open_building_map --obm-resolution 100 --queue all.q
pctask process open_building_map --obm-resolution 100 --obm-block-key B-0007X-0002Y
```

Validation for the rasterized output lives in [notebooks/2026_08_03_validate_obm_rasters.ipynb](notebooks/2026_08_03_validate_obm_rasters.ipynb), which checks structural completeness, grid alignment against the model template, value domain, area conservation recomputed independently from the vectors, the direction of the mixed-use weights, tile-seam integrity, and agreement between the 100 m and 40 m products.

### Open Building Map — building statistics — [process/open_building_map_stats.py](src/rra_population_covariates/process/open_building_map_stats.py)

**Why.** WorldPop publishes ["Gridded maps of building patterns"](https://hub.worldpop.org/geodata/listing?id=133) (for example the [Algeria PIB layers](https://hub.worldpop.org/geodata/summary?id=68171)): per-pixel building count and footprint area and perimeter statistics, built from Microsoft's ML footprints on a 3 arc-second grid. This step recreates them from Open Building Map at 40 m (and 100 m), on the population model's own grid. OBM already contains the Microsoft footprints, merged with OSM and Google and deduplicated: OSM first, then Google, then Microsoft, each added only where it overlaps nothing already kept. The coverage step above measures *how much* ground is built; this one describes *the buildings*: how many there are, and how big.

**How — two methods.** Each building contributes to every pixel it overlaps. Each method writes its own set of layers:

- **`portion`** (WorldPop's PIB method). The pixel gets the piece of the building inside it, counted as a building of its own. The piece's area is its area inside the pixel. Its perimeter is the length of the building's walls inside the pixel; the cut lines along pixel edges are not walls. So the pieces add up to the building's true area and perimeter. A pixel deep inside a building larger than the pixel gets a piece with no wall (perimeter 0).
- **`overlap`**. The pixel gets the whole building, with its full area and perimeter.

Under both, a building split across *k* pixels counts *k* times. So `count` is the same under both methods: the number of buildings that overlap the pixel.

WorldPop's PIB perimeter includes the cut lines, so a 40 × 40 m building split 15 m / 25 m gets 110 m and 130 m there, against our 70 m and 90 m (true total 160 m). This was verified on 131 Yerevan buildings that span two WorldPop cells: their area, count, mean and density match the piece definitions here exactly, and their length matches the piece's full outline.

**How — measurement.** Area and perimeter are measured in metres on a local projection centred on each footprint's own centroid, scaled by the WGS84 ellipsoid's radii of curvature at that latitude.

- **Why not `ESRI:54034`.** It is equal-area, so it gets area right, but it distorts lengths: it stretches east-west and squashes north-south. That inflates perimeters by 4–7% at 40° N, depending on the building's orientation, and by 25–45% at 60° N. The local projection gets both area and perimeter right for building-sized shapes.
- **Accuracy.** On 7,600 Yerevan footprints it matches geodesic area and perimeter to within 2e-5 (median 1e-7). A single spherical Earth radius would instead bias both by up to about 0.5%, depending on latitude.
- **Same as WorldPop.** WorldPop also measures footprints geodesically. On 2,571 Yerevan pixels holding one Microsoft building in both datasets, a whole building's area and perimeter here match WorldPop's to within 1e-5.
- **Cutting at pixel edges.** Pixel edges in `ESRI:54034` are meridians and parallels, so buildings are cut along them in degrees, then each piece is measured in metres like a whole building.
- **Courtyards.** Perimeters include courtyard boundaries.

**How — reading.** Each block reads every OBM quadkey file it overlaps once, front to back, in batches of 250,000, and keeps the footprints that overlap the block. The coverage step instead reads tile by tile through each file's R-tree, which on the shared filesystem means random page reads. Measured there, a full read takes about 3.5 s per million footprints, against 145 s per million through the R-tree. A quadkey the block barely overlaps, under 2.5% of its area (`OBM_STATS_FULL_SCAN_MIN_SHARE`), is still read through its R-tree.

Measured times and peak memory:

| block | buildings | building-pixel pairs | time | peak memory |
|---|---|---|---|---|
| Yerevan, 40 m (`B-0076X-0006Y`) | 3.27M | 6.0M | 8 min | 7.3 GB |
| densest 40 m block (`B-0091X-0011Y`, Bangladesh) | 44.1M | 64.4M | 51 min | 9.8 GB |

Most of the time goes on cutting buildings along pixel edges. Jobs request 20 GB and 3 hours.

**Which footprints count.**

- **OSM relations.** OBM keeps a building relation's outline (negative `id`) and its member ways (non-null `relation_id`) as separate rows. Members are dropped, so the building is counted by its outline only. Rare: 82 of 9.3M OSM rows on the Kigali tile.
- **Minimum size.** OBM already drops Google and Microsoft footprints under 6 m² but keeps OSM ones of any size. `OBM_STATS_MIN_AREA_M2` applies the same 6 m² floor to OSM, judged on the whole building rather than the piece.
- **Block edges.** A building crossing a block edge is cut there like at any pixel edge. Each block fills only its own pixels, so nothing is counted in two blocks.

**Layers.** One GeoTIFF per method and measure per block. For both methods:

| measure | `portion` | `overlap` | additive? |
|---|---|---|---|
| `count` | buildings overlapping the pixel (one per piece) | the same | yes |
| `count_osm`, `count_google`, `count_microsoft` | `count` by OBM source; they sum to `count` | the same | yes |
| `area_sum` | total footprint area inside the pixel (m²) | total area of the whole buildings | yes |
| `area_mean`, `area_median`, `area_sd` | of the pieces' areas | of the whole buildings' areas | no |
| `area_sumsq`, `area_logsum`, `area_logsumsq` | Σa², Σ ln a, Σ (ln a)² of the pieces | the same of the whole buildings | yes |
| `perimeter_sum` | total wall length inside the pixel (m) | total perimeter of the whole buildings | yes |
| `perimeter_mean`, `perimeter_median`, `perimeter_sd` | of the pieces' walls | of the whole buildings' perimeters | no |
| `perimeter_sumsq` | Σp² of the pieces' walls | the same of the whole buildings | yes |
| `perimeter_logsum`, `perimeter_logsumsq` | not written: a piece can have no wall, and 0 has no log | Σ ln p, Σ (ln p)² | yes |

Notes on the layers:

- **Average footprint.** `area_mean` is `area_sum` / `count`. Under `portion`, `area_sum` / pixel area is the built-up fraction, so `area_mean` is the same as that density × pixel area / count.
- **Zeros and `nan`.** As in WorldPop, the summaries are `0` where a pixel has no building and the SD is `0` where it has one; `count` tells those apart. `nan` means outside the modeled land area, as in every other feature.
- **SD.** The SD is the sample SD (ddof = 1), matching WorldPop.
- **Size by source.** Sources differ in footprint size (OSM median 153 m² vs Microsoft 76 m² around Armenia), so the per-source counts show where the source mix moves the other layers.

**Neighbourhood averages.** The population model averages each feature over neighbourhoods of 100 m to 10 km. The per-pixel mean, median and SD must not be averaged that way: a pixel with one building would weigh as much as one with fifty, and empty pixels would drag the result to zero. Average the additive layers instead and take ratios afterwards. Over a neighbourhood with summed `count` n:

- mean = `sum` / n
- sample SD = √((`sumsq` − `sum`² / n) / (n − 1))
- geometric mean = exp(`logsum` / n), the stand-in for the median, which cannot be rebuilt from sums
- log SD = from `logsum` and `logsumsq`, the same way as the SD

Both methods count a building once in every pixel it overlaps, so a neighbourhood's summed `count` counts split buildings more than once. Under `overlap` the area and perimeter sums repeat the whole building each time too. Under `portion` they don't: `area_sum` and `perimeter_sum` add up to the true totals.

**Accounting.** Each block also writes `summary.parquet`, with one row per method:

- `footprints`: footprints overlapping the block.
- `relation_members` and `below_min_area`: how many each rule dropped.
- `buildings`: buildings that reached at least one of the block's pixels.
- `counted`: entries written (pieces, or building-pixel pairs), in total and by source.
- `counted_off_land`: entries that landed outside the land mask.

The two methods write the same entries, so their rows match.

**Output:** `…/02-processed-data/covariates/open_building_map_stats/<version>/<resolution>m/<block_key>/<method>/<measure>.tif`, plus `<block_key>/summary.parquet`. float32, `nodata=nan`, `ESRI:54034`, on the same grid and land mask as the coverage rasters.

**Run:**

```sh
# Fan out one job per (resolution, block) via jobmon; both resolutions by default
pcrun process open_building_map_stats --obm-resolution 40 --queue all.q
# One block (debugging / re-runs)
pctask process open_building_map_stats --obm-resolution 40 --obm-block-key B-0076X-0006Y --progress-bar
```

## Development

* Clone this repository
* Requirements:
  * [Poetry](https://python-poetry.org/)
  * Python 3.12+
* Create a virtual environment and install the dependencies

```sh
poetry install
```

* Activate the virtual environment

```sh
poetry shell
```

### Testing

```sh
pytest
```

### Documentation

The documentation is automatically generated from the content of the `docs` directory and from the docstrings
 of the public signatures of the source code. The documentation is updated and published as a [Github project page
 ](https://pages.github.com/) automatically as part each release.

### Pre-commit

Pre-commit hooks run all the auto-formatting (`ruff format`), linters (e.g. `ruff` and `mypy`), and other quality
 checks to make sure the changeset is in good shape before a commit/push happens.

You can install the hooks with (runs for each commit):

```sh
pre-commit install
```

Or if you want them to run only for each push:

```sh
pre-commit install -t pre-push
```

Or if you want e.g. want to run all checks manually for all files:

```sh
pre-commit run --all-files
```

---
