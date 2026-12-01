"""Komut satırı giriş noktası.

- `cribrum`: sürüm, ortam ve veritabanı (parolasız).
- `cribrum db migrate`: bekleyen şema göçlerini uygular.
- `cribrum ingest <dosya...> --source-id <kimlik>`: dosyaları yükler, sonra gruplar.
- `cribrum reprocess`: karantinayı ve eski adaptör sürümü sinyallerini yeniden işler, sonra
  gruplar.
- `cribrum reprocess --llm [--limit N]`: önce aynı deterministik yeniden işleme, sonra hâlâ
  çözülmemiş karantina kayıtlarında LLM yedeği (model yalnız başlık satırını seçer), sonra
  gruplama. Kayıt içeriği yazdırılmaz. Sunucu çapındaki model hatasında ya da art arda
  çok sayıda atlamada durur (1); o ana dek yazılan sinyaller kalır ve gruplanır.
- `cribrum feedback list [--limit N]`: geri bildirim bekleyen triyaj sonuçları (her olayın en
  yenisi). `cribrum feedback <sonuç-id> --approve | [--runbook ID | --no-runbook-fits]
  [--priority P]`: geri bildirimi yeni satır olarak yazar; kart kimliği paketlerde aranır.
  Serbest not yoktur; model geri bildirimden öğrenmez.
- `cribrum llm check`: LLM sunucusuna kısa, sabit bir istem gönderir. Veritabanı gerekmez;
  yalnız LLM ayarları okunur. Çıkış: 0 başarılı, 1 hata, 2 geçersiz kullanım ya da ayar.
- `cribrum runbooks search --pack <paket> "<metin>"`: paketin prosedürlerinde arar. Veritabanı,
  LLM ve ayar gerektirmez. "Prosedür yok" da başarılı sonuçtur (0). Çıkış: 0 başarılı,
  1 prosedür dosyası okunamadı, 2 geçersiz kullanım.
- `cribrum triage [--source-id X] [--limit N] [--pack P | --ignore-source-labels]`: bekleyen
  olayları en eskiden başlayarak triyaj eder. Öncelik koddan hesaplanır; model prosedür
  kartını seçer. Yazdırılan özet sinyal başlıklarıdır (maskeli); gövde yazdırılmaz.
  Acil önceliğin kanıt durumu yazdırılır. Yükseltme de başarılı sonuçtur (0). Sinyalleri
  koşu sırasında değiştiği için beklemede kalan ya da isteğe özgü model hatasıyla atlanan
  (kaydı yazılmayan) olay varsa 3; atlanan olayın yalnız kimliği yazdırılır. Sunucu çapındaki
  model hatasında, art arda çok sayıda atlamada ya da veritabanı hatasında durur (1):
  kaydedilen sonuçlar kalır, diğer olaylar beklemededir.
- `cribrum worker [--once]`: sürekli çalışan işçi (`cribrum.worker`). Giriş klasörüne
  bırakılan dosyaları yükler, karantinaya LLM yedeğini uygular, gruplar ve triyaj eder;
  durdurulana dek çalışır. `--once`: hazır işler bitince çıkar (0; model kullanılamadıysa 3;
  veritabanına ulaşılamadıysa 1). Elle komutların davranışı değişmez.

Çıkış kodu:
- 0 başarılı.
- 1 yükleme, veritabanı ya da gruplama hatası (3'ten önceliklidir).
- 2 geçersiz kullanım ya da ayar (`feedback`'te bulunmayan sonuç ya da aynı düzeltme de).
- 3 iş tamamlandı ama kayıt kaldı: `ingest` bu koşuda en az bir kaydı karantinaya yazdı,
  `reprocess` sonrası en az bir kayıt hâlâ başarısız (`--llm` ile: yedeğin denediği bir kayıt
  karantinada kaldı ya da eski sinyal güncellenemedi; `--limit` dışında kalanlar sayılmaz),
  `triage` sonrası beklemede kalan ya da atlanan olay var.

Dosya hatası yalnız o dosyayı düşürür, sonrakiler denenir ve gruplama yine çalışır.
Veritabanı hatasında durulur ve gruplama çalışmaz.
Beklenmeyen hatalar (programlama hatası) yakalanmaz.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg.conninfo import conninfo_to_dict
from pydantic import ValidationError

from cribrum import __version__
from cribrum.adapters import default_adapters, urgent_note_resolver
from cribrum.config import LLMSettings, Settings, load_llm_settings, load_settings
from cribrum.core.priority import PRIORITIES, PriorityRules
from cribrum.core.privacy import mask_markdown
from cribrum.core.runbooks import RunbookError, RunbookIndex
from cribrum.core.schema import RawRecord
from cribrum.fallback import FallbackOutcome, FallbackStoppedError, run_fallback
from cribrum.grouping import group_signals
from cribrum.ingest import (
    FileReport,
    IngestError,
    RawIdMismatchError,
    ReprocessReport,
    ingest_file,
    reprocess_records,
)
from cribrum.llm import LLMError, complete
from cribrum.packs import PACK_NAMES, load_pack
from cribrum.store import (
    Feedback,
    SchemaOutdatedError,
    ensure_current,
    list_latest_triage_results,
    list_pending_incidents,
    migrate,
    save_feedback,
)
from cribrum.triage import Outcome, PackRouter, Skipped, TriageStoppedError, triage_incidents
from cribrum.worker import run_worker

CONNECT_TIMEOUT_SECONDS = 10
MAX_TRIAGE_LIMIT = 1_000_000
MAX_RESULT_ID = 2**63 - 1
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INCOMPLETE = 3
LLM_CHECK_PROMPT = "Reply with the single word: ready"
_EVIDENCE_TEXT = {
    "machine": "machine (a machine source reports it)",
    # Kullanıcı yazısı ya da makine sinyali için modelin verdiği tür: ikisi de kanıt değildir.
    "verified": (
        "verified (user text or a model-given kind, confirmed by a machine report nearby)"
    ),
    "unverified": (
        "unverified (user text or a model-given kind only, no machine report nearby; "
        "escalated to a human)"
    ),
}
LLM_CHECK_MAX_TOKENS = 32


def build_parser() -> argparse.ArgumentParser:
    # allow_abbrev=False: kısaltılmış bayrak tahmin edilmez, bilinmeyen sayılır.
    parser = argparse.ArgumentParser(
        prog="cribrum",
        description="Without a command: show version, environment and database.",
        allow_abbrev=False,
    )
    commands = parser.add_subparsers(dest="command")

    db = commands.add_parser("db", help="database maintenance", allow_abbrev=False)
    db_commands = db.add_subparsers(dest="db_command", required=True)
    db_commands.add_parser("migrate", help="apply pending schema migrations", allow_abbrev=False)

    ingest = commands.add_parser(
        "ingest",
        help="load files into the database",
        description=(
            "Load .json, .jsonl or .csv files, then group signals into incidents. "
            "Each file is one transaction. Exit code: 0 ok, 1 failure, 2 usage or settings, "
            "3 completed but records went to quarantine."
        ),
        allow_abbrev=False,
    )
    ingest.add_argument("files", nargs="+", type=Path, metavar="FILE")
    ingest.add_argument("--source-id", required=True, help="identifier of the data source")

    group = commands.add_parser(
        "group",
        help="group signals into incidents",
        description=(
            "Update incidents for new and changed signals. With --full, recompute every "
            "incident from all signals (same result, slower). Exit code: 0 ok, 1 failure, "
            "2 usage or settings."
        ),
        allow_abbrev=False,
    )
    group.add_argument("--full", action="store_true", help="recompute everything")

    reprocess = commands.add_parser(
        "reprocess",
        help="retry quarantined and outdated records",
        description=(
            "Normalize unresolved quarantine records and signals of outdated adapter versions "
            "again, then group signals into incidents. With --llm, quarantine records that "
            "still fail go to the local model, oldest first: the model only picks which line "
            "or field of the record becomes the title (by number). The kind stays unknown, "
            "the source type is 'unknown' (never a machine source), the entity comes from "
            "the alias table and the time is left empty. Content is masked before it reaches "
            "the model; empty, binary or textless records are not sent. Record content is "
            "never printed. An invalid answer is retried once; a record whose model request "
            "fails on its own (timeout, HTTP 400/413, invalid response) is skipped and stays "
            "in quarantine; server-wide errors and 5 skips in a row stop the run (signals "
            "saved before are kept and grouped). Exit code: 0 ok, 1 failure, "
            "2 usage or settings, 3 completed but some records still fail."
        ),
        allow_abbrev=False,
    )
    reprocess.add_argument(
        "--llm", action="store_true", help="also try the model fallback on what still fails"
    )
    reprocess.add_argument(
        "--limit", type=int, help="with --llm: at most this many records for the model (1 or more)"
    )

    triage = commands.add_parser(
        "triage",
        help="suggest priority and procedure for pending incidents",
        description=(
            "Triage pending incidents, oldest first: choose a procedure pack, find candidate "
            "procedures and ask the local model to pick one. Priority comes from fixed rules, "
            "also for escalated incidents. Each result is saved on its own, so a stopped run "
            "continues where it left off. The summary is made of signal titles (masked); "
            "signal bodies are never printed. An urgent priority that comes only from user "
            "text, or from a kind the model gave to a signal, needs a machine report (app log "
            "or status page, with the kind its source gave) nearby; without one it stays "
            "urgent and is escalated as unverified. Each result prints its id for "
            "'cribrum feedback'. An incident whose model request "
            "fails on its own (timeout, HTTP 400/413, invalid response) is skipped and stays "
            "pending; server-wide errors and 5 skips in a row stop the run. "
            "Exit code: 0 ok (also for escalated incidents), 1 failure, 2 usage or settings, "
            "3 completed but some incidents are still pending or were skipped."
        ),
        allow_abbrev=False,
    )
    triage.add_argument("--source-id", help="only incidents with a signal from this source")
    triage.add_argument("--limit", type=int, help="at most this many incidents (1 or more)")
    pack_choice = triage.add_mutually_exclusive_group()
    pack_choice.add_argument(
        "--pack", choices=PACK_NAMES, help="use this procedure pack for every incident"
    )
    pack_choice.add_argument(
        "--ignore-source-labels",
        action="store_true",
        help="choose the pack by keywords and search score only (for measuring)",
    )

    feedback = commands.add_parser(
        "feedback",
        help="list triage results awaiting feedback, or record feedback on one",
        description=(
            "'feedback list' shows the newest triage result of each incident that has no "
            "feedback yet, newest first (summary masked and escaped). "
            "'feedback RESULT_ID' records feedback on one result as a new row: either "
            "--approve, or a correction: the right procedure (--runbook ID, which must exist "
            "in a procedure pack, or --no-runbook-fits) and/or the right priority "
            "(--priority). There is no free text, and the model does not learn from it. "
            "Exit code: 0 ok, 1 failure, 2 usage (also an unknown result id or a correction "
            "equal to the result)."
        ),
        allow_abbrev=False,
    )
    feedback.add_argument("target", metavar="list|RESULT_ID", help="'list' or a result id")
    feedback.add_argument("--limit", type=int, help="with list: at most this many results")
    feedback.add_argument("--approve", action="store_true", help="the result is right")
    card = feedback.add_mutually_exclusive_group()
    card.add_argument("--runbook", metavar="ID", help="the right procedure card")
    card.add_argument(
        "--no-runbook-fits", action="store_true", help="no procedure card fits this incident"
    )
    feedback.add_argument("--priority", choices=PRIORITIES, help="the right priority")

    llm = commands.add_parser("llm", help="language model server", allow_abbrev=False)
    llm_commands = llm.add_subparsers(dest="llm_command", required=True)
    llm_commands.add_parser(
        "check",
        help="send a short prompt to the model server",
        description=(
            "Send a short fixed prompt and print model, answer, duration and token counts. "
            "Control characters and newlines in the answer are printed escaped. "
            "No database is needed. Settings: CRIBRUM_LLM_BASE_URL, CRIBRUM_LLM_MODEL, "
            "CRIBRUM_LLM_TIMEOUT_SECONDS. The timeout applies per network operation "
            "(connect, write, read), not to the whole request. "
            "Exit code: 0 ok, 1 failure, 2 usage or settings."
        ),
        allow_abbrev=False,
    )

    runbooks = commands.add_parser("runbooks", help="procedures of a pack", allow_abbrev=False)
    runbooks_commands = runbooks.add_subparsers(dest="runbooks_command", required=True)
    search = runbooks_commands.add_parser(
        "search",
        help="find procedures matching a text",
        description=(
            "Keyword search (BM25) in the sample procedures of a pack: at most 3 candidates with "
            "scores, or 'no procedure' when none reaches the pack's threshold. "
            "No database or model is needed. "
            "Exit code: 0 ok (also for 'no procedure'), 1 failure, 2 usage."
        ),
        allow_abbrev=False,
    )
    search.add_argument("--pack", required=True, choices=PACK_NAMES, help="procedure pack")
    search.add_argument("text", metavar="TEXT", help="text to search for")

    worker = commands.add_parser(
        "worker",
        help="run continuously: watch the inbox, load, fall back, group and triage",
        description=(
            "Run until stopped (Ctrl+C or SIGTERM). Files dropped into a source folder of the "
            "inbox are loaded with that folder's source id, then moved to _done (or _failed, "
            "with the reason in a .error.txt file next to it); nothing is deleted or "
            "overwritten. Files in folders without a mapping, or in the inbox root, stay in "
            "place and are reported once. Quarantined records go to the model fallback, "
            "signals are grouped and pending incidents are triaged, one claimed item at a "
            "time, so several workers can run side by side. When the model server is down, "
            "model work is retried with growing pauses while files and grouping continue; a "
            "lost database connection is reopened. Record content is never logged. "
            "Settings: CRIBRUM_INBOX_DIR (default <CRIBRUM_DATA_DIR>/raw/inbox/<env>, so dev "
            "and prod never share a folder), "
            "CRIBRUM_INBOX_SOURCES (folder -> source id TOML; default: the packaged map), "
            "CRIBRUM_WORKER_POLL_SECONDS (default 5), CRIBRUM_INBOX_SETTLE_SECONDS (a file "
            "is taken when it has not changed for this long; default 5), "
            "CRIBRUM_INBOX_MAX_FILE_MB (default 20), CRIBRUM_INBOX_MAX_RECORDS (default 50000) "
            "and CRIBRUM_INBOX_MAX_TEXT_MB (total text of a file's records, 1 MB = 1048576 "
            "characters; a CSV header counts once per record; default 100): a file over a "
            "limit goes to _failed without being loaded. Links and junctions in the inbox are "
            "not followed. A file whose load did not finish 3 times (the worker stopped or "
            "failed) goes to _failed. These limits do not apply to 'cribrum ingest'. "
            "The database and model settings also apply. "
            "Exit code: 0 stopped cleanly, 1 failure (with --once also "
            "an unreachable database), 2 usage or settings, 3 with --once: the model was "
            "not available, model work was left for later."
        ),
        allow_abbrev=False,
    )
    worker.add_argument(
        "--once", action="store_true", help="process what is ready now, then exit (for testing)"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _tolerate_unprintable_output()
    args = build_parser().parse_args(argv)
    # Veritabanı ayarlarından önce: bu komut veritabanı gerektirmez.
    if args.command == "llm":
        return _llm_check()
    if args.command == "runbooks":
        return _runbooks_search(args.pack, args.text)
    # Veritabanından önce: kullanım hatası bağlantı beklemeden bildirilir.
    feedback_request: Feedback | None = None
    if args.command == "feedback":
        checked = _check_feedback_args(args)
        if isinstance(checked, int):
            return checked
        feedback_request = checked
    llm_settings: LLMSettings | None = None
    if args.command == "reprocess":
        if args.limit is not None and not args.llm:
            _error("--limit needs --llm")
            return EXIT_USAGE
        if args.limit is not None and not 1 <= args.limit <= MAX_TRIAGE_LIMIT:
            _error(f"invalid --limit: it must be between 1 and {MAX_TRIAGE_LIMIT}")
            return EXIT_USAGE
        if args.llm:
            try:
                llm_settings = load_llm_settings()
            except ValueError as exc:
                _error(str(exc))
                return EXIT_USAGE
    try:
        settings = load_settings()
        label = settings.database_label
    except ValueError as exc:
        _error(str(exc))
        return EXIT_USAGE

    if args.command is None:
        print(f"cribrum {__version__} (env: {settings.env}, db: {label})")
        return 0
    if args.command == "db":
        return _migrate(settings)
    if args.command == "worker":
        return run_worker(settings, once=args.once)
    if args.command == "group":
        return _regroup(settings, args.full)
    if args.command == "reprocess":
        return _reprocess(settings, llm_settings, args.limit)
    if args.command == "feedback":
        if feedback_request is None:
            return _feedback_list(settings, args.limit)
        return _feedback_save(settings, feedback_request)
    if args.command == "triage":
        return _triage(
            settings,
            source_id=args.source_id,
            limit=args.limit,
            forced_pack=args.pack,
            use_source_labels=not args.ignore_source_labels,
        )
    return _ingest(settings, args.files, args.source_id)


def _llm_check() -> int:
    try:
        settings = load_llm_settings()
    except ValueError as exc:
        _error(str(exc))
        return EXIT_USAGE

    try:
        result = complete(settings, LLM_CHECK_PROMPT, max_tokens=LLM_CHECK_MAX_TOKENS)
    except LLMError as exc:
        _error(str(exc))
        return EXIT_FAILURE

    print(f"model: {settings.model}")
    print(f"server: {settings.base_url}")
    # Sabit istemin yanıtı; kayıt verisi değildir.
    print(f"answer: {_escape_unprintable(result.text.strip())}")
    print(f"finish reason: {result.finish_reason}")
    print(f"duration: {result.duration_seconds:.2f}s")
    print(
        f"tokens: prompt={result.prompt_tokens} completion={result.completion_tokens}",
    )
    return 0


def _runbooks_search(pack_name: str, text: str) -> int:
    if not text.strip():
        _error("TEXT must not be empty")
        return EXIT_USAGE
    try:
        pack = load_pack(pack_name)
    except (OSError, RunbookError) as exc:
        _error(f"could not load pack {pack_name}: {exc}")
        return EXIT_FAILURE

    result = RunbookIndex(pack).search(text)
    # Aranan metin yazdırılmaz: kişisel veri taşıyabilir.
    print(f"pack: {pack_name}")
    print(f"note: {pack.notice}")
    if result.no_procedure:
        print(
            f"no procedure (prosedür yok): best score {result.best_score:.2f} "
            f"is below threshold {result.min_score:.2f}"
        )
        return 0
    print(f"threshold: {result.min_score:.2f}")
    for rank, match in enumerate(result.matches, start=1):
        print(f"{rank}. {match.runbook.id} score={match.score:.2f} {match.runbook.title}")
        print(f"   action: {match.runbook.action}")
    return 0


def _triage(
    settings: Settings,
    *,
    source_id: str | None,
    limit: int | None,
    forced_pack: str | None,
    use_source_labels: bool,
) -> int:
    if limit is not None and not 1 <= limit <= MAX_TRIAGE_LIMIT:
        _error(f"invalid --limit: it must be between 1 and {MAX_TRIAGE_LIMIT}")
        return EXIT_USAGE
    if source_id is not None:
        try:
            # Alımdaki kimlikle aynı kural (baştaki ve sondaki boşluk atılır).
            source_id = RawRecord(
                source_id=source_id, content="", received_at=datetime.now(UTC)
            ).source_id
        except ValidationError:
            _error("invalid --source-id: it must be valid text of 1 to 200 characters")
            return EXIT_USAGE
    try:
        llm = load_llm_settings()
    except ValueError as exc:
        _error(str(exc))
        return EXIT_USAGE
    try:
        router = PackRouter({name: load_pack(name) for name in PACK_NAMES})
    except (OSError, ValueError) as exc:
        _error(f"could not load procedure packs: {exc}")
        return EXIT_FAILURE
    try:
        rules = PriorityRules.load()
    except (OSError, ValueError) as exc:
        _error(f"could not load priority rules: {exc}")
        return EXIT_FAILURE

    counts = {"suggested": 0, "escalated": 0}
    still_pending = 0
    skipped: list[str] = []
    try:
        with _connect(settings) as conn:
            ensure_current(conn)
            incidents = list_pending_incidents(conn, source_id=source_id, limit=limit)
            print(f"triaging {settings.database_label} (env: {settings.env})")
            print(f"model: {llm.model}; pending incidents: {len(incidents)}")
            sys.stdout.flush()
            outcomes = triage_incidents(
                conn,
                incidents,
                router,
                llm,
                forced_pack=forced_pack,
                use_source_labels=use_source_labels,
                rules=rules,
                urgent_note=urgent_note_resolver(default_adapters()),
            )
            for number, outcome in enumerate(outcomes, start=1):
                position = f"[{number}/{len(incidents)}]"
                if isinstance(outcome, Skipped):
                    skipped.append(outcome.incident.id)
                    _print_skipped(position, outcome)
                    continue
                counts[outcome.result.status] += 1
                still_pending += not outcome.saved.triage_closed
                _print_outcome(position, outcome)
    except SchemaOutdatedError as exc:
        _schema_error(exc)
        return EXIT_FAILURE
    except psycopg.Error as exc:
        _database_error(settings, exc)
        _triage_stopped(counts, skipped)
        return EXIT_FAILURE
    except (LLMError, TriageStoppedError) as exc:
        _error(str(exc))
        _triage_stopped(counts, skipped)
        return EXIT_FAILURE

    print(
        f"triage: processed={sum(counts.values())} suggested={counts['suggested']} "
        f"escalated={counts['escalated']} skipped={len(skipped)} still_pending={still_pending}"
    )
    if skipped:
        print(f"skipped incidents (still pending): {', '.join(i[:12] for i in skipped)}")
    return EXIT_INCOMPLETE if still_pending or skipped else 0


def _triage_stopped(counts: dict[str, int], skipped: list[str]) -> None:
    _error(
        f"triage stopped; results saved before the error: {sum(counts.values())}; "
        f"skipped: {len(skipped)}; the other incidents are still pending"
    )


def _print_skipped(position: str, skipped: Skipped) -> None:
    # Yalnız olay kimliği ve hata türü; istem ve sinyal metni yazdırılmaz.
    print(
        f"{position} incident {skipped.incident.id[:12]}: skipped ({skipped.error}); "
        "no result saved, still pending"
    )
    sys.stdout.flush()


def _print_outcome(position: str, outcome: Outcome) -> None:
    # Sinyal gövdesi yazdırılmaz. Özet (başlıklar) maskelenmiş ve temizlenmiştir, kaçışlı yazılır.
    result = outcome.result
    head = f"{position} incident {outcome.incident.id[:12]}: {result.status}"
    if result.escalation_reason:
        head += f" ({result.escalation_reason})"
    print(f"{head} pack={result.pack or '-'} method={result.pack_method}")
    print(f"  result id: {outcome.saved.result_id}")
    scores = " ".join(f"{name}={score:.2f}" for name, score in sorted(result.pack_scores.items()))
    print(
        f"  score/threshold: {scores}; signals: {len(result.signal_ids)} of {outcome.signal_count}"
    )
    if result.candidates:
        print(f"  candidates: {', '.join(c.runbook_id for c in result.candidates)}")
    if result.attempts:
        duration = result.duration_seconds
        print(
            f"  model call: attempts={result.attempts} "
            f"duration={'-' if duration is None else f'{duration:.2f}s'} "
            f"tokens: prompt={result.prompt_tokens} completion={result.completion_tokens}"
        )
    if result.priority:
        print(f"  priority: {result.priority} (source: {result.priority_source})")
    else:
        print("  priority: unknown")
    if result.urgency_evidence:
        print(f"  urgency evidence: {_EVIDENCE_TEXT[result.urgency_evidence]}")
    if outcome.unprompted:
        print(
            f"  kind unknown and not shown to the model: {outcome.unprompted} signal(s), "
            "each counted as at least izle"
        )
    # Kanıtsız acil yükseltmede de kart ve eylem gösterilir.
    if result.suggested_action is not None:
        print(f"  runbook: {result.runbook_id}")
        print(f"  summary (signal titles): {_escape_unprintable(result.summary or '')}")
        print(f"  action (runbook): {result.suggested_action}")
    if not outcome.saved.triage_closed:
        print("  still pending: signals changed or the flag was already closed")
    sys.stdout.flush()


def _escape_unprintable(text: str) -> str:
    """Satır sonu ve denetim karakteri terminale ham gitmez (`\\n`, `\\x1b` olarak yazılır)."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )


