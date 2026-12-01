"""Süreli sahiplenme (lease): sürekli çalışan işçiler karantina kaydını ve triyaj bekleyen
olayı modele göndermeden önce "bu iş bende" der (şema: 005 göçü).

Karantina akışı (olay için aynı dörtlü: `claim_incidents`, `complete_incident_claim`,
`fail_incident_claim`, `release_incident_claim`)::

    for claim in claim_quarantine(conn, worker=..., lease=...):
        outcome = fallback.process_record(conn, claim.record, ...)  # model; açık işlem yok
        # resolved, already_resolved          -> complete_quarantine_claim
        # invalid_output, unstorable, skipped -> fail_quarantine_claim(error=...)
        # unreadable (hiç düzelmez)           -> fail_quarantine_claim(..., permanent=True)
        # model sunucusu kapalı, işçi duruyor -> release_quarantine_claim

Kurallar:
- Her işlev kendi kısa işlemini açar ve commit eder; bağlantı boşta olmalıdır. Sahiplenme bir
  satırdır, kilit değil: model çağrısı sırasında açık işlem ve kilit kalmaz.
- Alma `FOR UPDATE ... SKIP LOCKED` ile yapılır: aynı anda alan işçiler aynı satırı alamaz ve
  birbirini beklemez. Sıra deterministiktir: karantina `(stored_at, raw_id)`, olay
  `(first_at, id)` (elle komutlarla aynı). Yeniden işlemenin (`reprocess`) o an kilitli
  tuttuğu karantina satırları atlanır.
- Süre (`lease_until`, veritabanı saatiyle) dolunca iş yeniden alınabilir: işçi öldü sayılır.
  Süre, işin en kötü süresinden uzun seçilmelidir (model deneme sayısı x istek zaman aşımı +
  pay); yoksa geç kalan işçiyle yenisi aynı işi modele gönderebilir. Veri yine bozulmaz: yazma
  korumaları (`save_llm_fallback_signal`, `save_triage_result`) sahiplenmeden bağımsızdır.
- Bitirme, başarısızlık ve bırakma jetonla (`claim_token`) eşleşir: süresi dolup başka işçiye
  geçmiş sahiplenmeyi eski sahibi değiştiremez (`False`/`None` döner, hiçbir şey değişmez).
  İkinci çağrı da aynı nedenle hiçbir şey değiştirmez.
- Deneme: her alma `attempts`'i bir artırır (ölen işçininki de sayılır: işçiyi çökerten kayıt
  sonsuza dek alınmaz). `max_attempts`'e ulaşan ya da kalıcı başarısız (`permanent=True`)
  satır kendiliğinden bir daha alınmaz; başarısızlıktan sonra geri çekilme süresi
  `min(RETRY_BASE x 2^(attempts-1), RETRY_MAX)`. Başarı (`complete_*`) sayacı sıfırlar.
  `release_*` işin kusuru olmayan durum içindir: o alma deneme sayılmaz.
- Olay türetilmiş veridir ve silinip yeniden yazılabilir: olay sahiplenmesi kimliğe bağlıdır,
  yabancı anahtar değildir. Gruplama olayı sonradan değiştirirse (`grouped_at` ilerler)
  vazgeçilmiş ya da geri çekilen olay yeniden alınabilir ve deneme sayısı baştan başlar.
- Elle komutlar (`reprocess`, `reprocess --llm`, `triage`) sahiplenmeye bakmaz ve
  davranışları değişmez; vazgeçilmiş satırları elle yeniden denemenin yolu da onlardır.
- Hata etiketi (`error`) kısa bir etikettir (ör. `invalid_output`, `LLMTimeoutError`);
  kayıt içeriği yazılmamalıdır. Saklanamayan karakterler kaçış dizisine çevrilir.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

import psycopg
from psycopg import sql

from cribrum.store.repository import (
    _MAX_CONTENT_CHARS,
    PendingIncident,
    QuarantinedRecord,
    _require_idle,
    _storable,
)

# Sahiplenme işlemlerinde bir kilit en çok bu kadar beklenir (yalnız o işlem için). İşlemler
# kısadır; bekleme yalnız aynı satıra aynı anda dokunan başka bir sahiplenme işlemini bekler.
CLAIM_LOCK_TIMEOUT_MS = 5_000
MAX_CLAIM_ATTEMPTS = 5
RETRY_BASE = timedelta(minutes=1)
RETRY_MAX = timedelta(hours=1)
MAX_LEASE = timedelta(hours=24)
# Şemadaki CHECK ile aynı.
LABEL_MAX_CHARS = 200

FailOutcome = Literal["retry", "gave_up"]


@dataclass(frozen=True)
class QuarantineClaim:
    """Sahiplenilmiş çözülmemiş karantina kaydı."""

    record: QuarantinedRecord
    token: UUID
    worker: str
    # Bu alma dahil, başarıyla bitmemiş alma sayısı.
    attempts: int
    lease_until: datetime


@dataclass(frozen=True)
class IncidentClaim:
    """Sahiplenilmiş triyaj bekleyen olay."""

    incident: PendingIncident
    token: UUID
    worker: str
    attempts: int
    lease_until: datetime


def _check_claim_args(worker: str, lease: timedelta, limit: int, max_attempts: int) -> None:
    if not worker or not worker.strip() or len(worker) > LABEL_MAX_CHARS:
        raise ValueError(f"worker must be 1 to {LABEL_MAX_CHARS} characters and not blank")
    if not timedelta(0) < lease <= MAX_LEASE:
        raise ValueError(f"lease must be more than zero and at most {MAX_LEASE}")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")


def _label(error: str) -> str:
    text = _storable(error.strip())
    if not text:
        raise ValueError("error must not be blank")
    return text[:LABEL_MAX_CHARS]


def _lock_timeout(conn: psycopg.Connection) -> None:
    conn.execute("SELECT set_config('lock_timeout', %s, true)", (str(CLAIM_LOCK_TIMEOUT_MS),))


# --- karantina ---------------------------------------------------------------------------

# Sahiplenme satırı olmayan çözülmemiş karantina kayıtlarına boş satır açar. Yeniden işlemenin
# kilitlediği satırlar atlanır (yabancı anahtar denetimi orada beklerdi). Sabit sıra: aynı
# anahtarları aynı anda ekleyen iki işlem birbirini döngüsel beklemez.
_ENSURE_QUARANTINE_CLAIMS = """
    INSERT INTO quarantine_claims (raw_id)
    SELECT q.raw_id
    FROM quarantine q
    WHERE q.resolved_at IS NULL
      AND NOT EXISTS (SELECT 1 FROM quarantine_claims c WHERE c.raw_id = q.raw_id)
    ORDER BY q.raw_id
    FOR KEY SHARE OF q SKIP LOCKED
    ON CONFLICT (raw_id) DO NOTHING
