"""LLM istemcisi: istek biçimi, tipli hatalar ve içeriğin sızmaması. Gerçek model gerekmez."""

import json
import logging
import socket
import threading
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from cribrum.config import LLMSettings
from cribrum.llm import (
    LLMEmptyAnswerError,
    LLMError,
    LLMHTTPError,
    LLMInvalidResponseError,
    LLMReasoningLeakError,
    LLMRequestError,
    LLMTimeoutError,
    LLMTransportError,
    LLMTruncatedError,
    LLMUnreachableError,
    complete,
)

SETTINGS = LLMSettings(base_url="http://llm.test/v1", model="m/test", timeout_seconds=5)
PROMPT = "gizli-istem"


def body(content="gizli-yanit", finish_reason="stop", usage=None) -> dict:
    return {
        "choices": [{"message": {"content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 3} if usage is None else usage,
    }


def call(handler, settings=SETTINGS):
    return complete(settings, PROMPT, max_tokens=7, transport=httpx.MockTransport(handler))


def reply(status=200, **kwargs):
    return lambda request: httpx.Response(status, **kwargs)


def assert_no_content(error: BaseException) -> None:
    """Mesajda ve yazdırılan hata zincirinde istem ve yanıt bulunmaz."""
    printed = "".join(traceback.format_exception(error))
    # Test dosyasının kendi kaynak satırları sayılmasın diye yalnız hata satırlarına bakılır.
    shown = str(error) + repr(error) + "".join(traceback.format_exception_only(error))
    assert "gizli" not in shown
    assert error.__cause__ is None
    assert error.__suppress_context__ or error.__context__ is None
    assert "During handling" not in printed


def test_request_and_result():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=body())

    result = call(handler)

    assert len(seen) == 1
    assert str(seen[0].url) == "http://llm.test/v1/chat/completions"
    assert json.loads(seen[0].content) == {
        "model": "m/test",
        "messages": [{"role": "user", "content": PROMPT}],
        "max_tokens": 7,
        "temperature": 0,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    assert (result.text, result.finish_reason) == ("gizli-yanit", "stop")
    assert (result.prompt_tokens, result.completion_tokens) == (11, 3)
    assert result.duration_seconds >= 0
    assert "gizli" not in repr(result)


def test_response_format_is_sent_only_when_given():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=body())

    shape = {"type": "json_object"}
    complete(
        SETTINGS,
        PROMPT,
        max_tokens=7,
        response_format=shape,
        transport=httpx.MockTransport(handler),
    )
    call(handler)

    assert seen[0]["response_format"] == shape
    assert "response_format" not in seen[1]


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (httpx.ConnectError, LLMUnreachableError),
        (httpx.ConnectTimeout, LLMTimeoutError),
        (httpx.ReadTimeout, LLMTimeoutError),
        (httpx.WriteTimeout, LLMTimeoutError),
        (httpx.ReadError, LLMTransportError),
        (httpx.RemoteProtocolError, LLMTransportError),
        (httpx.DecodingError, LLMTransportError),
    ],
)
def test_network_errors_are_typed_and_not_retried(raised, expected):
    attempts = []

    def handler(request):
        attempts.append(1)
        raise raised("connection detail", request=request)

    with pytest.raises(expected) as info:
        call(handler)

    assert len(attempts) == 1
    assert "http://llm.test/v1/chat/completions" in str(info.value)
    assert_no_content(info.value)


@pytest.mark.parametrize("status", [201, 302, 400, 404, 500, 503])
def test_error_status_does_not_show_the_body(status):
    attempts = []

    def handler(request):
        attempts.append(1)
        # Sunucu istemi hata gövdesinde geri yazabilir.
        return httpx.Response(status, json={"error": {"message": f"bad input: {PROMPT}"}})

    with pytest.raises(LLMHTTPError) as info:
        call(handler)

    assert len(attempts) == 1
    assert info.value.status_code == status
    assert f"HTTP {status}" in str(info.value) and "'m/test'" in str(info.value)
    assert_no_content(info.value)