def _migrate(settings: Settings) -> int:
    try:
        with _connect(settings) as conn:
            applied = migrate(conn)
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE

    for name in applied:
        print(f"applied: {name}")
    print(f"{settings.database_label}: {len(applied)} migration(s) applied, schema is current")
    return 0


def _regroup(settings: Settings, full: bool) -> int:
    try:
        with _connect(settings) as conn:
            ensure_current(conn)
            print(f"grouping {settings.database_label} (env: {settings.env})")
            grouped = _group(settings, conn, "grouping did not happen", full=full)
    except SchemaOutdatedError as exc:
        _schema_error(exc)
        return EXIT_FAILURE
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE
    return 0 if grouped else EXIT_FAILURE


def _ingest(settings: Settings, files: list[Path], source_id: str) -> int:
    try:
        RawRecord(source_id=source_id, content="", received_at=datetime.now(UTC))
    except ValidationError:
        _error("invalid --source-id: it must be valid text of 1 to 200 characters")
        return EXIT_USAGE

    adapters = default_adapters()
    failed = quarantined = 0
    try:
        with _connect(settings) as conn:
            ensure_current(conn)
            print(f"ingesting into {settings.database_label} (env: {settings.env})")
            for index, path in enumerate(files):
                try:
                    report = ingest_file(conn, path, source_id, adapters)
                except IngestError as exc:
                    _error(f"{exc}; nothing from this file was saved")
                    failed += 1
                except psycopg.Error as exc:
                    _database_error(settings, exc)
                    # Bağlantı commit sırasında koparsa sonuç bilinemez; "kaydedilmedi" denmez.
                    _error(f"{path.as_posix()}: not confirmed as saved")
                    for skipped in files[index + 1 :]:
                        _error(f"{skipped.as_posix()}: not processed")
                    _error("grouping did not run")
                    return EXIT_FAILURE
                else:
                    quarantined += len(report.quarantined)
                    _print_report(report)
            saved = "records were saved, but " if failed < len(files) else ""
            grouped = _group(settings, conn, f"{saved}grouping did not happen")
    except SchemaOutdatedError as exc:
        _schema_error(exc)
        return EXIT_FAILURE
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE

    if failed:
        _error(f"{failed} of {len(files)} file(s) failed")
    if failed or not grouped:
        return EXIT_FAILURE
    return EXIT_INCOMPLETE if quarantined else 0


