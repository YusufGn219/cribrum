"""OpenAI uyumlu `chat/completions` ucuna istemci.

Kurallar:
- İstem ve yanıt içeriği hata mesajına ve günlüğe girmez (bu istemciden kayıt verisi geçecek).
  Bu yüzden sunucunun hata gövdesi de gösterilmez: istemi aynen geri yazabilir.
- Sessiz tekrar deneme ve yedek değer yok: eksik ya da beklenmeyen her şey tipli hatadır.
- "Düşünme" metni taşıyan ya da görünür karakteri olmayan yanıt başarı sayılmaz.
- Ortamdaki vekil sunucu ayarları kullanılmaz (`trust_env=False`).
- Zaman aşımı her ağ işlemi içindir (bağlanma, yazma, okuma), isteğin toplam süresi değil.
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field

import httpx

from cribrum.config import LLMSettings

_THINK_TAGS = ("<think>", "</think>")
_THINKING_PREFIX = "Thinking Process:"


class LLMError(Exception):
    """İstemcinin bütün hatalarının tabanı."""


class LLMUnreachableError(LLMError):
    """Sunucuya bağlanılamadı."""


class LLMTimeoutError(LLMError):
    """Sunucu süresinde yanıt vermedi."""


class LLMTransportError(LLMError):
    """Bağlantı kuruldu ama istek ya da yanıt aktarılamadı."""


class LLMRequestError(LLMError):
    """Geçersiz metin ya da adres yüzünden istek kurulamadı veya yürütülemedi."""


class LLMHTTPError(LLMError):
    """Sunucu 200 dışında bir durum kodu döndürdü."""

    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class LLMInvalidResponseError(LLMError):
    """Yanıt JSON değil ya da beklenen yapıda değil."""


class LLMEmptyAnswerError(LLMError):
    """Yanıtta metin yok."""


class LLMReasoningLeakError(LLMError):
    """Yanıta modelin "düşünme" metni karışmış."""


class LLMTruncatedError(LLMError):
    """Yanıt `stop` ile bitmedi: metin yarım olabilir, kullanılmaz."""

    def __init__(self, message: str, finish_reason: str) -> None:
        super().__init__(message)
        self.finish_reason = finish_reason


@dataclass(frozen=True)
class Completion:
    # `repr(sonuç)` ile günlüğe düşmesin.
    text: str = field(repr=False)
    finish_reason: str
    prompt_tokens: int
    completion_tokens: int
    duration_seconds: float


def complete(
    settings: LLMSettings,
    prompt: str,
    *,
    max_tokens: int,
    response_format: Mapping[str, object] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> Completion:
    """Tek istemi gönderir; tam bir yanıt alınamazsa `LLMError` alt sınıfı fırlatır.

    `response_format` verilirse isteğe aynen eklenir (yapılandırılmış çıktı).
    `transport` yalnız testler içindir.
    """
    url = f"{settings.base_url}/chat/completions"
    payload = {
        "model": settings.model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0,
        # Qwen3.5 "düşünme" metni bağlamı (4096) tüketir ve yanıta karışır.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if response_format is not None:
        payload["response_format"] = dict(response_format)

    started = time.perf_counter()
    response = _post(settings, url, payload, transport)
    duration = time.perf_counter() - started

    if response.status_code != 200:
        raise LLMHTTPError(
            f"LLM server returned HTTP {response.status_code} for model {settings.model!r} "
            f"at {url} (response body not shown)",
            response.status_code,
        )
    return _parse(response, url, duration)


def _post(
    settings: LLMSettings,
    url: str,
    payload: dict,
    transport: httpx.BaseTransport | None,
) -> httpx.Response:
    # `from None`: asıl hata istek gövdesini (istemi) taşır, zincire eklenmez.
    try:
        with httpx.Client(
            timeout=settings.timeout_seconds, trust_env=False, transport=transport
        ) as client:
            return client.post(url, json=payload)
    except httpx.TimeoutException as exc:
        raise LLMTimeoutError(
            f"LLM request to {url} timed out after {settings.timeout_seconds:g}s "
            f"({type(exc).__name__})"
        ) from None
    except httpx.ConnectError as exc:
        raise LLMUnreachableError(f"LLM server is unreachable at {url}: {exc}") from None
    except httpx.RequestError as exc:
        # Hata metni sunucudan gelen baytları içerebilir: yalnız türü yazılır.
        raise LLMTransportError(f"LLM request to {url} failed ({type(exc).__name__})") from None
    except (UnicodeError, httpx.InvalidURL) as exc:
        # `RequestError` değiller: bozuk host etiketi, istemde tek surrogate, bozuk adres.
        # `UnicodeEncodeError` istemin tamamını taşır: yalnız türü yazılır.
        raise LLMRequestError(
            f"LLM request to {url} failed on invalid text or address "
            f"(host name, prompt or redirect target; {type(exc).__name__})"
        ) from None


def _parse(response: httpx.Response, url: str, duration: float) -> Completion:
    def invalid(what: str) -> LLMInvalidResponseError:
        return LLMInvalidResponseError(f"invalid response from {url}: {what}")

    try:
        body = response.json()
    except (ValueError, RecursionError):
        raise invalid("body is not valid JSON") from None

    if not isinstance(body, dict):
        raise invalid("body is not a JSON object")
    choices = body.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise invalid("'choices' is missing or empty")
    choice = choices[0]

    finish_reason = choice.get("finish_reason")
    if not isinstance(finish_reason, str):
        raise invalid("'finish_reason' is missing")
    # İçerikten önce bakılır: yarım yanıtta metin boş da olabilir, asıl neden budur.
    if finish_reason != "stop":
        # Sunucudan gelen serbest metin mesaja girmez.
        shown = finish_reason if re.fullmatch(r"[a-z_]{1,32}", finish_reason) else "unknown"
        raise LLMTruncatedError(
            f"answer is incomplete: finish_reason is {shown!r}, expected 'stop'", shown
        )

    message = choice.get("message")
    if not isinstance(message, dict):
        raise invalid("'message' is missing")
    content = message.get("content")
    if content is None:
        raise LLMEmptyAnswerError(f"response from {url} has no answer text")
    if not isinstance(content, str):
        raise invalid("'content' is not text")
    visible = _from_first_visible(content)
    if not visible:
        raise LLMEmptyAnswerError(f"response from {url} has no answer text")
    if any(tag in content for tag in _THINK_TAGS) or visible.startswith(_THINKING_PREFIX):
        raise LLMReasoningLeakError(f"answer from {url} contains reasoning text")

    usage = body.get("usage")
    counts = []
    for key in ("prompt_tokens", "completion_tokens"):
        value = usage.get(key) if isinstance(usage, dict) else None
        # `bool` de `int` sayılır; ayrıca reddedilir.
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise invalid(f"'usage.{key}' is missing or not a count")
        counts.append(value)

    return Completion(
        text=content,
        finish_reason=finish_reason,
        prompt_tokens=counts[0],
        completion_tokens=counts[1],
        duration_seconds=duration,
    )


def _from_first_visible(text: str) -> str:
    """Baştaki boşluk, denetim ve biçim karakterleri atılmış metin."""
    for index, char in enumerate(text):
        if not (char.isspace() or unicodedata.category(char) in ("Cc", "Cf")):
            return text[index:]
    return ""
