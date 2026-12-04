from collections import Counter
from pathlib import Path

import geopandas as gpd  # type: ignore[import-untyped]
import numpy as np
import numpy.typing as npt
import pandas as pd  # type: ignore[import-untyped]
import pyproj
import pytest
import rasterra as rt
import shapely  # type: ignore[import-untyped]
import shapely.affinity  # type: ignore[import-untyped]
from affine import Affine  # type: ignore[import-untyped]

from rra_population_covariates import constants as pcc
from rra_population_covariates.data import CovariateData, RawCovariateData
from rra_population_covariates.process.open_building_map import quadkey_bounds
from rra_population_covariates.process.open_building_map_stats import (
    BlockGrid,
    FootprintBatch,
    PixelEntries,
    QuadkeyRead,
    batch_entries,
    block_layers,
    footprint_centroids,
    footprint_measures,
    grouped_median,
    iter_footprint_batches,
    list_obm_blocks,
    pixel_layers,
    pixel_summaries,
    plan_quadkey_reads,
    save_block_layers,
    write_block_summary,
)

MODEL_CRS = "ESRI:54034"
TO_MODEL = pyproj.Transformer.from_crs("EPSG:4326", MODEL_CRS, always_xy=True)
TO_DEGREES = pyproj.Transformer.from_crs(MODEL_CRS, "EPSG:4326", always_xy=True)
GEOD = pyproj.Geod(ellps="WGS84")

# A 10 x 10 block of 100 m pixels with its top-left corner at (0, 1000), and its
# neighbour to the east. Near the equator ESRI:54034 meters are true meters.
BLOCK_SHAPE = (10, 10)
GRID = BlockGrid.from_transform(
    Affine(100.0, 0.0, 0.0, 0.0, -100.0, 1000.0), BLOCK_SHAPE, TO_DEGREES
)
EAST_GRID = BlockGrid.from_transform(
    Affine(100.0, 0.0, 1000.0, 0.0, -100.0, 1000.0), BLOCK_SHAPE, TO_DEGREES
)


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


def polygon_at(xy: list[tuple[float, float]]) -> shapely.Polygon:
    """A polygon given by model-CRS vertices, in degrees."""
    x, y = np.array(xy, dtype=float).T
    lon, lat = TO_DEGREES.transform(x, y)
    return shapely.Polygon(np.column_stack([lon, lat]))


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


def test_block_grid_edges_follow_model_pixels() -> None:
    x = np.arange(11) * 100.0
    y = 1000.0 - np.arange(11) * 100.0
    lon, _ = TO_DEGREES.transform(x, np.zeros(11))
    _, lat = TO_DEGREES.transform(np.zeros(11), y)

    np.testing.assert_allclose(GRID.lon_edges, lon, rtol=1e-12)
    np.testing.assert_allclose(GRID.lat_edges, lat, rtol=1e-12)
    np.testing.assert_allclose(GRID.bounds, (lon[0], lat[-1], lon[-1], lat[0]))
    assert GRID.n_cols == 10  # noqa: PLR2004


def test_block_grid_cell_ranges_stop_short_of_an_edge_they_end_on() -> None:
    e, n = GRID.lon_edges, GRID.lat_edges
    bounds = np.array(
        [
            [e[2] + 1e-6, n[5] + 1e-6, e[3], n[4]],  # exactly one pixel
            [e[2] + 1e-6, n[5] + 1e-6, e[4] - 1e-6, n[3] - 1e-6],  # 2 x 2 pixels
            [e[0] - 1.0, n[10] - 1.0, e[0] + 1e-6, n[10] + 1e-6],  # past the corner
        ]
    )

    col0, col1, row0, row1 = GRID.cell_ranges(bounds)

    np.testing.assert_array_equal(col0, [2, 2, -1])
    np.testing.assert_array_equal(col1, [2, 3, 0])
    np.testing.assert_array_equal(row0, [4, 3, 9])
    np.testing.assert_array_equal(row1, [4, 4, 10])


def test_block_grid_rejects_rotated_transform() -> None:
    with pytest.raises(ValueError, match="north-up"):
        BlockGrid.from_transform(
            Affine(100.0, 1.0, 0.0, 0.0, -100.0, 0.0), BLOCK_SHAPE, TO_DEGREES
        )


