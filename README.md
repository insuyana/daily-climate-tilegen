# tilecube

Daily climate cube (ERA5, ERA5-Land, CPC, CHIRPS, CHIRTS) as **non-overlapping Zarr tiles** on S3, kept current by a daily job. Design and tile-size analysis: [docs/tiling_plan.md](docs/tiling_plan.md), [docs/tilecube_tiles.png](docs/tilecube_tiles.png).

- Grid: 15 deg tiles, lon edges -119+15k, lat edges 3+15k ([conf/grid.yml](conf/grid.yml); fixed after the first backfill). Names `N03_W074_15deg` (SW corner). Only the footprint of the scene boxes (31 tiles, nino34 included) is stored.
- Layout: `s3://suyana-dev-tiles/cubes/{dataset}/{version}/{tile}.zarr`, ledgers in `.../_ledger/{tile}/`, registry in `cubes/_catalog/`.
- The previous per-scene / COG generator (`tilegen`) and `tilemerge` live in [archive/](archive/README.md); nothing here imports them.

## Layout

```
conf/        every setting, one yml per concern (grid, storage, cube, regions, datasets/<name>)
tilecube/    the package
  cli.py        `tilecube` dispatcher (no logic)
  runner.py     daily update, the Prefect entrypoint
  backfill.py   build + validate + register tiles from the old scene stores
  catalog.py    tile footprint, registry, coverage table and map
  retrieve.py   read a region / bbox / points from the cube
  tune.py       tile size / alignment search
  scheme.py     tile grid maths
  ingest.py     tile pipelines, crop to the owned pixels, backfill of one tile
  pipeline.py   plan (ledger) -> fetch -> write for one tile; one shared request for all tiles
  zarrstore.py  ALL storage I/O: tile stores, ledgers, parquet, zarr open, bytes (S3 or local)
  config.py     loads conf/*.yml, DatasetCfg
  sources/      one module per provider (cpc_psl, era5, edh, arco, http/ftp geotiff, cfs, cfsr)
  utils/        retry, logging
deploy/      Dockerfile and Prefect instructions
docs/        runner reference, tiling plan, tile map
tests/       pytest
archive/     tilegen, tilemerge, Airflow, old docs and tests (see archive/README.md)
```

## Commands

`tilecube` is only a dispatcher: each command is a module with `main(argv)`, and `python -m tilecube.<module>` runs the same code. `tilecube --help` lists them, `tilecube <command> --help` shows the arguments.

| `tilecube ...` | Module | What it does |
|---|---|---|
| `tune` | `tune.py` | tile size / alignment search, configured grid and chunk check, `--plot` map |
| `catalog` (= `catalog tiles`) | `catalog.py` | build everything in `{root}/_catalog/`: `tiles.parquet` (footprint), `tiles_coverage.csv` (datasets registered per tile), `tiles_map.png` / `tiles_map.html` (tile colour = datasets available, regions of `regions.yml` overlaid) |
| `catalog geometries` | `catalog.py` | check the boxes and boundaries files exist in `s3://suyana-dev-tiles/cubes/_geometries/`, create them from the originals if not |
| `catalog regions` | `catalog.py` | append the scene boxes missing from `conf/regions.yml` and list every region with the tiles it touches |
| `backfill -d DS` | `backfill.py` | build, validate and register tiles from the old scene stores (dry run unless `--execute`) |
| `runner --job JOB` | `runner.py` | daily update of registered tiles ([docs/runner.md](docs/runner.md)); the Prefect entrypoint |
| `retrieve get -d DS ...` | `retrieve.py` | save a region / bbox / points; `retrieve locate LON LAT` gives the tile |

```bash
pip install -e .                                   # conf/ is read from the repo; TILECUBE_CONF points elsewhere
tilecube tune --sizes 12 15 --top-edge 33 --west-edge -119 --plot docs/tilecube_tiles.png
tilecube catalog                                   # tiles.parquet + coverage csv + map png/html
tilecube backfill -d cpc                           # dry run; --execute writes, validates and registers; --tiles/--regions to limit
python -m tilecube.runner --job cpc [--regions peru] [--days 5] [--dry-run]   # same as: tilecube runner ...
tilecube retrieve get -d cpc --region peru -v tmax -s 2020-01-01 -e 2020-12-31 -o peru.nc
tilecube retrieve get -d cpc --points pts.csv -o out.parquet   # lon,lat columns
pytest
```
```python
from tilecube.retrieve import Cube
c = Cube()                                  # lazy xarray; Cube("/local/dir") for tests
c.open_region("bolivia", "era5", ["t2m_mean"], slice("2020-01-01", "2020-12-31"))
c.open_bbox("cpc", -80, -5, -70, 5)         # MissingCoverage if a tile is not available (allow_partial=True)
c.open_point("chirps-v3", -70.1, -12.3)     # nearest pixel; also lists of points
```

## Configuration (`conf/`)

| File | What it tweaks |
|---|---|
| `grid.yml` | tile scheme: tile size, origin, tiles ignored when tuning |
| `storage.yml` | bucket (`TILEGEN_BUCKET` overrides it), cube prefix, Zarr chunking, download workers, scene boxes / boundaries files (`<bucket>` is substituted) |
| `cube.yml` | the tiled datasets (pixel size, ocean tiles, old-store prefix) and, under each, its daily jobs (window, variables, source) |
| `regions.yml` | named bboxes (scenes, countries) for `--regions` and `retrieve --region`; add `name: {bbox: [W, S, E, N]}` |
| `datasets/<name>.yml` | each provider dataset: URLs / CDS request, variables, lag, start |

`--root DIR` (or `--local-only` on the runner) redirects everything to a local directory.

## Deploy

On the shared Prefect platform `python -m tilecube.runner` is enough as the entrypoint: see [deploy/README.md](deploy/README.md).
