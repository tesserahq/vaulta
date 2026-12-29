"""Keep credentials in an analysis config's provider_params out of API responses."""

import re
from typing import Any, Optional

REDACTED = "[redacted]"

# provider_params is free-form, so match key names instead of only the ones
# providers read today (api_key, aws_access_key_id, aws_secret_access_key).
_SECRET_KEY = re.compile(
    r"(^|_)(secret|password|passwd|token|authorization|credentials?"
    r"|(api|access|private)_?key)(_|$)"
)


class RedactedSecretError(ValueError):
    """A redacted placeholder was sent for a secret that is not stored."""


def is_secret_key(key: str) -> bool:
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key).replace("-", "_").lower()
    # credentials_path names a file; it is not a credential itself.
    return not name.endswith("_path") and _SECRET_KEY.search(name) is not None


def redact_secrets(value: Any) -> Any:
    """Return a copy of ``value`` with every secret replaced by the placeholder.

    Unset secrets (None or "") are left visible, so callers can tell them apart
    from stored ones.
    """
    if isinstance(value, dict):
        return {
            key: (
                REDACTED
                if is_secret_key(key) and item not in (None, "")
                else redact_secrets(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_secrets(item) for item in value]
    return value


def restore_secrets(
    params: dict[str, Any], stored: Optional[dict[str, Any]] = None
) -> dict[str, Any]:
    """Return a copy of ``params`` with placeholders replaced by stored secrets.

    Clients such as vaulta-portal read a config, edit it, and send all of
    provider_params back. A placeholder therefore means "unchanged", while a
    missing key removes the secret. Raises RedactedSecretError when there is no
    stored secret to restore, instead of saving the placeholder as one.
    """
    return _restore(params, stored, "provider_params")


def _restore(value: Any, stored: Any, path: str) -> Any:
    if isinstance(value, dict):
        known = stored if isinstance(stored, dict) else {}
        restored = {}
        for key, item in value.items():
            if is_secret_key(key) and item == REDACTED:
                if known.get(key) in (None, "", REDACTED):
                    raise RedactedSecretError(
                        f"{path}.{key} is a redacted placeholder; send the real value"
                    )
                restored[key] = known[key]
            else:
                restored[key] = _restore(item, known.get(key), f"{path}.{key}")
        return restored
    if isinstance(value, list):
        # Items can be reordered, so a position does not identify a stored secret.
        return [
            _restore(item, None, f"{path}[{index}]") for index, item in enumerate(value)
        ]
    return value
