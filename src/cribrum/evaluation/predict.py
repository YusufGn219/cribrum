"""Örneklemdeki her kayıt için sistemin kararı (tek kayıt = tek olay; gruplama ölçülmez).

Yerel model canlı çağrılır. Başka bir model (API'siz) için istemler dışa verilir, yanıtlar
dosyadan geri okunur; aynı yönlendirme, aynı güvenlik denetimleri ve aynı öncelik kodu işler.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from cribrum.adapters import default_adapters, urgent_note_resolver
from cribrum.config import LLMSettings
from cribrum.core.priority import PriorityRules
from cribrum.evaluation.records import EvalRecord
from cribrum.llm import Completion, LLMError
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.triage import PackRouter
from cribrum.triage.prompt import NoteFor, build_prompt, build_urgent_prompt, response_schema
from cribrum.triage.run import Complete, is_request_error, triage_signals

# Kartın saklandığı ve operatöre gösterildiği durumlar.
_CARD_SHOWN = (None, "unverified_urgent", "model_urgent")


@dataclass(frozen=True)
class Prediction:
    issue: int
    priority: str | None
    # Operatöre önerilen kart; öneri yoksa `None`.
    card: str | None
    status: str
    reason: str | None
    attempts: int
    seconds: float | None
    prompt_tokens: int | None
    # Önceliğin nereden geldiği; eski tahmin dosyalarında yoktur.
    source: str | None = None


def router() -> PackRouter:
    return PackRouter({name: load_pack(name) for name in PACK_NAMES})


def predict(
    records: Sequence[EvalRecord],
    llm: LLMSettings,
    *,
    complete_fn: Complete | None = None,
) -> list[Prediction]:
    """İsteğe özgü model hatası o kaydı `model_error` yapar; sunucu hatası koşuyu durdurur."""
    route, rules = router().route, PriorityRules.load()
    urgent_note = urgent_note_resolver(default_adapters())
    predictions = []
    for record in records:
        routing = route([record.signal])
        try:
            result = triage_signals(
                record.signal.id,
                [record.signal],
                routing,
                llm,
                rules=rules,
                complete_fn=complete_fn,
                urgent_note=urgent_note,
            )
        except LLMError as exc:
            if not is_request_error(exc):
                raise
            predictions.append(
                Prediction(record.issue, None, None, "error", "model_error", 1, None, None)
            )
            continue
        shown = result.escalation_reason in _CARD_SHOWN
        predictions.append(
            Prediction(
                issue=record.issue,
                priority=result.priority,
                card=result.runbook_id if shown else None,
                status=result.status,
                reason=result.escalation_reason,
                attempts=result.attempts,
                seconds=result.duration_seconds,
                prompt_tokens=result.prompt_tokens,
                source=result.priority_source,
            )
        )
    return predictions


def export_prompts(
    records: Sequence[EvalRecord], note_for: NoteFor | None = None
) -> list[dict[str, object]]:
    """Modelin çağrılacağı kayıtların istemi ve istenen JSON şeması.

    Kartı bulunamayan kayıtta (aday yok ya da paket belirsiz) yalnız acil yargısı istenir;
    kullanıcı yazısı değilse hiç istem yoktur. `note_for` yoksa adaptörlerin ipuçları kullanılır
    (ipucunun etkisini ölçmek için boş çözücü verilebilir)."""
    route = router().route
    note = note_for or urgent_note_resolver(default_adapters())
    out = []
    for record in records:
        routing = route([record.signal])
        if routing.method == "ambiguous" or not routing.candidates:
            prompt = build_urgent_prompt([record.signal], note)
            if prompt is None:
                continue
        else:
            cards = [match.runbook for match in routing.candidates]
            prompt = build_prompt([record.signal], cards, note)
        out.append(
            {
                "issue": record.issue,
                "prompt": prompt.text,
                "schema": response_schema(
                    prompt.kind_aliases, prompt.urgent_aliases, prompt.urgent_only
                )["json_schema"]["schema"],
            }
        )
    return out


def replay(
    records: Sequence[EvalRecord], answers: Mapping[int, str], model: str
) -> list[Prediction]:
    """Dosyadan okunan yanıtlarla tahmin. İstenen yanıt eksikse hata; süre ve belirteç yok."""
    needed = {item["issue"] for item in export_prompts(records)}
    missing = sorted(needed - answers.keys())
    if missing:
        raise ValueError(f"no answer for issue(s): {', '.join(map(str, missing))}")
    predictions = []
    for record in records:

        def answer(llm: LLMSettings, prompt: str, _issue: int = record.issue, **_: object):
            return Completion(answers[_issue], "stop", 0, 0, 0.0)

        llm = LLMSettings("http://replay.invalid", model, 1)
        (one,) = predict([record], llm, complete_fn=answer)
        predictions.append(replace(one, seconds=None, prompt_tokens=None))
    return predictions


def to_jsonl(meta: Mapping[str, object], predictions: Sequence[Prediction]) -> str:
    lines = [json.dumps({"meta": dict(meta)}, ensure_ascii=False)]
    lines += [json.dumps(p.__dict__, ensure_ascii=False) for p in predictions]
    return "\n".join(lines) + "\n"


def from_jsonl(text: str) -> tuple[dict[str, object], list[Prediction]]:
    first, *rest = [line for line in text.splitlines() if line.strip()]
    return json.loads(first)["meta"], [Prediction(**json.loads(line)) for line in rest]


def read_answers(text: str) -> dict[int, str]:
    """Her satır `{"issue": N, "answer": {...}}`; yanıt nesne ya da metin olabilir."""
    answers: dict[int, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.strip().startswith("```"):
            continue
        row = json.loads(line)
        issue, answer = row["issue"], row["answer"]
        if issue in answers:
            raise ValueError(f"two answers for issue {issue}")
        answers[issue] = answer if isinstance(answer, str) else json.dumps(answer)
    return answers
