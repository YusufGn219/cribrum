"""Yeniden işleme: saklanan ham kayıtları güncel adaptörlerle yeniden çevirir.

- Çözülmemiş karantina kaydı çevrilebilirse sinyali yazılır ve satıra `resolved_at` damgası
  vurulur (satır silinmez). Çevrilemezse satıra dokunulmaz.
- Adaptör sürümü güncel olmayan (ya da adaptörü kalmamış) deterministik sinyal yerinde
  güncellenir. Çevrilemezse eski sinyal olduğu gibi kalır ve hata olarak bildirilir.
- Sinyal veritabanına yazılamıyorsa (alımdaki aynı hatalar) yalnız o kayıt başarısız sayılır;
  diğer veritabanı hataları yakalanmaz.
- Koşunun tamamı tek işlemdir. İkinci koşu hiçbir şeyi değiştirmez.
- Kilit beklemesi sınırlıdır (`LOCK_TIMEOUT_MS`): süre dolarsa veritabanı hatası olur.
- Ham kayıt değiştirilmez; yeniden hesaplanan kimlik saklanandan farklıysa koşu durur.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

import psycopg
from psycopg.pq import TransactionStatus
from pydantic import ValidationError

from cribrum.core.adapter import Adapter, Rejected, RejectReason, normalize
from cribrum.core.schema import RawRecord, Signal
from cribrum.grouping.run import LOCK_TIMEOUT_MS
from cribrum.ingest.load import _UNSTORABLE
from cribrum.store import (
    StoredRaw,
    insert_signal,
    lock_outdated_signals,
    lock_unresolved_quarantine,
    resolve_quarantine,
    update_signal,
)


class RawIdMismatchError(RuntimeError):
    """Saklanan ham kayıt kendi kimliğini vermiyor: veri ya da kimlik kuralı değişmiş."""

    def __init__(self, raw_id: str) -> None:
        super().__init__(f"stored raw record does not match its raw_id (raw_id: {raw_id[:12]})")


@dataclass(frozen=True)
class ReprocessFailure:
    """Başarısız kalan kaydın içeriksiz özeti."""

    target: Literal["quarantine", "signal"]
    raw_id: str
    reason: RejectReason
    adapter: str | None


@dataclass(frozen=True)
class ReprocessReport:
    quarantine_checked: int
    resolved: int
    signals_checked: int
    updated: int
    failures: tuple[ReprocessFailure, ...]


def reprocess_records(conn: psycopg.Connection, adapters: Sequence[Adapter]) -> ReprocessReport:
    """Karantinayı ve eski sürüm sinyalleri yeniden işler ve commit eder."""
    # Açık işlem içinde `transaction()` yalnız savepoint olur: iş commit edilmeden kalır.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError(
            "reprocess_records() needs an idle connection; commit or roll back first"
        )

    failures: list[ReprocessFailure] = []
    with conn.transaction():
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (str(LOCK_TIMEOUT_MS),))

        def add(signal: Signal) -> None:
            insert_signal(conn, signal)
            resolve_quarantine(conn, signal.raw_ref)

        def replace(signal: Signal) -> None:
            update_signal(conn, signal)

        quarantined = lock_unresolved_quarantine(conn)
        resolved = 0
        for stored in quarantined:
            failure = _retry(conn, stored, adapters, add, "quarantine")
            if failure is None:
                resolved += 1
            else:
                failures.append(failure)

        current = [(adapter.name, adapter.version) for adapter in adapters]
        outdated = lock_outdated_signals(conn, current)
        updated = 0
        for stored in outdated:
            failure = _retry(conn, stored, adapters, replace, "signal")
            if failure is None:
                updated += 1
            else:
                failures.append(failure)

    return ReprocessReport(
        quarantine_checked=len(quarantined),
        resolved=resolved,
        signals_checked=len(outdated),
        updated=updated,
        failures=tuple(failures),
    )


def _retry(
    conn: psycopg.Connection,
    stored: StoredRaw,
    adapters: Sequence[Adapter],
    write: Callable[[Signal], None],
    target: Literal["quarantine", "signal"],
) -> ReprocessFailure | None:
    """Tek kaydı yeniden çevirip yazar; olmazsa hiçbir şey değiştirmeden özetini döndürür."""
    result = normalize(_rebuild(stored), adapters)
    if isinstance(result, Rejected):
        return ReprocessFailure(target, stored.raw_id, result.reason, result.adapter)
    try:
        with conn.transaction():  # savepoint: hata önceki kayıtları geri almaz
            write(result.signal)
    except _UNSTORABLE:
        return ReprocessFailure(target, stored.raw_id, "invalid_output", result.adapter)
    return None


def _rebuild(stored: StoredRaw) -> RawRecord:
    try:
        raw = RawRecord(
            source_id=stored.source_id,
            locator=stored.locator,
            content=stored.content,
            received_at=stored.received_at,
        )
    except ValidationError:
        # pydantic'in metni kayıt içeriğini tekrarlar; zincire eklenmez.
        raise RawIdMismatchError(stored.raw_id) from None
    if raw.raw_id != stored.raw_id:
        raise RawIdMismatchError(stored.raw_id)
    return raw
