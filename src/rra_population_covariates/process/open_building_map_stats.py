"""Per-pixel building statistics from Open Building Map footprints.

This is the OBM analogue of WorldPop's "Gridded maps of building patterns" built from
Microsoft footprints. For every pixel of the population model's modeling frame it
writes the number of buildings and the sum, mean, median and SD of their footprint
area and perimeter, plus the additive moments the model needs to recompute those
statistics over any neighbourhood (see OBM_STATS_MOMENTS in constants.py).

Two methods decide what a building adds to each pixel it overlaps
(OBM_STATS_METHODS), and each writes its own set of layers:

- portion: the piece of the building inside the pixel, as a building of its own
  (WorldPop's PIB). A piece's perimeter is the length of the building's walls inside
  the pixel, without the cut lines along pixel edges, so the pieces add up to the
  building's area and perimeter.
- overlap: the whole building, with its full area and perimeter.

Either way a building split across k pixels counts k times. Pixel edges in the model
CRS are meridians and parallels, so buildings are cut along them in degrees and every
piece is measured in meters like a whole building.

Two rules decide which footprints count:

- OSM building relations keep the relation's outline (negative id) and its member
  ways (non-null relation_id) as separate rows. The members are dropped, so the
  building is counted once, by its outline.
- Footprints under OBM_STATS_MIN_AREA_M2 are dropped, judged on the whole building.
  OBM already drops Google and Microsoft footprints under 6 m2; this applies the same
  floor to OSM.

A block streams every OBM quadkey file it overlaps once, front to back, in batches.
On the shared filesystem that is about 40 times faster per footprint than reading
tile by tile through each file's R-tree, as the coverage step does, because R-tree
reads are random page reads. Only a quadkey the block barely overlaps is read
through its R-tree (see OBM_STATS_FULL_SCAN_MIN_SHARE). Footprints from neighbouring
blocks come along in a full read; each block keeps only its own pixels, so nothing is
counted in two blocks.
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
RealArray = npt.NDArray[np.floating[Any]]
IntArray = npt.NDArray[np.integer[Any]]
BoolArray = npt.NDArray[np.bool_]
GeometryArray = npt.NDArray[np.object_]
Bounds = tuple[float, float, float, float]

# Accounting kept for every method. footprints: the footprints overlapping the block.
# buildings: those that contributed to at least one of its pixels. counted: the
# entries written, i.e. pieces (portion) or building-pixel pairs (overlap), in total
# and by source.
ACCOUNTING_KEYS = [
    "footprints",
    "relation_members",
    "below_min_area",
    "buildings",
    "counted",
    *[f"counted_{source}" for source in pcc.OBM_SOURCES.values()],
]

# rra_population_model pulls in torch and friends, so, as in the coverage step, it is
# imported where it is used.


@dataclass(frozen=True)
class FootprintBatch:
    """One batch of footprints as read from a quadkey file, in degrees."""

    geometry: GeometryArray
    source_id: IntArray
    is_member: BoolArray


@dataclass
class PixelEntries:
    """What a method adds to each pixel: one entry per building, or piece, in a pixel.

    pixel is the flat index in the block, area (m2) and perimeter (m) are float32 to
    halve memory; sums are taken in float64.
    """

    pixel: npt.NDArray[np.int32]
    source: npt.NDArray[np.int8]
    area: npt.NDArray[np.float32]
    perimeter: npt.NDArray[np.float32]

    @classmethod
    def build(
        cls, pixel: IntArray, source: IntArray, area: RealArray, perimeter: RealArray
    ) -> "PixelEntries":
        return cls(
            pixel=np.asarray(pixel, dtype=np.int32),
            source=np.asarray(source, dtype=np.int8),
            area=np.asarray(area, dtype=np.float32),
            perimeter=np.asarray(perimeter, dtype=np.float32),
        )

    @classmethod
    def concat(cls, parts: list["PixelEntries"]) -> "PixelEntries":
        if not parts:
            no_index, no_value = np.zeros(0, dtype=np.int64), np.zeros(0)
            return cls.build(no_index, no_index, no_value, no_value)
        return cls(
            **{
                field.name: np.concatenate(
                    [getattr(part, field.name) for part in parts]
                )
                for field in fields(cls)
            }
        )

    def __len__(self) -> int:
        return int(self.pixel.size)


@dataclass(frozen=True)
class QuadkeyRead:
    """A quadkey file to read for a block: whole if bbox is None, else via its R-tree."""

    quadkey: str
    bbox: Bounds | None


@dataclass(frozen=True)
class BlockGrid:
    """A block's pixel grid, with its pixel edges in degrees.

    In a cylindrical model CRS every pixel edge is a meridian or a parallel, so each
    pixel is a lon/lat rectangle. lon_edges run west to east (n_cols + 1), lat_edges
    north to south (n_rows + 1).
    """

    shape: tuple[int, int]
    lon_edges: FloatArray
    lat_edges: FloatArray

    @classmethod
    def from_transform(
        cls,
        block_transform: Affine,
        shape: tuple[int, int],
        to_degrees: pyproj.Transformer,
    ) -> "BlockGrid":
        if block_transform.b != 0 or block_transform.d != 0 or block_transform.e >= 0:
            msg = f"Expected a north-up block transform without rotation, got {block_transform}."
            raise ValueError(msg)
        n_rows, n_cols = shape
        x = block_transform.c + block_transform.a * np.arange(n_cols + 1)
        y = block_transform.f + block_transform.e * np.arange(n_rows + 1)
        lon_top, _ = to_degrees.transform(x, np.full(x.size, y[0]))
        lon_bottom, _ = to_degrees.transform(x, np.full(x.size, y[-1]))
        _, lat_edges = to_degrees.transform(np.full(y.size, x[0]), y)
        if not np.allclose(lon_top, lon_bottom, rtol=0, atol=1e-9):
            msg = "Expected a cylindrical model CRS, whose pixel columns follow meridians."
            raise ValueError(msg)
        return cls(
            shape=shape,
            lon_edges=np.asarray(lon_top, dtype=np.float64),
            lat_edges=np.asarray(lat_edges, dtype=np.float64),
        )

    @property
    def n_cols(self) -> int:
        return self.shape[1]

    @property
    def bounds(self) -> Bounds:
        """(west, south, east, north) in degrees."""
        return (
            float(self.lon_edges[0]),
            float(self.lat_edges[-1]),
            float(self.lon_edges[-1]),
            float(self.lat_edges[0]),
        )

    def col(self, lon: FloatArray, side: str = "right") -> npt.NDArray[np.int64]:
        """Column of each longitude; -1 or n_cols outside the block."""
        return np.searchsorted(self.lon_edges, lon, side=side) - 1  # type: ignore[call-overload,no-any-return]

    def row(self, lat: FloatArray, side: str = "right") -> npt.NDArray[np.int64]:
        """Row of each latitude; -1 or n_rows outside the block."""
        return np.searchsorted(-self.lat_edges, -lat, side=side) - 1  # type: ignore[call-overload,no-any-return]

    def cell_ranges(
        self, bounds: FloatArray
    ) -> tuple[
        npt.NDArray[np.int64],
        npt.NDArray[np.int64],
        npt.NDArray[np.int64],
        npt.NDArray[np.int64],
    ]:
        """First and last column and row each bounding box (minx, miny, maxx, maxy)
        reaches, unclipped. A box that ends exactly on an edge stops short of it.
        """
        col0 = self.col(bounds[:, 0], side="right")
        col1 = self.col(bounds[:, 2], side="left")
        row0 = self.row(bounds[:, 3], side="right")
        row1 = self.row(bounds[:, 1], side="left")
        return col0, col1, row0, row1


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


def footprint_centroids(geometry: GeometryArray) -> tuple[FloatArray, FloatArray]:
    """Centroid longitude and latitude of each footprint (nan for missing geometry)."""
    centroids = shapely.centroid(geometry)
    lon = np.asarray(shapely.get_x(centroids), dtype=np.float64)
    lat = np.asarray(shapely.get_y(centroids), dtype=np.float64)
    return lon, lat


def to_local_meters(
    geometry: GeometryArray, lon: FloatArray, lat: FloatArray
) -> GeometryArray:
    """Each footprint in meters on a local projection about its centroid (lon, lat).

    The projection is scaled by the WGS84 radii of curvature at the centroid, which
    is accurate for building-sized shapes in both area and length.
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
    return shapely.set_coordinates(np.array(geometry, copy=True), local)  # type: ignore[no-any-return]


