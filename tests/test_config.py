"""Ortam ayarları: dev/prod seçimi ve iki ortamın veri ayrımı."""

from pathlib import Path

import pytest

from cribrum.config import load_settings


def test_defaults_to_dev_when_env_missing():
    settings = load_settings({})

    assert settings.env == "dev"
    assert settings.db_path == Path("data") / "dev.db"


def test_prod_is_selected_explicitly():
    settings = load_settings({"CRIBRUM_ENV": "prod"})

    assert settings.env == "prod"
    assert settings.db_path == Path("data") / "prod.db"


def test_env_name_is_normalized():
    assert load_settings({"CRIBRUM_ENV": "  PROD "}).env == "prod"


def test_dev_and_prod_never_share_a_database():
    dev = load_settings({"CRIBRUM_ENV": "dev"})
    prod = load_settings({"CRIBRUM_ENV": "prod"})

    assert dev.db_path != prod.db_path


def test_data_dir_can_be_overridden():
    settings = load_settings({"CRIBRUM_ENV": "dev", "CRIBRUM_DATA_DIR": "/app/data"})

    assert settings.db_path == Path("/app/data") / "dev.db"


@pytest.mark.parametrize("bad_env", ["staging", "production", "", "dev prod"])
def test_invalid_env_is_rejected(bad_env):
    with pytest.raises(ValueError, match="Invalid CRIBRUM_ENV"):
        load_settings({"CRIBRUM_ENV": bad_env})
