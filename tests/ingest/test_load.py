"""Alım: gerçek Postgres üzerinde tekrar, karantina ve geri alma."""

import json
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest
from psycopg.pq import TransactionStatus

from conftest import FIXTURES
from cribrum.adapters import default_adapters
from cribrum.core.adapter import DETAIL_MAX_CHARS
from cribrum.ingest import IngestError, ingest_file, load
from cribrum.store import RowCounts, count_rows
from db_support import connect_test_db

NUL = "\x00"


def _log_line(message: str = "Ödeme hatası", **overrides) -> str:
    values = {
        "ts": "2026-11-20T10:00:00Z",
        "level": "error",
        "service": "payment-svc",
        "message": message,
    }
    return json.dumps({**values, **overrides})


def _jsonl(tmp_path: Path, *lines: str, name: str = "log.jsonl") -> Path:
    path = tmp_path / name
    path.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return path


def _ingest(conn, path, source_id="synthetic-test"):
    return ingest_file(conn, path, source_id, default_adapters())


def _rows(conn, query: str) -> list[tuple]:
    with conn.transaction():
        return conn.execute(query).fetchall()


def _fixture_files() -> list[tuple[str, Path]]:
    return [
        (f"synthetic-{folder.name}", file)
        for folder in sorted(p for p in FIXTURES.iterdir() if p.is_dir())
        for file in sorted(folder.iterdir())
    ]


def test_loading_all_fixtures_twice_does_not_duplicate(db, db_url):
    first = [_ingest(db, path, source) for source, path in _fixture_files()]
    with connect_test_db(db_url) as other:
        after_first = count_rows(other)
    second = [_ingest(db, path, source) for source, path in _fixture_files()]

    assert sum(r.read for r in first) > 0
    assert all(r.read == r.new + r.duplicate for r in first)
    assert all(r.new == r.signals + len(r.quarantined) for r in first)
    assert after_first.raw_records == sum(r.new for r in first)
    assert after_first.signals == sum(r.signals for r in first)
    assert after_first.quarantine == sum(len(r.quarantined) for r in first)

    assert all((r.new, r.signals, r.quarantined) == (0, 0, ()) for r in second)
    assert [r.duplicate for r in second] == [r.read for r in first]
    assert count_rows(db) == after_first
    assert db.info.transaction_status == TransactionStatus.IDLE


def test_identical_lines_in_one_file_are_one_record(db, tmp_path):
    report = _ingest(db, _jsonl(tmp_path, _log_line(), _log_line()))

    assert (report.read, report.new, report.duplicate, report.signals) == (2, 1, 1, 1)


def test_received_at_is_the_ingestion_time_and_the_first_one_is_kept(db, tmp_path):
    path = _jsonl(tmp_path, _log_line())
    before = datetime.now(UTC)
    _ingest(db, path)
    after = datetime.now(UTC)
    _ingest(db, path)

    [(raw_at, signal_at)] = _rows(
        db, "SELECT r.received_at, s.received_at FROM raw_records r, signals s"
    )
    assert before <= raw_at <= after
    assert signal_at == raw_at


def test_bad_records_go_to_quarantine_and_the_rest_are_loaded(db, tmp_path):
    path = _jsonl(
        tmp_path,
        _log_line(),
        '{"ts": "2026-11-20T10:0',  # yarım satır
        _log_line(level="loud"),
    )

    report = _ingest(db, path)

    assert (report.read, report.new, report.signals) == (3, 3, 1)
    assert [(q.line, q.reason, q.adapter) for q in report.quarantined] == [
        (2, "no_adapter", None),
        (3, "parse_error", "app_log"),
    ]
    assert count_rows(db) == RowCounts(raw_records=3, signals=1, quarantine=2)
    assert _ingest(db, path).duplicate == 3
    assert count_rows(db) == RowCounts(3, 1, 2)


@pytest.mark.parametrize("character", [NUL, "\ud800"], ids=["nul", "surrogate"])
def test_unstorable_signal_is_quarantined_next_to_its_raw_record(db, tmp_path, character):
    """Ham satır temizdir (JSON kaçışı) ama çözülen sinyal saklanamaz."""
    path = _jsonl(tmp_path, _log_line(f"a{character}b"), _log_line("temiz"))

    report = _ingest(db, path)

    assert (report.new, report.signals) == (2, 1)
    assert [(q.line, q.reason, q.adapter) for q in report.quarantined] == [
        (1, "invalid_output", "app_log")
    ]
    assert count_rows(db) == RowCounts(raw_records=2, signals=1, quarantine=1)
    [(detail,)] = _rows(db, "SELECT detail FROM quarantine")
    assert detail and NUL not in detail
    assert len(detail) <= DETAIL_MAX_CHARS * 2  # kaçış dizileri uzatabilir


@pytest.mark.parametrize(
    ("name", "data", "line"),
    [
        ("n.jsonl", f"{_log_line()}\n{_log_line('ikinci')}\ngizli{NUL}veri\n", 3),
        ("n.csv", f"submitted_at,subject,message\n2026-11-20T10:00:00Z,k,gizli{NUL}\n", 2),
        ("n.json", f'{{"a": "gizli{NUL}"}}', 1),
    ],
)
def test_nul_in_a_raw_record_rolls_back_the_whole_file(db, tmp_path, name, data, line):
    path = tmp_path / name
    path.write_bytes(data.encode("utf-8"))

    with pytest.raises(IngestError) as info:
        _ingest(db, path)

    assert info.value.line == line
    assert f"{name}:{line}" in str(info.value)
    assert "gizli" not in str(info.value)
    assert db.info.transaction_status == TransactionStatus.IDLE
    assert count_rows(db) == RowCounts(0, 0, 0)


def test_surrogate_source_id_is_a_loud_error(db, tmp_path):
    with pytest.raises(IngestError, match=r"invalid record field\(s\): source_id"):
        _ingest(db, _jsonl(tmp_path, _log_line()), source_id="a\udcff")

    assert count_rows(db) == RowCounts(0, 0, 0)


def test_unexpected_database_error_in_the_middle_rolls_back_the_file(db, tmp_path, monkeypatch):
    """Veri hatası olmayan hata karantinaya çevrilmez: ulaşır ve dosya geri alınır."""
    _ingest(db, _jsonl(tmp_path, _log_line("önceki"), name="before.jsonl"))
    real_insert, calls = load.insert_signal, []

    def failing(conn, signal):
        calls.append(signal)
        if len(calls) == 2:
            conn.execute("SELECT * FROM no_such_table")
        real_insert(conn, signal)

    monkeypatch.setattr(load, "insert_signal", failing)

    with pytest.raises(psycopg.errors.UndefinedTable):
        _ingest(db, _jsonl(tmp_path, _log_line("a"), _log_line("b")))

    assert db.info.transaction_status == TransactionStatus.IDLE
    assert count_rows(db) == RowCounts(raw_records=1, signals=1, quarantine=0)


def test_refuses_a_connection_with_an_open_transaction(db, tmp_path):
    db.execute("SELECT 1")

    with pytest.raises(RuntimeError, match="idle"):
        _ingest(db, _jsonl(tmp_path, _log_line()))
