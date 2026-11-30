"""`cribrum runbooks search`: çıktı, çıkış kodları, veritabanı ve LLM'den bağımsızlık."""

import httpx
import psycopg
import pytest

import cribrum.__main__ as cli
from cribrum.core.runbooks import RunbookError


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """Ayarlar bilerek bozuk; veritabanına ya da modele gidilirse test düşer."""
    monkeypatch.setenv("CRIBRUM_ENV", "nonsense")
    monkeypatch.setenv("CRIBRUM_LLM_BASE_URL", "nonsense")
    monkeypatch.delenv("CRIBRUM_DATABASE_URL", raising=False)

    def forbidden(*args, **kwargs):
        raise AssertionError("no database or network access expected")

    monkeypatch.setattr(psycopg, "connect", forbidden)
    monkeypatch.setattr(httpx.Client, "send", forbidden)


def _run(capsys, *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_search_prints_candidates_with_scores(capsys):
    code, out, err = _run(
        capsys, "runbooks", "search", "--pack", "saas", "sunucudaki disk dolmuş gizlikelime"
    )

    assert (code, err) == (0, "")
    assert out.startswith("pack: saas\nnote: Örnek / sentetik")
    assert "threshold: 2.10\n" in out
    assert "1. SAAS-04 score=" in out and "Sunucuda disk dolması" in out
    assert "   action: " in out
    assert "\n4. " not in out
    assert "gizlikelime" not in out


def test_search_without_a_match_says_no_procedure(capsys):
    code, out, err = _run(
        capsys, "runbooks", "search", "--pack", "efatura", "yarın öğle yemeğinde ne yiyelim"
    )

    assert (code, err) == (0, "")
    assert "no procedure (prosedür yok): best score 0.00 is below threshold 2.50\n" in out
    assert "EF-" not in out


def test_the_chosen_pack_is_searched(capsys):
    _, out, _ = _run(capsys, "runbooks", "search", "--pack", "efatura", "SMS kodu gelmiyor")

    assert "1. EF-01 " in out and "SAAS-" not in out


@pytest.mark.parametrize("text", ["", "   "])
def test_empty_text_is_a_usage_error(capsys, text):
    code, out, err = _run(capsys, "runbooks", "search", "--pack", "saas", text)

    assert (code, out) == (2, "")
    assert err == "error: TEXT must not be empty\n"


def test_broken_pack_file_exits_with_1(monkeypatch, capsys):
    def broken(name):
        raise RunbookError("Duplicate runbook id: AB-01")

    monkeypatch.setattr(cli, "load_pack", broken)

    code, out, err = _run(capsys, "runbooks", "search", "--pack", "saas", "disk")

    assert (code, out) == (1, "")
    assert err == "error: could not load pack saas: Duplicate runbook id: AB-01\n"


@pytest.mark.parametrize(
    "argv",
    [
        ["runbooks"],
        ["runbooks", "search", "metin"],
        ["runbooks", "search", "--pack", "yok", "metin"],
        ["runbooks", "search", "--pack", "saas"],
        ["runbooks", "search", "--pac", "saas", "metin"],
    ],
)
def test_wrong_usage_is_rejected(capsys, argv):
    with pytest.raises(SystemExit) as info:
        cli.main(argv)

    assert info.value.code == 2
    assert "usage:" in capsys.readouterr().err
