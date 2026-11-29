"""Duman testi: paket kurulu, içe aktarılabiliyor ve giriş noktası çalışıyor."""

from importlib.metadata import version

import pytest

import cribrum
from cribrum.__main__ import main


def test_version_matches_installed_metadata():
    assert cribrum.__version__ == version("cribrum")
    assert cribrum.__version__


def test_main_prints_version_env_and_database_without_password(monkeypatch, capsys):
    monkeypatch.setenv("CRIBRUM_ENV", "prod")
    monkeypatch.setenv("CRIBRUM_DATABASE_URL", "postgresql://u:s3cr3t@db-prod:5432/cribrum_prod")

    assert main([]) == 0

    captured = capsys.readouterr()
    assert f"cribrum {cribrum.__version__}" in captured.out
    assert "env: prod" in captured.out
    assert "db: cribrum_prod@db-prod:5432" in captured.out
    assert "s3cr3t" not in captured.out + captured.err


@pytest.mark.parametrize("bad_env", ["staging", "production", ""])
def test_main_rejects_invalid_env(monkeypatch, capsys, bad_env):
    monkeypatch.setenv("CRIBRUM_ENV", bad_env)

    assert main([]) == 2
    assert "Invalid CRIBRUM_ENV" in capsys.readouterr().err
