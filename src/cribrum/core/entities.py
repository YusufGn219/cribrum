"""Varlık takma adları: kaynaklardaki farklı adları tek bir varlık adına çevirir.

Örnek: `payment-svc`, "Ödeme API" ve "ödemede sorun var" → `payment`.

Eşleştirme kuralları:
- Büyük/küçük harf, aksan ve ı/i farkı yok sayılır ("ÖDEME" = "odeme", "İade" = "iade").
  Python'un `casefold()`'u "İ"yi tek başına düzgün çeviremediği için önce elle
  düzeltilir.
- Yapılandırılmış alan (servis adı, bileşen adı) tam eşleşmeyle çözülür.
- Serbest metinde takma ad kelime başında aranır, sonu serbesttir; böylece Türkçe ekler
  ("ödemede", "ödemeyi") yakalanır.
- Daha uzun eşleşme kısa olanı yutar ("Ödeme API" → yalnız `payment`, ayrıca `api` sayılmaz).
- Hiç eşleşme yoksa ya da birden çok varlık eşleşirse sonuç `unknown`; belirsizlikte
  tahmin yapılmaz.
"""

from __future__ import annotations

import re
import tomllib
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path

UNKNOWN = "unknown"

_ENTITY_NAME = re.compile(r"^[a-z][a-z0-9_]*$")
_NON_ALNUM = re.compile(r"[^0-9a-z]+")


def fold(text: str) -> str:
    """Karşılaştırma anahtarı: küçük harf, aksansız, ı/i birleşik, harf-rakam, tek boşluk."""
    text = text.replace("İ", "i").replace("I", "i").replace("ı", "i")
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return " ".join(_NON_ALNUM.sub(" ", text).split())


@dataclass(frozen=True)
class EntityMap:
    # katlanmış takma ad -> varlık adı
    aliases: Mapping[str, str]

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Iterable[str]]) -> EntityMap:
        aliases: dict[str, str] = {}
        for entity, names in mapping.items():
            if not _ENTITY_NAME.match(entity) or entity == UNKNOWN:
                raise ValueError(f"Invalid entity name: {entity!r}")
            for name in (entity, *names):
                key = fold(name)
                if not key:
                    raise ValueError(f"Alias {name!r} of {entity!r} is empty after folding")
                owner = aliases.setdefault(key, entity)
                if owner != entity:
                    raise ValueError(f"Alias {name!r} is claimed by both {owner!r} and {entity!r}")
        return cls(aliases=aliases)

    @classmethod
    def load(cls, path: Path | None = None) -> EntityMap:
        """Takma ad dosyasını okur; yol verilmezse paketteki varsayılan dosya kullanılır."""
        if path is None:
            data = files("cribrum.resources").joinpath("entities.toml").read_bytes()
        else:
            data = Path(path).read_bytes()
        raw = tomllib.loads(data.decode("utf-8"))
        for entity, names in raw.items():
            if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
                raise ValueError(f"Aliases of {entity!r} must be a list of strings")
        return cls.from_mapping(raw)

    def resolve(self, name: str | None) -> str:
        """Yapılandırılmış alan için tam eşleşme."""
        if not name:
            return UNKNOWN
        return self.aliases.get(fold(name), UNKNOWN)

    def resolve_many(self, names: Iterable[str]) -> str:
        """Birden çok ad (ör. bileşen listesi): tek varlığa çıkıyorsa o, yoksa unknown."""
        found = {self.resolve(name) for name in names} - {UNKNOWN}
        return found.pop() if len(found) == 1 else UNKNOWN

    def find_in_text(self, *texts: str) -> str:
        """Serbest metinde takma ad arar; tam olarak bir varlık bulunursa onu döndürür."""
        haystack = " ".join(fold(t) for t in texts if t)
        if not haystack:
            return UNKNOWN

        spans: list[tuple[int, int, str]] = []
        for alias, entity in self.aliases.items():
            # Kelime başında başlar, sonu serbest: Türkçe ekleri yakalar.
            for match in re.finditer(rf"(?:^|(?<= )){re.escape(alias)}", haystack):
                spans.append((match.start(), match.end(), entity))

        # Daha uzun bir eşleşmenin içinde kalan kısa eşleşmeler atılır.
        kept = [
            (start, end, entity)
            for start, end, entity in spans
            if not any(s <= start and end <= e and (e - s) > (end - start) for s, e, _ in spans)
        ]
        found = {entity for _, _, entity in kept}
        return found.pop() if len(found) == 1 else UNKNOWN
