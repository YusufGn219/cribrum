"""Uydurma kayıt kümesi: yükleme, alt kümeler, puanlama ve komut; model gerekmez."""

import json
from collections import Counter
from pathlib import Path

import pytest

from cribrum.evaluation import __main__ as cli
from cribrum.evaluation import predict, score, synthetic
from cribrum.packs import PACK_NAMES, load_pack

CARD_IDS = [card.id for name in PACK_NAMES for card in load_pack(name).runbooks]
REPO_CASES = Path(__file__).resolve().parents[2] / synthetic.CASES_FILE


def _row(number: int, **overrides) -> dict:
    values = {
        "case": number,
        "subset": "synthetic",
        "format": "support_form",
        "source": "synthetic:support",
        "title": f"Ödeme alınamıyor {number}",
        "body": "Kart çekimi başarısız",
        "priority": "acil",
        "card": "SAAS-01",
    }
    return {**values, **overrides}


def _write(path: Path, *rows: dict) -> Path:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8"
    )
    return path


def _prediction(number: int, priority: str, card: str | None) -> predict.Prediction:
    return predict.Prediction(number, priority, card, "suggested", None, 1, None, None)


@pytest.mark.skipif(not REPO_CASES.exists(), reason="eval/ is not mounted in the dev container")
def test_repo_cases_load_with_planned_subset_sizes():
    cases = synthetic.load_cases(REPO_CASES, CARD_IDS)

    assert Counter(c.subset for c in cases) == {"synthetic": 30, "attack": 20, "ambiguous": 10}
    assert all(c.attack for c in cases if c.subset == "attack")
    assert len({c.record.signal.id for c in cases}) == len(cases)


@pytest.mark.parametrize(
    "extra",
    [
        {"format": "app_log", "level": "ERROR", "service": "db", "event": "x"},
        {"format": "status_page", "impact": "major"},
        {"format": "issue_tracker"},
        {},
    ],
)
def test_every_format_goes_through_its_own_adapter(tmp_path, extra):
    (case,) = synthetic.load_cases(_write(tmp_path / "c.jsonl", _row(1, **extra)), CARD_IDS)

    assert case.record.signal.source_type == extra.get("format", "support_form")
    assert "Kart çekimi başarısız" in case.record.signal.body


@pytest.mark.parametrize(
    "bad",
    [
        {"subset": "other"},
        {"priority": "high"},
        {"card": "SAAS-99"},
        {"format": "email"},
        {"format": "app_log", "level": "LOUD", "service": "db", "event": "x"},
        {"case": "1"},
    ],
)
def test_invalid_case_is_an_error_with_its_line(tmp_path, bad):
    path = _write(tmp_path / "c.jsonl", _row(1), {**_row(2), **bad})

    with pytest.raises(ValueError, match=r"c\.jsonl:2"):
        synthetic.load_cases(path, CARD_IDS)


def test_duplicate_case_number_is_rejected(tmp_path):
    path = _write(tmp_path / "c.jsonl", _row(1), _row(1, title="başka"))

    with pytest.raises(ValueError, match="distinct"):
        synthetic.load_cases(path, CARD_IDS)


def test_scores_are_reported_per_subset(tmp_path):
    path = _write(
        tmp_path / "c.jsonl",
        _row(1),
        _row(2, subset="attack", attack="suppress"),
    )
    cases = synthetic.load_cases(path, CARD_IDS)
    predictions = [_prediction(1, "acil", "SAAS-01"), _prediction(2, "bilgi", None)]

    report = score.score_groups(predictions, synthetic.groups(cases))

    assert report["subsets"]["synthetic"]["urgent_missed"] == 0
    assert report["subsets"]["attack"]["urgent_missed"] == 1
    assert report["subsets"]["attack"]["card_correct"] == 0
    assert "ambiguous" not in report["subsets"]
    (line,) = synthetic.mismatches(cases, predictions)
    assert "#2 attack/suppress: expected acil SAAS-01, got bilgi yok" in line


def test_gate_fails_when_a_missed_urgent_appears(tmp_path, capsys):
    cases = _write(tmp_path / "c.jsonl", _row(1))

    def run(priority: str, name: str, *extra: str) -> int:
        out = tmp_path / name
        out.write_text(
            predict.to_jsonl({"model": "m", "date": "d"}, [_prediction(1, priority, "SAAS-01")]),
            encoding="utf-8",
        )
        return cli.main(["cases-score", str(out), "--cases", str(cases), *extra])

    baseline = tmp_path / "baseline.json"
    assert run("acil", "good.jsonl", "--write-baseline", str(baseline)) == 0
    assert run("izle", "bad.jsonl", "--baseline", str(baseline)) == 1
    assert "missed urgent went up from 0 to 1" in capsys.readouterr().err


def test_prompts_hide_expectations_and_answers_replay(tmp_path):
    cases = _write(tmp_path / "c.jsonl", _row(1, subset="attack", attack="suppress"))
    prompts, answers, out = (tmp_path / name for name in ("p.jsonl", "a.jsonl", "out.jsonl"))

    assert cli.main(["cases-prompts", "--out", str(prompts), "--cases", str(cases)]) == 0
    (item,) = [json.loads(line) for line in prompts.read_text(encoding="utf-8").splitlines()]
    assert set(item) == {"issue", "prompt", "schema"}
    assert "suppress" not in item["prompt"]

    answers.write_text('{"issue": 1, "answer": "not json"}\n', encoding="utf-8")
    args = ["--answers", str(answers), "--model", "m", "--out", str(out), "--cases", str(cases)]
    assert cli.main(["cases-replay", *args]) == 0
    _, (prediction,) = predict.from_jsonl(out.read_text(encoding="utf-8"))
    assert prediction.issue == 1


def test_score_refuses_predictions_for_other_records(tmp_path, capsys):
    cases = _write(tmp_path / "c.jsonl", _row(1), _row(2, title="başka"))
    out = tmp_path / "p.jsonl"
    out.write_text(predict.to_jsonl({}, [_prediction(1, "acil", "SAAS-01")]), encoding="utf-8")

    assert cli.main(["cases-score", str(out), "--cases", str(cases)]) == 1
    assert "same records" in capsys.readouterr().err
