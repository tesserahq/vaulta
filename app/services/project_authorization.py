"""Custos checks for assets in a project (PRD 0006).

An upload may only attach an asset to a project the caller can create assets in.
The global scope ("*", stored as NULL) is a Custos check on the wildcard domain,
which only administrators hold. Failures close the request: if Custos cannot answer,
the request is refused rather than accepted without a check.

The exception is the caller's own personal space, the project whose ID is their user ID
(PRD 0007): they always have it, so Custos isn't asked.
"""

from uuid import UUID

from fastapi import HTTPException, Request, status
from tessera_sdk.clients.custos import CustosClient
from tessera_sdk.config import get_settings

ASSET_RESOURCE = "vaulta.asset"
GLOBAL_DOMAIN = "*"

# What everyone may do in their own personal space. Uploads there have limits of their
# own: see ``_check_personal_upload`` in the assets router.
_PERSONAL_ACTIONS = frozenset({"create", "read", "delete", "publish"})


def is_personal_space(user_id: UUID, domain: str) -> bool:
    """Whether ``domain`` is this user's own space. Anyone else's is not."""
    return domain == str(user_id)


def authorize_asset_action(
    request: Request, user_id: UUID, domain: str, action: str
) -> None:
    """Raise 403 unless the caller may ``action`` assets in ``domain``.

    Custos decides, except in the caller's own personal space.

    ``create`` covers uploads. ``publish`` covers shareable media, which is reachable
    without login, so it is a separate grant (PRD 0006). ``read`` covers listing,
    label search and reads by ID. ``delete`` covers deletion.
    """
    if is_personal_space(user_id, domain) and action in _PERSONAL_ACTIONS:
        return

    settings = get_settings()
    if not settings.custos_api_url:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Custos service not configured",
        )

    token = request.headers.get("Authorization", "").removeprefix("Bearer ")
    custos = CustosClient(base_url=settings.custos_api_url, api_token=token)
    try:
        response = custos.authorize(
            user_id=str(user_id),
            action=action,
            resource=ASSET_RESOURCE,
            domain=domain,
        )
    except Exception:  # noqa: BLE001 - any Custos failure must fail closed
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authorization service unavailable",
        )

    if not response.allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not authorized for this project",
        )
