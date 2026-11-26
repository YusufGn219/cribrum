"""Çalışma ortamı ayarları.

Ortam `CRIBRUM_ENV` ile seçilir:
- `dev`: sentetik veriyle geliştirme ve deneme.
- `prod`: gerçek yerel veriyle, raporlanan sonuçları üreten çalışma.

İki ortam ayrı veritabanı dosyası kullanır; böylece deneme verisi raporlanan
sonuçlara karışmaz. Ortam verilmezse güvenli taraf olan `dev` seçilir.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

Env = Literal["dev", "prod"]

VALID_ENVS: tuple[Env, ...] = ("dev", "prod")
DEFAULT_ENV: Env = "dev"
DEFAULT_DATA_DIR = "data"


@dataclass(frozen=True)
class Settings:
    env: Env
    data_dir: Path

    @property
    def db_path(self) -> Path:
        # Her ortamın kendi SQLite dosyası var: data/dev.db, data/prod.db
        return self.data_dir / f"{self.env}.db"


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Ayarları ortam değişkenlerinden okur; geçersiz ortam adında hata verir."""
    source = os.environ if environ is None else environ

    raw_env = source.get("CRIBRUM_ENV", DEFAULT_ENV).strip().lower()
    if raw_env not in VALID_ENVS:
        raise ValueError(
            f"Invalid CRIBRUM_ENV {raw_env!r}; expected one of: {', '.join(VALID_ENVS)}"
        )

    data_dir = Path(source.get("CRIBRUM_DATA_DIR", DEFAULT_DATA_DIR))
    return Settings(env=cast(Env, raw_env), data_dir=data_dir)
