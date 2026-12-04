from pathlib import Path

import geopandas as gpd  # type: ignore[import-untyped]
import numpy as np
import numpy.typing as npt
import pandas as pd  # type: ignore[import-untyped]
import pyproj
import pytest
import shapely  # type: ignore[import-untyped]
import shapely.affinity  # type: ignore[import-untyped]
from affine import Affine  # type: ignore[import-untyped]

from rra_population_covariates import constants as pcc
from rra_population_covariates.data import CovariateData
from rra_population_covariates.process.open_building_map_stats import (
    BlockFootprints,
    FootprintBatch,
    QuadkeyRead,
    batch_footprints,
    block_bounds_degrees,
    block_layers,
    block_pixel_index,
    footprint_centroids,
    footprint_measures,
    grouped_median,
    iter_footprint_batches,
    pixel_layers,
    pixel_summaries,
    plan_quadkey_reads,
)

MODEL_CRS = "ESRI:54034"
TO_MODEL = pyproj.Transformer.from_crs("EPSG:4326", MODEL_CRS, always_xy=True)
TO_DEGREES = pyproj.Transformer.from_crs(MODEL_CRS, "EPSG:4326", always_xy=True)
GEOD = pyproj.Geod(ellps="WGS84")

# A 10 x 10 block of 100 m pixels with its top-left corner at (0, 1000), and its
# neighbour to the east.
BLOCK_TRANSFORM = Affine(100.0, 0.0, 0.0, 0.0, -100.0, 1000.0)
EAST_TRANSFORM = Affine(100.0, 0.0, 1000.0, 0.0, -100.0, 1000.0)
BLOCK_SHAPE = (10, 10)


def rectangle(
    lon: float, lat: float, width_m: float, height_m: float
) -> shapely.Polygon:
    """A rectangle of the given size in meters, centred on (lon, lat), in degrees.

    Sized by geodesic distances on WGS84, independently of the code under test.
    """
    east_lon, _, _ = GEOD.fwd(lon, lat, 90.0, width_m / 2)
    _, north_lat, _ = GEOD.fwd(lon, lat, 0.0, height_m / 2)
    half_w, half_h = east_lon - lon, north_lat - lat
    return shapely.box(lon - half_w, lat - half_h, lon + half_w, lat + half_h)


def square_at(x: float, y: float, side_m: float) -> shapely.Polygon:
    """A square of the given side in meters, centred on model-CRS point (x, y)."""
    lon, lat = TO_DEGREES.transform(x, y)
    return rectangle(lon, lat, side_m, side_m)


def measure(
    geometry: npt.NDArray[np.object_],
) -> tuple[npt.NDArray[np.float64], npt.NDArray[np.float64]]:
    return footprint_measures(geometry, *footprint_centroids(geometry))


@pytest.mark.parametrize("lat", [0.0, 45.0, 64.0])
def test_footprint_measures_recovers_size_in_meters(lat: float) -> None:
    geometry = np.array(
        [rectangle(10.0, lat, 20.0, 5.0), rectangle(10.0, lat, 8.0, 8.0)]
    )

    lon, centroid_lat = footprint_centroids(geometry)
    area, perimeter = footprint_measures(geometry, lon, centroid_lat)

    np.testing.assert_allclose(area, [100.0, 64.0], rtol=1e-6)
    np.testing.assert_allclose(perimeter, [50.0, 32.0], rtol=1e-6)
    np.testing.assert_allclose(lon, 10.0)
    np.testing.assert_allclose(centroid_lat, lat)


