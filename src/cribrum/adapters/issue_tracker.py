"""Issue takip adaptörü (GitHub REST API issue nesnesi).

Bir ham kayıt = tek bir issue nesnesi (çekme betiği her satıra bir issue yazar).
Issue güncellenince (yeni yorum, kapanma) içerik değişir ve yeni ham kayıt olur;
`dedup_key` (issue no) gruplamada onu aynı olaya bağlar.

Kişisel veri: yazar, atananlar, avatarlar sinyale taşınmaz. Başlık ve metin Markdown
olarak maskelenir: kod blokları korunur, düz metindeki `@anma`, e-posta, telefon,
TC kimlik no ve vergi no maskelenir. Maskeden önce görünmez karakterler atılır
(`core.privacy.strip_invisible`); sürüm 1.1'den beri.
Pull request'ler issue değildir; nedeni yazılı olarak reddedilir.
"""

from __future__ import annotations

from typing import Any

from cribrum.adapters._common import parse_timestamp, require_str, try_json_object
from cribrum.core import kinds
from cribrum.core.adapter import Adapter, ParseError
from cribrum.core.entities import UNKNOWN, EntityMap, fold
from cribrum.core.privacy import mask_markdown, strip_invisible
from cribrum.core.schema import RawRecord, Signal

SOURCE_TYPE = "issue_tracker"

_REQUIRED_KEYS = {"number", "title", "state", "created_at", "html_url"}
_STATES = {"open", "closed"}

# Etiketteki kelimeye göre tür; ilk eşleşen grup kazanır (öncelik sırası).
# Türkçe ve İngilizce yazımlar, katlanmış (aksansız, küçük harf) halde.
_LABEL_KINDS: tuple[tuple[str, frozenset[str]], ...] = (
    (kinds.OUTAGE, frozenset({"outage", "incident", "down", "kesinti"})),
    (kinds.ERROR, frozenset({"bug", "crash", "regression", "error", "hata"})),
    (kinds.DEGRADATION, frozenset({"performance", "perf", "slow", "performans", "yavas"})),
    (kinds.INFO, frozenset({"feature", "enhancement", "question", "istek", "soru", "oneri"})),
)


class IssueTrackerAdapter(Adapter):
    name = "issue_tracker"
    # 1.1: görünmez karakterler maskeden önce atılır (başlık ve gövde değişebilir).
    version = "1.1"

    def __init__(self, entities: EntityMap) -> None:
        self.entities = entities

    def detect(self, raw: RawRecord) -> bool:
        obj = try_json_object(raw.content)
        return obj is not None and obj.keys() >= _REQUIRED_KEYS

    def parse(self, raw: RawRecord) -> Signal:
        obj = try_json_object(raw.content)
        if obj is None:
            raise ParseError("content is not a JSON object")
        if obj.get("pull_request") is not None:
            raise ParseError("pull request, not an issue")

        number = obj.get("number")
        if not isinstance(number, int) or isinstance(number, bool) or number <= 0:
            raise ParseError("field number must be a positive integer")
        title = mask_markdown(strip_invisible(require_str(obj, "title"))).strip()
        state = require_str(obj, "state").lower()
        if state not in _STATES:
            raise ParseError(f"unknown issue state: {state!r}")
        created_at = parse_timestamp(obj.get("created_at"), "created_at")
        updated_at = _optional_time(obj, "updated_at")
        closed_at = _optional_time(obj, "closed_at")

        body = obj.get("body")
        if body is not None and not isinstance(body, str):
            raise ParseError("field body must be a string")
        labels = _label_names(obj.get("labels"))

        entity = self.entities.resolve_many(labels)
        if entity == UNKNOWN:
            entity = self.entities.find_in_text(title)

        comments = obj.get("comments")
        return self.build_signal(
            raw,
            source_type=SOURCE_TYPE,
            title=title,
            body=mask_markdown(strip_invisible(body or "")),
            occurred_at=created_at,
            entity=entity,
            kind=_kind_from_labels(labels),
            attributes={
                "state": state,
                "state_reason": obj.get("state_reason")
                if isinstance(obj.get("state_reason"), str)
                else None,
                "labels": ", ".join(labels) or None,
                "comments": comments if isinstance(comments, int) else None,
                "html_url": obj.get("html_url") if isinstance(obj.get("html_url"), str) else None,
                "updated_at": updated_at.isoformat() if updated_at else None,
                "closed_at": closed_at.isoformat() if closed_at else None,
            },
            dedup_key=f"{raw.source_id}:{number}",
        )


def _optional_time(obj: dict[str, Any], key: str):
    value = obj.get(key)
    return parse_timestamp(value, key) if value else None


def _label_names(value: Any) -> list[str]:
    """GitHub etiketleri nesne ({"name": ...}) ya da düz metin olabilir."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ParseError("field labels must be a list")
    names = []
    for item in value:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            names.append(item["name"])
        elif isinstance(item, str):
            names.append(item)
    return names


def _kind_from_labels(labels: list[str]) -> str:
    # "type: bug", "kind/bug" gibi yazımlar için etiket kelimelere bölünür.
    words = {word for label in labels for word in fold(label).split()}
    for kind, vocabulary in _LABEL_KINDS:
        if words & vocabulary:
            return kind
    return kinds.UNKNOWN
