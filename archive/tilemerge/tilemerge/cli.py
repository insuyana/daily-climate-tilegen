import csv
import os
import random
from pathlib import Path

import click
import fsspec
import geopandas as gpd
import numpy as np
import xarray as xr
import yaml

from . import geometry, merge as M

CONF = Path(__file__).resolve().parent.parent / "conf"


def _cfg(ctx):
    return yaml.safe_load(open(ctx.obj["config"]))


def _map(ctx):
    return yaml.safe_load(open(ctx.obj["scene_map"]))["scenes"]


@click.group()
@click.option("--config", default=str(CONF / "migration.yaml"), show_default=True)
@click.option("--scene-map", default=str(CONF / "scene_map.yaml"), show_default=True)
@click.pass_context
def cli(ctx, config, scene_map):
    """Re-slice tilegen zarr stores onto the new scene boxes."""
    ctx.obj = {"config": config, "scene_map": scene_map}


@cli.command()
@click.option("--new-boxes", help="Override new_boxes from the config.")
@click.option("--old-boxes", help="Override old_boxes from the config.")
@click.option("--min-gain", type=float, help="Override min_gain.")
@click.option("--check-stores", is_flag=True, help="Check each source store exists for every dataset.")
@click.pass_context
def plan(ctx, new_boxes, old_boxes, min_gain, check_stores):
    """Compute new scene -> old sources (+ gaps) and write scene_map.yaml."""
    cfg = _cfg(ctx)
    new = gpd.read_parquet(new_boxes or cfg["new_boxes"])
    old = gpd.read_parquet(old_boxes or cfg["old_boxes"])
    scenes = geometry.plan(new, old, min_gain or cfg["min_gain"], cfg["max_gap"])
    if check_stores:
        fs = fsspec.filesystem("s3")
        for name, s in scenes.items():
            s["missing_stores"] = sorted(f"{d}:{src}" for d, p in cfg["datasets"].items() for src in s["sources"]
                                         if not fs.exists(f"{cfg['bucket']}/{p}/{src}.zarr/.zgroup"))
    yaml.safe_dump({"scenes": scenes}, open(ctx.obj["scene_map"], "w"), sort_keys=False)
    click.echo(f"wrote {ctx.obj['scene_map']}")
    ctx.invoke(show)


@cli.command()
@click.option("-x", "--scene", "only", multiple=True)
@click.pass_context
def show(ctx, only):
    """Print the mapping."""
    for name, s in _map(ctx).items():
        if not only or name in only:
            click.echo(f"{name:22s} {s['status']:8s} gap={s['gap']:<6} <- {', '.join(s['sources'])}")


def _pick(ctx, scenes_sel, ds_sel):
    cfg, sm = _cfg(ctx), _map(ctx)
    for d in ds_sel:
        if d not in cfg["datasets"]:
            raise click.UsageError(f"dataset {d!r} not in config: {list(cfg['datasets'])}")
    for x in scenes_sel:
        if x not in sm:
            raise click.UsageError(f"unknown scene {x!r}")
        if sm[x]["status"] != "migrate":
            raise click.UsageError(f"{x} is {sm[x]['status']} (gap={sm[x]['gap']}); refusing to touch it")
    todo = [x for x in (scenes_sel or sm) if sm[x]["status"] == "migrate"]
    return cfg, sm, todo, (ds_sel or list(cfg["datasets"]))


