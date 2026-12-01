"""Giriş klasörü: dosyanın alınması, sahiplenilmesi ve işlendikten sonra taşınması.

Yerleşim (kök varsayılan `data/raw/inbox/<ortam>`, git dışı)::

    <kök>/<klasör>/<dosya>                          bırakılan dosya (klasör adı eşlemede)
    <kök>/_processing/<klasör>/<sahiplenme>/<dosya> işlenmekte
    <kök>/_done/<klasör>/<dosya>                    işlendi (yüklendi)
    <kök>/_failed/<klasör>/<dosya>                  yüklenemedi
    <kök>/_failed/<klasör>/<dosya>.error.txt        nedeni (kayıt içeriği yazılmaz)

Kurallar:
- Klasör adı -> kaynak kimliği eşlemesi küçük bir TOML dosyasındadır (`load_source_map`).
- Eşlemesi olmayan alt klasördeki ve köke bırakılan dosyalar YERİNDE KALIR, işlenmez; her
  biri için bir kez uyarı verilir (sessiz yutma yok, yanlış kaynak kimliği de tahmin
  edilmez). Eşleme eklenip işçi yeniden başlatılınca alınır.
- `.` ya da `~` ile başlayan, `~` ile biten, geçici uzantılı (`.tmp`, `.part`...) ve
  Windows'ta gizli dosyalar sessizce atlanır: yazımı süren dosyanın olağan adlarıdır.
- Yarım yazılmış dosya alınmaz: dosya en son `settle_seconds` önce değişmiş olmalıdır.
  Windows'ta yazan programın açık tuttuğu dosya taşınamaz, sonraki turda yeniden denenir.
  Güvenli yazım: önce geçici adla yazıp sonra asıl ada çevirmek.
- Sahiplenme: önce `_processing/<klasör>/<ad>.claiming` kilit dosyası atomik oluşturulur
  (`O_EXCL`), sonra dosya `_processing` altında işçiye özgü bir klasöre taşınır ve kilit
  kalkar. Aynı dosyayı iki işçi alamaz (Windows'ta yalnız yeniden adlandırma yetmez; bkz.
  `_exclusive`).
- Dosyanın adı hiç değişmez: CSV kayıtlarının konumu (`ad:satır`) ham kaydın kimliğine girer.
- Hiçbir dosya silinmez ve hiçbir dosyanın üzerine yazılmaz. Hedefte aynı adlı dosya varsa
  dosya sahiplenme klasörüyle birlikte taşınır (`_done/<klasör>/<sahiplenme>/<dosya>`).
- İşçi ölürse sahiplenme klasörü `file_lease` süresinden sonra başka bir işçice yeniden
  sahiplenilir ve dosya yeniden yüklenir (alım idempotenttir: tekrar eden kayıt çoğalmaz).
  Süre, en büyük dosyanın yükleme süresinden uzun olmalıdır.
- Deneme sayısı sahiplenme klasörünün adındadır (`<işçi>.<rastgele>.t<n>`): her alma (ölen
  işçiden yeniden alma dahil) bir artırır. Sayaç dosya sisteminde durduğu için işçi
  öldürülse de (SIGKILL, bellek yetmedi) kaybolmaz; `MAX_FILE_ATTEMPTS`'i aşan dosya
  yüklenmeden `_failed`'e gider (karar işçinindir, `worker.loop`). Kaynak klasöre geri
  bırakma (`release`, dosyanın kusuru değil) sayacı sıfırlar.
- Bağlantı izlenmez: kök, kaynak klasörler, `_processing`, `_done`, `_failed` (ve altlarındaki
  klasör) ve dosyalar sembolik bağlantı ya da Windows bağlantı noktası (junction, reparse
  point) olamaz. Kaynak klasördeki bağlantı yerinde kalır ve bir kez uyarılır; işçinin kendi
  klasörlerinden biri bağlantıysa `LinkedPathError` (bir `OSError`) verilir ve işlem yapılmaz.
- Günlüğe ve `.error.txt` notuna giden dosya adlarında denetim ve görünmez karakterler
  kaçışlıdır (`\\n`, `\\u202e`...).
"""

from __future__ import annotations

