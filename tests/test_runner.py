"""tilecube.runner: which tiles and days a job updates, the CLI/module entrypoints and the Prefect runtime environment."""
import os
import stat
from datetime import date
from pathlib import Path

import pytest

from tilecube import catalog, cli, config as C, ingest, runner

TODAY = date(2026, 11, 23)


@pytest.fixture
def cube(tmp_path):
    """A local cube root with three cpc tiles registered as available and one still building."""
    for tile, status in (("N03_W074_15deg", "available"), ("N18_W074_15deg", "available"), ("S12_W074_15deg", "available"), ("S12_W089_15deg", "building")):
        catalog.register(str(tmp_path), dict(dataset="cpc", version=C.load_dataset("cpc").version, tile=tile, storage_uri="x",
                                            variables=["tmax"], time_start="2020-01-01", time_end="2020-01-02",
                                            native_crs="EPSG:4326", grid_type="regular", resolution=0.5, status=status))
    return str(tmp_path)


def test_every_job_points_to_a_tiled_dataset():
    """Each job in conf/cube.yml names a dataset that has both a dataset file and a cube.yml entry."""
    for job, spec in C.jobs().items():
        assert spec["dataset"] in C.datasets() and C.load_dataset(spec["dataset"]), job


def test_plan_updates_registered_available_tiles_only(cube):
    """Without --tiles/--regions only `available` tiles are updated, over the job's default window."""
    dataset, names, start, end = runner.plan("cpc", root=cube, today=TODAY)
    assert (dataset, names, end) == ("cpc", ["N03_W074_15deg", "N18_W074_15deg", "S12_W074_15deg"], None)
    assert start == date(2026, 10, 9)  # 45 days


def test_plan_tiles_and_regions_restrict_the_selection(cube):
    """--tiles keeps the named registered tiles; --regions keeps the registered tiles its bbox touches."""
    assert runner.plan("cpc", tiles=["N03_W074_15deg", "S12_W089_15deg"], root=cube, today=TODAY)[1] == ["N03_W074_15deg"]
    assert runner.plan("cpc", regions=["peru"], root=cube, today=TODAY)[1] == ["S12_W074_15deg"]
    with pytest.raises(ValueError, match="atlantis"):
        runner.plan("cpc", regions=["atlantis"], root=cube)


def test_plan_dates_replace_days_and_are_validated(cube):
    """--start-date replaces --days; an end before the start is rejected."""
    assert runner.plan("era5", root=cube, days=3, today=TODAY)[2] == date(2026, 11, 20)
    assert runner.plan("cpc", root=cube, start_date=date(2020, 1, 1), end_date=date(2020, 1, 5))[2:] == (date(2020, 1, 1), date(2020, 1, 5))
    with pytest.raises(ValueError, match="before start"):
        runner.plan("cpc", root=cube, start_date=date(2020, 1, 5), end_date=date(2020, 1, 1))


