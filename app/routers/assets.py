from fastapi import APIRouter, UploadFile, Depends, HTTPException, Form, Query, Request
from typing import Optional, List, Dict, Any
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response, StreamingResponse
from starlette.background import BackgroundTask
from app.storage.base import StorageBackend
from app.storage.factory import StorageFactory
from app.storage.local import LocalStorageBackend
from uuid import UUID
from sqlalchemy.orm import Session
from app.cache.asset_cache import AssetCache, AssetServeMetadata
from app.constants.asset import AssetClassification
from app.services.asset_access import get_authorized_asset
from app.services.project_authorization import (
    GLOBAL_DOMAIN,
    authorize_asset_action,
    is_personal_space,
)
from app.commands.assets.delete_asset_command import DeleteAssetCommand
from app.db import get_db
from app.services.asset_lookup import get_asset_for_serving
from app.services.asset_upload import ProcessingRequest, upload_asset
from app.schemas.asset import (
    AssetDetail,
    AssetSearchQuery,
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


# Types that can't run scripts, and that browsers couldn't show if sandboxed. Compared
# with the whole declared type: browsers read "image/png, text/html" as HTML, so never
# match on a prefix or a parsed part.
_INERT_TYPES = frozenset(
    {
        "application/pdf",
        "image/avif",
        "image/bmp",
        "image/gif",
        "image/heic",
        "image/heif",
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/tiff",
        "image/webp",
        "audio/aac",
        "audio/mp4",
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
        "audio/webm",
        "video/mp4",
        "video/mpeg",
        "video/ogg",
        "video/quicktime",
        "video/webm",
    }
)


# What a person may make shareable in their own space (PRD 0007): images that can't run
# scripts.
_PERSONAL_SHAREABLE_TYPES = frozenset(
    mime_type for mime_type in _INERT_TYPES if mime_type.startswith("image/")
)


def _untrusted_content_headers(mime_type: str) -> Dict[str, str]:
    """Stop an uploaded file from running scripts on the origin that shows it.

    Uploads are untrusted, and so is the type the uploader declared. A browser may not
    guess another type, and everything outside ``_INERT_TYPES`` is sandboxed.
    """
    headers = {"X-Content-Type-Options": "nosniff"}
    if mime_type.lower() not in _INERT_TYPES:
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; style-src 'unsafe-inline'"
        )
    return headers


def get_storage_backend() -> StorageBackend:
    """Get the configured storage backend."""
    return StorageFactory.get_backend()


