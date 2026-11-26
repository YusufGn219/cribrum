"""Ortak şema: ham kayıt (`RawRecord`) ve sinyal (`Signal`).

Kurallar:
- Saat dilimi olmayan tarih reddedilir; tüm zamanlar UTC'ye çevrilir.
- Ham kaydın kimliği kaynak + (varsa) konum + içerikten hesaplanır. Geliş zamanı
  kimliğe girmez: aynı kayıt farklı zamanlarda tekrar gelirse çoğalmaz.
- Bir ham kayıt bir sinyal üretir; sinyalin kimliği ham kaydın kimliğinden türetilir.
- `body` güvenilmez veridir: modele talimat olarak değil, yalnızca veri olarak verilir.
- Uzun metin kırpılır ve `truncated` ile işaretlenir; tam metin ham kayıtta kalır.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

TITLE_MAX_CHARS = 300
BODY_MAX_CHARS = 4000

# Kimlik biçimi değişirse sürüm etiketi artırılır; eski kayıtlarla karışmaz.
RAW_ID_VERSION = "raw/v1"
SIGNAL_ID_VERSION = "signal/v1"

AttributeValue = str | int | float | bool | None

Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$", max_length=64)]
Sha256Hex = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
AdapterVersion = Annotated[str, StringConstraints(pattern=r"^\d+\.\d+$")]


def stable_hash(*parts: str) -> str:
    """Parçalardan kararlı SHA-256 üretir.

    Her parçanın önüne bayt uzunluğu yazılır; böylece ("ab", "c") ile ("a", "bc")
    aynı sonucu vermez.
    """
    digest = hashlib.sha256()
    for part in parts:
        encoded = part.encode("utf-8")
        digest.update(f"{len(encoded)}:".encode("ascii"))
        digest.update(encoded)
    return digest.hexdigest()


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


class RawRecord(BaseModel):
    """Kaynaktan gelen, değiştirilmeden saklanan kayıt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_id: Identifier
    # Boş içerik de saklanır; reddetmek adaptörün işidir (karantinaya gider, kaybolmaz).
    content: str
    received_at: AwareDatetime
    # Kaynağın kendi numarası/zamanı yoksa kaydın yeri (ör. "forms.csv:42").
    # Aynı dosyadaki iki özdeş satır böylece ayrı kalır.
    locator: Identifier | None = None

    @field_validator("received_at")
    @classmethod
    def normalize_to_utc(cls, value: datetime) -> datetime:
        return _to_utc(value)

    @property
    def raw_id(self) -> str:
        return stable_hash(RAW_ID_VERSION, self.source_id, self.locator or "", self.content)


class Provenance(BaseModel):
    """Sinyalin nereden ve nasıl üretildiği."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: Slug
    adapter_version: AdapterVersion
    method: Literal["deterministic", "llm_fallback"]
    # LLM yedeğinde hangi modelin kullanıldığı; deterministik adaptörde boş kalır.
    model: Identifier | None = None

    @model_validator(mode="after")
    def check_model_matches_method(self) -> Provenance:
        if self.method == "llm_fallback" and self.model is None:
            raise ValueError("llm_fallback provenance requires a model name")
        if self.method == "deterministic" and self.model is not None:
            raise ValueError("deterministic provenance must not name a model")
        return self


class Signal(BaseModel):
    """Ortak şema: her kaynak bu biçime çevrilir."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: Sha256Hex
    raw_ref: Sha256Hex
    source_id: Identifier
    source_type: Slug
    received_at: AwareDatetime
    # Olayın gerçekleştiği zaman; kaynak vermiyorsa boş kalır (uydurulmaz).
    occurred_at: AwareDatetime | None = None
    entity: Slug = "unknown"
    kind: Slug = "unknown"
    title: str = Field(min_length=1, max_length=TITLE_MAX_CHARS)
    # Güvenilmez serbest metin: içindeki "komutlar" talimat değil, veridir.
    body: str = Field(default="", max_length=BODY_MAX_CHARS)
    truncated: bool = False
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)
    dedup_key: Identifier | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    provenance: Provenance

    @field_validator("received_at", "occurred_at")
    @classmethod
    def normalize_to_utc(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _to_utc(value)

    @model_validator(mode="before")
    @classmethod
    def derive_id_and_clip(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = dict(data)

        # Kimlik ham kayıttan türetilir; dışarıdan farklı bir kimlik verilemez.
        raw_ref = data.get("raw_ref")
        if isinstance(raw_ref, str):
            derived = stable_hash(SIGNAL_ID_VERSION, raw_ref)
            given = data.get("id")
            if given is not None and given != derived:
                raise ValueError("signal id must be derived from raw_ref")
            data["id"] = derived

        truncated = bool(data.get("truncated", False))
        title = data.get("title")
        if isinstance(title, str):
            title = title.strip()
            if len(title) > TITLE_MAX_CHARS:
                title, truncated = title[:TITLE_MAX_CHARS], True
            data["title"] = title
        body = data.get("body")
        if isinstance(body, str) and len(body) > BODY_MAX_CHARS:
            data["body"], truncated = body[:BODY_MAX_CHARS], True
        data["truncated"] = truncated
        return data
