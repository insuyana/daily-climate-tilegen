import numpy as np
import pandas as pd
import pytest
import xarray as xr

from tilecube import catalog, config as C, ingest, tune
from tilecube.retrieve import Cube, MissingCoverage
from tilecube.scheme import Scheme

SCH = Scheme(15, (-119, 3))
GRIDS = {"era5": (0.25, 0.0), "era5-land": (0.1, 0.0), "cpc": (0.5, 0.5), "chirps": (0.05, 0.5)}  # res, centre offset in pixels


def centres(res, frac, lo, hi):
    return np.round((np.arange(int(lo / res) - 2, int(hi / res) + 3) + frac) * res, 4)


@pytest.mark.parametrize("name", GRIDS)
def test_every_pixel_belongs_to_exactly_one_tile_with_uniform_counts(name):
    """Every pixel belongs to exactly one tile with uniform counts."""
    res, frac = GRIDS[name]
    seen = []
    for ix in range(-3, 3):
        for iy in range(-3, 3):
            lat, lon = SCH.lattice(ix, iy, res, frac, frac)
            assert lat.size == lon.size == round(15 / res)  # centres exactly on an edge still give deg/res pixels
            assert (np.diff(lat) < 0).all()
            seen += [(la, lo) for la in lat[:1] for lo in lon]
    lon_all = np.concatenate([SCH.lattice(ix, 0, res, frac, frac)[1] for ix in range(-3, 3)])
    assert len(set(lon_all)) == lon_all.size and np.allclose(np.diff(lon_all), res)  # contiguous, no duplicates


def test_ownership_matches_lattice_for_centres_on_edges():
    """Ownership matches lattice for centres on edges."""
    c = centres(0.25, 0.0, -125, -100)  # -119.0 and -104.0 are centres on edges
    assert list(SCH.idx([-119.0, -104.0, -104.25], 0)) == [0, 1, 0]  # edge belongs to the east tile
    assert set(SCH.idx(c, 0)) == {-1, 0, 1}


def test_names_round_trip_and_point_on_corner():
    """Names round trip and point on corner."""
    t = SCH.name(0, 0)
    assert t == "N03_W119_15deg" and SCH.parse(t) == (0, 0)
    assert SCH.name(*SCH.parse("S12_W074_15deg")) == "S12_W074_15deg"
    assert SCH.tile_at(-104, 18) == SCH.name(1, 1)  # corner point: east and north tile
    assert SCH.tile_at(-70, -12.0001) == "S27_W074_15deg"
    with pytest.raises(ValueError):
        SCH.parse("N03_W119_10deg")


def test_bbox_tiles_edges_longitudes_and_errors():
    """Bbox tiles edges longitudes and errors."""
    assert SCH.tiles_for_bbox(-118, 4, -105, 17) == [SCH.name(0, 0)]
    assert len(SCH.tiles_for_bbox(-118, 4, -104, 17)) == 2  # east edge on a tile edge reaches the next tile
    assert SCH.tiles_for_bbox(-70, 5, -70, 5) == [SCH.tile_at(-70, 5)]
    assert SCH.tiles_for_bbox(290, 5, 291, 6) == SCH.tiles_for_bbox(-70, 5, -69, 6)  # 0-360 input
    with pytest.raises(ValueError, match="antimeridian"):
        SCH.tiles_for_bbox(170, 0, -170, 10)
    with pytest.raises(ValueError):
        SCH.tiles_for_bbox(-70, 10, -60, 5)


def test_chunk_rule_flags_chunks_that_do_not_divide_the_tile():
    """Chunk rule flags chunks that do not divide the tile."""
    cfg = C.settings()
    assert tune.check_chunks(cfg, 15) == []
    assert tune.check_chunks({**cfg, "chunk_px_per_deg": 7}, 15)  # chunk 105 does not divide 150 px (ERA5-Land)


def test_to_lattice_keeps_owned_pixels_and_pads_with_nan():
    """To lattice keeps owned pixels and pads with nan."""
    lat = np.round(np.arange(20.25, -10, -0.5), 4)  # CPC-like, noisy coords below
    lon = np.round(np.arange(-125.25, -95, 0.5), 4) + 1e-7
    da = xr.DataArray(np.ones((lat.size, lon.size), "float32"), dims=("latitude", "longitude"), coords={"latitude": lat, "longitude": lon})
    out = ingest.to_lattice(da, SCH, 0, 0, 0.5)  # tile lon -119..-104, lat 3..18
    assert out.shape == (30, 30)
    assert out.latitude.values[0] == 17.75 and out.longitude.values[0] == -118.75
    assert float(out.sum()) == 30 * 30  # fully covered here
    part = ingest.to_lattice(da.isel(longitude=slice(0, 40)), SCH, 0, 0, 0.5)
    assert part.shape == (30, 30) and 0 < float(part.sum()) < 900  # missing source pixels become NaN


