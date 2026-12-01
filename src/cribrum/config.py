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

LLM sunucusu (veritabanı ayarlarından ayrı okunur, `load_llm_settings`):
- `CRIBRUM_LLM_BASE_URL`: OpenAI uyumlu uç, `/v1` dahil.
- `CRIBRUM_LLM_MODEL`: sunucudaki model adı.
- `CRIBRUM_LLM_TIMEOUT_SECONDS`: her ağ işlemi için süre sınırı.
Verilmeyen değişken varsayılanı alır; verilip boş bırakılan reddedilir.

Sürekli çalışan işçi (`cribrum worker`, `load_worker_settings`):
- `CRIBRUM_INBOX_DIR`: giriş klasörü; varsayılan `<CRIBRUM_DATA_DIR>/raw/inbox/<ortam>` (git
  dışı; dev ve prod ayrı klasördür, biri ötekinin dosyasını almaz).
- `CRIBRUM_INBOX_SOURCES`: alt klasör adı -> kaynak kimliği eşleme dosyası (TOML);
  verilmezse pakettekiler (`cribrum/resources/inbox_sources.toml`).
- `CRIBRUM_WORKER_POLL_SECONDS`: boştayken iki yoklama arası süre.
- `CRIBRUM_INBOX_SETTLE_SECONDS`: dosya en son bu kadar önce değişmişse alınır (yazım bitti).
- `CRIBRUM_INBOX_MAX_FILE_MB` (20), `CRIBRUM_INBOX_MAX_RECORDS` (50 000),
  `CRIBRUM_INBOX_MAX_TEXT_MB` (100; dosyadan çıkan kayıtların toplam metni, karakter olarak:
  CSV başlığı her kayda eklenir): sınırı aşan dosya okunmadan ya da kayıtları üretilmeden
  `_failed`'e gider. 1 MB = 1 048 576 (bayt ya da karakter). Yalnız işçi uygular; elle
  `cribrum ingest` uygulamaz.
Aynı kural: verilmeyen varsayılanı alır, verilip boş ya da geçersiz olan reddedilir.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from urllib.parse import urlsplit

import httpx
import psycopg.conninfo

Env = Literal["dev", "prod"]

VALID_ENVS: tuple[Env, ...] = ("dev", "prod")
DEFAULT_ENV: Env = "dev"
DEFAULT_DATA_DIR = "data"

# Yalnız yerel geliştirme sunucusu içindir; prod parolası ortam değişkeninden gelir.
DEV_DATABASE_URL = "postgresql://cribrum:cribrum@127.0.0.1:20222/cribrum_dev"
TEST_DATABASE_URL = "postgresql://cribrum:cribrum@127.0.0.1:20222/cribrum_test"

DEFAULT_LLM_BASE_URL = "http://localhost:8000/v1"
DEFAULT_LLM_MODEL = "cyankiwi/Qwen3.5-2B-AWQ-BF16-INT8"
DEFAULT_LLM_TIMEOUT_SECONDS = 60.0
MAX_LLM_TIMEOUT_SECONDS = 3600.0

DEFAULT_INBOX_SUBDIR = Path("raw") / "inbox"
DEFAULT_WORKER_POLL_SECONDS = 5.0
MIN_WORKER_POLL_SECONDS = 0.1
MAX_WORKER_POLL_SECONDS = 3600.0
DEFAULT_INBOX_SETTLE_SECONDS = 5.0
MAX_INBOX_SETTLE_SECONDS = 3600.0
DEFAULT_INBOX_MAX_FILE_MB = 20.0
MAX_INBOX_MAX_FILE_MB = 1024.0
DEFAULT_INBOX_MAX_RECORDS = 50_000
MAX_INBOX_MAX_RECORDS = 10_000_000
DEFAULT_INBOX_MAX_TEXT_MB = 100.0
MAX_INBOX_MAX_TEXT_MB = 4096.0
_MB = 1024 * 1024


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


@dataclass(frozen=True)
class LLMSettings:
    base_url: str
    model: str
    timeout_seconds: float


def load_llm_settings(environ: Mapping[str, str] | None = None) -> LLMSettings:
    """LLM ayarlarını okur ve doğrular; veritabanı ayarı gerektirmez."""
    source = os.environ if environ is None else environ

    base_url = source.get("CRIBRUM_LLM_BASE_URL", DEFAULT_LLM_BASE_URL).strip()
    model = source.get("CRIBRUM_LLM_MODEL", DEFAULT_LLM_MODEL).strip()
    if not model or not model.isprintable() or any(char.isspace() for char in model):
        raise ValueError("Invalid CRIBRUM_LLM_MODEL: expected a model name without spaces")

    raw_timeout = source.get("CRIBRUM_LLM_TIMEOUT_SECONDS", str(DEFAULT_LLM_TIMEOUT_SECONDS))
    try:
        timeout = float(raw_timeout)
    except ValueError:
        timeout = math.nan
    # `nan` her karşılaştırmada yanlış döner, `inf` üst sınıra takılır.
    if not 0 < timeout <= MAX_LLM_TIMEOUT_SECONDS:
        raise ValueError(
            f"Invalid CRIBRUM_LLM_TIMEOUT_SECONDS {raw_timeout!r}; "
            f"expected a number above 0 and at most {MAX_LLM_TIMEOUT_SECONDS:g}"
        )

    return LLMSettings(base_url=_llm_base_url(base_url), model=model, timeout_seconds=timeout)