@pytest.mark.parametrize(
    "content",
    [b"gizli not json", b"", b'{"choices": [', b"\xff\xfe\xfa", b"[" * 100_000],
    ids=["text", "empty", "cut", "bad-bytes", "too-deep"],
)
def test_invalid_json(content):
    with pytest.raises(LLMInvalidResponseError, match="not valid JSON") as info:
        call(reply(content=content))

    assert_no_content(info.value)


@pytest.mark.parametrize(
    ("payload", "what"),
    [
        (["gizli"], "not a JSON object"),
        ({}, "'choices'"),
        ({"choices": []}, "'choices'"),
        ({"choices": ["gizli"]}, "'choices'"),
        ({"choices": [{"message": {"content": "gizli"}}]}, "'finish_reason'"),
        ({"choices": [{"finish_reason": "stop"}]}, "'message'"),
        (body(content=["gizli"]), "'content' is not text"),
        (body(usage={}), "usage.prompt_tokens"),
        (body(usage={"prompt_tokens": 1}), "usage.completion_tokens"),
        (body(usage={"prompt_tokens": True, "completion_tokens": 1}), "usage.prompt_tokens"),
        (body(usage={"prompt_tokens": 1, "completion_tokens": -1}), "usage.completion_tokens"),
        (body(usage="gizli"), "usage.prompt_tokens"),
    ],
)
def test_unexpected_structure(payload, what):
    with pytest.raises(LLMInvalidResponseError) as info:
        call(reply(json=payload))

    assert what in str(info.value)
    assert_no_content(info.value)


@pytest.mark.parametrize(
    "payload",
    [
        body(content=None),
        body(content=""),
        body(content="  \n "),
        body(content="\N{ZERO WIDTH SPACE}\N{WORD JOINER}\N{SOFT HYPHEN}"),
        body(content=" \x00\x1b\N{NO-BREAK SPACE}\N{IDEOGRAPHIC SPACE}\N{LINE SEPARATOR}"),
        {"choices": [{"message": {}, "finish_reason": "stop"}]},
    ],
    ids=["null", "empty", "blank", "format", "control-and-spaces", "missing"],
)
def test_missing_or_empty_answer(payload):
    # İşaret başka alandadır: hata yanıtın geri kalanını da taşımamalı.
    with pytest.raises(LLMEmptyAnswerError) as info:
        call(reply(json={**payload, "id": "gizli-kimlik"}))

    assert_no_content(info.value)


@pytest.mark.parametrize(
    "content",
    [
        "<think>gizli</think>ready",
        "ready <think>gizli",
        "gizli</think>\n\nready",
        "Thinking Process:\n1. gizli",
        "\n\n  Thinking Process: gizli",
        "\N{ZERO WIDTH NO-BREAK SPACE}Thinking Process: gizli",
    ],
)
def test_reasoning_text_is_an_error(content):
    with pytest.raises(LLMReasoningLeakError) as info:
        call(reply(json=body(content=content)))

    assert_no_content(info.value)


@pytest.mark.parametrize(
    "content",
    ["ready", "\N{ZERO WIDTH SPACE}ready", "I think <thinking> is fine", "My Thinking Process: ok"],
)
def test_similar_but_valid_answer_is_kept_as_is(content):
    assert call(reply(json=body(content=content))).text == content


@pytest.mark.parametrize(
    ("base_url", "prompt"),
    [
        ("http://a..b/v1", PROMPT),
        (f"http://{'a' * 64}.test/v1", PROMPT),
        ("http://[::1/v1", PROMPT),
        ("http://127.0.0.1:1/v1", "gizli\ud800"),
    ],
    ids=["empty-label", "long-label", "bad-url", "lone-surrogate"],
)
def test_unsendable_request_is_typed_without_content(base_url, prompt):
    # Gerçek aktarım: ad kodlaması soket katmanında yapılır.
    settings = LLMSettings(base_url=base_url, model="m/test", timeout_seconds=5)

    with pytest.raises(LLMRequestError) as info:
        complete(settings, prompt, max_tokens=7)

    assert_no_content(info.value)
    assert "ud800" not in str(info.value) + repr(info.value)