def _reprocess(settings: Settings, llm: LLMSettings | None = None, limit: int | None = None) -> int:
    adapters = default_adapters()
    fallback_left = fallback_stopped = False
    try:
        with _connect(settings) as conn:
            ensure_current(conn)
            print(f"reprocessing {settings.database_label} (env: {settings.env})")
            try:
                report = reprocess_records(conn, adapters)
            except RawIdMismatchError as exc:
                _error(f"{exc}; nothing was changed; grouping did not run")
                return EXIT_FAILURE
            except psycopg.Error as exc:
                _database_error(settings, exc)
                _error("reprocess not confirmed as saved; grouping did not run")
                return EXIT_FAILURE
            _print_reprocess_report(report)
            if llm is not None:
                try:
                    fallback_left, fallback_stopped = _llm_fallback(conn, llm, limit)
                except psycopg.Error as exc:
                    _database_error(settings, exc)
                    _error(
                        "llm fallback stopped; signals saved before the error are kept; "
                        "grouping did not run"
                    )
                    return EXIT_FAILURE
            grouped = _group(
                settings, conn, "reprocessed records were saved, but grouping did not happen"
            )
    except SchemaOutdatedError as exc:
        _schema_error(exc)
        return EXIT_FAILURE
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE

    if not grouped or fallback_stopped:
        return EXIT_FAILURE
    if llm is None:
        return EXIT_INCOMPLETE if report.failures else 0
    # Kalan karantina satırları yedeğe gitti; deterministik tarafta yalnız eski sinyaller.
    signal_failed = any(item.target == "signal" for item in report.failures)
    return EXIT_INCOMPLETE if signal_failed or fallback_left else 0


