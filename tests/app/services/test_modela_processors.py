"""Unit tests for ModelaAnalysisProcessor and ModelaSummarizationProcessor.

All external calls (M2MTokenClient, IdentiesClient, ModelaClient) are mocked
so no live API calls are made.
"""

import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.services.processors.base import ProcessorContext
from app.services.processors.modela import (
    ModelaAnalysisProcessor,
    ModelaSummarizationProcessor,
    _get_delegated_token,
)

USER_ID = uuid.uuid4()
PROJECT_ID = "proj-123"
ASSET_URL = "https://storage.example.com/assets/file.pdf"
CONTENT_TYPE = "application/pdf"

CTX = ProcessorContext(user_id=USER_ID, project_id=PROJECT_ID)


# ---------------------------------------------------------------------------
# _get_delegated_token
# ---------------------------------------------------------------------------


def _mock_m2m_client(access_token: str = "m2m-token"):
    client = MagicMock()
    client.get_token_sync.return_value = MagicMock(access_token=access_token)
    return client


def _mock_identies_client(delegated_token: str = "delegated-token"):
    client = MagicMock()
    client.exchange_token.return_value = MagicMock(access_token=delegated_token)
    return client


@patch("tessera_sdk.infra.m2m_token.M2MTokenClient")
@patch("tessera_sdk.clients.identies.client.IdentiesClient")
def test_get_delegated_token_calls_exchange(mock_identies_cls, mock_m2m_cls):
    mock_m2m_cls.return_value = _mock_m2m_client("base-token")
    mock_identies = _mock_identies_client("user-token")
    mock_identies_cls.return_value = mock_identies

    with patch("app.config.get_settings") as mock_settings:
        mock_settings.return_value = MagicMock(
            modela_audience="https://modela.example.com",
            modela_scope="scan:file summarize:file",
        )
        token = _get_delegated_token(CTX)

    assert token == "user-token"
    mock_identies.exchange_token.assert_called_once_with(
        user_id=str(USER_ID),
        requested_audience="https://modela.example.com",
        requested_scope="scan:file summarize:file",
    )


# ---------------------------------------------------------------------------
# ModelaAnalysisProcessor
# ---------------------------------------------------------------------------


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_analysis_processor_happy_path(mock_client_cls, mock_token):
    scan_data = {"document_type": "driver_license", "confidence": 0.94, "fields": []}
    mock_client = MagicMock()
    mock_client.scan_file.return_value = MagicMock(data=scan_data)
    mock_client_cls.return_value = mock_client

    result = ModelaAnalysisProcessor().process(b"bytes", CONTENT_TYPE, ASSET_URL, CTX)

    assert result == {"extracted_data": scan_data}
    mock_client_cls.assert_called_once_with(api_token="tok", timeout=20)
    mock_client.scan_file.assert_called_once_with(
        file_url=ASSET_URL,
        mime_type=CONTENT_TYPE,
        project_id=PROJECT_ID,
    )


@patch(
    "app.services.processors.modela._get_delegated_token",
    side_effect=Exception("auth error"),
)
def test_analysis_processor_token_failure_returns_empty(mock_token):
    result = ModelaAnalysisProcessor().process(b"bytes", CONTENT_TYPE, ASSET_URL, CTX)
    assert result == {}


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_analysis_processor_scan_failure_returns_empty(mock_client_cls, mock_token):
    mock_client_cls.return_value.scan_file.side_effect = Exception("scan error")

    result = ModelaAnalysisProcessor().process(b"bytes", CONTENT_TYPE, ASSET_URL, CTX)
    assert result == {}


# ---------------------------------------------------------------------------
# ModelaSummarizationProcessor
# ---------------------------------------------------------------------------


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_summarization_processor_happy_path(mock_client_cls, mock_token):
    mock_client = MagicMock()
    mock_client.summarize_file.return_value = MagicMock(
        summary="A California driver license.", model="modela-v1", request_id="req-1"
    )
    mock_client_cls.return_value = mock_client

    result = ModelaSummarizationProcessor().process(
        b"bytes", CONTENT_TYPE, ASSET_URL, CTX
    )

    assert result == {
        "summary": {
            "text": "A California driver license.",
            "provider": "modela",
            "model": "modela-v1",
        }
    }
    mock_client.summarize_file.assert_called_once_with(
        file_url=ASSET_URL,
        mime_type=CONTENT_TYPE,
        project_id=PROJECT_ID,
    )


