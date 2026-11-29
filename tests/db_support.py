"""Veritabanı testlerinin fixture'ları (`conftest.py` bağlar).

- `db_url`: test veritabanının adresi; adı `_test` ile bitmek zorundadır.
- `empty_db`: boşaltılmış, göç uygulanmamış veritabanına bağlantı.
- `db`: boşaltılmış ve göç edilmiş veritabanına bağlantı (autocommit kapalı, işlemsiz).

Postgres'e ulaşılamazsa testler atlanmaz, hata verir.
Her kullanımda `public` şeması silinip yeniden kurulur: aynı test veritabanını iki test
koşusu aynı anda kullanamaz.
"""

from collections.abc import Iterator

import psycopg
import pytest

from cribrum.config import database_label, load_test_database_url
from cribrum.store import migrate

CONNECT_TIMEOUT_SECONDS = 5
# Ulaşılamayan sunucu için her test zaman aşımını yeniden beklemesin.
_unreachable: dict[str, str] = {}


def connect_test_db(url: str, **kwargs) -> psycopg.Connection:
    """Test veritabanına bağlanır; ulaşılamazsa açık bir mesajla testi düşürür."""
    if url not in _unreachable:
        try:
            return psycopg.connect(url, connect_timeout=CONNECT_TIMEOUT_SECONDS, **kwargs)
        except psycopg.OperationalError as exc:
            _unreachable[url] = str(exc)
    pytest.fail(
        f"Postgres test database is not reachable: {database_label(url)}\n"
        "Database tests are not skipped. Start the server with:\n"
        "  docker compose --profile dev up -d db-dev\n"
        f"Cause: {_unreachable[url]}",
        pytrace=False,
    )


def reset_test_db(url: str) -> None:
    """Test veritabanındaki her şeyi siler. Yalnız adı `_test` ile bitende çalışır."""
    with connect_test_db(url, autocommit=True) as conn:
        # Adrese değil, gerçekten bağlanılan veritabanının adına bakılır.
        name = conn.execute("SELECT current_database()").fetchone()[0]
        if not name.endswith("_test"):
            pytest.fail(f"refusing to wipe database {name!r}", pytrace=False)
        # Açık kalmış bir bağlantı kilit tutuyorsa sonsuza dek beklemek yerine hata ver.
        conn.execute("SET lock_timeout = '10s'")
        conn.execute("DROP SCHEMA IF EXISTS public CASCADE")
        conn.execute("CREATE SCHEMA public")


@pytest.fixture
def db_url() -> str:
    return load_test_database_url()


@pytest.fixture
def empty_db(db_url: str) -> Iterator[psycopg.Connection]:
    reset_test_db(db_url)
    conn = connect_test_db(db_url)
    try:
        yield conn
    finally:
        # Commit edilmemiş iş atılır.
        conn.close()


@pytest.fixture
def db(empty_db: psycopg.Connection) -> psycopg.Connection:
    migrate(empty_db)
    return empty_db
