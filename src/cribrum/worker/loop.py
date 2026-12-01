"""Sürekli çalışan işçi: giriş klasörü -> alım -> LLM yedeği -> gruplama -> triyaj.

Bir tur:
1. Süresi dolmuş dosya sahiplenmeleri ve hazır dosyalar (en çok `files_per_turn`) yüklenir.
2. Yeni kayıt geldiyse gruplanır.
3. Model kullanılabiliyorsa: karantinadan en çok `model_items_per_turn` kayıt LLM yedeğine
   gider, gerekirse yeniden gruplanır, triyaj bekleyen en çok `model_items_per_turn` olay
   triyaj edilir. Her iş tek tek, modele gitmeden hemen önce sahiplenilir (`store.claims`).
Tur bir şey yaptıysa hemen yenisi başlar; yapmadıysa `poll_seconds` beklenir (boşta CPU yok).

Hata davranışı:
- Model sunucusu çapında hata (ulaşılamıyor, 5xx...): iş deneme sayılmadan bırakılır, model
  işi geri çekilerek (5 sn'den 5 dk'ya) yeniden denenir; dosya alımı ve gruplama sürer.
  Art arda `MAX_REQUEST_ERRORS` isteğe özgü hata da aynı geri çekilmeyi başlatır.
- İsteğe özgü model hatası ve geçersiz yanıt: iş başarısız yazılır, depo geri çekilmeyle
  yeniden dener ve deneme hakkı bitince vazgeçer (kalıcı hatalı kayıt döngüyü kilitlemez).
- Veritabanı bağlantısı koparsa yeniden bağlanılır (1 sn'den 60 sn'ye geri çekilerek);
  elindeki dosya kaynak klasörüne geri bırakılır. Kilit beklemesi (`lock_timeout`) dolarsa iş
  bırakılır, sonraki turda yeniden denenir.
- Şema güncel değilse bekler ve yeniden bakar (`cribrum db migrate` sonrası kendisi sürer).
- Model işinde beklenmeyen hata (programlama hatası, `MemoryError`...): iş türünün adıyla
  başarısız yazılır (deneme sayılır, geri çekilmeyle yeniden denenir, hak bitince vazgeçilir),
  günlüğe hata türü ve yeri yazılır, döngü sürer. Deneme düşürülerek bırakma (`release_*`)
  yalnız işin kusuru olmayan durumlar içindir: model sunucusu, veritabanı, durdurma.
- Dosya yüklenirken beklenmeyen hata: dosya sahiplenme klasöründe kalır ve sonraki turda
  yeniden alınır; `MAX_FILE_ATTEMPTS` almadan sonra (ölen işçininkiler de sayılır) yüklenmeden
  `_failed`'e gider. Sınırı aşan dosya (`IngestLimits`: boyut, kayıt sayısı, toplam metin)
  okunmadan ya da kayıtları üretilmeden `_failed`'e gider.
- Hemen alınamayan dosya (Windows'ta yazan program hâlâ açık tutuyor, kilit başka işçide)
  geri çekilmeyle (5 sn'den 5 dk'ya) atlanır; arkasındaki dosyalar beklemez.

Durdurma (Ctrl+C, SIGTERM, Windows'ta Ctrl+Break): yeni iş alınmaz. Model çağrısı sürüyorsa
kesilir ve iş deneme sayılmadan bırakılır; veritabanı işi (yükleme, gruplama, yazma) bitirilir.
İkinci sinyal beklemeden çıkar (elde kalan sahiplenme süresi dolunca başkasına geçer).

Günlüğe kayıt içeriği, başlık, gövde ve özet yazılmaz: yalnız dosya adları, kimlikler,
sayılar, durumlar ve hata türleri.
"""

from __future__ import annotations

import logging
import os
import secrets
import signal
import time
import traceback
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import FrameType

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus

