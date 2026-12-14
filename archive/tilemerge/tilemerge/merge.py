"""Open old tilegen stores, slice to a new bbox, merge overlaps, write a new store."""
import json
import time
from contextlib import contextmanager

import fsspec
import numpy as np
import xarray as xr


def snap(ds: xr.Dataset) -> xr.Dataset:
    # float noise in coords (e.g. -49.97500148974359) would break exact-label alignment
    return ds.assign_coords(latitude=ds.latitude.round(4), longitude=ds.longitude.round(4))


def slice_box(ds: xr.Dataset, bbox) -> xr.Dataset:
    minx, miny, maxx, maxy = bbox
    return ds.sel(latitude=slice(maxy, miny), longitude=slice(minx, maxx))  # latitude is descending


def full_grid(ref: xr.Dataset, bbox) -> dict:
    """Lattice of the whole new bbox, on the same step and phase as `ref`'s grid."""
    minx, miny, maxx, maxy = bbox
    out = {}
    for d, lo, hi in (("latitude", miny, maxy), ("longitude", minx, maxx)):
        v = ref[d].values
        step = abs(v[1] - v[0])
        ph = v[0] % step
        k = np.arange(np.ceil((lo - ph) / step - 1e-6), np.floor((hi - ph) / step + 1e-6) + 1)
        out[d] = np.round(k * step + ph, 4)
    out["latitude"] = out["latitude"][::-1]
    return out


def merge(parts: list[xr.Dataset], overlap: str = "first", bbox=None) -> xr.Dataset:
    """parts are already sliced, in priority order. With bbox, the result spans the whole box
    (cells no source covers are NaN)."""
    parts = [p for p in parts if p.latitude.size and p.longitude.size]
    if not parts:
        raise ValueError("no source overlaps the bbox")
    if overlap == "mean":
        out = xr.concat(parts, dim="src").mean("src", skipna=True)
    else:
        out = parts[0]
        for p in parts[1:]:
            out = out.combine_first(p)  # outer-aligns lat/lon/time; first source wins on overlap
    out = out.sortby("latitude", ascending=False).sortby("longitude")
    if bbox is not None:
        out = out.reindex(full_grid(parts[0], bbox))
    for d in ("latitude", "longitude"):
        step = np.abs(np.diff(out[d].values))
        if step.size and not np.allclose(step, step[0], atol=1e-4):
            raise ValueError(f"{d} is not a regular grid after merging (mixed resolutions?)")
    return out


def url(cfg: dict, path: str, scene: str, out: bool = False) -> str:
    pre = cfg["out_prefix"] + "/" if out else ""
    return f"s3://{cfg['bucket']}/{pre}{path}/{scene}.zarr"


def write(ds: xr.Dataset, dst: str, cfg: dict, attrs: dict, resume: bool = False):
    ch = cfg["chunks"]
    tenc = {k: v for k, v in ds.time.encoding.items() if k in ("units", "calendar", "dtype")}
    ds = ds.drop_encoding().astype("float32")
    ds.time.encoding = tenc
    c = {"time": ch["time"], "latitude": min(ds.latitude.size, ch["latitude"]),
         "longitude": min(ds.longitude.size, ch["longitude"])}
    ds = ds.chunk(c)
    for v in ds.data_vars:
        ds[v].encoding = {"chunks": tuple(c.values()), "_FillValue": np.float32("nan")}
    ds.attrs = {**attrs, "created_by": "tilemerge"}
    m = fsspec.get_mapper(dst)
    # write_empty_chunks: the suyana-dev account denies deletes, and zarr deletes all-NaN chunks
    if not resume:
        ds.to_zarr(m, mode="w-", compute=False, consolidated=True, write_empty_chunks=True)
    step = ch["time"] * cfg["time_block_years"]
    skip = {d for d in ds.dims if d != "time"}
    for i in range(0, ds.time.size, step):
        j = min(i + step, ds.time.size)
        blk = ds.isel(time=slice(i, j)).drop_vars(list(skip))
        blk.to_zarr(m, region={"time": slice(i, j)}, consolidated=False, write_empty_chunks=True)


def merge_ledgers(cfg: dict, path: str, sources: list[str], scene: str, variables) -> None:
    """written = days every source has; missing = any source's missing. Keeps tilegen updates incremental."""
    base = f"s3://{cfg['bucket']}/{path}/_ledger"
    out = f"s3://{cfg['bucket']}/{cfg['out_prefix']}/{path}/_ledger/{scene}"
    fs = fsspec.filesystem("s3")
    for v in variables:
        leds = [json.loads(fs.cat(f"{base}/{s}/{v}.json")) for s in sources if fs.exists(f"{base}/{s}/{v}.json")]
        if not leds:
            continue
        written = set.intersection(*(set(le["written"]) for le in leds))
        missing = set.union(*(set(le["missing"]) for le in leds)) - written
        with fs.open(f"{out}/{v}.json", "w") as f:
            json.dump({"written": sorted(written), "missing": sorted(missing)}, f)


@contextmanager
def timed(row: dict, key: str):
    t = time.perf_counter()
    yield
    row[key] = round(time.perf_counter() - t, 2)
