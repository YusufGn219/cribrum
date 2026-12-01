"""Şema göçleri: `migrations/NNN_ad.sql` dosyaları sırayla, bir kez uygulanır.

- Uygulanan göçler `schema_migrations` tablosunda tutulur.
- Bekleyen göçlerin tümü tek işlemde (transaction) uygulanır: biri düşerse hiçbiri kalmaz.
- `migrate` açık bir işlemin içinden çağrılamaz; döndüğünde göçler commit edilmiştir.
- Aynı anda iki `migrate` çalışırsa Postgres kilidiyle (advisory lock) sıraya girer.
- Kilit beklemesi sınırlıdır (`LOCK_TIMEOUT_MS`, hem göç kilidi hem tablo kilitleri): süre
  dolarsa `psycopg.errors.LockNotAvailable` olur, hiçbir göç kalmaz. Sınırsız beklemek, şema
  değiştiren kilit kuyrukta beklerken o tabloyu okuyan herkesi de durdururdu.
- Alım şema güncel değilse başlamaz (`ensure_current`); göç kendiliğinden yapılmaz.
- `pending` ve `ensure_current` işlemsiz bir bağlantıda arkada açık işlem bırakmaz.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from importlib.resources import files

import psycopg
from psycopg.pq import TransactionStatus

_FILE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
# Rastgele ama sabit bir sayı: yalnız bu uygulamanın göç kilidi.
_LOCK_ID = 0x0C81B0
# Bir kilit en çok bu kadar beklenir (Postgres `lock_timeout`, yalnız göç işlemi için).
LOCK_TIMEOUT_MS = 10_000


class SchemaOutdatedError(RuntimeError):
    """Veritabanı şeması kodla uyuşmuyor (eksik ya da kodun tanımadığı göç)."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def available() -> list[Migration]:
    folder = files("cribrum.store").joinpath("migrations")
    found = []
    for entry in folder.iterdir():
        if not entry.name.endswith(".sql"):
            continue
        match = _FILE.match(entry.name)
        if not match:
            # Yanlış adlandırılmış göç sessizce atlanmaz.
            raise RuntimeError(f"migration file name is not NNN_name.sql: {entry.name}")
        found.append(Migration(int(match.group(1)), entry.name, entry.read_text("utf-8")))
    found.sort(key=lambda m: m.version)
    versions = [m.version for m in found]
    if len(set(versions)) != len(versions):
        raise RuntimeError(f"duplicate migration versions: {versions}")
    return found


def _ensure_table(conn: psycopg.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    integer PRIMARY KEY,
            name       text NOT NULL,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )


def _applied(conn: psycopg.Connection) -> set[int]:
    exists = conn.execute("SELECT to_regclass('schema_migrations') IS NOT NULL").fetchone()
    if not exists or not exists[0]:
        return set()
    return {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}


def pending(conn: psycopg.Connection) -> list[Migration]:
    """Henüz uygulanmamış göçler."""
    # İşlem bloğu: okuma, bağlantıda örtük bir işlem açık bırakmasın.
    with conn.transaction():
        done = _applied(conn)
    return [m for m in available() if m.version not in done]


def migrate(conn: psycopg.Connection) -> list[str]:
    """Bekleyen göçleri uygular ve commit eder; uygulananların adlarını döndürür."""
    # Açık işlem içinde `transaction()` yalnız savepoint olur: göç "uygulandı" görünür,
    # bağlantı commit'siz kapanırsa sessizce kaybolur.
    if conn.info.transaction_status != TransactionStatus.IDLE:
        raise RuntimeError("migrate() needs an idle connection; commit or roll back first")

    applied: list[str] = []
    with conn.transaction():
        conn.execute("SELECT set_config('lock_timeout', %s, true)", (str(LOCK_TIMEOUT_MS),))
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_ID,))
        _ensure_table(conn)
        for migration in pending(conn):
            conn.execute(migration.sql)
            conn.execute(
                "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)",
                (migration.version, migration.name),
            )
            applied.append(migration.name)
    return applied


def ensure_current(conn: psycopg.Connection) -> None:
    """Şema kodla aynı değilse `SchemaOutdatedError` verir."""
    with conn.transaction():
        done = _applied(conn)
    known = {m.version: m.name for m in available()}

    waiting = [name for version, name in known.items() if version not in done]
    if waiting:
        names = ", ".join(waiting)
        raise SchemaOutdatedError(f"database schema is not current (pending: {names})")

    unknown = sorted(done - known.keys())
    if unknown:
        raise SchemaOutdatedError(
            f"database schema is newer than this code (unknown versions: {unknown})"
        )
