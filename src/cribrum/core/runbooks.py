"""Prosedür (runbook) dosyasını okur, doğrular ve BM25 ile arar.

Bu modül paketleri tanımaz: dosya içeriği çağırandan gelir.

Dosya biçimi (TOML): `notice`, `min_score` ve en az bir `[[runbook]]` (`id`, `title`,
`symptoms`, `action`). Bilinmeyen, eksik ya da boş alan ve yinelenen kimlik hatadır.

İsteğe bağlı iki liste, olayın hangi pakete ait olduğunu belirlemek içindir (aramaya
girmez): `source_ids` (paketin tanıdığı kaynak kimlikleri, birebir eşleşir) ve `keywords`
(paketin ayırt edici kelimeleri; harf ve aksan farkı yok sayılır, kelime başında aranır,
sonu `*` ise ek alabilir).

Arama başlık ve belirtiler üzerinde yapılır; önerilen adım dizine girmez. Puanı
`min_score` altındaki madde aday sayılmaz; hiç aday kalmazsa sonuç "prosedür yok"tur.
"""

from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass

from cribrum.core.bm25 import BM25Index, tokenize
from cribrum.core.entities import fold

MAX_MATCHES = 3
# Kök kırpma (2026-11-30, elle yazılmış örnek sorgular, ilk 3 isabeti): kırpmasız
# saas 16/20, efatura 11/12; ilk 5 harf 20/20, 12/12.
PREFIX_LENGTH: int | None = 5

_ID = re.compile(r"[A-Z]+-[0-9]{2,}")
_FILE_KEYS = {"notice", "min_score", "runbook"}
_OPTIONAL_FILE_KEYS = frozenset({"source_ids", "keywords"})
_RUNBOOK_KEYS = {"id", "title", "symptoms", "action"}


class RunbookError(ValueError):
    """Prosedür dosyası biçime uymuyor."""


@dataclass(frozen=True)
class Runbook:
    id: str
    title: str
    symptoms: tuple[str, ...]
    action: str


@dataclass(frozen=True)
class RunbookPack:
    notice: str
    min_score: float
    runbooks: tuple[Runbook, ...]
    source_ids: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class Match:
    runbook: Runbook
    score: float


@dataclass(frozen=True)
class SearchResult:
    # En iyi önce; boşsa "prosedür yok".
    matches: tuple[Match, ...]
    # Eşikten bağımsız en yüksek puan (hiç ortak kelime yoksa 0).
    best_score: float
    min_score: float

    @property
    def no_procedure(self) -> bool:
        return not self.matches


def parse_runbooks(data: bytes) -> RunbookPack:
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise RunbookError(f"Runbook file is not valid UTF-8 TOML: {exc}") from exc
    _require_keys(raw, _FILE_KEYS, "runbook file", _OPTIONAL_FILE_KEYS)
    source_ids = _text_list(raw, "source_ids")
    keywords = _text_list(raw, "keywords")
    for keyword in keywords:
        stem = keyword.removesuffix("*")
        if "*" in stem or not fold(stem):
            raise RunbookError(f"invalid keyword {keyword!r}: '*' is allowed only at the end")

    notice = _require_text(raw["notice"], "notice")
    min_score = raw["min_score"]
    if (
        isinstance(min_score, bool)
        or not isinstance(min_score, int | float)
        or not math.isfinite(min_score)
        or min_score <= 0
    ):
        raise RunbookError("min_score must be a positive number")

    entries = raw["runbook"]
    if not isinstance(entries, list) or not entries:
        raise RunbookError("runbook must be a non-empty list of tables")

    runbooks: list[Runbook] = []
    seen: set[str] = set()
    for number, entry in enumerate(entries, start=1):
        where = f"runbook #{number}"
        if not isinstance(entry, dict):
            raise RunbookError(f"{where} must be a table")
        _require_keys(entry, _RUNBOOK_KEYS, where)
        runbook_id = _require_text(entry["id"], f"{where}: id")
        if not _ID.fullmatch(runbook_id):
            raise RunbookError(f"{where}: invalid id {runbook_id!r} (expected e.g. ABC-01)")
        if runbook_id in seen:
            raise RunbookError(f"Duplicate runbook id: {runbook_id}")
        seen.add(runbook_id)
        symptoms = entry["symptoms"]
        if not isinstance(symptoms, list) or not symptoms:
            raise RunbookError(f"{runbook_id}: symptoms must be a non-empty list")
        runbooks.append(
            Runbook(
                id=runbook_id,
                title=_require_text(entry["title"], f"{runbook_id}: title"),
                symptoms=tuple(_require_text(s, f"{runbook_id}: symptom") for s in symptoms),
                action=_require_text(entry["action"], f"{runbook_id}: action"),
            )
        )
    return RunbookPack(
        notice=notice,
        min_score=float(min_score),
        runbooks=tuple(runbooks),
        source_ids=source_ids,
        keywords=keywords,
    )


class RunbookIndex:
    def __init__(self, pack: RunbookPack, prefix_length: int | None = PREFIX_LENGTH):
        self.pack = pack
        self.prefix_length = prefix_length
        self._index = BM25Index(
            [tokenize(" ".join((r.title, *r.symptoms)), prefix_length) for r in pack.runbooks]
        )

    def search(self, text: str) -> SearchResult:
        hits = self._index.search(tokenize(text, self.prefix_length), k=MAX_MATCHES)
        return SearchResult(
            matches=tuple(
                Match(self.pack.runbooks[doc_id], score)
                for doc_id, score in hits
                if score >= self.pack.min_score
            ),
            best_score=hits[0][1] if hits else 0.0,
            min_score=self.pack.min_score,
        )


def _text_list(table: dict, key: str) -> tuple[str, ...]:
    if key not in table:
        return ()
    values = table[key]
    if not isinstance(values, list) or not values:
        raise RunbookError(f"{key} must be a non-empty list")
    texts = tuple(_require_text(value, f"{key} entry") for value in values)
    if len(set(texts)) != len(texts):
        raise RunbookError(f"{key} has duplicate entries")
    return texts


def _require_keys(
    table: dict, expected: set[str], where: str, optional: frozenset[str] = frozenset()
) -> None:
    missing = expected - table.keys()
    if missing:
        raise RunbookError(f"{where}: missing field(s): {', '.join(sorted(missing))}")
    unknown = table.keys() - expected - optional
    if unknown:
        raise RunbookError(f"{where}: unknown field(s): {', '.join(sorted(unknown))}")


def _require_text(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RunbookError(f"{where} must be non-empty text")
    return value.strip()
