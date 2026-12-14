"""Fill tiles: daily update (one ZarrPipeline per tile) and backfill from the existing scene stores."""
from __future__ import annotations

import logging
import os
import random
import warnings

import numpy as np
import pandas as pd
import xarray as xr
from shapely.geometry import box

from . import catalog, config as C, zarrstore as zs
from .config import load_dataset
from .pipeline import ZarrPipeline
from .zarrstore import ZarrStore

log = logging.getLogger("tilecube.ingest")
warnings.filterwarnings("ignore", message="Increasing number of chunks")  # integer-index slicing of the scene stores


def snap(da):
    # float noise in coords (CHIRTS v1.0: 1.024999) would break the ownership test and exact reindexing
    return da.assign_coords(latitude=da.latitude.round(4), longitude=da.longitude.round(4))


def owned(da, sch, ix, iy):
    """Keep only the pixels whose centre the tile owns (half-open box, integer index test)."""
    da = snap(da)
    return da.isel(longitude=np.flatnonzero(sch.idx(da.longitude.values, 0) == ix),
                   latitude=np.flatnonzero(sch.idx(da.latitude.values, 1) == iy))


def _frac(v, res):
    f = round((float(v) / res) % 1, 3)
    return 0.0 if f == 1.0 else f


def to_lattice(da, sch, ix, iy, res):
    """Owned pixels, padded with NaN to the tile's full lattice so every tile has deg/res pixels per side."""
    da = snap(da)
    lat, lon = sch.lattice(ix, iy, res, _frac(da.longitude.values[0], res), _frac(da.latitude.values[0], res))
    return owned(da, sch, ix, iy).reindex(latitude=lat, longitude=lon)


def tile_store(cfg, sch, dcfg, tile, root) -> ZarrStore:
    """The store of one tile, chunked by conf/storage.yml."""
    return ZarrStore(dcfg, tile, root, cfg["time_chunk"], cfg["chunk_px_per_deg"] * sch.deg)


def tile_pipeline(cfg, sch, dataset, tile, root, fetch_area=None, source=None, workers=None, overwrite=False):
    """A ZarrPipeline for one tile, its crop keeping the pixels the tile owns."""
    dcfg = load_dataset(dataset)
    if source:
        dcfg.source = source
    if dcfg.cds_fetch_area and fetch_area:
        dcfg.cds_fetch_area = list(fetch_area)  # one CDS window that covers every registered tile
    ix, iy = sch.parse(tile)
    p = ZarrPipeline(dcfg, tile_store(cfg, sch, dcfg, tile, root), sch.bounds(ix, iy), os.environ.get("TILEGEN_WORKDIR", ".work"),
                     overwrite=overwrite, workers=workers or cfg["workers"], keep_local=cfg["keep_local"])
    res = C.datasets()[dataset]["res"]
    p.crop = lambda da: to_lattice(da, sch, ix, iy, res)
    return p


def registered(root, dcfg, tiles=None) -> list[str]:
    """Tiles registered as available for a dataset.

    Args:
        root: cube root; dcfg: dataset config; tiles: optional subset of names.
    Returns:
        list of tile names.
    """
    reg = catalog.read_registry(root, dcfg.name, dcfg.version)
    names = list(reg[reg.status == "available"].tile)
    return [t for t in names if tiles is None or t in tiles]


def _scene_base(cfg, dsc, dcfg) -> str:
    prefix = dsc.get("scenes_prefix", cfg["scenes_prefix"])
    return f"s3://{cfg['bucket']}/{prefix + '/' if prefix else ''}{dcfg.name}/{dcfg.version}"