from cribrum.adapters import urgent_note_resolver
from cribrum.config import LLMSettings, Settings, WorkerSettings
from cribrum.core.adapter import Adapter
from cribrum.core.entities import EntityMap
from cribrum.core.priority import PriorityRules
from cribrum.fallback import FallbackOutcome
from cribrum.fallback.prompt import SCAN_CHARS
from cribrum.fallback.run import MAX_ATTEMPTS as FALLBACK_MODEL_ATTEMPTS
from cribrum.fallback.run import process_record
from cribrum.grouping import group_signals
from cribrum.ingest import IngestError, IngestLimits, ingest_file
from cribrum.llm import Completion, LLMError, LLMHTTPError, complete
from cribrum.store import (
    IncidentClaim,
    QuarantineClaim,
    SchemaOutdatedError,
    claim_incidents,
    claim_quarantine,
    complete_incident_claim,
    complete_quarantine_claim,
    ensure_current,
    fail_incident_claim,
    fail_quarantine_claim,
    release_incident_claim,
    release_quarantine_claim,
)
from cribrum.triage import Outcome, PackRouter, Skipped, TriageStoppedError, triage_incidents
from cribrum.triage.run import MAX_ATTEMPTS as TRIAGE_MODEL_ATTEMPTS
from cribrum.worker.inbox import (
    MAX_FILE_ATTEMPTS,
    Candidate,
    FileClaim,
    Inbox,
    Notice,
    _one_line,
    _shown,
)

log = logging.getLogger("cribrum.worker")

CONNECT_TIMEOUT_SECONDS = 10
# Oturumdaki her kilit beklemesinin sınırı (alım ve diğer işlevler süresiz beklemesin).
SESSION_LOCK_TIMEOUT_MS = 30_000
MIN_CLAIM_LEASE = timedelta(minutes=10)
LEASE_MARGIN = timedelta(minutes=2)
FILES_PER_TURN = 20
MODEL_ITEMS_PER_TURN = 5
MAX_REQUEST_ERRORS = 5
MODEL_RETRY_BASE = 5.0
MODEL_RETRY_MAX = 300.0
DB_RETRY_BASE = 1.0
DB_RETRY_MAX = 60.0
SCHEMA_RETRY_MAX = 300.0
# Hemen alınamayan dosya (açık, kilitli) yeniden denenmeden önce beklenen süre.
FILE_RETRY_BASE = 5.0
FILE_RETRY_MAX = 300.0
# Bu kadar art arda alınamayınca bir kez uyarılır.
FILE_BUSY_NOTICE = 3
SLEEP_SLICE = 0.5

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_INCOMPLETE = 3

Complete = Callable[..., Completion]
Connect = Callable[[], psycopg.Connection]


class _Aborted(BaseException):
    """Model çağrısı durdurma sinyaliyle kesildi (hiçbir `except Exception` yakalamaz)."""


def claim_lease(llm: LLMSettings) -> timedelta:
    """Sahiplenme süresi: en kötü model süresinden uzun. Her deneme en çok üç ağ işlemi
    (bağlanma, yazma, okuma) kadar sürer; her biri `timeout_seconds` ile sınırlıdır."""
    attempts = max(FALLBACK_MODEL_ATTEMPTS, TRIAGE_MODEL_ATTEMPTS)
    worst = timedelta(seconds=attempts * 3 * llm.timeout_seconds) + LEASE_MARGIN
    return max(MIN_CLAIM_LEASE, worst)


def ingest_limits(options: WorkerSettings) -> IngestLimits:
    """Bırakılan dosyanın sınırları (ayarlardan)."""
    return IngestLimits(
        max_bytes=options.max_file_bytes,
        max_records=options.max_records,
        max_text_chars=options.max_text_chars,
    )


def _default_limits() -> IngestLimits:
    defaults = WorkerSettings(Path(), None, 0.0, 0.0)
    return ingest_limits(defaults)


def worker_name() -> str:
    """Süreç başına tekil ad (sahiplenme satırında ve klasöründe görünür)."""
    return f"w-{os.getpid()}-{secrets.token_hex(3)}"


@dataclass
class _Backoff:
    base: float
    cap: float
    failures: int = 0

    def next(self) -> float:
        self.failures += 1
        return min(self.base * 2 ** min(self.failures - 1, 30), self.cap)

    def reset(self) -> None:
        self.failures = 0


