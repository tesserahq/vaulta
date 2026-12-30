"""Reading or deleting one asset needs a grant in the project that owns it (PRD 0006).

Custos is mocked at its client and answers from a set of grants; the database is real.
"""

from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from app.cache.asset_cache import AssetCache
from app.models.asset import Asset
from app.routers.utils.dependencies import get_asset_cache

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


@pytest.fixture(autouse=True)
def no_redis(client):
    """Deleting invalidates the cache; keep that out of Redis."""
    client.app.dependency_overrides[get_asset_cache] = lambda: AssetCache(Mock())
    yield
    del client.app.dependency_overrides[get_asset_cache]


@pytest.fixture(params=[("GET", "read"), ("DELETE", "delete")], ids=["get", "delete"])
def operation(request, client):
    """Both by-ID operations; each needs its own action and nothing else."""
    method, action = request.param
    return SimpleNamespace(
        action=action,
        other={"read": "delete", "delete": "read"}[action],
        call=lambda asset_id: client.request(method, f"/assets/{asset_id}"),
    )


@pytest.fixture
def mine(db, setup_asset):
    setup_asset.project_id = PROJECT
    db.commit()
    return setup_asset


@pytest.fixture
def colleagues(db, setup_another_asset):
    setup_another_asset.project_id = PROJECT
    db.commit()
    return setup_another_asset


def _exists(db, asset_id):
    db.expire_all()
    return db.query(Asset).filter(Asset.id == asset_id).count() == 1


def test_grant_covers_an_asset_another_member_uploaded(
    operation, client, colleagues, custos
):
    assert colleagues.user_id != client.app.state.test_user.id
    custos.grants = {(operation.action, str(PROJECT))}

    assert operation.call(colleagues.id).status_code == 200
    custos.authorize.assert_called_once_with(
        user_id=str(client.app.state.test_user.id),
        action=operation.action,
        resource="vaulta.asset",
        domain=str(PROJECT),
    )


def test_uploader_without_a_grant_is_refused(operation, client, db, mine, custos):
    assert mine.user_id == client.app.state.test_user.id
    asset_id = mine.id

    assert operation.call(asset_id).status_code == 404
    assert _exists(db, asset_id)


def test_grant_elsewhere_or_for_another_action_is_refused(operation, db, mine, custos):
    asset_id = mine.id
    custos.grants = {
        (operation.action, str(uuid4())),
        (operation.other, str(PROJECT)),
    }

    assert operation.call(asset_id).status_code == 404
    assert _exists(db, asset_id)


def test_denied_and_missing_assets_look_the_same(operation, mine, custos):
    denied = operation.call(mine.id)
    missing = operation.call(uuid4())

    assert (denied.status_code, denied.json()) == (missing.status_code, missing.json())


def test_missing_asset_is_404_even_with_every_grant(operation, custos):
    custos.grants = {(operation.action, "*")}

    assert operation.call(uuid4()).status_code == 404


def test_custos_failure_does_not_reveal_which_assets_exist(operation, db, mine, custos):
    asset_id = mine.id
    custos.authorize.side_effect = TimeoutError("internal host")

    real, missing = operation.call(asset_id), operation.call(uuid4())

    assert real.status_code == missing.status_code == 503
    assert real.json() == missing.json()
    assert "internal host" not in real.text
    assert _exists(db, asset_id)


def test_asset_without_a_project_needs_the_wildcard_grant(
    operation, setup_asset, custos
):
    asset_id = setup_asset.id
    assert setup_asset.project_id is None
    custos.grants = {(operation.action, str(PROJECT))}
    assert operation.call(asset_id).status_code == 404

    custos.grants = {(operation.action, "*")}
    assert operation.call(asset_id).status_code == 200


def test_a_permitted_read_does_not_open_the_asset_to_later_callers(
    client, mine, custos
):
    custos.grants = {("read", str(PROJECT))}
    assert client.get(f"/assets/{mine.id}").status_code == 200

    custos.grants = set()
    assert client.get(f"/assets/{mine.id}").status_code == 404
