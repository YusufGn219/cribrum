"""Gruplama koşusu.

- Olaylar her seferinde tüm sinyallerden yeniden hesaplanır (`cribrum.core.grouping`).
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

from cribrum.core.grouping import group_points
from cribrum.store import (
    delete_incidents,
    insert_incident,
    link_signals,
    load_incidents,
    load_signal_points,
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


def group_signals(conn: psycopg.Connection) -> GroupingReport:
    """Olayları yeniden kurar ve commit eder."""
    # Açık işlem içinde `transaction()` yalnız savepoint olur: gruplama commit edilmeden kalır.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("group_signals() needs an idle connection; commit or roll back first")

    with conn.transaction():
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (str(LOCK_TIMEOUT_MS),))
        # Kilit, okumadan önce alınır: bekleyen koşu öncekinin yazdıklarını görür.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
        points, links = load_signal_points(conn)
        stored = load_incidents(conn)

        incidents = group_points(points)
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

    return GroupingReport(
        signals=len(points),
        incidents=len(rows),
        new=new,
        updated=updated,
        removed=len(gone),
        needs_triage=sum(row.needs_triage for row in rows),
    )