class Worker:
    def __init__(
        self,
        settings: Settings,
        llm: LLMSettings,
        inbox: Inbox,
        *,
        adapters: Sequence[Adapter],
        router: PackRouter,
        rules: PriorityRules,
        entities: EntityMap,
        poll_seconds: float,
        name: str,
        lease: timedelta | None = None,
        connect: Connect | None = None,
        complete_fn: Complete | None = None,
        files_per_turn: int = FILES_PER_TURN,
        model_items_per_turn: int = MODEL_ITEMS_PER_TURN,
        limits: IngestLimits | None = None,
    ) -> None:
        self.settings = settings
        self.llm = llm
        self.inbox = inbox
        self.adapters = adapters
        self.urgent_note = urgent_note_resolver(adapters)
        self.router = router
        self.rules = rules
        self.entities = entities
        self.poll_seconds = poll_seconds
        self.name = name
        self.lease = lease or claim_lease(llm)
        self._connect_fn = connect or self._connect_default
        self._complete = complete_fn or complete
        self.files_per_turn = files_per_turn
        self.model_items_per_turn = model_items_per_turn
        self.limits = limits or _default_limits()

        self.counts: Counter[str] = Counter()
        # Hemen alınamayan aday dosya -> (art arda başarısızlık, yeniden deneme anı).
        self._busy: dict[Path, tuple[int, float]] = {}
        self._conn: psycopg.Connection | None = None
        self._stop = False
        self._in_model_call = False
        self._dirty = True  # başlangıçta bir kez gruplanır
        self._model_backoff = _Backoff(MODEL_RETRY_BASE, MODEL_RETRY_MAX)
        self._model_retry_at = 0.0
        self._request_errors = 0
        self._once = False
        self._noticed: set[str] = set()

    # --- dış arayüz -----------------------------------------------------------------------

    def request_stop(self, reason: str = "stop requested") -> None:
        if not self._stop:
            log.info("%s; finishing the current step, no new work is taken", reason)
        self._stop = True

    @property
    def stopping(self) -> bool:
        return self._stop

    def install_signal_handlers(self) -> Callable[[], None]:
        """SIGINT, SIGTERM ve (Windows) SIGBREAK; eski işleyicileri geri koyan işlev döner.
        Yalnız ana iş parçacığından çağrılır."""
        names = ("SIGINT", "SIGTERM", "SIGBREAK")
        previous = {}
        for name in names:
            number = getattr(signal, name, None)
            if number is not None:
                previous[number] = signal.signal(number, self._on_signal)

        def restore() -> None:
            for number, handler in previous.items():
                signal.signal(number, handler)

        return restore

    def run(self, *, once: bool = False) -> int:
        """Durdurulana dek çalışır (`once`: hazır işler bitince çıkar). Çıkış kodu döner."""
        self._once = once
        try:
            self.inbox.prepare()
        except OSError as exc:
            log.error(
                "cannot prepare the inbox %s (%s)",
                _shown(self.inbox.root.as_posix()),
                _os_error(exc),
            )
            return EXIT_FAILURE
        log.info(
            "worker %s started: db %s (env: %s), inbox %s, sources %s, model %s, "
            "poll %gs, claim lease %ss, file limits %.2f MB / %d records / %.2f MB of text",
            self.name,
            self.settings.database_label,
            self.settings.env,
            _shown(self.inbox.root.as_posix()),
            _shown(", ".join(f"{k}={v}" for k, v in sorted(self.inbox.sources.items()))),
            self.llm.model,
            self.poll_seconds,
            int(self.lease.total_seconds()),
            self.limits.max_bytes / 2**20,
            self.limits.max_records,
            self.limits.max_text_chars / 2**20,
        )
        code = EXIT_OK
        db_backoff = _Backoff(DB_RETRY_BASE, DB_RETRY_MAX)
        schema_backoff = _Backoff(DB_RETRY_BASE * 5, SCHEMA_RETRY_MAX)
        try:
            while not self._stop:
                try:
                    conn = self._connection()
                except SchemaOutdatedError as exc:
                    self._close()
                    delay = schema_backoff.next()
                    log.error("%s; run 'cribrum db migrate'; retrying in %gs", exc, delay)
                    if once:
                        return EXIT_FAILURE
                    self._sleep(delay)
                    continue
                except psycopg.OperationalError as exc:
                    self._close()
                    delay = db_backoff.next()
                    log.error("%s; retrying in %gs", self._db_message(exc), delay)
                    if once:
                        return EXIT_FAILURE
                    self._sleep(delay)
                    continue
                db_backoff.reset()
                schema_backoff.reset()
                try:
                    did = self._turn(conn)
                except psycopg.OperationalError as exc:
                    self._close()
                    delay = db_backoff.next()
                    log.error(
                        "%s; reconnecting in %gs", self._db_message(exc, "connection lost"), delay
                    )
                    if once:
                        return EXIT_FAILURE
                    self._sleep(delay)
                    continue
                if once and not did:
                    break
                if not did:
                    self._sleep(self.poll_seconds)
            if once and self._model_backoff.failures:
                code = EXIT_INCOMPLETE
        except _Aborted:
            log.info("model call interrupted by the stop signal; its claim was released")
        except KeyboardInterrupt:
            log.warning("stopped without finishing the current step (second signal)")
            code = EXIT_FAILURE
        finally:
            self._close()
            self._summary()
        return code

    # --- tur --------------------------------------------------------------------------------

    def _turn(self, conn: psycopg.Connection) -> bool:
        """`True`: bu turda bir iş bitti (sonraki tur beklemeden başlar). Geri bırakılan iş
        ilerleme sayılmaz: kilit ya da model beklenirken döngü boşa dönmez."""
        did = self._files(conn)
        self._group(conn)
        if self._stop or not self._model_ready():
            return did
        did |= self._fallback(conn)
        self._group(conn)
        did |= self._triage(conn)
        return did

    # --- dosyalar ---------------------------------------------------------------------------

    def _files(self, conn: psycopg.Connection) -> bool:
        did = False
        try:
            stale = self.inbox.stale_claims()
            scan = self.inbox.scan()
        except OSError as exc:
            self._notice_once("inbox", f"cannot read the inbox ({_os_error(exc)})")
            return False
        self._noticed.discard("inbox")
        for notice in scan.notices:
            log.warning("%s", notice.message)

        for path in stale:
            if self._stop:
                break
            claim = self._try_take(path)
            if claim is not None:
                did |= self._ingest(conn, claim)

        # Alınamayan aday (açık, kilitli) geri çekilmeyle atlanır; arkasındakiler beklemez.
        ready = {candidate.path for candidate in scan.ready}
        for gone in set(self._busy) - ready:
            del self._busy[gone]
            self._noticed.discard(f"busy:{gone}")
        taken = 0
        for candidate in scan.ready:
            if self._stop or taken >= self.files_per_turn:
                break
            failures, retry_at = self._busy.get(candidate.path, (0, 0.0))
            if time.monotonic() < retry_at:
                continue
            claim = self._try_take(candidate)
            if claim is None:
                self._file_busy(candidate, failures + 1)
                continue
            self._busy.pop(candidate.path, None)
            self._noticed.discard(f"busy:{candidate.path}")
            taken += 1
            did |= self._ingest(conn, claim)
        return did

    def _file_busy(self, candidate: Candidate, failures: int) -> None:
        delay = min(FILE_RETRY_BASE * 2 ** min(failures - 1, 30), FILE_RETRY_MAX)
        self._busy[candidate.path] = (failures, time.monotonic() + delay)
        if failures >= FILE_BUSY_NOTICE:
            self._notice_once(
                f"busy:{candidate.path}",
                f"file {candidate.shown}: could not be taken {failures} times in a row (still "
                "open in another program, or locked); other files go on, it is retried with "
                "growing pauses",
            )

    def _try_take(self, item: Path | Candidate) -> FileClaim | None:
        try:
            return self._take(item)
        except OSError as exc:
            self._notice_once(
                f"take:{_os_error(exc)}", f"inbox: could not take a file ({_os_error(exc)})"
            )
            return None

    def _take(self, item: Path | Candidate) -> FileClaim | None:
        if isinstance(item, Candidate):
            return self.inbox.claim(item)
        taken = self.inbox.reclaim(item)
        if isinstance(taken, Notice):
            self._notice_once(taken.key, taken.message)
            return None
        if taken is None:
            return None
        log.warning(
            "file %s: taken again after an unfinished load (attempt %d of %d)",
            taken.shown,
            taken.attempts,
            MAX_FILE_ATTEMPTS,
        )
        self.counts["files_taken_over"] += 1
        if taken.source_id is None:
            where = self._move(self.inbox.release, taken)
            log.warning("file %s: folder has no source mapping; left at %s", taken.shown, where)
            return None
        if taken.attempts > MAX_FILE_ATTEMPTS:
            # İşçi bu dosyada her seferinde öldü ya da hata verdi: bir daha denenmez.
            self._file_failed(
                taken,
                f"loading did not finish in {MAX_FILE_ATTEMPTS} attempts (the worker stopped "
                "or failed each time, e.g. out of memory); not loaded",
            )
            return None
        return taken

    def _move(self, action: Callable[..., Path], claim: FileClaim, *args: str) -> str:
        """Dosyayı taşır; günlük için kökten göreli yeni yeri (ya da taşınamadığını) döner."""
        try:
            return self._relative(action(claim, *args))
        except OSError as exc:
            return f"{self._relative(claim.path)} (could not move it: {_os_error(exc)})"

    def _relative(self, path: Path) -> str:
        """Günlük için, kaçışlı."""
        try:
            return _shown(path.relative_to(self.inbox.root).as_posix())
        except ValueError:
            return _shown(path.as_posix())

    def _ingest(self, conn: psycopg.Connection, claim: FileClaim) -> bool:
        """`False`: dosya geri bırakıldı (ilerleme yok)."""
        assert claim.source_id is not None
        try:
            report = ingest_file(
                conn, claim.path, claim.source_id, self.adapters, limits=self.limits
            )
        except IngestError as exc:
            reason = exc.reason if exc.line is None else f"{exc.reason} (line {exc.line})"
            self._file_failed(claim, reason)
            return True
        except psycopg.OperationalError as exc:
            # Bağlantı koptu ya da kilit beklemesi doldu: dosya geri bırakılır (alım
            # idempotenttir; commit sırasında koptuysa bile yeniden yükleme çoğaltmaz).
            self._file_release(claim, self._db_message(exc))
            if _broken(conn):
                raise
            return False
        except psycopg.Error as exc:
            self._file_failed(claim, f"database rejected the file ({type(exc).__name__})")
            return True
        except Exception as exc:
            # Programlama hatası ya da `MemoryError`: işçi çökmez, deneme sayılır.
            self._file_error(conn, claim, exc)
            return True
        except BaseException:
            self._file_release(claim, "worker is stopping")
            raise
        else:
            self.counts["files_done"] += 1
            self.counts["records_new"] += report.new
            self.counts["records_quarantined"] += len(report.quarantined)
            if report.new:
                self._dirty = True
            where = self._move(self.inbox.done, claim)
            log.info(
                "file %s (source %s): read=%d new=%d duplicate=%d signals=%d quarantined=%d; "
                "moved to %s",
                claim.shown,
                claim.source_id,
                report.read,
                report.new,
                report.duplicate,
                report.signals,
                len(report.quarantined),
                where,
            )
            return True

    def _file_failed(self, claim: FileClaim, reason: str) -> None:
        self.counts["files_failed"] += 1
        where = self._move(self.inbox.fail, claim, reason)
        log.warning("file %s: not loaded (%s); moved to %s", claim.shown, _one_line(reason), where)

    def _file_error(self, conn: psycopg.Connection, claim: FileClaim, exc: Exception) -> None:
        """Beklenmeyen hata: dosya sahiplenme klasöründe kalır ve sonraki turda yeniden alınır
        (deneme sayılır); son denemeyse `_failed`'e gider."""
        self.counts["files_errors"] += 1
        label = f"unexpected error {type(exc).__name__}{_where(exc)}"
        # Bağlantı bozuksa sonraki tur yeniden bağlanır.
        with suppress(psycopg.Error):
            self._rollback(conn)
        if claim.attempts >= MAX_FILE_ATTEMPTS:
            self._file_failed(claim, f"{label}; gave up after {claim.attempts} attempts")
            return
        where = self._move(self.inbox.postpone, claim)
        log.error(
            "file %s: not loaded (%s); attempt %d of %d, it will be taken again; left at %s",
            claim.shown,
            label,
            claim.attempts,
            MAX_FILE_ATTEMPTS,
            where,
        )

    def _file_release(self, claim: FileClaim, reason: str) -> None:
        self.counts["files_released"] += 1
        where = self._move(self.inbox.release, claim)
        log.warning("file %s: not loaded now (%s); left at %s", claim.shown, reason, where)

    # --- gruplama ---------------------------------------------------------------------------

    def _group(self, conn: psycopg.Connection) -> None:
        if not self._dirty:
            return
        try:
            report = group_signals(conn)
        except psycopg.OperationalError as exc:
            if _broken(conn):
                raise
            # Başka bir işçi ya da elle komut grupluyor: sonraki turda yeniden.
            log.info("grouping postponed (%s)", self._db_message(exc))
            return
        self._dirty = False
        self.counts["groupings"] += 1
        if report.new or report.updated or report.removed:
            log.info(
                "grouping: signals=%d incidents=%d new=%d updated=%d removed=%d needs_triage=%d",
                report.signals,
                report.incidents,
                report.new,
                report.updated,
                report.removed,
                report.needs_triage,
            )

    # --- LLM yedeği -------------------------------------------------------------------------

    def _fallback(self, conn: psycopg.Connection) -> bool:
        did = False
        for _ in range(self.model_items_per_turn):
            if self._stop or not self._model_ready():
                break
            claims = claim_quarantine(
                conn, worker=self.name, lease=self.lease, limit=1, content_chars=SCAN_CHARS
            )
            if not claims:
                break
            progress, go_on = self._fallback_one(conn, claims[0])
            did |= progress
            if not go_on:
                break
        return did

    def _fallback_one(self, conn: psycopg.Connection, claim: QuarantineClaim) -> tuple[bool, bool]:
        """Tek kayıt: (iş bitti mi (bırakılmadı), bu turda model işi sürsün mü)."""
        shown = f"raw {claim.record.raw_id[:12]}"
        try:
            outcome = process_record(
                conn, claim.record, self.llm, entities=self.entities, complete_fn=self._call_model
            )
        except LLMError as exc:
            self._release(conn, release_quarantine_claim, claim)
            self._model_unavailable(exc)
            return False, False
        except psycopg.OperationalError as exc:
            self._release(conn, release_quarantine_claim, claim)
            if _broken(conn):
                raise
            log.info("%s: postponed (%s)", shown, self._db_message(exc))
            return False, False
        except psycopg.Error as exc:
            self._rollback(conn)
            self._finish_fail(conn, fail_quarantine_claim, claim, shown, type(exc).__name__)
            return True, True
        except Exception as exc:
            self._unexpected(conn, fail_quarantine_claim, claim, shown, exc)
            return True, True
        except BaseException:
            # Durdurma, ikinci sinyal, çıkış: işin kusuru değil, deneme sayılmaz.
            self._release(conn, release_quarantine_claim, claim)
            raise
        self.counts[f"fallback_{outcome.status}"] += 1
        self._model_answered(outcome.status == "skipped", outcome.attempts)
        status = outcome.status
        if status in ("resolved", "already_resolved"):
            self._dirty = True
            try:
                kept = complete_quarantine_claim(conn, claim)
            except ValueError:
                # Yazma "çözüldü" dedi ama satır çözülmemiş: bitmiş sayılmaz.
                self._finish_fail(conn, fail_quarantine_claim, claim, shown, "not_resolved")
                return True, True
            log.info("%s: %s%s%s", shown, status, _usage(outcome), _lost(kept))
        elif status == "unreadable":
            result = fail_quarantine_claim(
                conn, claim, error=f"unreadable {outcome.detail}", permanent=True
            )
            log.info(
                "%s: unreadable (%s), not sent to the model%s",
                shown,
                outcome.detail,
                _fail_text(result),
            )
        else:
            label = outcome.detail if outcome.detail else status
            if status == "unstorable":
                label = f"unstorable {outcome.detail}"
            self._finish_fail(
                conn, fail_quarantine_claim, claim, shown, label, extra=_usage(outcome)
            )
        return True, self._model_ready()

    # --- triyaj -----------------------------------------------------------------------------

    def _triage(self, conn: psycopg.Connection) -> bool:
        did = False
        for _ in range(self.model_items_per_turn):
            if self._stop or not self._model_ready():
                break
            claims = claim_incidents(conn, worker=self.name, lease=self.lease, limit=1)
            if not claims:
                break
            progress, go_on = self._triage_one(conn, claims[0])
            did |= progress
            if not go_on:
                break
        return did

    def _triage_one(self, conn: psycopg.Connection, claim: IncidentClaim) -> tuple[bool, bool]:
        """Tek olay: (iş bitti mi (bırakılmadı), bu turda model işi sürsün mü)."""
        shown = f"incident {claim.incident.id[:12]}"
        try:
            outcomes = list(
                triage_incidents(
                    conn,
                    [claim.incident],
                    self.router,
                    self.llm,
                    rules=self.rules,
                    complete_fn=self._call_model,
                    urgent_note=self.urgent_note,
                )
            )
        except (LLMError, TriageStoppedError) as exc:
            self._release(conn, release_incident_claim, claim)
            self._model_unavailable(exc)
            return False, False
        except psycopg.OperationalError as exc:
            self._release(conn, release_incident_claim, claim)
            if _broken(conn):
                raise
            log.info("%s: postponed (%s)", shown, self._db_message(exc))
            return False, False
        except psycopg.Error as exc:
            self._rollback(conn)
            self._finish_fail(conn, fail_incident_claim, claim, shown, type(exc).__name__)
            return True, True
        except Exception as exc:
            self._unexpected(conn, fail_incident_claim, claim, shown, exc)
            return True, True
        except BaseException:
            # Durdurma, ikinci sinyal, çıkış: işin kusuru değil, deneme sayılmaz.
            self._release(conn, release_incident_claim, claim)
            raise
        if not outcomes:
            # Olayın sinyali kalmamış: yapılacak bir şey yok.
            kept = complete_incident_claim(conn, claim)
            self.counts["triage_empty"] += 1
            log.info("%s: no signals left, nothing to triage%s", shown, _lost(kept))
            return True, True
        outcome = outcomes[0]
        if isinstance(outcome, Skipped):
            self.counts["triage_skipped"] += 1
            self._model_answered(True, 0)
            self._finish_fail(conn, fail_incident_claim, claim, shown, outcome.error)
            return True, self._model_ready()
        assert isinstance(outcome, Outcome)
        result = outcome.result
        self.counts[f"triage_{result.status}"] += 1
        self._model_answered(False, result.attempts)
        kept = complete_incident_claim(conn, claim)
        text = f"{result.status}"
        if result.escalation_reason:
            text += f" ({result.escalation_reason})"
        log.info(
            "%s: %s priority=%s source=%s evidence=%s pack=%s runbook=%s result id %s%s%s",
            shown,
            text,
            result.priority or "-",
            result.priority_source or "-",
            result.urgency_evidence or "-",
            result.pack or "-",
            result.runbook_id or "-",
            outcome.saved.result_id,
            "" if outcome.saved.triage_closed else "; still pending (signals changed)",
            _lost(kept),
        )
        return True, True

    # --- model ------------------------------------------------------------------------------

    def _call_model(self, *args: object, **kwargs: object) -> Completion:
        """Model çağrısı; durdurma sinyali bunu (yalnız bunu) keser."""
        if self._stop:
            raise _Aborted
        self._in_model_call = True
        try:
            return self._complete(*args, **kwargs)
        finally:
            self._in_model_call = False

    def _model_ready(self) -> bool:
        return time.monotonic() >= self._model_retry_at

    def _model_unavailable(self, exc: BaseException | str) -> None:
        delay = self._model_backoff.next()
        if self._once:
            # Tek koşu beklemez: bu koşuda model işi bırakılır.
            self._model_retry_at = float("inf")
        else:
            self._model_retry_at = time.monotonic() + delay
        self._request_errors = 0
        self.counts["model_unavailable"] += 1
        label = exc if isinstance(exc, str) else _llm_label(exc)
        log.warning(
            "model not available (%s); model work paused for %gs, files and grouping continue",
            label,
            delay,
        )

    def _model_answered(self, request_error: bool, attempts: int) -> None:
        if request_error:
            self._request_errors += 1
            if self._request_errors >= MAX_REQUEST_ERRORS:
                self._model_unavailable(f"{MAX_REQUEST_ERRORS} request errors in a row")
            return
        if attempts:
            self._request_errors = 0
            if self._model_backoff.failures:
                log.info("model is answering again")
            self._model_backoff.reset()

    # --- sahiplenme yardımcıları --------------------------------------------------------

    def _finish_fail(
        self,
        conn: psycopg.Connection,
        fail: Callable[..., object],
        claim: QuarantineClaim | IncidentClaim,
        shown: str,
        error: str,
        *,
        extra: str = "",
    ) -> None:
        result = fail(conn, claim, error=error)
        log.info("%s: not done (%s)%s%s", shown, error, extra, _fail_text(result))

    def _unexpected(
        self,
        conn: psycopg.Connection,
        fail: Callable[..., object],
        claim: QuarantineClaim | IncidentClaim,
        shown: str,
        exc: Exception,
    ) -> None:
        """Beklenmeyen hata: iş türün adıyla başarısız yazılır (deneme sayılır), döngü sürer.
        Hata metni yazılmaz (kayıt içeriği taşıyabilir); yalnız türü ve yeri."""
        self.counts["unexpected_errors"] += 1
        label = type(exc).__name__
        log.error("%s: unexpected error %s%s", shown, label, _where(exc))
        self._rollback(conn)
        self._finish_fail(conn, fail, claim, shown, label)

    def _release(
        self,
        conn: psycopg.Connection,
        release: Callable[[psycopg.Connection, object], bool],
        claim: QuarantineClaim | IncidentClaim,
    ) -> None:
        """İşi deneme saymadan bırakır; veritabanına ulaşılamazsa süre dolunca kendiliğinden
        başkasına geçer."""
        try:
            self._rollback(conn)
            release(conn, claim)
        except psycopg.Error as exc:
            log.warning(
                "claim not released (%s); it expires at %s",
                self._db_message(exc),
                claim.lease_until.isoformat(timespec="seconds"),
            )

    def _rollback(self, conn: psycopg.Connection) -> None:
        if not conn.closed and conn.info.transaction_status != TransactionStatus.IDLE:
            conn.rollback()

    # --- bağlantı ---------------------------------------------------------------------------

    def _connection(self) -> psycopg.Connection:
        conn = self._conn
        if conn is not None and not _broken(conn):
            return conn
        self._close()
        conn = self._connect_fn()
        try:
            with conn.transaction():
                conn.execute(
                    "SELECT set_config('lock_timeout', %s, false)", (str(SESSION_LOCK_TIMEOUT_MS),)
                )
            ensure_current(conn)
        except BaseException:
            conn.close()
            raise
        if self.counts["connections"]:
            log.info("database connection restored")
        self.counts["connections"] += 1
        self._conn = conn
        return conn

    def _connect_default(self) -> psycopg.Connection:
        options = {}
        if "connect_timeout" not in conninfo_to_dict(self.settings.database_url):
            options["connect_timeout"] = CONNECT_TIMEOUT_SECONDS
        return psycopg.connect(self.settings.database_url, **options)

    def _close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            finally:
                self._conn = None

    def _db_message(self, exc: psycopg.Error, prefix: str = "database error") -> str:
        # Yalnız ana mesaj: DETAIL/CONTEXT satır içeriği taşıyabilir; parola gizlenir.
        diag = getattr(exc, "diag", None)
        primary = diag.message_primary if diag is not None else None
        message = primary or str(exc).strip() or type(exc).__name__
        password = conninfo_to_dict(self.settings.database_url).get("password")
        if password:
            message = message.replace(str(password), "****")
        message = " ".join(message.split())
        return f"{prefix} ({self.settings.database_label}): {type(exc).__name__}: {message}"

    # --- diğer ------------------------------------------------------------------------------

    def _on_signal(self, signum: int, frame: FrameType | None) -> None:
        if self._stop:
            raise KeyboardInterrupt
        self.request_stop(f"signal {signal.Signals(signum).name} received")
        if self._in_model_call:
            raise _Aborted

    def _sleep(self, seconds: float) -> None:
        # Kısa dilimler: Windows'ta da sinyal beklemeden işlenir.
        end = time.monotonic() + seconds
        while not self._stop:
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, SLEEP_SLICE))

    def _notice_once(self, key: str, message: str) -> None:
        if key not in self._noticed:
            self._noticed.add(key)
            log.warning("%s", message)

    def _summary(self) -> None:
        shown = " ".join(f"{k}={v}" for k, v in sorted(self.counts.items()) if k != "connections")
        log.info("worker %s stopped; %s", self.name, shown or "nothing was processed")


