"""Per-pixel building statistics from Open Building Map footprints.

This is the OBM analogue of WorldPop's "Gridded maps of building patterns" built from
Microsoft footprints with the building-centroid (BCB) method. For every pixel of the
population model's modeling frame it writes the number of buildings and the sum,
mean, median and SD of their footprint area and perimeter, plus the additive moments
the model needs to recompute those statistics over any neighbourhood (see
OBM_STATS_MOMENTS in constants.py).

Each footprint goes whole to the one pixel that holds its centroid. That keeps the
statistics about buildings: a pixel-intersect method splits a building across every
pixel it touches and counts each piece as a building, so its "mean area" is a mean
of fragments.

Two rules decide which footprints count:

- OSM building relations keep the relation's outline (negative id) and its member
  ways (non-null relation_id) as separate rows. The members are dropped, so the
  building is counted once, by its outline.
- Footprints under OBM_STATS_MIN_AREA_M2 are dropped. OBM already drops Google and
  Microsoft footprints under 6 m2; this applies the same floor to OSM.

A block streams every OBM quadkey file it overlaps once, front to back, in batches.
On the shared filesystem that is about 40 times faster per footprint than reading
tile by tile through each file's R-tree, as the coverage step does, because R-tree
reads are random page reads. Only a quadkey the block barely overlaps is read
through its R-tree (see OBM_STATS_FULL_SCAN_MIN_SHARE). Footprints from neighbouring
blocks come along in a full read; a footprint counts only in the block whose pixel
holds its centroid, so none is counted twice.
"""

import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import click
import geopandas as gpd  # type: ignore[import-untyped]
import numpy as np
import numpy.typing as npt
import pandas as pd  # type: ignore[import-untyped]
import pyogrio  # type: ignore[import-untyped]
import pyproj
import rasterra as rt
import shapely  # type: ignore[import-untyped]
import tqdm  # type: ignore[import-untyped]
from affine import Affine  # type: ignore[import-untyped]
from rra_tools import jobmon
from rra_tools.shell_tools import mkdir, touch

from rra_population_covariates import cli_options as clio
from rra_population_covariates import constants as pcc
from rra_population_covariates.data import CovariateData, RawCovariateData
from rra_population_covariates.process.open_building_map import list_local_quadkeys

FloatArray = npt.NDArray[np.float64]
IntArray = npt.NDArray[np.integer[Any]]
BoolArray = npt.NDArray[np.bool_]
Bounds = tuple[float, float, float, float]

ACCOUNTING_KEYS = [
    "footprints",
    "relation_members",
    "below_min_area",
    "counted",
    *[f"counted_{source}" for source in pcc.OBM_SOURCES.values()],
]

# rra_population_model pulls in torch and friends, so, as in the coverage step, it is
# imported where it is used.


@dataclass(frozen=True)
class FootprintBatch:
    """One batch of footprints as read from a quadkey file, in degrees."""

    geometry: npt.NDArray[np.object_]
    source_id: IntArray
    is_member: BoolArray


@dataclass
class BlockFootprints:
    """The footprints counted in a block: pixel (flat index), source, area, perimeter."""

    pixel: npt.NDArray[np.int32]
    source: npt.NDArray[np.int8]
    area: FloatArray
    perimeter: FloatArray

    @classmethod
    def concat(cls, parts: list["BlockFootprints"]) -> "BlockFootprints":
        if not parts:
            return cls(
                pixel=np.zeros(0, dtype=np.int32),
                source=np.zeros(0, dtype=np.int8),
                area=np.zeros(0),
                perimeter=np.zeros(0),
            )
        return cls(
            **{
                field.name: np.concatenate(
                    [getattr(part, field.name) for part in parts]
                )
                for field in fields(cls)
            }
        )


@dataclass(frozen=True)
class QuadkeyRead:
    """A quadkey file to read for a block: whole if bbox is None, else via its R-tree."""

    quadkey: str
    bbox: Bounds | None


