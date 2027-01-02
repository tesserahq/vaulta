# Architecture

Vaulta is organized into four independent layers. Each layer has a base class (ABC), one or more concrete implementations, and a factory or service that instantiates the right implementation based on configuration.

## Layer map

```
app/
├── storage/
│   ├── base.py          StorageBackend ABC
│   ├── local.py         LocalStorageBackend
│   ├── s3.py            S3StorageBackend
│   └── factory.py       StorageFactory (singleton)
│
├── services/
│   ├── analysis/
│   │   ├── base.py      DocumentAnalysisBackend ABC, AnalysisResult, FieldValue, OcrLine
│   │   ├── local.py     LocalAnalysisBackend
│   │   ├── textract.py  TextractAnalysisBackend
│   │   ├── google_dai.py GoogleDAIAnalysisBackend
│   │   ├── claude_vision.py ClaudeVisionAnalysisBackend
│   │   ├── preprocessor.py  Image normalization (JPEG resize)
│   │   └── factory.py   AnalysisFactory (singleton)
│   │
│   ├── summarization/
│   │   └── claude.py    ClaudeSummarizationService, SummaryResult
│   │
│   ├── processors/
│   │   ├── base.py      AssetProcessor ABC, ProcessorContext
│   │   ├── analysis.py  AnalysisProcessor
│   │   ├── summarization.py SummarizationProcessor
│   │   └── modela.py    ModelaAnalysisProcessor, ModelaSummarizationProcessor
│   │
│   └── asset_upload.py  upload_asset() — orchestrates storage + processors
│
├── providers.py         StorageProvider / AnalysisProvider enums
├── models/
│   └── analysis_config.py  AnalysisConfig ORM model
└── repositories/
    └── analysis_config_repository.py
```

## Storage layer

`StorageBackend` is the only layer without per-upload configuration. The backend is selected once at startup via `STORAGE_BACKEND` (`local` or `s3`) and cached as a singleton by `StorageFactory`.

The local backend writes files to a private directory and issues signed serve tokens. The S3 backend stores files in a bucket and returns presigned URLs.

## Analysis layer

`DocumentAnalysisBackend.analyze(file_bytes, content_type)` returns an `AnalysisResult` with structured fields, OCR lines, document type, and a raw provider response.

Before calling a provider, `preprocessor.py` normalises the input to a JPEG resized to `ANALYSIS_MAX_IMAGE_PX` on its longest side. PDFs are rasterized to a JPEG of the first page.

`AnalysisFactory` caches a singleton for the default provider. When a non-default `AnalysisConfig` is used (different provider or `provider_params`), it always creates a fresh instance so per-config overrides are respected.

## Summarization layer

`ClaudeSummarizationService.summarize(file_bytes, content_type)` sends the file as a native Claude content block (document block for PDFs, image block for images) and returns a `SummaryResult` with the prose text, provider name, and model ID.

There is no factory singleton for summarization — a new service instance is created per request in the router.

## Processor layer

`AssetProcessor` is the composition point. Each processor wraps a backend or service and implements `process(file_bytes, content_type, asset_url, ctx) → dict`. The dict is a partial `AssetUpdate` payload; `upload_asset()` merges results from all processors before writing the final update.

`ProcessorContext` carries `user_id` and `project_id`, which Modela processors use for token exchange and API calls.

## Factory singleton pattern

Both `StorageFactory` and `AnalysisFactory` hold a class-level `_instance`. Call `.reset()` in test teardown when you patch settings, otherwise the cached instance will carry stale config across tests.

## AnalysisConfig

An `AnalysisConfig` row in the database selects which analysis (and, separately, which summarization) provider to use for a given upload. Exactly one row must have `is_default=True` at all times — the repository enforces this invariant and raises `ValueError` (surfaced as HTTP 409) if a request would violate it.

The `config_id` form field on `POST /assets` overrides the default for that specific upload. When omitted, the default config is used.

## Listing and searching assets

`GET /assets` and `POST /assets/search` require a `project_id` query parameter ([PRD 0006](prds/0006-account-scoped-document-authorization.md)):

| `project_id` | Custos check | Returns |
| --- | --- | --- |
| A project UUID | `read` on `vaulta.asset` in that project | That project's assets |
| `*` | `read` on `vaulta.asset` in the wildcard domain | Assets stored without a project, not every asset |
| Missing | None | 400 |

A denied check returns 403, and a Custos failure returns 503. The project filter runs in SQL, before pagination.

A caller's own user ID is also a valid `project_id`: their personal space, where they can always store, read and delete files without a Custos grant ([PRD 0007](prds/0007-personal-space.md)). Files there aren't analyzed or fetched from a URL, and only images can be `shareable`.

## Reading and deleting one asset

`GET /assets/{id}` needs `read`, and `DELETE /assets/{id}` needs `delete`, on `vaulta.asset` in the project that owns the asset. Having uploaded the asset grants neither. An asset without a project is checked on the wildcard domain.

`GET /assets/{id}/content` returns the file itself under the same `read` rule, checked on every request. Responses are `private, no-store`, so a member who loses access is refused the next time. A service that can read many projects should pass the `project_id` it is acting for: a file in any other project is then a 404, even though the service itself could read it.

Assets uploaded before projects existed have no `project_id`. `python -m app.cli.assign_asset_projects` records it from a list a product makes from its own records, as PRD 0006 requires. It only reports unless given `--apply`, never changes an existing project, and leaves assets alone when their uploader or `account_id` label disagrees with the list.

`GET /assets/serve/{payload}` needs no login, so it sends only `shareable` assets, and legacy ones with no classification, which keeps links in old emails working. A `private` asset is a 404 there even with a valid signature.

Uploads are untrusted, so this route and `/assets/serve` send `nosniff`, and sandbox every type with a Content-Security-Policy, except an exact list of PDF, image, audio and video types that can't run scripts and that browsers couldn't show sandboxed.

An asset the caller may not access returns 404, the same as one that doesn't exist. A Custos failure returns 503 for every ID, so an outage doesn't reveal which assets exist either.
