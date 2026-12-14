"""Daily pipeline: when a gap at the source is final, one shared request per file for all tiles, and a two-tile run end to end."""
import datetime as dt
import json
import threading
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
import xarray as xr
from rasterio.transform import from_origin

from tilecube.config import DatasetCfg, VariableCfg
from tilecube.pipeline import ZarrPipeline, _pedir_una_vez, run_pipelines
from tilecube.sources import SOURCES
from tilecube.sources.http_geotiff import HttpGeotiffSource
from tilecube.zarrstore import ZarrStore

HOY = dt.date.today()


def _dcfg(**kw):
    base = dict(name="x", version="v1", source="cpc_psl", start=dt.date(2020, 1, 1),
                lag_days=6, variables={"a": VariableCfg(), "b": VariableCfg()})
    base.update(kw)
    return DatasetCfg(**base)


def _pipe(dcfg, **kw):
    """ZarrPipeline sin tocar S3 ni la fuente: sólo se ejercita la política."""
    p = object.__new__(ZarrPipeline)
    p.dcfg = dcfg
    p.overwrite = kw.get("overwrite", False)
    p.retry_missing = kw.get("retry_missing", False)
    return p


# ---------------------------------------------------------------- horizonte
def test_por_defecto_el_horizonte_sale_del_lag_de_la_fuente():
    """Por defecto el horizonte sale del lag de la fuente."""
    p = _pipe(_dcfg(lag_days=6))
    assert p._horizonte("a") == 36          # lag_days + 30


def test_el_dataset_puede_fijar_su_propio_horizonte():
    """El dataset puede fijar su propio horizonte."""
    p = _pipe(_dcfg(missing_after_days=120))
    assert p._horizonte("a") == 120


def test_una_variable_puede_pisar_el_horizonte_del_dataset():
    # el caso swvl1: el dataset habla del CDS (lag 6), pero la variable sale
    # por un mirror que actualiza una vez por mes
    """Una variable puede pisar el horizonte del dataset."""
    dcfg = _dcfg(missing_after_days=40,
                 variables={"a": VariableCfg(missing_after_days=150),
                            "b": VariableCfg()})
    p = _pipe(dcfg)
    assert p._horizonte("a") == 150
    assert p._horizonte("b") == 40


# ------------------------------------------------- qué se anota y qué no
def test_un_dia_reciente_no_se_da_por_perdido():
    """Un dia reciente no se da por perdido."""
    p = _pipe(_dcfg(missing_after_days=30))
    ayer = HOY - dt.timedelta(days=1)
    assert p._ausencias_definitivas("a", [ayer]) == []


def test_un_dia_viejo_si_se_anota_como_definitivo():
    """Un dia viejo si se anota como definitivo."""
    p = _pipe(_dcfg(missing_after_days=30))
    viejo = HOY - dt.timedelta(days=400)
    assert p._ausencias_definitivas("a", [viejo]) == [viejo]


def test_en_el_mismo_pedido_se_separan_los_viejos_de_los_recientes():
    """En el mismo pedido se separan los viejos de los recientes."""
    p = _pipe(_dcfg(missing_after_days=30))
    viejo, reciente = HOY - dt.timedelta(days=90), HOY - dt.timedelta(days=3)
    assert p._ausencias_definitivas("a", [viejo, reciente]) == [viejo]


def test_el_borde_del_horizonte_cuenta_como_definitivo():
    """El borde del horizonte cuenta como definitivo."""
    p = _pipe(_dcfg(missing_after_days=30))
    borde = HOY - dt.timedelta(days=30)
    assert p._ausencias_definitivas("a", [borde]) == [borde]


def test_horizonte_negativo_nunca_da_nada_por_perdido():
    # el caso cfs: la fuente viene 16 meses atrasada, ningún horizonte razonable
    # alcanza, así que se re-pregunta siempre (un 404 barato por granule)
    """Horizonte negativo nunca da nada por perdido."""
    p = _pipe(_dcfg(missing_after_days=-1))
    viejisimo = dt.date(2015, 1, 1)
    assert p._ausencias_definitivas("a", [viejisimo]) == []