@router.get("", response_model=List[Asset])
def get_all_assets(
    request: Request,
    project_id: Optional[str] = Query(
        None,
        description="Project UUID, or '*' for assets without a project (required)",
    ),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(
        100, ge=1, le=1000, description="Maximum number of records to return"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get a project's assets with pagination support.

    The caller needs `read` on `vaulta.asset` in the project. `project_id=*`
    lists assets without a project and needs the grant on the wildcard domain.
    Use skip and limit parameters for pagination.
    """
    project_scope = _authorize_listing(request, current_user, project_id)
    asset_repository = AssetRepository(db)
    assets = asset_repository.search(
        query=AssetSearchQuery(
            project_id=project_scope,
            global_scope=project_scope is None,
            skip=skip,
            limit=limit,
        )
    )

    return assets


@router.get("/{asset_id}", response_model=AssetDetail)
def get_asset(
    request: Request,
    asset_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Get a specific asset by UUID, including extracted_data and summary.

    The caller needs `read` on `vaulta.asset` in the asset's project. An asset the
    caller may not read returns 404, the same as one that doesn't exist.

    Uploads that ask for extraction or a summary return in `processing`; poll
    this endpoint until `state` is `completed` or `processing_failed`.

    Reads Postgres directly, never a cache, so the
    decrypted extraction and summary are never written to Redis.
    """
    return get_authorized_asset(request, db, current_user, asset_id, "read")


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


async def _stored_file_response(
    storage: StorageBackend,
    asset_id: str,
    metadata: AssetServeMetadata,
    cache_control: str,
) -> Response:
    """Send an asset's bytes. The caller has already decided who may have them."""
    # Built before the upstream request is opened, so a failure here can't leak it.
    headers = {
        "Content-Disposition": content_disposition(metadata.filename),
        "Cache-Control": cache_control,
        **_untrusted_content_headers(metadata.mime_type),
    }

    if isinstance(storage, LocalStorageBackend):
        file_path = storage.private_dir / asset_id

        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Asset not found")

        stat_info = os.stat(file_path)
        last_modified = datetime.fromtimestamp(stat_info.st_mtime)
        headers["ETag"] = f'"{stat_info.st_size}-{int(stat_info.st_mtime)}"'
        headers["Last-Modified"] = last_modified.strftime("%a, %d %b %Y %H:%M:%S GMT")
        return FileResponse(file_path, media_type=metadata.mime_type, headers=headers)

    # For S3 and other backends: proxy the bytes through the server, so clients
    # never see a presigned URL.
    presigned_url = await run_in_threadpool(storage.get_url, asset_id)

    # Open the upstream response before committing to a 200, so an S3 error isn't
    # streamed back to the client as the asset (and cached, on the public route).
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
        raise HTTPException(status_code=502, detail="Error fetching asset from storage")

    for name in ("Content-Length", "Content-Encoding", "ETag", "Last-Modified"):
        if name in s3_response.headers:
            headers[name] = s3_response.headers[name]

    return StreamingResponse(
        s3_response.aiter_raw(chunk_size=65536),
        media_type=metadata.mime_type,
        headers=headers,
        background=BackgroundTask(close_upstream),
    )


def _authorize_content(
    request: Request,
    db: Session,
    user: User,
    asset_id: UUID,
    expected_project: Optional[UUID],
) -> AssetServeMetadata:
    """Authorize reading a file, then release the DB connection.

    Reads Postgres, not the serve cache: the project must be the current one. The
    close is for the same reason as in ``_load_serving_metadata``.
    """
    try:
        asset = get_authorized_asset(request, db, user, asset_id, "read")
        if expected_project is not None and asset.project_id != expected_project:
            raise HTTPException(status_code=404, detail="Asset not found")
        return AssetServeMetadata(
            mime_type=str(asset.mime_type), filename=str(asset.filename)
        )
    finally:
        db.close()


@router.get("/{asset_id}/content", response_class=Response)
async def get_asset_content(
    request: Request,
    asset_id: UUID,
    project_id: Optional[UUID] = Query(
        None,
        description=(
            "Send the file only if it belongs to this project. For a service that can "
            "read many projects and is acting for one of them."
        ),
    ),
    storage: StorageBackend = Depends(get_storage_backend),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Download a file's bytes, signed in.

    The caller needs `read` on `vaulta.asset` in the asset's project, checked on
    every request. An asset the caller may not read returns 404, the same as one
    that doesn't exist.
    """
    metadata = await run_in_threadpool(
        _authorize_content, request, db, current_user, asset_id, project_id
    )
    try:
        return await _stored_file_response(
            storage,
            str(asset_id),
            metadata,
            # Nothing may keep a copy, so losing access denies the next request.
            "private, no-store",
        )
    except HTTPException:
        raise
    except Exception:
        # The cause can hold a presigned URL: log it, don't echo it.
        logger.exception("Error sending asset content")
        raise HTTPException(status_code=500, detail="Error sending asset content")


@router.get("/serve/{payload}")
async def serve_asset_via_signed_url(
    payload: str,
    storage: StorageBackend = Depends(get_storage_backend),
    db: Session = Depends(get_db),
    cache: AssetCache = Depends(get_asset_cache),
):
    """Serve a shareable file to anyone who has its signed URL.

    A private asset returns 404 even when the signature is valid: a signature isn't a
    login (PRD 0006). Its readers use ``GET /assets/{asset_id}/content``.
    """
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

        if (
            metadata is None
            or metadata.classification == AssetClassification.PRIVATE.value
        ):
            raise HTTPException(status_code=404, detail="Asset not found")

        # Asset bytes never change for a given id, so serve URLs (e.g. images
        # embedded in emails) can be cached by clients/proxies/CDNs for good.
        return await _stored_file_response(
            storage,
            asset_id,
            metadata,
            "public, max-age=31536000, immutable",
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


@router.post("/search", response_model=List[Asset])
def get_assets_by_labels(
    request: Request,
    query: AssetQuery,
    project_id: Optional[str] = Query(
        None,
        description="Project UUID, or '*' for assets without a project (required)",
    ),
    skip: int = Query(0, ge=0, description="Number of records to skip"),
    limit: int = Query(
        100, ge=1, le=1000, description="Maximum number of records to return"
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Get a project's assets based on query parameters.

    `project_id` is required and authorized as in `GET /assets`.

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

    project_scope = _authorize_listing(request, current_user, project_id)
    asset_repository = AssetRepository(db)
    assets = asset_repository.search(
        query=AssetSearchQuery(
            project_id=project_scope,
            global_scope=project_scope is None,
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
            "Needs visibility 'shareable': a private asset isn't served by URL. "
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

    project_scope, classification = _resolve_upload_scope(
        request, current_user, project_id, visibility
    )
    _check_personal_upload(
        current_user,
        project_scope,
        classification,
        mime_type=file.content_type or "",
        analyze=extract_data or summarize,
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


def _authorize_listing(
    request: Request, current_user: User, project_id: Optional[str]
) -> Optional[UUID]:
    """Authorize reading a project's assets and return the scope to filter by.

    None means the global scope (assets without a project), never "no filter".
    """
    project_scope = _parse_project_scope(project_id)
    domain = GLOBAL_DOMAIN if project_scope is None else str(project_scope)
    authorize_asset_action(request, UUID(str(current_user.id)), domain, "read")
    return project_scope


def _resolve_upload_scope(
    request: Request,
    current_user: User,
    project_id: Optional[str],
    visibility: Optional[str],
) -> tuple[Optional[UUID], str]:
    """Validate and authorize where an upload goes (PRD 0006).

    Every upload names a project, or "*" for global scope. Custos decides whether the
    caller may create assets there; a Custos failure refuses the upload.
    Returns the owning project (None for global scope) and the access class.
    """
    project_scope = _parse_project_scope(project_id)
    classification = _parse_classification(visibility)
    user_id = UUID(str(current_user.id))
    domain = GLOBAL_DOMAIN if project_scope is None else str(project_scope)
    authorize_asset_action(request, user_id, domain, "create")
    if classification == AssetClassification.SHAREABLE.value:
        authorize_asset_action(request, user_id, domain, "publish")
    return project_scope, classification


def _check_personal_upload(
    current_user: User,
    project_scope: Optional[UUID],
    classification: str,
    mime_type: str,
    analyze: bool,
) -> None:
    """Refuse what the caller's own space isn't for (400). See PRD 0007.

    Everyone who can sign in has one without being granted anything, so it only stores
    files, and only images can be reached without login.
    """
    if not is_personal_space(UUID(str(current_user.id)), str(project_scope)):
        return
    if analyze:
        raise HTTPException(
            status_code=400, detail="Files in a personal space can't be analyzed"
        )
    if (
        classification == AssetClassification.SHAREABLE.value
        and mime_type.lower() not in _PERSONAL_SHAREABLE_TYPES
    ):
        raise HTTPException(
            status_code=400,
            detail="Only images can be shareable in a personal space",
        )


def _parse_project_scope(project_id: Optional[str]) -> Optional[UUID]:
    """Return the project a request names; "*" (global scope) is None.

    A missing project is refused rather than treated as "*".
    """
    if project_id is None:
        raise HTTPException(
            status_code=400,
            detail="project_id is required (use '*' for global scope)",
        )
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
    # Scope is checked before the download's broad exception handler below, which
    # would otherwise turn an authorization failure into a 500.
    project_scope, classification = _resolve_upload_scope(
        http_request, current_user, request.project_id, request.visibility
    )
    if is_personal_space(UUID(str(current_user.id)), str(project_scope)):
        raise HTTPException(
            status_code=400,
            detail="Upload the file: a personal space can't fetch one from a URL",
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

    The caller needs `delete` on `vaulta.asset` in the asset's project; uploading it
    is not enough. An asset the caller may not delete returns 404, the same as one
    that doesn't exist.
    """
    get_authorized_asset(request, db, current_user, asset_id, "delete")

    success = DeleteAssetCommand(db, cache=cache).execute(asset_id)
    if not success:
        raise HTTPException(status_code=500, detail="Failed to delete asset")

    return MessageResponse(
        message="Asset deleted successfully", details={"asset_id": str(asset_id)}
    )
