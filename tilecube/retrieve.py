"""Read the cube (`python -m tilecube.retrieve {get,locate}`): registered regions, bounding boxes and points. Lazy (dask); nothing is computed here.

A request is resolved through the catalogs: tiles for the box -> registry (status available) -> open only those
stores -> pick variables and time first -> keep the pixels whose centre is inside the box -> concat tiles.
Native coordinates are kept; nothing is regridded or interpolated.
"""
from __future__ import annotations

import argparse
import json
import sys

import numpy as np
import pandas as pd
import xarray as xr

from . import catalog, config as C, zarrstore as zs
from .config import load_dataset
from .scheme import EPS, norm_lon


class MissingCoverage(Exception):
    """Some tiles of the request are not registered for the dataset (or are not available)."""

    def __init__(self, tiles):
        self.tiles = sorted(tiles)
        super().__init__(f"tiles not available: {', '.join(self.tiles)} (allow_partial=True returns what exists)")


class Cube:
    """Lazy reader of the tile cube (xarray + dask; nothing is read until you compute).

    Args:
        root: cube root; default s3://<bucket>/<prefix> from conf/storage.yml, or a local dir.

    Use:
        cube = Cube(); ds = cube.open_region("bolivia", "cpc", ["tmax"], slice("2020", "2020"))
    """
    def __init__(self, root: str | None = None):
        self.cfg = C.settings()
        self.root = C.root(self.cfg, root)
        self.sch = C.scheme(self.cfg)

    # --- resolution ---------------------------------------------------------
    def _dataset(self, dataset: str):
        if dataset not in C.datasets():
            raise ValueError(f"unknown dataset {dataset!r}; choose from {', '.join(C.datasets())}")
        return load_dataset(dataset)

    def _registry(self, dcfg) -> pd.DataFrame:
        reg = catalog.read_registry(self.root, dcfg.name, dcfg.version)
        return reg[reg.status == "available"].set_index("tile")

    def _open(self, row, variables, time):
        ds = zs.open_zarr(row.storage_uri)
        if variables:
            bad = [v for v in variables if v not in ds.data_vars]
            if bad:
                raise ValueError(f"variable(s) {bad} not in {row.storage_uri}; has {list(ds.data_vars)}")
            ds = ds[list(variables)]
        return ds.sel(time=time) if time is not None else ds

    # --- requests -------------------------------------------------------------
    def open_region(self, name: str, dataset: str, variables=None, time=None, allow_partial=False) -> xr.Dataset:
        """Open a registered region (conf/regions.yml) from the cube.

        Args:
            name: region name.
            dataset: key in conf/cube.yml (cpc, era5, era5-land, chirps-v3, chirts-era5, chirts).
            variables: list of variables, default all.
            time: slice or label on time, e.g. slice("2020-01-01", "2020-12-31").
            allow_partial: if tiles are missing, return what exists (listed in attrs["missing_tiles"]).
        Returns:
            xr.Dataset (time, latitude, longitude), lazy; attrs `tiles` and `missing_tiles`.
        Raises:
            KeyError unknown region; MissingCoverage if tiles are not available.
        """
        regions = C.regions()
        if name not in regions:
            raise KeyError(f"unknown region {name!r}; registered: {', '.join(regions)}")
        return self.open_bbox(dataset, *regions[name]["bbox"], variables=variables, time=time, allow_partial=allow_partial)

    def open_bbox(self, dataset, west, south, east, north, variables=None, time=None, allow_partial=False) -> xr.Dataset:
        """Open the pixels whose centre lies in a closed lon/lat box.

        Args:
            dataset: dataset key.
            west, south, east, north: box in degrees (lon may be 0-360).
            variables: list of variables, default all.
            time: slice or label on time.
            allow_partial: return what exists if some tiles are missing.
        Returns:
            xr.Dataset, lazy, native grid (no regridding); attrs `tiles` and `missing_tiles`.
        Raises:
            MissingCoverage if tiles are not available.
        """
        dcfg = self._dataset(dataset)
        west, east = norm_lon(west), norm_lon(east)
        names = self.sch.tiles_for_bbox(west, south, east, north)
        reg = self._registry(dcfg)
        missing = [t for t in names if t not in reg.index]
        if missing and not (allow_partial and len(missing) < len(names)):
            raise MissingCoverage(missing)
        parts = []
        for t in (t for t in names if t in reg.index):
            ds = self._open(reg.loc[t], variables, time)
            lat, lon = ds.latitude.values, ds.longitude.values
            ds = ds.isel(latitude=np.flatnonzero((lat >= south - EPS) & (lat <= north + EPS)),
                         longitude=np.flatnonzero((lon >= west - EPS) & (lon <= east + EPS)))
            if ds.latitude.size and ds.longitude.size:  # a corner tile may own no pixel centre of the box
                parts.append(ds)
        if not parts:
            raise MissingCoverage(names)
        parts = xr.align(*parts, join="inner", exclude=["latitude", "longitude"])  # tiles can differ in time length
        out = xr.combine_by_coords(parts, join="exact", combine_attrs="drop_conflicts")
        out.attrs.update(tiles=[t for t in names if t in reg.index], missing_tiles=missing)
        return out

    def locate(self, lon: float, lat: float, dataset: str | None = None) -> dict:
        """Find the tile that holds a coordinate.

        Args:
            lon, lat: degrees.
            dataset: if given, also report whether the tile is available for it.
        Returns:
            dict: tile, bounds [W, S, E, N] and, with dataset, available (bool).
        """
        tile = self.sch.tile_at(lon, lat)
        out = {"tile": tile, "bounds": self.sch.bounds(*self.sch.parse(tile))}
        if dataset:
            out["available"] = tile in self._registry(self._dataset(dataset)).index
        return out

    def open_point(self, dataset, lon, lat, variables=None, time=None) -> xr.Dataset:
        """Values at the nearest pixel (within one native pixel) for one or many points.

        Args:
            dataset: dataset key.
            lon, lat: a number or equal-length sequences.
            variables: list of variables, default all.
            time: slice or label on time.
        Returns:
            xr.Dataset with dim `point` in input order and coords tile, lon_req, lat_req.
        Raises:
            MissingCoverage if a point's tile is not available; ValueError if a point is off the data.
        """
        dcfg = self._dataset(dataset)
        lons, lats = np.atleast_1d(lon).astype(float), np.atleast_1d(lat).astype(float)
        if lons.shape != lats.shape:
            raise ValueError("lon and lat must have the same length")
        reg = self._registry(dcfg)
        tiles = np.array([self.sch.tile_at(x, y) for x, y in zip(lons, lats)])
        if set(tiles) - set(reg.index):
            raise MissingCoverage(set(tiles) - set(reg.index))
        parts, order = [], []
        for t in dict.fromkeys(tiles):
            sel = np.flatnonzero(tiles == t)
            row = reg.loc[t]
            ds = self._open(row, variables, time)
            try:
                p = ds.sel(latitude=xr.DataArray(lats[sel], dims="point"), longitude=xr.DataArray(norm_lon_arr(lons[sel]), dims="point"),
                           method="nearest", tolerance=float(row.resolution))
            except KeyError as exc:
                raise ValueError(f"point outside the data of {t}: {exc}") from exc
            parts.append(p.assign_coords(tile=("point", [t] * sel.size)))
            order.append(sel)
        out = xr.concat(parts, dim="point")
        out = out.isel(point=np.argsort(np.concatenate(order)))
        return out.assign_coords(lon_req=("point", lons), lat_req=("point", lats))


