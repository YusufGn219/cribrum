"""Komut satırı giriş noktası.

Şimdilik yalnızca sürümü ve seçili ortamı yazar. `ingest`, `triage`, `eval`
komutları sonraki işlerde eklenecek.
"""

from __future__ import annotations

import sys

from cribrum import __version__
from cribrum.config import load_settings


def main() -> int:
    try:
        settings = load_settings()
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(f"cribrum {__version__} (env: {settings.env}, db: {settings.db_path.as_posix()})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
