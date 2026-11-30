"""Komut satırı giriş noktası.

- `cribrum`: sürüm, ortam ve veritabanı (parolasız).
- `cribrum db migrate`: bekleyen şema göçlerini uygular.
- `cribrum ingest <dosya...> --source-id <kimlik>`: dosyaları yükler, sonra gruplar.
- `cribrum reprocess`: karantinayı ve eski adaptör sürümü sinyallerini yeniden işler, sonra
  gruplar.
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

Çıkış kodu:
- 0 başarılı.
- 1 yükleme, veritabanı ya da gruplama hatası (3'ten önceliklidir).
- 2 geçersiz kullanım ya da ayar.
- 3 iş tamamlandı ama kayıt kaldı: `ingest` bu koşuda en az bir kaydı karantinaya yazdı,
  `reprocess` sonrası en az bir kayıt hâlâ başarısız, `triage` sonrası beklemede kalan ya da
  atlanan olay var.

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
from cribrum.adapters import default_adapters
from cribrum.config import Settings, load_llm_settings, load_settings
from cribrum.core.priority import PriorityRules
from cribrum.core.runbooks import RunbookError, RunbookIndex
from cribrum.core.schema import RawRecord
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
from cribrum.store import SchemaOutdatedError, ensure_current, list_pending_incidents, migrate
from cribrum.triage import Outcome, PackRouter, Skipped, TriageStoppedError, triage_incidents

CONNECT_TIMEOUT_SECONDS = 10
MAX_TRIAGE_LIMIT = 1_000_000
EXIT_FAILURE = 1
EXIT_USAGE = 2
EXIT_INCOMPLETE = 3
LLM_CHECK_PROMPT = "Reply with the single word: ready"
_EVIDENCE_TEXT = {
    "machine": "machine (a machine source reports it)",
    "verified": "verified (user text, confirmed by a machine report nearby)",
    "unverified": "unverified (user text only, no machine report nearby; escalated to a human)",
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

    commands.add_parser(
        "reprocess",
        help="retry quarantined and outdated records",
        description=(
            "Normalize unresolved quarantine records and signals of outdated adapter versions "
            "again, then group signals into incidents. Exit code: 0 ok, 1 failure, "
            "2 usage or settings, 3 completed but some records still fail."
        ),
        allow_abbrev=False,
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
            "text needs a machine report (app log or status page) nearby; without one it "
            "stays urgent and is escalated as unverified. An incident whose model request "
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
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _tolerate_unprintable_output()
    args = build_parser().parse_args(argv)
    # Veritabanı ayarlarından önce: bu komut veritabanı gerektirmez.
    if args.command == "llm":
        return _llm_check()
    if args.command == "runbooks":
        return _runbooks_search(args.pack, args.text)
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
    if args.command == "reprocess":
        return _reprocess(settings)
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


def _reprocess(settings: Settings) -> int:
    adapters = default_adapters()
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
            grouped = _group(
                settings, conn, "reprocessed records were saved, but grouping did not happen"
            )
    except SchemaOutdatedError as exc:
        _schema_error(exc)
        return EXIT_FAILURE
    except psycopg.Error as exc:
        _database_error(settings, exc)
        return EXIT_FAILURE

    if not grouped:
        return EXIT_FAILURE
    return EXIT_INCOMPLETE if report.failures else 0


def _group(settings: Settings, conn: psycopg.Connection, failure_message: str) -> bool:
    """Gruplamayı çalıştırıp özetini yazar; veritabanı hatasında `False` döner."""
    try:
        report = group_signals(conn)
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
