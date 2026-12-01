"""`cribrum worker`: ayar hataları, tek koşu ve gerçek durdurma sinyali (alt süreç)."""

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import cribrum.__main__ as cli
from conftest import FIXTURES
from cribrum.config import Settings
from cribrum.llm import Completion, complete
from cribrum.worker import loop

APP_LOG = FIXTURES / "app_log" / "synthetic_app.jsonl"
HELPER = Path(__file__).with_name("worker_process.py")
OLD = time.time() - 3600
ENV_NAMES = (
    "CRIBRUM_ENV",
    "CRIBRUM_DATABASE_URL",
    "CRIBRUM_LLM_BASE_URL",
    "CRIBRUM_LLM_MODEL",
    "CRIBRUM_LLM_TIMEOUT_SECONDS",
    "CRIBRUM_INBOX_DIR",
    "CRIBRUM_INBOX_SOURCES",
    "CRIBRUM_WORKER_POLL_SECONDS",
    "CRIBRUM_INBOX_SETTLE_SECONDS",
)


@pytest.fixture(autouse=True)
def _environment(monkeypatch, tmp_path):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    sources = tmp_path / "sources.toml"
    sources.write_text('[sources]\napp = "synthetic-app_log"\n', "utf-8")
    monkeypatch.setenv("CRIBRUM_INBOX_DIR", str(tmp_path / "inbox"))
    monkeypatch.setenv("CRIBRUM_INBOX_SOURCES", str(sources))
    monkeypatch.setenv("CRIBRUM_INBOX_SETTLE_SECONDS", "0")

    def forbidden(*args, **kwargs):
        raise AssertionError("the real model must not be called")

    monkeypatch.setattr(loop, "complete", forbidden)


def _use_database(monkeypatch, url: str, data_dir: Path) -> None:
    settings = Settings(env="dev", data_dir=data_dir, database_url=url)
    monkeypatch.setattr(cli, "load_settings", lambda: settings)


def _drop(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (OLD, OLD))
    return path


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("CRIBRUM_WORKER_POLL_SECONDS", "0", "CRIBRUM_WORKER_POLL_SECONDS"),
        ("CRIBRUM_INBOX_DIR", "", "CRIBRUM_INBOX_DIR"),
        ("CRIBRUM_LLM_TIMEOUT_SECONDS", "-1", "CRIBRUM_LLM_TIMEOUT_SECONDS"),
        ("CRIBRUM_INBOX_SOURCES", "yok.toml", "inbox source map not found"),
    ],
)
def test_invalid_settings_exit_2(monkeypatch, tmp_path, capsys, name, value, message):
    _use_database(monkeypatch, "host=127.0.0.1 port=1 dbname=cribrum_test", tmp_path)
    monkeypatch.setenv(name, value)

    assert cli.main(["worker", "--once"]) == 2

    assert message in capsys.readouterr().err
    assert not (tmp_path / "inbox").exists()


def test_unknown_flag_exits_2(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["worker", "--forever"])
    assert exc.value.code == 2
    assert "unrecognized arguments: --forever" in capsys.readouterr().err


def test_once_through_the_command_line(db, db_url, monkeypatch, tmp_path, capsys):
    _use_database(monkeypatch, db_url, tmp_path)
    _drop(tmp_path / "inbox" / "app" / "a.jsonl", APP_LOG.read_text("utf-8"))
    calls = []

    def fake(settings, prompt, **kwargs):
        calls.append(1)
        answer = {"signals": ["S1"], "runbook_id": "SAAS-04"}
        props = kwargs["response_format"]["json_schema"]["schema"]["properties"]
        if "kinds" in props:
            answer["kinds"] = {a: "error" for a in props["kinds"]["properties"]}
        return Completion(json.dumps(answer), "stop", 10, 5, 0.01)

    monkeypatch.setattr(loop, "complete", fake)
    before = signal.getsignal(signal.SIGINT)

    code = cli.main(["worker", "--once"])

    out = capsys.readouterr().out
    assert code == 0
    assert (tmp_path / "inbox" / "_done" / "app" / "a.jsonl").exists()
    assert "INFO file app/a.jsonl (source synthetic-app_log): read=5 new=5" in out
    assert "moved to _done/app/a.jsonl" in out
    assert "Z INFO worker w-" in out
    assert calls
    # Sinyal işleyicileri geri kondu.
    assert signal.getsignal(signal.SIGINT) is before


def test_once_with_unreachable_model_exits_3(db, db_url, monkeypatch, tmp_path, capsys):
    _use_database(monkeypatch, db_url, tmp_path)
    # Gerçek istemci, kapalı bir porta: bağlantı reddedilir.
    monkeypatch.setattr(loop, "complete", complete)
    monkeypatch.setenv("CRIBRUM_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    _drop(tmp_path / "inbox" / "app" / "a.jsonl", APP_LOG.read_text("utf-8"))

    code = cli.main(["worker", "--once"])

    out = capsys.readouterr().out
    assert code == 3
    assert "model not available (LLMUnreachableError)" in out
    assert (tmp_path / "inbox" / "_done" / "app" / "a.jsonl").exists()


def _reader(process: subprocess.Popen) -> "queue.Queue[str]":
    lines: queue.Queue[str] = queue.Queue()

    def pump() -> None:
        for line in process.stdout:
            lines.put(line)

    threading.Thread(target=pump, daemon=True).start()
    return lines


def _expect(lines: "queue.Queue[str]", seen: list[str], text: str, timeout: float = 60) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            line = lines.get(timeout=0.2)
        except queue.Empty:
            continue
        seen.append(line)
        if text in line:
            return
    raise AssertionError(f"{text!r} not seen; output:\n{''.join(seen)}")


def test_real_stop_signal_in_a_separate_process(db, db_url, tmp_path):
    env = {
        **os.environ,
        "CRIBRUM_LLM_BASE_URL": "http://127.0.0.1:9/v1",
        "CRIBRUM_WORKER_POLL_SECONDS": "0.2",
        "PYTHONUNBUFFERED": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    options = {}
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    process = subprocess.Popen(
        [sys.executable, str(HELPER), db_url, str(tmp_path)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        **options,
    )
    seen: list[str] = []
    try:
        lines = _reader(process)
        _expect(lines, seen, "started")
        # İşçi açıkken bırakılan dosya alınır.
        _drop(tmp_path / "inbox" / "app" / "a.jsonl", APP_LOG.read_text("utf-8"))
        _expect(lines, seen, "moved to _done/app/a.jsonl")
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            process.send_signal(signal.SIGTERM)
        code = process.wait(30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    _expect(lines, seen, "stopped;", timeout=5)
    output = "".join(seen)
    assert code == 0, output
    name = "SIGBREAK" if os.name == "nt" else "SIGTERM"
    assert f"signal {name} received" in output
    assert "Traceback" not in output
