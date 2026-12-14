"""Catalogs and registered regions. `python -m tilecube.catalog [tiles|regions|geometries]` (no argument = tiles).

Catalogs under {root}/_catalog/: footprint tiles (GeoParquet) and one registry file per dataset version.

The footprint is the tiles that own pixels of the scene boxes in `boxes`; every other tile exists by formula
but is never listed and never stored. One registry file per dataset so two writers never race.
"""
from __future__ import annotations

import argparse
import datetime as dt
import sys

import geopandas as gpd
import pandas as pd
import yaml
from shapely.geometry import box

from . import config as C, zarrstore as zs

REGISTRY_COLS = ["dataset", "version", "tile", "storage_uri", "variables", "time_start", "time_end",
                 "native_crs", "grid_type", "resolution", "status", "created_at"]


# How the published copies (cfg boxes/boundaries) differ from the originals (cfg source_*): mexico_norte south edge
# 17.75 -> 18 (else one pixel row needs a whole 15 deg store), brasil_sudeste east edge -28.75 -> -32.25 (Trindade island).
# Only used to rebuild the copies if they are missing; boundaries are then clipped to the new boxes.
EDITS = {"mexico_norte": {"miny": 18}, "brasil_sudeste": {"maxx": -32.25}}


def ensure_geometries(cfg: dict) -> list[str]:
    """Make sure the boxes and boundaries files exist where the config says (suyana-dev-tiles).

    Args:
        cfg: settings (keys boxes, boundaries = published copies; source_boxes, source_boundaries = originals).
    Returns:
        URIs created (empty if both already existed). Both are rebuilt together: the boundaries are clipped to the boxes.
    """
    if zs.exists(cfg["boxes"]) and zs.exists(cfg["boundaries"]):
        return []
    bx, b = zs.read_parquet(cfg["source_boxes"], geo=True), zs.read_parquet(cfg["source_boundaries"], geo=True)
    for scene, edits in EDITS.items():
        for k, v in edits.items():
            bx.loc[bx.scene == scene, k] = v
    bx["geometry"] = [box(r.minx, r.miny, r.maxx, r.maxy) for r in bx.itertuples()]
    bx["bbox"] = [f"{r.minx},{r.miny},{r.maxx},{r.maxy}" for r in bx.itertuples()]
    edge = bx.set_index("scene").geometry
    b["geometry"] = [g.intersection(edge[s]) for g, s in zip(b.geometry, b.scene)]
    b = b[~b.geometry.is_empty]
    for uri, frame in ((cfg["boxes"], bx), (cfg["boundaries"], b)):
        zs.write_parquet(uri, frame)
    return [cfg["boxes"], cfg["boundaries"]]


def boxes(cfg: dict | None = None) -> gpd.GeoDataFrame:
    """Get the scene boxes (one row per scene: scene, region, minx, miny, maxx, maxy, bbox, geometry).

    Args:
        cfg: settings (default conf/storage.yml). The file is created in suyana-dev-tiles if it is missing.
    Returns:
        GeoDataFrame EPSG:4326.
    """
    cfg = cfg or C.settings()
    ensure_geometries(cfg)
    return zs.read_parquet(cfg["boxes"], geo=True)


def boundaries(cfg: dict | None = None) -> gpd.GeoDataFrame:
    """Get the administrative boundaries (scene, region, country, codCountry, geometry), clipped to the scene boxes.

    Args:
        cfg: settings (default conf/storage.yml). The file is created in suyana-dev-tiles if it is missing.
    Returns:
        GeoDataFrame EPSG:4326.
    """
    cfg = cfg or C.settings()
    ensure_geometries(cfg)
    return zs.read_parquet(cfg["boundaries"], geo=True)


def footprint(cfg: dict, sch, bx: gpd.GeoDataFrame | None = None) -> dict[str, list[str]]:
    """Tiles reached by the scene boxes.

    Args:
        cfg: settings; sch: Scheme; bx: boxes frame (default the configured scene boxes).
    Returns:
        dict tile name -> list of scenes whose box reaches it.
    """
    out: dict[str, list[str]] = {}
    for r in (boxes(cfg) if bx is None else bx).itertuples():
        for t in sch.tiles_for_bbox(r.minx, r.miny, r.maxx, r.maxy):
            out.setdefault(t, []).append(r.scene)
    return out


def tiles_frame(cfg: dict, sch) -> gpd.GeoDataFrame:
    rows = []
    for t, scenes in sorted(footprint(cfg, sch).items()):
        ix, iy = sch.parse(t)
        w, s, e, n = sch.bounds(ix, iy)
        rows.append(dict(tile=t, scheme_id=cfg["scheme"], size_deg=sch.deg, x_index=ix, y_index=iy,
                         west=w, south=s, east=e, north=n, scenes=scenes, geometry=box(w, s, e, n)))
    return gpd.GeoDataFrame(rows, crs="EPSG:4326")


