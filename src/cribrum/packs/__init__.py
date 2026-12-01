"""Alan paketleri: bir senaryoya özel adaptörler, prosedürler ve örnek sinyaller.

Bağımlılık tek yönlüdür: paketler `core`'u kullanır, `core` paketleri tanımaz.
"""

from __future__ import annotations

from importlib.resources import files

from cribrum.core.runbooks import RunbookPack, parse_runbooks

PACK_NAMES = ("saas", "efatura", "fleet")


def load_pack(name: str) -> RunbookPack:
    """Pakete gömülü prosedür dosyasını okur ve doğrular."""
    if name not in PACK_NAMES:
        raise ValueError(f"Unknown pack: {name!r}")
    return parse_runbooks(files("cribrum.packs").joinpath(name, "runbooks.toml").read_bytes())
