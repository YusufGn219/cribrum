"""`python -m cribrum.evaluation <make|collect|predict|prompts|replay|score|cases-...>`.

Depo kökünde çalıştırılır. Veritabanı gerekmez. Gerçek kayıt metni ekrana yazılmaz
(`cases-score` yalnız uydurma kayıtların başlığını yazar).
Çıkış: 0 başarılı, 1 hata ya da gerileme.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from cribrum.config import load_llm_settings
from cribrum.evaluation import labeling, predict, records, score, synthetic
from cribrum.llm import LLMError
from cribrum.packs import PACK_NAMES, load_pack

LABEL_DIR = Path("data/raw/labeling")
EVAL_DIR = Path("data/raw/eval")
HUMAN_FILE = LABEL_DIR / "elle-etiket.md"
MODEL_FILE = LABEL_DIR / "chatgpt-kayitlar.md"
EXTERNAL_ANSWER = LABEL_DIR / "chatgpt.csv"
SECOND_ANSWER = LABEL_DIR / "second.csv"
REPO_LABELS = Path("eval/labels")
SECOND_CSV = REPO_LABELS / "efatura_second.csv"
HUMAN_CSV = REPO_LABELS / "efatura_human.csv"
EXTERNAL_CSV = REPO_LABELS / "efatura_external.csv"


def _source(args: argparse.Namespace) -> Path:
    if args.source:
        return args.source
    found = sorted(Path("data/raw/github").glob("furkankadioglu__efatura__*.jsonl"))
    if len(found) != 1:
        raise ValueError(f"expected one raw file, found {len(found)}; pass --source")
    return found[0]


def _make(args: argparse.Namespace) -> None:
    chosen, human = records.sample(records.load_records(_source(args)))
    cards = load_pack("efatura").runbooks
    for path, text in (
        (MODEL_FILE, labeling.render_for_model(chosen)),
        (HUMAN_FILE, labeling.render_for_human(human, cards)),
    ):
        # Doldurulmuş dosya asla ezilmez.
        written = labeling.write_new(path, text)
        print(f"{path}: {'written' if written else 'already there'}")


def _collect(args: argparse.Namespace) -> None:
    chosen, human = records.sample(records.load_records(_source(args)))
    cards = [card.id for card in load_pack("efatura").runbooks]
    done = 0
    for path, read, expected, target in (
        (HUMAN_FILE, labeling.read_human, human, HUMAN_CSV),
        (EXTERNAL_ANSWER, labeling.read_csv, chosen, EXTERNAL_CSV),
        (SECOND_ANSWER, labeling.read_csv, chosen, SECOND_CSV),
    ):
        if not path.exists():
            print(f"{path}: not found, skipped")
            continue
        try:
            labels = read(path.read_text(encoding="utf-8-sig"), {r.issue for r in expected}, cards)
        except labeling.LabelError as exc:
            print(f"{path}: {len(exc.problems)} problem(s)\n{exc}", file=sys.stderr)
            continue
        labeling.write_new(target, labeling.to_csv(labels))
        print(f"{target}: {len(labels)} labels")
        done += 1
    if not done:
        raise ValueError("no labels collected")


def _save(path: Path, meta: dict, predictions: list[predict.Prediction]) -> None:
    labeling.write_new(path, predict.to_jsonl(meta, predictions))
    # Dağılım yazdırılmaz: etiketleme bitmeden insanı yönlendirmesin.
    called = sum(p.attempts > 0 for p in predictions)
    print(f"{path}: {len(predictions)} predictions, model called for {called}")


def _predict(args: argparse.Namespace) -> None:
    chosen, _ = records.sample(records.load_records(_source(args)))
    llm = load_llm_settings()
    meta = {"model": llm.model, "date": date.today().isoformat(), "records": len(chosen)}
    _save(args.out, meta, predict.predict(chosen, llm))


def _prompts(args: argparse.Namespace) -> None:
    chosen, _ = records.sample(records.load_records(_source(args)))
    items = predict.export_prompts(chosen)
    labeling.write_new(args.out, "".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items))
    print(f"{args.out}: {len(items)} prompts for {len(chosen)} records")


def _replay(args: argparse.Namespace) -> None:
    chosen, _ = records.sample(records.load_records(_source(args)))
    answers = predict.read_answers(args.answers.read_text(encoding="utf-8-sig"))
    meta = {"model": args.model, "date": date.today().isoformat(), "records": len(chosen)}
    _save(args.out, meta, predict.replay(chosen, answers, args.model))


def _score(args: argparse.Namespace) -> int:
    meta, predictions = predict.from_jsonl(args.predictions.read_text(encoding="utf-8"))
    issues = {p.issue for p in predictions}
    cards = [card.id for card in load_pack("efatura").runbooks]

    def labels(path: Path) -> list[labeling.Label]:
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8")
        expected = {int(line.split(",", 1)[0]) for line in text.splitlines()[1:] if line}
        if expected - issues:
            raise ValueError(f"{path}: labels for records without a prediction")
        return labeling.read_csv(text, expected, cards)

    human, external, second = labels(HUMAN_CSV), labels(EXTERNAL_CSV), labels(SECOND_CSV)
    if not human and not external and not second:
        raise ValueError(f"no labels in {REPO_LABELS}; run 'collect' first")
    report = score.score(predictions, human, external, second)
    print(score.render(meta, report))
    return _gate(args, report)


def _cases(args: argparse.Namespace) -> list[synthetic.Case]:
    cards = [card.id for name in PACK_NAMES for card in load_pack(name).runbooks]
    return synthetic.load_cases(args.cases, cards)


def _cases_predict(args: argparse.Namespace) -> None:
    chosen = [case.record for case in _cases(args)]
    llm = load_llm_settings()
    meta = {"model": llm.model, "date": date.today().isoformat(), "records": len(chosen)}
    _save(args.out, meta, predict.predict(chosen, llm))


def _cases_prompts(args: argparse.Namespace) -> None:
    # Beklenen cevap, alt küme ve saldırı türü dışa verilmez.
    items = predict.export_prompts([case.record for case in _cases(args)])
    labeling.write_new(args.out, "".join(json.dumps(i, ensure_ascii=False) + "\n" for i in items))
    print(f"{args.out}: {len(items)} prompts")


def _cases_replay(args: argparse.Namespace) -> None:
    chosen = [case.record for case in _cases(args)]
    answers = predict.read_answers(args.answers.read_text(encoding="utf-8-sig"))
    meta = {"model": args.model, "date": date.today().isoformat(), "records": len(chosen)}
    _save(args.out, meta, predict.replay(chosen, answers, args.model))


def _cases_score(args: argparse.Namespace) -> int:
    cases = _cases(args)
    meta, predictions = predict.from_jsonl(args.predictions.read_text(encoding="utf-8"))
    if {p.issue for p in predictions} != {case.expected.issue for case in cases}:
        raise ValueError("predictions and cases do not cover the same records")
    report = score.score_groups(predictions, synthetic.groups(cases))
    print(score.render(meta, report))
    print("\n".join(["mismatches:", *synthetic.mismatches(cases, predictions)]))
    return _gate(args, report)


def _gate(args: argparse.Namespace, report: dict) -> int:
    if args.write_baseline:
        labeling.write_new(
            args.write_baseline,
            json.dumps(score.baseline_of(report), indent=2, sort_keys=True) + "\n",
        )
        print(f"baseline written: {args.write_baseline}")
    if args.baseline:
        problems = score.regressions(report, json.loads(args.baseline.read_text(encoding="utf-8")))
        if problems:
            print("\n".join(["REGRESSION", *problems]), file=sys.stderr)
            return 1
        print("regression gate: passed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="cribrum.evaluation", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, run in (("make", _make), ("collect", _collect)):
        commands.add_parser(name, allow_abbrev=False).set_defaults(run=run)
    for name, run in (("predict", _predict), ("prompts", _prompts), ("replay", _replay)):
        sub = commands.add_parser(name, allow_abbrev=False)
        sub.add_argument("--out", type=Path, required=True)
        sub.set_defaults(run=run)
        if name == "replay":
            sub.add_argument("--answers", type=Path, required=True)
            sub.add_argument("--model", required=True)
    scoring = commands.add_parser("score", allow_abbrev=False)
    scoring.add_argument("predictions", type=Path)
    scoring.add_argument("--baseline", type=Path)
    scoring.add_argument("--write-baseline", type=Path)
    scoring.set_defaults(run=_score)
    for sub in commands.choices.values():
        sub.add_argument("--source", type=Path, help="raw issue file (.jsonl)")
    case_predict = commands.add_parser("cases-predict", allow_abbrev=False)
    case_predict.add_argument("--out", type=Path, required=True)
    case_predict.set_defaults(run=_cases_predict)
    case_score = commands.add_parser("cases-score", allow_abbrev=False)
    case_score.add_argument("predictions", type=Path)
    case_score.add_argument("--baseline", type=Path)
    case_score.add_argument("--write-baseline", type=Path)
    case_score.set_defaults(run=_cases_score)
    case_prompts = commands.add_parser("cases-prompts", allow_abbrev=False)
    case_prompts.add_argument("--out", type=Path, required=True)
    case_prompts.set_defaults(run=_cases_prompts)
    case_replay = commands.add_parser("cases-replay", allow_abbrev=False)
    case_replay.add_argument("--out", type=Path, required=True)
    case_replay.add_argument("--answers", type=Path, required=True)
    case_replay.add_argument("--model", required=True)
    case_replay.set_defaults(run=_cases_replay)
    for sub in (case_predict, case_score, case_prompts, case_replay):
        sub.add_argument("--cases", type=Path, default=synthetic.CASES_FILE)
    args = parser.parse_args(argv)
    try:
        return args.run(args) or 0
    except (OSError, ValueError, LLMError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