def _llm_fallback(
    conn: psycopg.Connection, llm: LLMSettings, limit: int | None
) -> tuple[bool, bool]:
    """Yedeği çalıştırıp yazar: (yedeğin denediği kayıt karantinada kaldı mı, koşu durdu mu)."""
    print(f"llm fallback: model {llm.model}" + (f", at most {limit} record(s)" if limit else ""))
    sys.stdout.flush()
    counts: dict[str, int] = {}
    stopped = False
    try:
        for number, outcome in enumerate(run_fallback(conn, llm, limit=limit), start=1):
            counts[outcome.status] = counts.get(outcome.status, 0) + 1
            _print_fallback_outcome(number, outcome)
    except (LLMError, FallbackStoppedError) as exc:
        _error(str(exc))
        _error("llm fallback stopped; signals saved before the error are kept")
        stopped = True
    statuses = ("resolved", "already_resolved", "unreadable", "invalid_output", "unstorable")
    print(
        f"llm fallback: checked={sum(counts.values())} "
        + " ".join(f"{status}={counts.get(status, 0)}" for status in statuses)
        + f" skipped={counts.get('skipped', 0)}"
    )
    sys.stdout.flush()
    left = sum(counts.get(s, 0) for s in ("unreadable", "invalid_output", "unstorable", "skipped"))
    return left > 0, stopped


