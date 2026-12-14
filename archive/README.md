# archive

Everything from before the move to `tilecube`. Nothing outside `archive/` imports it and it is not installed by `pyproject.toml`; it is kept for reference and for rebuilding the old per-scene stores. To run it, put this folder on the path (`PYTHONPATH=archive`) with the dependencies of `requirements.txt`.

| Folder | What it contains |
|---|---|
| `tilegen/` | The original generator: one Zarr store per (dataset, scene) or per-date COG mosaics. CLI (`tilegen run/plan/verify/rechunk/extract-points ...`), COG tiler, `points.py` (hourly series at points), scene config (`conf/scenes.yaml`) and the `JOBS` runner. The parts `tilecube` still needs (zarr store, pipeline, sources, config) were copied into `tilecube/` and edited there; these copies are untouched. |
| `tilemerge/` | One-off migration that rebuilt the scene stores on new scene boxes (see its `README.md`, `MIGRATION_PLAN.md`). |
| `deploy/` | The Airflow stack (`airflow/`: docker-compose and DAG that called the `tilegen` CLI), the GitHub workflow (`tilegen-workflow.yml`) and `publicar_docs.py` (coverage + catalog to the bucket). Replaced by Prefect, see `../deploy/README.md`. |
| `docs/` | Docs of the scene-based pipeline: coverage and catalog generators and outputs, scenes map, ETL reference docx, `TESTING_RUNNER.md`. |
| `tests/` | Tests of archived code only (`points`, tile grid, old runner, HTTP crop/shared-download tests of the old CLI). |
| `README-tilegen.md` | The old top-level README. |