def footprint_measures(
    geometry: GeometryArray, lon: FloatArray, lat: FloatArray
) -> tuple[FloatArray, FloatArray]:
    """Area (m2) and perimeter (m) of each footprint, about its centroid (lon, lat).

    The perimeter includes the boundaries of any courtyards.
    """
    local = to_local_meters(geometry, lon, lat)
    area = np.asarray(shapely.area(local), dtype=np.float64)
    perimeter = np.asarray(shapely.length(local), dtype=np.float64)
    return area, perimeter


def cut_into_pixels(
    local: GeometryArray,
    lon: FloatArray,
    lat: FloatArray,
    first_last: tuple[IntArray, IntArray, IntArray, IntArray],
    grid: BlockGrid,
) -> tuple[npt.NDArray[np.int64], npt.NDArray[np.int64], FloatArray, FloatArray]:
    """Cut each footprint along the pixel edges of the cells it reaches.

    `local` holds the footprints in local meters about their centroids (lon, lat),
    and `first_last` the first and last column and row of block pixels each one
    reaches. Each pixel's edges are carried into the same local meters, so the cut is
    exact. Returns, for every piece with area: its footprint's index, its flat pixel
    index, its area (m2), and the length of the footprint's walls inside the pixel
    (m), which leaves out the cut lines.
    """
    col0, col1, row0, row1 = first_last
    n_cols_reached = col1 - col0 + 1
    n_cells = n_cols_reached * (row1 - row0 + 1)
    footprint = np.repeat(np.arange(n_cells.size), n_cells)
    offset = np.arange(footprint.size) - np.repeat(
        np.cumsum(n_cells) - n_cells, n_cells
    )
    col = col0[footprint] + offset % n_cols_reached[footprint]
    row = row0[footprint] + offset // n_cols_reached[footprint]

    east, north = meters_per_degree(lat)
    boxes = shapely.box(
        (grid.lon_edges[col] - lon[footprint]) * east[footprint],
        (grid.lat_edges[row + 1] - lat[footprint]) * north[footprint],
        (grid.lon_edges[col + 1] - lon[footprint]) * east[footprint],
        (grid.lat_edges[row] - lat[footprint]) * north[footprint],
    )
    # Intersection needs valid polygons. Walls come from the original outline, whose
    # rings are fine to cut even when they cross themselves.
    valid = local.copy()
    invalid = ~shapely.is_valid(valid)
    valid[invalid] = shapely.make_valid(valid[invalid])
    area = np.asarray(shapely.area(shapely.intersection(valid[footprint], boxes)))
    walls = np.asarray(
        shapely.length(shapely.intersection(shapely.boundary(local)[footprint], boxes))
    )
    has_area = area > 0
    pixel = row * grid.n_cols + col
    return footprint[has_area], pixel[has_area], area[has_area], walls[has_area]