def _print_fallback_outcome(number: int, outcome: FallbackOutcome) -> None:
    # Kayıt içeriği, başlık ve gövde yazdırılmaz: yalnız kimlik, numara ve sayılar.
    status = outcome.status
    if status == "skipped":
        text = f"skipped ({outcome.detail}); still quarantined"
    else:
        if status in ("resolved", "already_resolved"):
            assert outcome.signal is not None
            text = (
                f"{status.replace('_', ' ')} (title: candidate {outcome.candidate} of "
                f"{outcome.candidates}; entity: {outcome.signal.entity}"
            )
        elif status == "unreadable":
            text = f"still quarantined (unreadable: {outcome.detail}; not sent to the model"
        elif outcome.detail:
            # `unstorable`: yalnız hata türü (içerik taşımaz).
            text = f"still quarantined ({status}: {outcome.detail}"
        else:
            text = f"still quarantined ({status}"
        if outcome.attempts:
            duration = outcome.duration_seconds
            text += (
                f"; attempts={outcome.attempts} "
                f"duration={'-' if duration is None else f'{duration:.2f}s'}"
            )
        text += ")"
    print(f"[{number}] raw {outcome.record.raw_id[:12]}: {text}")
    sys.stdout.flush()


def _check_feedback_args(args: argparse.Namespace) -> Feedback | int | None:
    """`list` için `None`, geri bildirim için `Feedback`, kullanım hatasında çıkış kodu."""
    corrections = args.runbook is not None or args.no_runbook_fits or args.priority is not None
    if args.target == "list":
        if args.approve or corrections:
            _error("'feedback list' takes no --approve, --runbook, --no-runbook-fits or --priority")
            return EXIT_USAGE
        if args.limit is not None and not 1 <= args.limit <= MAX_TRIAGE_LIMIT:
            _error(f"invalid --limit: it must be between 1 and {MAX_TRIAGE_LIMIT}")
            return EXIT_USAGE
        return None
    if args.limit is not None:
        _error("--limit is only for 'feedback list'")
        return EXIT_USAGE
    target = args.target
    if not (target.isascii() and target.isdigit() and 1 <= int(target) <= MAX_RESULT_ID):
        _error("invalid result id: expected 'list' or a positive whole number")
        return EXIT_USAGE
    if args.approve and corrections:
        _error("--approve cannot be combined with --runbook, --no-runbook-fits or --priority")
        return EXIT_USAGE
    if not args.approve and not corrections:
        _error("give --approve, or a correction: --runbook ID, --no-runbook-fits, --priority")
        return EXIT_USAGE
    if args.runbook is not None:
        try:
            known = {rb.id for name in PACK_NAMES for rb in load_pack(name).runbooks}
        except (OSError, ValueError) as exc:
            _error(f"could not load procedure packs: {exc}")
            return EXIT_FAILURE
        if args.runbook not in known:
            _error(
                f"unknown runbook {_escape_unprintable(args.runbook)!r}: "
                "it is not in any procedure pack"
            )
            return EXIT_USAGE
    return Feedback(
        triage_result_id=int(target),
        verdict="approved" if args.approve else "corrected",
        runbook_id=args.runbook,
        no_runbook_fits=args.no_runbook_fits,
        priority=args.priority,
    )