def test_dry_run_lists_tiles_and_runs_nothing(cube, capsys):
    """`python -m tilecube.runner --dry-run` prints dataset, window and tile names."""
    assert runner.main(["--job", "cpc", "--root", cube, "--dry-run", "--days", "2"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("cpc: 3 tile(s) from ") and out[1:] == ["N03_W074_15deg", "N18_W074_15deg", "S12_W074_15deg"]


def test_nothing_registered_stops_with_a_message(tmp_path):
    """An empty registry exits instead of silently succeeding."""
    with pytest.raises(SystemExit, match="no registered tile"):
        runner.main(["--job", "cpc", "--root", str(tmp_path), "--dry-run"])


def test_days_and_start_date_are_exclusive():
    """argparse rejects --days together with --start-date."""
    with pytest.raises(SystemExit):
        runner.main(["--job", "cpc", "--days", "2", "--start-date", "2020-01-01"])


def test_cli_runner_command_is_the_same_entrypoint(cube, capsys):
    """`tilecube runner ...` and `python -m tilecube.runner ...` run the same main()."""
    assert cli.main(["runner", "--job", "cpc", "--root", cube, "--dry-run"]) == 0
    assert "cpc: 3 tile(s)" in capsys.readouterr().out


def test_runtime_env_writes_private_credential_files_and_cleans_up(monkeypatch):
    """CDSAPIRC/NETRC contents become 0600 files for the run only; the secrets' own values come back after."""
    for k in ("TILEGEN_WORKDIR", "CDSAPI_RC"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CDSAPIRC", "url: u\nkey: k")
    monkeypatch.setenv("NETRC", "machine m login l password p\n")
    with runner.runtime_env():
        rc, netrc = Path(os.environ["CDSAPI_RC"]), Path(os.environ["NETRC"])
        assert rc.read_text() == "url: u\nkey: k\n"
        assert netrc.read_text() == "machine m login l password p\n"
        assert stat.S_IMODE(rc.stat().st_mode) == 0o600
        assert Path(os.environ["TILEGEN_WORKDIR"]).is_dir()
    assert not rc.exists()
    assert "CDSAPI_RC" not in os.environ and "TILEGEN_WORKDIR" not in os.environ
    assert os.environ["NETRC"] == "machine m login l password p\n"


def test_escaped_newlines_become_real_ones(monkeypatch):
    """A literal \\n in a one-line secret field becomes a newline."""
    monkeypatch.setenv("CDSAPIRC", "url: u\\nkey: k")
    monkeypatch.delenv("CDSAPI_RC", raising=False)
    with runner.runtime_env():
        assert Path(os.environ["CDSAPI_RC"]).read_text() == "url: u\nkey: k\n"


def test_runtime_env_keeps_user_settings(monkeypatch, tmp_path):
    """A workdir/bucket the user set is neither replaced nor removed."""
    monkeypatch.setenv("TILEGEN_WORKDIR", str(tmp_path))
    monkeypatch.setenv("TILEGEN_BUCKET", "other")
    monkeypatch.delenv("CDSAPIRC", raising=False)
    with runner.runtime_env():
        assert os.environ["TILEGEN_WORKDIR"] == str(tmp_path) and os.environ["TILEGEN_BUCKET"] == "other"
    assert os.environ["TILEGEN_WORKDIR"] == str(tmp_path)


def test_sweep_removes_dead_runs_only(tmp_path, monkeypatch):
    """Scratch dirs of killed runs are deleted; live runs and dirs without a pid file stay."""
    monkeypatch.setattr(runner.tempfile, "gettempdir", lambda: str(tmp_path))
    dead, live, legacy = (tmp_path / f"tilegen-{n}" for n in "abc")
    for d in (dead, live, legacy):
        d.mkdir()
    (dead / "pid").write_text("2147483646")
    (live / "pid").write_text(str(os.getpid()))
    runner.sweep_stale_tmp()
    assert not dead.exists() and live.exists() and legacy.exists()


def test_settings_fill_bucket_placeholder(monkeypatch):
    """`<bucket>` in storage.yml follows TILEGEN_BUCKET, so the geometry files move with the bucket."""
    monkeypatch.setenv("TILEGEN_BUCKET", "other")
    cfg = C.settings()
    assert cfg["boxes"].startswith("s3://other/cubes/_geometries/") and "<" not in cfg["boundaries"]


def test_status_matches_what_the_run_would_fill(cube):
    """--status gives the earliest day the run would request (window minus ledger) and flags a hole older than the window."""
    import datetime as dt
    day = lambda n: dt.date.today() - dt.timedelta(days=n)
    days = lambda a, b: [str(day(n)) for n in range(a, b - 1, -1)]
    dcfg, cfg = C.load_dataset("cpc"), C.settings()
    led = lambda t, **kw: ingest.tile_store(cfg, C.scheme(cfg), dcfg, t, cube).update_ledger("tmax", **kw)
    led("N03_W074_15deg", written=days(200, 101) + days(45, 21), missing=[str(day(15))])  # hole day(100)..day(46), behind by 20 days
    for t in ("N18_W074_15deg", "S12_W074_15deg"):
        led(t, written=days(200, 101) + days(45, 11))
    row = next(r for r in runner.status("cpc", cube) if r["variable"] == "tmax")
    assert (row["latest"], row["fill"], row["fill_tiles"], row["outside"]) == (str(day(11)), day(20), 3, day(100))
    assert runner.main(["--status", "--job", "cpc", "--root", cube]) == 0
