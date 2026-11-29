"""Dosya bölme: kimliği belirleyen kurallar ve sessizce geçmemesi gereken dosyalar."""

import pytest

from conftest import RECEIVED
from cribrum.core.schema import RawRecord
from cribrum.ingest import IngestError, records_from_file, split_file

CSV = 'a,b\n1,"x\ny"\n2,z\n'


def _write(tmp_path, name: str, data: str | bytes):
    path = tmp_path / name
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    return path


def _split(path):
    return split_file(path, "synthetic-test", RECEIVED)


def _error(path) -> IngestError:
    with pytest.raises(IngestError) as info:
        _split(path)
    return info.value


def test_json_file_is_one_record_without_locator(tmp_path):
    text = '{\n  "a": 1\n}\n'

    [item] = _split(_write(tmp_path, "one.json", text))

    assert (item.line, item.record.content, item.record.locator) == (1, text, None)
    assert item.record.received_at == RECEIVED


def test_jsonl_has_one_record_per_non_blank_line(tmp_path):
    items = _split(_write(tmp_path, "many.jsonl", '{"a": 1}\n\n   \n{"a": 2}'))

    assert [(i.line, i.record.content, i.record.locator) for i in items] == [
        (1, '{"a": 1}', None),
        (4, '{"a": 2}', None),
    ]


@pytest.mark.parametrize("separator", [" ", " ", "\x85"])
def test_unicode_separators_inside_a_value_do_not_split_the_record(tmp_path, separator):
    line = f'{{"body": "a{separator}b"}}'
    [item] = _split(_write(tmp_path, "sep.jsonl", line + "\n"))
    [row] = _split(_write(tmp_path, "sep.csv", f"h1,h2\na{separator}b,c\n"))

    assert item.record.content == line
    assert row.record.content == f"h1,h2\na{separator}b,c\n"


def test_csv_record_is_header_plus_row_with_line_locator(tmp_path):
    items = _split(_write(tmp_path, "forms.csv", CSV))

    assert [(i.line, i.record.content, i.record.locator) for i in items] == [
        (2, 'a,b\n1,"x\ny"\n', "forms.csv:2"),
        (4, "a,b\n2,z\n", "forms.csv:4"),
    ]


@pytest.mark.parametrize(
    ("name", "text"),
    [("a.json", '{"a": "ş"}\n'), ("a.jsonl", '{"a": 1}\n{"a": 2}\n'), ("a.csv", CSV)],
)
def test_bom_and_crlf_do_not_change_identity(tmp_path, name, text):
    def ids(data: bytes) -> list[str]:
        records = records_from_file(_write(tmp_path, name, data), "s", RECEIVED)
        return [record.raw_id for record in records]

    plain = ids(text.encode("utf-8"))

    assert ids(text.encode("utf-8-sig")) == plain
    assert ids(text.replace("\n", "\r\n").encode("utf-8")) == plain


def test_identity_comes_from_source_locator_and_content(tmp_path):
    [record] = records_from_file(_write(tmp_path, "f.csv", "a,b\n1,2\n"), "src", RECEIVED)

    expected = RawRecord(
        source_id="src", content="a,b\n1,2\n", received_at=RECEIVED, locator="f.csv:2"
    )
    assert record.raw_id == expected.raw_id


@pytest.mark.parametrize("name", ["data.txt", "data", "data.JSON"])
def test_unknown_extension_is_an_error(tmp_path, name):
    assert "unsupported file type" in str(_error(_write(tmp_path, name, "{}")))


@pytest.mark.parametrize("name", ["e.json", "e.jsonl", "e.csv"])
@pytest.mark.parametrize("data", [b"", b"\n \n", b"\xef\xbb\xbf"])
def test_empty_file_is_an_error(tmp_path, name, data):
    assert _error(_write(tmp_path, name, data)).reason == "file is empty"


@pytest.mark.parametrize(
    "data",
    [b'{"a": 1}\n{"a": "gizli\xfe"}\n', '{"a": 1}\n'.encode("utf-16")],
)
def test_non_utf8_file_is_an_error_without_content(tmp_path, data):
    error = _error(_write(tmp_path, "bad.jsonl", data))

    assert error.reason == "file is not valid UTF-8"
    assert error.line in (1, 2)
    assert "gizli" not in str(error)


@pytest.mark.parametrize(
    ("text", "line", "reason"),
    [
        ('a,b\n1,2\n3,"yarim gizli\n', 3, "broken CSV"),
        ('a,"b\n1,2\n', 1, "broken CSV"),
        ("a,b\n", None, "no data rows"),
        ("\na,b\n1,2\n", 1, "header line is empty"),
    ],
)
def test_broken_or_partial_csv_is_an_error(tmp_path, text, line, reason):
    error = _error(_write(tmp_path, "f.csv", text))

    assert error.line == line
    assert reason in error.reason
    assert "gizli" not in str(error)


def test_missing_file_and_directory_are_errors(tmp_path):
    assert _error(tmp_path / "nope.json").reason == "file not found"
    folder = tmp_path / "folder.json"
    folder.mkdir()

    assert "cannot read file" in _error(folder).reason


def test_invalid_record_field_error_does_not_repeat_the_content(tmp_path):
    path = _write(tmp_path, "f.csv", "a,b\ngizli,2\n")

    with pytest.raises(IngestError) as info:
        split_file(path, "", RECEIVED)

    assert "source_id" in info.value.reason
    assert "gizli" not in str(info.value)