def backfill_tile(cfg, sch, dataset, tile, root, execute=False, resume=False, sample=5) -> dict:
    """Build one tile from the scene stores that reach it, then validate and register it.

    Args:
        cfg, sch: settings and Scheme; dataset: dataset key; tile: tile name; root: cube root.
        execute: write; False is a dry run. resume: continue into an existing store.
        sample: random days compared with the primary scene store.
    Returns:
        dict: tile, status (dry-run, available, skipped), scenes, shape, uri.
    """
    dcfg, dsc = load_dataset(dataset), C.datasets()[dataset]
    res, base = dsc["res"], _scene_base(cfg, dsc, dcfg)
    ix, iy = sch.parse(tile)
    tbox = box(*sch.bounds(ix, iy))
    # biggest overlap first: it is the primary source, the others only fill what it lacks
    cand = sorted(((r.geometry.intersection(tbox).area, r.scene) for r in catalog.boxes(cfg).itertuples()), reverse=True)
    scenes = [s for a, s in cand if a > 0 and zs.exists(f"{base}/{s}.zarr/.zgroup")]
    if not scenes:
        return {"tile": tile, "status": "skipped", "reason": "no scene store reaches this tile"}
    parts = [owned(zs.open_zarr(f"{base}/{s}.zarr"), sch, ix, iy) for s in scenes]
    keep = [(s, p) for s, p in zip(scenes, parts) if p.latitude.size and p.longitude.size]
    if not keep:
        return {"tile": tile, "status": "skipped", "reason": "scene stores hold no pixel this tile owns"}
    scenes, parts = [s for s, _ in keep], [p for _, p in keep]
    ds = parts[0]
    for p in parts[1:]:
        ds = ds.combine_first(p)
    ds = to_lattice(ds, sch, ix, iy, res).astype("float32")
    n = round(sch.deg / res)
    assert ds.sizes["latitude"] == n and ds.sizes["longitude"] == n, (tile, dict(ds.sizes))
    out = {"tile": tile, "scenes": scenes, "shape": dict(ds.sizes), "status": "dry-run"}
    if not execute:
        return out

    store = tile_store(cfg, sch, dcfg, tile, root)
    if store.exists() and not resume:
        raise RuntimeError(f"{store.uri} exists: use --resume to keep writing into it")
    ds.attrs = {"dataset": dcfg.name, "version": dcfg.version, "scene": tile, "created_by": "tilecube",
                "scheme": cfg["scheme"], "description": dcfg.description}
    store.write_dataset(ds, n, resume)
    ledgers = _merge_ledgers(store, base, scenes, list(ds.data_vars))
    _validate(store, ds, base, scenes[0], sch, ix, iy, res, sample)
    days = [d for led in ledgers.values() for d in led["written"]]
    catalog.register(root, dict(
        dataset=dcfg.name, version=dcfg.version, tile=tile, storage_uri=store.uri, variables=list(ds.data_vars),
        time_start=min(days) if days else None, time_end=max(days) if days else None,
        native_crs="EPSG:4326", grid_type="regular", resolution=res, status="available"))
    return {**out, "status": "available", "uri": store.uri}


def _merge_ledgers(store, base, scenes, variables) -> dict:
    """written = days every contributing scene has; missing = any scene's missing (keeps daily updates incremental)."""
    out = {}
    for v in variables:
        leds = [le for le in (zs.read_json(f"{base}/_ledger/{s}/{v}.json") for s in scenes) if le]
        if not leds:
            continue
        written = set.intersection(*(set(le["written"]) for le in leds))
        out[v] = {"written": sorted(written), "missing": sorted(set.union(*(set(le["missing"]) for le in leds)) - written)}
        store.write_ledger(v, out[v])
    return out


def _validate(store, ds, base, primary, sch, ix, iy, res, sample):
    """Fail before registering: grid regular and complete, and sample days identical to the primary source."""
    with zs.open_zarr(store.uri) as t:
        for d in ("latitude", "longitude"):
            v = t[d].values
            assert len(set(v)) == v.size, f"duplicate {d} coordinates"
            assert np.allclose(np.abs(np.diff(v)), res, atol=1e-4), f"{d} is not regular at {res}"
        src = owned(zs.open_zarr(f"{base}/{primary}.zarr"), sch, ix, iy)
        both = [v for v in src.data_vars if v in t.data_vars]
        times = random.sample(list(src.time.values), min(sample, src.time.size))
        for v in both:
            for tm in times:
                a, b = src[v].sel(time=tm).load(), t[v].sel(time=tm, latitude=src.latitude, longitude=src.longitude).load()
                ok = a.notnull()
                if not np.array_equal(a.values[ok.values], b.values[ok.values]):
                    raise RuntimeError(f"{store.uri}:{v} differs from {primary} on {pd.Timestamp(tm).date()}")


def init_tiles(cfg, sch, dataset) -> list[str]:
    """Default tiles for a from-scratch run: footprint tiles reached by a land scene.

    Args:
        cfg, sch: settings and Scheme; dataset: dataset key (`ocean: true` in conf/cube.yml adds ocean-only tiles such as nino34).
    Returns:
        sorted list of tile names.
    """
    skip = set() if C.datasets()[dataset].get("ocean") else set(cfg.get("align_ignore", []))
    return sorted(t for t, scenes in catalog.footprint(cfg, sch).items() if set(scenes) - skip)


def register_new(root, dcfg, dataset, tile, store) -> bool:
    """Register a store the daily pipeline created, once it holds at least one written day.

    Args:
        root: cube root; dcfg: dataset config; dataset: key; tile: tile name; store: its ZarrStore.
    Returns:
        True if registered, False if no day was written.
    """
    leds = {v: store.read_ledger(v) for v in dcfg.variables}
    days = sorted(d for led in leds.values() for d in led["written"])
    if not days or not store.exists():
        return False
    catalog.register(root, dict(
        dataset=dcfg.name, version=dcfg.version, tile=tile, storage_uri=store.uri,
        variables=[v for v, led in leds.items() if led["written"]], time_start=days[0], time_end=days[-1],
        native_crs="EPSG:4326", grid_type="regular", resolution=C.datasets()[dataset]["res"], status="available"))
    return True
