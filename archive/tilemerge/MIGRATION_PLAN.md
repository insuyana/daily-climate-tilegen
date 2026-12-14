# Migration plan: old scene boxes -> `scene_boxes.parquet`

## Scope
- Datasets: era5 (`era5/daily-stats`), era5-land (`era5-land/daily-stats`), cpc (`cpc/v1.0`), chirts (`chirts/v1.0`), chirps-v3 (`chirps/v3.0`). chirps v2, cfs and cfsr are untouched.
- New boxes: `s3://suyana-dev-pricing/geometries/scene_boxes.parquet` (23 scenes). Old boxes: `bounding_boxes_catalog.parquet` (21 scenes).
- Output: `s3://suyana-dev-tiles/sources/{dataset}/{version}/{scene}.zarr` (new prefix, so nothing is overwritten and no delete permission is needed; rollback is not switching tilegen over).

## Mapping (`conf/scene_map.yaml`, from `tilemerge plan`)
| New scene | Old sources (priority order) | Status |
|---|---|---|
| argentina_sur, chile_sur | patagonia | migrate |
| argentina_norte | argentina_norte, chile_norte_centro, patagonia | migrate |
| brasil_centro_oeste | brasil_centro_sudeste, brasil_amazonia, brasil_nordeste | migrate |
| brasil_sur | brasil_sur | migrate |
| mexico_sur | mexico_sur | migrate |
| ecuador | ecuador_galapagos | migrate |
| antillas_menores | antillas_menores, colombia, antillas_mayores | migrate |
| bolivia, colombia, peru, paraguay, uruguay, venezuela, centroamerica, guayanas, antillas_mayores, nino34 | same name | migrate |
| brasil_sudeste (29% uncovered), chile_norte (25%), mexico_norte (8%), brasil_norte (2.7%), brasil_nordeste (1%) | partial | **skipped, untouched** |

Skipped scenes have area outside every old store. They stay on the old stores until that area is downloaded with tilegen, then re-run `plan`.

## Rollout
1. `tilemerge plan --check-stores`, review `scene_map.yaml`.
2. Pilot (done for era5): argentina_sur and chile_sur. `verify` passed. Timings below.
3. Same two scenes on the other four datasets, review timings and `verify`.
4. All other `migrate` scenes, per dataset.
5. `tilemerge export-scenes`, then set tilegen `s3.prefix: sources` and the new scene list.

## Pilot timings (argentina_sur and chile_sur, source patagonia; from `timings.csv`)
| Dataset | Scene | Shape (time x lat x lon) | Open | Slice+merge | Write | Ledger | Objects | Size |
|---|---|---|---|---|---|---|---|---|
| era5 | argentina_sur | 31973x55x42 | 0.6 s | 0.03 s | 101 s | 1.6 s | 3198 | 649 MB |
| era5 | chile_sur | 31973x51x39 | 0.7 s | 0.03 s | 104 s | 1.4 s | 3198 | 595 MB |
| cpc | argentina_sur | 17769x28x21 | 0.8 s | 0.01 s | 13 s | 0.3 s | 114 | 62 MB |
| cpc | chile_sur | 17769x25x20 | 0.2 s | 0.00 s | 11 s | 0.2 s | 114 | 55 MB |
| chirts-era5 | argentina_sur | 17129x270x205 | 0.2 s | 0.02 s | 133 s | 0.3 s | 5938 | 3.79 GB |
| chirts-era5 | chile_sur | 17129x250x190 | 0.2 s | 0.03 s | 127 s | 0.3 s | 4528 | 3.68 GB |
| chirps-v3 | argentina_sur | 17004x270x205 | 0.2 s | 0.03 s | 120 s | 0.3 s | 5938 | 2.31 GB |
| chirps-v3 | chile_sur | 17004x250x190 | 0.2 s | 0.03 s | 111 s | 0.3 s | 4528 | 2.49 GB |

Write time dominates everywhere; open, slice and ledger together are about 1-2 s. `verify` passed on all 8 stores (identical values to the source, regular grids, latitude descending). Not run yet: era5-land and chirts v1.0 (both in the plan). `chirts-era5` is `chirts/experimental`, added to `conf/migration.yaml`. The argentina_sur era5 write time is from the `--resume` run (the first run failed on the last time block, since fixed).

## Notes
- The time axis is copied from the sources (era5 starts 1940 and is pre-allocated to 2027, mostly NaN), so tilegen's incremental updates keep working.
- chirps is NaN south of 50 degrees S: argentina_sur and chile_sur are partly NaN for it. That is a source limit.
- `fg10_max` has a shorter written range than the other era5 variables, so random verification days can be NaN in both source and output.
