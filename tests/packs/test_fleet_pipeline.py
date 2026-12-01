"""Filo paketi: örnek sinyaller alınır, gruplanır ve triyaj edilir; model sahtedir, `core` aynıdır.

Bu koşu çekirdeğin iki bilinen sınırını da gösterir (testler bunları dondurmaz):
- Gruplama varlık ve `dedup_key` ile yapılır; `vehicle_id` ortak anahtar değildir, bu yüzden
  aynı araca ait telemetri, depo raporu ve yolcu şikâyeti çoğu zaman ayrı olay olur.
- Makine kaynağı listesi çekirdekte (`core.evidence`) sabittir ve `vehicle_telemetry`i
  içermez: telemetriden gelen acil de "doğrulanmamış" sayılıp insana yükseltilir.
"""

import json
import re
from datetime import UTC, datetime

import pytest

from cribrum.adapters import default_adapters
from cribrum.config import LLMSettings
from cribrum.core.adapter import Normalized, normalize
from cribrum.grouping import group_signals
from cribrum.llm import Completion
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.packs.fleet.samples import load_samples, raw_record
from cribrum.store import insert_raw, insert_signal, list_pending_incidents
from cribrum.triage import PackRouter, triage_incidents
from model_support import fill_urgent

LLM = LLMSettings(base_url="http://llm.test/v1", model="m/test", timeout_seconds=5)
RECEIVED = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def router() -> PackRouter:
    return PackRouter({name: load_pack(name) for name in PACK_NAMES})


def _fake_model(settings, prompt, *, max_tokens, response_format):
    """İstemdeki ilk adayı seçer; acil yargısı istenirse hepsine hayır der."""
    found = re.search(r"\[(FLT-\d\d)\]", prompt)
    # Kart bulunamayan olayda yalnız acil yargısı istenir (kart listesi yoktur).
    reply = json.dumps({"signals": ["S1"], "runbook_id": found.group(1)} if found else {})
    return Completion(fill_urgent(reply, response_format), "stop", 10, 5, 0.1)


def test_all_samples_are_ingested_grouped_and_triaged_with_the_fleet_pack(db, router):
    samples = load_samples()
    for sample in samples:
        raw = raw_record(sample, RECEIVED)
        result = normalize(raw, default_adapters())
        assert isinstance(result, Normalized), (sample.id, result)
        insert_raw(db, raw)
        insert_signal(db, result.signal)
    db.commit()
    group_signals(db)
    incidents = list_pending_incidents(db)

    outcomes = list(triage_incidents(db, incidents, router, LLM, complete_fn=_fake_model))

    assert len(outcomes) == len(incidents) >= 10
    assert sum(o.signal_count for o in outcomes) == len(samples)
    results = [o.result for o in outcomes]
    assert {r.pack for r in results} == {"fleet"}
    assert all(r.escalation_reason != "invalid_output" for r in results)
    assert {r.runbook_id for r in results if r.runbook_id} <= {
        c.id for c in load_pack("fleet").runbooks
    }
    # CRITICAL telemetri kesinti sayılır ve acil çıkar; telemetri makine kaynağı olduğundan
    # kanıt gerekmez (`machine`) ve yalnız bu yüzden insana yükseltilmez.
    urgent = [r for r in results if r.priority == "acil"]
    assert urgent
    assert "machine" in {r.urgency_evidence for r in urgent}
