from enum import StrEnum
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel


class AssetUsage(BaseModel):
    """Which projects use an asset, according to the product's own records."""

    asset_id: UUID
    project_ids: List[UUID]
    allowed_uploader_ids: List[UUID] = []
    """Users who belong, or once belonged, to those projects."""
    reviewed: bool = False
    """An operator confirmed the project, so the uploader and label aren't compared."""


class AssignmentOutcome(StrEnum):
    ASSIGN = "assign"
    ALREADY_SET = "already_set"
    """The asset has this project."""

    # Left alone: an operator has to look.
    OTHER_PROJECT = "other_project"
    SEVERAL_PROJECTS = "several_projects"
    LABEL_DIFFERS = "label_differs"
    UPLOADER_UNKNOWN = "uploader_unknown"
    """The uploader isn't one of the project's people."""
    NOT_FOUND = "not_found"


class ProjectAssignment(BaseModel):
    asset_id: UUID
    outcome: AssignmentOutcome
    project_id: Optional[UUID] = None