def test_unparsable_redirect_target_is_typed():
    with pytest.raises(LLMRequestError) as info:
        call(reply(307, headers={"Location": "http://xn--/"}))

    assert_no_content(info.value)


def test_redirect_is_not_followed():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(307, headers={"Location": "http://other.test/v1/chat/completions"})

    with pytest.raises(LLMHTTPError) as info:
        call(handler)

    assert info.value.status_code == 307
    assert seen == ["http://llm.test/v1/chat/completions"]
    assert_no_content(info.value)


@pytest.mark.parametrize(
    ("finish_reason", "content", "shown"),
    [
        ("length", "gizli-yarim", "length"),
        ("length", None, "length"),
        ("content_filter", "gizli", "content_filter"),
        ("gizli serbest metin", "gizli", "unknown"),
    ],
)
def test_incomplete_answer_is_an_error(finish_reason, content, shown):
    with pytest.raises(LLMTruncatedError) as info:
        call(reply(json=body(content=content, finish_reason=finish_reason)))

    assert info.value.finish_reason == shown
    assert_no_content(info.value)


def test_every_error_has_the_common_base():
    for error in (
        LLMUnreachableError,
        LLMTimeoutError,
        LLMTransportError,
        LLMRequestError,
        LLMHTTPError,
        LLMInvalidResponseError,
        LLMEmptyAnswerError,
        LLMReasoningLeakError,
        LLMTruncatedError,
    ):
        assert issubclass(error, LLMError)


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.respond(self)

    def log_message(self, *args):
        pass


@contextmanager
def fake_server(respond):
    """`respond(handler)` yanıtı yazar; adres olarak `.../v1` döner."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.respond = respond
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def send_json(handler, payload: dict) -> None:
    data = json.dumps(payload).encode()
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def over_socket(base_url: str, timeout: float = 5):
    settings = LLMSettings(base_url=base_url, model="m/test", timeout_seconds=timeout)
    return complete(settings, PROMPT, max_tokens=7)


def test_real_socket_ignores_proxy_settings_and_logs_no_content(monkeypatch, caplog):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    caplog.set_level(logging.DEBUG)

    with fake_server(lambda handler: send_json(handler, body())) as url:
        result = over_socket(url)

    assert result.text == "gizli-yanit"
    assert caplog.records
    assert "gizli" not in caplog.text


def test_real_socket_timeout():
    release = threading.Event()

    with fake_server(lambda handler: release.wait(10)) as url:
        try:
            with pytest.raises(LLMTimeoutError, match="timed out after 0.2s"):
                over_socket(url, timeout=0.2)
        finally:
            release.set()


def test_real_socket_server_closes_without_response():
    def hang_up(handler):
        handler.close_connection = True

    with fake_server(hang_up) as url, pytest.raises(LLMTransportError) as info:
        over_socket(url)

    assert_no_content(info.value)


def test_real_socket_garbage_status_line_is_not_echoed():
    def garbage(handler):
        handler.wfile.write(b"gizli garbage\r\n\r\n")
        handler.close_connection = True

    with fake_server(garbage) as url, pytest.raises(LLMTransportError) as info:
        over_socket(url)

    assert_no_content(info.value)


def test_real_socket_unreachable_server():
    # Bağlanıp dinlemeyen soket: port dolu kalır, bağlantı kurulamaz.
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{closed.getsockname()[1]}/v1"

        with pytest.raises((LLMUnreachableError, LLMTimeoutError)) as info:
            over_socket(url, timeout=10)

    assert isinstance(info.value, LLMUnreachableError)
    assert "unreachable" in str(info.value)
