"""Metadata access using authoritative scope, independently of signed display.

Project grants, personal delegation, and legacy compatibility are separate.
Permission decisions are never cached across requests.
"""

from typing import NoReturn
from uuid import UUID

from fastapi import HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.constants.asset import AssetScope
from app.models.asset import Asset
from app.models.user import User
from app.repositories.asset_repository import AssetRepository
from app.schemas.asset import AssetSearchQuery
from app.services.project_authorization import authorize_asset_action

PRIVATE_HEADERS = {"Cache-Control": "private, no-store"}
PERSONAL_RESOURCE = "vaulta.personal_asset"
LEGACY_RESOURCE = "vaulta.legacy_asset"


def private_metadata_response(response: Response) -> None:
    response.headers.update(PRIVATE_HEADERS)


def _check(
    request: Request, user: User, action: str, domain: str, resource: str
) -> None:
    try:
        authorize_asset_action(
            request, UUID(str(user.id)), domain, action, resource=resource
        )
    except HTTPException as exc:
        if exc.status_code == 403:
            raise HTTPException(
                404, "Asset not found", headers=PRIVATE_HEADERS
            ) from exc
        exc.headers = {**(exc.headers or {}), **PRIVATE_HEADERS}
        raise


def _missing(request: Request, user: User, action: str) -> NoReturn:
    # Missing UUIDs consult Custos too, preventing outage responses from exposing
    # which UUIDs refer to otherwise forbidden rows.
    _check(request, user, action, "*", "vaulta.asset")
    raise HTTPException(404, "Asset not found", headers=PRIVATE_HEADERS)


def get_authorized_asset(
    request: Request, db: Session, user: User, asset_id: UUID, action: str = "read"
) -> Asset:
    asset = AssetRepository(db).get_asset(asset_id)
    if asset is None:
        _missing(request, user, action)
    if asset.project_id is not None and asset.scope in (None, AssetScope.PROJECT):
        _check(request, user, action, str(asset.project_id), "vaulta.asset")
    elif asset.scope == AssetScope.PERSONAL and asset.project_id is None:
        if asset.user_id is None:
            _missing(request, user, action)
        if asset.user_id != user.id:
            _check(request, user, action, str(asset.user_id), PERSONAL_RESOURCE)
    elif asset.scope == AssetScope.GLOBAL and asset.project_id is None:
        _check(request, user, action, "*", "vaulta.asset")
    elif asset.scope is None and asset.project_id is None:
        _check(request, user, action, "*", LEGACY_RESOURCE)
    else:
        _missing(request, user, action)
    return asset


def collection_query(
    request: Request, user: User, project_id: str | None, scope: str | None, **filters
) -> AssetSearchQuery:
    """Authorize one requested scope and return mandatory repository filters."""
    if scope == AssetScope.PERSONAL and project_id is None:
        return AssetSearchQuery(scope=AssetScope.PERSONAL, user_id=user.id, **filters)
    if scope == AssetScope.LEGACY and project_id is None:
        _check(request, user, "read", "*", LEGACY_RESOURCE)
        return AssetSearchQuery(scope=AssetScope.LEGACY, **filters)
    if project_id == "*" and scope in (None, AssetScope.GLOBAL):
        _check(request, user, "read", "*", "vaulta.asset")
        return AssetSearchQuery(scope=AssetScope.GLOBAL, **filters)
    if project_id and scope in (None, AssetScope.PROJECT):
        try:
            project = UUID(project_id)
        except ValueError as exc:
            raise HTTPException(
                400, "project_id must be a UUID or '*'", headers=PRIVATE_HEADERS
            ) from exc
        _check(request, user, "read", str(project), "vaulta.asset")
        return AssetSearchQuery(scope=AssetScope.PROJECT, project_id=project, **filters)
    raise HTTPException(
        400,
        "Specify project_id, scope=personal, or scope=legacy",
        headers=PRIVATE_HEADERS,
    )
