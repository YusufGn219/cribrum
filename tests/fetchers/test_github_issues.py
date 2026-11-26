"""GitHub çekici: sahte HTTP yanıtlarıyla; testler internete çıkmaz."""

import json
import urllib.request
from datetime import UTC, datetime

import pytest

from cribrum.fetchers import github_issues as gh


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("tests must not touch the network")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


class FakeResponse:
    def __init__(self, payload, remaining="59"):
        self._body = json.dumps(payload).encode("utf-8")
        self.headers = {"X-RateLimit-Remaining": remaining}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class FakeOpener:
    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        return FakeResponse(self.pages.pop(0) if self.pages else [])


def make_issue(n, *, pr=False):
    item = {"number": n, "title": f"Sorun {n}", "state": "open"}
    if pr:
        item["pull_request"] = {"url": f"https://example.com/pr/{n}"}
    return item


def test_pull_requests_are_filtered_out():
    opener = FakeOpener([[make_issue(1), make_issue(2, pr=True), make_issue(3)]])

    result = gh.fetch_issues("owner/repo", limit=10, opener=opener)

    assert [i["number"] for i in result.issues] == [1, 3]
    assert result.skipped_pull_requests == 1
    assert result.requests_made == 1
    assert result.rate_limit_remaining == "59"


def test_paginates_until_limit():
    full_page = [make_issue(n) for n in range(1, gh.PER_PAGE + 1)]
    second = [make_issue(n) for n in range(101, 151)]
    opener = FakeOpener([full_page, second])

    result = gh.fetch_issues("owner/repo", limit=120, opener=opener)

    assert len(result.issues) == 120
    assert result.requests_made == 2
    assert "page=2" in opener.requests[1].full_url


def test_stops_on_short_or_empty_page():
    opener = FakeOpener([[make_issue(1)]])

    result = gh.fetch_issues("owner/repo", limit=500, opener=opener)

    assert len(result.issues) == 1
    assert result.requests_made == 1


def test_request_is_generic_and_token_only_in_header():
    opener = FakeOpener([[make_issue(1)]])

    gh.fetch_issues("owner/repo", limit=1, token="secret-token", opener=opener)

    request = opener.requests[0]
    assert request.get_header("User-agent") == "cribrum-fetch"
    assert request.get_header("Authorization") == "Bearer secret-token"
    assert "secret-token" not in request.full_url
    assert request.full_url.startswith("https://api.github.com/repos/owner/repo/issues?")


def test_no_authorization_header_without_token():
    opener = FakeOpener([[make_issue(1)]])

    gh.fetch_issues("owner/repo", limit=1, opener=opener)

    assert opener.requests[0].get_header("Authorization") is None


@pytest.mark.parametrize("repo", ["owner", "owner/repo/extra", "../etc", "owner/re po", ""])
def test_invalid_repo_is_rejected(repo):
    with pytest.raises(ValueError):
        gh.fetch_issues(repo, limit=1, opener=FakeOpener([]))


@pytest.mark.parametrize("limit", [0, gh.MAX_LIMIT + 1])
def test_invalid_limit_is_rejected(limit):
    with pytest.raises(ValueError):
        gh.fetch_issues("owner/repo", limit=limit, opener=FakeOpener([]))


def test_jsonl_is_one_sorted_issue_per_line_and_keeps_turkish(tmp_path):
    path = tmp_path / "out" / "x.jsonl"

    count = gh.write_jsonl([{"title": "Ödeme hatası", "number": 1}, {"number": 2}], path)

    lines = path.read_text(encoding="utf-8").splitlines()
    assert count == 2
    assert lines[0] == '{"number": 1, "title": "Ödeme hatası"}'
    assert json.loads(lines[1]) == {"number": 2}


def test_output_path_is_timestamped_per_run(tmp_path):
    path = gh.output_path("owner/repo", tmp_path, datetime(2026, 11, 27, 9, 5, 3, tzinfo=UTC))

    assert path == tmp_path / "owner__repo__20261127T090503Z.jsonl"


def test_main_writes_file_and_prints_summary(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    opener = FakeOpener([[make_issue(1), make_issue(2, pr=True)]])

    code = gh.main(["--repo", "owner/repo", "--out-dir", str(tmp_path)], opener=opener)

    out = capsys.readouterr().out
    assert code == 0
    assert "fetched 1 issues from owner/repo (skipped 1 pull requests" in out
    files = list(tmp_path.glob("owner__repo__*.jsonl"))
    assert len(files) == 1


def test_main_reports_errors_without_traceback(tmp_path, capsys):
    code = gh.main(["--repo", "bad", "--out-dir", str(tmp_path)], opener=FakeOpener([]))

    assert code == 1
    assert "Invalid repository name" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())
