# Deploy on the shared Prefect platform (`/srv/prefect`)

`python -m tilecube.runner` is enough as the job entrypoint: the platform clones the branch, builds a venv, runs `pip install -r requirements.txt` and then `pip install -e .`, and runs `python -m <module>`. The editable install is what makes `/conf` reachable (the yml files are not packaged); with any other install set `TILECUBE_CONF` to a copy of the folder. `python -m tilecube.runner` and `python -m tilecube runner` behave the same.

```bash
prefect-job add --name <you>-tilecube-cpc --repo <org>/daily-climate-tilegen --branch <branch> \
  --file tilecube.runner --python 3.12 --cron "0 9 * * *" --timezone UTC -- --job cpc
```
- `--python 3.12` is required: the pinned `requirements.txt` does not install on the platform's default 3.10.
- The branch must contain `tilecube/` and `conf/` (push it first). The platform clones from GitHub.
- One job per entry of `conf/cube.yml` (`cpc`, `era5-cds`, `era5-land`, `chirps-v3`, `chirts-era5`), with its own `--cron`.
- ERA5 jobs need the CDS credentials as job secrets `CDSAPIRC` (full contents of `~/.cdsapirc`; `\n` becomes a newline). CPC/CHIRPS/CHIRTS need none beyond the instance's S3 role.
- Exit code is 1 when nothing is registered or any tile fails, so the run shows Failed until a backfill (or `--init`) has registered tiles.
- Arguments and defaults: [../docs/runner.md](../docs/runner.md).

## Docker

`Dockerfile` builds the same thing as an image (Python 3.12, pinned `requirements.txt`):

```bash
docker build -f deploy/Dockerfile -t tilecube:dev .
docker run --rm tilecube:dev python -m tilecube.runner --job cpc --dry-run
```

The Airflow setup that used to run `tilegen` is in [../archive/deploy/](../archive/deploy/).