@pytest.fixture
def cube(tmp_path):
    """CPC-like data over lon -125..-95 (tiles W134 and W119 and W104 pieces) written as local tiles."""
    lat = np.round(np.arange(19.75, 2.9, -0.5), 4)
    lon = np.round(np.arange(-124.75, -90, 0.5), 4)
    t = pd.date_range("2020-01-01", periods=4)
    rng = np.random.default_rng(0)
    src = xr.Dataset({"tmax": (("time", "latitude", "longitude"), rng.random((4, lat.size, lon.size)).astype("float32"))},
                     coords={"time": t, "latitude": lat, "longitude": lon})
    root = str(tmp_path / "cubes")
    for ix in (-1, 0, 1):
        tile = SCH.name(ix, 0)
        ds = ingest.to_lattice(src, SCH, ix, 0, 0.5)
        ds.to_zarr(f"{root}/cpc/v1.0/{tile}.zarr", consolidated=True)
        catalog.register(root, dict(dataset="cpc", version="v1.0", tile=tile, storage_uri=f"{root}/cpc/v1.0/{tile}.zarr",
                                    variables=["tmax"], time_start=None, time_end=None, native_crs="EPSG:4326",
                                    grid_type="regular", resolution=0.5, status="available"))
    return Cube(root), src


def test_bbox_across_tiles_equals_source_slice_and_stays_lazy(cube):
    """Bbox across tiles equals source slice and stays lazy."""
    c, src = cube
    out = c.open_bbox("cpc", -112.0, 5.0, -100.25, 12.0, variables=["tmax"], time=slice("2020-01-02", "2020-01-03"))
    want = src.sel(longitude=slice(-112.0, -100.25), latitude=slice(12.0, 5.0), time=slice("2020-01-02", "2020-01-03"))
    assert out.tmax.chunks is not None  # dask backed
    xr.testing.assert_equal(out.tmax.load(), want.tmax)
    assert len(out.attrs["tiles"]) == 2 and out.attrs["missing_tiles"] == []


def test_missing_tiles_raise_or_are_reported(cube):
    """Missing tiles raise or are reported."""
    c, _ = cube
    with pytest.raises(MissingCoverage) as e:
        c.open_bbox("cpc", -112, 5, -80, 12)  # reaches W074-ish tiles that are not registered
    assert e.value.tiles
    part = c.open_bbox("cpc", -112, 5, -80, 12, allow_partial=True)
    assert part.attrs["missing_tiles"]
    with pytest.raises(ValueError, match="unknown dataset"):
        c.open_bbox("nope", 0, 0, 1, 1)


def test_points_nearest_pixel_in_input_order_and_outside_coverage(cube):
    """Points nearest pixel in input order and outside coverage."""
    c, src = cube
    lons, lats = [-100.1, -118.9, -110.0], [5.2, 17.7, 10.1]  # three different tiles/orders
    out = c.open_point("cpc", lons, lats, ["tmax"])
    for i, (x, y) in enumerate(zip(lons, lats)):
        want = src.tmax.sel(longitude=x, latitude=y, method="nearest")
        np.testing.assert_array_equal(out.tmax.isel(point=i).values, want.values)
    assert c.locate(-100.1, 5.2, "cpc")["available"]
    with pytest.raises(MissingCoverage):
        c.open_point("cpc", [-60.0], [-30.0])


def test_init_tiles_skip_ocean_only_unless_dataset_asks():
    """Init tiles skip ocean only unless dataset asks."""
    from tilecube import config as C, ingest
    cfg = C.settings(); sch = C.scheme(cfg)
    cpc, era5 = ingest.init_tiles(cfg, sch, "cpc"), ingest.init_tiles(cfg, sch, "era5")
    assert len(cpc) == 23 and len(era5) == 31 and "N03_W179_15deg" in era5 and "N03_W179_15deg" not in cpc
