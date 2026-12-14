"""Configuration: the YAML files of /conf (override the folder with TILECUBE_CONF) and the dataset model."""
from __future__ import annotations

import datetime as dt
import os
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, ConfigDict

CONF = Path(os.environ.get("TILECUBE_CONF") or Path(__file__).resolve().parent.parent / "conf")


class VariableCfg(BaseModel):
    model_config = ConfigDict(extra="allow")
    units: Optional[str] = None
    # Per-variable override of the dataset horizon, for a variable that comes by another route than the rest
    # (era5 has lag_days: 6 from the CDS, but swvl1 only exists in the EDH mirror, updated once a month).
    missing_after_days: Optional[int] = None


class DatasetCfg(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    version: str
    description: str = ""
    source: str
    temporal: str = "daily"
    start: dt.date
    end: Optional[dt.date] = None
    lag_days: int = 0
    # Days to wait before a day missing at the source counts as permanently missing. The ledger cannot tell
    # "does not exist" from "not published yet"; only time separates them. Unset -> lag_days + 30; negative -> never
    # final (the absence is asked again every run).
    missing_after_days: Optional[int] = None
    nodata: Optional[float] = None
    # One window [minx, miny, maxx, maxy] asked from the source instead of one per tile. For queued APIs (CDS) the
    # cost is the NUMBER of requests; see sources/era5.py.
    cds_fetch_area: Optional[list[float]] = None
    variables: dict[str, VariableCfg]


def load(name: str) -> dict:
    return yaml.safe_load((CONF / name).read_text())


def settings() -> dict:
    """Merge grid.yml and storage.yml into one flat dict.

    Returns:
        dict (`TILEGEN_BUCKET` replaces `bucket`; `<bucket>` and `<prefix>` are filled in every string).
    """
    cfg = {**load("grid.yml"), **load("storage.yml")}
    cfg["bucket"] = os.environ.get("TILEGEN_BUCKET") or cfg["bucket"]
    fill = lambda v: v.replace("<bucket>", cfg["bucket"]).replace("<prefix>", cfg["prefix"]) if isinstance(v, str) else v
    return {k: fill(v) for k, v in cfg.items()}


def datasets() -> dict:
    """Read conf/cube.yml.

    Returns:
        dict dataset key -> {res, ocean?, scenes_prefix?} (jobs left out).
    """
    return {k: {f: v for f, v in d.items() if f != "jobs"} for k, d in load("cube.yml").items()}


def jobs() -> dict:
    """Read the jobs of conf/cube.yml.

    Returns:
        dict job -> {dataset, days, variables?, source?}.
    """
    return {j: {"dataset": k, **spec} for k, d in load("cube.yml").items() for j, spec in (d.get("jobs") or {}).items()}


def regions() -> dict:
    """Read conf/regions.yml.

    Returns:
        dict region name -> {bbox: [W, S, E, N], type}.
    """
    return load("regions.yml")["regions"] or {}


def load_dataset(name: str) -> DatasetCfg:
    """Read conf/datasets/<name>.yml.

    Raises:
        FileNotFoundError: unknown dataset (the message lists the known ones).
    """
    path = CONF / "datasets" / f"{name}.yml"
    if not path.exists():
        raise FileNotFoundError(f"unknown dataset {name!r}: {', '.join(sorted(p.stem for p in path.parent.glob('*.yml')))}")
    return DatasetCfg(**yaml.safe_load(path.read_text()))


def root(cfg: dict, override: str | None = None) -> str:
    """Base URI of the cube.

    Args:
        cfg: settings; override: a path or s3:// URI instead of the default.
    Returns:
        str without trailing slash.
    """
    return (override or f"s3://{cfg['bucket']}/{cfg['prefix']}").rstrip("/")


def scheme(cfg: dict):
    """The configured tile Scheme.

    Args:
        cfg: settings.
    Returns:
        Scheme.
    """
    from .scheme import Scheme
    return Scheme(cfg["tile_deg"], cfg["origin"])