@pytest.mark.parametrize("lat", [0.0, 23.0, 40.0, 64.0])
def test_footprint_measures_match_geodesic_area_and_perimeter(lat: float) -> None:
    # An irregular, rotated L-shape about 30 m across, with a courtyard-free outline.
    shape_m = shapely.affinity.rotate(
        shapely.Polygon([(0, 0), (30, 0), (30, 12), (12, 12), (12, 25), (0, 25)]),
        33.0,
        origin=(0, 0),
    )
    x_m, y_m = np.asarray(shape_m.exterior.coords).T
    lon, lat_v, _ = GEOD.fwd(
        np.full(x_m.size, 70.0),
        np.full(x_m.size, lat),
        np.degrees(np.arctan2(x_m, y_m)),
        np.hypot(x_m, y_m),
    )
    polygon = shapely.Polygon(np.column_stack([lon, lat_v]))
    geodesic_area, geodesic_perimeter = GEOD.geometry_area_perimeter(polygon)

    area, perimeter = measure(np.array([polygon]))

    # Geod draws the edges as geodesics rather than straight lines in degrees, which
    # differs by about 1e-6 at high latitudes. A spherical radius would be off by 1e-3.
    np.testing.assert_allclose(area, [abs(geodesic_area)], rtol=1e-5)
    np.testing.assert_allclose(perimeter, [geodesic_perimeter], rtol=1e-5)


def test_footprint_measures_leaves_input_geometry_alone() -> None:
    original = rectangle(10.0, 45.0, 20.0, 5.0)
    geometry = np.array([original])

    measure(geometry)

    assert geometry[0].equals(original)


def test_footprint_measures_counts_courtyard_boundary_in_perimeter() -> None:
    outer = rectangle(0.0, 0.0, 30.0, 30.0)
    inner = rectangle(0.0, 0.0, 10.0, 10.0)
    courtyard = shapely.Polygon(outer.exterior.coords, [inner.exterior.coords])

    area, perimeter = measure(np.array([courtyard]))

    np.testing.assert_allclose(area, [800.0], rtol=1e-6)
    np.testing.assert_allclose(perimeter, [160.0], rtol=1e-6)


def test_footprint_centroids_are_nan_for_missing_geometry() -> None:
    lon, lat = footprint_centroids(np.array([None, shapely.box(0, 0, 2, 2)]))

    np.testing.assert_array_equal(np.isnan(lon), [True, False])
    np.testing.assert_allclose(lat[1], 1.0)


def test_block_pixel_index_assigns_shared_edges_to_exactly_one_block() -> None:
    # The top-left corner, just inside the bottom-right corner, the east edge, the
    # bottom edge, and nan.
    x = np.array([0.0, 999.999, 1000.0, 250.0, np.nan])
    y = np.array([1000.0, 0.001, 550.0, 0.0, 550.0])

    block = block_pixel_index(x, y, BLOCK_TRANSFORM, BLOCK_SHAPE)
    east = block_pixel_index(x, y, EAST_TRANSFORM, BLOCK_SHAPE)

    # x = 1000 is the east neighbour's first column; y = 0 is the next block south.
    np.testing.assert_array_equal(block, [0, 99, -1, -1, -1])
    np.testing.assert_array_equal(east, [-1, -1, 4 * 10 + 0, -1, -1])


def test_block_pixel_index_rejects_rotated_transform() -> None:
    with pytest.raises(ValueError, match="north-up"):
        block_pixel_index(
            np.array([0.0]),
            np.array([0.0]),
            Affine(100.0, 1.0, 0.0, 0.0, -100.0, 0.0),
            BLOCK_SHAPE,
        )


def test_grouped_median_handles_odd_even_and_empty_pixels() -> None:
    pixel = np.array([2, 0, 2, 0, 2, 0, 0])
    values = np.array([5.0, 4.0, 1.0, 1.0, 3.0, 3.0, 2.0])

    median = grouped_median(pixel, values, n_pixels=4)

    np.testing.assert_allclose(median, [2.5, 0.0, 3.0, 0.0])
    np.testing.assert_array_equal(
        grouped_median(np.array([], dtype=np.int64), np.array([]), 3), [0.0, 0.0, 0.0]
    )


