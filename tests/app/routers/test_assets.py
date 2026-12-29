import pytest
from uuid import uuid4
from unittest.mock import patch, Mock
import httpx

from app.config import get_settings
from app.db import get_db
from app.repositories.asset_repository import AssetRepository
from app.routers.assets import get_storage_backend
from app.routers.utils.dependencies import get_asset_cache
from app.cache.asset_cache import AssetCache
from app.storage.local import LocalStorageBackend
from app.utils.token_utils import derive_secret, sign_serve_url

# "españa 1.jpg" as macOS sends it: "n" + U+0303 COMBINING TILDE.
NFD_FILENAME = "espan\u0303a 1.jpg"
EXPECTED_DISPOSITION = (
    "inline; filename=\"espana 1.jpg\"; filename*=UTF-8''espa%C3%B1a%201.jpg"
)


class MockStorageBackend:
    """Minimal storage mock for router tests — avoids hitting real S3."""

    def save(self, asset_id, file, **kwargs):
        return str(asset_id)

    def get_url(self, asset_id, **kwargs):
        return f"https://mock-storage.example.com/{asset_id}"

    def delete(self, asset_id, **kwargs):
        return True


@pytest.fixture(autouse=True)
def allow_custos_asset_create():
    """These tests exercise upload behavior, not Custos; allow every create check.

    The denial and wildcard cases are covered in test_asset_upload_scope.py, which
    patches this function again with its own behavior.
    """
    with patch(
        "app.routers.assets.authorize_asset_action", new=Mock(return_value=None)
    ):
        yield


@pytest.fixture(autouse=True)
def external_asset_dependencies():
    """Mock external Custos/cache; keep the database real."""
    underlying = Mock()
    underlying.read.return_value = None
    with (
        patch("app.services.project_authorization.CustosClient") as custos,
        patch(
            "app.cache.factory.AssetCacheFactory.get_cache",
            return_value=AssetCache(underlying),
        ),
    ):
        custos.return_value.authorize.return_value.allowed = False
        yield


@pytest.fixture
def mock_storage_factory():
    backend = MockStorageBackend()
    with patch("app.storage.factory.StorageFactory.get_backend", return_value=backend):
        yield backend


