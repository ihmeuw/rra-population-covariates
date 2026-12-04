from pathlib import Path

import geopandas as gpd  # type: ignore[import-untyped]
import numpy as np
import pytest
import rasterra as rt
import shapely  # type: ignore[import-untyped]
from affine import Affine  # type: ignore[import-untyped]

from rra_population_covariates import constants as pcc
from rra_population_covariates.data import CovariateData, RawCovariateData


def test_raw_covariate_data_paths(tmp_path: Path) -> None:
    rcov_data = RawCovariateData(tmp_path)
    obm = tmp_path / "open_building_map" / pcc.OBM_VERSION

    assert rcov_data.root == tmp_path
    assert rcov_data.overture == tmp_path / "overture" / "2025-04-23.0"
    assert rcov_data.open_building_map == obm
    assert rcov_data.open_building_map_path("120203") == obm / "building.120203.gpkg"
    assert rcov_data.open_building_map_reference_path("a.csv") == (
        obm / "reference" / "a.csv"
    )
    assert rcov_data.log_dir("step") == tmp_path / "logs" / "step"
    assert rcov_data.logs.is_dir()


def test_raw_covariate_data_lists_downloaded_files(tmp_path: Path) -> None:
    rcov_data = RawCovariateData(tmp_path)
    theme_dir = rcov_data.overture / "theme=base" / "type=water"
    theme_dir.mkdir(parents=True)
    (theme_dir / "part-0.parquet").touch()
    (theme_dir / "notes.txt").touch()
    rcov_data.create_open_building_map_root()
    for quadkey in ["120203", "031311"]:
        rcov_data.open_building_map_path(quadkey).touch()

    assert rcov_data.list_overture_paths("base", "water") == [
        theme_dir / "part-0.parquet"
    ]
    assert rcov_data.open_building_map_reference.is_dir()
    assert rcov_data.list_open_building_map_paths() == [
        rcov_data.open_building_map_path("031311"),
        rcov_data.open_building_map_path("120203"),
    ]


def test_load_obm_overriding_occupancies(tmp_path: Path) -> None:
    rcov_data = RawCovariateData(tmp_path)
    with pytest.raises(FileNotFoundError, match="pcrun extract open_building_map"):
        rcov_data.load_obm_overriding_occupancies()

    rcov_data.create_open_building_map_root()
    rcov_data.open_building_map_reference_path(
        pcc.OBM_OVERRIDING_OCCUPANCIES_FILE
    ).write_text("RES1, single family\nCOM , retail\n\n")

    assert rcov_data.load_obm_overriding_occupancies() == {"RES1", "COM"}


def test_covariate_data_paths(tmp_path: Path) -> None:
    cov_data = CovariateData(tmp_path)

    assert cov_data.logs.is_dir()
    assert cov_data.overture.is_dir()
    assert cov_data.log_dir("step") == tmp_path / "logs" / "step"
    assert cov_data.open_building_map_raster_path(
        "40", "B-0001X-0001Y", "residential", "density"
    ) == (
        tmp_path
        / "open_building_map"
        / pcc.OBM_VERSION
        / "40m"
        / "B-0001X-0001Y"
        / "residential_density.tif"
    )
    assert cov_data.overture_path("water", "lake") == (
        tmp_path / "overture" / "water" / "lake.parquet"
    )
    with pytest.raises(ValueError, match="Unknown measure"):
        cov_data.open_building_map_raster_path(
            "40", "B-0001X-0001Y", "residential", "height"
        )


def test_save_open_building_map_raster_round_trips(tmp_path: Path) -> None:
    cov_data = CovariateData(tmp_path)
    data = np.arange(4, dtype=np.float32).reshape(2, 2)
    raster = rt.RasterArray(
        data,
        transform=Affine(40.0, 0.0, 0.0, 0.0, -40.0, 80.0),
        crs="ESRI:54034",
        no_data_value=np.nan,
    )

    cov_data.save_open_building_map_raster(
        raster, "40", "B-0001X-0001Y", "residential", "density"
    )

    saved = rt.load_raster(
        cov_data.open_building_map_raster_path(
            "40", "B-0001X-0001Y", "residential", "density"
        )
    )
    np.testing.assert_array_equal(saved.to_numpy(), data)
    assert saved.transform == raster.transform


def test_save_overture_covariate_round_trips(tmp_path: Path) -> None:
    cov_data = CovariateData(tmp_path)
    gdf = gpd.GeoDataFrame(
        {"name": ["a", "b"]},
        geometry=[shapely.box(0, 0, 1, 1), shapely.box(2, 2, 3, 3)],
        crs="EPSG:4326",
    )

    cov_data.save_overture_covariate(gdf, "water", "lake")

    saved = gpd.read_parquet(cov_data.overture_path("water", "lake"))
    assert saved["name"].tolist() == ["a", "b"]
    assert saved.geometry.geom_equals(gdf.geometry).all()