"""

# Kilitlenen satır başka bir işlemce değiştirilmişse Postgres koşulları satırın son hâliyle
# yeniden sınar: az önce başka işçinin aldığı ya da çözülen satır alınmaz.
_CLAIM_QUARANTINE = """
    UPDATE quarantine_claims c SET
        claimed_by = %(worker)s, claim_token = gen_random_uuid(), claimed_at = now(),
        lease_until = now() + %(lease)s, attempts = c.attempts + 1
    FROM (
        SELECT c2.raw_id, r.source_id, r.locator, left(r.content, %(chars)s) AS content,
               r.received_at, q.reason, q.detail, q.adapter, q.stored_at AS quarantined_at,
               char_length(r.content) AS content_length
        FROM quarantine_claims c2
        JOIN quarantine q ON q.raw_id = c2.raw_id
        JOIN raw_records r ON r.raw_id = q.raw_id
        WHERE q.resolved_at IS NULL
          AND (c2.lease_until IS NULL OR c2.lease_until <= now())
          AND c2.gave_up_at IS NULL
          AND c2.attempts < %(max_attempts)s
          AND (c2.retry_at IS NULL OR c2.retry_at <= now())
        ORDER BY q.stored_at, q.raw_id
        LIMIT %(limit)s
        FOR UPDATE OF c2 SKIP LOCKED
        FOR KEY SHARE OF q SKIP LOCKED
    ) p
    WHERE c.raw_id = p.raw_id
    RETURNING c.claim_token, c.claimed_by, c.attempts, c.lease_until,
              p.raw_id, p.source_id, p.locator, p.content, p.received_at, p.reason, p.detail,
              p.adapter, p.quarantined_at, p.content_length