def block_bounds_degrees(
    block_transform: Affine, shape: tuple[int, int], to_degrees: pyproj.Transformer
) -> Bounds:
    """The block's extent in degrees, as (min lon, min lat, max lon, max lat)."""
    n_rows, n_cols = shape
    minx = block_transform.c
    maxy = block_transform.f
    maxx = minx + block_transform.a * n_cols
    miny = maxy + block_transform.e * n_rows
    lon0, lat0, lon1, lat1 = to_degrees.transform_bounds(
        minx, miny, maxx, maxy, densify_pts=21
    )
    return float(lon0), float(lat0), float(lon1), float(lat1)


def plan_quadkey_reads(
    local_quadkeys: dict[str, shapely.Polygon],
    block_degrees: Bounds,
    to_model_crs: pyproj.Transformer,
) -> list[QuadkeyRead]:
    """Which quadkey files the block reads, and whether whole or through the R-tree.

    The share of a quadkey's area that lies in the block, measured in the model CRS,
    stands in for the share of its footprints the block needs.
    """

    def model_area(bounds: Bounds) -> float:
        minx, miny, maxx, maxy = to_model_crs.transform_bounds(*bounds, densify_pts=21)
        return float((maxx - minx) * (maxy - miny))

    block = shapely.box(*block_degrees)
    reads = []
    for quadkey, extent in local_quadkeys.items():
        overlap = extent.intersection(block)
        if overlap.area == 0:
            continue
        share = model_area(overlap.bounds) / model_area(extent.bounds)
        full_scan = share >= pcc.OBM_STATS_FULL_SCAN_MIN_SHARE
        reads.append(QuadkeyRead(quadkey, None if full_scan else block_degrees))
    return reads


def iter_footprint_batches(
    path: Path, bbox: Bounds | None, batch_size: int = 250_000
) -> Iterator[FootprintBatch]:
    """Stream a quadkey file's footprints in batches.

    Without `bbox` the whole file is read front to back. With it (degrees), only the
    footprints whose bounding boxes intersect it are read, through the R-tree.
    """
    with pyogrio.open_arrow(
        path,
        layer="building",
        columns=["source_id", "relation_id"],
        bbox=bbox,
        batch_size=batch_size,
        use_pyarrow=True,
    ) as (meta, reader):
        crs = pyproj.CRS.from_user_input(meta["crs"]) if meta["crs"] else None
        if crs is None or crs.to_epsg() != 4326:  # noqa: PLR2004
            msg = f"Expected Open Building Map footprints in EPSG:4326, got {crs}."
            raise ValueError(msg)
        geometry_name = meta["geometry_name"] or "wkb_geometry"
        for batch in reader:
            yield FootprintBatch(
                geometry=shapely.from_wkb(
                    batch.column(geometry_name).to_numpy(zero_copy_only=False)
                ),
                source_id=batch.column("source_id")
                .fill_null(-1)
                .to_numpy(zero_copy_only=False),
                is_member=batch.column("relation_id")
                .is_valid()
                .to_numpy(zero_copy_only=False),
            )


def meters_per_degree(lat: FloatArray) -> tuple[FloatArray, FloatArray]:
    """Meters per degree of longitude and of latitude on the WGS84 ellipsoid."""
    flattening = pcc.OBM_STATS_WGS84_FLATTENING
    eccentricity_sq = flattening * (2 - flattening)
    phi = np.radians(lat)
    w = 1 - eccentricity_sq * np.sin(phi) ** 2
    prime_vertical = pcc.OBM_STATS_WGS84_SEMI_MAJOR_AXIS_M / np.sqrt(w)
    meridional = prime_vertical * (1 - eccentricity_sq) / w
    one_degree = np.radians(1.0)
    return one_degree * prime_vertical * np.cos(phi), one_degree * meridional


def footprint_centroids(
    geometry: npt.NDArray[np.object_],
) -> tuple[FloatArray, FloatArray]:
    """Centroid longitude and latitude of each footprint (nan for missing geometry)."""
    centroids = shapely.centroid(geometry)
    lon = np.asarray(shapely.get_x(centroids), dtype=np.float64)
    lat = np.asarray(shapely.get_y(centroids), dtype=np.float64)
    return lon, lat