def test_pixel_summaries_match_numpy() -> None:
    rng = np.random.default_rng(20261203)
    n_pixels = 40
    pixel = rng.integers(0, n_pixels, size=2_000)
    values = rng.lognormal(mean=4.0, sigma=1.0, size=pixel.size)

    summaries = pixel_summaries(pixel, values, n_pixels)

    assert set(summaries) == {*pcc.OBM_STATS_MOMENTS, *pcc.OBM_STATS_SUMMARIES}
    frame = pd.DataFrame({"pixel": pixel, "value": values, "log": np.log(values)})
    grouped = frame.groupby("pixel")
    expected = {
        "sum": grouped["value"].sum(),
        "sumsq": grouped["value"].apply(lambda v: (v**2).sum()),
        "logsum": grouped["log"].sum(),
        "logsumsq": grouped["log"].apply(lambda v: (v**2).sum()),
        "mean": grouped["value"].mean(),
        "median": grouped["value"].median(),
        "sd": grouped["value"].std(ddof=1).fillna(0.0),
    }
    for statistic, series in expected.items():
        full = series.reindex(range(n_pixels), fill_value=0.0).to_numpy()
        np.testing.assert_allclose(summaries[statistic], full, rtol=1e-10)


def test_pixel_summaries_zero_for_empty_and_single_building_pixels() -> None:
    summaries = pixel_summaries(np.array([1]), np.array([42.0]), n_pixels=3)

    np.testing.assert_allclose(summaries["mean"], [0.0, 42.0, 0.0])
    np.testing.assert_allclose(summaries["median"], [0.0, 42.0, 0.0])
    np.testing.assert_allclose(summaries["sd"], [0.0, 0.0, 0.0])


def make_footprints() -> gpd.GeoDataFrame:
    rows = [
        # Three buildings in pixel (row 4, col 2), one from each source.
        (square_at(250.0, 550.0, 10.0), 0, None),
        (square_at(230.0, 530.0, 20.0), 1, None),
        (square_at(270.0, 570.0, 30.0), 2, None),
        # An OSM relation member in the same pixel: dropped, its outline counts.
        (square_at(255.0, 555.0, 8.0), 0, 123.0),
        # A footprint under the 6 m2 floor: dropped.
        (square_at(240.0, 540.0, 2.0), 0, None),
        # A wide building straddling a pixel edge, centroid just right of it, in
        # pixel (row 4, col 5).
        (square_at(505.0, 550.0, 40.0), 1, None),
        # A building in the east neighbour block.
        (square_at(1550.0, 550.0, 10.0), 2, None),
    ]
    geometry, source_id, relation_id = zip(*rows, strict=True)
    return gpd.GeoDataFrame(
        {"source_id": source_id, "relation_id": relation_id},
        geometry=list(geometry),
        crs="EPSG:4326",
    )


def as_batch(footprints: gpd.GeoDataFrame) -> FootprintBatch:
    return FootprintBatch(
        geometry=footprints.geometry.to_numpy(),
        source_id=footprints["source_id"].to_numpy(),
        is_member=footprints["relation_id"].notna().to_numpy(),
    )


def test_batch_footprints_keeps_this_blocks_footprints_once() -> None:
    batch = as_batch(make_footprints())

    kept, accounting = batch_footprints(batch, TO_MODEL, BLOCK_TRANSFORM, BLOCK_SHAPE)
    east_kept, east_accounting = batch_footprints(
        batch, TO_MODEL, EAST_TRANSFORM, BLOCK_SHAPE
    )

    assert accounting == {
        "footprints": 6,
        "relation_members": 1,
        "below_min_area": 1,
        "counted": 4,
        "counted_osm": 1,
        "counted_google": 2,
        "counted_microsoft": 1,
    }
    np.testing.assert_array_equal(kept.pixel, [42, 42, 42, 45])
    np.testing.assert_array_equal(kept.source, [0, 1, 2, 1])
    np.testing.assert_allclose(kept.area, [100.0, 400.0, 900.0, 1600.0], rtol=1e-4)
    np.testing.assert_allclose(kept.perimeter, [40.0, 80.0, 120.0, 160.0], rtol=1e-4)
    assert kept.pixel.dtype == np.int32
    assert kept.source.dtype == np.int8
    # The east neighbour counts only its own building.
    assert east_accounting["footprints"] == 1
    assert east_accounting["counted_microsoft"] == 1
    np.testing.assert_array_equal(east_kept.pixel, [4 * 10 + 5])


