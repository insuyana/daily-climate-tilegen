"""Tile grid: edges at origin + k*deg, names from the SW corner, ownership by pixel centre.

A pixel belongs to the tile whose half-open box [west, east) x [south, north) holds its centre.
All checks go through integer indices (with a 1e-6 tolerance), never float comparisons of edges.
"""
from __future__ import annotations

import math
import re

import numpy as np

EPS = 1e-6
_NAME = re.compile(r"([NS])(\d{2})_([EW])(\d{3})_(\d+)deg")


class Scheme:
    """The tile grid: square tiles of `deg` degrees with edges at origin + k*deg.

    Args:
        deg: tile size in degrees.
        origin: (lon edge, lat edge) of any tile corner.
    """
    def __init__(self, deg: int = 15, origin=(-119, 3)):
        # shortcut: whole-degree tiles and edges only, so names have no decimals; widen the name format if ever needed
        if deg != int(deg) or any(o != int(o) for o in origin):
            raise ValueError("tile_deg and origin must be whole degrees")
        self.deg, self.ox, self.oy = int(deg), int(origin[0]), int(origin[1])

    def idx(self, v, axis: int):
        """Tile index of coordinate(s) v along lon (0) or lat (1)."""
        o = (self.ox, self.oy)[axis]
        return np.floor((np.asarray(v, dtype=float) - o) / self.deg + EPS).astype(int)

    def bounds(self, ix: int, iy: int):
        """Bounds of a tile.

        Args:
            ix, iy: tile indices.
        Returns:
            (west, south, east, north).
        """
        d = self.deg
        return (self.ox + ix * d, self.oy + iy * d, self.ox + (ix + 1) * d, self.oy + (iy + 1) * d)

    def name(self, ix: int, iy: int) -> str:
        """Tile name from indices, e.g. N03_W074_15deg (SW corner).

        Args:
            ix, iy: tile indices.
        Returns:
            str.
        """
        w, s, _, _ = self.bounds(ix, iy)
        return f"{'N' if s >= 0 else 'S'}{abs(s):02d}_{'E' if w >= 0 else 'W'}{abs(w):03d}_{self.deg}deg"

    def parse(self, name: str):
        """Tile indices from a tile name.

        Args:
            name: e.g. N03_W074_15deg.
        Returns:
            (ix, iy).
        """
        m = _NAME.fullmatch(name)
        if not m or int(m[5]) != self.deg:
            raise ValueError(f"not a {self.deg} deg tile name: {name!r}")
        lat = int(m[2]) * (1 if m[1] == "N" else -1)
        lon = int(m[4]) * (1 if m[3] == "E" else -1)
        return int(self.idx(lon, 0)), int(self.idx(lat, 1))

    def tiles_for_bbox(self, west, south, east, north) -> list[str]:
        """Tiles owning at least one point of a closed box.

        Args:
            west, south, east, north: degrees.
        Returns:
            list of tile names.
        Raises:
            ValueError if the box crosses the antimeridian.
        """
        west, east = norm_lon(west), norm_lon(east)
        if west > east:
            # shortcut: no antimeridian-crossing boxes (the footprint is the Americas); split in two when needed
            raise ValueError("bbox crosses the antimeridian: split it into two boxes")
        if south > north:
            raise ValueError(f"south {south} is above north {north}")
        if not (-90 <= south and north <= 90):
            raise ValueError("latitude must be within [-90, 90]")
        x0, x1 = self.idx([west, east], 0)
        y0, y1 = self.idx([south, north], 1)
        return [self.name(i, j) for j in range(y1, y0 - 1, -1) for i in range(x0, x1 + 1)]

    def tile_at(self, lon, lat) -> str:
        """Name of the tile that owns a coordinate.

        Args:
            lon, lat: degrees (lon may be 0-360).
        Returns:
            str.
        """
        return self.name(int(self.idx(norm_lon(lon), 0)), int(self.idx(lat, 1)))

    def lattice(self, ix: int, iy: int, res: float, frac_lon: float, frac_lat: float):
        """Pixel centres a tile owns, lat descending. `frac` is the centre offset in pixels (0 or 0.5)."""
        w, s, e, n = self.bounds(ix, iy)

        def axis(lo, hi, frac):
            a = math.ceil(lo / res - frac - EPS)
            b = math.ceil(hi / res - frac - EPS)
            return np.round((np.arange(a, b) + frac) * res, 4)

        return axis(s, n, frac_lat)[::-1], axis(w, e, frac_lon)


def norm_lon(lon: float) -> float:
    """[0, 360] -> [-180, 180]; anything else outside [-180, 180] is an error."""
    if lon > 180 and lon <= 360:
        lon -= 360
    if not -180 <= lon <= 180:
        raise ValueError(f"longitude {lon} outside [-180, 180] (or [0, 360])")
    return lon
