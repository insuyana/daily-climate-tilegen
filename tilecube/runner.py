"""Daily update of the cube (the store endpoint), also the Prefect entrypoint:

    python -m tilecube.runner --job cpc                      # every registered tile, the job's usual window
    python -m tilecube.runner --job era5 --regions peru --days 5
    python -m tilecube.runner --job cpc --tiles N03_W074_15deg --root /tmp/cube --dry-run

Only tiles registered as `available` are updated (a backfill or --init registers them). Jobs (dataset, window, variables,
source) are conf/cube.yml.

Environment (all optional):
    CDSAPIRC, NETRC   full contents of ~/.cdsapirc and ~/.netrc. They are written to a private temp dir for this run only
                      (a scheduler that has no files, e.g. Prefect). A literal \\n becomes a newline, so a one-line form
                      field works. Unset: the real ~/.cdsapirc and ~/.netrc are used.
    TILEGEN_WORKDIR   scratch dir for downloads. Unset: a fresh temp dir, deleted at the end. Set it to keep downloads
                      between runs (CPC then skips past years: 304).
    TILEGEN_BUCKET    bucket of the cube (default: bucket of conf/storage.yml).
    TILECUBE_CONF     folder with the conf yml files (default: /conf next to the package).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import os
import shutil
import signal
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import click

from . import catalog, config as C, ingest
from .config import load_dataset
from .sources import SOURCES
from .pipeline import clamp_dates, daterange, pending_days, run_pipelines
from .utils.logging import setup_logging


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def sweep_stale_tmp() -> None:
    """Delete scratch dirs of runs that were killed (SIGKILL, power loss) and so never cleaned up.

    Only dirs with a `pid` file whose process is gone; dirs without one are left alone.
    """
    for d in Path(tempfile.gettempdir()).glob("tilegen-*"):
        try:
            if not d.is_dir() or d.stat().st_uid != os.getuid():
                continue
            if not _pid_alive(int((d / "pid").read_text().strip())):
                shutil.rmtree(d, ignore_errors=True)
        except (OSError, ValueError):
            continue


@contextlib.contextmanager
def runtime_env():
    """Defaults and credential files for this process; everything is undone on exit."""
    sweep_stale_tmp()
    # SIGTERM (kill, a scheduler's stop) skips `finally` by default: turn it into a normal exit so the scratch dir is removed.
    try:
        old_term = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    except ValueError:  # not the main thread (a scheduler): its own signal handling stays
        old_term = None
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
    before = {k: os.environ.get(k) for k in ("TILEGEN_WORKDIR", "CDSAPI_RC", "NETRC")}  # NETRC is both the secret and the path var
    with tempfile.TemporaryDirectory(prefix="tilegen-") as tmp:  # mode 0700
        Path(tmp, "pid").write_text(str(os.getpid()))
        if not os.environ.get("TILEGEN_WORKDIR"):
            work = Path(tmp, "work")
            work.mkdir()
            os.environ["TILEGEN_WORKDIR"] = str(work)
        # secret var -> (file name, env var the library reads to find the file)
        for var, (name, points_to) in {"CDSAPIRC": (".cdsapirc", "CDSAPI_RC"), "NETRC": (".netrc", "NETRC")}.items():
            if os.environ.get(var):
                path = Path(tmp, name)
                path.write_text(os.environ[var].replace("\\n", "\n").rstrip("\n") + "\n")
                path.chmod(0o600)
                os.environ[points_to] = str(path)
        try:
            yield
        finally:
            if old_term is not None:
                signal.signal(signal.SIGTERM, old_term)
            for k, v in before.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


def plan(job, regions=None, tiles=None, root=None, days=None, start_date=None, end_date=None, today=None, init=False, land_only=False):
    """Resolve what a daily run would update, without running anything.

    Args:
        job: key of conf/cube.yml (cpc, era5, ...).
        regions, tiles: restrict to registered regions / tile names.
        root: cube root (default S3).
        days: window back from today (default the job's); start_date, end_date: explicit dates.
        today: override today (tests).
        init: from scratch, select footprint tiles even if not registered.
        land_only: drop tiles reached only by `align_ignore` scenes (nino34), also for `ocean: true` datasets.
    Returns:
        (dataset, tile names, start date, end date or None).
    """
    spec = C.jobs()[job]
    cfg = C.settings()
    sch, root = C.scheme(cfg), C.root(cfg, root)
    dcfg = load_dataset(spec["dataset"])
    want = set(tiles or [])
    for r in regions or []:
        known = C.regions()
        if r not in known:
            raise ValueError(f"unknown region {r!r}; registered: {', '.join(known)}")
        want |= set(sch.tiles_for_bbox(*known[r]["bbox"]))
    if init:  # from scratch: the selection (default: land tiles) need not be registered
        foot = set(ingest.init_tiles(cfg, sch, spec["dataset"]) if not want else want)
        bad = foot - set(catalog.footprint(cfg, sch))
        if bad:
            raise ValueError(f"not footprint tiles: {', '.join(sorted(bad))}")
        names = sorted(foot)
    else:
        names = ingest.registered(root, dcfg, want or None)
    if land_only:
        skip = set(cfg.get("align_ignore", []))
        land = {t for t, scenes in catalog.footprint(cfg, sch).items() if set(scenes) - skip}
        names = [n for n in names if n in land]
    today = today or datetime.now(timezone.utc).date()
    start = start_date or today - timedelta(days=days if days is not None else spec["days"])
    if end_date and end_date < start:
        raise ValueError(f"end date {end_date} is before start date {start}")
    return spec["dataset"], names, start, end_date


def status(job=None, root=None, today=None) -> list[dict]:
    """What the next run of each job would do, from the ledgers (same window and rules as a run).

    Args:
        job: key of conf/cube.yml (default: every job); root: cube root (default S3); today: override today (tests).
    Returns:
        one dict per job and variable: job, variable, latest (newest day written), fill (earliest day the run would
        request, None if complete), fill_tiles (tiles with something to fill), outside (earliest day before the
        window the run would NOT request, and has no ledger entry, between the tile's first written day and the window).
    """
    cfg = C.settings()
    sch, root = C.scheme(cfg), C.root(cfg, root)
    rows = []
    for name, spec in ({job: C.jobs()[job]} if job else C.jobs()).items():
        dataset, tiles, start, end = plan(name, root=root, today=today)
        dcfg = load_dataset(dataset)
        start, end = clamp_dates(dcfg, start, end)
        window = list(daterange(start, end))
        stores = [ingest.tile_store(cfg, sch, dcfg, t, root) for t in tiles]
        for v in spec.get("variables") or dcfg.variables:
            with ThreadPoolExecutor(16) as ex:
                leds = list(ex.map(lambda s: s.read_ledger(v), stores))
            fills = [(pending_days(led, window) or [None])[0] for led in leds]
            holes = []
            for led in leds:
                seen = set(led["written"]) | set(led["missing"])
                first = min(led["written"], default=None)
                if first:
                    holes += [d for d in [next((d for d in daterange(max(dt.date.fromisoformat(first), dcfg.start), start - dt.timedelta(days=1))
                                                 if str(d) not in seen), None)] if d]
            rows.append(dict(job=name, variable=v, latest=max((d for led in leds for d in led["written"]), default=None),
                             fill=min((d for d in fills if d), default=None), fill_tiles=sum(f is not None for f in fills),
                             outside=min(holes, default=None), window=(start, end)))
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tilecube runner", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--job", choices=list(C.jobs()), help="required unless --status")
    ap.add_argument("--status", action="store_true", help="print per variable the latest day written, the earliest day a run would fetch and holes older than its window (of --job, default every job), then exit")
    sel = ap.add_mutually_exclusive_group()
    sel.add_argument("--regions", nargs="+", help="registered regions (conf/regions.yml): update the tiles they touch")
    sel.add_argument("--tiles", nargs="+", help="tile names, e.g. N03_W074_15deg")
    when = ap.add_mutually_exclusive_group()
    when.add_argument("--days", type=int)
    when.add_argument("--start-date", type=date.fromisoformat)
    ap.add_argument("--end-date", type=date.fromisoformat)
    ap.add_argument("--variables", nargs="+")
    ap.add_argument("--source", choices=sorted(SOURCES), help="replaces the job's source for this run (names use underscores, e.g. era5_arco_geo)")
    ap.add_argument("--init", action="store_true", help="from scratch: create the missing tile stores (full time axis, dataset start to today + 1 year), fill only the "
                    "usual window (--days / --start-date) and register them; fill the history later without --init")
    ap.add_argument("--land-only", action="store_true", help="skip the ocean-only nino34 tiles (era5 includes them by default)")
    ap.add_argument("--overwrite", action="store_true")
    ap.add_argument("--workers", type=int)
    ap.add_argument("--root", help="cube root (default s3://<bucket>/<prefix> from conf/storage.yml); a local dir works")
    ap.add_argument("--local-only", action="store_true", help="shortcut for --root <scratch>/cubes")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    setup_logging()
    if a.status:
        for r in status(a.job, a.root):
            print(f"{r['job']:12} {r['variable']:12} latest {r['latest'] or '-'} | window {r['window'][0]}..{r['window'][1]} | "
                  + (f"to fill from {r['fill']} ({r['fill_tiles']} tiles)" if r["fill"] else "nothing to fill")
                  + (f" | hole before window from {r['outside']}: use --start-date" if r["outside"] else ""))
        return 0
    if not a.job:
        ap.error("--job is required unless --status")
    try:
        dataset, names, start, end = plan(a.job, a.regions, a.tiles, a.root, a.days, a.start_date, a.end_date, init=a.init, land_only=a.land_only)
    except ValueError as exc:
        raise SystemExit(str(exc))
    if not names:
        raise SystemExit("no registered tile to update (`tilecube backfill` registers tiles from the scene stores, `--init` creates them from the source)")
    spec = C.jobs()[a.job]
    print(f"{dataset}: {len(names)} tile(s) from {start} to {end or 'latest'}")
    if a.dry_run:
        print("\n".join(names))
        return 0
    cfg = C.settings()
    sch = C.scheme(cfg)
    with runtime_env():
        root = C.root(cfg, a.root or (os.path.join(os.environ["TILEGEN_WORKDIR"], "cubes") if a.local_only else None))
        bounds = [sch.bounds(*sch.parse(t)) for t in names]
        window = (min(b[0] for b in bounds), min(b[1] for b in bounds), max(b[2] for b in bounds), max(b[3] for b in bounds))
        pipes = [ingest.tile_pipeline(cfg, sch, dataset, t, root, fetch_area=window, source=a.source or spec.get("source"),
                                      workers=a.workers, overwrite=a.overwrite) for t in names]
        variables = a.variables or list(spec.get("variables", ())) or None
        as_dt = lambda d: datetime.combine(d, time()) if d else None
        try:
            failed = run_pipelines(pipes, variables, as_dt(start), as_dt(end))
        except click.ClickException as exc:
            exc.show()
            return exc.exit_code
        if a.init:  # the pipeline created the stores; they enter the registry once they hold data
            dcfg = load_dataset(dataset)
            have = set(ingest.registered(root, dcfg))
            for p in pipes:
                if p.tile not in have and not ingest.register_new(root, dcfg, dataset, p.tile, p.store):
                    print(f"not registered (no day written): {p.tile}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
