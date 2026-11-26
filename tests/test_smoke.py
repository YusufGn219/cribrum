"""Duman testi: paket kurulu, içe aktarılabiliyor ve giriş noktası çalışıyor."""

from importlib.metadata import version

import pytest

import cribrum
from cribrum.__main__ import main


def test_version_matches_installed_metadata():
    assert cribrum.__version__ == version("cribrum")
    assert cribrum.__version__


def test_main_prints_version_and_env(monkeypatch, capsys):
    monkeypatch.setenv("CRIBRUM_ENV", "prod")
    monkeypatch.setenv("CRIBRUM_DATA_DIR", "data")

    assert main() == 0

    out = capsys.readouterr().out
    assert f"cribrum {cribrum.__version__}" in out
    assert "env: prod" in out
    assert "data/prod.db" in out


@pytest.mark.parametrize("bad_env", ["staging", "production", ""])
def test_main_rejects_invalid_env(monkeypatch, capsys, bad_env):
    monkeypatch.setenv("CRIBRUM_ENV", bad_env)

    assert main() == 2
    assert "Invalid CRIBRUM_ENV" in capsys.readouterr().err
