from enum import Enum


class AssetState(Enum):
    """Asset states throughout its lifecycle."""

    PENDING = "pending"  # Asset record created, asset upload not started
    UPLOADING = "uploading"  # Asset upload in progress
    PROCESSING = "processing"  # Stored; extraction/summary running in the worker
    COMPLETED = "completed"  # Stored, and any requested processing finished
    PROCESSING_FAILED = "processing_failed"  # Stored, but extraction/summary failed
    FAILED = "failed"  # Asset upload failed; the file may not be stored


class AssetClassification(Enum):
    """Access class for an asset (PRD 0006).

    Legacy rows created before classification existed have a NULL value and are
    treated as shareable by the serve endpoint only.
    """

    PRIVATE = "private"  # Intended for access within the asset's recorded scope
    SHAREABLE = "shareable"  # Intentionally reachable by signed serve URL


class AssetScope(str, Enum):
    """Metadata scope; legacy is read-only compatibility."""

    PROJECT = "project"
    PERSONAL = "personal"
    GLOBAL = "global"
    LEGACY = "legacy"