import errno
import logging
import os
import re
import stat
import time
import tomllib
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path

from pydantic import ValidationError

from cribrum.core.schema import RawRecord
from cribrum.ingest.split import is_link

PROCESSING = "_processing"
DONE = "_done"
FAILED = "_failed"
ERROR_SUFFIX = ".error.txt"
# Sahiplenme sırasındaki kısa kilit dosyaları (`_processing/<klasör>/` içinde).
FILE_LOCK_SUFFIX = ".claiming"
DIR_LOCK_SUFFIX = ".taking"
LOCK_STALE_SECONDS = 60.0
DEFAULT_FILE_LEASE = timedelta(minutes=30)
# Bir dosya en çok bu kadar kez alınır (yükleme yarıda kaldıysa ya da beklenmeyen hata).
MAX_FILE_ATTEMPTS = 3
FOLDER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_ATTEMPTS = re.compile(r"\.t([0-9]{1,6})")
TEMP_SUFFIXES = (
    ".tmp",
    ".temp",
    ".part",
    ".partial",
    ".crdownload",
    ".download",
    ".swp",
    ".lock",
)
IGNORED_NAMES = frozenset({"desktop.ini", "thumbs.db"})

log = logging.getLogger("cribrum.worker")


def load_source_map(path: Path | None = None) -> dict[str, str]:
    """Klasör adı -> kaynak kimliği; yol yoksa paketteki dosya. Geçersizse `ValueError`."""
    where = "packaged inbox_sources.toml" if path is None else path.as_posix()
    try:
        if path is None:
            data = files("cribrum.resources").joinpath("inbox_sources.toml").read_bytes()
        else:
            data = path.read_bytes()
        parsed = tomllib.loads(data.decode("utf-8"))
    except FileNotFoundError:
        raise ValueError(f"inbox source map not found: {where}") from None
    except OSError as exc:
        raise ValueError(
            f"cannot read inbox source map {where}: {exc.strerror or type(exc).__name__}"
        ) from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"invalid inbox source map {where}: {exc}") from None

    extra = sorted(set(parsed) - {"sources"})
    sources = parsed.get("sources")
    if extra or not isinstance(sources, dict) or not sources:
        raise ValueError(
            f"invalid inbox source map {where}: expected only a non-empty [sources] table"
        )
    result: dict[str, str] = {}
    seen: dict[str, str] = {}
    for folder, source_id in sources.items():
        if not FOLDER_NAME.fullmatch(folder):
            raise ValueError(
                f"invalid inbox source map {where}: folder name {folder!r} must start with a "
                "letter or digit and use only ASCII letters, digits, '.', '-', '_' "
                "(at most 64 characters)"
            )
        other = seen.setdefault(folder.lower(), folder)
        if other != folder:
            raise ValueError(
                f"invalid inbox source map {where}: folder names {other!r} and {folder!r} "
                "differ only in case"
            )
        if not isinstance(source_id, str):
            raise ValueError(
                f"invalid inbox source map {where}: the source id of {folder!r} must be text "
                "(quote folder names that contain '.')"
            )
        try:
            record = RawRecord(source_id=source_id, content="", received_at=datetime.now(UTC))
        except ValidationError:
            raise ValueError(
                f"invalid inbox source map {where}: source id of {folder!r} must be valid text "
                "of 1 to 200 characters"
            ) from None
        result[folder] = record.source_id
    return result


@dataclass(frozen=True)
class Candidate:
    """Alınmaya hazır dosya (henüz sahiplenilmedi)."""

    folder: str
    source_id: str
    path: Path
    mtime: float

    @property
    def shown(self) -> str:
        """Günlük için, kaçışlı."""
        return _shown(f"{self.folder}/{self.path.name}")


@dataclass(frozen=True)
class FileClaim:
    """Sahiplenilmiş dosya: `path` sahiplenme klasörünün (`dir`) içindedir. `attempts`: bu
    alma dahil, dosyanın kaç kez alındığı (`MAX_FILE_ATTEMPTS`)."""

    folder: str
    source_id: str | None
    path: Path
    dir: Path
    attempts: int = 1

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def shown(self) -> str:
        """Günlük ve not için, kaçışlı."""
        return _shown(f"{self.folder}/{self.path.name}")


