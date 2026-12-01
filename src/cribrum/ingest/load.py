"""Alım: böl -> normalize et -> depoya yaz.

- Dosya başına tek işlem: dosyanın tamamı yazılır ya da hiçbiri.
- Ham kayıt zaten varsa (tekrar) sinyal ve karantina yazılmaz.
- Ham kayıt saklanamıyorsa (NUL, surrogate) dosya tümden geri alınır; içerik silinip
  ya da değiştirilip devam edilmez.
- Ham kayıt saklanıp sinyali saklanamıyorsa kayıt karantinaya gider.
- Diğer veritabanı hataları yakalanmaz: çağırana ulaşır, işlem geri alınır.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg.pq import TransactionStatus

from cribrum.core.adapter import (
    DETAIL_MAX_CHARS,
    Adapter,
    Rejected,
    RejectReason,
    normalize,
)
from cribrum.ingest.split import IngestError, IngestLimits, split_file
from cribrum.store import insert_quarantine, insert_raw, insert_signal

# Postgres'in bir değeri alamadığını bildiren hatalar.
_UNSTORABLE = (psycopg.DataError, UnicodeEncodeError)


@dataclass(frozen=True)
class QuarantinedRecord:
    """Karantinaya giden kaydın içeriksiz özeti."""

    line: int
    raw_id: str
    reason: RejectReason
    adapter: str | None


@dataclass(frozen=True)
class FileReport:
    path: Path
    read: int
    new: int
    duplicate: int
    signals: int
    quarantined: tuple[QuarantinedRecord, ...]


def ingest_file(
    conn: psycopg.Connection,
    path: Path,
    source_id: str,
    adapters: Sequence[Adapter],
    *,
    limits: IngestLimits | None = None,
) -> FileReport:
    """Bir dosyayı yükler ve commit eder. Hata olursa dosyadan hiçbir şey kalmaz.

    `limits`: güvenilmeyen dosyanın sınırları (`split.IngestLimits`); elle alımda verilmez."""
    # Açık işlem içinde `transaction()` yalnız savepoint olur: dosya "yüklendi" görünür ama
    # commit edilmemiş kalır.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("ingest_file() needs an idle connection; commit or roll back first")

    records = split_file(path, source_id, datetime.now(UTC), limits=limits)
    new = signals = 0
    quarantined: list[QuarantinedRecord] = []

    with conn.transaction():
        for item in records:
            raw = item.record
            try:
                is_new = insert_raw(conn, raw)
            except _UNSTORABLE as exc:
                # Veritabanı ve kodlayıcı mesajı değeri tekrarlayabilir; yalnız tür yazılır.
                reason = (
                    "record cannot be stored (NUL or surrogate character, or invalid value; "
                    f"{type(exc).__name__})"
                )
                raise IngestError(path, reason, item.line) from exc
            if not is_new:
                continue
            new += 1

            result = normalize(raw, adapters)
            if not isinstance(result, Rejected):
                try:
                    with conn.transaction():  # savepoint: hata ham kaydı geri almaz
                        insert_signal(conn, result.signal)
                except _UNSTORABLE as exc:
                    detail = f"database rejected signal: {exc}"[:DETAIL_MAX_CHARS]
                    result = Rejected(raw.raw_id, "invalid_output", detail, result.adapter)
                else:
                    signals += 1
                    continue

            insert_quarantine(conn, result)
            quarantined.append(
                QuarantinedRecord(item.line, raw.raw_id, result.reason, result.adapter)
            )

    return FileReport(
        path=path,
        read=len(records),
        new=new,
        duplicate=len(records) - new,
        signals=signals,
        quarantined=tuple(quarantined),
    )
