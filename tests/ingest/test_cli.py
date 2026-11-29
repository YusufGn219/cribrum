"""CLI: özet, hata mesajları ve çıkış kodları."""

from pathlib import Path

import pytest

import cribrum.__main__ as cli
from conftest import FIXTURES
from cribrum.config import Settings
from cribrum.store import RowCounts, count_rows

APP_LOG = FIXTURES / "app_log" / "synthetic_app.jsonl"


@pytest.fixture(autouse=True)
def _dev_environment(monkeypatch):
    """Testler kabuğun ayarından bağımsızdır."""
    monkeypatch.delenv("CRIBRUM_ENV", raising=False)
    monkeypatch.delenv("CRIBRUM_DATABASE_URL", raising=False)


def _use_database(monkeypatch, url: str) -> None:
    # `load_settings` yalnız `_dev`/`_prod` kabul eder; test veritabanı doğrudan verilir.
    settings = Settings(env="dev", data_dir=Path("data"), database_url=url)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_ingesting_the_same_file_twice(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    read = len([line for line in APP_LOG.read_text("utf-8").split("\n") if line.strip()])
    args = ("ingest", str(APP_LOG), "--source-id", "synthetic-app_log")

    code, out, err = _run(capsys, *args)
    first = count_rows(db)
    assert (code, err) == (0, "")
    assert f"read={read} new={first.raw_records} " in out
    assert f"signals={first.signals} quarantined={first.quarantine}" in out

    code, out, err = _run(capsys, *args)
    assert (code, err) == (0, "")
    assert f"read={read} new=0 duplicate={read} signals=0 quarantined=0" in out
    assert count_rows(db) == first


def test_quarantine_reason_is_shown_without_record_content(
    db, db_url, monkeypatch, capsys, tmp_path
):
    _use_database(monkeypatch, db_url)
    path = tmp_path / "q.jsonl"
    path.write_text(
        '{"ts": "gizli-zaman", "level": "error", "service": "s", "message": "gizli-mesaj"}\n',
        encoding="utf-8",
    )

    code, out, err = _run(capsys, "ingest", str(path), "--source-id", "s")

    assert code == 0
    assert "quarantined=1" in out
    assert "quarantined line 1: parse_error (adapter: app_log, raw_id: " in out
    assert "gizli" not in out + err


def test_failed_file_is_reported_and_the_others_are_loaded(
    db, db_url, monkeypatch, capsys, tmp_path
):
    _use_database(monkeypatch, db_url)
    broken = tmp_path / "broken.jsonl"
    broken.write_bytes(b'{"a": 1}\ngizli\x00\n')
    missing = tmp_path / "missing.json"

    code, out, err = _run(
        capsys, "ingest", str(broken), str(missing), str(APP_LOG), "--source-id", "s"
    )

    assert code == 1
    assert f"{broken.as_posix()}:2: record cannot be stored" in err
    assert f"{missing.as_posix()}: file not found; nothing from this file was saved" in err
    assert "2 of 3 file(s) failed" in err
    assert APP_LOG.name in out
    assert "gizli" not in out + err and "Traceback" not in err
    counts = count_rows(db)
    assert counts.raw_records == counts.signals + counts.quarantine > 0


def test_database_error_stops_and_lists_unprocessed_files(db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)
    with db.transaction():
        db.execute("DROP TABLE quarantine, signals")

    code, _, err = _run(capsys, "ingest", str(APP_LOG), "second.json", "--source-id", "s")

    assert code == 1
    assert "database error" in err and "signals" in err
    assert f"{APP_LOG.as_posix()}: not confirmed as saved" in err
    assert "second.json: not processed" in err
    with db.transaction():
        assert db.execute("SELECT count(*) FROM raw_records").fetchone() == (0,)


def test_migrate_then_ingest(empty_db, db_url, monkeypatch, capsys):
    _use_database(monkeypatch, db_url)

    code, _, err = _run(capsys, "ingest", str(APP_LOG), "--source-id", "s")
    assert code == 1
    assert "schema is not current" in err and "cribrum db migrate" in err

    code, out, err = _run(capsys, "db", "migrate")
    assert (code, err) == (0, "")
    assert "applied: 001_initial.sql" in out

    code, out, _ = _run(capsys, "db", "migrate")
    assert code == 0 and "0 migration(s) applied" in out
    assert _run(capsys, "ingest", str(APP_LOG), "--source-id", "s")[0] == 0
    assert count_rows(empty_db) != RowCounts(0, 0, 0)


@pytest.mark.parametrize("argv", [("db", "migrate"), ("ingest", "x.json", "--source-id", "s")])
def test_unreachable_server_is_a_clear_error_without_password(monkeypatch, capsys, argv):
    monkeypatch.setenv(
        "CRIBRUM_DATABASE_URL",
        "postgresql://cribrum:s3cr3t@127.0.0.1:1/cribrum_dev?connect_timeout=2",
    )

    code, out, err = _run(capsys, *argv)

    assert code == 1
    assert "database error (cribrum_dev@127.0.0.1:1)" in err
    assert "s3cr3t" not in out + err and "Traceback" not in err


@pytest.mark.parametrize("argv", [(), ("db", "migrate")])
def test_invalid_settings_exit_with_usage_code(monkeypatch, capsys, argv):
    monkeypatch.setenv("CRIBRUM_DATABASE_URL", "postgresql://u:s3cr3t@h/cribrum_prod")

    code, out, err = _run(capsys, *argv)

    assert code == 2
    assert err.startswith("error: ") and "_dev" in err
    assert "s3cr3t" not in out + err


@pytest.mark.parametrize("source_id", ["", "   ", "x" * 201])
def test_invalid_source_id(capsys, source_id):
    code, _, err = _run(capsys, "ingest", "x.json", "--source-id", source_id)

    assert code == 2
    assert "invalid --source-id" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["--unknown"],
        ["ingest", "a.json"],
        ["ingest", "--source-id", "s"],
        ["ingest", "a.json", "--source", "s"],
        ["db"],
        ["db", "migrate", "--force"],
    ],
)
def test_wrong_usage_is_rejected(capsys, argv):
    with pytest.raises(SystemExit) as info:
        cli.main(argv)

    assert info.value.code == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--help"], ["ingest", "--help"], ["db", "migrate", "--help"]])
def test_help(capsys, argv):
    with pytest.raises(SystemExit) as info:
        cli.main(argv)

    assert info.value.code == 0
    assert "usage: cribrum" in capsys.readouterr().out