def build_tiles(cfg: dict, sch, root: str) -> str:
    """Write {root}/_catalog/tiles.parquet (the footprint).

    Args:
        cfg: settings; sch: Scheme; root: cube root.
    Returns:
        the file URI.
    """
    uri = f"{root}/_catalog/tiles.parquet"
    zs.write_parquet(uri, tiles_frame(cfg, sch))
    return uri


def registry_uri(root: str, name: str, version: str) -> str:
    return f"{root}/_catalog/{name}__{version}.parquet"


def read_registry(root: str, name: str, version: str) -> pd.DataFrame:
    """Read one dataset's registry (what has been built).

    Args:
        root: cube root; name, version: dataset name and version.
    Returns:
        DataFrame with REGISTRY_COLS (empty if nothing is registered).
    """
    try:
        return zs.read_parquet(registry_uri(root, name, version))
    except FileNotFoundError:
        return pd.DataFrame(columns=REGISTRY_COLS)


def register(root: str, row: dict) -> None:
    """Insert or update one tile row in a dataset's registry.

    Args:
        root: cube root.
        row: dict with REGISTRY_COLS fields (dataset, version, tile, storage_uri, status, ...).
    """
    uri = registry_uri(root, row["dataset"], row["version"])
    df = read_registry(root, row["dataset"], row["version"])
    new = pd.DataFrame([{**row, "created_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}])
    df = new if df.empty else pd.concat([df[df.tile != row["tile"]], new])
    zs.write_parquet(uri, df[REGISTRY_COLS].sort_values("tile"), index=False)


def seed_regions(cfg: dict) -> int:
    """Add the scene boxes missing from conf/regions.yml (bbox only).

    Args:
        cfg: settings.
    Returns:
        number of regions now registered.
    """
    reg = C.regions()
    for r in boxes(cfg).itertuples():
        reg.setdefault(r.scene, {"bbox": [float(r.minx), float(r.miny), float(r.maxx), float(r.maxy)], "type": "scene"})
    (C.CONF / "regions.yml").write_text(
        "# Registered regions: name -> bbox [W, S, E, N] in lon/lat. Add a region here and it is retrievable at once.\n"
        + yaml.safe_dump({"regions": reg}, sort_keys=False, default_flow_style=None))
    return len(reg)


def coverage(root: str, cfg: dict | None = None) -> pd.DataFrame:
    """Which datasets are registered for each footprint tile.

    Args:
        root: cube root; cfg: unused, kept for symmetry.
    Returns:
        DataFrame: tile, west, south, east, north, then one column per dataset with 'start..end' or None.
    """
    from .retrieve import Cube
    cube = Cube(root)
    regs = {d: cube._registry(cube._dataset(d)) for d in C.datasets()}
    rows = []
    for t in sorted(footprint(cube.cfg, cube.sch)):
        w, s, e, n = cube.sch.bounds(*cube.sch.parse(t))
        row = dict(tile=t, west=w, south=s, east=e, north=n)
        for d, reg in regs.items():
            row[d] = f"{reg.loc[t].time_start}..{reg.loc[t].time_end}" if t in reg.index else None
        rows.append(row)
    return pd.DataFrame(rows)


def draw_map(cfg: dict, cov: pd.DataFrame, fmt: str) -> bytes:
    """Draw the tile map (colour = datasets available per tile, regions overlaid).

    Args:
        cfg: settings; cov: result of coverage(); fmt: "png" or "html".
    Returns:
        the file content as bytes.
    """
    datasets = [c for c in cov.columns if c not in ("tile", "west", "south", "east", "north")]
    have = lambda r: [d for d in datasets if getattr(r, d.replace("-", "_")) is not None]
    cov = cov.rename(columns={d: d.replace("-", "_") for d in datasets})
    n_all = len(datasets)
    colour = lambda k: "#bdbdbd" if k == 0 else "#2ca25f" if k == n_all else "#fd8d3c"
    b = boundaries(cfg)
    regions = C.regions()
    title = f"tiles: datasets available per tile (grey none, orange some, green all {n_all})"
    if fmt == "png":
        import io

        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        from matplotlib.patches import Rectangle
        fig, ax = plt.subplots(figsize=(14, 11))
        b.plot(ax=ax, fc="#f0f0f0", ec="#969696", lw=0.3, zorder=2)
        for r in cov.itertuples():
            ds = have(r)
            ax.add_patch(Rectangle((r.west, r.south), r.east - r.west, r.north - r.south, fc=colour(len(ds)), alpha=0.35,
                                   ec=colour(len(ds)), lw=1.6, zorder=1))
            ax.text((r.west + r.east) / 2, (r.south + r.north) / 2, r.tile.rsplit("_", 1)[0] + "\n" + "\n".join(ds),
                    ha="center", va="center", fontsize=6, zorder=5)
        for name, rg in regions.items():
            w, s, e, n = rg["bbox"]
            ax.add_patch(Rectangle((w, s), e - w, n - s, fc="none", ec="#3182bd", lw=0.6, ls="--", zorder=3))
        ax.set_xlim(cov.west.min() - 3, cov.east.max() + 3); ax.set_ylim(cov.south.min() - 3, cov.north.max() + 3)
        ax.set_aspect("equal"); ax.set_title(title + "; dashed blue = regions in regions.yml")
        buf = io.BytesIO(); fig.tight_layout(); fig.savefig(buf, format="png", dpi=110); plt.close(fig)
        return buf.getvalue()
    import plotly.graph_objects as go
    fig = go.Figure()
    xs, ys = [], []
    for g in b.geometry.simplify(0.2):
        for poly in getattr(g, "geoms", [g]):
            if poly.area < 0.1:  # islets only bloat the file
                continue
            x, y = poly.exterior.xy
            xs += list(x) + [None]; ys += list(y) + [None]
    fig.add_trace(go.Scatter(x=xs, y=ys, mode="lines", line=dict(color="#969696", width=0.6), hoverinfo="skip", showlegend=False))
    for k, grp in cov.assign(k=[len(have(r)) for r in cov.itertuples()]).groupby("k"):
        x, y, text = [], [], []
        for r in grp.itertuples():
            x += [r.west, r.east, r.east, r.west, r.west, None]; y += [r.south, r.south, r.north, r.north, r.south, None]
            lines = [f"{d}: {getattr(r, d.replace('-', '_'))}" for d in datasets if getattr(r, d.replace("-", "_")) is not None]
            text += [f"<b>{r.tile}</b><br>" + ("<br>".join(lines) or "no dataset registered")] * 6
        fig.add_trace(go.Scatter(x=x, y=y, name=f"{k} of {n_all} datasets ({len(grp)} tiles)", mode="lines", fill="toself",
                                 line=dict(color=colour(k), width=2), fillcolor=colour(k), opacity=0.45, text=text, hoverinfo="text"))
    x, y, text = [], [], []
    for name, rg in regions.items():
        w, s, e, n = rg["bbox"]
        x += [w, e, e, w, w, None]; y += [s, s, n, n, s, None]; text += [f"region {name}"] * 6
    fig.add_trace(go.Scatter(x=x, y=y, name=f"regions ({len(regions)})", mode="lines", line=dict(color="#3182bd", width=1, dash="dash"),
                             text=text, hoverinfo="text"))
    fig.update_layout(title=title, yaxis=dict(scaleanchor="x"), height=800)
    return fig.to_html(include_plotlyjs="cdn").encode()


def build_all(cfg: dict, root: str) -> list[str]:
    """Write tiles.parquet, tiles_coverage.csv, tiles_map.png and tiles_map.html under {root}/_catalog/.

    Args:
        cfg: settings; root: cube root.
    Returns:
        list of URIs written.
    """
    out = [build_tiles(cfg, C.scheme(cfg), root)]
    cov = coverage(root, cfg)
    for name, data in (("tiles_coverage.csv", cov.to_csv(index=False).encode()), ("tiles_map.png", draw_map(cfg, cov, "png")),
                       ("tiles_map.html", draw_map(cfg, cov, "html"))):
        zs.write_bytes(f"{root}/_catalog/{name}", data)
        out.append(f"{root}/_catalog/{name}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tilecube catalog", description=__doc__.split("\n")[0])
    ap.add_argument("--root", help="cube root (default s3://<bucket>/<prefix>); a local dir works for tests")
    sub = ap.add_subparsers(dest="what")
    t = sub.add_parser("tiles", help="(default) build tiles.parquet, tiles_coverage.csv and the tile map (png + html) in {root}/_catalog/")
    t.add_argument("--root", default=argparse.SUPPRESS, help="same as before the command")
    sub.add_parser("geometries", help="check that the boxes and boundaries files exist in suyana-dev-tiles; create them if not")
    sub.add_parser("regions", help="append the scene boxes missing from conf/regions.yml (then edit it by hand) and list the regions")
    a = ap.parse_args(argv)
    cfg = C.settings()
    if a.what == "geometries":
        made = ensure_geometries(cfg)
        print("created " + ", ".join(made) if made else "both files exist", f"\n  {cfg['boxes']}\n  {cfg['boundaries']}", sep="")
        return 0
    if a.what == "regions":
        print(f"{seed_regions(cfg)} regions in conf/regions.yml")
        sch = C.scheme(cfg)
        for name, rg in C.regions().items():
            print(f"  {name:<24} {rg['bbox']}  {len(sch.tiles_for_bbox(*rg['bbox']))} tile(s)")
        return 0
    for uri in build_all(cfg, C.root(cfg, a.root)):
        print(f"wrote {uri}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
