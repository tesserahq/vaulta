"""Real database permission tests, mocking only external Custos/storage/cache."""

from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

import pytest

from app.cache.asset_cache import AssetCache
from app.models.asset import Asset
from app.routers.utils.dependencies import get_asset_cache
from app.storage.factory import StorageFactory


@pytest.fixture
def custos():
    with (
        patch(
            "app.services.project_authorization.get_settings",
            return_value=SimpleNamespace(custos_api_url="https://custos.invalid"),
        ),
        patch("app.services.project_authorization.CustosClient") as factory,
    ):
        api = factory.return_value
        api.authorize.return_value.allowed = False
        yield api


@pytest.fixture
def project_asset(db, setup_another_asset):
    setup_another_asset.scope = "project"
    setup_another_asset.project_id = uuid4()
    setup_another_asset.classification = "private"
    db.commit()
    return setup_another_asset


def test_project_read_uses_persisted_scope_and_returns_processing_results(
    client, db, project_asset, custos
):
    project_asset.extracted_data = {"document_type": "passport"}
    project_asset.summary = {"text": "A document."}
    db.commit()
    custos.authorize.return_value.allowed = True
    response = client.get(
        f"/assets/{project_asset.id}", params={"project_id": str(uuid4())}
    )
    assert response.status_code == 200
    assert response.json()["extracted_data"] == {"document_type": "passport"}
    assert response.json()["summary"] == {"text": "A document."}
    assert response.headers["cache-control"] == "private, no-store"
    custos.authorize.assert_called_once_with(
        user_id=str(client.app.state.test_user.id),
        action="read",
        resource="vaulta.asset",
        domain=str(project_asset.project_id),
    )


def test_explicit_service_project_grant_allows_non_uploader(
    client, project_asset, test_user, custos
):
    client.app.state.test_user = test_user
    custos.authorize.return_value.allowed = True
    assert client.get(f"/assets/{project_asset.id}").status_code == 200
    assert custos.authorize.call_args.kwargs["user_id"] == str(test_user.id)


def test_uploader_has_no_project_bypass(
    client, project_asset, setup_another_user, custos
):
    client.app.state.test_user = setup_another_user
    response = client.get(f"/assets/{project_asset.id}")
    assert response.status_code == 404
    assert response.json() == {"detail": "Asset not found"}


def test_membership_removal_denies_next_read(client, project_asset, custos):
    custos.authorize.return_value.allowed = True
    assert client.get(f"/assets/{project_asset.id}").status_code == 200
    custos.authorize.return_value.allowed = False
    assert client.get(f"/assets/{project_asset.id}").status_code == 404
    assert custos.authorize.call_count == 2


def test_personal_owner_requires_no_project_grant(client, setup_asset, custos):
    response = client.get(f"/assets/{setup_asset.id}")
    assert response.status_code == 200
    assert response.json()["scope"] == "personal"
    custos.authorize.assert_not_called()


@pytest.mark.parametrize("allowed", [False, True])
def test_personal_delegation_has_a_separate_owner_domain(
    client, setup_another_asset, custos, allowed
):
    custos.authorize.return_value.allowed = allowed
    response = client.get(f"/assets/{setup_another_asset.id}")
    assert response.status_code == (200 if allowed else 404)
    assert custos.authorize.call_args.kwargs["resource"] == "vaulta.personal_asset"
    assert custos.authorize.call_args.kwargs["domain"] == str(
        setup_another_asset.user_id
    )


@pytest.mark.parametrize("classification", [None, "private", "shareable"])
@pytest.mark.parametrize("allowed", [False, True])
def test_null_project_is_legacy_even_for_uploader(
    client, db, setup_asset, custos, classification, allowed
):
    setup_asset.scope = None
    setup_asset.classification = classification
    db.commit()
    custos.authorize.return_value.allowed = allowed
    assert client.get(f"/assets/{setup_asset.id}").status_code == (
        200 if allowed else 404
    )
    assert custos.authorize.call_args.kwargs["resource"] == "vaulta.legacy_asset"
    assert custos.authorize.call_args.kwargs["domain"] == "*"


def test_global_asset_requires_explicit_global_permission(
    client, db, setup_another_asset, custos
):
    setup_another_asset.scope = "global"
    db.commit()
    custos.authorize.return_value.allowed = True
    assert client.get(f"/assets/{setup_another_asset.id}").status_code == 200
    assert custos.authorize.call_args.kwargs["resource"] == "vaulta.asset"
    assert custos.authorize.call_args.kwargs["domain"] == "*"


