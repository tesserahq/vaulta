from fastapi import APIRouter, UploadFile, Depends, HTTPException, Form, Query, Request
from typing import Optional, List, Dict, Any
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from starlette.background import BackgroundTask
from app.storage.base import StorageBackend
from app.storage.factory import StorageFactory
from app.storage.local import LocalStorageBackend
from uuid import UUID
from sqlalchemy.orm import Session
from app.cache.asset_cache import AssetCache
from app.constants.asset import AssetClassification, AssetScope
from app.services.asset_authorization import (
    collection_query,
    get_authorized_asset,
    private_metadata_response,
)
from app.services.project_authorization import GLOBAL_DOMAIN, authorize_asset_action
from app.commands.assets.delete_asset_command import DeleteAssetCommand
from app.db import get_db
from app.services.asset_lookup import get_asset_for_serving
from app.services.asset_upload import ProcessingRequest, upload_asset
from app.schemas.asset import (
    AssetDetail,
    AssetUploadResponse,
    Asset,
)
from app.schemas.common import MessageResponse
from app.models.user import User
from app.repositories.asset_repository import AssetRepository
import json
from pydantic import BaseModel, Field, ValidationError
from tessera_sdk.clients.modela import DocumentTypeCatalog
import os
from datetime import datetime
import httpx
import logging
import tempfile
from urllib.parse import urlparse

from app.utils.auth import get_current_user
from app.utils.content_disposition import content_disposition
from app.utils.token_utils import verify_signed_url
from app.routers.utils.dependencies import (
    get_asset_cache,
    get_validated_file,
    resolve_analysis_config,
)
from app.services.processors.base import ProcessorContext
from app.providers import AnalysisProvider

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/assets", tags=["assets"])


def get_storage_backend() -> StorageBackend:
    """Get the configured storage backend."""
    return StorageFactory.get_backend()


