"""ARCO source: mapping, CDS-key parsing and latitude order (the writer needs it descending)."""
import numpy as np
import pandas as pd
import pytest
import xarray as xr

from tilecube.sources import SOURCES
from tilecube.sources.arco import Era5ArcoGeoSource, Era5ArcoTimeSource, cds_key
from tilecube.sources.base import Granule


class _V:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Cfg:
    name = "era5"
    arco_geo_store = "memory://geo"
    arco_time_store = "memory://time"
    variables = {"tmax": _V(arco_variable="t2m", arco_statistic="max"),
                 "bad": _V(arco_variable="t2m", arco_statistic="median"),
                 "sd": _V(edh_variable="sd"),
                 "gust": _V(arco_variable="fg10", arco_statistic="max", arco_end_stamped=True)}


def test_registered_and_mapping(tmp_path):
    """Registered and mapping."""
    assert SOURCES["era5_arco_geo"] is Era5ArcoGeoSource and SOURCES["era5_arco_time"] is Era5ArcoTimeSource
    assert Era5ArcoGeoSource(_Cfg(), tmp_path)._hourly_url() == "memory://geo"
    assert Era5ArcoTimeSource(_Cfg(), tmp_path)._hourly_url() == "memory://time"
    s = Era5ArcoGeoSource(_Cfg(), tmp_path)
    assert s._mapping("tmax") == ("hourly", "t2m", "max")
    assert s._mapping("sd") is None              # no arco_variable -> skipped, not misread as EDH
    with pytest.raises(ValueError):
        s._mapping("bad")


def test_cds_key_ignores_commented_lines_and_last_wins(tmp_path, monkeypatch):
    """Cds key ignores commented lines and last wins."""
    rc = tmp_path / "rc"
    rc.write_text("url: u\n#key: old\nkey: first\nkey: last\n")
    monkeypatch.delenv("CDSAPI_KEY", raising=False)
    monkeypatch.setenv("CDSAPI_RC", str(rc))
    assert cds_key() == "last"
    monkeypatch.setenv("CDSAPI_KEY", "env")
    assert cds_key() == "env"


def test_read_hourly_returns_latitude_descending(tmp_path, monkeypatch):
    """Read hourly returns latitude descending."""
    t = pd.date_range("2020-01-01", periods=48, freq="h")
    ds = xr.Dataset({"t2m": (("time", "latitude", "longitude"), np.random.rand(48, 3, 2).astype("float32"))},
                    coords={"time": t, "latitude": [-6.0, -5.75, -5.5], "longitude": [-70.0, -69.75]})  # ascending, as in ARCO
    s = Era5ArcoGeoSource(_Cfg(), tmp_path)
    monkeypatch.setattr(s, "_open", lambda url: ds)
    out = s._read_hourly(Granule("k", "tmax", [pd.Timestamp("2020-01-01").date(), pd.Timestamp("2020-01-02").date()]), "t2m", "max")
    assert list(out.latitude.values) == [-5.5, -5.75, -6.0] and out.sizes["time"] == 2


def test_end_stamped_max_uses_01_to_00_window(tmp_path, monkeypatch):
    """End stamped max uses 01 to 00 window."""
    t = pd.date_range("2020-01-01", periods=48, freq="h")
    vals = np.zeros((48, 1, 1), dtype="float32"); vals[0] = 9; vals[24] = 5   # 00:00 D1 belongs to day D0 when end-stamped
    ds = xr.Dataset({"fg10": (("time", "latitude", "longitude"), vals)}, coords={"time": t, "latitude": [0.0], "longitude": [0.0]})
    s = Era5ArcoGeoSource(_Cfg(), tmp_path)
    monkeypatch.setattr(s, "_open", lambda url: ds)
    days = [pd.Timestamp("2020-01-01").date()]
    got = s._read_hourly(Granule("k", "gust", days), "fg10", "max")
    assert float(got.sel(time="2020-01-01").max()) == 5.0   # the 9 at 00:00 D0 is day D-1's; the 5 at 00:00 D1 closes D0