def test_block_layers_match_footprints() -> None:
    kept, _ = batch_footprints(
        as_batch(make_footprints()), TO_MODEL, BLOCK_TRANSFORM, BLOCK_SHAPE
    )

    layers = block_layers(kept, BLOCK_SHAPE, band_rows=3)

    assert set(layers) == set(pcc.OBM_STATS_MEASURES)
    assert all(layer.dtype == np.float32 for layer in layers.values())
    assert layers["count"].sum() == 4  # noqa: PLR2004
    assert layers["count"][4, 2] == 3  # noqa: PLR2004
    for source in pcc.OBM_SOURCES.values():
        assert layers[f"count_{source}"][4, 2] == 1
    areas = np.array([100.0, 400.0, 900.0])
    perimeters = np.array([40.0, 80.0, 120.0])
    for attribute, values in (("area", areas), ("perimeter", perimeters)):
        np.testing.assert_allclose(
            [
                layers[f"{attribute}_sum"][4, 2],
                layers[f"{attribute}_mean"][4, 2],
                layers[f"{attribute}_median"][4, 2],
                layers[f"{attribute}_sd"][4, 2],
                layers[f"{attribute}_logsum"][4, 2],
            ],
            [
                values.sum(),
                values.mean(),
                np.median(values),
                values.std(ddof=1),
                np.log(values).sum(),
            ],
            rtol=1e-4,
        )
    np.testing.assert_allclose(layers["area_mean"][4, 5], 1600.0, rtol=1e-4)
    assert np.count_nonzero(layers["count"]) == 2  # noqa: PLR2004


def random_block_footprints(rng: np.random.Generator, n: int) -> BlockFootprints:
    return BlockFootprints(
        pixel=rng.integers(0, 10 * 7, size=n).astype(np.int32),
        source=rng.integers(0, 3, size=n).astype(np.int8),
        area=rng.lognormal(4.0, 1.0, size=n),
        perimeter=rng.lognormal(3.5, 0.5, size=n),
    )


@pytest.mark.parametrize("band_rows", [1, 3, 4, 10, 512])
def test_block_layers_do_not_depend_on_band_size(band_rows: int) -> None:
    rng = np.random.default_rng(7)
    expected_from = random_block_footprints(rng, 500)
    expected = pixel_layers(
        expected_from.pixel,
        expected_from.source,
        expected_from.area,
        expected_from.perimeter,
        10 * 7,
    )

    layers = block_layers(
        random_block_footprints(np.random.default_rng(7), 500), (10, 7), band_rows
    )

    for measure_name, values in expected.items():
        np.testing.assert_allclose(
            layers[measure_name].ravel(), values.astype(np.float32), rtol=1e-6
        )


def test_block_layers_of_no_footprints_are_zero() -> None:
    layers = block_layers(BlockFootprints.concat([]), BLOCK_SHAPE)

    assert all(not layer.any() for layer in layers.values())


def test_block_footprints_concat_joins_parts_in_order() -> None:
    rng = np.random.default_rng(3)
    first, second = random_block_footprints(rng, 4), random_block_footprints(rng, 2)

    joined = BlockFootprints.concat([first, second])

    np.testing.assert_array_equal(joined.pixel, np.r_[first.pixel, second.pixel])
    np.testing.assert_array_equal(joined.area, np.r_[first.area, second.area])