@router.get(
    "", response_model=List[Asset], dependencies=[Depends(private_metadata_response)]
)
def get_all_assets(
    request: Request,
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(
        100, ge=1, le=1000, description="Maximum number of records to return"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    project_id: str | None = Query(None),
    scope: str | None = Query(None),
):
    """
    Get all assets with pagination support.

    Returns a paginated list in the explicitly authorized scope.
    Use skip and limit parameters for pagination.
    """
    asset_repository = AssetRepository(db)
    assets = asset_repository.search(
        query=collection_query(
            request, current_user, project_id, scope, skip=skip, limit=limit
        )
    )

    return assets


@router.get(
    "/{asset_id}",
    response_model=AssetDetail,
    dependencies=[Depends(private_metadata_response)],
)
def get_asset(
    request: Request,
    asset_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get an authorized asset, including extracted_data and summary.

    Uploads that ask for extraction or a summary return in `processing`; poll
    this endpoint until `state` is `completed` or `processing_failed`.

    Reads Postgres directly rather than through the record cache, so the
    decrypted extraction and summary are never written to Redis.
    """
    return get_authorized_asset(request, db, current_user, asset_id)


def _load_serving_metadata(asset_uuid: UUID, db: Session, cache: AssetCache):
    """Look up what serving an asset needs, then release the DB connection.

    FastAPI doesn't close ``Depends(get_db)`` sessions until the full response
    (including a StreamingResponse body) has been sent, so without the close
    the connection would sit checked out of the pool for the entire file
    transfer/S3 fetch instead of just this lookup.
    """
    try:
        return get_asset_for_serving(asset_uuid, AssetRepository(db), cache)
    finally:
        db.close()


@router.get("/serve/{payload}")
async def serve_asset_via_signed_url(
    payload: str,
    storage: StorageBackend = Depends(get_storage_backend),
    db: Session = Depends(get_db),
    cache: AssetCache = Depends(get_asset_cache),
):
    """Serve a file via signed URL payload for public access."""
    try:
        # Verify the signed URL payload and get the asset ID
        asset_id = verify_signed_url(payload)

        try:
            asset_uuid = UUID(asset_id)
        except ValueError:
            raise HTTPException(status_code=404, detail="Asset not found")

        metadata = await run_in_threadpool(
            _load_serving_metadata, asset_uuid, db, cache
        )

        if metadata is None:
            raise HTTPException(status_code=404, detail="Asset not found")

        if isinstance(storage, LocalStorageBackend):
            file_path = storage.private_dir / asset_id

            if not file_path.exists():
                raise HTTPException(status_code=404, detail="Asset not found")

            stat_info = os.stat(file_path)
            last_modified = datetime.fromtimestamp(stat_info.st_mtime)
            etag = f'"{stat_info.st_size}-{int(stat_info.st_mtime)}"'

            return FileResponse(
                file_path,
                media_type=metadata.mime_type,
                headers={
                    "Content-Disposition": content_disposition(metadata.filename),
                    "Cache-Control": "public, max-age=31536000, immutable",
                    "ETag": etag,
                    "Last-Modified": last_modified.strftime(
                        "%a, %d %b %Y %H:%M:%S GMT"
                    ),
                },
            )

        # For S3 and other backends: proxy the bytes through the server.
        # This avoids exposing presigned URLs to clients and works with existing /serve/ tokens.

        # Asset bytes never change for a given id, so serve URLs (e.g. images
        # embedded in emails) can be cached by clients/proxies/CDNs for good.
        # Built before the upstream request is opened, so a failure here
        # can't leak it.
        headers = {
            "Content-Disposition": content_disposition(metadata.filename),
            "Cache-Control": "public, max-age=31536000, immutable",
        }

        presigned_url = await run_in_threadpool(storage.get_url, asset_id)

        # Open the upstream response before committing to a 200, so an S3
        # error isn't streamed back to the client as the asset (and then
        # cached as immutable below).
        s3_client = httpx.AsyncClient()
        try:
            s3_response = await s3_client.send(
                s3_client.build_request("GET", presigned_url), stream=True
            )
        except Exception:
            await s3_client.aclose()
            raise

        async def close_upstream():
            await s3_response.aclose()
            await s3_client.aclose()

        if s3_response.status_code != 200:
            await close_upstream()
            if s3_response.status_code == 404:
                raise HTTPException(status_code=404, detail="Asset not found")
            raise HTTPException(
                status_code=502, detail="Error fetching asset from storage"
            )

        for name in ("Content-Length", "Content-Encoding", "ETag", "Last-Modified"):
            if name in s3_response.headers:
                headers[name] = s3_response.headers[name]

        return StreamingResponse(
            s3_response.aiter_raw(chunk_size=65536),
            media_type=metadata.mime_type,
            headers=headers,
            background=BackgroundTask(close_upstream),
        )

    except HTTPException:
        raise
    except Exception:
        # Public, unauthenticated route: log the cause, don't echo it.
        logger.exception("Error serving asset")
        raise HTTPException(status_code=500, detail="Error serving asset")


@router.get("/download/{token}")
def download_asset(
    token: str,
    storage: StorageBackend = Depends(get_storage_backend),
    db: Session = Depends(get_db),
):
    """Download a private file using a signed token."""
    if not isinstance(storage, LocalStorageBackend):
        raise HTTPException(
            status_code=400,
            detail="Token-based downloads are only supported with local storage",
        )

    try:
        # Verify the token and get the file ID
        asset_id = storage.verify_token(token)

        asset_repository = AssetRepository(db)
        asset = asset_repository.get_asset(UUID(asset_id))

        if not asset:
            raise HTTPException(status_code=404, detail="Asset not found")

        # Get the file path
        file_path = storage.private_dir / asset_id

        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Asset not found")

        return FileResponse(
            file_path,
            media_type=str(asset.mime_type),
            filename=str(asset.filename),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Invalid asset ID: {str(e)}")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error downloading asset: {str(e)}"
        )


class AssetLabels(BaseModel):
    """Labels for asset search."""

    labels: Dict[str, Any]


class AssetQuery(BaseModel):
    """Query parameters for asset search."""

    query: AssetLabels


@router.post(
    "/search",
    response_model=List[Asset],
    dependencies=[Depends(private_metadata_response)],
)
def get_assets_by_labels(
    request: Request,
    query: AssetQuery,
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(
        100, ge=1, le=1000, description="Maximum number of records to return"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    project_id: str | None = Query(None),
    scope: str | None = Query(None),
):
    """
    Get assets based on query parameters.

    The request body should contain search criteria.
    Currently supported criteria:
    - query.labels: Dictionary of labels to search for. Assets must match ALL specified labels.

    Example request body:
    {
        "query": {
            "labels": {
                "status": "active",
                "type": "contract",
                "priority": "high"
            }
        }
    }

    Assets must have ALL the specified labels with matching values to be included in the results.
    """
    if not query.query.labels:
        raise HTTPException(
            status_code=400, detail="Labels must contain at least one key-value pair"
        )

    asset_repository = AssetRepository(db)
    assets = asset_repository.search(
        query=collection_query(
            request,
            current_user,
            project_id,
            scope,
            labels=query.query.labels,
            skip=skip,
            limit=limit,
        )
    )

    return assets


@router.post("", response_model=AssetUploadResponse)
def upload_asset_endpoint(
    request: Request,
    file: UploadFile = Depends(get_validated_file),
    name: Optional[str] = Form(None),
    labels: Optional[str] = Form(None),
    extract_data: bool = Form(False),
    config_id: Optional[UUID] = Form(None),
    provider: Optional[str] = Form(
        None,
        description=(
            "Optional extraction provider for this upload (e.g. 'modela'), "
            "overriding the analysis config's provider."
        ),
    ),
    provider_params: Optional[str] = Form(
        None,
        description=(
            "Optional JSON object merged over the analysis config's "
            'provider_params for this upload, e.g. {"model": "will-scan"}. '
            "With provider 'modela', `catalog` lists the document types to "
            "choose from."
        ),
    ),
    summarize: bool = Form(False),
    project_id: Optional[str] = Form(None),
    scope: str | None = Form(
        None,
        description="Use personal for an explicitly user-owned asset without a project.",
    ),
    visibility: Optional[str] = Form(
        None,
        description=(
            "Access class: 'private' (default) or 'shareable'. 'shareable' makes the "
            "asset reachable by signed serve URL without login."
        ),
    ),
    expires_in: Optional[int] = Form(
        None,
        description=(
            "Optional: request a long-lived signed serve_url (seconds), "
            "for content embedded outside the app (e.g. email images). "
            "Capped server-side by MAX_SERVE_URL_EXPIRY. Omit for the "
            "default short-lived URL."
        ),
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Upload an asset with optional name and labels.
    
    This endpoint accepts multipart form data with the following fields:
    - file: The asset to upload (required)
    - name: Optional custom name for the asset
    - labels: Optional JSON string containing a dictionary of labels
    - extract_data: Optional boolean flag to extract data from the document
    - summarize: Optional boolean flag to generate a prose summary
    - config_id: Optional AnalysisConfig to use (defaults to the default config)
    - provider: Optional extraction provider, overriding the config's
    - provider_params: Optional JSON object merged over the config's
      provider_params, e.g. {"model": "will-scan"} with provider "modela".
      A "catalog" of document types is checked here and passed to Modela

    Extraction and summarization run in the background worker. When either is
    requested the response comes back with state "processing" and no
    extracted_data/summary; poll GET /assets/{asset_id} until state is
    "completed" or "processing_failed".
    - expires_in: Optional seconds; requests a long-lived signed serve_url (e.g. for
      images embedded in outbound emails) instead of the default short-lived URL,
      capped by MAX_SERVE_URL_EXPIRY

    File size limits:
    - Default maximum: 100MB
    - Configurable via MAX_FILE_SIZE_MB environment variable
    
    Example using curl:
    ```bash
    curl -X POST "http://localhost:8000/assets" \
      -H "Authorization: Bearer YOUR_TOKEN" \
      -F "file=@/path/to/file.pdf" \
      -F "name=Custom Name" \
      -F "labels={\"emi\": 1234, \"hello\": \"asdf\"}" \
      -F "extract_data=true"
    ```
    
    Example using Python requests:
    ```python
    import requests
    
    files = {'file': open('file.pdf', 'rb')}
    data = {
        'name': 'Custom Name',
        'labels': json.dumps({'emi': 1234, 'hello': 'asdf'}),
        'extract_data': True
    }
    
    response = requests.post(
        'http://localhost:8000/assets',
        headers={'Authorization': f'Bearer {token}'},
        files=files,
        data=data
    )
    ```
    """
    # Parse labels from JSON string if provided
    parsed_labels = None
    if labels:
        try:
            parsed_labels = json.loads(labels)
            if not isinstance(parsed_labels, dict):
                raise HTTPException(
                    status_code=400, detail="Labels must be a dictionary"
                )
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Invalid labels format")
        except Exception as e:
            raise HTTPException(
                status_code=400, detail=f"Error parsing labels: {str(e)}"
            )

    if scope == AssetScope.PERSONAL and (extract_data or summarize):
        raise HTTPException(400, "Personal assets do not support document processing")
    extraction_override = _parse_extraction_override(provider, provider_params)

    storage = StorageFactory.get_backend()

    # Resolve now so an unknown config_id is a 404 here, and the worker uses the
    # config that was the default at upload time.
    config = (
        resolve_analysis_config(config_id, db) if (extract_data or summarize) else None
    )
    processing = ProcessingRequest(
        extract_data=extract_data,
        summarize=summarize,
        config_id=config.id if config is not None else None,
        provider=extraction_override[0],
        provider_params=extraction_override[1],
        ctx=ProcessorContext(
            user_id=UUID(str(current_user.id)),
            project_id=project_id or "*",
        ),
    )

    project_scope, classification, access_scope = _resolve_upload_scope(
        request, current_user, project_id, visibility, scope
    )

    return upload_asset(
        file=file,
        user_id=UUID(str(current_user.id)),
        db=db,
        storage=storage,
        name=name,
        labels=parsed_labels,
        processing=processing,
        expires_in=expires_in,
        project_id=project_scope,
        classification=classification,
        scope=access_scope,
    )


def _parse_extraction_override(
    provider: Optional[str], provider_params: Optional[str]
) -> tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Validate the upload's provider / provider_params override (400 if bad)."""
    if provider is not None:
        provider = provider.strip() or None
    if provider is not None and provider not in set(AnalysisProvider):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown provider {provider!r}. "
                f"Valid options: {', '.join(AnalysisProvider)}"
            ),
        )

    params: Optional[Dict[str, Any]] = None
    if provider_params is not None and provider_params.strip():
        try:
            params = json.loads(provider_params)
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=400, detail="provider_params must be a JSON object"
            )
        if not isinstance(params, dict):
            raise HTTPException(
                status_code=400, detail="provider_params must be a JSON object"
            )
        _validate_catalog(params.get("catalog"))
    return provider, params