def method_accounting(
    looked_at: int,
    is_member: BoolArray,
    too_small: BoolArray,
    buildings: int,
    source: IntArray,
) -> Counter[str]:
    accounting: Counter[str] = Counter(
        footprints=looked_at,
        relation_members=int(is_member.sum()),
        below_min_area=int((~is_member & too_small).sum()),
        buildings=buildings,
        counted=int(source.size),
    )
    for source_id, name in pcc.OBM_SOURCES.items():
        accounting[f"counted_{name}"] = int((source == source_id).sum())
    return accounting


def batch_entries(
    batch: FootprintBatch, grid: BlockGrid
) -> tuple[dict[str, PixelEntries], dict[str, Counter[str]]]:
    """Every method's pixel entries from one batch, and their accounting.

    Only footprints whose bounding box overlaps the block are measured, and only the
    block's own pixels are filled; a footprint crossing into a neighbour fills the
    rest there, so nothing is counted in two blocks.
    """
    west, south, east, north = grid.bounds
    bounds = shapely.bounds(batch.geometry)
    overlaps = (
        (bounds[:, 0] < east)
        & (bounds[:, 2] > west)
        & (bounds[:, 1] < north)
        & (bounds[:, 3] > south)
    )
    geometry, bounds = batch.geometry[overlaps], bounds[overlaps]
    source, is_member = batch.source_id[overlaps], batch.is_member[overlaps]

    lon, lat = footprint_centroids(geometry)
    local = to_local_meters(geometry, lon, lat)
    area = np.asarray(shapely.area(local), dtype=np.float64)
    perimeter = np.asarray(shapely.length(local), dtype=np.float64)
    too_small = area < pcc.OBM_STATS_MIN_AREA_M2
    keep = ~is_member & ~too_small

    # Every block pixel the building reaches. A building inside one pixel is its own
    # single piece; the rest are cut along pixel edges.
    kept = np.flatnonzero(keep)
    col0, col1, row0, row1 = grid.cell_ranges(bounds[kept])
    single = (col0 == col1) & (row0 == row1)
    one, many = kept[single], kept[~single]
    n_rows, n_cols = grid.shape
    clipped = (
        np.clip(col0[~single], 0, n_cols - 1),
        np.clip(col1[~single], 0, n_cols - 1),
        np.clip(row0[~single], 0, n_rows - 1),
        np.clip(row1[~single], 0, n_rows - 1),
    )
    piece_of, piece_pixel, piece_area, piece_walls = cut_into_pixels(
        local[many], lon[many], lat[many], clipped, grid
    )
    piece_building = many[piece_of]
    pixel = np.r_[row0[single] * n_cols + col0[single], piece_pixel]
    building = np.r_[one, piece_building]
    entries = {
        "portion": PixelEntries.build(
            pixel,
            source[building],
            np.r_[area[one], piece_area],
            np.r_[perimeter[one], piece_walls],
        ),
        "overlap": PixelEntries.build(
            pixel, source[building], area[building], perimeter[building]
        ),
    }
    # Both methods write one entry per building-pixel pair, so their accounting is
    # the same.
    counts = method_accounting(
        int(overlaps.sum()),
        is_member,
        too_small,
        one.size + np.unique(piece_building).size,
        source[building],
    )
    accounting = {method: counts.copy() for method in pcc.OBM_STATS_METHODS}
    return entries, accounting