def footprint_measures(
    geometry: npt.NDArray[np.object_], lon: FloatArray, lat: FloatArray
) -> tuple[FloatArray, FloatArray]:
    """Area (m2) and perimeter (m) of each footprint, about its centroid (lon, lat).

    Each footprint is placed on a local projection centred on its own centroid and
    scaled by the ellipsoid's radii of curvature there, which is accurate for
    building-sized shapes in both area and length. The perimeter includes the
    boundaries of any courtyards.
    """
    coords, index = shapely.get_coordinates(geometry, return_index=True)
    east, north = meters_per_degree(lat)
    local = np.column_stack(
        [
            (coords[:, 0] - lon[index]) * east[index],
            (coords[:, 1] - lat[index]) * north[index],
        ]
    )
    # set_coordinates replaces the array's elements, so work on a copy of the array
    # to leave the caller's geometries alone.
    projected = shapely.set_coordinates(np.array(geometry, copy=True), local)
    area = np.asarray(shapely.area(projected), dtype=np.float64)
    perimeter = np.asarray(shapely.length(projected), dtype=np.float64)
    return area, perimeter


def block_pixel_index(
    x: FloatArray,
    y: FloatArray,
    block_transform: Affine,
    shape: tuple[int, int],
) -> npt.NDArray[np.int64]:
    """Flat index of each point's pixel in the block, or -1 outside it.

    Pixels are half-open, [left, right) by (bottom, top], so a point on the edge
    between two pixels, or between two blocks, lands in exactly one of them.
    """
    if block_transform.b != 0 or block_transform.d != 0 or block_transform.e >= 0:
        msg = f"Expected a north-up block transform without rotation, got {block_transform}."
        raise ValueError(msg)
    n_rows, n_cols = shape
    finite = np.isfinite(x) & np.isfinite(y)
    col = np.floor((np.where(finite, x, 0.0) - block_transform.c) / block_transform.a)
    row = np.floor((block_transform.f - np.where(finite, y, 0.0)) / -block_transform.e)
    col = col.astype(np.int64)
    row = row.astype(np.int64)
    inside = finite & (col >= 0) & (col < n_cols) & (row >= 0) & (row < n_rows)
    return np.where(inside, row * n_cols + col, -1)


def batch_footprints(
    batch: FootprintBatch,
    to_model_crs: pyproj.Transformer,
    block_transform: Affine,
    shape: tuple[int, int],
) -> tuple[BlockFootprints, Counter[str]]:
    """The footprints of one batch that count in the block, and their accounting.

    The accounting covers the footprints whose centroids fall in the block: how many
    there were, how many each rule dropped, and how many were counted. A footprint
    whose centroid lies elsewhere is left to the block that holds it, so the
    accounting sums exactly over blocks. Only footprints in the block are measured.
    """
    lon, lat = footprint_centroids(batch.geometry)
    x, y = to_model_crs.transform(lon, lat)
    pixel = block_pixel_index(np.asarray(x), np.asarray(y), block_transform, shape)
    in_block = pixel >= 0

    area, perimeter = footprint_measures(
        batch.geometry[in_block], lon[in_block], lat[in_block]
    )
    is_member = batch.is_member[in_block]
    too_small = area < pcc.OBM_STATS_MIN_AREA_M2
    keep = ~is_member & ~too_small
    source = batch.source_id[in_block][keep]

    accounting: Counter[str] = Counter(
        footprints=int(in_block.sum()),
        relation_members=int(is_member.sum()),
        below_min_area=int((~is_member & too_small).sum()),
        counted=int(keep.sum()),
    )
    for source_id, name in pcc.OBM_SOURCES.items():
        accounting[f"counted_{name}"] = int((source == source_id).sum())

    kept = BlockFootprints(
        pixel=pixel[in_block][keep].astype(np.int32),
        source=source.astype(np.int8),
        area=area[keep],
        perimeter=perimeter[keep],
    )
    return kept, accounting


