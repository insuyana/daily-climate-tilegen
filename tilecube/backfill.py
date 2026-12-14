"""Backfill endpoint: build tiles of one dataset from the existing scene stores, validate and register them.

    python -m tilecube.backfill -d cpc                       # dry run: tiles and the scene stores each is built from
    python -m tilecube.backfill -d cpc --tiles N03_W074_15deg --execute
    python -m tilecube.backfill -d cpc --regions peru --execute

Per-tile logic is ingest.backfill_tile. Exit code 1 if any tile failed.
"""
from __future__ import annotations

import argparse
import json
import sys

from . import catalog, config as C, ingest


def backfill(dataset, tiles=(), regions=(), root=None, execute=False, resume=False, sample=5, emit=print) -> int:
    """Build, validate and register tiles of one dataset from the existing scene stores.

    Args:
        dataset: dataset key.
        tiles, regions: restrict to these tile names / registered regions (default all footprint tiles).
        root: cube root (default S3).
        execute: write; False is a dry run.
        resume: continue into an existing tile store.
        sample: random days compared with the primary scene store.
        emit: function that receives each tile's JSON result line.
    Returns:
        number of tiles that failed (0 = all fine).
    """
    cfg = C.settings()
    sch, root = C.scheme(cfg), C.root(cfg, root)
    want = list(tiles)
    for r in regions:
        if r not in C.regions():
            raise ValueError(f"unknown region {r!r}; registered: {', '.join(C.regions())}")
        want += sch.tiles_for_bbox(*C.regions()[r]["bbox"])
    todo = [t for t in sorted(catalog.footprint(cfg, sch)) if not want or t in want]
    failed = 0
    for t in todo:
        try:
            res = ingest.backfill_tile(cfg, sch, dataset, t, root, execute, resume, sample)
        except Exception as exc:  # one bad tile must not stop the rest; it is reported and the exit code says so
            res, failed = {"tile": t, "status": "failed", "error": str(exc)}, failed + 1
        emit(json.dumps(res, default=str))
    return failed


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tilecube backfill", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-d", "--dataset", required=True, choices=sorted(C.datasets()))
    ap.add_argument("--tiles", nargs="+", default=[], help="tile names (default: every footprint tile)")
    ap.add_argument("--regions", nargs="+", default=[], help="registered regions (conf/regions.yml): the tiles they touch")
    ap.add_argument("--execute", action="store_true", help="write tiles; without it, a dry run")
    ap.add_argument("--resume", action="store_true", help="continue writing into an existing tile store")
    ap.add_argument("--sample", type=int, default=5, help="random days compared with the primary scene store (default 5)")
    ap.add_argument("--root", help="cube root (default s3://<bucket>/<prefix>); a local dir works for tests")
    a = ap.parse_args(argv)
    try:
        return 1 if backfill(a.dataset, a.tiles, a.regions, a.root, a.execute, a.resume, a.sample) else 0
    except ValueError as exc:
        raise SystemExit(str(exc))


if __name__ == "__main__":
    sys.exit(main())