"""


def claim_quarantine(
    conn: psycopg.Connection,
    *,
    worker: str,
    lease: timedelta,
    limit: int = 1,
    content_chars: int | None = None,
    max_attempts: int = MAX_CLAIM_ATTEMPTS,
) -> list[QuarantineClaim]:
    """Sıradaki en çok `limit` çözülmemiş karantina kaydını `worker` adına `lease` süreyle
    sahiplenir ve commit eder; `(quarantined_at, raw_id)` sırasıyla döner. Alınacak iş yoksa
    boş liste. `content_chars`: `read_unresolved_quarantine`'deki gibi."""
    _require_idle(conn, "claim_quarantine")
    _check_claim_args(worker, lease, limit, max_attempts)
    if content_chars is not None and not 1 <= content_chars <= _MAX_CONTENT_CHARS:
        raise ValueError(f"content_chars must be between 1 and {_MAX_CONTENT_CHARS}")
    params = {
        "worker": worker,
        "lease": lease,
        "limit": limit,
        "max_attempts": max_attempts,
        "chars": _MAX_CONTENT_CHARS if content_chars is None else content_chars,
    }
    with conn.transaction():
        _lock_timeout(conn)
        conn.execute(_ENSURE_QUARANTINE_CLAIMS)
        rows = conn.execute(_CLAIM_QUARANTINE, params).fetchall()
    claims = [
        QuarantineClaim(
            record=QuarantinedRecord(*row[4:]),
            token=row[0],
            worker=row[1],
            attempts=row[2],
            lease_until=row[3],
        )
        for row in rows
    ]
    claims.sort(key=lambda c: (c.record.quarantined_at, c.record.raw_id))
    return claims


def complete_quarantine_claim(conn: psycopg.Connection, claim: QuarantineClaim) -> bool:
    """Karantina satırı çözüldükten sonra (`resolved` ya da `already_resolved`) sahiplenmeyi
    bitirir ve sayaçları sıfırlar; commit eder.

    `False`: sahiplenme artık bu işçide değil, hiçbir şey değişmedi. Satır hâlâ çözülmemişse
    `ValueError` (sahiplenme kalır): bitmemiş iş "bitti" sayılıp sonsuza dek yeniden alınmasın;
    o durumda `fail_quarantine_claim` çağrılır.
    """
    _require_idle(conn, "complete_quarantine_claim")
    with conn.transaction():
        _lock_timeout(conn)
        row = conn.execute(
            """
            SELECT q.resolved_at IS NOT NULL
            FROM quarantine_claims c JOIN quarantine q ON q.raw_id = c.raw_id
            WHERE c.raw_id = %s AND c.claim_token = %s
            FOR UPDATE OF c
            """,
            (claim.record.raw_id, claim.token),
        ).fetchone()
        if row is None:
            return False
        if not row[0]:
            raise ValueError(
                "quarantine row is not resolved; use fail_quarantine_claim "
                f"(raw_id: {claim.record.raw_id[:12]})"
            )
        return _complete(conn, _QUARANTINE, claim.record.raw_id, claim.token)


def fail_quarantine_claim(
    conn: psycopg.Connection,
    claim: QuarantineClaim,
    *,
    error: str,
    permanent: bool = False,
    retry_after: timedelta | None = None,
    max_attempts: int = MAX_CLAIM_ATTEMPTS,
) -> FailOutcome | None:
    """Başarısızlığı yazar ve sahiplenmeyi bırakır; commit eder.

    `"retry"`: geri çekilme süresinden sonra yeniden alınabilir. `"gave_up"`: kalıcı
    (`permanent`) ya da deneme hakkı bitti, kendiliğinden bir daha alınmaz. `None`:
    sahiplenme artık bu işçide değil, hiçbir şey değişmedi. `retry_after` verilmezse geri
    çekilme deneme sayısından hesaplanır.
    """
    _require_idle(conn, "fail_quarantine_claim")
    return _fail(
        conn,
        _QUARANTINE,
        claim.record.raw_id,
        claim.token,
        error=error,
        permanent=permanent,
        retry_after=retry_after,
        max_attempts=max_attempts,
    )