def write_quadkey(path: Path, footprints: gpd.GeoDataFrame) -> None:
    footprints.to_file(path, layer="building", driver="GPKG")


def test_iter_footprint_batches_reads_whole_file_in_batches(tmp_path: Path) -> None:
    path = tmp_path / "building.000000.gpkg"
    write_quadkey(path, make_footprints())

    batches = list(iter_footprint_batches(path, bbox=None, batch_size=3))

    assert [batch.geometry.size for batch in batches] == [3, 3, 1]
    geometry = np.concatenate([batch.geometry for batch in batches])
    assert shapely.equals(geometry, make_footprints().geometry.to_numpy()).all()
    np.testing.assert_array_equal(
        np.concatenate([batch.source_id for batch in batches]), [0, 1, 2, 0, 0, 1, 2]
    )
    assert sum(batch.is_member.sum() for batch in batches) == 1


def test_iter_footprint_batches_reads_bbox_through_rtree(tmp_path: Path) -> None:
    path = tmp_path / "building.000000.gpkg"
    write_quadkey(path, make_footprints())
    lon, lat = TO_DEGREES.transform(250.0, 550.0)

    batches = list(
        iter_footprint_batches(
            path, bbox=(lon - 0.001, lat - 0.001, lon + 0.001, lat + 0.001)
        )
    )

    # The five footprints around pixel (4, 2), not the two farther east.
    assert sum(batch.geometry.size for batch in batches) == 5  # noqa: PLR2004


def test_iter_footprint_batches_rejects_other_crs(tmp_path: Path) -> None:
    path = tmp_path / "building.000000.gpkg"
    write_quadkey(path, make_footprints().to_crs(MODEL_CRS))

    with pytest.raises(ValueError, match="EPSG:4326"):
        list(iter_footprint_batches(path, bbox=None))


def test_block_bounds_degrees_match_block_corners() -> None:
    bounds = block_bounds_degrees(BLOCK_TRANSFORM, BLOCK_SHAPE, TO_DEGREES)

    lon0, lat0 = TO_DEGREES.transform(0.0, 0.0)
    lon1, lat1 = TO_DEGREES.transform(1000.0, 1000.0)
    np.testing.assert_allclose(bounds, (lon0, lat0, lon1, lat1), rtol=1e-12)


def test_plan_quadkey_reads_scans_well_covered_quadkeys_whole() -> None:
    block = (10.0, 10.0, 12.0, 12.0)
    local_quadkeys = {
        # Inside the block: read whole.
        "inside": shapely.box(10.5, 10.5, 11.5, 11.5),
        # Half in the block: read whole.
        "half": shapely.box(11.0, 10.0, 13.0, 12.0),
        # A sliver, 1% in the block: through the R-tree.
        "sliver": shapely.box(11.9, 10.0, 21.9, 12.0),
        # Touching only along an edge, and far away: not read.
        "touching": shapely.box(12.0, 10.0, 14.0, 12.0),
        "far": shapely.box(50.0, 50.0, 51.0, 51.0),
    }

    reads = plan_quadkey_reads(local_quadkeys, block, TO_MODEL)

    assert reads == [
        QuadkeyRead("inside", None),
        QuadkeyRead("half", None),
        QuadkeyRead("sliver", block),
    ]


def test_stats_raster_path_validates_measure(tmp_path: Path) -> None:
    cov_data = CovariateData(tmp_path)

    path = cov_data.open_building_map_stats_raster_path("100", "B-0001X-0001Y", "count")

    assert path.parts[-5:] == (
        "open_building_map_stats",
        pcc.OBM_VERSION,
        "100m",
        "B-0001X-0001Y",
        "count.tif",
    )
    with pytest.raises(ValueError, match="Unknown measure"):
        cov_data.open_building_map_stats_raster_path("100", "B-0001X-0001Y", "volume")