def grouped_median(pixel: IntArray, values: FloatArray, n_pixels: int) -> FloatArray:
    """The median of `values` in each pixel, 0 where a pixel has none."""
    median = np.zeros(n_pixels, dtype=np.float64)
    if pixel.size == 0:
        return median
    order = np.lexsort((values, pixel))
    sorted_pixel, sorted_values = pixel[order], values[order]
    starts = np.flatnonzero(np.r_[True, sorted_pixel[1:] != sorted_pixel[:-1]])
    counts = np.diff(np.r_[starts, sorted_pixel.size])
    lower = starts + (counts - 1) // 2
    upper = starts + counts // 2
    median[sorted_pixel[starts]] = (sorted_values[lower] + sorted_values[upper]) / 2
    return median


def pixel_sum(pixel: IntArray, weights: FloatArray | None, n_pixels: int) -> FloatArray:
    """Sum `weights` in each pixel, or count the entries when `weights` is None."""
    return np.asarray(
        np.bincount(pixel, weights=weights, minlength=n_pixels), dtype=np.float64
    )


def pixel_summaries(
    pixel: IntArray,
    values: FloatArray,
    n_pixels: int,
) -> dict[str, FloatArray]:
    """The moments and summaries of `values` in each pixel.

    Keys are OBM_STATS_MOMENTS and OBM_STATS_SUMMARIES. Summaries are 0 in empty
    pixels and the SD is 0 in single-building pixels, matching WorldPop. Values must
    be positive, since their logs are taken.
    """
    count = pixel_sum(pixel, None, n_pixels)
    total = pixel_sum(pixel, values, n_pixels)
    log_values = np.log(values)

    occupied = count > 0
    mean = np.divide(total, count, out=np.zeros(n_pixels), where=occupied)
    # Two passes, deviations from each pixel's own mean, rather than sumsq - sum**2/n,
    # which loses precision to cancellation when the spread is small against the mean.
    squared_deviation = pixel_sum(pixel, (values - mean[pixel]) ** 2, n_pixels)
    several = count > 1
    sd = np.sqrt(
        np.divide(squared_deviation, count - 1, out=np.zeros(n_pixels), where=several)
    )
    return {
        "sum": total,
        "sumsq": pixel_sum(pixel, values**2, n_pixels),
        "logsum": pixel_sum(pixel, log_values, n_pixels),
        "logsumsq": pixel_sum(pixel, log_values**2, n_pixels),
        "mean": mean,
        "median": grouped_median(pixel, values, n_pixels),
        "sd": sd,
    }


def pixel_layers(
    pixel: IntArray,
    source: IntArray,
    area: FloatArray,
    perimeter: FloatArray,
    n_pixels: int,
) -> dict[str, FloatArray]:
    """Every OBM_STATS_MEASURES layer, as flat arrays over `n_pixels` pixels."""
    layers = {"count": pixel_sum(pixel, None, n_pixels)}
    for source_id, name in pcc.OBM_SOURCES.items():
        layers[f"count_{name}"] = pixel_sum(pixel[source == source_id], None, n_pixels)
    for attribute, values in (("area", area), ("perimeter", perimeter)):
        for statistic, array in pixel_summaries(pixel, values, n_pixels).items():
            layers[f"{attribute}_{statistic}"] = array
    return layers