def release_quarantine_claim(conn: psycopg.Connection, claim: QuarantineClaim) -> bool:
    """Sahiplenmeyi deneme saymadan bırakır (işin kusuru yok: model sunucusu kapalı, işçi
    kapanıyor); commit eder. `False`: sahiplenme artık bu işçide değil."""
    _require_idle(conn, "release_quarantine_claim")
    return _release(conn, _QUARANTINE, claim.record.raw_id, claim.token)


# --- olay (triyaj) -------------------------------------------------------------------------

# Olay satırlarına kilit konmaz: gruplama olayları yeniden yazarken sahiplenmeyle beklemesin.
_ENSURE_TRIAGE_CLAIMS = """
    INSERT INTO triage_claims (incident_id, incident_grouped_at)
    SELECT i.id, i.grouped_at
    FROM incidents i
    WHERE i.needs_triage
      AND NOT EXISTS (SELECT 1 FROM triage_claims c WHERE c.incident_id = i.id)
    ORDER BY i.id
    ON CONFLICT (incident_id) DO NOTHING
"""

_CLAIM_INCIDENTS = """
    UPDATE triage_claims c SET
        claimed_by = %(worker)s, claim_token = gen_random_uuid(), claimed_at = now(),
        lease_until = now() + %(lease)s,
        attempts = CASE WHEN p.changed THEN 1 ELSE c.attempts + 1 END,
        retry_at = CASE WHEN p.changed THEN NULL ELSE c.retry_at END,
        gave_up_at = CASE WHEN p.changed THEN NULL ELSE c.gave_up_at END,
        incident_grouped_at = p.grouped_at
    FROM (
        SELECT c2.incident_id, i.grouped_at, i.grouped_at > c2.incident_grouped_at AS changed,
               i.first_at, i.last_at, i.signal_count, i.entities, i.source_types, i.kinds
        FROM triage_claims c2
        JOIN incidents i ON i.id = c2.incident_id
        WHERE i.needs_triage
          AND (c2.lease_until IS NULL OR c2.lease_until <= now())
          AND (i.grouped_at > c2.incident_grouped_at OR (
                  c2.gave_up_at IS NULL
                  AND c2.attempts < %(max_attempts)s
                  AND (c2.retry_at IS NULL OR c2.retry_at <= now())
              ))
        ORDER BY i.first_at, i.id
        LIMIT %(limit)s
        FOR UPDATE OF c2 SKIP LOCKED
    ) p
    WHERE c.incident_id = p.incident_id
    RETURNING c.claim_token, c.claimed_by, c.attempts, c.lease_until,
              p.incident_id, p.first_at, p.last_at, p.signal_count, p.entities,
              p.source_types, p.kinds
"""


def claim_incidents(
    conn: psycopg.Connection,
    *,
    worker: str,
    lease: timedelta,
    limit: int = 1,
    max_attempts: int = MAX_CLAIM_ATTEMPTS,
) -> list[IncidentClaim]:
    """Triyaj bekleyen sıradaki en çok `limit` olayı `worker` adına `lease` süreyle
    sahiplenir ve commit eder; `(first_at, id)` sırasıyla döner. İş yoksa boş liste."""
    _require_idle(conn, "claim_incidents")
    _check_claim_args(worker, lease, limit, max_attempts)
    params = {"worker": worker, "lease": lease, "limit": limit, "max_attempts": max_attempts}
    with conn.transaction():
        _lock_timeout(conn)
        conn.execute(_ENSURE_TRIAGE_CLAIMS)
        rows = conn.execute(_CLAIM_INCIDENTS, params).fetchall()
    claims = [
        IncidentClaim(
            incident=PendingIncident(*row[4:8], tuple(row[8]), tuple(row[9]), tuple(row[10])),
            token=row[0],
            worker=row[1],
            attempts=row[2],
            lease_until=row[3],
        )
        for row in rows
    ]
    claims.sort(key=lambda c: (c.incident.first_at, c.incident.id))
    return claims


def complete_incident_claim(conn: psycopg.Connection, claim: IncidentClaim) -> bool:
    """Triyaj bittikten sonra (sonuç yazıldı ya da olayın sinyali kalmadı) sahiplenmeyi
    bitirir ve sayaçları sıfırlar; commit eder. `False`: sahiplenme artık bu işçide değil.

    Sonuç yazılıp bayrak açık kaldıysa (sinyaller arada değişti) olay yeniden alınabilir: bu
    bilerek böyledir, değişen olay yeniden triyaj ister.
    """
    _require_idle(conn, "complete_incident_claim")
    with conn.transaction():
        _lock_timeout(conn)
        return _complete(conn, _TRIAGE, claim.incident.id, claim.token)


