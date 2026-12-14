# Daily runner and valid argument values

```bash
python -m tilecube.runner --status [--job JOB]   # per variable: latest day written, earliest day the run would fetch, holes older than the window
python -m tilecube.runner --job JOB [--regions R ... | --tiles T ...] [--days N | --start-date D] [--end-date D]
                          [--variables V ...] [--source S] [--overwrite] [--workers N] [--root DIR | --local-only] [--dry-run]
```

## What it updates by default

Scenes are **not** used. With no `--regions`/`--tiles` it updates **every tile registered as `available` for the job's dataset**, i.e. the tiles a `tilecube backfill -d <dataset> --execute` wrote and validated (`cubes/_catalog/<name>__<version>.parquet`, `status = available`). There is no per-job list of regions, boxes or tiles anywhere: the registry is the list.
- Nothing registered means it stops with "no registered tile to update". Today nothing is registered, because no backfill has run.
- See what it would do first: `--dry-run` prints the dataset, date window and tile names, and runs nothing. It is the authoritative answer.

### Tiles each job will update once its dataset is backfilled

The footprint is 31 tiles (23 land + 8 nino34-only, `cubes/_catalog/tiles.parquet`, built from `cubes/_geometries/scene_boxes.parquet`). A backfill builds a tile from the existing scene stores in `sources/` that reach it and **skips a tile no store reaches**. The scene stores that exist today therefore decide the tiles (checked on S3):

| Job (dataset) | Default window | Tiles updated | Skipped: no scene store reaches them |
|---|---|---|---|
| `cpc` | 45 days | 20 | the 8 nino34 tiles, N18_W119, S12_W044, S42_W089 |
| `era5-cds` | 45 days | 28 (**includes the 8 nino34 tiles**) | N18_W119, S12_W044, S42_W089 |
| `era5-land` | 120 days | 19 | the 8 nino34 tiles, N18_W119, S12_W044, S42_W089, S57_W089 |
| `chirps-v3` | 120 days | 20 | the 8 nino34 tiles, N18_W119, S12_W044, S42_W089 |
| `chirts-era5` | 70 days | 20 | the 8 nino34 tiles, N18_W119, S12_W044, S42_W089 |

nino34 tiles: N03 and S12 x W179, W164, W149, W134. Scene boxes with no scene store for any dataset: `brasil_nordeste`, `brasil_norte`, `chile_norte`, `mexico_norte` (ERA5-Land also lacks `argentina_sur`, `chile_sur`). Tiles that a store only partly reaches are updated, but the part no store covered stays NaN until that scene is produced and the tile is backfilled again. `chirts` v1.0 has no daily job.

## Starting from scratch: `--init`

```bash
python -m tilecube runner --job cpc --init --dry-run     # lists the tiles it would create (default: the 23 land tiles; era5 also nino34, `ocean: true` in conf/cube.yml)
python -m tilecube runner --job cpc --init               # 1) create every missing store, fill only the last --days (CPC 45) and register
python -m tilecube runner --job cpc --start-date 1979-01-01 --end-date 1989-12-31   # 2) fill history, no --init, in slices
```
- `--init` does download: a store needs one real file to learn its grid, and a tile is registered only once it holds a day. It downloads the usual window, not the history, unless you pass `--start-date`.
- Every store is created with the **full time axis**, from the dataset's `start` (CPC 1979-01-01) to today + 1 year, whatever window you pass. Days not downloaded yet are unwritten NaN and are not in the ledger.
- Without `--init` the runner touches only registered tiles, with any `--start-date/--end-date` inside the axis (earlier or later); past the axis end it is extended automatically. A day before the dataset `start` needs a rebuild.
- CPC reads **whole annual files** (one per variable and year, ~63 MB) in every mode: each file is downloaded once per run and every tile crops it. They live in `TILEGEN_WORKDIR`; if unset it is a temp dir deleted at the end, so set it to keep them between runs (a later run then sends If-Modified-Since and past years come back 304).
- `--init` does not compare against anything (there is no scene store); `backfill` does.

## Valid values

| Argument | Valid values | Where they are defined |
|---|---|---|
| `--job` | `cpc`, `era5-cds`, `era5-land`, `chirps-v3`, `chirts-era5` (`chirps` v2 and `cobertura` no longer exist) | `conf/cube.yml` |
| dataset behind the job | `cpc`, `era5` (job `era5-cds`), `era5-land`, `chirps-v3`, `chirts-era5` | `conf/datasets/<dataset>.yml`, listed in `conf/cube.yml` |
| `--tiles` | names like `N03_W074_15deg` (SW corner, 15 deg). Must be registered, otherwise they are ignored. See them: `tilecube catalog` (`tiles_coverage.csv` and `tiles_map.html`) | footprint in `cubes/_catalog/tiles.parquet`; grid in `conf/grid.yml` |
| `--regions` | names in `conf/regions.yml` (bbox `[W, S, E, N]`); the registered tiles that bbox touches are updated. Add a region by adding an entry | `conf/regions.yml` (seed with `tilecube catalog regions`) |
| `--variables` | the dataset's variables (below). Default: the job's list, or all of the dataset if the job has none | `variables:` in the dataset yaml |
| `--source` | `http_geotiff`, `ftp_geotiff`, `era5_cds`, `era5_edh`, `era5_arco_geo`, `era5_arco_time`, `cfs_ncei`, `cfsr_gdex`, `cpc_psl`; must fit the dataset (e.g. `era5_edh` or `era5_arco_geo` for ERA5 backfills). Default: the job's, else the dataset's | `tilecube/sources/__init__.py` |
| `--days N` | days back from today (UTC). Default per job: cpc 45, era5-cds 45, era5-land 120, chirps-v3 120, chirts-era5 70 | `days` in `conf/cube.yml` |
| `--start-date`, `--end-date` | `YYYY-MM-DD`. End is still capped at today minus the dataset's `lag_days` | |
| `--root DIR` | where the cube lives. Default `s3://suyana-dev-tiles/cubes`; a local dir is for tests | `bucket`/`prefix` in `conf/storage.yml` |
| `--local-only` | same as `--root <scratch>/cubes` | |
| `--overwrite` | rewrite days already in the ledger (only the selected variables) | |

Variables per dataset: cpc `tmax, tmin`; era5 `t2m_mean, t2m_max, t2m_min, precip_sum, ssrd_sum, fg10_max, swvl1, sd_mean, rsn_mean`; era5-land `snowc_mean, swvl1`; chirps-v3 `precip_rnl, precip_sat`; chirts-era5 `tmax, tmin`.

## Job defaults

`--job era5-cds` reads 8 variables from the CDS (one shared request); the ARCO (`era5`) and EDH (`era5-edh`) jobs are commented out in cube.yml; `era5-land` uses EDH. Any job takes `--source` / `--variables` for one run. Window, source and variables per job are `conf/cube.yml`; credentials and scratch dir are the environment variables in the docstring of `tilecube/runner.py` (`CDSAPIRC`, `NETRC`, `TILEGEN_WORKDIR`, `TILEGEN_BUCKET`, `TILECUBE_CONF`). The ledger decides what is actually fetched, so rerunning is a no-op once the window is filled.

## Other commands

`tilecube backfill -d DATASET [--tiles ...] [--regions ...] [--execute]` takes the same dataset keys, tile names and region names. `tilecube retrieve get` / `Cube` take dataset keys and region names too.

## Scheduling

On Prefect: see [../deploy/README.md](../deploy/README.md). Exit code is 1 when nothing is registered or any tile fails.