class LinkedPathError(OSError):
    """İşçinin klasörlerinden biri bağlantı ya da klasör değil: izlenmez, işlem yapılmaz."""

    def __init__(self, shown: str, problem: str = "is a link or junction") -> None:
        super().__init__(errno.ELOOP, f"inbox path {_shown(shown)} {problem}; not followed")


@dataclass(frozen=True)
class Notice:
    """Bir kez yazılacak uyarı."""

    key: str
    message: str


@dataclass(frozen=True)
class Scan:
    ready: list[Candidate]
    # Henüz yazımı bitmemiş sayılan dosyalar.
    unsettled: int
    # Bu taramada ilk kez görülen sorunlar (eşlemesiz klasör, kökteki dosya...).
    notices: list[Notice] = field(default_factory=list)


class Inbox:
    def __init__(
        self,
        root: Path,
        sources: dict[str, str],
        *,
        worker: str,
        settle_seconds: float,
        file_lease: timedelta = DEFAULT_FILE_LEASE,
    ) -> None:
        if not FOLDER_NAME.fullmatch(worker):
            raise ValueError("worker name must be a valid folder name")
        self.root = root
        self.sources = dict(sources)
        self.worker = worker
        self.settle_seconds = settle_seconds
        self.file_lease = file_lease
        self._noticed: set[str] = set()

    @property
    def processing(self) -> Path:
        return self.root / PROCESSING

    def prepare(self) -> None:
        """Kökü, işçi klasörlerini ve eşlemedeki kaynak klasörlerini oluşturur (varsa dokunmaz).
        Kök ya da işçi klasörlerinden biri bağlantıysa ya da klasör değilse `LinkedPathError`;
        bağlantı olan kaynak klasörü taramada bildirilir ve okunmaz."""
        self.root.mkdir(parents=True, exist_ok=True)
        for name in (PROCESSING, DONE, FAILED):
            self._dir(name)
        for folder in self.sources:
            with suppress(FileExistsError):
                (self.root / folder).mkdir()

    def _dir(self, *parts: str) -> Path:
        """Kökün altındaki klasör; yoksa oluşturulur. Kök ve yoldaki her klasör bağlantı
        olmamalıdır (yoksa `LinkedPathError`, hiçbir şey taşınmaz)."""
        path = self.root
        _check_dir(path, "(root)")
        for number, part in enumerate(parts, start=1):
            path = path / part
            with suppress(FileExistsError):
                path.mkdir()
            _check_dir(path, "/".join(parts[:number]))
        return path

    # --- tarama ------------------------------------------------------------------------

    def scan(self, now: float | None = None) -> Scan:
        """Alınmaya hazır dosyalar, en eski değişen önce. Kök bağlantıysa `LinkedPathError`."""
        now = time.time() if now is None else now
        ready: list[Candidate] = []
        unsettled = 0
        problems: dict[str, str] = {}
        _check_dir(self.root, "(root)")
        for entry in _entries(self.root):
            try:
                linked = _entry_is_link(entry)
            except FileNotFoundError:
                continue
            if linked:
                problems[f"link:{entry.name}"] = (
                    f"inbox entry {_shown(entry.name)} is a link or junction; links are not "
                    "followed and it stays in place"
                )
            elif entry.is_dir(follow_symlinks=False):
                if entry.name.startswith("_"):
                    continue
                source_id = self.sources.get(entry.name)
                try:
                    inner = list(_entries(Path(entry.path)))
                except FileNotFoundError:
                    continue
                if source_id is None:
                    if inner:
                        problems[f"folder:{entry.name}"] = (
                            f"inbox folder {_shown(entry.name)}/ has no source mapping; its "
                            f"{len(inner)} entry(ies) stay in place (add it to the source map "
                            "and restart the worker)"
                        )
                    continue
                for item in inner:
                    shown = f"{entry.name}/{item.name}"
                    try:
                        regular = not _entry_is_link(item) and item.is_file(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if not regular:
                        problems[f"nested:{shown}"] = (
                            f"inbox entry {_shown(shown)} is not a regular file; "
                            "subfolders and links are not read"
                        )
                        continue
                    try:
                        mtime = item.stat(follow_symlinks=False).st_mtime
                    except FileNotFoundError:
                        # Arada başka bir işçi aldı.
                        continue
                    if now - mtime < self.settle_seconds:
                        unsettled += 1
                        continue
                    ready.append(Candidate(entry.name, source_id, Path(item.path), mtime))
            else:
                problems[f"root:{entry.name}"] = (
                    f"file {_shown(entry.name)} is in the inbox root and stays in place; "
                    "put it in a source folder"
                )
        notices = [Notice(k, m) for k, m in problems.items() if k not in self._noticed]
        # Kaybolan sorun yeniden belirirse yeniden uyarılır.
        self._noticed = set(problems)
        ready.sort(key=lambda c: (c.mtime, c.folder, c.path.name))
        return Scan(ready=ready, unsettled=unsettled, notices=notices)

    # --- sahiplenme ----------------------------------------------------------------------

    def claim(self, candidate: Candidate) -> FileClaim | None:
        """Dosyayı sahiplenir; başka işçi aldıysa ya da dosya hâlâ açıksa `None`."""
        folder_dir = self._dir(PROCESSING, candidate.folder)
        with _exclusive(folder_dir / f"{candidate.path.name}{FILE_LOCK_SUFFIX}") as mine:
            if not mine:
                return None
            claim_dir = folder_dir / self._claim_name(1)
            claim_dir.mkdir()
            target = claim_dir / candidate.path.name
            try:
                os.rename(candidate.path, target)
            except (FileNotFoundError, PermissionError):
                # Başka işçi aldı, ya da (Windows) yazan program dosyayı hâlâ açık tutuyor.
                claim_dir.rmdir()
                return None
            except OSError:
                claim_dir.rmdir()
                raise
        os.utime(claim_dir)
        return FileClaim(candidate.folder, candidate.source_id, target, claim_dir)

    def stale_claims(self, now: float | None = None) -> list[Path]:
        """Süresi dolmuş (sahibi ölmüş sayılan) sahiplenme klasörleri, en eski önce. Bağlantı
        olan klasörler atlanır (`reclaim` dokunmaz)."""
        now = time.time() if now is None else now
        _check_dir(self.root, "(root)")
        _check_dir(self.processing, PROCESSING)
        found: list[tuple[float, Path]] = []
        for folder in _entries(self.processing):
            try:
                if _entry_is_link(folder) or not folder.is_dir(follow_symlinks=False):
                    continue
            except FileNotFoundError:
                continue
            for claim_dir in _entries(Path(folder.path), hidden=True):
                try:
                    if _entry_is_link(claim_dir) or not claim_dir.is_dir(follow_symlinks=False):
                        continue
                    mtime = claim_dir.stat(follow_symlinks=False).st_mtime
                except FileNotFoundError:
                    continue
                if now - mtime >= self.file_lease.total_seconds():
                    found.append((mtime, Path(claim_dir.path)))
        found.sort()
        return [path for _, path in found]

    def reclaim(self, stale_dir: Path) -> FileClaim | Notice | None:
        """Süresi dolmuş sahiplenmeyi bu işçiye alır (deneme sayısı bir artar). `None`:
        başkası aldı ya da boştu; `Notice`: içinde tek normal dosya yok, dokunulmadı."""
        attempts = claim_attempts(stale_dir.name) + 1
        folder = stale_dir.parent.name
        self._dir(PROCESSING, folder)
        new_dir = stale_dir.parent / self._claim_name(attempts)
        with _exclusive(stale_dir.parent / f"{stale_dir.name}{DIR_LOCK_SUFFIX}") as mine:
            if not mine:
                return None
            try:
                if is_link(os.lstat(stale_dir)):
                    raise LinkedPathError(f"{PROCESSING}/{folder}/{stale_dir.name}")
                os.rename(stale_dir, new_dir)
            except (FileNotFoundError, PermissionError):
                return None
        os.utime(new_dir)
        inside = sorted(new_dir.iterdir())
        if not inside:
            new_dir.rmdir()
            return None
        if len(inside) != 1 or not _regular_file(inside[0]):
            shown = f"{PROCESSING}/{folder}/{new_dir.name}"
            return Notice(
                f"claim:{shown}",
                f"claim folder {_shown(shown)} does not hold exactly one regular file; "
                "left in place",
            )
        return FileClaim(folder, self.sources.get(folder), inside[0], new_dir, attempts)

    def postpone(self, claim: FileClaim) -> Path:
        """Dosyayı sahiplenme klasöründe bırakır ve süresini doldurur: sonraki turda herhangi
        bir işçi yeniden alır ve bu, deneme sayılır (beklenmeyen hata sonrası)."""
        os.utime(claim.dir, (0, 0))
        return claim.path

    # --- sonuç ------------------------------------------------------------------------

    def done(self, claim: FileClaim) -> Path:
        """Yüklenen dosyayı `_done` altına taşır; yeni yolunu döndürür."""
        return self._finish(claim, self._dir(DONE, claim.folder))

    def fail(self, claim: FileClaim, reason: str) -> Path:
        """Yüklenemeyen dosyayı `_failed` altına, nedeniyle birlikte taşır."""
        target_dir = self._dir(FAILED, claim.folder)
        note_text = (
            f"file: {claim.shown}\n"
            f"source_id: {claim.source_id or '-'}\n"
            f"worker: {self.worker}\n"
            f"failed_at: {datetime.now(UTC).isoformat(timespec='seconds')}\n"
            f"reason: {_one_line(reason)}\n"
        )
        note = target_dir / f"{claim.name}{ERROR_SUFFIX}"
        if _create(note, note_text):
            target = target_dir / claim.name
            if _move_no_replace(claim.path, target):
                _remove_empty(claim.dir)
                return target
            # Az önce bu işçinin yazdığı not; dosya taşınamadığı için geri alınır.
            note.unlink()
        _create(claim.dir / f"{claim.name}{ERROR_SUFFIX}", note_text)
        moved = target_dir / claim.dir.name
        os.rename(claim.dir, moved)
        return moved / claim.name

    def release(self, claim: FileClaim) -> Path:
        """Dosyayı işlemeden geri bırakır (veritabanı yok ya da işçi kapanıyor).

        Kaynak klasöre geri taşınır; orada aynı adlı yeni bir dosya varsa sahiplenme klasörü
        yerinde kalır ve süresi dolmuş sayılır (sonraki turda herhangi bir işçi alır)."""
        folder_dir = self._dir(claim.folder)
        target = folder_dir / claim.name
        if _move_no_replace(claim.path, target):
            _remove_empty(claim.dir)
            return target
        os.utime(claim.dir, (0, 0))
        return claim.path

    def _finish(self, claim: FileClaim, target_dir: Path) -> Path:
        target = target_dir / claim.name
        if _move_no_replace(claim.path, target):
            _remove_empty(claim.dir)
            return target
        # Aynı adlı dosya zaten var: üzerine yazılmaz, ad da değişmez.
        moved = target_dir / claim.dir.name
        os.rename(claim.dir, moved)
        return moved / claim.name

    def _claim_name(self, attempts: int) -> str:
        return f"{self.worker}.{uuid.uuid4().hex[:12]}.t{attempts}"


def claim_attempts(name: str) -> int:
    """Sahiplenme klasörü adındaki deneme sayısı; eski biçimde (sayısız) 1."""
    found = _ATTEMPTS.search(name)
    return int(found.group(1)) if found and found.end() == len(name) else 1


def _check_dir(path: Path, shown: str) -> None:
    """Bağlantı değil, gerçek bir klasör olmalı; değilse `LinkedPathError`."""
    info = os.lstat(path)
    if is_link(info):
        raise LinkedPathError(shown)
    if not stat.S_ISDIR(info.st_mode):
        raise LinkedPathError(shown, "is not a folder")


def _entry_is_link(entry: os.DirEntry[str]) -> bool:
    return entry.is_symlink() or is_link(entry.stat(follow_symlinks=False))


def _regular_file(path: Path) -> bool:
    info = os.lstat(path)
    return stat.S_ISREG(info.st_mode) and not is_link(info)


@contextmanager
def _exclusive(lock: Path) -> Iterator[bool]:
    """Kısa süreli kilit dosyası (`O_EXCL` ile atomik oluşturma): `True` ise kilit bizde.

    Windows'ta yeniden adlandırma tutamak (handle) üzerinden yapılır: aynı dosyayı aynı anda
    adlandıran iki işçinin ikisi de "başarılı" olabilir, dosya ikincinin klasörüne gider
    (2026-12-01, iki işçi testinde görüldü). Kilit, adlandırmayı tek işçiye bırakır.
    Ölen işçinin bıraktığı kilit `LOCK_STALE_SECONDS` sonra kaldırılır."""
    try:
        handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        _clear_stale_lock(lock)
        yield False
        return
    except PermissionError:
        if os.name != "nt":
            raise
        # Windows: başka işçinin az önce kaldırdığı kilit henüz tam silinmedi ("delete
        # pending"); kilit hâlâ başkasında sayılır.
        yield False
        return
    os.close(handle)
    try:
        yield True
    finally:
        try:
            os.remove(lock)
        except FileNotFoundError:
            log.warning("claim lock %s was already gone", _shown(lock.as_posix()))


def _clear_stale_lock(lock: Path) -> None:
    try:
        age = time.time() - lock.stat().st_mtime
    except FileNotFoundError:
        return
    if age < LOCK_STALE_SECONDS:
        return
    try:
        os.remove(lock)
    except FileNotFoundError:
        return
    log.warning("removed a stale claim lock %s (its worker stopped)", _shown(lock.as_posix()))


def _entries(path: Path, *, hidden: bool = False) -> Iterator[os.DirEntry[str]]:
    with os.scandir(path) as found:
        entries = sorted(found, key=lambda e: e.name)
    for entry in entries:
        try:
            skip = not hidden and _skipped(entry)
        except FileNotFoundError:
            # Tarama ile bakış arasında başka bir işçi aldı.
            continue
        if not skip:
            yield entry


def _skipped(entry: os.DirEntry[str]) -> bool:
    """Geçici, gizli ya da sistem dosyası: sessizce atlanır."""
    name = entry.name
    lower = name.lower()
    if name.startswith((".", "~")) or name.endswith("~") or lower in IGNORED_NAMES:
        return True
    if lower.endswith(TEMP_SUFFIXES):
        return True
    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0))