@patch(
    "app.services.processors.modela._get_delegated_token",
    side_effect=Exception("auth error"),
)
def test_summarization_processor_token_failure_returns_empty(mock_token):
    result = ModelaSummarizationProcessor().process(
        b"bytes", CONTENT_TYPE, ASSET_URL, CTX
    )
    assert result == {}


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_summarization_processor_api_failure_returns_empty(mock_client_cls, mock_token):
    mock_client_cls.return_value.summarize_file.side_effect = Exception("api error")

    result = ModelaSummarizationProcessor().process(
        b"bytes", CONTENT_TYPE, ASSET_URL, CTX
    )
    assert result == {}


# ---------------------------------------------------------------------------
# ProcessorContext threading
# ---------------------------------------------------------------------------


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_project_id_forwarded_to_scan(mock_client_cls, mock_token):
    """project_id from ctx must reach ModelaClient.scan_file, not be hardcoded."""
    mock_client = MagicMock()
    mock_client.scan_file.return_value = MagicMock(data={})
    mock_client_cls.return_value = mock_client

    custom_ctx = ProcessorContext(user_id=USER_ID, project_id="custom-project")
    ModelaAnalysisProcessor().process(b"bytes", CONTENT_TYPE, ASSET_URL, custom_ctx)

    mock_client.scan_file.assert_called_once_with(
        file_url=ASSET_URL, mime_type=CONTENT_TYPE, project_id="custom-project"
    )


# ---------------------------------------------------------------------------
# ModelConfig slug and timeout (tesserahq/vaulta#186)
# ---------------------------------------------------------------------------


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_analysis_processor_forwards_model(mock_client_cls, mock_token):
    mock_client = MagicMock()
    mock_client.scan_file.return_value = MagicMock(data={"schema_version": "will.v1"})
    mock_client_cls.return_value = mock_client

    result = ModelaAnalysisProcessor(model="will-scan").process(
        b"bytes", CONTENT_TYPE, ASSET_URL, CTX
    )

    assert result == {"extracted_data": {"schema_version": "will.v1"}}
    mock_client.scan_file.assert_called_once_with(
        file_url=ASSET_URL,
        mime_type=CONTENT_TYPE,
        project_id=PROJECT_ID,
        model="will-scan",
    )


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_analysis_processor_uses_configured_timeout(mock_client_cls, mock_token):
    mock_client_cls.return_value.scan_file.return_value = MagicMock(data={})

    with patch("app.services.processors.modela._scan_timeout", return_value=120):
        ModelaAnalysisProcessor().process(b"bytes", CONTENT_TYPE, ASSET_URL, CTX)

    mock_client_cls.assert_called_once_with(api_token="tok", timeout=120)


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_summarization_processor_uses_configured_timeout(mock_client_cls, mock_token):
    """Without an explicit timeout the SDK waits only 3 seconds for a summary."""
    mock_client_cls.return_value.summarize_file.return_value = MagicMock(
        summary="s", model="m"
    )

    with patch("app.services.processors.modela._summary_timeout", return_value=90):
        ModelaSummarizationProcessor().process(b"bytes", CONTENT_TYPE, ASSET_URL, CTX)

    mock_client_cls.assert_called_once_with(api_token="tok", timeout=90)