def _validate_catalog(catalog: Any) -> None:
    """Refuse a malformed document type catalog now: the worker could only log it."""
    if catalog is None:
        return
    try:
        DocumentTypeCatalog.model_validate(catalog)
    except ValidationError as e:
        error = e.errors(include_url=False, include_input=False)[0]
        path = ".".join(str(part) for part in ("catalog", *error["loc"]))
        raise HTTPException(
            status_code=400,
            detail=f"provider_params.{path} is invalid: {error['msg']}",
        )


def _resolve_upload_scope(
    request: Request,
    current_user: User,
    project_id: Optional[str],
    visibility: Optional[str],
    scope: str | None = None,
) -> tuple[Optional[UUID], str, str]:
    """Validate and authorize where an upload goes (PRD 0006).

    Personal scope explicitly binds ownership to the authenticated uploader.
    Otherwise every upload names a project, or "*" for global scope, and Custos
    authorizes creation/publication. Return project, classification, and scope.
    """
    classification = _parse_classification(visibility)
    if scope == AssetScope.PERSONAL:
        if project_id is not None:
            raise HTTPException(400, "Personal assets cannot have a project_id")
        # Authenticated owners explicitly create/publish their personal assets.
        # Ownership is assigned server-side; labels cannot select another owner.
        return None, classification, AssetScope.PERSONAL.value
    if scope not in (None, AssetScope.PROJECT, AssetScope.GLOBAL):
        raise HTTPException(400, "scope must be personal, project, or global")
    if project_id is None:
        raise HTTPException(
            status_code=400,
            detail="project_id is required (use '*' for global scope)",
        )
    project_scope = _parse_project_scope(project_id)
    access_scope = AssetScope.GLOBAL if project_scope is None else AssetScope.PROJECT
    if scope is not None and scope != access_scope:
        raise HTTPException(400, "scope does not match project_id")
    user_id = UUID(str(current_user.id))
    domain = GLOBAL_DOMAIN if project_scope is None else str(project_scope)
    authorize_asset_action(request, user_id, domain, "create")
    if classification == AssetClassification.SHAREABLE.value:
        authorize_asset_action(request, user_id, domain, "publish")
    return project_scope, classification, access_scope.value