def grouped_median(pixel: IntArray, values: RealArray, n_pixels: int) -> FloatArray:
    """The median of `values` in each pixel, 0 where a pixel has none."""
    median = np.zeros(n_pixels, dtype=np.float64)
    if pixel.size == 0:
        return median
    order = np.lexsort((values, pixel))
    sorted_pixel = pixel[order]
    sorted_values = values[order].astype(np.float64)
    starts = np.flatnonzero(np.r_[True, sorted_pixel[1:] != sorted_pixel[:-1]])
    counts = np.diff(np.r_[starts, sorted_pixel.size])
    lower = starts + (counts - 1) // 2
    upper = starts + counts // 2
    median[sorted_pixel[starts]] = (sorted_values[lower] + sorted_values[upper]) / 2
    return median


def pixel_sum(pixel: IntArray, weights: RealArray | None, n_pixels: int) -> FloatArray:
    """Sum `weights` in each pixel, or count the entries when `weights` is None."""
    return np.asarray(
        np.bincount(pixel, weights=weights, minlength=n_pixels), dtype=np.float64
    )


def pixel_summaries(
    pixel: IntArray,
    values: RealArray,
    n_pixels: int,
    *,
    logs: bool = True,
) -> dict[str, FloatArray]:
    """The moments and summaries of `values` in each pixel.

    Keys are OBM_STATS_MOMENTS and OBM_STATS_SUMMARIES; without `logs`, the log
    moments are left out. Summaries are 0 in empty pixels and the SD is 0 in
    single-building pixels, matching WorldPop. With `logs`, values must be positive.
    """
    values = np.asarray(values, dtype=np.float64)
    count = pixel_sum(pixel, None, n_pixels)
    total = pixel_sum(pixel, values, n_pixels)

    occupied = count > 0
    mean = np.divide(total, count, out=np.zeros(n_pixels), where=occupied)
    # Two passes, deviations from each pixel's own mean, rather than sumsq - sum**2/n,
    # which loses precision to cancellation when the spread is small against the mean.
    squared_deviation = pixel_sum(pixel, (values - mean[pixel]) ** 2, n_pixels)
    several = count > 1
    sd = np.sqrt(
        np.divide(squared_deviation, count - 1, out=np.zeros(n_pixels), where=several)
    )
    summaries = {"sum": total, "sumsq": pixel_sum(pixel, values**2, n_pixels)}
    if logs:
        log_values = np.log(values)
        summaries["logsum"] = pixel_sum(pixel, log_values, n_pixels)
        summaries["logsumsq"] = pixel_sum(pixel, log_values**2, n_pixels)
    summaries |= {
        "mean": mean,
        "median": grouped_median(pixel, values, n_pixels),
        "sd": sd,
    }
    return summaries


