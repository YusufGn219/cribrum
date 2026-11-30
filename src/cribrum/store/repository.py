"""Ham kayıt, sinyal, karantina, olay ve triyaj sonucu okuma/yazma.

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

Triyaj (`list_pending_incidents` -> `load_incident_signals` -> `find_corroborated_elsewhere`
-> model -> `save_triage_result`):
- Okumalar kendi kısa işlemini açıp kapatır: model çağrısı sırasında veritabanında açık
  işlem ve kilit kalmaz.
- `save_triage_result`, yukarıdaki "commit etmez" kuralının istisnasıdır: kendi işlemini
  açar ve commit eder. Gruplama kilidini alır, sonucu yazar ve olayın sinyalleri model
  öncesi okunanla birebir aynıysa `needs_triage` bayrağını kapatır. Arada sinyal
  eklenmiş, çıkmış ya da değişmişse sonuç yine yazılır ama bayrak açık kalır.
- Metin alanlarında (`summary`, `suggested_action`, `runbook_id`, `cited_signal_ids`)
  saklanamayan karakterler görünür kaçış dizisine çevrilir.
- Bağlantının yalıtım düzeyi Postgres varsayılanı (READ COMMITTED) olmalıdır.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import class_row
from psycopg.types.json import Jsonb

from cribrum.core.adapter import Rejected
from cribrum.core.entities import UNKNOWN as UNKNOWN_ENTITY
from cribrum.core.evidence import (
    EVIDENCE_KINDS,
    EVIDENCE_WINDOW,
    MACHINE_SOURCE_TYPES,
    UrgencyEvidence,
)
from cribrum.core.grouping import IncidentRow, SignalPoint
from cribrum.core.priority import Priority, PrioritySource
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


# Gruplama koşusunun advisory lock kimliği (`cribrum.grouping.run._LOCK_ID` ile aynı;
# eşitliği testle denetlenir). Sonuç yazılırken yarım bir gruplama olmasın diye alınır.
GROUPING_LOCK_ID = 0x0C81B1
# Sonuç yazarken bir kilit en çok bu kadar beklenir (yalnız o işlem için).
TRIAGE_LOCK_TIMEOUT_MS = 30_000

TriageStatus = Literal["suggested", "escalated"]
# `unverified_urgent`: öneri geçerli, ama acil yalnız kullanıcı yazısından geliyor ve makine
# kaynağında kanıt yok. Kart ve eylem saklanır.
EscalationReason = Literal[
    "no_procedure",
    "ambiguous_pack",
    "invalid_output",
    "unknown_runbook",
    "unknown_signal",
    "unverified_urgent",
]
PackMethod = Literal["source", "keywords", "forced", "ambiguous", "none"]


@dataclass(frozen=True)
class PendingIncident:
    """Triyaj bekleyen olay."""

    id: str
    first_at: datetime
    last_at: datetime
    signal_count: int
    entities: tuple[str, ...]
    source_types: tuple[str, ...]
    kinds: tuple[str, ...]


@dataclass(frozen=True)
class IncidentSignal:
    """Bir olayın sinyalinin triyaja giren alanları."""

    id: str
    source_id: str
    source_type: str
    kind: str
    entity: str
    # `occurred_at`, yoksa `received_at` (gruplamadaki zaman).
    time: datetime
    title: str
    # Güvenilmez serbest metin: talimat değil, veridir.
    body: str = field(repr=False)


@dataclass(frozen=True)
class Candidate:
    runbook_id: str
    score: float


@dataclass(frozen=True, kw_only=True)
class TriageResult:
    """`triage_results` satırı (`id` ve `created_at` hariç). Tutarlılığı veritabanı zorlar."""

    incident_id: str
    signal_ids: tuple[str, ...]
    status: TriageStatus
    pack_method: PackMethod
    attempts: int
    escalation_reason: EscalationReason | None = None
    cited_signal_ids: tuple[str, ...] = ()
    pack: str | None = None
    pack_scores: Mapping[str, float] = field(default_factory=dict)
    candidates: tuple[Candidate, ...] = ()
    runbook_id: str | None = None
    priority: Priority | None = None
    priority_source: PrioritySource | None = None
    # Yalnız öncelik acilken dolu (`core.evidence`).
    urgency_evidence: UrgencyEvidence | None = None
    summary: str | None = field(default=None, repr=False)
    suggested_action: str | None = field(default=None, repr=False)
    model: str | None = None
    duration_seconds: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


@dataclass(frozen=True)
class SavedTriage:
    result_id: int
    # `False`: olayın bayrağı bu çağrıyla kapanmadı (sinyaller değişmiş, olay artık yok
    # ya da bayrak zaten kapalı). Sonuç her durumda yazılmıştır.
    triage_closed: bool


def list_pending_incidents(
    conn: psycopg.Connection, *, source_id: str | None = None, limit: int | None = None
) -> list[PendingIncident]:
    """`needs_triage` olaylar, `(first_at, id)` sırasıyla (en eski önce).

    `source_id` verilirse o kaynaktan en az bir sinyali olan olaylar döner.
    """
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    with conn.transaction():
        rows = conn.execute(
            """
            SELECT i.id, i.first_at, i.last_at, i.signal_count, i.entities, i.source_types,
                   i.kinds
            FROM incidents i
            WHERE i.needs_triage
              AND (%(source_id)s::text IS NULL OR EXISTS (
                  SELECT 1 FROM signals s
                  WHERE s.incident_id = i.id AND s.source_id = %(source_id)s
              ))
            ORDER BY i.first_at, i.id
            LIMIT %(limit)s::bigint
            """,
            {"source_id": source_id, "limit": limit},
        ).fetchall()
    return [PendingIncident(*row[:4], tuple(row[4]), tuple(row[5]), tuple(row[6])) for row in rows]


def load_incident_signals(conn: psycopg.Connection, incident_id: str) -> list[IncidentSignal]:
    """Olayın tüm sinyalleri, `(zaman, kimlik)` sırasıyla; olay artık yoksa boş liste."""
    with conn.transaction(), conn.cursor(row_factory=class_row(IncidentSignal)) as cursor:
        return cursor.execute(
            """
            SELECT id, source_id, source_type, kind, entity,
                   COALESCE(occurred_at, received_at) AS time, title, body
            FROM signals
            WHERE incident_id = %s
            ORDER BY COALESCE(occurred_at, received_at), id
            """,
            (incident_id,),
        ).fetchall()


def find_corroborated_elsewhere(
    conn: psycopg.Connection, incident_id: str, signals: Sequence[IncidentSignal]
) -> set[str]:
    """Başka olayda (ya da henüz gruplanmamış) kanıtı olan sinyallerin kimlikleri.

    Kanıt: aynı varlıkta (`unknown` değil), sinyalin zamanına `EVIDENCE_WINDOW` içinde bir
    makine kaynağının hata ya da kesinti bildirmesi (`core.evidence`). Hangi sinyallerin
    sorulacağına (kullanıcı yazısı olanlar) çağıran karar verir. Kendi kısa işlemini açar.
    """
    asked = [s for s in signals if s.entity != UNKNOWN_ENTITY]
    if not asked:
        return set()
    with conn.transaction():
        rows = conn.execute(
            """
            SELECT u.id
            FROM unnest(%(ids)s::text[], %(entities)s::text[], %(times)s::timestamptz[])
                 AS u (id, entity, at)
            WHERE EXISTS (
                SELECT 1 FROM signals s
                WHERE s.entity = u.entity
                  AND s.source_type = ANY(%(source_types)s)
                  AND s.kind = ANY(%(kinds)s)
                  AND s.incident_id IS DISTINCT FROM %(incident_id)s
                  AND COALESCE(s.occurred_at, s.received_at)
                      BETWEEN u.at - %(window)s AND u.at + %(window)s
            )
            """,
            {
                "ids": [s.id for s in asked],
                "entities": [s.entity for s in asked],
                "times": [s.time for s in asked],
                "source_types": sorted(MACHINE_SOURCE_TYPES),
                "kinds": sorted(EVIDENCE_KINDS),
                "incident_id": incident_id,
                "window": EVIDENCE_WINDOW,
            },
        ).fetchall()
    return {row[0] for row in rows}


def _optional_storable(text: str | None) -> str | None:
    return None if text is None else _storable(text)


def _triage_values(result: TriageResult) -> dict[str, object]:
    return {
        "incident_id": result.incident_id,
        "signal_ids": list(result.signal_ids),
        "cited_signal_ids": [_storable(s) for s in result.cited_signal_ids],
        "status": result.status,
        "escalation_reason": result.escalation_reason,
        "pack": result.pack,
        "pack_method": result.pack_method,
        "pack_scores": Jsonb(dict(result.pack_scores)),
        "candidates": Jsonb(
            [{"runbook_id": c.runbook_id, "score": c.score} for c in result.candidates]
        ),
        "runbook_id": _optional_storable(result.runbook_id),
        "priority": result.priority,
        "priority_source": result.priority_source,
        "urgency_evidence": result.urgency_evidence,
        "summary": _optional_storable(result.summary),
        "suggested_action": _optional_storable(result.suggested_action),
        "model": result.model,
        "attempts": result.attempts,
        "duration_seconds": result.duration_seconds,
        "prompt_tokens": result.prompt_tokens,
        "completion_tokens": result.completion_tokens,
    }


def save_triage_result(
    conn: psycopg.Connection, result: TriageResult, seen: Sequence[IncidentSignal]
) -> SavedTriage:
    """Sonucu yazar, koşul sağlanıyorsa aynı işlemde bayrağı kapatır ve commit eder.

    `seen`: model çağrısından önce `load_incident_signals`'ın döndürdüğü listenin TAMAMI
    (modele yalnız bir kısmı verilmiş olsa da).
    """
    # Açık işlem içinde `transaction()` yalnız savepoint olur: sonuç commit edilmeden kalır.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError(
            "save_triage_result() needs an idle connection; commit or roll back first"
        )
    if not set(result.signal_ids) <= {signal.id for signal in seen}:
        raise ValueError("result.signal_ids must be a subset of the signals that were read")

    with conn.transaction():
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (str(TRIAGE_LOCK_TIMEOUT_MS),))
        # Kilit, sinyaller okunmadan önce alınır: süren gruplama bitmiş olur.
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (GROUPING_LOCK_ID,))
        row = conn.execute(
            """
            INSERT INTO triage_results (
                incident_id, signal_ids, cited_signal_ids, status, escalation_reason, pack,
                pack_method, pack_scores, candidates, runbook_id, priority, priority_source,
                urgency_evidence, summary, suggested_action, model, attempts, duration_seconds,
                prompt_tokens, completion_tokens
            ) VALUES (
                %(incident_id)s, %(signal_ids)s, %(cited_signal_ids)s, %(status)s,
                %(escalation_reason)s, %(pack)s, %(pack_method)s, %(pack_scores)s,
                %(candidates)s, %(runbook_id)s, %(priority)s, %(priority_source)s,
                %(urgency_evidence)s, %(summary)s, %(suggested_action)s, %(model)s,
                %(attempts)s, %(duration_seconds)s, %(prompt_tokens)s, %(completion_tokens)s
            )
            RETURNING id
            """,
            _triage_values(result),
        ).fetchone()
        assert row is not None
        closed = False
        if set(load_incident_signals(conn, result.incident_id)) == set(seen):
            cursor = conn.execute(
                "UPDATE incidents SET needs_triage = false WHERE id = %s AND needs_triage",
                (result.incident_id,),
            )
            closed = cursor.rowcount == 1
    return SavedTriage(result_id=row[0], triage_closed=closed)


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
