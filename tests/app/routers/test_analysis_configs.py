import pytest

from app.models.analysis_config import AnalysisConfig
from app.providers import ANALYSIS_PROVIDER_LABELS, AnalysisProvider


class TestAnalysisConfigRouter:
    def test_list_analysis_providers(self, client):
        response = client.get("/analysis-configs/providers")
        assert response.status_code == 200
        data = response.json()
        assert data["total"] == len(AnalysisProvider)
        assert data["items"] == [
            {"id": provider.value, "label": ANALYSIS_PROVIDER_LABELS[provider]}
            for provider in AnalysisProvider
        ]


SECRETS = {
    "api_key": "sk-live-secret",
    "aws_access_key_id": "AKIAEXAMPLE",
    "aws_secret_access_key": "aws-live-secret",
}
REDACTED_SECRETS = {key: "[redacted]" for key in SECRETS}


@pytest.fixture
def config(db):
    record = AnalysisConfig(
        name="Claude",
        provider="claude",
        is_default=False,
        provider_params={**SECRETS, "model": "m"},
    )
    db.add(record)
    db.commit()
    return record


def stored_params(db, config_id):
    db.expire_all()
    return db.get(AnalysisConfig, config_id).provider_params


class TestAnalysisConfigSecrets:
    def assert_redacted(self, response, status_code=200):
        assert response.status_code == status_code
        for secret in SECRETS.values():
            assert secret not in response.text

    def test_reads_never_return_secrets(self, client, db, config):
        listed = client.get("/analysis-configs", params={"size": 100})
        self.assert_redacted(listed)
        shown = client.get(f"/analysis-configs/{config.id}")
        self.assert_redacted(shown)

        expected = {**REDACTED_SECRETS, "model": "m"}
        assert shown.json()["provider_params"] == expected
        items = {item["id"]: item for item in listed.json()["items"]}
        assert items[str(config.id)]["provider_params"] == expected
        # Extraction reads the row, which must keep the real credentials.
        assert stored_params(db, config.id) == {**SECRETS, "model": "m"}

    def test_create_stores_but_does_not_return_secrets(self, client, db):
        response = client.post(
            "/analysis-configs",
            json={"name": "New", "provider": "claude", "provider_params": SECRETS},
        )
        self.assert_redacted(response, 201)
        assert response.json()["provider_params"] == REDACTED_SECRETS
        assert stored_params(db, response.json()["id"]) == SECRETS

    def test_portal_edit_round_trip_keeps_secrets(self, client, db, config):
        """vaulta-portal's edit page always sends all four fields back."""
        shown = client.get(f"/analysis-configs/{config.id}").json()
        body = {k: shown[k] for k in ("provider", "is_default", "provider_params")}
        body["name"] = "Renamed"
        body["provider_params"]["model"] = "m2"

        response = client.patch(f"/analysis-configs/{config.id}", json=body)

        self.assert_redacted(response)
        assert response.json()["name"] == "Renamed"
        assert stored_params(db, config.id) == {**SECRETS, "model": "m2"}

    def test_update_without_params_keeps_secrets(self, client, db, config):
        response = client.patch(f"/analysis-configs/{config.id}", json={"name": "X"})
        self.assert_redacted(response)
        assert stored_params(db, config.id) == {**SECRETS, "model": "m"}

    def test_update_can_replace_and_remove_secrets(self, client, db, config):
        response = client.patch(
            f"/analysis-configs/{config.id}",
            json={"provider_params": {"api_key": "sk-new"}},
        )
        assert response.status_code == 200
        assert response.json()["provider_params"] == {"api_key": "[redacted]"}
        assert stored_params(db, config.id) == {"api_key": "sk-new"}

    def test_placeholder_is_never_stored_as_a_secret(self, client, db, config):
        params = {"password": "[redacted]"}
        created = client.post(
            "/analysis-configs",
            json={"name": "New", "provider": "claude", "provider_params": params},
        )
        updated = client.patch(
            f"/analysis-configs/{config.id}", json={"provider_params": params}
        )
        for response in (created, updated):
            assert response.status_code == 400
            # The portal shows a string detail as is.
            assert "provider_params.password" in response.json()["detail"]
        assert stored_params(db, config.id) == {**SECRETS, "model": "m"}