def test_summary_timeout_defaults_to_sixty_seconds():
    from app.config import Settings

    assert Settings.model_fields["modela_summary_timeout"].default == 60


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient")
def test_summarization_processor_forwards_model(mock_client_cls, mock_token):
    mock_client = MagicMock()
    mock_client.summarize_file.return_value = MagicMock(summary="s", model="m")
    mock_client_cls.return_value = mock_client

    ModelaSummarizationProcessor(model="will-summary").process(
        b"bytes", CONTENT_TYPE, ASSET_URL, CTX
    )

    mock_client.summarize_file.assert_called_once_with(
        file_url=ASSET_URL,
        mime_type=CONTENT_TYPE,
        project_id=PROJECT_ID,
        model="will-summary",
    )


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"model": "will-scan"}, "will-scan"),
        ({}, None),
        (None, None),
        ({"model": ""}, None),
        ({"model": "   "}, None),
        ({"model": 3}, None),
    ],
)
def test_modela_model_from_params(params, expected):
    from app.services.processors.factory import modela_model as _modela_model

    assert _modela_model(params) == expected


# ---------------------------------------------------------------------------
# build_processors: the upload's provider / provider_params override
# ---------------------------------------------------------------------------


def _config(provider, params):
    return MagicMock(provider=provider, provider_params=params)


def test_override_without_a_config_runs_modela_with_that_model():
    from app.services.processors.factory import build_processors

    processors = build_processors(
        None, True, False, provider="modela", provider_params={"model": "will-scan"}
    )

    assert len(processors) == 1
    assert isinstance(processors[0], ModelaAnalysisProcessor)
    assert processors[0].model == "will-scan"


def test_override_params_win_over_the_configs():
    from app.services.processors.factory import build_processors

    config = _config("modela", {"model": "from-config"})

    processors = build_processors(
        config, True, False, provider_params={"model": "will-scan"}
    )

    assert processors[0].model == "will-scan"


def test_override_provider_wins_over_the_configs():
    from app.services.processors.factory import build_processors

    config = _config("claude", {"model": "claude-x"})

    processors = build_processors(
        config, True, False, provider="modela", provider_params={"model": "will-scan"}
    )

    assert isinstance(processors[0], ModelaAnalysisProcessor)
    assert processors[0].model == "will-scan"


def test_override_params_merge_with_the_configs_other_params():
    from app.services.processors.factory import build_processors

    config = _config("claude", {"model": "claude-x", "bedrock_region": "eu-west-1"})

    with patch("app.services.analysis.factory.AnalysisFactory.get_backend") as get:
        build_processors(config, True, False, provider_params={"model": "claude-y"})

    get.assert_called_once_with(
        "claude", {"model": "claude-y", "bedrock_region": "eu-west-1"}
    )


def test_without_override_the_config_decides():
    from app.services.processors.factory import build_processors

    processors = build_processors(
        _config("modela", {"model": "from-config"}), True, False
    )

    assert processors[0].model == "from-config"


# ---------------------------------------------------------------------------
# Document type catalog (tesserahq/vaulta#197)
# ---------------------------------------------------------------------------

CATALOG = {
    "country": "ES",
    "types": [
        {
            "key": "es.vehicle.itv_card",
            "label": "Tarjeta ITV",
            "fields": ["license_plate"],
        }
    ],
}


def test_the_uploads_catalog_reaches_the_processor():
    from app.services.processors.factory import build_processors

    config = _config("modela", {"model": "scan"})

    processors = build_processors(
        config, True, False, provider_params={"catalog": CATALOG}
    )

    assert processors[0].model == "scan"
    assert processors[0].catalog == CATALOG


@patch("app.services.processors.modela._get_delegated_token", return_value="tok")
@patch("tessera_sdk.clients.modela.client.ModelaClient._make_request")
def test_the_catalog_is_sent_to_modela(mock_request, mock_token):
    data = {"document_type": "es.vehicle.itv_card", "proposed_type": None}
    mock_request.return_value.json.return_value = {
        "data": data,
        "model": "scan",
        "request_id": "req-1",
    }

    result = ModelaAnalysisProcessor(catalog=CATALOG).process(
        b"bytes", CONTENT_TYPE, ASSET_URL, CTX
    )

    assert result == {"extracted_data": data}
    assert mock_request.call_args.kwargs["data"] == {
        "file_url": ASSET_URL,
        "mime_type": CONTENT_TYPE,
        "catalog": CATALOG,
    }