def block_layers(
    footprints: BlockFootprints, shape: tuple[int, int], band_rows: int = 512
) -> dict[str, npt.NDArray[np.float32]]:
    """Every OBM_STATS_MEASURES layer for the block, computed in bands of rows.

    Sorts `footprints` by pixel in place, so each band's footprints are one slice.
    Bands keep the float64 working arrays small; the block keeps float32, the type
    the rasters are written in.
    """
    order = np.argsort(footprints.pixel, kind="stable")
    for field in fields(footprints):
        setattr(footprints, field.name, getattr(footprints, field.name)[order])
    del order

    n_rows, n_cols = shape
    layers = {
        measure: np.zeros(shape, dtype=np.float32) for measure in pcc.OBM_STATS_MEASURES
    }
    for row_start in range(0, n_rows, band_rows):
        row_stop = min(row_start + band_rows, n_rows)
        first, last = np.searchsorted(
            footprints.pixel, [row_start * n_cols, row_stop * n_cols]
        )
        band = pixel_layers(
            footprints.pixel[first:last] - row_start * n_cols,
            footprints.source[first:last],
            footprints.area[first:last],
            footprints.perimeter[first:last],
            (row_stop - row_start) * n_cols,
        )
        for measure, values in band.items():
            layers[measure][row_start:row_stop] = values.reshape(
                row_stop - row_start, n_cols
            )
    return layers


def save_block_layers(  # noqa: PLR0913
    cov_data: CovariateData,
    layers: dict[str, npt.NDArray[np.float32]],
    land: npt.NDArray[np.bool_],
    template: rt.RasterArray,
    resolution: str,
    block_key: str,
) -> None:
    """Write every layer, nan off land, releasing each once it is written."""
    for measure in list(layers):
        array = layers.pop(measure)
        raster = rt.RasterArray(
            np.where(land, array, np.nan).astype(np.float32),
            transform=template.transform,
            crs=template.crs,
            no_data_value=np.nan,
        )
        cov_data.save_open_building_map_stats_raster(
            raster, resolution, block_key, measure
        )


def write_block_summary(
    cov_data: CovariateData,
    resolution: str,
    block_key: str,
    accounting: Counter[str],
) -> pd.DataFrame:
    """Record the block's footprint accounting next to its rasters."""
    summary = pd.DataFrame(
        [{"resolution": resolution, "block_key": block_key, **accounting}]
    )
    path = cov_data.open_building_map_stats_summary_path(resolution, block_key)
    mkdir(path.parent, exist_ok=True, parents=True)
    touch(path, clobber=True)
    summary.to_parquet(path, index=False)
    return summary


def open_building_map_stats_main(
    resolution: str,
    block_key: str,
    raw_covariate_dir: str,
    output_dir: str,
    *,
    progress_bar: bool = False,
) -> None:
    from rra_population_model.data import (
        BuildingDensityData,
        PopulationModelData,
    )

    rcov_data = RawCovariateData(raw_covariate_dir)
    cov_data = CovariateData(output_dir)
    pm_data = PopulationModelData()
    bd_data = BuildingDensityData()

    # The same block grid and land mask as the coverage step and every other feature.
    template = bd_data.load_tile(
        resolution=resolution,
        provider=pcc.OBM_TEMPLATE_PROVIDER,
        measure=pcc.OBM_TEMPLATE_MEASURE,
        time_point=pcc.OBM_TEMPLATE_TIME_POINT,
        block_key=block_key,
    )
    model_crs = pm_data.load_modeling_frame(resolution).crs
    to_model_crs = pyproj.Transformer.from_crs("EPSG:4326", model_crs, always_xy=True)
    to_degrees = pyproj.Transformer.from_crs(model_crs, "EPSG:4326", always_xy=True)
    n_rows, n_cols = template.shape
    shape = (n_rows, n_cols)
    block_degrees = block_bounds_degrees(template.transform, shape, to_degrees)
    reads = plan_quadkey_reads(
        list_local_quadkeys(rcov_data), block_degrees, to_model_crs
    )

    parts: list[BlockFootprints] = []
    accounting: Counter[str] = Counter(dict.fromkeys(ACCOUNTING_KEYS, 0))
    for read in reads:
        start, counted_before, n_read = time.perf_counter(), accounting["counted"], 0
        batches = iter_footprint_batches(
            rcov_data.open_building_map_path(read.quadkey), read.bbox
        )
        for batch in tqdm.tqdm(batches, desc=read.quadkey, disable=not progress_bar):
            kept, batch_accounting = batch_footprints(
                batch, to_model_crs, template.transform, shape
            )
            parts.append(kept)
            accounting.update(batch_accounting)
            n_read += batch.geometry.size
        how = "whole file" if read.bbox is None else "R-tree"
        click.echo(
            f"{read.quadkey} ({how}): {n_read:,} read, "
            f"{accounting['counted'] - counted_before:,} counted, "
            f"{time.perf_counter() - start:.0f} s"
        )

    footprints = BlockFootprints.concat(parts)
    del parts
    layers = block_layers(footprints, shape)
    del footprints

    # Buildings whose centroid pixel is outside the modeled land area are lost to the
    # mask. Report how many, so the totals reconcile.
    land = ~np.isnan(template.to_numpy())
    accounting["counted_off_land"] = int(layers["count"][~land].sum(dtype=np.float64))

    save_block_layers(cov_data, layers, land, template, resolution, block_key)
    summary = write_block_summary(cov_data, resolution, block_key, accounting)
    click.echo(summary.to_string(index=False))


