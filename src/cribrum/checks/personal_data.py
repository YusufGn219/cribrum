"""Commit ve push öncesi kişisel veri kontrolü.

Kullanım (depo kökünde):
    python -m cribrum.checks.personal_data

Git'e girecek her dosyayı (izlenen + izlenmeyen ama yok sayılmayan) tarar:
- e-posta, telefon, TC kimlik no, vergi no (kurallar `cribrum.core.privacy` ile aynı),
- `data/` altındaki dosyalar (`.gitkeep` hariç): gerçek veri depoya girmemeli.

İzinli sahte değerler:
- `example` alan adlı e-postalar (example.com, mail.example.co.uk...),
- `.personal-data-allowlist` dosyasındaki testlerde kullanılan sahte numaralar.

Bulgu varsa çıkış kodu 1 olur ve değerler kısmen gizlenerek yazılır (tamamı yazılmaz).
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from cribrum.core.privacy import find_identifiers

ALLOWLIST_FILE = ".personal-data-allowlist"


@dataclass(frozen=True)
class Issue:
    path: str
    line: int
    kind: str
    preview: str


def normalize_number(value: str) -> str:
    """Telefon ve kimlik numaralarını karşılaştırma için rakamlara indirger."""
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) == 12 and digits.startswith("90"):
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    return digits


def load_allowlist(root: Path) -> set[str]:
    path = root / ALLOWLIST_FILE
    if not path.exists():
        return set()
    values = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            values.add(line.lower() if "@" in line else normalize_number(line))
    return values


def _email_is_allowed(value: str, allowlist: set[str]) -> bool:
    domain = value.rsplit("@", 1)[-1].lower()
    return "example" in domain.split(".") or value.lower() in allowlist


def _preview(value: str) -> str:
    if len(value) <= 4:
        return "*" * len(value)
    return value[:2] + "*" * (len(value) - 4) + value[-2:]


def scan_text(path: str, text: str, allowlist: set[str]) -> list[Issue]:
    issues = []
    for finding in find_identifiers(text):
        if finding.kind == "email":
            if _email_is_allowed(finding.value, allowlist):
                continue
        elif normalize_number(finding.value) in allowlist:
            continue
        line = text.count("\n", 0, finding.start) + 1
        issues.append(Issue(path, line, finding.kind, _preview(finding.value)))
    return issues


def scan_paths(root: Path, paths: list[str], allowlist: set[str]) -> list[Issue]:
    issues: list[Issue] = []
    for rel in paths:
        posix = rel.replace("\\", "/")
        if posix == ALLOWLIST_FILE:
            continue
        if posix.startswith("data/") and posix != "data/.gitkeep":
            issues.append(Issue(posix, 0, "data_file", "real data must stay out of git"))
            continue
        try:
            text = (root / rel).read_text(encoding="utf-8")
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError):
            continue
        issues.extend(scan_text(posix, text, allowlist))
    return issues


def git_visible_files(root: Path) -> list[str]:
    """Commit'e girebilecek dosyalar: izlenenler + yok sayılmayan izlenmeyenler."""
    output = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout
    return [p for p in output.decode("utf-8").split("\0") if p]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan files that git would commit for PII.")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    root = args.root.resolve()

    try:
        paths = git_visible_files(root)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"error: could not list git files: {exc}", file=sys.stderr)
        return 2

    issues = scan_paths(root, paths, load_allowlist(root))
    for issue in issues:
        print(f"{issue.path}:{issue.line}: {issue.kind}: {issue.preview}")
    print(f"scanned {len(paths)} files, {len(issues)} finding(s)")
    return 1 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
