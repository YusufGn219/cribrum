"""Gruplama koşusu.

- Artımlıdır: yalnız bekleyen sinyallerin etkileyebileceği olaylar yeniden hesaplanır
  (`store.load_grouping_scope`); kural `cribrum.core.grouping`'tedir ve sonuç baştan
  hesapla aynıdır. `full=True` her şeyi baştan hesaplar. Çok eski zamanlı bir sinyal,
  ondan sonraki bütün olayları yeniden hesaplatır.
- Rapordaki `signals`, `incidents` ve `needs_triage` toplamdır, `new`/`updated`/`removed` bu
  koşunundur.
- Koşunun tamamı tek işlemdir ve Postgres kilidiyle (advisory lock) sıraya girer.
- Kilit beklemesi sınırlıdır (`LOCK_TIMEOUT_MS`): süre dolarsa veritabanı hatası olur.
- Yalnız değişen yazılır: değişiklik yoksa ikinci koşu hiçbir satıra dokunmaz
  (`grouped_at` ve `needs_triage` dahil).
- Veritabanı hataları yakalanmaz: çağırana ulaşır, işlem geri alınır.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg.pq import TransactionStatus

from cribrum.core.grouping import GROUPING_WINDOW, group_points
from cribrum.store import (
    count_grouped,
    delete_incidents,
    insert_incident,
    link_signals,
    load_grouping_scope,
    mark_grouped,
    update_incident,
)

# Rastgele ama sabit bir sayı: yalnız gruplama kilidi (göç kilidinden farklı).
_LOCK_ID = 0x0C81B1
# Bir kilit en çok bu kadar beklenir (Postgres `lock_timeout`, yalnız o işlem için).
LOCK_TIMEOUT_MS = 30_000


@dataclass(frozen=True)
class GroupingReport:
    signals: int
    incidents: int
    new: int
    updated: int
    removed: int
    needs_triage: int


def group_signals(conn: psycopg.Connection, *, full: bool = False) -> GroupingReport:
    """Olayları günceller ve commit eder. `full`: artımlı yerine her şeyi baştan hesaplar."""
    # Açık işlem içinde `transaction()` yalnız savepoint olur: gruplama commit edilmeden kalır.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("group_signals() needs an idle connection; commit or roll back first")

    with conn.transaction():
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (str(LOCK_TIMEOUT_MS),))
        # Kilit, okumadan önce alınır: bekleyen koşu öncekinin yazdıklarını görür.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
        scope = load_grouping_scope(conn, window=GROUPING_WINDOW, full=full)
        links, stored = scope.links, scope.stored

        incidents = group_points(scope.points)
        flagged = {row.id for row in stored.values() if row.needs_triage}
        rows = [
            incident.to_row(
                stored.get(incident.id),
                inherited_triage=any(links[s] in flagged for s in incident.signal_ids),
            )
            for incident in incidents
        ]

        # Sıra önemli: sinyal olmayan bir olaya bağlanamaz (FK ertelenemez), bu yüzden önce
        # olaylar yazılır; eskiler sinyaller taşındıktan sonra silinir.
        new = updated = 0
        for row in rows:
            if row.id not in stored:
                insert_incident(conn, row)
                new += 1
            elif row != stored[row.id]:
                update_incident(conn, row)
                updated += 1
        link_signals(
            conn,
            [
                (signal_id, incident.id)
                for incident in incidents
                for signal_id in incident.signal_ids
                if links[signal_id] != incident.id
            ],
        )
        gone = sorted(stored.keys() - {row.id for row in rows})
        delete_incidents(conn, gone)
        mark_grouped(conn, scope.waiting)
        signals, total, needs_triage = count_grouped(conn)

    return GroupingReport(
        signals=signals,
        incidents=total,
        new=new,
        updated=updated,
        removed=len(gone),
        needs_triage=needs_triage,
    )