def _parse_project_scope(project_id: str) -> Optional[UUID]:
    """Return the owning project for an upload; "*" (global scope) is None."""
    if project_id == "*":
        return None
    try:
        return UUID(project_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="project_id must be a UUID or '*'")


def _parse_classification(visibility: Optional[str]) -> str:
    """Return the access class for an upload. Defaults to private."""
    if visibility is None:
        return AssetClassification.PRIVATE.value
    valid = {classification.value for classification in AssetClassification}
    if visibility not in valid:
        raise HTTPException(
            status_code=400,
            detail=f"visibility must be one of: {', '.join(sorted(valid))}",
        )
    return visibility


class AssetDownloadRequest(BaseModel):
    """Request model for downloading assets from URLs."""

    url: str = Field(..., description="URL of the file to download")
    name: Optional[str] = Field(None, description="Optional custom name for the asset")
    labels: Optional[Dict[str, Any]] = Field(
        None, description="Optional labels for the asset"
    )
    project_id: Optional[str] = Field(
        None, description="Owning project UUID, or '*' for global scope (required)"
    )
    scope: str | None = Field(
        None,
        description="Explicit project or global scope; personal assets use direct upload",
    )
    visibility: Optional[str] = Field(
        None, description="'private' (default) or 'shareable'"
    )