@pytest.mark.parametrize("existing", [True, False])
def test_outage_response_does_not_reveal_existence(
    client, project_asset, custos, existing
):
    custos.authorize.side_effect = TimeoutError("internal infrastructure detail")
    response = client.get(f"/assets/{project_asset.id if existing else uuid4()}")
    assert response.status_code == 503
    assert response.json() == {"detail": "Authorization service unavailable"}
    assert response.headers["cache-control"] == "private, no-store"


def test_project_asset_without_uploader_still_serializes(
    client, db, project_asset, custos
):
    project_asset.user_id = None
    db.commit()
    custos.authorize.return_value.allowed = True
    response = client.get(f"/assets/{project_asset.id}")
    assert response.status_code == 200
    assert response.json()["user_id"] is None


def test_read_does_not_grant_delete(client, project_asset, custos):
    custos.authorize.side_effect = lambda **kw: SimpleNamespace(
        allowed=kw["action"] == "read"
    )
    assert client.get(f"/assets/{project_asset.id}").status_code == 200
    assert client.delete(f"/assets/{project_asset.id}").status_code == 404


def test_project_delete_allows_explicitly_permitted_non_uploader(
    client, project_asset, custos
):
    custos.authorize.return_value.allowed = True
    client.app.dependency_overrides[get_asset_cache] = lambda: AssetCache(Mock())
    assert client.delete(f"/assets/{project_asset.id}").status_code == 200
    assert custos.authorize.call_args.kwargs["action"] == "delete"


@pytest.mark.parametrize("search", [False, True])
def test_collection_requires_explicit_scope(client, custos, search):
    response = (
        client.post("/assets/search", json={"query": {"labels": {"type": "pdf"}}})
        if search
        else client.get("/assets")
    )
    assert response.status_code == 400
    custos.authorize.assert_not_called()


def test_personal_list_does_not_include_other_owners(
    client, setup_asset, setup_another_asset, custos
):
    response = client.get("/assets", params={"scope": "personal"})
    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [str(setup_asset.id)]
    custos.authorize.assert_not_called()


@pytest.mark.parametrize("old_writer", [False, True])
def test_project_filter_precedes_pagination_and_search(
    client, db, project_asset, setup_asset, custos, old_writer
):
    if old_writer:
        project_asset.scope = None
        db.commit()
    custos.authorize.return_value.allowed = True
    params = {"project_id": str(project_asset.project_id), "limit": 1}
    responses = [
        client.get("/assets", params=params),
        client.post(
            "/assets/search", params=params, json={"query": {"labels": {"type": "pdf"}}}
        ),
    ]
    for response in responses:
        assert response.status_code == 200
        assert [row["id"] for row in response.json()] == [str(project_asset.id)]
    assert custos.authorize.call_count == 2


def test_personal_upload_assigns_owner_server_side(client, db, custos):
    storage = Mock()
    storage.get_url.return_value = "https://storage.invalid/avatar"
    with (
        patch.object(StorageFactory, "get_backend", return_value=storage),
        patch(
            "app.cache.factory.AssetCacheFactory.get_cache",
            return_value=AssetCache(Mock()),
        ),
    ):
        response = client.post(
            "/assets",
            files={"file": ("avatar.png", b"image", "image/png")},
            data={
                "scope": "personal",
                "visibility": "shareable",
                "labels": '{"user_id": "other"}',
            },
        )
    assert response.status_code == 200
    asset = db.get(Asset, UUID(response.json()["asset_id"]))
    assert (asset.scope, asset.project_id, asset.user_id, asset.classification) == (
        "personal",
        None,
        client.app.state.test_user.id,
        "shareable",
    )
    custos.authorize.assert_not_called()


def test_personal_scope_cannot_override_project(client, custos):
    response = client.post(
        "/assets",
        files={"file": ("image.png", b"image", "image/png")},
        data={"scope": "personal", "project_id": str(uuid4())},
    )
    assert response.status_code == 400
    custos.authorize.assert_not_called()


@pytest.mark.parametrize("operation", ["extract_data", "summarize"])
def test_personal_upload_does_not_invoke_wildcard_processing(
    client, db, custos, operation
):
    response = client.post(
        "/assets",
        files={"file": ("doc.pdf", b"document", "application/pdf")},
        data={"scope": "personal", operation: "true"},
    )
    assert response.status_code == 400
    assert db.query(Asset).count() == 0
    custos.authorize.assert_not_called()


def test_personal_scope_does_not_grant_url_import(client, custos):
    with patch("app.routers.assets.httpx.Client.get") as download:
        response = client.post(
            "/assets/from-url",
            json={"scope": "personal", "url": "https://example.invalid/avatar.png"},
        )
    assert response.status_code == 400
    download.assert_not_called()
    custos.authorize.assert_not_called()
