"""Everyone may use the project whose ID is their own user ID (PRD 0007).

Custos is mocked at its client and answers from a set of grants; the database is real.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.cache.asset_cache import AssetCache
from app.models.asset import Asset
from app.routers.utils.dependencies import get_asset_cache

PNG = ("me.png", b"\x89PNG", "image/png")


@pytest.fixture(autouse=True)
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


@pytest.fixture(autouse=True)
def no_redis(client):
    client.app.dependency_overrides[get_asset_cache] = lambda: AssetCache(Mock())
    yield
    del client.app.dependency_overrides[get_asset_cache]


@pytest.fixture
def me(setup_user):
    return str(setup_user.id)


@pytest.fixture
def stored():
    """What an accepted upload would store. Raises, so no storage is needed."""
    mock = Mock(side_effect=HTTPException(status_code=418, detail="accepted"))
    with patch("app.routers.assets.upload_asset", mock):
        yield mock


def _own(db, asset, owner):
    asset.project_id = owner
    db.commit()
    return asset


def test_a_person_reads_lists_and_deletes_their_own_files(
    client, db, custos, me, setup_asset
):
    asset_id = _own(db, setup_asset, me).id

    detail = client.get(f"/assets/{asset_id}")
    assert detail.status_code == 200
    assert detail.json()["project_id"] == me
    assert detail.json()["classification"] == setup_asset.classification
    listing = client.get("/assets", params={"project_id": me})
    assert [item["id"] for item in listing.json()] == [str(asset_id)]
    assert client.delete(f"/assets/{asset_id}").status_code < 300

    db.expire_all()
    assert db.get(Asset, asset_id) is None
    custos.authorize.assert_not_called()


def test_a_person_uploads_a_private_file_to_their_space(client, custos, me, stored):
    response = client.post(
        "/assets",
        files={"file": ("doc.pdf", b"%PDF", "application/pdf")},
        data={"project_id": me},
    )

    assert response.status_code == 418
    assert str(stored.call_args.kwargs["project_id"]) == me
    assert stored.call_args.kwargs["classification"] == "private"
    custos.authorize.assert_not_called()


def test_someone_elses_space_is_closed_even_to_the_uploader(
    client, db, me, setup_asset, stored
):
    other = str(uuid4())
    asset = _own(db, setup_asset, other)
    assert str(asset.user_id) == me

    assert client.get(f"/assets/{asset.id}").status_code == 404
    assert client.get(f"/assets/{asset.id}/content").status_code == 404
    assert client.delete(f"/assets/{asset.id}").status_code == 404
    assert client.get("/assets", params={"project_id": other}).status_code == 403
    upload = client.post("/assets", files={"file": PNG}, data={"project_id": other})
    assert upload.status_code == 403
    stored.assert_not_called()


def test_a_grant_still_opens_someone_elses_space(client, db, custos, setup_asset):
    other = str(uuid4())
    asset = _own(db, setup_asset, other)
    custos.grants.add(("read", other))

    assert client.get(f"/assets/{asset.id}").status_code == 200


def test_an_image_can_be_shareable(client, me, stored):
    response = client.post(
        "/assets",
        files={"file": PNG},
        data={"project_id": me, "visibility": "shareable"},
    )

    assert response.status_code == 418
    assert stored.call_args.kwargs["classification"] == "shareable"


@pytest.mark.parametrize(
    "mime_type",
    ["application/pdf", "text/html", "image/svg+xml", "image/png, text/html"],
)
def test_nothing_else_can_be_shareable(client, me, stored, mime_type):
    response = client.post(
        "/assets",
        files={"file": ("x", b"x", mime_type)},
        data={"project_id": me, "visibility": "shareable"},
    )

    assert response.status_code == 400
    stored.assert_not_called()


@pytest.mark.parametrize("option", ["extract_data", "summarize"])
def test_files_are_not_analyzed(client, me, stored, option):
    with patch("app.routers.assets.resolve_analysis_config"):
        response = client.post(
            "/assets", files={"file": PNG}, data={"project_id": me, option: "true"}
        )

    assert response.status_code == 400
    stored.assert_not_called()


def test_files_are_not_fetched_from_a_url(client, me, stored):
    with patch("app.routers.assets.httpx.Client") as http:
        response = client.post(
            "/assets/from-url",
            json={"url": "https://example.com/a.png", "project_id": me},
        )

    assert response.status_code == 400
    http.assert_not_called()
    stored.assert_not_called()
