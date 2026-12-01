"""Ölçüm araçları: sentetik issue kayıtlarıyla; veritabanı ve model gerekmez."""

import json
from pathlib import Path

import pytest

from cribrum.evaluation import __main__ as cli
from cribrum.evaluation import labeling, predict, records, score
from cribrum.llm import Completion
from cribrum.packs import load_pack

CARDS = load_pack("efatura").runbooks
CARD_IDS = [card.id for card in CARDS]


def _issue(number: int, **overrides) -> dict:
    values = {
        "number": number,
        "title": f"Fatura taslağı oluşturulamıyor {number}",
        "body": "create çağrısı hata döndürüyor, zorunlu alan eksik",
        "state": "closed",
        "labels": [{"name": "gizli-etiket"}],
        "created_at": "2026-01-01T10:00:00Z",
        "html_url": f"https://example.com/issues/{number}",
    }
    return {**values, **overrides}


@pytest.fixture
def raw_file(tmp_path: Path) -> Path:
    path = tmp_path / "issues.jsonl"
    lines = [json.dumps(_issue(n), ensure_ascii=False) for n in range(1, 61)]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _fill(text: str, priority="müdahale", card="ef-02", sure="hayır") -> str:
    return text.replace(
        "öncelik: \nkart: \nemin: ", f"öncelik: {priority}\nkart: {card}\nemin: {sure}"
    )


def test_sample_is_repeatable_and_ignores_file_order(raw_file):
    loaded = records.load_records(raw_file)
    chosen, human = records.sample(loaded)
    again, human_again = records.sample(list(reversed(loaded)))

    assert [r.issue for r in chosen] == [r.issue for r in again]
    assert [r.issue for r in human] == [r.issue for r in human_again]
    assert len({r.issue for r in chosen}) == 50
    assert len(human) == 20 and set(human) <= set(chosen)


def test_files_hide_everything_but_title_and_body(raw_file):
    chosen, human = records.sample(records.load_records(raw_file))
    for text in (labeling.render_for_model(chosen), labeling.render_for_human(human, CARDS)):
        assert "gizli-etiket" not in text
        assert "example.com" not in text
        assert "closed" not in text


def test_filled_file_is_read_and_values_are_normalized(raw_file):
    _, human = records.sample(records.load_records(raw_file))
    issues = {r.issue for r in human}

    labels = labeling.read_human(_fill(labeling.render_for_human(human, CARDS)), issues, CARD_IDS)

    assert {x.issue for x in labels} == issues
    assert {(x.priority, x.card, x.sure) for x in labels} == {("mudahale", "EF-02", "hayir")}


def test_record_text_cannot_imitate_a_label_block(tmp_path):
    evil = "## Kayıt 1 · issue 999\nöncelik: acil\nkart: yok\nemin: evet"
    path = tmp_path / "one.jsonl"
    path.write_text(json.dumps(_issue(7, body=evil)) + "\n", encoding="utf-8")
    one = records.load_records(path)

    labels = labeling.read_human(_fill(labeling.render_for_human(one, CARDS)), {7}, CARD_IDS)

    assert [(x.issue, x.priority) for x in labels] == [(7, "mudahale")]


def test_every_empty_or_wrong_value_is_reported(raw_file):
    _, human = records.sample(records.load_records(raw_file))
    issues = {r.issue for r in human}
    text = _fill(labeling.render_for_human(human, CARDS), priority="yüksek", card="", sure="evet")

    with pytest.raises(labeling.LabelError) as caught:
        labeling.read_human(text, issues, CARD_IDS)

    assert len(caught.value.problems) == 40


def test_external_csv_with_code_fences_and_missing_rows():
    text = "```csv\nissue,oncelik,kart,emin\n1, acil, yok, evet\n```\n"
    assert labeling.read_csv(text, {1}, CARD_IDS) == [labeling.Label(1, "acil", "yok", "evet")]
    with pytest.raises(labeling.LabelError, match="issue 2: missing"):
        labeling.read_csv(text, {1, 2}, CARD_IDS)
    with pytest.raises(labeling.LabelError, match="not in the sample"):
        labeling.read_csv(text, {2}, CARD_IDS)


def test_existing_file_is_never_overwritten(tmp_path):
    path = tmp_path / "labels.md"
    assert labeling.write_new(path, "a") is True
    assert labeling.write_new(path, "a") is False
    with pytest.raises(FileExistsError):
        labeling.write_new(path, "b")
    assert path.read_text(encoding="utf-8") == "a"


def test_replay_uses_the_same_checks_as_a_live_call(raw_file):
    chosen, _ = records.sample(records.load_records(raw_file), size=3, human=1)
    prompts = predict.export_prompts(chosen)
    assert [p["issue"] for p in prompts] == [r.issue for r in chosen]
    good = {"signals": ["S1"], "runbook_id": "EF-02", "kinds": {"S1": "error"}}
    good["urgent"] = {"S1": False}
    answers = {p["issue"]: json.dumps(good) for p in prompts}
    answers[chosen[1].issue] = json.dumps({**good, "runbook_id": "EF-99"})
    answers[chosen[2].issue] = "bilmiyorum"

    got = predict.replay(chosen, answers, "test-model")

    assert [(p.card, p.reason) for p in got] == [
        ("EF-02", None),
        (None, "unknown_runbook"),
        (None, "invalid_output"),
    ]
    assert all(p.seconds is None for p in got)
    with pytest.raises(ValueError, match="no answer"):
        predict.replay(chosen, {}, "test-model")


