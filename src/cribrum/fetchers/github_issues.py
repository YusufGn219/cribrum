"""GitHub'daki herkese açık bir deponun issue'larını yerele indirir.

Kullanım:
    python -m cribrum.fetchers.github_issues --repo owner/name [--limit 100]

Kurallar:
- Yalnız okuma, yalnız herkese açık depo. Standart kütüphane dışında bağımlılık yok.
- `GITHUB_TOKEN` tanımlıysa yalnız istek başlığında kullanılır; hiçbir yere yazılmaz.
- İstekte kişisel bilgi gitmez; kimlik olarak genel bir uygulama adı kullanılır.
- Pull request'ler çekerken elenir (adaptör de ayrıca reddeder).
- Her çalıştırma yeni bir dosya yazar: `<out>/<owner>__<repo>__<UTC zaman>.jsonl`.
  Ham veri değiştirilmez; aynı issue tekrar çekilirse alım (1.5) kimlikten tanır.
- Anahtarlar sıralı yazılır: aynı issue aynı içerikle aynı kimliği alır.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

API_ROOT = "https://api.github.com"
USER_AGENT = "cribrum-fetch"
PER_PAGE = 100
MAX_LIMIT = 1000
DEFAULT_OUT_DIR = Path("data/raw/github")

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

Opener = Callable[[urllib.request.Request], Any]


@dataclass(frozen=True)
class FetchResult:
    issues: list[dict[str, Any]]
    skipped_pull_requests: int
    requests_made: int
    rate_limit_remaining: str | None


def validate_repo(repo: str) -> str:
    if not _REPO.match(repo) or ".." in repo:
        raise ValueError(f"Invalid repository name: {repo!r} (expected owner/name)")
    return repo


def build_request(url: str, token: str | None) -> urllib.request.Request:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return urllib.request.Request(url, headers=headers)


def fetch_issues(
    repo: str,
    *,
    limit: int,
    state: str = "all",
    token: str | None = None,
    opener: Opener = urllib.request.urlopen,
) -> FetchResult:
    """En yeni issue'dan başlayarak en fazla `limit` issue çeker (pull request'ler hariç)."""
    validate_repo(repo)
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if state not in {"all", "open", "closed"}:
        raise ValueError("state must be one of: all, open, closed")

    issues: list[dict[str, Any]] = []
    skipped = 0
    requests_made = 0
    remaining: str | None = None
    page = 1
    while len(issues) < limit:
        query = urllib.parse.urlencode(
            {"state": state, "per_page": PER_PAGE, "page": page, "sort": "created"}
        )
        url = f"{API_ROOT}/repos/{repo}/issues?{query}"
        with opener(build_request(url, token)) as response:
            items = json.loads(response.read().decode("utf-8"))
            remaining = response.headers.get("X-RateLimit-Remaining")
        requests_made += 1
        if not isinstance(items, list):
            raise ValueError("Unexpected API response: expected a list of issues")
        if not items:
            break
        for item in items:
            if "pull_request" in item:
                skipped += 1
                continue
            issues.append(item)
            if len(issues) >= limit:
                break
        if len(items) < PER_PAGE:
            break
        page += 1

    return FetchResult(issues, skipped, requests_made, remaining)


def write_jsonl(issues: list[dict[str, Any]], path: Path) -> int:
    """Her satıra bir issue yazar (sıralı anahtarlar, UTF-8)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for issue in issues:
            handle.write(json.dumps(issue, ensure_ascii=False, sort_keys=True) + "\n")
    return len(issues)


def output_path(repo: str, out_dir: Path, now: datetime) -> Path:
    owner, name = repo.split("/")
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    return out_dir / f"{owner}__{name}__{stamp}.jsonl"


def main(argv: list[str] | None = None, *, opener: Opener = urllib.request.urlopen) -> int:
    parser = argparse.ArgumentParser(description="Download public GitHub issues as JSONL.")
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--state", default="all", choices=["all", "open", "closed"])
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args(argv)

    try:
        result = fetch_issues(
            args.repo,
            limit=args.limit,
            state=args.state,
            token=os.environ.get("GITHUB_TOKEN") or None,
            opener=opener,
        )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    path = output_path(args.repo, args.out_dir, datetime.now(UTC))
    count = write_jsonl(result.issues, path)
    print(
        f"fetched {count} issues from {args.repo} "
        f"(skipped {result.skipped_pull_requests} pull requests, "
        f"{result.requests_made} requests, rate limit remaining: {result.rate_limit_remaining})"
    )
    print(f"written to {path.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
