"""Crop-on-save (HTTP and FTP sources), the parallel prefetch and the one-write-per-year path."""
import datetime as dt
import os
import threading
from types import SimpleNamespace

import numpy as np
import rasterio
import rioxarray  # noqa: F401
import xarray as xr
from rasterio.transform import from_origin

from tilegen import cli, runner
from tilecube.sources.base import asset_to_dataarray
from tilecube.sources import http_geotiff
from tilecube.sources.base import Granule
from tilecube.sources.ftp_geotiff import FtpGeotiffSource
from tilecube.sources.http_geotiff import HttpGeotiffSource

CFG = SimpleNamespace(name="chirts", nodata=-9999, variables={"tmax": SimpleNamespace(url="x/{year}{month}{day}.tif")})
D = dt.date(1984, 1, 2)
BOX = (-70.0, -20.0, -60.0, -10.0)


def write_global(dst):  # 0.5 deg grid, 360 x 180, value = column index
    data = np.tile(np.arange(720, dtype="float32"), (360, 1))
    with rasterio.open(dst, "w", driver="GTiff", width=720, height=360, count=1, dtype="float32",
                       crs="EPSG:4326", transform=from_origin(-180, 90, 0.5, 0.5)) as f:
        f.write(data, 1)


def make(cls, tmp_path, crop):
    class S(cls):
        calls = 0

        def _download(self, url, dst):
            S.calls += 1
            write_global(dst)
    s = S(CFG, tmp_path)
    s.crop = crop
    return s


def test_crop_keeps_the_same_pixels_and_deletes_the_global_file(tmp_path):
    for cls in (HttpGeotiffSource, FtpGeotiffSource):  # ftp inherits the crop from http
        wd = tmp_path / cls.__name__
        s = make(cls, wd, BOX)
        a = s.fetch(Granule("k", "tmax", [D]))[0]
        assert [p.name for p in wd.glob("*.tif")] == [a.path.name]   # global file is gone
        full = wd / "ref.tif"
        write_global(full)
        scene = (-68, -18, -62, -12)  # inside the box
        got = asset_to_dataarray(a, CFG, scene)
        want = asset_to_dataarray(SimpleNamespace(path=full), CFG, scene)
        xr.testing.assert_identical(got, want)
        assert got.sizes != xr.open_dataarray(full).sizes and a.path.stat().st_size < full.stat().st_size


def test_cache_name_depends_on_the_box(tmp_path):
    a = make(HttpGeotiffSource, tmp_path, BOX).fetch(Granule("k", "tmax", [D]))[0].path
    b = make(HttpGeotiffSource, tmp_path, (-80, -30, -50, 0)).fetch(Granule("k", "tmax", [D]))[0].path
    assert a != b


def test_release_removes_part_files(tmp_path):
    s = make(HttpGeotiffSource, tmp_path, None)
    (tmp_path / "x.tif.part").write_bytes(b"1")
    s.release()
    assert not list(tmp_path.glob("*.part"))


def test_prefetch_runs_in_parallel(tmp_path):
    class Slow(HttpGeotiffSource):
        threads = set()

        def _download(self, url, dst):
            Slow.threads.add(threading.get_ident())
            threading.Event().wait(0.05)
            dst.write_bytes(b"t")
    src = Slow(CFG, tmp_path)
    src.share_between_scenes()
    days = [D + dt.timedelta(days=i) for i in range(12)]
    cli._pedir_una_vez([(SimpleNamespace(source=src, workers=4), SimpleNamespace(missing={"tmax": days}))])
    assert len(Slow.threads) > 1
    src.release()


def test_sweep_removes_dead_runs_only(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(tmp_path))
    dead, live, legacy = (tmp_path / f"tilegen-{n}" for n in "abc")
    for d in (dead, live, legacy):
        d.mkdir()
    (dead / "pid").write_text("2147483646")
    (live / "pid").write_text(str(os.getpid()))
    runner.sweep_stale_tmp()
    assert not dead.exists() and live.exists() and legacy.exists()


def test_pipeline_end_to_end_two_scenes_two_years(tmp_path, monkeypatch):
    """Union crop + parallel prefetch + one write per (variable, year), ledger and cleanup."""
    from click.testing import CliRunner
    from tilegen import cli as cli_mod
    from tilecube.config import DatasetCfg, GlobalCfg, S3Cfg, VariableCfg, ZarrCfg
    from tilecube.sources import SOURCES

    absent = dt.date(1984, 1, 3)

    class Src(HttpGeotiffSource):
        def _download(self, url, dst):
            if f"{absent:%Y%m%d}" in url:
                raise FileNotFoundError(url)
            write_global(dst)
    cfg = DatasetCfg(name="chirts", version="v1", source="http_geotiff", start=dt.date(1983, 1, 1),
                     lag_days=0, nodata=-9999,
                     variables={"tmax": VariableCfg(url="x/{year}{month:02d}{day:02d}.tif", units="C")})
    gcfg = GlobalCfg(s3=S3Cfg(bucket="unused"), zarr=ZarrCfg(time_chunk=365, spatial_chunk=8))
    gcfg.runtime.workdir = tmp_path
    scenes = {"a": (-70, -20, -65, -15), "b": (-64, -14, -60, -10)}
    monkeypatch.setitem(SOURCES, "http_geotiff", Src)
    monkeypatch.setattr(cli_mod, "load_global", lambda _: gcfg)
    monkeypatch.setattr(cli_mod, "load_dataset", lambda *_: cfg)
    monkeypatch.setattr(cli_mod, "load_scenes", lambda _: {n: SimpleNamespace(bbox=b) for n, b in scenes.items()})
    monkeypatch.setattr(cli_mod, "_resolve_scenes",
                        lambda _, names: [(n, SimpleNamespace(bbox=scenes[n])) for n in names])
    seen = []
    orig = Src.fetch
    monkeypatch.setattr(Src, "fetch", lambda self, g: (seen.append(self.crop), orig(self, g))[1])
    r = CliRunner().invoke(cli_mod.cli, ["run", "-d", "chirts", "-x", "a", "-x", "b", "--local-only",
                                         "-s", "1983-12-30", "-e", "1984-01-05"], catch_exceptions=False)
    assert r.exit_code == 0, r.output
    assert set(seen) == {(-70, -20, -60, -10)}                      # union of both scenes
    out = tmp_path / "output/chirts/v1"
    for name, (x0, y0, x1, y1) in scenes.items():
        ds = xr.open_zarr(str(out / f"{name}.zarr"), consolidated=True)
        day = ds["tmax"].sel(time="1984-01-04").values
        assert np.nanmin(day) >= (x0 + 180) * 2 - 1 and np.nanmax(day) <= (x1 + 180) * 2  # column index = lon
        assert np.isnan(ds["tmax"].sel(time="1984-01-03").values).all()  # absent day
        assert not np.isnan(ds["tmax"].sel(time="1983-12-31").values).any()  # other year
        import json
        led = json.loads((out / f"_ledger/{name}/tmax.json").read_text())
        assert "1984-01-03" in led["missing"] and "1983-12-30" in led["written"] and len(led["written"]) == 6
    assert not list((tmp_path / "downloads/chirts").glob("*"))      # nothing left behind