@cli.command()
@click.option("-d", "--dataset", "datasets", multiple=True, help="Default: all in config.")
@click.option("-x", "--scene", "scenes", multiple=True, help="New scene(s). Default: all with status migrate.")
@click.option("--overlap", type=click.Choice(["first", "mean"]), default="first", show_default=True)
@click.option("--time-block-years", type=int, help="Override time_block_years.")
@click.option("--resume", is_flag=True, help="Continue writing into an existing target store.")
@click.option("--timings", default="timings.csv", show_default=True, help="CSV appended with per-stage seconds.")
@click.option("--execute", is_flag=True, help="Actually write to S3. Without it this is a dry run.")
@click.pass_context
def run(ctx, datasets, scenes, overlap, time_block_years, resume, timings, execute):
    """Build new stores. Dry run unless --execute."""
    cfg, sm, todo, dss = _pick(ctx, scenes, datasets)
    if time_block_years:
        cfg["time_block_years"] = time_block_years
    fs = fsspec.filesystem("s3")
    for d in dss:
        path = cfg["datasets"][d]
        for x in todo:
            s = sm[x]
            dst = M.url(cfg, path, x, out=True)
            srcs = [src for src in s["sources"] if fs.exists(M.url(cfg, path, src).removeprefix("s3://") + "/.zgroup")]
            click.echo(f"{d:10s} {x:20s} <- {srcs}  ->  {dst}" + ("" if execute else "   [dry run]"))
            if not srcs:
                click.echo("  no source stores for this dataset, skipping")
                continue
            if not execute:
                continue
            if fs.exists(dst.removeprefix("s3://") + "/.zgroup") and not resume:
                raise click.ClickException(f"{dst} exists; use --resume to continue it")
            row = {"dataset": d, "scene": x, "sources": "+".join(srcs)}
            with M.timed(row, "open_s"):
                parts = [M.snap(xr.open_zarr(M.url(cfg, path, src), consolidated=True)) for src in srcs]
                first = parts[0]
            with M.timed(row, "slice_merge_s"):
                ds = M.merge([M.slice_box(p, s["bbox"]) for p in parts], overlap, s["bbox"])
            attrs = {**first.attrs, "scene": x, "merged_from": ",".join(srcs), "bbox": ",".join(map(str, s["bbox"]))}
            with M.timed(row, "write_s"):
                M.write(ds, dst, cfg, attrs, resume)
            with M.timed(row, "ledger_s"):
                M.merge_ledgers(cfg, path, srcs, x, ds.data_vars)
            row["objects"] = len(fs.find(dst.removeprefix("s3://")))
            row["bytes"] = sum(fs.du(dst.removeprefix("s3://"), total=False).values()) if row["objects"] else 0
            row["shape"] = "x".join(str(ds.sizes[k]) for k in ("time", "latitude", "longitude"))
            click.echo("  " + " ".join(f"{k}={v}" for k, v in row.items() if k.endswith(("_s", "objects", "bytes", "shape"))))
            new = not os.path.exists(timings)
            with open(timings, "a", newline="") as f:
                w = csv.DictWriter(f, row.keys())
                if new:
                    w.writeheader()
                w.writerow(row)


@cli.command()
@click.option("-d", "--dataset", "datasets", multiple=True)
@click.option("-x", "--scene", "scenes", multiple=True)
@click.option("--sample", default=5, show_default=True, help="Random days compared against the primary source.")
@click.pass_context
def verify(ctx, datasets, scenes, sample):
    """Check grid, extent and values of written stores against their primary source."""
    cfg, sm, todo, dss = _pick(ctx, scenes, datasets)
    bad = 0
    for d in dss:
        path = cfg["datasets"][d]
        for x in todo:
            try:
                new = xr.open_zarr(M.url(cfg, path, x, out=True), consolidated=True)
            except Exception:
                click.echo(f"{d} {x}: not written"); continue
            s = sm[x]
            minx, miny, maxx, maxy = s["bbox"]
            lat, lon = new.latitude.values, new.longitude.values
            ok = bool(np.all(np.diff(lat) < 0) and np.all(np.diff(lon) > 0)
                      and lat.max() <= maxy and lat.min() >= miny and lon.min() >= minx and lon.max() <= maxx)
            src = M.slice_box(M.snap(xr.open_zarr(M.url(cfg, path, s["sources"][0]))), s["bbox"])
            days = random.sample(list(new.time.values[new.time.values >= np.datetime64("1981-01-01")]), sample)
            for v in new.data_vars:
                a = new[v].sel(time=days).load()
                b = src[v].sel(time=days).load().reindex_like(a)
                m = b.notnull()  # primary source wins wherever it has data
                diff = float(np.abs(a.where(m) - b).max()) if bool(m.any()) else 0.0
                ok &= diff == 0.0
                click.echo(f"{d} {x} {v}: max|new-src|={diff} nan_frac={float(a.isnull().mean()):.3f}")
            click.echo(f"{d} {x}: grid {lat.size}x{lon.size} {'OK' if ok else 'FAIL'}")
            bad += not ok
    ctx.exit(1 if bad else 0)


@cli.command("export-scenes")
@click.option("--out", default="scenes.yaml", show_default=True)
@click.pass_context
def export_scenes(ctx, out):
    """Write a tilegen-style scenes.yaml from the new boxes (type/num are defaults; review them)."""
    new = gpd.read_parquet(_cfg(ctx)["new_boxes"])
    sc = {r.scene: {"num": i + 1, "type": "indice" if r.scene == "nino34" else ("pais" if r.region == "total" else "region"),
                    "bbox": [float(r.minx), float(r.miny), float(r.maxx), float(r.maxy)]} for i, r in enumerate(new.itertuples())}
    yaml.safe_dump({"scenes": sc}, open(out, "w"), sort_keys=False)
    click.echo(f"wrote {out}")


if __name__ == "__main__":
    cli()
