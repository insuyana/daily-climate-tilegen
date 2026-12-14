import numpy as np
import pandas as pd
import pytest
import xarray as xr

from tilemerge import merge as M
from tilemerge.geometry import plan
import geopandas as gpd
from shapely.geometry import box


def mk(lat0, lat1, lon0, lon1, ntime, noise=0.0, val=None):
    lat = np.arange(lat0, lat1 - 1e-9, -0.25) + noise
    lon = np.arange(lon0, lon1 + 1e-9, 0.25) + noise
    t = pd.date_range("2000-01-01", periods=ntime)
    la, lo = np.meshgrid(lat, lon, indexing="ij")
    base = (np.round(la) * 1000 + np.round(lo * 4)) if val is None else val
    return xr.Dataset({"v": (("time", "latitude", "longitude"), np.broadcast_to(base, (ntime, *la.shape)).astype("float32").copy())},
                      coords={"time": t, "latitude": lat, "longitude": lon})


def test_merge_noisy_coords_offset_time_gap():
    a = mk(0, -10, -80, -70, 5)                 # west part
    b = mk(0, -10, -70, -60, 8, noise=1e-7)     # east part, noisy coords, longer time
    out = M.merge([M.slice_box(M.snap(x), (-78, -8, -64, -2)) for x in (a, b)])
    assert out.latitude[0] > out.latitude[-1]
    assert out.longitude.min() == -78 and out.longitude.max() == -64
    assert out.sizes["time"] == 8
    assert bool(np.isnan(out.v.isel(time=7).sel(longitude=-78)).all())   # west source has no day 7
    assert not np.isnan(out.v.isel(time=0)).any()       # no hole across the seam


def test_overlap_first_wins():
    a, b = mk(0, -4, -80, -70, 3, val=1.0), mk(0, -4, -75, -65, 3, val=2.0)
    out = M.merge([a, b])
    assert float(out.v.sel(longitude=-72.0).isel(time=0, latitude=0)) == 1.0
    assert float(out.v.sel(longitude=-66.0).isel(time=0, latitude=0)) == 2.0


def test_plan_gap_and_ties():
    old = gpd.GeoDataFrame({"scene": ["a", "big", "b"]}, geometry=[box(0, 0, 5, 5), box(0, 0, 5, 5.0 + 5), box(5, 0, 8, 5)])
    new = gpd.GeoDataFrame({"scene": ["n", "g"], "minx": [0, 4], "miny": [0, 0], "maxx": [5, 12], "maxy": [5, 5]},
                           geometry=[box(0, 0, 5, 5), box(4, 0, 12, 5)])
    p = plan(new, old)
    assert p["n"]["sources"] == ["a"] and p["n"]["status"] == "migrate"
    assert p["g"]["gap"] > 0 and p["g"]["status"] == "skipped"


def test_gap_filled_with_nan_on_full_grid():
    a = mk(0, -4, -80, -75, 3, val=1.0)                      # covers west only
    bbox = (-80, -6, -70, 0)                                 # box extends east and south of a
    out = M.merge([M.slice_box(M.snap(a), bbox)], bbox=bbox)
    assert out.longitude.min() == -80 and out.longitude.max() == -70
    assert out.latitude.max() == 0 and out.latitude.min() == -6 and out.latitude[0] > out.latitude[-1]
    assert float(out.v.isel(time=0).sel(latitude=0, longitude=-80)) == 1.0
    assert bool(np.isnan(out.v.sel(longitude=-70)).all()) and bool(np.isnan(out.v.sel(latitude=-6)).all())