def test_el_swvl1_real_no_se_hubiera_congelado():
    """Regresión del caso concreto: el 2026-08-27 el cron pidió 2026-07-01."""
    dcfg = _dcfg(lag_days=6, variables={"swvl1": VariableCfg(missing_after_days=150)})
    p = _pipe(dcfg)
    hace57 = HOY - dt.timedelta(days=57)
    assert p._ausencias_definitivas("swvl1", [hace57]) == []


# ------------------------------------------------------------ retry-missing
class _LedgerStore:
    def __init__(self, led):
        self._led = led

    def read_ledger(self, v):
        return self._led


def _plan_dates(retry, led):
    """Los días que plan() consideraría pendientes, con y sin --retry-missing."""
    dcfg = _dcfg(start=dt.date(2024, 1, 1), lag_days=0,
                 variables={"a": VariableCfg()})
    p = _pipe(dcfg, retry_missing=retry)
    p.store = _LedgerStore(led)
    p.source = type("S", (), {"granules": staticmethod(lambda vs, ds: list(ds))})()
    plan = ZarrPipeline.plan(p, ["a"], dt.date(2024, 1, 1), dt.date(2024, 1, 5))
    return [str(d) for d in plan.missing["a"]]


def test_sin_retry_missing_lo_marcado_se_saltea():
    """Sin retry missing lo marcado se saltea."""
    led = {"written": ["2024-01-01"], "missing": ["2024-01-02", "2024-01-03"]}
    assert _plan_dates(False, led) == ["2024-01-04", "2024-01-05"]


def test_con_retry_missing_se_vuelve_a_pedir_lo_marcado():
    """Con retry missing se vuelve a pedir lo marcado."""
    led = {"written": ["2024-01-01"], "missing": ["2024-01-02", "2024-01-03"]}
    assert _plan_dates(True, led) == ["2024-01-02", "2024-01-03",
                                      "2024-01-04", "2024-01-05"]


def test_retry_missing_no_vuelve_a_bajar_lo_ya_escrito():
    """La diferencia con --overwrite: lo escrito se respeta."""
    led = {"written": ["2024-01-01", "2024-01-04"], "missing": ["2024-01-02"]}
    assert "2024-01-01" not in _plan_dates(True, led)
    assert "2024-01-04" not in _plan_dates(True, led)


# --- one request per month for the whole run: _pedir_una_vez ---------------------------

class _PlanFalso:
    def __init__(self, missing):
        self.missing = missing


class _TuboFalso:
    def __init__(self, src, scene):
        self.source = src
        self.scene = scene


class _SourceFalso:
    """Cuenta los pedidos: lo que importa es cuántos, y con qué días."""
    shared_downloads = True

    def __init__(self):
        self.pedidos = []

    def granules(self, variables, dates):
        from tilecube.sources.era5 import Era5CdsSource
        return Era5CdsSource.granules(self, variables, dates)

    cfg = type("c", (), {"name": "era5"})()

    def fetch(self, granule):
        self.pedidos.append((granule.variable, granule.dates))


def _dias(*n):
    return [dt.date(2026, 10, d) for d in n]


def test_los_dias_de_todas_las_escenas_se_piden_de_una_sola_vez():
    """Dos escenas con distinto atraso tienen que dar UN pedido, no dos."""
    from tilecube.pipeline import _pedir_una_vez

    src = _SourceFalso()
    trabajos = [
        (_TuboFalso(src, "mexico_norte"), _PlanFalso({"snowc_mean": _dias(1, 2)})),
        (_TuboFalso(src, "mexico_sur"), _PlanFalso({"snowc_mean": _dias(1, 2, 3, 4, 5, 6, 7, 8)})),
    ]
    _pedir_una_vez(trabajos)

    assert len(src.pedidos) == 1
    variable, dias = src.pedidos[0]
    assert variable == "snowc_mean"
    assert dias == _dias(1, 2, 3, 4, 5, 6, 7, 8)


def test_sin_ventana_compartida_no_se_adelanta_nada():
    """Sin cds_fetch_area cada escena baja su propia ventana: no hay nada que juntar."""
    from tilecube.pipeline import _pedir_una_vez

    src = _SourceFalso()
    src.shared_downloads = False
    _pedir_una_vez([(_TuboFalso(src, "peru"), _PlanFalso({"snowc_mean": _dias(1)}))])
    assert src.pedidos == []


