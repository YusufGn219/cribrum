"""Komut satırı giriş noktası.

- `cribrum`: sürüm, ortam ve veritabanı (parolasız).
- `cribrum db migrate`: bekleyen şema göçlerini uygular.
- `cribrum ingest <dosya...> --source-id <kimlik>`: dosyaları yükler.

Çıkış kodu: 0 başarılı (karantinaya giden kayıt özette görünür), 1 yükleme ya da veritabanı
hatası, 2 geçersiz kullanım ya da ayar.

Dosya hatası yalnız o dosyayı düşürür, sonrakiler denenir. Veritabanı hatasında durulur.
Beklenmeyen hatalar (programlama hatası) yakalanmaz.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import ValidationError

from cribrum import __version__
from cribrum.adapters import default_adapters
from cribrum.config import Settings, load_settings
from cribrum.core.schema import RawRecord
from cribrum.ingest import FileReport, IngestError, ingest_file
from cribrum.store import SchemaOutdatedError, ensure_current, migrate

CONNECT_TIMEOUT_SECONDS = 10
EXIT_FAILURE = 1
EXIT_USAGE = 2


def build_parser() -> argparse.ArgumentParser:
    # allow_abbrev=False: kısaltılmış bayrak tahmin edilmez, bilinmeyen sayılır.
    parser = argparse.ArgumentParser(
        prog="cribrum",
        description="Without a command: show version, environment and database.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command")

    db = commands.add_parser("db", help="database maintenance", allow_abbrev=False)
    db_commands = db.add_subparsers(dest="db_command", required=True)
    db_commands.add_parser("migrate", help="apply pending schema migrations", allow_abbrev=False)

    ingest = commands.add_parser(
        "ingest",
        help="load files into the database",
        description="Load .json, .jsonl or .csv files. Each file is one transaction.",
        allow_abbrev=False,
    )
    ingest.add_argument("files", nargs="+", type=Path, metavar="FILE")
    ingest.add_argument("--source-id", required=True, help="identifier of the data source")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _tolerate_unprintable_output()
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings()
        label = settings.database_label
    except ValueError as exc:
        _error(str(exc))
        return EXIT_USAGE

    if args.command is None:
        print(f"cribrum {__version__} (env: {settings.env}, db: {label})")
        return 0
    if args.command == "db":
        return _migrate(settings)
    return _ingest(settings, args.files, args.source_id)


def _migrate(settings: Settings) -> int:
    try:
        with _connect(settings) as conn:
            applied = migrate(conn)
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE

    for name in applied:
        print(f"applied: {name}")
    print(f"{settings.database_label}: {len(applied)} migration(s) applied, schema is current")
    return 0


def _ingest(settings: Settings, files: list[Path], source_id: str) -> int:
    try:
        RawRecord(source_id=source_id, content="", received_at=datetime.now(UTC))
    except ValidationError:
        _error("invalid --source-id: it must be valid text of 1 to 200 characters")
        return EXIT_USAGE

    adapters = default_adapters()
    failed = 0
    try:
        with _connect(settings) as conn:
            ensure_current(conn)
            print(f"ingesting into {settings.database_label} (env: {settings.env})")
            for index, path in enumerate(files):
                try:
                    report = ingest_file(conn, path, source_id, adapters)
                except IngestError as exc:
                    _error(f"{exc}; nothing from this file was saved")
                    failed += 1
                except psycopg.Error as exc:
                    _database_error(settings, exc)
                    # Bağlantı commit sırasında koparsa sonuç bilinemez; "kaydedilmedi" denmez.
                    _error(f"{path.as_posix()}: not confirmed as saved")
                    for skipped in files[index + 1 :]:
                        _error(f"{skipped.as_posix()}: not processed")
                    return EXIT_FAILURE
                else:
                    _print_report(report)
    except SchemaOutdatedError as exc:
        _error(f"{exc}; for pending migrations run: cribrum db migrate")
        return EXIT_FAILURE
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE

    if failed:
        _error(f"{failed} of {len(files)} file(s) failed")
        return EXIT_FAILURE
    return 0


def _connect(settings: Settings) -> psycopg.Connection:
    options = {}
    if "connect_timeout" not in conninfo_to_dict(settings.database_url):
        options["connect_timeout"] = CONNECT_TIMEOUT_SECONDS
    return psycopg.connect(settings.database_url, **options)


def _print_report(report: FileReport) -> None:
    print(
        f"{report.path.as_posix()}: read={report.read} new={report.new} "
        f"duplicate={report.duplicate} signals={report.signals} "
        f"quarantined={len(report.quarantined)}"
    )
    # Ayrıntı metni kayıt içeriği taşıyabilir: yazdırılmaz, `quarantine.detail` içindedir.
    for item in report.quarantined:
        print(
            f"  quarantined line {item.line}: {item.reason} "
            f"(adapter: {item.adapter or 'none'}, raw_id: {item.raw_id[:12]})"
        )
    # Sonraki dosya düşerse bu özet tamponda kalıp hata mesajının arkasına geçmesin.
    sys.stdout.flush()


def _database_error(settings: Settings, exc: psycopg.Error) -> None:
    # Sunucu hatasında yalnız ana mesaj: DETAIL/CONTEXT satır içeriği taşıyabilir.
    message = exc.diag.message_primary or str(exc).strip() or type(exc).__name__
    password = conninfo_to_dict(settings.database_url).get("password")
    if password:
        message = message.replace(str(password), "****")
    _error(f"database error ({settings.database_label}): {message}")


def _error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def _tolerate_unprintable_output() -> None:
    """Konsolun yazamadığı karakter (dosya adında) yüklemeyi traceback'le kesmesin."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")


if __name__ == "__main__":
    raise SystemExit(main())
