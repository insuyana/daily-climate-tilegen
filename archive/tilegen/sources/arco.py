"""ERA5 via the ECMWF ARCO Zarr mirror (arco.datastores.ecmwf.int), authenticated with the CDS key.

Same idea as the EDH mirror (era5_edh): a granule is one (variable, year) slice read
straight from a Zarr store of HOURLY fields and aggregated locally to daily values, so
there is no request queue. The window rules (max/min/mean over 00-23 UTC of day D, sums over
01:00 D .. 00:00 D+1) are the parent's and follow the CDS daily-statistics convention.

Credentials: the CDS key already used by era5_cds, from $CDSAPI_KEY or ~/.cdsapirc
($CDSAPI_RC points elsewhere), sent as a Bearer token.

Two sources, same data, different chunking of the store:

- ``era5_arco_geo`` (``arco_geo_store``): geoChunked, fast for a bbox over a long time range.
- ``era5_arco_time`` (``arco_time_store``): timeChunked, fast for global maps / many pixels, few days.

Dataset YAML: both store URLs and, per variable, ``arco_variable`` +
``arco_statistic`` ("max", "min", "mean" or "sum"). Variables without ``arco_variable``
are skipped with a warning; fetch them with another source.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from .edh import Era5EdhSource


def cds_key() -> str:
    key = os.environ.get("CDSAPI_KEY")
    if key:
        return key
    rc = Path(os.environ.get("CDSAPI_RC") or "~/.cdsapirc").expanduser()
    if not rc.exists():
        raise RuntimeError(f"no CDS key: set CDSAPI_KEY or create {rc}")
    # like cdsapi: the last `key:` line wins; commented ones (`#key:`) don't match
    keys = [m.group(1) for m in re.finditer(r"^\s*key\s*:\s*(\S+)", rc.read_text(), re.M)]
    if not keys:
        raise RuntimeError(f"no `key:` line in {rc}")
    return keys[-1]


class Era5ArcoSource(Era5EdhSource):
    """Base: subclasses say which store (`_store_field`) and name their cache files (`_prefix`)."""
    _store_field = "arco_geo_store"

    def _storage_options(self):
        return {"headers": {"Authorization": f"Bearer {cds_key()}"}, "client_kwargs": {"trust_env": True}}

    def _end_stamped(self, granule, stat):
        # fg10 is "since previous post-processing": stamped at the end of the hour like tp, so its CDS day is 01:00..00:00
        return stat == "sum" or bool(getattr(self.cfg.variables[granule.variable], "arco_end_stamped", False))

    def _hourly_url(self):
        return getattr(self.cfg, self._store_field)

    def _mapping(self, v):
        vcfg = self.cfg.variables[v]
        var = getattr(vcfg, "arco_variable", None)
        if not var:
            return None
        stat = getattr(vcfg, "arco_statistic", None)
        if stat not in ("max", "min", "sum", "mean"):
            raise ValueError(f"{v}: arco_statistic must be 'max', 'min', 'sum' or 'mean'")
        return "hourly", var, stat

    def _read_hourly(self, granule, evar, stat):
        # ARCO stores latitude ascending; CDS/EDH descending, and the writer compares grids in order
        return super()._read_hourly(granule, evar, stat).sortby("latitude", ascending=False)


class Era5ArcoGeoSource(Era5ArcoSource):
    _prefix, _store_field = "arco_geo", "arco_geo_store"


class Era5ArcoTimeSource(Era5ArcoSource):
    _prefix, _store_field = "arco_time", "arco_time_store"
