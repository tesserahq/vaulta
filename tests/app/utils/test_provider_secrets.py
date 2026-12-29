import pytest

from app.utils.provider_secrets import (
    REDACTED,
    RedactedSecretError,
    is_secret_key,
    redact_secrets,
    restore_secrets,
)


@pytest.mark.parametrize(
    "key",
    [
        "api_key",
        "apiKey",
        "aws_access_key_id",
        "aws_secret_access_key",
        "client-secret",
        "password",
        "auth_token",
        "credentials",
    ],
)
def test_secret_keys(key):
    assert is_secret_key(key)


@pytest.mark.parametrize(
    "key",
    [
        "model",
        "region_name",
        "bedrock_region",
        "processor_id",
        "credentials_path",
        "entity_types",
        "max_tokens",
        "catalog",
        "key",
    ],
)
def test_plain_keys(key):
    assert not is_secret_key(key)


def test_redact_returns_a_copy_and_keeps_unset_secrets_visible():
    params = {"api_key": "s", "password": "", "token": None, "n": [{"secret": "s"}]}
    assert redact_secrets(params) == {
        "api_key": REDACTED,
        "password": "",
        "token": None,
        "n": [{"secret": REDACTED}],
    }
    assert params["api_key"] == "s"
    assert params["n"] == [{"secret": "s"}]


def test_restore_keeps_replaces_and_removes_secrets():
    stored = {"api_key": "old", "auth": {"token": "nested"}, "password": "gone"}
    sent = {"api_key": "new", "auth": {"token": REDACTED}, "model": REDACTED}
    assert restore_secrets(sent, stored) == {
        "api_key": "new",
        "auth": {"token": "nested"},
        "model": REDACTED,
    }


@pytest.mark.parametrize(
    "sent, stored",
    [
        ({"api_key": REDACTED}, None),
        ({"api_key": REDACTED}, {"api_key": ""}),
        ({"items": [{"token": REDACTED}]}, {"items": [{"token": "s"}]}),
    ],
)
def test_restore_refuses_a_placeholder_without_a_stored_secret(sent, stored):
    with pytest.raises(RedactedSecretError, match="redacted placeholder"):
        restore_secrets(sent, stored)
