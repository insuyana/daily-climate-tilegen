"""Choose tile size and alignment: fewest stores per request (countries, scene boxes, boundary rows) and fewest tiles.

Score = mean of the three mean tiles-per-request values; scenes in `align_ignore` (nino34) are tiled but not scored.
"""
from __future__ import annotations

import argparse
import sys

import geopandas as gpd
import numpy as np
from shapely.geometry import box

from . import catalog, config as C
from .scheme import Scheme


def _requests(cfg, bx):
    keep = bx[~bx.scene.isin(cfg.get("align_ignore", []))]
    b = catalog.boundaries(cfg)
    b = b[b.scene.isin(keep.scene)].copy()
    edge = keep.set_index("scene").geometry
    b["geometry"] = [g.intersection(edge[s]) for g, s in zip(b.geometry, b.scene)]  # boundaries clipped to their box
    b = b[~b.geometry.is_empty]
    countries = b.dissolve(by="country").bounds
    return {"country": countries.values, "box": keep[["minx", "miny", "maxx", "maxy"]].values, "row": b.bounds.values}, keep


def evaluate(cfg, deg, ox, oy, sets, keep, bx):
    sch = Scheme(deg, (ox, oy))
    st = {k: np.array([len(sch.tiles_for_bbox(*r)) for r in v]) for k, v in sets.items()}
    land = set(catalog.footprint(cfg, sch, keep))
    total = set(catalog.footprint(cfg, sch, bx))
    return dict(score=float(np.mean([v.mean() for v in st.values()])), land=len(land), nino=len(total - land), total=len(total),
                country=(st["country"].mean(), np.percentile(st["country"], 90), st["country"].max(), int((st["country"] <= 1).sum()), len(st["country"])),
                box=(st["box"].mean(), st["box"].max()))


def sweep(cfg, sizes, top_edge=None, west_edge=None):
    """Best whole-degree origin per tile size.

    Args:
        cfg: settings; sizes: tile sizes in degrees; top_edge, west_edge: force a lat / lon edge.
    Returns:
        list of result rows (see format_rows).
    """
    bx = catalog.boxes(cfg)
    sets, keep = _requests(cfg, bx)
    rows = []
    for d in sizes:
        cands = [(ox, oy) for ox in range(d) for oy in range(d)
                 if (west_edge is None or (west_edge - ox) % d == 0) and (top_edge is None or (top_edge - oy) % d == 0)]
        res = [(evaluate(cfg, d, ox, oy, sets, keep, bx), ox, oy) for ox, oy in cands]
        e, ox, oy = min(res, key=lambda r: r[0]["score"])
        rows.append((d, ox, oy, e))
    return rows


def format_rows(rows) -> str:
    out = ["size  lon edges   lat edges  land + nino-only = total  country mean/p90/max (in 1 tile)  box mean/max  score"]
    for d, ox, oy, e in rows:
        c, b = e["country"], e["box"]
        out.append(f"{d:>4}  {ox:>3} mod {d:<3}  {oy:>3} mod {d:<3}  {e['land']:>4} + {e['nino']:>2} = {e['total']:>3}"
                   f"            {c[0]:.2f}/{c[1]:.0f}/{c[2]:.0f} ({c[3]}/{c[4]})          {b[0]:.2f}/{b[1]:.0f}      {e['score']:.2f}")
    return "\n".join(out)


def check_chunks(cfg, deg) -> list[str]:
    """Check the chunk rule against every dataset.

    Args:
        cfg: settings; deg: tile size.
    Returns:
        list of problems (empty = fine).
    """
    chunk = cfg["chunk_px_per_deg"] * deg
    bad = []
    for name, d in C.datasets().items():
        px = deg / d["res"]
        if px != round(px) or round(px) % min(chunk, round(px)) != 0:
            bad.append(f"{name}: {px:g} px per tile side, chunk {chunk}")
    return bad


def plot(cfg, sch, path):
    """Save a map of the configured grid with the stored tiles highlighted.

    Args:
        cfg: settings; sch: Scheme; path: .png output path.
    """
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    bx = catalog.boxes(cfg)
    fp = catalog.footprint(cfg, sch, bx)
    land = set(catalog.footprint(cfg, sch, bx[~bx.scene.isin(cfg.get("align_ignore", []))]))
    b = catalog.boundaries(cfg)
    fig, ax = plt.subplots(figsize=(14, 11))
    b.plot(ax=ax, fc="#fdae6b", ec="#a63603", lw=0.3, zorder=2)
    bx.boundary.plot(ax=ax, color="#d7191c", lw=0.8, zorder=3)
    x0, y0, x1, y1 = -175, -62, -20, 46
    for i in range(int(sch.idx(x0, 0)), int(sch.idx(x1, 0)) + 1):
        for j in range(int(sch.idx(y0, 1)), int(sch.idx(y1, 1)) + 1):
            w, s, e, n = sch.bounds(i, j)
            t = sch.name(i, j)
            c = ("#2b8cbe" if t in land else "#9e9ac8") if t in fp else None
            ax.add_patch(Rectangle((w, s), e - w, n - s, fc=c or "none", alpha=0.3 if c else 1, ec="#08519c" if c else "#bbb", ls="-" if c else "--", lw=1.4 if c else 0.5, zorder=1))
            if c:
                ax.text((w + e) / 2, (s + n) / 2, t.rsplit("_", 1)[0], ha="center", va="center", fontsize=7, fontweight="bold", zorder=5)
    ax.set_xlim(x0, x1); ax.set_ylim(y0, y1); ax.set_aspect("equal")
    ax.set_title(f"{sch.deg} deg tiles: {len(fp)} stored (blue = land boxes, purple = ignored scenes only, dashed = not stored)")
    fig.tight_layout(); fig.savefig(path, dpi=110)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tilecube tune", description="Best whole-degree origin per tile size, plus the configured grid and chunk check.")
    ap.add_argument("--sizes", type=int, nargs="+", default=[12, 15], help="tile sizes in degrees (default: 12 15)")
    ap.add_argument("--top-edge", type=float, help="force a latitude edge here (e.g. 33)")
    ap.add_argument("--west-edge", type=float, help="force a longitude edge here (e.g. -119)")
    ap.add_argument("--plot", dest="plot_to", help="save a map of the configured grid (stored tiles highlighted)")
    a = ap.parse_args(argv)
    cfg = C.settings()
    print(format_rows(sweep(cfg, a.sizes, a.top_edge, a.west_edge)))
    sch = C.scheme(cfg)
    print(f"\nconfigured: {sch.deg} deg, edges lon = {sch.ox} + {sch.deg}k, lat = {sch.oy} + {sch.deg}k; "
          f"chunk {cfg['chunk_px_per_deg'] * sch.deg} px")
    for problem in check_chunks(cfg, sch.deg):
        print("  CHUNK PROBLEM " + problem, file=sys.stderr)
    if a.plot_to:
        plot(cfg, sch, a.plot_to)
        print(f"wrote {a.plot_to}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
