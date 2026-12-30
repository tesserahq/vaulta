"""Access to one asset by ID, authorized in the project that owns it (PRD 0006)."""

from uuid import UUID

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app.models.asset import Asset
from app.models.user import User
from app.repositories.asset_repository import AssetRepository
from app.services.project_authorization import GLOBAL_DOMAIN, authorize_asset_action


def get_authorized_asset(
    request: Request, db: Session, user: User, asset_id: UUID, action: str
) -> Asset:
    """Return the asset if Custos lets the caller ``action`` it, else raise 404.

    An asset without a project is checked on the wildcard domain. So is an asset that
    doesn't exist: skipping the check would tell the two apart whenever Custos is
    down (503 for a real asset, 404 for a made-up ID).
    """
    not_found = HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found"
    )
    asset = AssetRepository(db).get_asset(asset_id)
    project_id = asset.project_id if asset is not None else None
    domain = GLOBAL_DOMAIN if project_id is None else str(project_id)
    try:
        authorize_asset_action(request, UUID(str(user.id)), domain, action)
    except HTTPException as error:
        if error.status_code == status.HTTP_403_FORBIDDEN:
            raise not_found from error
        raise
    if asset is None:
        raise not_found
    return asset