def _feedback_list(settings: Settings, limit: int | None) -> int:
    try:
        with _connect(settings) as conn:
            ensure_current(conn)
            results = list_latest_triage_results(conn, awaiting_feedback=True, limit=limit)
    except SchemaOutdatedError as exc:
        _schema_error(exc)
        return EXIT_FAILURE
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE

    print(f"{settings.database_label} (env: {settings.env})")
    print(f"triage results awaiting feedback (newest first): {len(results)}")
    for result in results:
        print(
            f"result {result.id}: {result.status} priority={result.priority or '-'} "
            f"evidence={result.urgency_evidence or '-'} pack={result.pack or '-'} "
            f"runbook={result.runbook_id or '-'}"
        )
        # Özet saklanırken maskelenmişti; yine de maske ve kaçıştan geçer.
        summary = mask_markdown(result.summary or "")
        print(f"  summary (signal titles): {_escape_unprintable(summary) or '-'}")
    return 0


def _feedback_save(settings: Settings, feedback: Feedback) -> int:
    try:
        with _connect(settings) as conn:
            ensure_current(conn)
            try:
                feedback_id = save_feedback(conn, feedback)
            except (LookupError, ValueError) as exc:
                _error(f"{exc}; nothing was saved")
                return EXIT_USAGE
    except SchemaOutdatedError as exc:
        _schema_error(exc)
        return EXIT_FAILURE
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE

    parts = []
    if feedback.runbook_id is not None:
        parts.append(f"runbook={feedback.runbook_id}")
    if feedback.no_runbook_fits:
        parts.append("no runbook fits")
    if feedback.priority is not None:
        parts.append(f"priority={feedback.priority}")
    detail = f" ({', '.join(parts)})" if parts else ""
    print(
        f"feedback {feedback_id} saved for triage result {feedback.triage_result_id}: "
        f"{feedback.verdict}{detail}"
    )
    return 0


