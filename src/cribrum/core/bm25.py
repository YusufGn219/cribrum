"""Anahtar kelime araması: Türkçe'ye duyarlı bölücü ve küçük bir BM25 dizini.

`rag_service/bm25.py` dosyasından uyarlandı: numpy yok, dizin kaydetme/yükleme yok, harf
katlama için `cribrum.core.entities.fold` kullanılır, isteğe bağlı kök kırpma eklendi.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Sequence

from cribrum.core.entities import fold

_APOSTROPHE_SUFFIX = re.compile(r"['’‘`´]\w*")
_RUN = re.compile(r"\w+")
_CAMEL = re.compile(
    r"(?<=[a-zçğıöşü0-9])(?=[A-ZÇĞİÖŞÜ])"  # fooBar -> foo Bar
    r"|(?<=[A-ZÇĞİÖŞÜ])(?=[A-ZÇĞİÖŞÜ][a-zçğıöşü])"  # HTTPServer -> HTTP Server
)


def tokenize(text: str, prefix_length: int | None = None) -> list[str]:
    """Metni arama belirteçlerine böler.

    Tanımlayıcılar (CamelCase, snake_case) hem bütün hem parçalarıyla verilir. Kesme
    işaretinden sonraki ek atılır. `prefix_length` verilirse her belirteç ilk o kadar
    karaktere kırpılır (basit kök yaklaşımı); verilmezse kelime yalnız kendisiyle eşleşir.
    """
    tokens: list[str] = []
    # Ayrışık yazılmış "ç" gibi harfler kelimeyi ortadan bölmesin.
    text = unicodedata.normalize("NFC", text)
    for run in _RUN.findall(_APOSTROPHE_SUFFIX.sub("", text)):
        parts: list[str] = []
        for segment in run.split("_"):
            if segment:
                parts.extend(_CAMEL.sub(" ", segment).split())
        if not parts:
            continue
        whole = "_".join(fold(run).split())
        candidates = [whole]
        if len(parts) > 1:
            candidates += ["_".join(fold(part).split()) for part in parts]
        tokens.extend(token[:prefix_length] for token in candidates if len(token) > 1)
    return tokens


class BM25Index:
    def __init__(self, docs: Sequence[Sequence[str]], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.n = len(docs)
        self._lengths = [len(doc) for doc in docs]
        total = sum(self._lengths)
        self._avgdl = total / self.n if total else 1.0
        self._postings: dict[str, list[tuple[int, int]]] = {}
        for doc_id, tokens in enumerate(docs):
            for term, tf in Counter(tokens).items():
                self._postings.setdefault(term, []).append((doc_id, tf))
        self._idf = {
            term: math.log(1 + (self.n - len(posting) + 0.5) / (len(posting) + 0.5))
            for term, posting in self._postings.items()
        }

    def scores(self, query_tokens: Sequence[str]) -> list[float]:
        out = [0.0] * self.n
        for term in sorted(set(query_tokens)):  # tekrar eden sorgu kelimesi bir kez sayılır
            for doc_id, tf in self._postings.get(term, ()):
                norm = self.k1 * (1 - self.b + self.b * self._lengths[doc_id] / self._avgdl)
                out[doc_id] += self._idf[term] * tf * (self.k1 + 1) / (tf + norm)
        return out

    def search(self, query_tokens: Sequence[str], k: int = 10) -> list[tuple[int, float]]:
        """Puanı 0'dan büyük ilk k (belge no, puan); eşitlikte küçük belge no önce."""
        hits = [(doc_id, score) for doc_id, score in enumerate(self.scores(query_tokens)) if score]
        hits.sort(key=lambda hit: (-hit[1], hit[0]))
        return hits[:k]