def fail_incident_claim(
    conn: psycopg.Connection,
    claim: IncidentClaim,
    *,
    error: str,
    permanent: bool = False,
    retry_after: timedelta | None = None,
    max_attempts: int = MAX_CLAIM_ATTEMPTS,
) -> FailOutcome | None:
    """`fail_quarantine_claim`'in olay için olanı (ör. triyajda `Skipped`)."""
    _require_idle(conn, "fail_incident_claim")
    return _fail(
        conn,
        _TRIAGE,
        claim.incident.id,
        claim.token,
        error=error,
        permanent=permanent,
        retry_after=retry_after,
        max_attempts=max_attempts,
    )


def release_incident_claim(conn: psycopg.Connection, claim: IncidentClaim) -> bool:
    """`release_quarantine_claim`'in olay için olanı."""
    _require_idle(conn, "release_incident_claim")
    return _release(conn, _TRIAGE, claim.incident.id, claim.token)


# --- ortak ---------------------------------------------------------------------------------

# (tablo, anahtar sütunu); yalnız bu iki sabit kullanılır.
_Target = tuple[sql.Identifier, sql.Identifier]
_QUARANTINE: _Target = (sql.Identifier("quarantine_claims"), sql.Identifier("raw_id"))
_TRIAGE: _Target = (sql.Identifier("triage_claims"), sql.Identifier("incident_id"))

_CLEAR_LEASE = sql.SQL(
    "claimed_by = NULL, claim_token = NULL, claimed_at = NULL, lease_until = NULL"
)


def _complete(conn: psycopg.Connection, target: _Target, value: str, token: UUID) -> bool:
    """Açık işlemin içinde çağrılır."""
    table, key = target
    cursor = conn.execute(
        sql.SQL(
            """
            UPDATE {table} SET {clear},
                attempts = 0, last_error = NULL, retry_at = NULL, gave_up_at = NULL
            WHERE {key} = %s AND claim_token = %s
            """
        ).format(table=table, key=key, clear=_CLEAR_LEASE),
        (value, token),
    )
    return cursor.rowcount == 1


def _fail(
    conn: psycopg.Connection,
    target: _Target,
    value: str,
    token: UUID,
    *,
    error: str,
    permanent: bool,
    retry_after: timedelta | None,
    max_attempts: int,
) -> FailOutcome | None:
    if retry_after is not None and retry_after < timedelta(0):
        raise ValueError("retry_after must not be negative")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    params = {
        "error": _label(error),
        "permanent": permanent,
        "retry_after": retry_after,
        "base": RETRY_BASE,
        "cap": RETRY_MAX,
        "max_attempts": max_attempts,
        "value": value,
        "token": token,
    }
    table, key = target
    # Geri çekilme: base x 2^(attempts-1), en çok cap (üs taşmasın diye sınırlı).
    query = sql.SQL(
        """
        UPDATE {table} SET {clear},
            last_error = %(error)s,
            retry_at = now() + COALESCE(
                %(retry_after)s::interval,
                LEAST(%(base)s::interval * power(2, LEAST(attempts - 1, 30)), %(cap)s::interval)
            ),
            gave_up_at = CASE WHEN %(permanent)s OR attempts >= %(max_attempts)s THEN now() END
        WHERE {key} = %(value)s AND claim_token = %(token)s
        RETURNING gave_up_at IS NOT NULL
        """
    ).format(table=table, key=key, clear=_CLEAR_LEASE)
    with conn.transaction():
        _lock_timeout(conn)
        row = conn.execute(query, params).fetchone()
    if row is None:
        return None
    return "gave_up" if row[0] else "retry"


def _release(conn: psycopg.Connection, target: _Target, value: str, token: UUID) -> bool:
    table, key = target
    query = sql.SQL(
        """
        UPDATE {table} SET {clear}, attempts = GREATEST(attempts - 1, 0)
        WHERE {key} = %s AND claim_token = %s
        """
    ).format(table=table, key=key, clear=_CLEAR_LEASE)
    with conn.transaction():
        _lock_timeout(conn)
        cursor = conn.execute(query, (value, token))
    return cursor.rowcount == 1
