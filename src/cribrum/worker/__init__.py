"""Sürekli çalışan işçi (`cribrum worker`): giriş klasörünü izler, yükler, LLM yedeğini,
gruplamayı ve triyajı kendi başına yürütür. Ayrıntı: `worker.loop`, `worker.inbox`."""

from __future__ import annotations

import logging
import sys
import time

from cribrum.adapters import default_adapters
from cribrum.config import Settings, load_llm_settings, load_worker_settings
from cribrum.core.entities import EntityMap
from cribrum.core.priority import PriorityRules
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.triage import PackRouter
from cribrum.worker.inbox import Inbox, load_source_map
from cribrum.worker.loop import Worker, claim_lease, ingest_limits, worker_name

EXIT_FAILURE = 1
EXIT_USAGE = 2

__all__ = ["Inbox", "Worker", "claim_lease", "load_source_map", "run_worker", "worker_name"]


def run_worker(settings: Settings, *, once: bool = False, install_signals: bool = True) -> int:
    """Ayarları okur, işçiyi kurar ve çalıştırır; çıkış kodu döner."""
    try:
        llm = load_llm_settings()
        options = load_worker_settings(settings)
        sources = load_source_map(options.sources_file)
    except ValueError as exc:
        _error(str(exc))
        return EXIT_USAGE
    try:
        router = PackRouter({name: load_pack(name) for name in PACK_NAMES})
        rules = PriorityRules.load()
        entities = EntityMap.load()
    except (OSError, ValueError) as exc:
        _error(f"could not load procedure packs, priority rules or entity aliases: {exc}")
        return EXIT_FAILURE

    name = worker_name()
    inbox = Inbox(options.inbox_dir, sources, worker=name, settle_seconds=options.settle_seconds)
    worker = Worker(
        settings,
        llm,
        inbox,
        adapters=default_adapters(),
        router=router,
        rules=rules,
        entities=entities,
        poll_seconds=options.poll_seconds,
        name=name,
        limits=ingest_limits(options),
    )
    logger = logging.getLogger("cribrum.worker")
    handler = _log_handler()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    restore = worker.install_signal_handlers() if install_signals else None
    try:
        return worker.run(once=once)
    finally:
        if restore is not None:
            restore()
        logger.removeHandler(handler)


def _log_handler() -> logging.Handler:
    """Standart çıktıya, UTC zamanlı satırlar."""
    handler = logging.StreamHandler(sys.stdout)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%dT%H:%M:%SZ")
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)
    return handler


def _error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
