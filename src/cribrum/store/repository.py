"""Ham kayıt, sinyal, karantina ve olay okuma/yazma.

- Ham kayıt `ON CONFLICT DO NOTHING` ile yazılır: aynı kimlik ikinci kez gelirse
  hiçbir şey değişmez, çağırana "tekrar" bilgisi döner. İlk geliş zamanı korunur.
- Sinyal ve karantina düz `INSERT` ile yazılır. Bunlar yalnız yeni ham kayıt için
  yazıldığından çakışma bir hatadır ve sessizce yutulmaz.
- Yazma işlevleri commit etmez; işlem sınırı çağıranındır. Ham kayıt ile sinyali (ya da
  karantinası) aynı işlemde yazılmalıdır.
- Postgres NUL (0x00) ve yalnız kalmış surrogate karakterlerini saklayamaz. Ham kayıt,
  sinyal ve JSON alanlarında değer değiştirilmez: `psycopg.DataError` (surrogate için
  `UnicodeEncodeError` de olabilir) çağırana ulaşır. Tek istisna karantina açıklamasıdır
  (`detail`): bu karakterler orada görünür kaçış dizisine çevrilir, yoksa reddedilen
  kayıt karantinaya da yazılamazdı.
- Karantina satırı silinmez: sonradan çevrilen kaydın `resolved_at` alanı doldurulur.
  `resolved_at IS NULL` olanlar çözülmemiştir.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from cribrum.core.adapter import Rejected
from cribrum.core.grouping import IncidentRow, SignalPoint
from cribrum.core.schema import RawRecord, Signal


def insert_raw(conn: psycopg.Connection, raw: RawRecord) -> bool:
    """Ham kaydı yazar; kayıt yeniyse `True`, zaten varsa `False` döner."""
    # autocommit + işlemsiz yazım: ham kayıt tek başına kalıcı olur; sinyal yazımı düşerse
    # sonraki yükleme onu "tekrar" sayar ve sinyal hiç üretilmez.
    if conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE:
        raise RuntimeError("insert_raw() on an autocommit connection needs conn.transaction()")
    row = conn.execute(
        """
        INSERT INTO raw_records (raw_id, source_id, locator, content, received_at)
        VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (raw_id) DO NOTHING
        RETURNING raw_id
        """,
        (raw.raw_id, raw.source_id, raw.locator, raw.content, raw.received_at),
    ).fetchone()
    return row is not None


def _signal_values(signal: Signal) -> dict[str, object]:
    return {
        "id": signal.id,
        "raw_ref": signal.raw_ref,
        "source_id": signal.source_id,
        "source_type": signal.source_type,
        "received_at": signal.received_at,
        "occurred_at": signal.occurred_at,
        "entity": signal.entity,
        "kind": signal.kind,
        "title": signal.title,
        "body": signal.body,
        "truncated": signal.truncated,
        "attributes": Jsonb(signal.attributes),
        "dedup_key": signal.dedup_key,
        "confidence": signal.confidence,
        "provenance": Jsonb(signal.provenance.model_dump(mode="json")),
    }


def insert_signal(conn: psycopg.Connection, signal: Signal) -> None:
    conn.execute(
        """
        INSERT INTO signals (
            id, raw_ref, source_id, source_type, received_at, occurred_at, entity, kind,
            title, body, truncated, attributes, dedup_key, confidence, provenance
        ) VALUES (
            %(id)s, %(raw_ref)s, %(source_id)s, %(source_type)s, %(received_at)s,
            %(occurred_at)s, %(entity)s, %(kind)s, %(title)s, %(body)s, %(truncated)s,
            %(attributes)s, %(dedup_key)s, %(confidence)s, %(provenance)s
        )
        """,
        _signal_values(signal),
    )


def update_signal(conn: psycopg.Connection, signal: Signal) -> None:
    """Yeniden çevrilen sinyali yerinde günceller; `id`, `raw_ref` ve olay bağı değişmez."""
    cursor = conn.execute(
        """
        UPDATE signals SET
            source_id = %(source_id)s, source_type = %(source_type)s,
            received_at = %(received_at)s, occurred_at = %(occurred_at)s,
            entity = %(entity)s, kind = %(kind)s, title = %(title)s, body = %(body)s,
            truncated = %(truncated)s, attributes = %(attributes)s, dedup_key = %(dedup_key)s,
            confidence = %(confidence)s, provenance = %(provenance)s
        WHERE id = %(id)s AND raw_ref = %(raw_ref)s
        """,
        _signal_values(signal),
    )
    if cursor.rowcount != 1:
        raise RuntimeError(f"signal to update was not found (id: {signal.id[:12]})")


def _storable(text: str) -> str:
    """Postgres'in alamadığı karakterleri görünür kaçış dizisine çevirir."""
    escaped = text.replace("\x00", "\\x00")
    return escaped.encode("utf-8", "backslashreplace").decode("utf-8")


def insert_quarantine(conn: psycopg.Connection, rejected: Rejected) -> None:
    conn.execute(
        "INSERT INTO quarantine (raw_id, reason, detail, adapter) VALUES (%s, %s, %s, %s)",
        (rejected.raw_id, rejected.reason, _storable(rejected.detail), rejected.adapter),
    )


@dataclass(frozen=True)
class StoredRaw:
    """`raw_records` satırı; saklanan kimlik yeniden hesaplananla karşılaştırılır."""

    raw_id: str
    source_id: str
    locator: str | None
    content: str
    received_at: datetime