def norm_lon_arr(a):
    return np.array([norm_lon(x) for x in a])


def get(dataset, out, root=None, region=None, bbox=None, points=None, lon=None, lat=None,
        variables=None, start=None, end=None, allow_partial=False) -> str:
    """Retrieve one region, bbox or set of points and save it to a file.

    Args:
        dataset: dataset key.
        out: output path; .nc for region/bbox, .csv or .parquet for points.
        root: cube root (default S3).
        region / bbox (W, S, E, N) / points (CSV with lon,lat) / lon+lat: exactly one selector.
        variables, start, end: variables and date strings.
        allow_partial: tolerate missing tiles.
    Returns:
        the output path.
    """
    if sum(x is not None for x in (region, bbox, points, lon)) != 1:
        raise ValueError("give exactly one of --region, --bbox, --points, --lon/--lat")
    cube = Cube(root)
    time = slice(start, end) if (start or end) else None
    if region or bbox:
        ds = (cube.open_region(region, dataset, variables, time, allow_partial) if region else
              cube.open_bbox(dataset, *bbox, variables=variables, time=time, allow_partial=allow_partial))
        ds.to_netcdf(out)
        return out
    if points:
        df = pd.read_csv(points)
        lons, lats = df["lon"].values, df["lat"].values
    else:
        lons, lats = [lon], [lat]
    frame = cube.open_point(dataset, lons, lats, variables, time).to_dataframe().reset_index()
    zs.write_bytes(out, frame.to_csv(index=False).encode()) if out.endswith(".csv") else zs.write_parquet(out, frame, index=False)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tilecube retrieve", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="what", required=True)
    g = sub.add_parser("get", help="retrieve a registered region, a bbox or points and save them")
    g.add_argument("-d", "--dataset", required=True)
    one = g.add_mutually_exclusive_group(required=True)
    one.add_argument("--region", help="name in conf/regions.yml")
    one.add_argument("--bbox", nargs=4, type=float, metavar=("W", "S", "E", "N"))
    one.add_argument("--points", help="CSV with lon,lat columns")
    one.add_argument("--lon", type=float, help="single point (with --lat)")
    g.add_argument("--lat", type=float)
    g.add_argument("-v", "--variables", nargs="+")
    g.add_argument("-s", "--start")
    g.add_argument("-e", "--end")
    g.add_argument("--allow-partial", action="store_true", help="list missing tiles in attrs instead of raising")
    g.add_argument("-o", "--out", required=True, help=".nc for regions/bboxes; .parquet or .csv for points")
    l = sub.add_parser("locate", help="tile that holds a coordinate (and whether a dataset has it)")
    l.add_argument("lon", type=float)
    l.add_argument("lat", type=float)
    l.add_argument("-d", "--dataset")
    for p in (g, l):
        p.add_argument("--root", help="cube root (default s3://<bucket>/<prefix>); a local dir works for tests")
    a = ap.parse_args(argv)
    if a.what == "locate":
        print(json.dumps(Cube(a.root).locate(a.lon, a.lat, a.dataset), default=str))
        return 0
    if (a.lon is None) != (a.lat is None):
        ap.error("--lon and --lat go together")
    try:
        print(f"wrote {get(a.dataset, a.out, a.root, a.region, a.bbox, a.points, a.lon, a.lat, a.variables, a.start, a.end, a.allow_partial)}")
    except (ValueError, MissingCoverage) as exc:
        raise SystemExit(str(exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
