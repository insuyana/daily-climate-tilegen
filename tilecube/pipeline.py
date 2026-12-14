"""Daily update of tile stores: plan (ledger) -> fetch -> standardize -> region-write, one ZarrPipeline per tile.

Downloads run in parallel (where the source allows it); writes to the store are serialized with a lock because two
dates in the same year share chunks. `run_pipelines` plans every tile first and asks each shared download once
(`_pedir_una_vez`), then runs the tiles.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import xarray as xr

import click

from .config import DatasetCfg
from .sources import SOURCES
from .sources.base import Granule, asset_to_dataarray
from .zarrstore import ZarrStore

log = logging.getLogger("tilecube.pipeline")


def daterange(start: dt.date, end: dt.date):
    """Yield every date from start to end, inclusive."""
    d = start
    while d <= end:
        yield d
        d += dt.timedelta(days=1)


@dataclass
class ZarrPlan:
    variables: list[str]
    start: dt.date
    end: dt.date
    missing: dict[str, list]     # variable -> dates to produce
    granules: list[Granule]

    @property
    def summary(self) -> str:
        days = (self.end - self.start).days + 1
        todo = sum(len(v) for v in self.missing.values())
        return (f"{len(self.variables)} variable(s) x {days} day(s): "
                f"{todo} day(s) to write, {len(self.granules)} granule(s) to fetch")


def clamp_dates(dcfg, start, end):
    """The dates a run may ask for: not after today - lag_days (or the dataset end), not before the dataset start."""
    last = dt.date.today() - dt.timedelta(days=dcfg.lag_days)
    if dcfg.end:
        last = min(last, dcfg.end)
    end = min(end or last, last)
    start = max(start or end, dcfg.start)
    if start > end:
        raise ValueError(f"empty date range after clamping: {start} > {end}")
    return start, end


def pending_days(led, dates, retry_missing=False):
    """Dates a run would request for one variable: not written, and not marked missing unless retry_missing.

    Args:
        led: ledger {"written": [...], "missing": [...]}, or None to ask for everything (overwrite).
    """
    if led is None:
        return list(dates)
    # `missing` = the source does not have it; --retry-missing asks again (the source caught up, or a wrong mark)
    skip = set(led["written"]) | (set() if retry_missing else set(led["missing"]))
    return [d for d in dates if str(d) not in skip]


class ZarrPipeline:
    def __init__(self, dcfg: DatasetCfg, store: ZarrStore, bbox, workdir, overwrite: bool = False,
                 workers: int = 6, keep_local: bool = False, retry_missing: bool = False):
        self.dcfg, self.store, self.tile = dcfg, store, store.tile
        self.bbox = tuple(bbox)
        self.overwrite, self.retry_missing = overwrite, retry_missing
        self.workers, self.keep_local = workers, keep_local
        self.source = SOURCES[dcfg.source](dcfg, Path(workdir) / "downloads" / dcfg.name)
        if hasattr(self.source, "area"):
            self.source.area = self.bbox
        self.crop = None  # optional da -> da; keeps only the pixels a tile owns
        self._wlock = threading.Lock()

    def _clip(self, da):
        return self.crop(da) if self.crop else da

    def _horizonte(self, variable: str) -> int:
        """Días que tienen que pasar antes de dar una ausencia por definitiva.

        Override por variable > valor del dataset > lag_days + 30. Ver el
        comentario de `missing_after_days` en config.py.
        """
        vcfg = self.dcfg.variables[variable]
        for valor in (getattr(vcfg, "missing_after_days", None),
                      self.dcfg.missing_after_days):
            if valor is not None:
                return valor
        return self.dcfg.lag_days + 30

    def _ausencias_definitivas(self, variable: str, dates) -> list:
        """De los días que la fuente no dio, los que ya se pueden dar por perdidos.

        Un día reciente que no está puede ser simplemente la fuente yendo
        atrasada. Anotarlo como definitivo lo congela: `plan()` lo saltea para
        siempre y no lo levanta ni cuando la fuente lo publica.
        """
        dates = list(dates)
        h = self._horizonte(variable)
        if h < 0:                       # la fuente viene tan atrasada que nada es definitivo
            firmes = []
        else:
            corte = dt.date.today() - dt.timedelta(days=h)
            firmes = [d for d in dates if d <= corte]
        provisorias = len(dates) - len(firmes)
        if provisorias:
            log.info("%s: %d día(s) sin publicar todavía, se vuelven a pedir en la "
                     "próxima corrida (horizonte %s)", variable, provisorias,
                     "ninguno: nunca se dan por definitivos" if h < 0 else f"{h} días")
        return firmes

    def clamp_dates(self, start, end):
        return clamp_dates(self.dcfg, start, end)

    def plan(self, variables=None, start=None, end=None) -> ZarrPlan:
        variables = list(variables) if variables else list(self.dcfg.variables)
        unknown = set(variables) - set(self.dcfg.variables)
        if unknown:
            raise ValueError(f"unknown variable(s) {unknown} — "
                             f"dataset has: {', '.join(self.dcfg.variables)}")
        start, end = self.clamp_dates(start, end)
        dates = list(daterange(start, end))
        missing, granules = {}, []
        for v in variables:
            pending = pending_days(None if self.overwrite else self.store.read_ledger(v), dates, self.retry_missing)
            missing[v] = pending
            if pending:
                granules += self.source.granules([v], pending)
        return ZarrPlan(variables, start, end, missing, granules)

    def run(self, plan: ZarrPlan) -> dict:
        t0 = time.time()
        stats = {"written": 0, "missing_at_source": 0, "errors": 0}
        errors: list[str] = []
        lock = threading.Lock()

        with self._wlock:
            if not self.store.exists():
                self._create_store(plan)
            else:
                # the store may predate a variable added to the YAML since
                self.store.ensure_variables(plan.variables)
            self.store.ensure_covers(plan.end)

        if getattr(self.source, "batch_scene", False):
            return self._run_batch(plan, t0, stats, errors)

        def process(granule: Granule):
            try:
                try:
                    assets = self.source.fetch(granule)
                except FileNotFoundError as exc:
                    self.store.update_ledger(
                        granule.variable,
                        missing=self._ausencias_definitivas(granule.variable,
                                                            granule.dates))
                    with lock:
                        stats["missing_at_source"] += len(granule.dates)
                    log.warning("not available at source: %s (%s)", granule.key, exc)
                    return
                written, das = [], []
                for asset in assets:
                    da = self._clip(asset_to_dataarray(asset, self.dcfg, self.bbox))
                    das.append(da.expand_dims(time=[np.datetime64(asset.date, "ns")]))
                    written.append(asset.date)
                if das:
                    batch = xr.concat(das, dim="time")
                    with self._wlock:
                        batch = self.store.align(batch)
                        self.store.write_batch(batch, granule.variable)
                fetched = {a.date for a in assets}
                self.store.update_ledger(
                    granule.variable, written=written,
                    missing=self._ausencias_definitivas(
                        granule.variable, set(granule.dates) - fetched))
                # con shared_downloads el archivo cubre TODAS las escenas: borrarlo
                # acá obligaría a la escena siguiente a volver a pedirlo al CDS,
                # que es justamente el costo que la ventana común viene a evitar.
                if not self.keep_local and not self.source.shared_downloads:
                    for p in {a.path for a in assets}:
                        p.unlink(missing_ok=True)
                with lock:
                    stats["written"] += len(written)
                log.info("done %s (%d day(s))", granule.key, len(written))
            except Exception as exc:
                with lock:
                    stats["errors"] += 1
                    errors.append(f"{granule.key}: {exc}")
                log.error("failed %s: %s", granule.key, exc)

        max_workers = self.workers if self.source.parallel_fetch else 1
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            list(ex.map(process, plan.granules))

        return self._summary(plan, t0, stats, errors)

    def _summary(self, plan, t0, stats, errors) -> dict:
        return {
            "dataset": self.dcfg.name, "tile": self.tile,
            "store": self.store.uri,
            "variables": plan.variables,
            "start": str(plan.start), "end": str(plan.end),
            "stats": stats, "errors": errors[:20],
            "duration_s": round(time.time() - t0, 1),
            "finished": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        }

    def _run_batch(self, plan: ZarrPlan, t0, stats, errors) -> dict:
        """One-file-per-day sources: download every day in parallel, then read all the
        days of a (variable, year) at once, clip to the scene and write them in one call
        (a year is one zarr time chunk, so it is rewritten once instead of once per day)."""
        missing: dict[str, list] = {}   # variable -> days the source does not have
        lock = threading.Lock()

        def get(g: Granule):
            try:
                return self.source.fetch(g)
            except FileNotFoundError as exc:
                with lock:
                    missing.setdefault(g.variable, []).extend(g.dates)
                log.warning("not available at source: %s (%s)", g.key, exc)
            except Exception as exc:
                with lock:
                    stats["errors"] += 1
                    errors.append(f"{g.key}: {exc}")
                log.error("failed %s: %s", g.key, exc)

        max_workers = self.workers if self.source.parallel_fetch else 1
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            fetched = list(ex.map(get, plan.granules))

        groups: dict[tuple, list] = {}
        for assets in fetched:
            for a in assets or ():
                groups.setdefault((a.variable, a.date.year), []).append(a)
        for (v, year), assets in sorted(groups.items()):
            try:
                das = [self._clip(asset_to_dataarray(a, self.dcfg, self.bbox))
                       .expand_dims(time=[np.datetime64(a.date, "ns")]) for a in assets]
                batch = self.store.align(xr.concat(das, dim="time"))
                self.store.write_batch(batch, v)
                self.store.update_ledger(v, written=[a.date for a in assets])
                stats["written"] += len(assets)
                log.info("done %s %d (%d day(s))", v, year, len(assets))
                if not self.keep_local and not self.source.shared_downloads:
                    for a in assets:
                        a.path.unlink(missing_ok=True)
            except Exception as exc:
                stats["errors"] += 1
                errors.append(f"{v} {year}: {exc}")
                log.error("failed %s %d: %s", v, year, exc)
        for v, days in missing.items():
            stats["missing_at_source"] += len(days)
            firm = self._ausencias_definitivas(v, days)
            if firm:
                self.store.update_ledger(v, missing=firm)
        return self._summary(plan, t0, stats, errors)

    def _create_store(self, plan: ZarrPlan):
        """Fetch one sample granule to learn the grid, then create the store."""
        sample = plan.granules[0]
        log.info("initializing store from %s ...", sample.key)
        assets = self.source.fetch(sample)
        template = self._clip(asset_to_dataarray(assets[0], self.dcfg, self.bbox))
        self.store.create(template)


def _pedir_una_vez(trabajos):
    """One request per (variable, month) for ALL tiles of the run, then each tile slices its part from the big file.

    Each tile takes its pending days from its own ledger, so a tile that is further behind would re-request the same
    month with more days: the source cache only reuses a file when the days needed are already inside. With
    `cds_fetch_area` the file is the same for every tile, so the days of all tiles are joined and asked up front.
    A CDS request can wait hours in the queue and the run has a time limit: the extra requests are what cut it.

    A failure here cuts nothing: the per-tile loop asks again and records the outcome in the ledger.
    """
    if not trabajos:
        return
    src = trabajos[0][0].source
    if not getattr(src, "shared_downloads", False):
        return
    dias = {}
    for _, pl in trabajos:
        for v, pendientes in pl.missing.items():
            if pendientes:
                dias.setdefault(v, set()).update(pendientes)
    granulos = [g for v in sorted(dias) for g in src.granules([v], sorted(dias[v]))]
    if not granulos:
        return
    click.echo(f"shared window: {len(granulos)} request(s) to the source for {len(trabajos)} tile(s)")

    def pedir(g):
        try:
            src.fetch(g)
        except FileNotFoundError:
            pass          # not published yet: each tile records it in its ledger
        except Exception as exc:                      # noqa: BLE001
            click.echo(f"  could not prefetch {g.key}: {exc}", err=True)

    n = getattr(trabajos[0][0], "workers", 1) if getattr(src, "parallel_fetch", False) else 1  # the CDS queue is serial
    with ThreadPoolExecutor(max_workers=n) as ex:
        list(ex.map(pedir, granulos))


def run_pipelines(pipelines, variables=None, start=None, end=None, keep_local=False) -> int:
    """Plan every pipeline first, request shared downloads once, then run each.

    Args:
        pipelines: one ZarrPipeline per tile; variables: restrict (default all); start, end: datetimes or None.
    Returns:
        number of errors.
    """
    failed = 0
    trabajos = []
    boxes = [p.bbox for p in pipelines]
    if boxes:  # one crop for every tile of the run
        union = (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))
        for p in pipelines:
            if hasattr(p.source, "crop"):
                p.source.crop = union
    if len(pipelines) > 1:  # a single tile: download and crop directly, store nothing
        for p in pipelines:
            p.source.share_between_scenes()
    for p in pipelines:
        pl = p.plan(variables or None, start.date() if start else None, end.date() if end else None)
        click.echo(f"[{p.tile}] {pl.summary}")
        trabajos.append((p, pl))
    try:
        _pedir_una_vez(trabajos)
        for p, pl in trabajos:
            if not pl.granules:
                click.echo(f"[{p.tile}] nothing to do")
                continue
            summary = p.run(pl)
            click.echo(json.dumps(summary, indent=2, default=str))
            failed += summary["stats"]["errors"]
    finally:
        if trabajos and not keep_local:
            trabajos[0][0].source.release()
    return failed