def pixel_layers(
    entries: PixelEntries,
    n_pixels: int,
    *,
    perimeter_logs: bool = True,
) -> dict[str, FloatArray]:
    """Every layer of a method, as flat arrays over `n_pixels` pixels."""
    layers = {"count": pixel_sum(entries.pixel, None, n_pixels)}
    for source_id, name in pcc.OBM_SOURCES.items():
        from_source = entries.source == source_id
        layers[f"count_{name}"] = pixel_sum(entries.pixel[from_source], None, n_pixels)
    for attribute, values, logs in (
        ("area", entries.area, True),
        ("perimeter", entries.perimeter, perimeter_logs),
    ):
        summaries = pixel_summaries(entries.pixel, values, n_pixels, logs=logs)
        for statistic, array in summaries.items():
            layers[f"{attribute}_{statistic}"] = array
    return layers


def block_layers(
    entries: PixelEntries,
    shape: tuple[int, int],
    method: str,
    band_rows: int = 512,
) -> dict[str, npt.NDArray[np.float32]]:
    """Every layer of `method` (OBM_STATS_METHOD_MEASURES) for the block, in bands.

    Sorts `entries` by pixel in place, so each band of rows is one slice. Bands keep
    the float64 working arrays small; the block keeps float32, the type the rasters
    are written in.
    """
    order = np.argsort(entries.pixel, kind="stable")
    for field in fields(entries):
        setattr(entries, field.name, getattr(entries, field.name)[order])
    del order

    measures = pcc.OBM_STATS_METHOD_MEASURES[method]
    perimeter_logs = "perimeter_logsum" in measures
    n_rows, n_cols = shape
    layers = {measure: np.zeros(shape, dtype=np.float32) for measure in measures}
    for row_start in range(0, n_rows, band_rows):
        row_stop = min(row_start + band_rows, n_rows)
        first, last = np.searchsorted(
            entries.pixel, [row_start * n_cols, row_stop * n_cols]
        )
        band_entries = PixelEntries(
            pixel=entries.pixel[first:last] - row_start * n_cols,
            source=entries.source[first:last],
            area=entries.area[first:last],
            perimeter=entries.perimeter[first:last],
        )
        band = pixel_layers(
            band_entries, (row_stop - row_start) * n_cols, perimeter_logs=perimeter_logs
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
    method: str,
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
            raster, resolution, block_key, method, measure
        )


