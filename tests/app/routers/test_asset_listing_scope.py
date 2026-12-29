"""Listing and label search are limited to a project Custos authorizes (PRD 0006).

Custos is mocked at its client; the database and SQL filters are real.
"""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

LABELS = {"kind": "scoped"}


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
        api.authorize.return_value.allowed = True
        yield api


@pytest.fixture(params=["list", "search"])
def fetch(request, client):
    """Call either collection endpoint; both must behave the same."""

    def call(**params):
        if request.param == "list":
            return client.get("/assets", params=params)
        return client.post(
            "/assets/search", params=params, json={"query": {"labels": LABELS}}
        )

    return call


@pytest.fixture
def assets(db, setup_asset, setup_another_asset, test_asset):
    """One asset in each of two projects, and one without a project."""
    setup_asset.project_id = uuid4()
    setup_another_asset.project_id = uuid4()
    for asset in (setup_asset, setup_another_asset, test_asset):
        asset.labels = LABELS
    db.commit()
    return SimpleNamespace(
        mine=setup_asset, foreign=setup_another_asset, unowned=test_asset
    )


def _ids(response):
    assert response.status_code == 200, response.text
    return [row["id"] for row in response.json()]


def test_missing_project_is_refused_before_custos(fetch, assets, custos):
    response = fetch()

    assert response.status_code == 400
    assert "project_id is required" in response.json()["detail"]
    custos.authorize.assert_not_called()


@pytest.mark.parametrize("project_id", ["", "not-a-uuid"])
def test_invalid_project_is_refused_before_custos(fetch, assets, custos, project_id):
    assert fetch(project_id=project_id).status_code == 400
    custos.authorize.assert_not_called()


def test_returns_only_the_authorized_project(fetch, client, assets, custos):
    project_id = str(assets.mine.project_id)

    assert _ids(fetch(project_id=project_id)) == [str(assets.mine.id)]
    custos.authorize.assert_called_once_with(
        user_id=str(client.app.state.test_user.id),
        action="read",
        resource="vaulta.asset",
        domain=project_id,
    )


def test_member_sees_assets_another_member_uploaded(fetch, client, assets, custos):
    assert assets.foreign.user_id != client.app.state.test_user.id

    response = fetch(project_id=str(assets.foreign.project_id))

    assert _ids(response) == [str(assets.foreign.id)]


def test_denied_project_returns_nothing_even_to_the_uploader(fetch, assets, custos):
    custos.authorize.return_value.allowed = False

    response = fetch(project_id=str(assets.mine.project_id))

    assert response.status_code == 403
    assert str(assets.mine.id) not in response.text


def test_wildcard_is_checked_and_excludes_project_assets(fetch, assets, custos):
    ids = _ids(fetch(project_id="*"))

    assert custos.authorize.call_args.kwargs["domain"] == "*"
    assert str(assets.unowned.id) in ids
    assert str(assets.mine.id) not in ids
    assert str(assets.foreign.id) not in ids


def test_custos_failure_refuses_the_request(fetch, assets, custos):
    custos.authorize.side_effect = TimeoutError("internal host")

    response = fetch(project_id=str(assets.mine.project_id))

    assert response.status_code == 503
    assert "internal host" not in response.text


def test_project_filter_runs_before_pagination(fetch, db, assets, custos):
    project_id = str(assets.foreign.project_id)

    assert _ids(fetch(project_id=project_id, limit=1)) == [str(assets.foreign.id)]
    assert _ids(fetch(project_id=project_id, limit=1, skip=1)) == []