def _group(
    settings: Settings, conn: psycopg.Connection, failure_message: str, *, full: bool = False
) -> bool:
    """Gruplamayı çalıştırıp özetini yazar; veritabanı hatasında `False` döner."""
    try:
        report = group_signals(conn, full=full)
    except psycopg.Error as exc:
        _database_error(settings, exc)
        _error(failure_message)
        return False
    except Exception:
        # Hata yutulmaz; kullanıcı neyin kaydedildiğini yine de bilsin.
        _error(failure_message)
        raise
    print(
        f"grouping: signals={report.signals} incidents={report.incidents} new={report.new} "
        f"updated={report.updated} removed={report.removed} needs_triage={report.needs_triage}"
    )
    sys.stdout.flush()
    return True


def _connect(settings: Settings) -> psycopg.Connection:
    options = {}
    if "connect_timeout" not in conninfo_to_dict(settings.database_url):
        options["connect_timeout"] = CONNECT_TIMEOUT_SECONDS
    return psycopg.connect(settings.database_url, **options)


def _print_report(report: FileReport) -> None:
    print(
        f"{report.path.as_posix()}: read={report.read} new={report.new} "
        f"duplicate={report.duplicate} signals={report.signals} "
        f"quarantined={len(report.quarantined)}"
    )
    # Ayrıntı metni kayıt içeriği taşıyabilir: yazdırılmaz, `quarantine.detail` içindedir.
    for item in report.quarantined:
        print(
            f"  quarantined line {item.line}: {item.reason} "
            f"(adapter: {item.adapter or 'none'}, raw_id: {item.raw_id[:12]})"
        )
    # Sonraki dosya düşerse bu özet tamponda kalıp hata mesajının arkasına geçmesin.
    sys.stdout.flush()