@router.post("/from-url", response_model=AssetUploadResponse)
def create_asset_from_url(
    http_request: Request,
    request: AssetDownloadRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Download a file from a URL and create an asset.

    This endpoint downloads a file from the provided URL and creates an asset record.
    The file is downloaded to a temporary location, then processed and stored like
    a regular file upload.

    Args:
        request: AssetDownloadRequest containing the URL and optional metadata

    Returns:
        AssetUploadResponse: Asset information including ID and URL

    Example request:
    ```json
    {
        "url": "https://www.hello.com/some-file.png",
        "name": "My Downloaded File",
        "labels": {
            "source": "external",
            "category": "image"
        }
    }
    ```
    """
    if request.scope == AssetScope.PERSONAL:
        raise HTTPException(400, "Personal assets must be uploaded directly")
    # Scope is checked before the download's broad exception handler below, which
    # would otherwise turn an authorization failure into a 500.
    project_scope, classification, access_scope = _resolve_upload_scope(
        http_request,
        current_user,
        request.project_id,
        request.visibility,
        request.scope,
    )

    # Validate URL
    try:
        parsed_url = urlparse(request.url)
        if not parsed_url.scheme or not parsed_url.netloc:
            raise HTTPException(status_code=400, detail="Invalid URL format")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid URL: {str(e)}")

    # Download the file
    try:
        with httpx.Client(timeout=30.0) as client:
            response = client.get(request.url, follow_redirects=True)
            response.raise_for_status()

            # Get content type and filename from response
            content_type = response.headers.get(
                "content-type", "application/octet-stream"
            )

            # Try to get filename from Content-Disposition header or URL
            filename = None
            content_disposition = response.headers.get("content-disposition", "")
            if "filename=" in content_disposition:
                filename = content_disposition.split("filename=")[1].strip('"')

            if not filename:
                # Extract filename from URL
                filename = os.path.basename(parsed_url.path)
                if not filename or "." not in filename:
                    # Generate filename based on content type
                    extension = (
                        content_type.split("/")[-1] if "/" in content_type else "bin"
                    )
                    filename = f"downloaded_file.{extension}"

            # Create a temporary file to store the downloaded content
            with tempfile.NamedTemporaryFile(delete=False) as temp_file:
                temp_file.write(response.content)
                temp_file_path = temp_file.name

            # Create a file wrapper to make downloaded content compatible with upload_asset
            class DownloadedFileWrapper:
                def __init__(
                    self, file_path: str, filename: str, content_type: str, size: int
                ):
                    self.file_path = file_path
                    self.filename = filename
                    self.content_type = content_type
                    self.size = size
                    self._file = None
                    # Create a file-like object that upload_asset expects
                    self.file = open(file_path, "rb")

                def read(self, size: int = -1):
                    if not self._file:
                        self._file = open(self.file_path, "rb")
                    return self._file.read(size)

                def seek(self, offset: int, whence: int = 0):
                    if not self._file:
                        self._file = open(self.file_path, "rb")
                    return self._file.seek(offset, whence)

                def tell(self):
                    if not self._file:
                        self._file = open(self.file_path, "rb")
                    return self._file.tell()

                def close(self):
                    if self._file:
                        self._file.close()
                        self._file = None
                    if hasattr(self, "file") and self.file:
                        self.file.close()

                def __del__(self):
                    # Clean up temporary file
                    try:
                        if hasattr(self, "file") and self.file:
                            self.file.close()
                        os.unlink(self.file_path)
                    except:
                        pass

            # Create file wrapper for downloaded content
            downloaded_file = DownloadedFileWrapper(
                file_path=temp_file_path,
                filename=filename,
                content_type=content_type,
                size=len(response.content),
            )

            # Use the existing upload logic
            storage = StorageFactory.get_backend()

            return upload_asset(
                file=downloaded_file,
                user_id=UUID(str(current_user.id)),
                db=db,
                storage=storage,
                name=request.name,
                labels=request.labels,
                project_id=project_scope,
                classification=classification,
                scope=access_scope,
            )

    except httpx.HTTPStatusError as e:
        raise HTTPException(
            status_code=400,
            detail=f"Failed to download file from URL: HTTP {e.response.status_code}",
        )
    except httpx.RequestError as e:
        raise HTTPException(
            status_code=400, detail=f"Failed to download file from URL: {str(e)}"
        )
    except Exception as e:
        raise HTTPException(
            status_code=500, detail=f"Error processing downloaded file: {str(e)}"
        )


@router.delete("/{asset_id}", response_model=MessageResponse)
def delete_asset(
    request: Request,
    asset_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    cache: AssetCache = Depends(get_asset_cache),
):
    """
    Delete an asset by ID.

    The caller needs delete access in the asset's authoritative scope.
    Returns a success message with consistent response format.
    """
    asset = get_authorized_asset(request, db, current_user, asset_id, "delete")

    success = DeleteAssetCommand(db, cache=cache).execute(asset.id)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to delete asset")

    return MessageResponse(
        message="Asset deleted successfully", details={"asset_id": str(asset.id)}
    )