@click.command()
@clio.with_obm_resolution()
@clio.with_obm_block_key()
@clio.with_input_directory("raw_covariate", pcc.RAW_COVARIATES_ROOT)
@clio.with_output_directory(pcc.COVARIATES_ROOT)
@clio.with_progress_bar()
def open_building_map_stats_task(
    obm_resolution: str,
    obm_block_key: str,
    raw_covariate_dir: str,
    output_dir: str,
    *,
    progress_bar: bool = False,
) -> None:
    """Compute Open Building Map building statistics for one block."""
    open_building_map_stats_main(
        obm_resolution,
        obm_block_key,
        raw_covariate_dir,
        output_dir,
        progress_bar=progress_bar,
    )


def list_obm_blocks(rcov_data: RawCovariateData, model_frame: Any) -> list[str]:
    """The modeling-frame blocks that overlap a downloaded Open Building Map tile."""
    local_quadkeys = list_local_quadkeys(rcov_data)
    obm_extent = gpd.GeoDataFrame(
        {"quadkey": list(local_quadkeys)},
        geometry=list(local_quadkeys.values()),
        crs="EPSG:4326",
    )
    overlapping = model_frame.sjoin(
        obm_extent.to_crs(model_frame.crs), how="inner", predicate="intersects"
    )
    return sorted(overlapping["block_key"].unique())


@click.command()
@clio.with_obm_resolution(allow_all=True)
@clio.with_input_directory("raw_covariate", pcc.RAW_COVARIATES_ROOT)
@clio.with_output_directory(pcc.COVARIATES_ROOT)
@clio.with_queue()
def open_building_map_stats(
    obm_resolution: list[str],
    raw_covariate_dir: str,
    output_dir: str,
    queue: str,
) -> None:
    """Compute per-pixel building statistics from Open Building Map, by block."""
    from rra_population_model.data import PopulationModelData

    rcov_data = RawCovariateData(raw_covariate_dir)
    cov_data = CovariateData(output_dir)
    pm_data = PopulationModelData()

    jobs: list[tuple[str, str]] = []
    for resolution in obm_resolution:
        block_keys = list_obm_blocks(rcov_data, pm_data.load_modeling_frame(resolution))
        click.echo(f"{resolution}m: {len(block_keys)} blocks overlap downloaded tiles.")
        jobs.extend((resolution, block_key) for block_key in block_keys)

    jobmon.run_parallel(
        runner="pctask process",
        task_name="open_building_map_stats",
        flat_node_args=(("obm-resolution", "obm-block-key"), jobs),
        task_args={
            "raw-covariate-dir": raw_covariate_dir,
            "output-dir": output_dir,
        },
        # The densest blocks (141.8M buildings at 100 m, 44.1M at 40 m) took 24 and
        # 16 minutes with peaks of 13.0 and 8.9 GB (2026-12-04).
        task_resources={
            "queue": queue,
            "memory": "20G",
            "runtime": "2h",
            "project": "proj_rapidresponse",
        },
        max_attempts=3,
        log_root=cov_data.log_dir("process_open_building_map_stats"),
    )
