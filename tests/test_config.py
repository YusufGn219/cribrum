"""Ortam ayarları: dev/prod seçimi, veritabanı ayrımı ve parolanın sızmaması."""

from pathlib import Path

import pytest

from cribrum.config import (
    DEV_DATABASE_URL,
    TEST_DATABASE_URL,
    database_name,
    load_settings,
    load_test_database_url,
)

SECRET = "s3cretpw"
PROD_URL = f"postgresql://cribrum:{SECRET}@db-prod:5432/cribrum_prod"
PROD = {"CRIBRUM_ENV": "prod", "CRIBRUM_DATABASE_URL": PROD_URL}


def test_defaults_to_dev_when_env_missing():
    settings = load_settings({})

    assert settings.env == "dev"
    assert settings.database_url == DEV_DATABASE_URL
    assert settings.data_dir == Path("data")


def test_prod_is_selected_explicitly():
    settings = load_settings(PROD)

    assert settings.env == "prod"
    assert settings.database_url == PROD_URL


def test_env_name_is_normalized():
    assert load_settings({**PROD, "CRIBRUM_ENV": "  PROD "}).env == "prod"


@pytest.mark.parametrize("url", ["", "   "])
def test_prod_requires_an_explicit_database_url(url):
    with pytest.raises(ValueError, match="CRIBRUM_DATABASE_URL is required"):
        load_settings({"CRIBRUM_ENV": "prod", "CRIBRUM_DATABASE_URL": url})


@pytest.mark.parametrize(
    ("env", "name"),
    [
        ("dev", "cribrum_prod"),
        ("dev", "cribrum_test"),
        ("prod", "cribrum_dev"),
        ("prod", "cribrum"),
        ("prod", "prod"),
    ],
)
def test_database_name_must_end_with_the_env(env, name):
    url = f"postgresql://cribrum:{SECRET}@host:5432/{name}"

    with pytest.raises(ValueError, match="refusing to use it") as error:
        load_settings({"CRIBRUM_ENV": env, "CRIBRUM_DATABASE_URL": url})
    assert SECRET not in str(error.value)


def test_database_url_must_name_a_database():
    url = f"postgresql://cribrum:{SECRET}@host:5432"

    with pytest.raises(ValueError, match="must name a database"):
        load_settings({"CRIBRUM_DATABASE_URL": url})


@pytest.mark.parametrize(
    "url",
    [
        f"mysql://cribrum:{SECRET}@host/cribrum_dev",
        f"postgresql://cribrum:{SECRET}%zz@host/cribrum_dev",
    ],
)
def test_invalid_url_error_does_not_leak_the_password(url):
    with pytest.raises(ValueError, match="Invalid database URL") as error:
        database_name(url)
    assert SECRET not in str(error.value)


def test_unencoded_at_sign_in_password_is_rejected_without_leaking():
    url = f"postgresql://cribrum:pw@{SECRET}@db-dev:5432/cribrum_dev"

    with pytest.raises(ValueError, match="%40") as error:
        load_settings({"CRIBRUM_DATABASE_URL": url})
    assert SECRET not in str(error.value)


def test_label_and_repr_do_not_contain_the_password():
    settings = load_settings(PROD)

    assert settings.database_label == "cribrum_prod@db-prod:5432"
    assert SECRET not in repr(settings)


def test_data_dir_can_be_overridden():
    assert load_settings({"CRIBRUM_DATA_DIR": "/app/data"}).data_dir == Path("/app/data")


@pytest.mark.parametrize("bad_env", ["staging", "production", "", "dev prod"])
def test_invalid_env_is_rejected(bad_env):
    with pytest.raises(ValueError, match="Invalid CRIBRUM_ENV"):
        load_settings({"CRIBRUM_ENV": bad_env})


def test_test_database_defaults_and_can_be_overridden():
    other = "postgresql://u@db-dev:5432/other_test"

    assert load_test_database_url({}) == TEST_DATABASE_URL
    assert load_test_database_url({"CRIBRUM_TEST_DATABASE_URL": other}) == other


@pytest.mark.parametrize("name", ["cribrum_dev", "cribrum_prod", "cribrum_testing"])
def test_test_database_must_end_with_test(name):
    url = f"postgresql://u@host:5432/{name}"

    with pytest.raises(ValueError, match="refusing to use it"):
        load_test_database_url({"CRIBRUM_TEST_DATABASE_URL": url})