def _broken(conn: psycopg.Connection) -> bool:
    """Bağlantı yeniden kurulmalı mı. Kopan bağlantı her zaman `broken` işaretlenmez (ör.
    pipeline sırasında kesilince geri alma da başarısız olur, işlem açık görünür)."""
    if conn.closed or conn.broken:
        return True
    status = conn.info.transaction_status
    if status == TransactionStatus.IDLE:
        return False
    if status in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
        try:
            conn.rollback()
        except psycopg.Error:
            return True
        return conn.info.transaction_status != TransactionStatus.IDLE
    return True


def _llm_label(exc: BaseException) -> str:
    label = type(exc).__name__
    if isinstance(exc, LLMHTTPError):
        label += f" {exc.status_code}"
    return label


def _os_error(exc: OSError) -> str:
    return _shown(f"{type(exc).__name__}: {exc.strerror or 'error'}")


def _where(exc: BaseException) -> str:
    """Hatanın çıktığı yer (`dosya.py:satır`, işlev); hata metni ve değişkenler yazılmaz."""
    frames = traceback.extract_tb(exc.__traceback__)
    if not frames:
        return ""
    last = frames[-1]
    return f" at {Path(last.filename).name}:{last.lineno} in {last.name}"


def _usage(outcome: FallbackOutcome) -> str:
    if not outcome.attempts:
        return ""
    duration = "-" if outcome.duration_seconds is None else f"{outcome.duration_seconds:.2f}s"
    return f" (attempts={outcome.attempts} duration={duration})"


def _lost(kept: bool) -> str:
    return "" if kept else "; claim had already expired and moved on"


def _fail_text(result: object) -> str:
    if result == "gave_up":
        return (
            "; gave up, no more automatic retries "
            "('cribrum reprocess --llm' or 'cribrum triage' can retry by hand)"
        )
    if result == "retry":
        return "; will retry later"
    return "; claim had already expired and moved on"