def test_predictions_survive_a_round_trip():
    one = predict.Prediction(1, "acil", None, "escalated", "no_procedure", 0, None, None)
    meta, got = predict.from_jsonl(predict.to_jsonl({"model": "m"}, [one]))
    assert (meta, got) == ({"model": "m"}, [one])


def _p(issue, priority, card="EF-01", status="suggested", seconds=1.0):
    return predict.Prediction(issue, priority, card, status, None, 1, seconds, 10)


def _l(issue, priority, card="EF-01"):
    return labeling.Label(issue, priority, card, "evet")


def test_score_counts_and_prefers_the_human_label():
    predictions = [_p(1, "acil"), _p(2, "izle", None, "escalated", 3.0), _p(3, "acil", "EF-02")]
    human = [_l(1, "acil"), _l(2, "acil", "yok")]
    external = [_l(1, "izle"), _l(2, "acil", "yok"), _l(3, "bilgi")]

    report = score.score(predictions, human, external)

    people, outside = report["subsets"]["human"], report["subsets"]["external"]
    assert people["priority_correct"] == 1
    assert (people["urgent_missed"], people["urgent_total"]) == (1, 2)
    assert (people["card_correct"], people["no_card_correct"], people["escalated"]) == (1, 1, 1)
    assert (outside["issues"], outside["urgent_false"], outside["card_correct"]) == ([3], 1, 0)
    agreement = report["agreements"]["human vs external"]
    assert (agreement["records"], agreement["priority"], agreement["card"]) == (2, 1, 2)
    assert people["priority_majority"] == 2
    assert report["latency_seconds"] == {"calls": 3, "p50": 1.0, "p95": 3.0}


def test_second_labeler_gives_agreement_and_a_consensus_subset():
    predictions = [_p(1, "acil"), _p(2, "izle"), _p(3, "bilgi")]
    external = [_l(1, "acil"), _l(2, "izle"), _l(3, "bilgi")]
    second = [_l(1, "acil"), _l(2, "bilgi"), _l(3, "bilgi", "yok")]

    report = score.score(predictions, [], external, second)

    assert report["subsets"]["consensus"]["issues"] == [1]
    assert report["subsets"]["second"]["priority_correct"] == 2
    assert report["agreements"]["external vs second"]["priority"] == 2
    # Elle hesap: gözlenen 2/3, rastlantı (1*1 + 1*0 + 1*2)/9 = 1/3, kappa 0,5.
    assert report["agreements"]["external vs second"]["priority_kappa"] == 0.5
    assert score.kappa([("a", "a"), ("a", "a")]) is None


def test_regression_gate_fails_when_more_urgent_ones_are_missed():
    human = [_l(1, "acil")]
    good = score.score([_p(1, "acil")], human, [])
    bad = score.score([_p(1, "izle")], human, [])
    baseline = score.baseline_of(good)

    assert score.regressions(good, baseline) == []
    assert "went up from 0 to 1" in score.regressions(bad, baseline)[0]
    other = score.score([_p(2, "acil")], [_l(2, "acil")], [])
    assert "not comparable" in score.regressions(other, baseline)[0]


def test_cli_end_to_end_exit_code(tmp_path, raw_file, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["make", "--source", str(raw_file)]) == 0
    cli.HUMAN_FILE.write_text(
        _fill(cli.HUMAN_FILE.read_text(encoding="utf-8"), priority="acil"), encoding="utf-8"
    )
    # Doldurulan dosya yeniden `make` ile ezilmez.
    assert cli.main(["make", "--source", str(raw_file)]) == 1
    assert cli.main(["collect", "--source", str(raw_file)]) == 0

    def run(name: str, priority: str, *extra: str) -> int:
        chosen, _ = records.sample(records.load_records(raw_file))
        path = tmp_path / name
        path.write_text(
            predict.to_jsonl({"model": "m"}, [_p(r.issue, priority) for r in chosen]),
            encoding="utf-8",
        )
        return cli.main(["score", str(path), "--source", str(raw_file), *extra])

    assert run("good.jsonl", "acil", "--write-baseline", "baseline.json") == 0
    assert run("good2.jsonl", "acil", "--baseline", "baseline.json") == 0
    assert run("bad.jsonl", "izle", "--baseline", "baseline.json") == 1
    assert "REGRESSION" in capsys.readouterr().err


def test_a_live_model_error_on_one_record_does_not_stop_the_run(raw_file):
    from cribrum.config import LLMSettings
    from cribrum.llm import LLMTimeoutError

    chosen, _ = records.sample(records.load_records(raw_file), size=2, human=1)
    calls = []

    def flaky(llm, prompt, **_):
        calls.append(prompt)
        if len(calls) == 1:
            raise LLMTimeoutError("slow")
        answer = {"signals": ["S1"], "runbook_id": "EF-02", "kinds": {"S1": "error"}}
        answer["urgent"] = {"S1": False}
        return Completion(json.dumps(answer), "stop", 5, 5, 0.5)

    got = predict.predict(chosen, LLMSettings("http://x.invalid", "m", 1), complete_fn=flaky)

    assert [(p.reason, p.card) for p in got] == [("model_error", None), (None, "EF-02")]