class TestAssetsRouter:
    def test_get_asset_success(self, client, setup_asset):
        """Test retrieving an asset by UUID successfully."""
        asset_id = setup_asset.id

        response = client.get(f"/assets/{asset_id}")
        assert response.status_code == 200

        data = response.json()
        assert data["id"] == str(asset_id)
        assert data["name"] == setup_asset.name
        assert data["filename"] == setup_asset.filename
        assert data["mime_type"] == setup_asset.mime_type
        assert data["size"] == setup_asset.size
        assert data["labels"] == setup_asset.labels
        assert data["state"] == setup_asset.state
        assert data["state_message"] == setup_asset.state_message

    def test_get_asset_not_authorized(self, client, setup_another_asset, db):
        """Another user's metadata and processing results must not be exposed."""
        setup_another_asset.extracted_data = {"document_type": "passport"}
        setup_another_asset.summary = {"text": "A private passport."}
        db.commit()

        response = client.get(f"/assets/{setup_another_asset.id}")

        assert response.status_code == 404
        assert response.json() == {"detail": "Asset not found"}

    def test_get_asset_not_found(self, client):
        """Test retrieving a non-existent asset returns 404."""
        non_existent_id = uuid4()

        response = client.get(f"/assets/{non_existent_id}")
        assert response.status_code == 404
        assert "Asset not found" in response.json()["detail"]

    def test_get_asset_invalid_uuid(self, client):
        """Test retrieving an asset with invalid UUID format returns 422."""
        response = client.get("/assets/invalid-uuid")
        assert response.status_code == 422

    def test_get_asset_returns_processing_results(self, client, setup_asset, db):
        """Polling clients read extracted_data and summary from GET /assets/{id}."""
        setup_asset.state = "completed"
        setup_asset.extracted_data = {"document_type": "passport"}
        setup_asset.summary = {"text": "A passport.", "provider": "modela"}
        db.commit()

        response = client.get(f"/assets/{setup_asset.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["state"] == "completed"
        assert data["extracted_data"] == {"document_type": "passport"}
        assert data["summary"] == {"text": "A passport.", "provider": "modela"}

    def test_get_asset_never_writes_record_cache(self, client, setup_asset):
        """Decrypted results must not be copied into Redis by the read path."""
        underlying = Mock()
        underlying.read.return_value = None
        cache = AssetCache(underlying)

        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        try:
            response = client.get(f"/assets/{setup_asset.id}")

            assert response.status_code == 200
            underlying.write.assert_not_called()
        finally:
            del client.app.dependency_overrides[get_asset_cache]

    def test_delete_asset_success(self, client, setup_asset):
        """Test deleting an asset successfully."""
        asset_id = setup_asset.id

        response = client.delete(f"/assets/{asset_id}")
        assert response.status_code == 200

        data = response.json()
        assert "message" in data
        assert data["message"] == "Asset deleted successfully"
        assert "details" in data
        assert data["details"]["asset_id"] == str(asset_id)

    def test_delete_asset_not_found(self, client):
        """Test deleting a non-existent asset."""
        non_existent_id = uuid4()

        response = client.delete(f"/assets/{non_existent_id}")
        assert response.status_code == 404
        assert "Asset not found" in response.json()["detail"]

    def test_delete_asset_invalidates_cache(self, client, setup_asset):
        """Deleting an asset must invalidate any cached serve-metadata and record entries for it."""
        underlying = Mock()
        underlying.read.return_value = None
        cache = AssetCache(underlying)

        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        try:
            response = client.delete(f"/assets/{setup_asset.id}")

            assert response.status_code == 200
            underlying.delete.assert_any_call(f"v2:{setup_asset.id}")
            underlying.delete.assert_any_call(f"record:v2:{setup_asset.id}")
        finally:
            del client.app.dependency_overrides[get_asset_cache]

    def test_delete_asset_not_authorized(self, client, setup_another_asset):
        """Test deleting an asset owned by another user."""
        asset_id = setup_another_asset.id

        response = client.delete(f"/assets/{asset_id}")
        assert response.status_code == 404
        assert "Asset not found" in response.json()["detail"]

    def test_delete_asset_invalid_uuid(self, client):
        """Test deleting an asset with invalid UUID format."""
        response = client.delete("/assets/invalid-uuid")
        assert response.status_code == 422  # Validation error for invalid UUID

    @patch("httpx.Client.get")
    def test_create_asset_from_url_success(
        self, mock_get, client, mock_storage_factory
    ):
        """Test downloading an asset from URL successfully."""
        # Mock the HTTP response
        mock_response = Mock()
        mock_response.raise_for_status = Mock(return_value=None)
        mock_response.content = b"fake file content"
        mock_response.headers = {
            "content-type": "image/png",
            "content-disposition": 'attachment; filename="test.png"',
        }
        mock_get.return_value = mock_response

        request_data = {
            "url": "https://www.hello.com/some-file.png",
            "name": "My Downloaded File",
            "labels": {"source": "external", "category": "image"},
        }

        response = client.post(
            "/assets/from-url", json={"project_id": "*", **request_data}
        )
        assert response.status_code == 200

        data = response.json()
        assert "asset_id" in data
        assert "url" in data
        assert "serve_url" in data
        assert data["name"] == "My Downloaded File"
        assert data["filename"] == "test.png"
        assert data["mime_type"] == "image/png"
        assert data["labels"]["source"] == "external"
        assert data["labels"]["category"] == "image"

    @patch("httpx.Client.get")
    def test_create_asset_from_url_invalid_url(self, mock_get, client):
        """Test downloading an asset with invalid URL."""
        request_data = {"url": "invalid-url", "name": "Test File"}

        response = client.post(
            "/assets/from-url", json={"project_id": "*", **request_data}
        )
        assert response.status_code == 400
        assert "Invalid URL format" in response.json()["detail"]

    @patch("httpx.Client.get")
    def test_create_asset_from_url_http_error(self, mock_get, client):
        """Test downloading an asset when HTTP request fails."""
        # Mock HTTP error
        mock_response = Mock()
        mock_response.raise_for_status = Mock(
            side_effect=httpx.HTTPStatusError(
                "404 Not Found",
                request=Mock(),
                response=Mock(status_code=404),
            )
        )
        mock_get.return_value = mock_response

        request_data = {
            "url": "https://www.hello.com/nonexistent-file.png",
            "name": "Test File",
        }

        response = client.post(
            "/assets/from-url", json={"project_id": "*", **request_data}
        )
        assert response.status_code == 400
        assert "Failed to download file from URL: HTTP 404" in response.json()["detail"]

    @patch("httpx.Client.get")
    def test_create_asset_from_url_network_error(self, mock_get, client):
        """Test downloading an asset when network request fails."""
        # Mock network error
        mock_get.side_effect = httpx.RequestError("Connection failed")

        request_data = {
            "url": "https://www.hello.com/some-file.png",
            "name": "Test File",
        }

        response = client.post(
            "/assets/from-url", json={"project_id": "*", **request_data}
        )
        assert response.status_code == 400
        assert (
            "Failed to download file from URL: Connection failed"
            in response.json()["detail"]
        )

    @patch("httpx.Client.get")
    def test_create_asset_from_url_minimal_request(
        self, mock_get, client, mock_storage_factory
    ):
        """Test downloading an asset with minimal request (only URL)."""
        # Mock the HTTP response
        mock_response = Mock()
        mock_response.raise_for_status = Mock(return_value=None)
        mock_response.content = b"fake file content"
        mock_response.headers = {"content-type": "application/pdf"}
        mock_get.return_value = mock_response

        request_data = {"url": "https://www.hello.com/document.pdf"}

        response = client.post(
            "/assets/from-url", json={"project_id": "*", **request_data}
        )
        assert response.status_code == 200

        data = response.json()
        assert "asset_id" in data
        assert data["filename"] == "document.pdf"  # Extracted from URL
        assert data["mime_type"] == "application/pdf"


class TestServeAssetRoute:
    def _sign(self, asset_id, client_id="linden", expires_in=3600):
        master_secret = get_settings().master_secret_key
        derived_secret = derive_secret(client_id, master_secret)
        url = sign_serve_url(asset_id, client_id, expires_in, derived_secret)
        return url.removeprefix("/assets/serve/")

    def test_serve_asset_empty_asset_id_returns_400_not_500(self, client):
        """A validly-signed payload with an empty asset id must not 500."""
        payload = self._sign("")

        response = client.get(f"/assets/serve/{payload}")

        assert response.status_code == 400
        assert "asset id" in response.json()["detail"].lower()

    def test_serve_asset_malformed_asset_id_returns_404_not_500(self, client):
        """A validly-signed payload with a non-UUID asset id must not 500."""
        payload = self._sign("not-a-real-uuid")

        response = client.get(f"/assets/serve/{payload}")

        assert response.status_code == 404
        assert "Asset not found" in response.json()["detail"]

    def test_serve_asset_cache_hit_skips_repository(
        self, client, setup_asset, tmp_path
    ):
        """A positive cache hit must serve the asset without querying the repository."""
        storage = LocalStorageBackend(storage_dir=tmp_path)
        (storage.private_dir / str(setup_asset.id)).write_bytes(b"fake bytes")

        underlying = Mock()
        underlying.read.return_value = {
            "found": True,
            "mime_type": setup_asset.mime_type,
            "filename": setup_asset.filename,
        }
        cache = AssetCache(underlying)

        client.app.dependency_overrides[get_storage_backend] = lambda: storage
        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        try:
            with patch.object(AssetRepository, "get_asset") as mock_get_asset:
                payload = self._sign(str(setup_asset.id))
                response = client.get(f"/assets/serve/{payload}")

                assert response.status_code == 200
                mock_get_asset.assert_not_called()
        finally:
            del client.app.dependency_overrides[get_storage_backend]
            del client.app.dependency_overrides[get_asset_cache]

    def test_serve_asset_closes_db_before_returning_response(
        self, client, setup_asset, tmp_path
    ):
        """The DB session must be released as soon as the metadata lookup is
        done, not held open for the duration of the file transfer. FastAPI
        doesn't close `Depends(get_db)` sessions until the full response body
        has been sent, so a slow/streamed response would otherwise hold a
        pooled connection hostage for its entire duration."""
        storage = LocalStorageBackend(storage_dir=tmp_path)
        (storage.private_dir / str(setup_asset.id)).write_bytes(b"fake bytes")

        underlying = Mock()
        underlying.read.return_value = {
            "found": True,
            "mime_type": setup_asset.mime_type,
            "filename": setup_asset.filename,
        }
        cache = AssetCache(underlying)

        mock_db = Mock()

        def override_get_db():
            yield mock_db

        client.app.dependency_overrides[get_storage_backend] = lambda: storage
        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        client.app.dependency_overrides[get_db] = override_get_db
        try:
            payload = self._sign(str(setup_asset.id))
            response = client.get(f"/assets/serve/{payload}")

            assert response.status_code == 200
            mock_db.close.assert_called_once()
        finally:
            del client.app.dependency_overrides[get_storage_backend]
            del client.app.dependency_overrides[get_asset_cache]
            del client.app.dependency_overrides[get_db]

    def test_serve_asset_cache_miss_populates_positive_cache_entry(
        self, client, setup_asset, tmp_path
    ):
        """A cache miss for an existing asset must query the DB once and populate the cache."""
        storage = LocalStorageBackend(storage_dir=tmp_path)
        (storage.private_dir / str(setup_asset.id)).write_bytes(b"fake bytes")

        underlying = Mock()
        underlying.read.return_value = None
        cache = AssetCache(underlying)

        client.app.dependency_overrides[get_storage_backend] = lambda: storage
        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        try:
            payload = self._sign(str(setup_asset.id))
            response = client.get(f"/assets/serve/{payload}")

            assert response.status_code == 200
            underlying.write.assert_called_once_with(
                f"v2:{setup_asset.id}",
                {
                    "found": True,
                    "mime_type": setup_asset.mime_type,
                    "filename": setup_asset.filename,
                },
                ttl=600,
            )
        finally:
            del client.app.dependency_overrides[get_storage_backend]
            del client.app.dependency_overrides[get_asset_cache]

    def test_serve_asset_cache_miss_not_found_populates_negative_cache_entry(
        self, client
    ):
        """A cache miss for a nonexistent asset must cache the negative result."""
        underlying = Mock()
        underlying.read.return_value = None
        cache = AssetCache(underlying)

        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        try:
            missing_id = uuid4()
            payload = self._sign(str(missing_id))
            response = client.get(f"/assets/serve/{payload}")

            assert response.status_code == 404
            underlying.write.assert_called_once_with(
                f"v2:{missing_id}", {"found": False}, ttl=60
            )
        finally:
            del client.app.dependency_overrides[get_asset_cache]

    def _serve_from_s3(self, client, setup_asset, status_code, body, headers=None):
        """GET a signed serve URL with S3 (non-local) storage, where the
        presigned-URL fetch is answered with `status_code`/`body`/`headers`."""
        real_async_client = httpx.AsyncClient

        async def stream_body():
            # An async iterator keeps the mock response un-read, like a real
            # streamed S3 response (bytes content would be pre-consumed).
            yield body

        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                status_code, content=stream_body(), headers=headers
            )
        )

        client.app.dependency_overrides[get_storage_backend] = MockStorageBackend
        try:
            with patch(
                "app.routers.assets.httpx.AsyncClient",
                lambda: real_async_client(transport=transport),
            ):
                payload = self._sign(str(setup_asset.id))
                return client.get(f"/assets/serve/{payload}")
        finally:
            del client.app.dependency_overrides[get_storage_backend]

    def test_serve_asset_s3_streams_bytes_with_long_lived_cache_headers(
        self, client, setup_asset
    ):
        """Email-embedded serve URLs must be cacheable by clients/proxies, and
        S3's validators passed through."""
        response = self._serve_from_s3(
            client,
            setup_asset,
            200,
            b"image bytes",
            headers={"ETag": '"abc"', "Content-Length": "11"},
        )

        assert response.status_code == 200
        assert response.content == b"image bytes"
        assert response.headers["cache-control"] == (
            "public, max-age=31536000, immutable"
        )
        assert response.headers["etag"] == '"abc"'
        assert response.headers["content-length"] == "11"

    def test_serve_asset_s3_missing_object_returns_404_uncached(
        self, client, setup_asset
    ):
        """An S3 404 must not be streamed back as a (cacheable) 200."""
        response = self._serve_from_s3(client, setup_asset, 404, b"<Error/>")

        assert response.status_code == 404
        assert "cache-control" not in response.headers

    def test_serve_asset_s3_upstream_error_returns_502_uncached(
        self, client, setup_asset
    ):
        """Other S3 errors (e.g. an expired presign -> 403) must surface as
        502, never as the asset with immutable cache headers."""
        response = self._serve_from_s3(client, setup_asset, 403, b"<Error/>")

        assert response.status_code == 502
        assert "cache-control" not in response.headers

    @staticmethod
    def _cache_with_filename(filename):
        underlying = Mock()
        underlying.read.return_value = {
            "found": True,
            "mime_type": "image/jpeg",
            "filename": filename,
        }
        return AssetCache(underlying)

    def test_serve_asset_s3_non_latin1_filename_returns_200(self, client, setup_asset):
        """macOS uploads send accented names decomposed (n + U+0303); the
        filename has no Latin-1 form and used to make the serve route 500."""
        cache = self._cache_with_filename(NFD_FILENAME)
        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        try:
            response = self._serve_from_s3(client, setup_asset, 200, b"image bytes")
        finally:
            del client.app.dependency_overrides[get_asset_cache]

        assert response.status_code == 200
        assert response.content == b"image bytes"
        assert response.headers["cache-control"] == (
            "public, max-age=31536000, immutable"
        )
        assert response.headers["content-disposition"] == EXPECTED_DISPOSITION

    def test_serve_asset_local_non_latin1_filename_returns_200(
        self, client, setup_asset, tmp_path
    ):
        storage = LocalStorageBackend(storage_dir=tmp_path)
        (storage.private_dir / str(setup_asset.id)).write_bytes(b"fake bytes")
        cache = self._cache_with_filename(NFD_FILENAME)

        client.app.dependency_overrides[get_storage_backend] = lambda: storage
        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        try:
            payload = self._sign(str(setup_asset.id))
            response = client.get(f"/assets/serve/{payload}")
        finally:
            del client.app.dependency_overrides[get_storage_backend]
            del client.app.dependency_overrides[get_asset_cache]

        assert response.status_code == 200
        assert response.content == b"fake bytes"
        assert response.headers["content-disposition"] == EXPECTED_DISPOSITION
        assert response.headers["cache-control"] == (
            "public, max-age=31536000, immutable"
        )

    def test_serve_asset_s3_failure_before_response_closes_upstream(
        self, client, setup_asset
    ):
        """If building the response fails, the upstream S3 request must not
        have been left open."""
        cache = self._cache_with_filename("photo.png")
        client.app.dependency_overrides[get_asset_cache] = lambda: cache
        clients = []
        real_async_client = httpx.AsyncClient

        def tracking_client():
            c = real_async_client(
                transport=httpx.MockTransport(lambda r: httpx.Response(200))
            )
            clients.append(c)
            return c

        client.app.dependency_overrides[get_storage_backend] = MockStorageBackend
        try:
            with (
                patch("app.routers.assets.httpx.AsyncClient", tracking_client),
                patch(
                    "app.routers.assets.content_disposition",
                    side_effect=RuntimeError("boom"),
                ),
            ):
                payload = self._sign(str(setup_asset.id))
                response = client.get(f"/assets/serve/{payload}")
        finally:
            del client.app.dependency_overrides[get_storage_backend]
            del client.app.dependency_overrides[get_asset_cache]

        assert response.status_code == 500
        assert "boom" not in response.text
        assert all(c.is_closed for c in clients)
