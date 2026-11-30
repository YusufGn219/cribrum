"""`cribrum llm check`: çıktı, çıkış kodları ve veritabanından bağımsızlık."""

import json

import httpx
import pytest
from test_client import body, fake_server, send_json

import cribrum.__main__ as cli


@pytest.fixture(autouse=True)
def _environment(monkeypatch):
    """Kabuğun ayarından bağımsız; veritabanı ayarı bilerek bozuktur ve okunmamalıdır."""
    for name in ("CRIBRUM_LLM_BASE_URL", "CRIBRUM_LLM_MODEL", "CRIBRUM_LLM_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CRIBRUM_ENV", "prod")
    monkeypatch.delenv("CRIBRUM_DATABASE_URL", raising=False)


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_check_prints_model_answer_duration_and_tokens(monkeypatch, capsys):
    requests = []

    def respond(handler):
        requests.append(handler.path)
        send_json(handler, body(content=" ready\n"))

    # Gövde sunucu iş parçacığında zaten okunup atılıyor; istek istemci tarafında yakalanır.
    sent = []
    original_post = httpx.Client.post

    def spy(client, url, **kwargs):
        sent.append(kwargs["json"])
        return original_post(client, url, **kwargs)

    monkeypatch.setattr(httpx.Client, "post", spy)

    with fake_server(respond) as url:
        monkeypatch.setenv("CRIBRUM_LLM_BASE_URL", url)
        monkeypatch.setenv("CRIBRUM_LLM_MODEL", "m/other")
        code, out, err = _run(capsys, "llm", "check")

    assert (code, err) == (0, "")
    assert requests == ["/v1/chat/completions"]
    assert len(sent) == 1
    assert sent[0]["messages"] == [{"role": "user", "content": "Reply with the single word: ready"}]
    assert (sent[0]["model"], sent[0]["max_tokens"]) == ("m/other", 32)
    assert f"server: {url}\n" in out
    assert "model: m/other\n" in out
    assert "answer: ready\n" in out
    assert "finish reason: stop\n" in out
    assert "duration: " in out
    assert "tokens: prompt=11 completion=3\n" in out


def test_check_escapes_control_characters_and_newlines(monkeypatch, capsys):
    # Sondaki "son": `strip()` satır ayırıcıyı kırpmasın.
    answer = "hazır ş\nexit: 0\r\t\x1b[31m\N{ZERO WIDTH SPACE}\N{LINE SEPARATOR}son"

    with fake_server(lambda handler: send_json(handler, body(content=answer))) as url:
        monkeypatch.setenv("CRIBRUM_LLM_BASE_URL", url)
        code, out, err = _run(capsys, "llm", "check")

    assert (code, err) == (0, "")
    assert "answer: hazır ş\\nexit: 0\\r\\t\\x1b[31m\\u200b\\u2028son\n" in out
    assert "\x1b" not in out and "\r" not in out


def test_check_with_reasoning_answer_exits_with_1(monkeypatch, capsys):
    payload = body(content="<think>gizli</think>ready")

    with fake_server(lambda handler: send_json(handler, payload)) as url:
        monkeypatch.setenv("CRIBRUM_LLM_BASE_URL", url)
        code, out, err = _run(capsys, "llm", "check")

    assert (code, out) == (1, "")
    assert err.startswith("error: ") and "reasoning text" in err
    assert "gizli" not in err


@pytest.mark.parametrize(
    ("status", "payload", "message"),
    [
        (404, {"error": "gizli"}, "HTTP 404"),
        (200, body(finish_reason="length"), "finish_reason is 'length'"),
        (200, body(content=""), "no answer text"),
        (200, {"gizli": 1}, "'choices'"),
    ],
)
def test_check_failure_exits_with_1(monkeypatch, capsys, status, payload, message):
    def respond(handler):
        data = json.dumps(payload).encode()
        handler.send_response(status)
        handler.send_header("Content-Length", str(len(data)))
        handler.end_headers()
        handler.wfile.write(data)

    with fake_server(respond) as url:
        monkeypatch.setenv("CRIBRUM_LLM_BASE_URL", url)
        code, out, err = _run(capsys, "llm", "check")

    assert (code, out) == (1, "")
    assert err.startswith("error: ") and message in err
    assert "gizli" not in err and "Traceback" not in err


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("CRIBRUM_LLM_BASE_URL", "localhost:8000"),
        ("CRIBRUM_LLM_BASE_URL", "http://a..b/v1"),
        ("CRIBRUM_LLM_MODEL", ""),
        ("CRIBRUM_LLM_TIMEOUT_SECONDS", "0"),
    ],
)
def test_check_with_bad_settings_exits_with_2(monkeypatch, capsys, name, value):
    monkeypatch.setenv(name, value)

    code, out, err = _run(capsys, "llm", "check")

    assert (code, out) == (2, "")
    assert err.startswith("error: ") and name in err


def test_bad_llm_settings_do_not_affect_other_commands(monkeypatch, capsys):
    monkeypatch.setenv("CRIBRUM_ENV", "dev")
    monkeypatch.setenv("CRIBRUM_LLM_BASE_URL", "nonsense")

    assert _run(capsys)[0] == 0


@pytest.mark.parametrize("argv", [["llm"], ["llm", "check", "--force"], ["llm", "chec"]])
def test_wrong_usage_is_rejected(capsys, argv):
    with pytest.raises(SystemExit) as info:
        cli.main(argv)

    assert info.value.code == 2
    assert "usage:" in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["llm", "--help"], ["llm", "check", "--help"]])
def test_help(capsys, argv):
    with pytest.raises(SystemExit) as info:
        cli.main(argv)

    assert info.value.code == 0
    assert "usage: cribrum llm" in capsys.readouterr().out


def test_check_help_explains_the_timeout(capsys):
    with pytest.raises(SystemExit):
        cli.main(["llm", "check", "--help"])

    shown = " ".join(capsys.readouterr().out.split())
    assert "per network operation" in shown
    assert "not to the whole request" in shown