def test_prefetch_runs_in_parallel(tmp_path):
    """Prefetch runs in parallel."""
    class Slow(HttpGeotiffSource):
        threads = set()

        def _download(self, url, dst):
            Slow.threads.add(threading.get_ident())
            threading.Event().wait(0.05)
            dst.write_bytes(b"t")
    src = Slow(SimpleNamespace(name="chirts", variables={"tmax": SimpleNamespace(url="x/{year}{month}{day}.tif")}), tmp_path)
    src.share_between_scenes()
    days = [dt.date(1984, 1, 2) + dt.timedelta(days=i) for i in range(12)]
    _pedir_una_vez([(SimpleNamespace(source=src, workers=4), SimpleNamespace(missing={"tmax": days}))])
    assert len(Slow.threads) > 1
    src.release()


def test_prefetch_asks_once_per_file_for_all_tiles(tmp_path):
    """Five tiles with the same pending days make one download per day, not five."""
    calls = []

    class Fake(HttpGeotiffSource):
        def _download(self, url, dst):
            calls.append(url)
            dst.write_bytes(b"tif")
    cfg = SimpleNamespace(name="chirps", variables={"precip": SimpleNamespace(url="http://x/{year}-{month}-{day}.tif")})
    days = [dt.date(2026, 10, 8), dt.date(2026, 10, 9)]
    trabajos = []
    for _ in range(5):
        src = Fake(cfg, tmp_path)
        src.share_between_scenes()
        trabajos.append((SimpleNamespace(source=src), SimpleNamespace(missing={"precip": days})))
    _pedir_una_vez(trabajos)
    assert len(calls) == 2
    trabajos[0][0].source.release()


def _write_global(dst):
    """A 0.5 degree global GeoTIFF whose value is the column index."""
    data = np.tile(np.arange(720, dtype="float32"), (360, 1))
    with rasterio.open(dst, "w", driver="GTiff", width=720, height=360, count=1, dtype="float32", crs="EPSG:4326",
                       transform=from_origin(-180, 90, 0.5, 0.5)) as f:
        f.write(data, 1)


def test_two_tiles_one_download_per_day_each_tile_slices_its_box(tmp_path, monkeypatch):
    """One global file per day is requested once, cropped to the union box, and each tile keeps only its own pixels."""
    absent, calls, crops = dt.date(1984, 1, 3), [], []

    class Src(HttpGeotiffSource):
        def _download(self, url, dst):
            calls.append(url)
            if f"{absent:%Y%m%d}" in url:
                raise FileNotFoundError(url)
            _write_global(dst)

        def fetch(self, granule):
            crops.append(self.crop)
            return super().fetch(granule)
    dcfg = DatasetCfg(name="chirts", version="v1", source="http_geotiff", start=dt.date(1983, 1, 1), nodata=-9999,
                      variables={"tmax": VariableCfg(url="x/{year}{month:02d}{day:02d}.tif", units="C")})
    monkeypatch.setitem(SOURCES, "http_geotiff", Src)
    boxes = {"a": (-70, -20, -65, -15), "b": (-64, -14, -60, -10)}
    pipes = [ZarrPipeline(dcfg, ZarrStore(dcfg, t, str(tmp_path / "cube"), 365, 8), b, tmp_path / "work")
             for t, b in boxes.items()]
    assert run_pipelines(pipes, None, dt.datetime(1983, 12, 30), dt.datetime(1984, 1, 5)) == 0
    assert len(calls) == 7                                         # 7 days, not 7 x 2 tiles
    assert set(crops) == {(-70, -20, -60, -10)}                    # union of both boxes
    for t, (x0, y0, x1, y1) in boxes.items():
        ds = xr.open_zarr(str(tmp_path / f"cube/chirts/v1/{t}.zarr"), consolidated=True)
        day = ds["tmax"].sel(time="1984-01-04").values
        assert np.nanmin(day) >= (x0 + 180) * 2 - 1 and np.nanmax(day) <= (x1 + 180) * 2  # column index = lon
        assert np.isnan(ds["tmax"].sel(time="1984-01-03").values).all()                    # absent day
        led = json.loads((tmp_path / f"cube/chirts/v1/_ledger/{t}/tmax.json").read_text())
        assert "1984-01-03" in led["missing"] and len(led["written"]) == 6
    assert not list((tmp_path / "work/downloads/chirts").glob("*"))  # nothing left behind