def _print_reprocess_report(report: ReprocessReport) -> None:
    print(
        f"quarantine: checked={report.quarantine_checked} resolved={report.resolved} "
        f"still_failing={report.quarantine_checked - report.resolved}"
    )
    print(
        f"outdated signals: checked={report.signals_checked} updated={report.updated} "
        f"failed={report.signals_checked - report.updated}"
    )
    # Kayıt içeriği ve karantina açıklaması yazdırılmaz.
    for item in report.failures:
        kept = "quarantine row" if item.target == "quarantine" else "old signal"
        print(
            f"  failed ({kept} kept): {item.reason} "
            f"(adapter: {item.adapter or 'none'}, raw_id: {item.raw_id[:12]})"
        )
    sys.stdout.flush()


def _schema_error(exc: SchemaOutdatedError) -> None:
    _error(f"{exc}; for pending migrations run: cribrum db migrate")


def _database_error(settings: Settings, exc: psycopg.Error) -> None:
    # Sunucu hatasında yalnız ana mesaj: DETAIL/CONTEXT satır içeriği taşıyabilir.
    message = exc.diag.message_primary or str(exc).strip() or type(exc).__name__
    password = conninfo_to_dict(settings.database_url).get("password")
    if password:
        message = message.replace(str(password), "****")
    _error(f"database error ({settings.database_label}): {message}")


def _error(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def _tolerate_unprintable_output() -> None:
    """Konsolun yazamadığı karakter (dosya adında) yüklemeyi traceback'le kesmesin."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="backslashreplace")


if __name__ == "__main__":
    raise SystemExit(main())
