"""Alt süreçte işçi (sinyal testi için): `python worker_process.py <test-db-url> <data-dir>`.

`cribrum worker` yalnız `_dev`/`_prod` veritabanı kabul eder; test veritabanı burada doğrudan
verilir. Diğer ayarlar ortam değişkenlerinden okunur (CRIBRUM_INBOX_DIR...).
"""

import sys
from pathlib import Path

from cribrum.config import Settings
from cribrum.worker import run_worker

if __name__ == "__main__":
    url, data_dir = sys.argv[1], sys.argv[2]
    settings = Settings(env="dev", data_dir=Path(data_dir), database_url=url)
    sys.exit(run_worker(settings))
