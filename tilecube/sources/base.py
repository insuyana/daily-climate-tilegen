"""Base classes for data sources.

A *granule* is the unit of download (one HTTP file, one CDS request).
Fetching a granule yields *assets*: single-variable, single-date rasters
ready for tiling. To add a new source, subclass DataSource, implement
``granules()`` and ``fetch()``, and register it in sources/__init__.py.
"""
from __future__ import annotations

import datetime as dt
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np
import rioxarray  # noqa: F401  (registers the .rio accessor)
import xarray as xr

from ..config import DatasetCfg

# netCDF4/HDF5 is not thread-safe, not even across distinct files: every netCDF open or write in threaded code
# must hold this lock.
nc_lock = threading.Lock()


@dataclass
class Granule:
    key: str                 # human-readable id, e.g. "chirps:precip:2024-01-15"
    variable: str
    dates: list


@dataclass
class Asset:
    variable: str
    date: dt.date
    path: Path                        # local GeoTIFF or NetCDF
    band: int = 1                     # GeoTIFF band
    time_index: Optional[int] = None  # NetCDF time step


class DataSource(ABC):
    #: whether granules can be fetched concurrently (False for queued APIs like CDS)
    parallel_fetch = True

    #: si el archivo descargado sirve para MÁS de una escena, el pipeline no lo
    #: borra al terminar el gránulo: la escena siguiente lo lee del disco en vez
    #: de volver a pedirlo. Sólo lo pone en True una fuente que descarga una
    #: ventana común a todas las escenas (ver Era5CdsSource.cds_fetch_area).
    #: Contrapartida: los archivos quedan en workdir/downloads y hay que podarlos.
    shared_downloads = False

    def __init__(self, cfg: DatasetCfg, workdir: Path):
        self.cfg = cfg
        self.workdir = workdir
        workdir.mkdir(parents=True, exist_ok=True)

    def share_between_scenes(self) -> None:
        """Llamado cuando la corrida tiene más de una escena. Una fuente cuyo
        archivo es global (el mismo para todas) lo activa: baja una vez y cada
        escena recorta del disco. Por defecto no hace nada."""

    def release(self) -> None:
        """Llamado al terminar la corrida: borra lo que quedó guardado para las
        escenas siguientes (ver ``shared_downloads``). Por defecto no hace nada."""

    @abstractmethod
    def granules(self, variables: list[str], dates: list) -> list[Granule]:
        """Split the requested (variables x dates) into download units."""

    @abstractmethod
    def fetch(self, granule: Granule) -> list[Asset]:
        """Download one granule; return the assets it contains.

        Raise FileNotFoundError if the granule does not exist at the source
        (e.g. date not yet published) — the pipeline logs and skips it.
        """


def _prepare(ds, asset):
    """Select the data variable and time step; normalize lons to [-180, 180]."""
    spatial_y = {"latitude", "lat", "y"}
    spatial_x = {"longitude", "lon", "x"}
    var = next(v for v in ds.data_vars if spatial_y & set(ds[v].dims) and spatial_x & set(ds[v].dims))
    da = ds[var]
    tdim = next((d for d in ("valid_time", "time") if d in da.dims), None)
    if tdim is not None:
        da = da.isel({tdim: asset.time_index})
    lon = next(c for c in ("longitude", "lon", "x") if c in da.coords)
    lat = next(c for c in ("latitude", "lat", "y") if c in da.coords)
    if float(da[lon].max()) > 180:
        da = da.assign_coords({lon: ((da[lon] + 180) % 360) - 180}).sortby(lon)
    da = da.rio.set_spatial_dims(x_dim=lon, y_dim=lat)
    return da.rio.write_crs("EPSG:4326")


def asset_to_dataarray(asset, dcfg, bbox) -> xr.DataArray:
    """Read a fetched asset (GeoTIFF or NetCDF) as a (latitude, longitude) float32 DataArray, NaN nodata, clipped to bbox."""
    if asset.path.suffix in (".nc", ".nc4"):
        with nc_lock, xr.open_dataset(asset.path) as ds:
            da = _prepare(ds, asset).load()
        nd = None  # NetCDF sources carry NaN already
    else:
        da = rioxarray.open_rasterio(asset.path).squeeze("band", drop=True)
        nd = dcfg.nodata if dcfg.nodata is not None else da.rio.nodata
    da = da.rio.clip_box(*bbox).astype("float32")
    if nd is not None and not np.isnan(nd):
        da = da.where(da != np.float32(nd))
    da = da.rename({da.rio.x_dim: "longitude", da.rio.y_dim: "latitude"})
    return da.reset_coords(drop=True)
