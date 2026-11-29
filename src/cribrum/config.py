"""Çalışma ortamı ayarları.

Ortam `CRIBRUM_ENV` ile seçilir:
- `dev`: sentetik veriyle geliştirme ve deneme.
- `prod`: gerçek yerel veriyle, raporlanan sonuçları üreten çalışma.

Veritabanı:
- dev ve test aynı Postgres sunucusunda (`db-dev`, makinede `127.0.0.1:20222`),
  ayrı veritabanlarında: `cribrum_dev`, `cribrum_test`.
- prod ayrı bir sunucuda (`db-prod`), dışarıya port açılmaz; adresi her zaman
  `CRIBRUM_DATABASE_URL` ile verilir (parola koda yazılmaz).
- Veritabanı adı ortamla biter (`_dev`, `_prod`, `_test`); uymazsa ayar reddedilir.
  Böylece dev ayarıyla prod veritabanına yanlışlıkla yazılamaz.

Ortam verilmezse güvenli taraf olan `dev` seçilir.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

import psycopg.conninfo

Env = Literal["dev", "prod"]

VALID_ENVS: tuple[Env, ...] = ("dev", "prod")
DEFAULT_ENV: Env = "dev"
DEFAULT_DATA_DIR = "data"

# Yalnız yerel geliştirme sunucusu içindir; prod parolası ortam değişkeninden gelir.
DEV_DATABASE_URL = "postgresql://cribrum:cribrum@127.0.0.1:20222/cribrum_dev"
TEST_DATABASE_URL = "postgresql://cribrum:cribrum@127.0.0.1:20222/cribrum_test"


def database_name(url: str) -> str:
    """Bağlantı adresindeki veritabanı adını döndürür; ad yoksa hata verir."""
    try:
        params = psycopg.conninfo.conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        # libpq'nun hata metni adresi (parola dahil) aynen tekrarlar; mesaja eklenmez.
        raise ValueError("Invalid database URL (not shown: it may contain a password)") from None
    # Paroladaki kodlanmamış "@" sunucu adına taşar ve parola parçası günlüğe yazılırdı.
    if "@" in str(params.get("host", "")):
        raise ValueError("Invalid database URL: encode '@' in the password as %40")
    name = params.get("dbname")
    if not name:
        raise ValueError("Database URL must name a database")
    return str(name)


def database_label(url: str) -> str:
    """Parolasız gösterim: `ad@sunucu:port`."""
    params = psycopg.conninfo.conninfo_to_dict(url)
    host = params.get("host", "localhost")
    port = params.get("port", "5432")
    return f"{database_name(url)}@{host}:{port}"


def require_suffix(url: str, suffix: str) -> str:
    name = database_name(url)
    if not name.endswith(f"_{suffix}"):
        raise ValueError(f"Database {name!r} does not end with '_{suffix}'; refusing to use it")
    return url


@dataclass(frozen=True)
class Settings:
    env: Env
    data_dir: Path
    # Parola içerebilir: `repr(settings)` ile günlüğe düşmesin.
    database_url: str = field(repr=False)

    @property
    def database_label(self) -> str:
        return database_label(self.database_url)


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Ayarları ortam değişkenlerinden okur; geçersiz ortam ya da veritabanında hata verir."""
    source = os.environ if environ is None else environ

    raw_env = source.get("CRIBRUM_ENV", DEFAULT_ENV).strip().lower()
    if raw_env not in VALID_ENVS:
        raise ValueError(
            f"Invalid CRIBRUM_ENV {raw_env!r}; expected one of: {', '.join(VALID_ENVS)}"
        )
    env = cast(Env, raw_env)

    url = source.get("CRIBRUM_DATABASE_URL", "").strip()
    if not url:
        if env == "prod":
            raise ValueError("CRIBRUM_DATABASE_URL is required when CRIBRUM_ENV=prod")
        url = DEV_DATABASE_URL

    data_dir = Path(source.get("CRIBRUM_DATA_DIR", DEFAULT_DATA_DIR))
    return Settings(env=env, data_dir=data_dir, database_url=require_suffix(url, env))


def load_test_database_url(environ: Mapping[str, str] | None = None) -> str:
    """Testlerin veritabanı; adı `_test` ile bitmiyorsa testler başlamaz."""
    source = os.environ if environ is None else environ
    url = source.get("CRIBRUM_TEST_DATABASE_URL", "").strip() or TEST_DATABASE_URL
    return require_suffix(url, "test")
