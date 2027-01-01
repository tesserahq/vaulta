from typing import Iterable, List, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.asset import Asset
from app.repositories.asset_repository import AssetRepository
from app.schemas.project_assignment import (
    AssetUsage,
    AssignmentOutcome,
    ProjectAssignment,
)

ACCOUNT_LABEL = "account_id"


class AssignAssetProjectsCommand:
    """Record the project of assets uploaded before projects existed (PRD 0006).

    The project comes from the product's records. A project gives its members access,
    so anything that disagrees with those records is reported and left alone. An
    asset that already has a project is never changed.
    """

    def __init__(self, db: Session):
        self.db = db
        self.asset_repository = AssetRepository(db)

    def execute(
        self, usages: Iterable[AssetUsage], *, apply: bool = False
    ) -> List[ProjectAssignment]:
        """Return what happens to each asset. Nothing is written without ``apply``."""
        results = [self._decide(usage) for usage in usages]
        if apply:
            try:
                for result in results:
                    if result.outcome == AssignmentOutcome.ASSIGN:
                        self.asset_repository.assign_project(
                            result.asset_id, result.project_id
                        )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return results

    def _decide(self, usage: AssetUsage) -> ProjectAssignment:
        project_id: Optional[UUID] = (
            usage.project_ids[0] if len(usage.project_ids) == 1 else None
        )
        return ProjectAssignment(
            asset_id=usage.asset_id,
            project_id=project_id,
            outcome=self._outcome(
                self.asset_repository.get_asset(usage.asset_id), usage, project_id
            ),
        )

    def _outcome(
        self, asset: Optional[Asset], usage: AssetUsage, project_id: Optional[UUID]
    ) -> AssignmentOutcome:
        if asset is None:
            return AssignmentOutcome.NOT_FOUND
        if project_id is None:
            return AssignmentOutcome.SEVERAL_PROJECTS
        if asset.project_id is not None:
            return (
                AssignmentOutcome.ALREADY_SET
                if asset.project_id == project_id
                else AssignmentOutcome.OTHER_PROJECT
            )
        if not usage.reviewed:
            label = (asset.labels or {}).get(ACCOUNT_LABEL)
            if label and str(label) != str(project_id):
                return AssignmentOutcome.LABEL_DIFFERS
            if asset.user_id not in usage.allowed_uploader_ids:
                return AssignmentOutcome.UPLOADER_UNKNOWN
        return AssignmentOutcome.ASSIGN
