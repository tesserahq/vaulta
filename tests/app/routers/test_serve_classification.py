"""The public serve route sends only files meant to be reachable without a login."""

from unittest.mock import patch

import pytest

from app.cache.asset_cache import AssetCache
from app.config import get_settings
from app.main import create_app  # noqa: F401 - registers the routers
from app.routers.assets import get_storage_backend
from app.routers.utils.dependencies import get_asset_cache
from app.storage.local import LocalStorageBackend
from app.utils.token_utils import derive_secret, sign_serve_url


class DictCache:
    def __init__(self):
        self.entries = {}

    def read(self, key):
        return self.entries.get(key)

    def write(self, key, value, ttl=None):
        self.entries[key] = value

    def delete(self, key):
        self.entries.pop(key, None)


@pytest.fixture
def serve(client, db, setup_asset, tmp_path):
    """GET the asset's signed URL, after giving it a classification."""
    storage = LocalStorageBackend(storage_dir=tmp_path, master_secret_key="test")
    (storage.private_dir / str(setup_asset.id)).write_bytes(b"file bytes")
    cache = AssetCache(DictCache())
    overrides = {get_storage_backend: lambda: storage, get_asset_cache: lambda: cache}
    url = sign_serve_url(
        str(setup_asset.id),
        "vaulta",
        60,
        derive_secret("vaulta", get_settings().master_secret_key),
    )

    def get(classification):
        setup_asset.classification = classification
        db.commit()
        return client.get(url)

    with patch.dict(client.app.dependency_overrides, overrides):
        yield get


def test_private_asset_is_not_found_even_with_a_valid_signature(serve):
    # The second request is answered from the cache.
    for _ in range(2):
        response = serve("private")
        assert response.status_code == 404
        assert b"file bytes" not in response.content


@pytest.mark.parametrize("classification", ["shareable", None])
def test_shareable_and_legacy_assets_are_served(serve, classification):
    for _ in range(2):
        response = serve(classification)
        assert response.status_code == 200
        assert response.content == b"file bytes"