def lock_unresolved_quarantine(conn: psycopg.Connection) -> list[StoredRaw]:
    """Çözülmemiş karantina kayıtlarının ham kayıtları; satırlar işlem sonuna dek kilitlenir."""
    with conn.cursor(row_factory=class_row(StoredRaw)) as cursor:
        return cursor.execute(
            """
            SELECT r.raw_id, r.source_id, r.locator, r.content, r.received_at
            FROM quarantine q JOIN raw_records r ON r.raw_id = q.raw_id
            WHERE q.resolved_at IS NULL
            ORDER BY r.stored_at, r.raw_id
            FOR UPDATE OF q
            """
        ).fetchall()


def lock_outdated_signals(
    conn: psycopg.Connection, current: Sequence[tuple[str, str]]
) -> list[StoredRaw]:
    """Güncel `(adaptör, sürüm)` çiftlerinden biriyle üretilmemiş deterministik sinyallerin
    ham kayıtları; sinyal satırları işlem sonuna dek kilitlenir."""
    with conn.cursor(row_factory=class_row(StoredRaw)) as cursor:
        return cursor.execute(
            """
            SELECT r.raw_id, r.source_id, r.locator, r.content, r.received_at
            FROM signals s JOIN raw_records r ON r.raw_id = s.raw_ref
            WHERE s.provenance->>'method' = 'deterministic'
              AND NOT EXISTS (
                  SELECT 1 FROM unnest(%s::text[], %s::text[]) AS c (adapter, version)
                  WHERE c.adapter = s.provenance->>'adapter'
                    AND c.version = s.provenance->>'adapter_version'
              )
            ORDER BY r.stored_at, r.raw_id
            FOR UPDATE OF s
            """,
            ([name for name, _ in current], [version for _, version in current]),
        ).fetchall()


def resolve_quarantine(conn: psycopg.Connection, raw_id: str) -> None:
    """Karantina satırını çözüldü diye damgalar (satır kalır); zaman veritabanınındır."""
    cursor = conn.execute(
        "UPDATE quarantine SET resolved_at = now() WHERE raw_id = %s AND resolved_at IS NULL",
        (raw_id,),
    )
    if cursor.rowcount != 1:
        raise RuntimeError(f"unresolved quarantine row was not found (raw_id: {raw_id[:12]})")


def load_signal_points(
    conn: psycopg.Connection,
) -> tuple[list[SignalPoint], dict[str, str | None]]:
    """Tüm sinyallerin gruplama alanları ve her sinyalin şu anki olay bağı."""
    points: list[SignalPoint] = []
    links: dict[str, str | None] = {}
    rows = conn.execute(
        """
        SELECT id, COALESCE(occurred_at, received_at), entity, kind, source_type, dedup_key,
               incident_id
        FROM signals
        """
    )
    for *fields, incident_id in rows:
        point = SignalPoint(*fields)
        points.append(point)
        links[point.id] = incident_id
    return points, links


def load_incidents(conn: psycopg.Connection) -> dict[str, IncidentRow]:
    rows = conn.execute(
        """
        SELECT id, first_at, last_at, signal_count, entities, source_types, kinds, needs_triage
        FROM incidents
        """
    )
    return {
        row[0]: IncidentRow(*row[:4], tuple(row[4]), tuple(row[5]), tuple(row[6]), row[7])
        for row in rows
    }


def _incident_values(row: IncidentRow) -> dict[str, object]:
    return {
        "id": row.id,
        "first_at": row.first_at,
        "last_at": row.last_at,
        "signal_count": row.signal_count,
        "entities": list(row.entities),
        "source_types": list(row.source_types),
        "kinds": list(row.kinds),
        "needs_triage": row.needs_triage,
    }


def insert_incident(conn: psycopg.Connection, row: IncidentRow) -> None:
    conn.execute(
        """
        INSERT INTO incidents (
            id, first_at, last_at, signal_count, entities, source_types, kinds, needs_triage
        ) VALUES (
            %(id)s, %(first_at)s, %(last_at)s, %(signal_count)s, %(entities)s,
            %(source_types)s, %(kinds)s, %(needs_triage)s
        )
        """,
        _incident_values(row),
    )


def update_incident(conn: psycopg.Connection, row: IncidentRow) -> None:
    conn.execute(
        """
        UPDATE incidents SET
            first_at = %(first_at)s, last_at = %(last_at)s, signal_count = %(signal_count)s,
            entities = %(entities)s, source_types = %(source_types)s, kinds = %(kinds)s,
            needs_triage = %(needs_triage)s, grouped_at = now()
        WHERE id = %(id)s
        """,
        _incident_values(row),
    )


def link_signals(conn: psycopg.Connection, links: Sequence[tuple[str, str]]) -> None:
    """`(sinyal kimliği, olay kimliği)` bağlarını yazar; olay satırı önceden var olmalıdır."""
    with conn.cursor() as cursor:
        cursor.executemany(
            "UPDATE signals SET incident_id = %s WHERE id = %s",
            [(incident_id, signal_id) for signal_id, incident_id in links],
        )


def delete_incidents(conn: psycopg.Connection, incident_ids: Sequence[str]) -> None:
    """Artık oluşmayan olayları siler (türetilmiş veri; sinyaller kalır)."""
    if incident_ids:
        conn.execute("DELETE FROM incidents WHERE id = ANY(%s)", (list(incident_ids),))


@dataclass(frozen=True)
class RowCounts:
    raw_records: int
    signals: int
    quarantine: int


def count_rows(conn: psycopg.Connection) -> RowCounts:
    """Üç tablodaki satır sayıları; işlemsiz bağlantıda arkada açık işlem bırakmaz.

    `quarantine` çözülmüş satırları da sayar.
    """
    with conn.transaction():
        row = conn.execute(
            """
            SELECT (SELECT count(*) FROM raw_records),
                   (SELECT count(*) FROM signals),
                   (SELECT count(*) FROM quarantine)
            """
        ).fetchone()
    assert row is not None
    return RowCounts(*row)
