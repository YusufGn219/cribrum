"""Ham kayıt, sinyal ve karantina yazımı.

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
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from cribrum.core.adapter import Rejected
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


def insert_signal(conn: psycopg.Connection, signal: Signal) -> None:
    conn.execute(
        """
        INSERT INTO signals (
            id, raw_ref, source_id, source_type, received_at, occurred_at, entity, kind,
            title, body, truncated, attributes, dedup_key, confidence, provenance
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            signal.id,
            signal.raw_ref,
            signal.source_id,
            signal.source_type,
            signal.received_at,
            signal.occurred_at,
            signal.entity,
            signal.kind,
            signal.title,
            signal.body,
            signal.truncated,
            Jsonb(signal.attributes),
            signal.dedup_key,
            signal.confidence,
            Jsonb(signal.provenance.model_dump(mode="json")),
        ),
    )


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
class RowCounts:
    raw_records: int
    signals: int
    quarantine: int


def count_rows(conn: psycopg.Connection) -> RowCounts:
    """Üç tablodaki satır sayıları; işlemsiz bağlantıda arkada açık işlem bırakmaz."""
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