def write_block_summary(
    cov_data: CovariateData,
    resolution: str,
    block_key: str,
    accounting: dict[str, Counter[str]],
) -> pd.DataFrame:
    """Record the block's accounting, one row per method, next to its rasters."""
    summary = pd.DataFrame(
        [
            {
                "resolution": resolution,
                "block_key": block_key,
                "method": method,
                **counts,
            }
            for method, counts in accounting.items()
        ]
    )
    path = cov_data.open_building_map_stats_summary_path(resolution, block_key)
    mkdir(path.parent, exist_ok=True, parents=True)
    touch(path, clobber=True)
    summary.to_parquet(path, index=False)
    return summary


def open_building_map_stats_main(  # pragma: no cover - needs cluster data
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
    grid = BlockGrid.from_transform(template.transform, shape, to_degrees)
    reads = plan_quadkey_reads(
        list_local_quadkeys(rcov_data), grid.bounds, to_model_crs
    )

    parts: dict[str, list[PixelEntries]] = {m: [] for m in pcc.OBM_STATS_METHODS}
    accounting = {
        m: Counter(dict.fromkeys(ACCOUNTING_KEYS, 0)) for m in pcc.OBM_STATS_METHODS
    }
    for read in reads:
        start, n_read = time.perf_counter(), 0
        counted_before = {m: accounting[m]["counted"] for m in pcc.OBM_STATS_METHODS}
        batches = iter_footprint_batches(
            rcov_data.open_building_map_path(read.quadkey), read.bbox
        )
        for batch in tqdm.tqdm(batches, desc=read.quadkey, disable=not progress_bar):
            batch_parts, batch_accounting = batch_entries(batch, grid)
            for method in pcc.OBM_STATS_METHODS:
                parts[method].append(batch_parts[method])
                accounting[method].update(batch_accounting[method])
            n_read += batch.geometry.size
        how = "whole file" if read.bbox is None else "R-tree"
        added = ", ".join(
            f"{m} {accounting[m]['counted'] - counted_before[m]:,}"
            for m in pcc.OBM_STATS_METHODS
        )
        click.echo(
            f"{read.quadkey} ({how}): {n_read:,} read; entries {added}; "
            f"{time.perf_counter() - start:.0f} s"
        )

    # Buildings whose pixel is outside the modeled land area are lost to the mask.
    # Report how many entries, so the totals reconcile.
    land = ~np.isnan(template.to_numpy())
    for method in pcc.OBM_STATS_METHODS:
        entries = PixelEntries.concat(parts.pop(method))
        layers = block_layers(entries, shape, method)
        del entries
        accounting[method]["counted_off_land"] = int(
            layers["count"][~land].sum(dtype=np.float64)
        )
        save_block_layers(
            cov_data, layers, land, template, resolution, block_key, method
        )

    summary = write_block_summary(cov_data, resolution, block_key, accounting)
    click.echo(summary.to_string(index=False))


@click.command()
@clio.with_obm_resolution()
@clio.with_obm_block_key()
@clio.with_input_directory("raw_covariate", pcc.RAW_COVARIATES_ROOT)
@clio.with_output_directory(pcc.COVARIATES_ROOT)
@clio.with_progress_bar()
def open_building_map_stats_task(  # pragma: no cover - needs cluster data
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
def open_building_map_stats(  # pragma: no cover - launches jobmon jobs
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
        # The densest 40 m block (44.1M buildings, 64.4M building-pixel pairs) took 51
        # minutes with a 9.8 GB peak (2026-12-04); 3 hours leaves room for slow nodes.
        task_resources={
            "queue": queue,
            "memory": "20G",
            "runtime": "3h",
            "project": "proj_rapidresponse",
        },
        max_attempts=3,
        log_root=cov_data.log_dir("process_open_building_map_stats"),
    )