def _llm_base_url(url: str) -> str:
    # Adres mesaja eklenmez: yanlışlıkla parola ya da anahtar içerebilir.
    error = ValueError(
        "Invalid CRIBRUM_LLM_BASE_URL (not shown): expected http(s)://host[:port][/path] "
        "without user, password, query, fragment or spaces; "
        "each host label 1 to 63 characters"
    )
    if not url.isprintable() or any(char.isspace() for char in url):
        raise error
    try:
        parts = urlsplit(url)
        _ = parts.port  # geçersiz portta `ValueError`
        target = httpx.URL(url)
        _ = target.host  # bozuk punycode (`xn--`) burada hata verir
        # Bağlanırken ad bu kodlamadan geçer: boş ya da 63'ten uzun etiket `UnicodeError`.
        target.raw_host.decode("ascii").encode("idna")
    except (ValueError, httpx.InvalidURL):
        raise error from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise error
    if "@" in parts.netloc or "?" in url or "#" in url:
        raise error
    return url.rstrip("/")


@dataclass(frozen=True)
class WorkerSettings:
    inbox_dir: Path
    # `None`: paketteki eşleme dosyası.
    sources_file: Path | None
    poll_seconds: float
    settle_seconds: float
    # Bırakılan dosyanın sınırları (`ingest.IngestLimits`).
    max_file_bytes: int = int(DEFAULT_INBOX_MAX_FILE_MB * _MB)
    max_records: int = DEFAULT_INBOX_MAX_RECORDS
    max_text_chars: int = int(DEFAULT_INBOX_MAX_TEXT_MB * _MB)


def load_worker_settings(
    settings: Settings, environ: Mapping[str, str] | None = None
) -> WorkerSettings:
    """İşçi ayarlarını okur; varsayılan giriş klasörü veri klasörü ve ortamdan gelir."""
    source = os.environ if environ is None else environ

    def path(name: str) -> Path | None:
        if name not in source:
            return None
        value = source[name].strip()
        if not value:
            raise ValueError(f"Invalid {name}: it is set but empty")
        return Path(value)

    inbox = path("CRIBRUM_INBOX_DIR") or settings.data_dir / DEFAULT_INBOX_SUBDIR / settings.env
    return WorkerSettings(
        inbox_dir=inbox,
        sources_file=path("CRIBRUM_INBOX_SOURCES"),
        poll_seconds=_seconds(
            source,
            "CRIBRUM_WORKER_POLL_SECONDS",
            DEFAULT_WORKER_POLL_SECONDS,
            MIN_WORKER_POLL_SECONDS,
            MAX_WORKER_POLL_SECONDS,
        ),
        settle_seconds=_seconds(
            source,
            "CRIBRUM_INBOX_SETTLE_SECONDS",
            DEFAULT_INBOX_SETTLE_SECONDS,
            0.0,
            MAX_INBOX_SETTLE_SECONDS,
        ),
        max_file_bytes=_megabytes(
            source, "CRIBRUM_INBOX_MAX_FILE_MB", DEFAULT_INBOX_MAX_FILE_MB, MAX_INBOX_MAX_FILE_MB
        ),
        max_records=_count(
            source, "CRIBRUM_INBOX_MAX_RECORDS", DEFAULT_INBOX_MAX_RECORDS, MAX_INBOX_MAX_RECORDS
        ),
        max_text_chars=_megabytes(
            source, "CRIBRUM_INBOX_MAX_TEXT_MB", DEFAULT_INBOX_MAX_TEXT_MB, MAX_INBOX_MAX_TEXT_MB
        ),
    )


def _seconds(
    source: Mapping[str, str], name: str, default: float, low: float, high: float
) -> float:
    raw = source.get(name, str(default))
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    # `nan` her karşılaştırmada yanlış döner, `inf` üst sınıra takılır.
    if not low <= value <= high:
        raise ValueError(f"Invalid {name} {raw!r}; expected a number from {low:g} to {high:g}")
    return value


def _megabytes(source: Mapping[str, str], name: str, default: float, high: float) -> int:
    """MB (1 MB = 1 048 576) cinsinden pozitif sayı; bayt (ya da karakter) sayısı döner."""
    raw = source.get(name, str(default))
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not 0 < value <= high or int(value * _MB) < 1:
        raise ValueError(f"Invalid {name} {raw!r}; expected a number above 0 and at most {high:g}")
    return int(value * _MB)


def _count(source: Mapping[str, str], name: str, default: int, high: int) -> int:
    raw = source.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 1 <= value <= high:
        raise ValueError(f"Invalid {name} {raw!r}; expected a whole number from 1 to {high}")
    return value


def load_test_database_url(environ: Mapping[str, str] | None = None) -> str:
    """Testlerin veritabanı; adı `_test` ile bitmiyorsa testler başlamaz."""
    source = os.environ if environ is None else environ
    url = source.get("CRIBRUM_TEST_DATABASE_URL", "").strip() or TEST_DATABASE_URL
    return require_suffix(url, "test")
