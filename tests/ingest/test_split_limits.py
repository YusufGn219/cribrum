"""Güvenilmeyen dosyanın sınırları ve bağlantı izlemeden okuma (`IngestLimits`)."""

import os
import tracemalloc

import pytest

from conftest import RECEIVED
from cribrum.ingest import IngestError, IngestLimits, split_file
from cribrum.ingest.split import is_link

LOOSE = IngestLimits(max_bytes=10_000, max_records=100, max_text_chars=100_000)
CSV = 'a,b\n1,"x\ny"\n2,z\n'


def _write(tmp_path, name: str, data: str | bytes):
    path = tmp_path / name
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def _split(path, limits: IngestLimits | None = LOOSE):
    return split_file(path, "synthetic-test", RECEIVED, limits=limits)


def _error(path, limits: IngestLimits = LOOSE) -> IngestError:
    with pytest.raises(IngestError) as info:
        _split(path, limits)
    return info.value


def _ids(items) -> list[tuple[int, str, str | None]]:
    return [(i.line, i.record.raw_id, i.record.locator) for i in items]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("a.json", '{"a": 1}\n'),
        ("a.jsonl", '{"a": 1}\n\n{"a": 2}\r\n'),
        ("a.csv", "﻿" + CSV),
    ],
)
def test_limits_do_not_change_the_records(tmp_path, name, text):
    path = _write(tmp_path, name, text)
    assert _ids(_split(path)) == _ids(_split(path, None))


def test_file_at_the_size_limit_is_read_and_one_byte_more_is_not(tmp_path):
    text = '{"a": "' + "x" * 90 + '"}\n'
    assert len(text) == 100
    path = _write(tmp_path, "a.jsonl", text)
    limits = IngestLimits(max_bytes=100, max_records=10, max_text_chars=1000)

    assert len(_split(path, limits)) == 1

    _write(tmp_path, "a.jsonl", text + " ")
    error = _error(path, limits)
    assert (
        "file is too large: 0.00 MB (101 bytes), the limit is 0.00 MB (100 bytes)" in error.reason
    )
    assert "CRIBRUM_INBOX_MAX_FILE_MB" in error.reason


def test_too_many_records(tmp_path):
    limits = IngestLimits(max_bytes=10_000, max_records=2, max_text_chars=10_000)
    assert len(_split(_write(tmp_path, "ok.jsonl", "1\n2\n"), limits)) == 2
    assert len(_split(_write(tmp_path, "ok.csv", "h\n1\n2\n"), limits)) == 2

    for name, text in (("a.jsonl", "1\n2\n3\n"), ("a.csv", "h\n1\n2\n3\n")):
        error = _error(_write(tmp_path, name, text), limits)
        assert "more than 2 records (setting CRIBRUM_INBOX_MAX_RECORDS)" in error.reason


def test_csv_header_repeated_in_every_record_is_limited_before_the_pieces_are_built(tmp_path):
    # 200 KB başlık, 2000 kısa satır: sınırsız okumada ~400 milyon karakter kayıt metni olurdu.
    header = ",".join(f"sutun{n:05}" for n in range(20_000)) + "\n"
    rows = "".join(f"{n}\n" for n in range(2000))
    path = _write(tmp_path, "genis.csv", header + rows)
    assert path.stat().st_size < 300_000
    limits = IngestLimits(max_bytes=1_000_000, max_records=10_000, max_text_chars=2_000_000)

    tracemalloc.start()
    try:
        error = _error(path, limits)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert "records would hold more than 2000000 characters (1.91 MB of text)" in error.reason
    assert "CRIBRUM_INBOX_MAX_TEXT_MB" in error.reason
    # Parçalar üretilmeden reddedildi: bellek dosyanın birkaç katı, sınırın da altında.
    assert peak < 6_000_000


def test_text_limit_counts_every_record(tmp_path):
    limits = IngestLimits(max_bytes=10_000, max_records=100, max_text_chars=5)
    assert len(_split(_write(tmp_path, "a.jsonl", "12\n345\n"), limits)) == 2
    error = _error(_write(tmp_path, "b.jsonl", "12\n3456\n"), limits)
    assert "records would hold more than" in error.reason


def test_limits_must_be_positive():
    with pytest.raises(ValueError, match="at least 1"):
        IngestLimits(max_bytes=0, max_records=1, max_text_chars=1)


def test_hard_linked_file_is_not_read(tmp_path):
    path = _write(tmp_path, "a.jsonl", "1\n")
    os.link(path, tmp_path / "baska-yer.jsonl")

    assert "more than one hard link" in _error(path).reason
    # Elle alım (sınırsız) davranışını değiştirmez.
    assert len(_split(path, None)) == 1


def test_symbolic_link_is_not_followed(tmp_path):
    target = _write(tmp_path, "hedef.jsonl", "1\n")
    link = tmp_path / "bag.jsonl"
    try:
        os.symlink(target, link)
    except OSError:
        pytest.skip("symbolic links need extra rights on this system")

    assert is_link(os.lstat(link))
    assert "link or junction" in _error(link).reason
    assert len(_split(link, None)) == 1


def test_folder_and_missing_file(tmp_path):
    (tmp_path / "klasor.jsonl").mkdir()
    reason = _error(tmp_path / "klasor.jsonl").reason
    assert reason.startswith(("not a regular file", "cannot read file"))
    assert _error(tmp_path / "yok.jsonl").reason == "file not found"


def test_regular_file_is_not_a_link(tmp_path):
    path = _write(tmp_path, "a.jsonl", "1\n")
    assert not is_link(os.lstat(path))
    assert not is_link(os.lstat(tmp_path))
