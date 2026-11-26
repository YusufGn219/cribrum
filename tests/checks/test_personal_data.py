"""Commit öncesi kişisel veri kontrolü.

Not: Bu dosya da kontrol tarafından taranır. "Gerçek gibi" test değerleri bu yüzden
parçalar birleştirilerek kurulur; dosyada tek parça halinde geçmezler.
"""

import shutil
import subprocess

import pytest

from cribrum.checks import personal_data as check

REAL_LOOKING_EMAIL = "ali.veli" + "@" + "gmail.com"
REAL_LOOKING_PHONE = "0555 " + "987 65 43"
ALLOWLIST = {"5321234567", "10000000146"}


def test_real_looking_values_are_reported_with_partial_preview():
    issues = check.scan_text("notes.md", f"x\n{REAL_LOOKING_EMAIL} {REAL_LOOKING_PHONE}", ALLOWLIST)

    assert [(i.line, i.kind) for i in issues] == [(2, "email"), (2, "phone")]
    assert REAL_LOOKING_EMAIL not in issues[0].preview
    assert issues[0].preview.startswith("al") and issues[0].preview.endswith("om")


def test_example_emails_and_allowlisted_numbers_are_fine():
    text = "a@example.com b@mail.example.co.uk 0532 123 45 67 +90 532 123 45 67 TC 10000000146"

    assert check.scan_text("t.py", text, ALLOWLIST) == []


def test_unlisted_valid_tckn_is_reported():
    assert [i.kind for i in check.scan_text("t.py", "TC 12345678950", ALLOWLIST)] == ["tckn"]


def test_files_under_data_are_reported_except_gitkeep(tmp_path):
    (tmp_path / "data" / "raw").mkdir(parents=True)
    (tmp_path / "data" / "raw" / "x.jsonl").write_text("{}", encoding="utf-8")
    (tmp_path / "data" / ".gitkeep").write_text("", encoding="utf-8")

    issues = check.scan_paths(tmp_path, ["data/raw/x.jsonl", "data/.gitkeep"], set())

    assert [(i.path, i.kind) for i in issues] == [("data/raw/x.jsonl", "data_file")]


def test_binary_and_allowlist_files_are_skipped(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00")
    (tmp_path / check.ALLOWLIST_FILE).write_text(REAL_LOOKING_EMAIL, encoding="utf-8")

    assert check.scan_paths(tmp_path, ["blob.bin", check.ALLOWLIST_FILE], set()) == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0532 123 45 67", "5321234567"),
        ("+90 532 123 45 67", "5321234567"),
        ("(0532) 123 45 67", "5321234567"),
        ("10000000146", "10000000146"),
    ],
)
def test_number_normalization(value, expected):
    assert check.normalize_number(value) == expected


def test_allowlist_file_ignores_comments(tmp_path):
    (tmp_path / check.ALLOWLIST_FILE).write_text(
        "# yorum\n0532 123 45 67  # sahte\n\nA@Example.com\n", encoding="utf-8"
    )

    assert check.load_allowlist(tmp_path) == {"5321234567", "a@example.com"}


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_main_scans_only_files_git_would_commit(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text(REAL_LOOKING_EMAIL, encoding="utf-8")
    (tmp_path / "clean.md").write_text("temiz", encoding="utf-8")

    assert check.main(["--root", str(tmp_path)]) == 0

    (tmp_path / "leak.md").write_text(REAL_LOOKING_EMAIL, encoding="utf-8")
    assert check.main(["--root", str(tmp_path)]) == 1
    assert "leak.md:1: email" in capsys.readouterr().out