def test_block_grid_rejects_non_cylindrical_crs() -> None:
    laea = pyproj.Transformer.from_crs("EPSG:3035", "EPSG:4326", always_xy=True)

    with pytest.raises(ValueError, match="cylindrical"):
        BlockGrid.from_transform(
            Affine(1000.0, 0.0, 4.0e6, 0.0, -1000.0, 3.0e6), BLOCK_SHAPE, laea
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


def test_pixel_summaries_without_logs_accept_zeros() -> None:
    summaries = pixel_summaries(
        np.array([0, 0]), np.array([0.0, 4.0]), n_pixels=1, logs=False
    )

    assert "logsum" not in summaries
    assert "logsumsq" not in summaries
    np.testing.assert_allclose(summaries["mean"], [2.0])


# Pixels are flat indices row * 10 + col in GRID. Row r spans y from 1000 - 100 (r + 1)
# to 1000 - 100 r; column c spans x from 100 c to 100 (c + 1).
L_SHAPE = [
    (280.0, 720.0),
    (330.0, 720.0),
    (330.0, 705.0),
    (295.0, 705.0),
    (295.0, 680.0),
    (280.0, 680.0),
]


def make_footprints() -> gpd.GeoDataFrame:
    rows = [
        # Three buildings inside pixel 42, one from each source.
        (square_at(250.0, 550.0, 10.0), 0, None),
        (square_at(230.0, 530.0, 20.0), 1, None),
        (square_at(270.0, 570.0, 30.0), 2, None),
        # An OSM relation member in the same pixel: dropped, its outline counts.
        (square_at(255.0, 555.0, 8.0), 0, 123.0),
        # A footprint under the 6 m2 floor: dropped.
        (square_at(240.0, 540.0, 2.0), 0, None),
        # 40 x 40 m across the edge between pixels 44 and 45, centroid in 45. Pieces:
        # 15 x 40 m in 44 (walls 15 + 15 + 40), 25 x 40 m in 45 (walls 25 + 25 + 40).
        (square_at(505.0, 550.0, 40.0), 1, None),
        # 20 x 20 m over pixels 62, 63, 72 and 73, centroid in 63. Pieces 8 or 12 m on
        # a side.
        (square_at(302.0, 302.0, 20.0), 2, None),
        # An L-shape (1125 m2, perimeter 180 m) whose bounding box covers pixels 22,
        # 23, 32 and 33 but whose outline misses 33. Centroid in 22.
        (polygon_at(L_SHAPE), 0, None),
        # 20 x 20 m across the block's east edge: 7 m of it in pixel 79, 13 m in the
        # east neighbour's pixel 70, which holds its centroid.
        (square_at(1003.0, 250.0, 20.0), 1, None),
        # A building wholly in the east neighbour, in its pixel 45.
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


def by_pixel(entries: PixelEntries) -> dict[int, list[tuple[float, float]]]:
    """Each pixel's (area, perimeter) entries, sorted, rounded to 0.1."""
    out: dict[int, list[tuple[float, float]]] = {}
    for pixel, area, perimeter in zip(
        entries.pixel, entries.area, entries.perimeter, strict=True
    ):
        out.setdefault(int(pixel), []).append(
            (round(float(area), 1), round(float(perimeter), 1))
        )
    return {pixel: sorted(values) for pixel, values in out.items()}


SMALL_THREE = [(100.0, 40.0), (400.0, 80.0), (900.0, 120.0)]
L_WHOLE, STRADDLER, SQUARE = (1125.0, 180.0), (1600.0, 160.0), (400.0, 80.0)


def test_batch_entries_portion_cuts_buildings_at_pixel_edges() -> None:
    entries, accounting = batch_entries(as_batch(make_footprints()), GRID)

    assert by_pixel(entries["portion"]) == {
        22: [(375.0, 50.0)],
        23: [(450.0, 75.0)],
        32: [(300.0, 55.0)],
        42: SMALL_THREE,
        44: [(600.0, 70.0)],
        45: [(1000.0, 90.0)],
        62: [(96.0, 20.0)],
        63: [(144.0, 24.0)],
        72: [(64.0, 16.0)],
        73: [(96.0, 20.0)],
        79: [(140.0, 34.0)],
    }
    # The pieces add up to the buildings' area inside the block.
    np.testing.assert_allclose(
        entries["portion"].area.sum(), 1400 + 1125 + 1600 + 400 + 140, rtol=1e-4
    )
    assert accounting["portion"]["footprints"] == 9  # noqa: PLR2004
    assert accounting["portion"]["buildings"] == 7  # noqa: PLR2004
    assert accounting["portion"]["counted"] == 13  # noqa: PLR2004


def test_batch_entries_overlap_puts_whole_building_in_every_pixel() -> None:
    entries, accounting = batch_entries(as_batch(make_footprints()), GRID)

    assert by_pixel(entries["overlap"]) == {
        22: [L_WHOLE],
        23: [L_WHOLE],
        32: [L_WHOLE],
        42: SMALL_THREE,
        44: [STRADDLER],
        45: [STRADDLER],
        62: [SQUARE],
        63: [SQUARE],
        72: [SQUARE],
        73: [SQUARE],
        79: [SQUARE],
    }
    assert accounting["overlap"] == {
        "footprints": 9,
        "relation_members": 1,
        "below_min_area": 1,
        "buildings": 7,
        "counted": 13,
        "counted_osm": 4,
        "counted_google": 4,
        "counted_microsoft": 5,
    }
    assert accounting["portion"] == accounting["overlap"]


def test_batch_entries_neighbour_takes_its_side_of_the_block_edge() -> None:
    entries, accounting = batch_entries(as_batch(make_footprints()), EAST_GRID)

    assert by_pixel(entries["portion"]) == {45: [(100.0, 40.0)], 70: [(260.0, 46.0)]}
    assert by_pixel(entries["overlap"]) == {45: [(100.0, 40.0)], 70: [SQUARE]}
    assert accounting["portion"]["footprints"] == 2  # noqa: PLR2004


def test_block_layers_match_entries() -> None:
    entries, _ = batch_entries(as_batch(make_footprints()), GRID)

    layers = block_layers(entries["overlap"], BLOCK_SHAPE, "overlap", band_rows=3)

    assert list(layers) == pcc.OBM_STATS_METHOD_MEASURES["overlap"]
    assert all(layer.dtype == np.float32 for layer in layers.values())
    assert layers["count"].sum() == 13  # noqa: PLR2004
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


def test_block_layers_portion_has_no_perimeter_logs() -> None:
    entries, _ = batch_entries(as_batch(make_footprints()), GRID)

    layers = block_layers(entries["portion"], BLOCK_SHAPE, "portion")

    assert list(layers) == pcc.OBM_STATS_METHOD_MEASURES["portion"]
    assert "perimeter_logsum" not in layers
    np.testing.assert_allclose(layers["area_sum"][4, 4], 600.0, rtol=1e-4)
    np.testing.assert_allclose(layers["perimeter_sum"][6, 3], 24.0, rtol=1e-4)


def random_entries(rng: np.random.Generator, n: int) -> PixelEntries:
    return PixelEntries.build(
        rng.integers(0, 10 * 7, size=n),
        rng.integers(0, 3, size=n),
        rng.lognormal(4.0, 1.0, size=n),
        rng.lognormal(3.5, 0.5, size=n),
    )


@pytest.mark.parametrize("band_rows", [1, 3, 4, 10, 512])
def test_block_layers_do_not_depend_on_band_size(band_rows: int) -> None:
    expected = pixel_layers(random_entries(np.random.default_rng(7), 500), 10 * 7)

    layers = block_layers(
        random_entries(np.random.default_rng(7), 500), (10, 7), "overlap", band_rows
    )

    for measure_name, values in expected.items():
        np.testing.assert_allclose(
            layers[measure_name].ravel(), values.astype(np.float32), rtol=1e-6
        )


def test_block_layers_of_no_entries_are_zero() -> None:
    layers = block_layers(PixelEntries.concat([]), BLOCK_SHAPE, "portion")

    assert all(not layer.any() for layer in layers.values())


def test_pixel_entries_concat_joins_parts_in_order() -> None:
    rng = np.random.default_rng(3)
    first, second = random_entries(rng, 4), random_entries(rng, 2)

    joined = PixelEntries.concat([first, second])

    assert len(joined) == 6  # noqa: PLR2004
    np.testing.assert_array_equal(joined.pixel, np.r_[first.pixel, second.pixel])
    np.testing.assert_array_equal(joined.area, np.r_[first.area, second.area])


def write_quadkey(path: Path, footprints: gpd.GeoDataFrame) -> None:
    footprints.to_file(path, layer="building", driver="GPKG")


def test_iter_footprint_batches_reads_whole_file_in_batches(tmp_path: Path) -> None:
    path = tmp_path / "building.000000.gpkg"
    write_quadkey(path, make_footprints())

    batches = list(iter_footprint_batches(path, bbox=None, batch_size=4))

    assert [batch.geometry.size for batch in batches] == [4, 4, 2]
    geometry = np.concatenate([batch.geometry for batch in batches])
    assert shapely.equals(geometry, make_footprints().geometry.to_numpy()).all()
    np.testing.assert_array_equal(
        np.concatenate([batch.source_id for batch in batches]),
        make_footprints()["source_id"].to_numpy(),
    )
    assert sum(batch.is_member.sum() for batch in batches) == 1


def test_iter_footprint_batches_reads_bbox_through_rtree(tmp_path: Path) -> None:
    path = tmp_path / "building.000000.gpkg"
    write_quadkey(path, make_footprints())
    lon, lat = TO_DEGREES.transform(250.0, 550.0)

    batches = list(
        iter_footprint_batches(
            path, bbox=(lon - 0.0005, lat - 0.0005, lon + 0.0005, lat + 0.0005)
        )
    )

    # The five footprints around pixel 42, none of the others.
    assert sum(batch.geometry.size for batch in batches) == 5  # noqa: PLR2004


def test_iter_footprint_batches_rejects_other_crs(tmp_path: Path) -> None:
    path = tmp_path / "building.000000.gpkg"
    write_quadkey(path, make_footprints().to_crs(MODEL_CRS))

    with pytest.raises(ValueError, match="EPSG:4326"):
        list(iter_footprint_batches(path, bbox=None))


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


def test_stats_raster_path_validates_method_and_measure(tmp_path: Path) -> None:
    cov_data = CovariateData(tmp_path)

    path = cov_data.open_building_map_stats_raster_path(
        "40", "B-0001X-0001Y", "portion", "count"
    )

    assert path.parts[-6:] == (
        "open_building_map_stats",
        pcc.OBM_VERSION,
        "40m",
        "B-0001X-0001Y",
        "portion",
        "count.tif",
    )
    with pytest.raises(ValueError, match="Unknown method"):
        cov_data.open_building_map_stats_raster_path(
            "40", "B-0001X-0001Y", "bcb", "count"
        )
    with pytest.raises(ValueError, match="Unknown measure"):
        cov_data.open_building_map_stats_raster_path(
            "40", "B-0001X-0001Y", "portion", "perimeter_logsum"
        )


def test_save_block_layers_writes_each_layer_nan_off_land(tmp_path: Path) -> None:
    cov_data = CovariateData(tmp_path)
    template = rt.RasterArray(
        np.zeros((2, 2), dtype=np.float32),
        transform=Affine(40.0, 0.0, 0.0, 0.0, -40.0, 80.0),
        crs=MODEL_CRS,
        no_data_value=np.nan,
    )
    land = np.array([[True, True], [True, False]])
    count = np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32)
    layers = {"count": count, "area_sum": 10 * count}

    save_block_layers(
        cov_data, layers, land, template, "40", "B-0001X-0001Y", "portion"
    )

    assert layers == {}  # each layer is released once written
    for measure, scale in [("count", 1.0), ("area_sum", 10.0)]:
        saved = rt.load_raster(
            cov_data.open_building_map_stats_raster_path(
                "40", "B-0001X-0001Y", "portion", measure
            )
        )
        np.testing.assert_array_equal(
            saved.to_numpy(), scale * np.array([[1.0, 2.0], [3.0, np.nan]])
        )
        assert saved.transform == template.transform


def test_write_block_summary_writes_one_row_per_method(tmp_path: Path) -> None:
    cov_data = CovariateData(tmp_path)
    accounting = {
        "portion": Counter({"buildings": 3, "counted": 5}),
        "overlap": Counter({"buildings": 3, "counted": 4}),
    }

    summary = write_block_summary(cov_data, "40", "B-0001X-0001Y", accounting)

    saved = pd.read_parquet(
        cov_data.open_building_map_stats_summary_path("40", "B-0001X-0001Y")
    )
    pd.testing.assert_frame_equal(saved, summary)
    assert saved.to_dict("records") == [
        {
            "resolution": "40",
            "block_key": "B-0001X-0001Y",
            "method": "portion",
            "buildings": 3,
            "counted": 5,
        },
        {
            "resolution": "40",
            "block_key": "B-0001X-0001Y",
            "method": "overlap",
            "buildings": 3,
            "counted": 4,
        },
    ]


def test_list_obm_blocks_keeps_blocks_over_downloaded_tiles(tmp_path: Path) -> None:
    rcov_data = RawCovariateData(tmp_path)
    rcov_data.create_open_building_map_root()
    rcov_data.open_building_map_path("120203").touch()  # only the name is read
    west, south, east, north = quadkey_bounds("120203")
    model_frame = gpd.GeoDataFrame(
        {"block_key": ["B-far", "B-inside"]},
        geometry=[
            rectangle(-100.0, 40.0, 1000.0, 1000.0),
            rectangle((west + east) / 2, (south + north) / 2, 1000.0, 1000.0),
        ],
        crs="EPSG:4326",
    ).to_crs(MODEL_CRS)

    assert list_obm_blocks(rcov_data, model_frame) == ["B-inside"]