def _move_no_replace(source: Path, target: Path) -> bool:
    """Dosyayı taşır; hedef varsa dokunmadan `False` döner (hiçbir şeyin üzerine yazmaz)."""
    if os.name == "nt":
        # Windows'ta yeniden adlandırma var olan hedefin üzerine yazmaz.
        try:
            os.rename(source, target)
        except FileExistsError:
            return False
        return True
    # POSIX'te `rename` üzerine yazar; bağ (link) ise hedef varsa hata verir. Kaynak sembolik
    # bağlantıysa bağlantının kendisi taşınır, gösterdiği dosyaya bağ kurulmaz.
    try:
        os.link(source, target, follow_symlinks=False)
    except FileExistsError:
        return False
    except (OSError, NotImplementedError):
        # Bağ desteklenmiyor (bazı paylaşılan klasörler): bak-sonra-taşı. Aynı anda aynı adı
        # taşıyan iki işçi arasında çok kısa bir yarış penceresi kalır.
        if os.path.lexists(target):
            return False
        os.rename(source, target)
        return True
    os.unlink(source)
    return True


def _create(path: Path, text: str) -> bool:
    """Dosyayı yalnız yoksa yazar."""
    try:
        with path.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except FileExistsError:
        return False
    return True


def _remove_empty(path: Path) -> None:
    """Boşalan sahiplenme klasörünü kaldırır; boş değilse dokunmaz ve uyarır."""
    try:
        path.rmdir()
    except OSError as exc:
        log.warning(
            "claim folder %s was not removed (%s); left in place",
            _shown(path.as_posix()),
            exc.strerror or type(exc).__name__,
        )


def _one_line(text: str) -> str:
    return _shown(" ".join(text.split()))


def _shown(text: str) -> str:
    """Denetim karakterleri kaçışlı (günlüğe ve nota ham gitmez)."""
    return "".join(
        char if char.isprintable() else char.encode("unicode_escape").decode("ascii")
        for char in text
    )
