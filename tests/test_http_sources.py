"""HTTP/FTP GeoTIFF sources: crop on save, and one download per file shared by every tile of the run."""
import datetime as dt
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
import rioxarray  # noqa: F401
import xarray as xr
from rasterio.transform import from_origin

from tilecube.sources import http_geotiff
from tilecube.sources.base import Granule, asset_to_dataarray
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
    """Crop keeps the same pixels and deletes the global file."""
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
    """Cache name depends on the box."""
    a = make(HttpGeotiffSource, tmp_path, BOX).fetch(Granule("k", "tmax", [D]))[0].path
    b = make(HttpGeotiffSource, tmp_path, (-80, -30, -50, 0)).fetch(Granule("k", "tmax", [D]))[0].path
    assert a != b


def test_release_removes_part_files(tmp_path):
    """Release removes part files."""
    s = make(HttpGeotiffSource, tmp_path, None)
    (tmp_path / "x.tif.part").write_bytes(b"1")
    s.release()
    assert not list(tmp_path.glob("*.part"))


SHARED_CFG = SimpleNamespace(name="chirps", variables={"precip": SimpleNamespace(url="http://x/{year}-{month}-{day}.tif")})
D1, D2 = dt.date(2026, 10, 8), dt.date(2026, 10, 9)


class FakeSource(HttpGeotiffSource):
    calls: list = []
    absent: set = set()

    def _download(self, url, dst):
        FakeSource.calls.append(url)
        if any(a in url for a in FakeSource.absent):
            raise FileNotFoundError(url)
        dst.write_bytes(b"tif")


@pytest.fixture(autouse=True)
def clean():
    FakeSource.calls, FakeSource.absent = [], set()
    http_geotiff._shared_files.clear()
    http_geotiff._failed.clear()
    yield
    http_geotiff._shared_files.clear()
    http_geotiff._failed.clear()


def tile_source(tmp_path, shared=True):
    s = FakeSource(SHARED_CFG, tmp_path)  # every tile has its own instance, all on the same dir
    if shared:
        s.share_between_scenes()
    return s


def test_second_scene_reads_the_file_from_disk(tmp_path):
    """Second scene reads the file from disk."""
    a, b = tile_source(tmp_path), tile_source(tmp_path)
    g = Granule("chirps:precip:2026-10-09", "precip", [D2])
    assert a.fetch(g)[0].path == b.fetch(g)[0].path
    assert len(FakeSource.calls) == 1


def test_release_deletes_what_was_kept(tmp_path):
    """Release deletes what was kept."""
    s = tile_source(tmp_path)
    path = s.fetch(Granule("k", "precip", [D2]))[0].path
    assert path.exists()
    s.release()
    assert not path.exists() and not http_geotiff._shared_files


def test_a_missing_file_is_asked_once_and_every_scene_still_sees_it_missing(tmp_path):
    """A missing file is asked once and every scene still sees it missing."""
    FakeSource.absent = {"2026-10-9"}
    g = Granule("k", "precip", [D2])
    for _ in range(3):
        with pytest.raises(FileNotFoundError):
            tile_source(tmp_path).fetch(g)
    assert len(FakeSource.calls) == 1


def test_a_failed_download_is_not_retried_by_the_next_scene(tmp_path, monkeypatch):
    """A failed download is not retried by the next scene."""
    def boom(self, url, dst):
        FakeSource.calls.append(url)
        raise RuntimeError("429")
    monkeypatch.setattr(FakeSource, "_download", boom)
    g = Granule("k", "precip", [D2])
    for _ in range(3):
        with pytest.raises(RuntimeError):
            tile_source(tmp_path).fetch(g)
    assert len(FakeSource.calls) == 1


def test_single_scene_keeps_nothing_and_remembers_nothing(tmp_path):
    """Single scene keeps nothing and remembers nothing."""
    s = tile_source(tmp_path, shared=False)
    assert s.shared_downloads is False
    s.fetch(Granule("k", "precip", [D2]))
    assert not http_geotiff._shared_files


def test_retry_after_header():
    """Retry after header."""
    r = SimpleNamespace(headers={"Retry-After": "12"})
    assert http_geotiff._retry_after(r) == 12
    assert http_geotiff._retry_after(SimpleNamespace(headers={})) == 60
    assert http_geotiff._retry_after(SimpleNamespace(headers={"Retry-After": "9999"})) == 300
