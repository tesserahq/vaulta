"""Downloading a file signed in needs `read` in the project that owns it (PRD 0006).

Custos is mocked at its client and answers from a set of grants; the database and the
files on disk are real.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import pytest

from app.cache.asset_cache import AssetCache
from app.config import get_settings
from app.models.asset import Asset
from app.routers.assets import get_storage_backend
from app.routers.utils.dependencies import get_asset_cache
from app.storage.local import LocalStorageBackend
from app.utils.token_utils import derive_secret, sign_serve_url

PROJECT = uuid4()


@pytest.fixture
def custos():
    """Custos with no grants. Add (action, domain) pairs to ``custos.grants``."""
    with (
        patch(
            "app.services.project_authorization.get_settings",
            return_value=SimpleNamespace(custos_api_url="https://custos.invalid"),
        ),
        patch("app.services.project_authorization.CustosClient") as factory,
    ):
        api = factory.return_value
        api.grants = set()
        api.authorize.side_effect = lambda *, user_id, action, resource, domain: (
            SimpleNamespace(allowed=(action, domain) in api.grants)
        )
        yield api


@pytest.fixture
def storage(client, tmp_path):
    backend = LocalStorageBackend(storage_dir=tmp_path)
    client.app.dependency_overrides[get_storage_backend] = lambda: backend
    yield backend
    del client.app.dependency_overrides[get_storage_backend]


@pytest.fixture
def stored(db, setup_another_asset, storage):
    """A colleague's file in PROJECT."""
    setup_another_asset.project_id = PROJECT
    db.commit()
    (storage.private_dir / str(setup_another_asset.id)).write_bytes(b"file bytes")
    return SimpleNamespace(
        id=setup_another_asset.id, mime_type=setup_another_asset.mime_type
    )


def _content(client, asset_id):
    return client.get(f"/assets/{asset_id}/content")


def test_reader_gets_the_file_and_nothing_may_keep_it(client, stored, custos):
    custos.grants = {("read", str(PROJECT))}

    response = _content(client, stored.id)

    assert response.status_code == 200
    assert response.content == b"file bytes"
    assert response.headers["content-type"].startswith(stored.mime_type)
    assert response.headers["cache-control"] == "private, no-store"


@pytest.fixture(params=["content", "serve"])
def headers_for(request, client, db, stored, custos):
    """Response headers for a file of a given type, on each route that shows files."""
    custos.grants = {("read", str(PROJECT))}
    client.app.dependency_overrides[get_asset_cache] = lambda: AssetCache(
        Mock(read=Mock(return_value=None))
    )

    def get(mime_type):
        db.get(Asset, stored.id).mime_type = mime_type
        db.commit()
        url = f"/assets/{stored.id}/content"
        if request.param == "serve":
            secret = derive_secret("app", get_settings().master_secret_key)
            url = sign_serve_url(str(stored.id), "app", 60, secret)
        response = client.get(url)
        assert response.status_code == 200
        return response.headers

    yield get
    del client.app.dependency_overrides[get_asset_cache]


@pytest.mark.parametrize(
    "mime_type",
    [
        "text/html",
        "IMAGE/SVG+XML",
        "image/svg+xml; charset=utf-8",
        "application/xml",
        "?",
        "image/png, text/html",
        "image/png;a=b, text/html",
    ],
)
def test_uploaded_markup_cannot_run_on_the_origin_that_shows_it(headers_for, mime_type):
    headers = headers_for(mime_type)

    assert headers["x-content-type-options"] == "nosniff"
    policy = [part.strip() for part in headers["content-security-policy"].split(";")]
    assert "sandbox" in policy
    assert "default-src 'none'" in policy


@pytest.mark.parametrize("mime_type", ["application/pdf", "image/png", "video/mp4"])
def test_browsers_can_show_pdfs_and_media(headers_for, mime_type):
    headers = headers_for(mime_type)

    assert "content-security-policy" not in headers
    assert headers["x-content-type-options"] == "nosniff"


def test_losing_access_refuses_the_next_request(client, stored, custos):
    custos.grants = {("read", str(PROJECT))}
    assert _content(client, stored.id).status_code == 200

    custos.grants = set()

    assert _content(client, stored.id).status_code == 404


def test_refused_and_missing_files_look_the_same(client, stored, custos):
    custos.grants = {("read", str(uuid4())), ("delete", str(PROJECT))}

    refused, missing = _content(client, stored.id), _content(client, uuid4())

    assert refused.status_code == missing.status_code == 404
    assert refused.json() == missing.json()


def test_service_acting_for_one_project_cannot_get_anothers_file(
    client, stored, custos
):
    other = uuid4()
    custos.grants = {("read", str(PROJECT)), ("read", str(other))}

    def fetch(project):
        url = f"/assets/{stored.id}/content"
        return client.get(url, params={"project_id": str(project)})

    assert fetch(PROJECT).status_code == 200
    assert fetch(other).status_code == 404


def test_custos_failure_refuses_the_file(client, stored, custos):
    custos.authorize.side_effect = TimeoutError("internal host")

    response = _content(client, stored.id)

    assert response.status_code == 503
    assert "internal host" not in response.text


class _RemoteStorage:
    def get_url(self, asset_id):
        return f"https://bucket.invalid/{asset_id}?X-Amz-Signature=secret"


@pytest.fixture
def from_s3(client, stored, custos):
    """Request the file with S3 storage, whose reply is ``handler``'s."""
    custos.grants = {("read", str(PROJECT))}
    real_client = httpx.AsyncClient

    def call(handler):
        transport = httpx.MockTransport(handler)
        client.app.dependency_overrides[get_storage_backend] = _RemoteStorage
        with patch(
            "app.routers.assets.httpx.AsyncClient",
            lambda: real_client(transport=transport),
        ):
            return _content(client, stored.id)

    return call


async def _body(data):
    yield data


def test_s3_file_is_streamed_without_exposing_its_url(from_s3):
    response = from_s3(lambda _: httpx.Response(200, content=_body(b"s3 bytes")))

    assert (response.status_code, response.content) == (200, b"s3 bytes")
    assert response.headers["cache-control"] == "private, no-store"
    assert "X-Amz" not in str(response.headers)


@pytest.mark.parametrize(("upstream", "expected"), [(404, 404), (403, 502)])
def test_s3_error_is_not_sent_as_the_file(from_s3, upstream, expected):
    response = from_s3(
        lambda _: httpx.Response(upstream, content=_body(b"<Error>key</Error>"))
    )

    assert response.status_code == expected
    assert "<Error>" not in response.text


def test_unreachable_s3_does_not_leak_the_signed_url(from_s3):
    def fail(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    response = from_s3(fail)

    assert response.status_code == 500
    assert "X-Amz" not in response.text
