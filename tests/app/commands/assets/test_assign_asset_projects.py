"""Recording the project of assets that were uploaded before projects existed."""

import io
from contextlib import contextmanager
from unittest.mock import patch
from uuid import uuid4

import pytest

from app.cli import assign_asset_projects
from app.commands.assets.assign_asset_projects_command import (
    AssignAssetProjectsCommand,
)
from app.repositories.asset_repository import AssetRepository
from app.schemas.project_assignment import AssetUsage, AssignmentOutcome

PROJECT = uuid4()


@pytest.fixture
def usage(test_asset):
    return AssetUsage(
        asset_id=test_asset.id,
        project_ids=[PROJECT],
        allowed_uploader_ids=[test_asset.user_id],
    )


def _outcome(db, usage, apply=True):
    [result] = AssignAssetProjectsCommand(db).execute([usage], apply=apply)
    return result.outcome


def test_report_only_writes_nothing(db, test_asset, usage):
    assert _outcome(db, usage, apply=False) == AssignmentOutcome.ASSIGN
    db.refresh(test_asset)
    assert test_asset.project_id is None


def test_apply_records_the_project_and_nothing_else(db, test_asset, usage):
    assert _outcome(db, usage) == AssignmentOutcome.ASSIGN
    db.refresh(test_asset)
    assert test_asset.project_id == PROJECT
    # Still legacy, so links that were already sent keep working.
    assert test_asset.classification is None
    assert _outcome(db, usage) == AssignmentOutcome.ALREADY_SET


@pytest.mark.parametrize("reviewed", [False, True])
def test_an_existing_project_is_never_changed(db, test_asset, usage, reviewed):
    other = uuid4()
    test_asset.project_id = other
    db.commit()
    usage.reviewed = reviewed

    assert _outcome(db, usage) == AssignmentOutcome.OTHER_PROJECT
    assert AssetRepository(db).assign_project(test_asset.id, PROJECT) is False
    db.refresh(test_asset)
    assert test_asset.project_id == other


def test_used_by_several_projects_is_left_alone(db, test_asset, usage):
    usage.project_ids.append(uuid4())
    usage.reviewed = True

    assert _outcome(db, usage) == AssignmentOutcome.SEVERAL_PROJECTS
    db.refresh(test_asset)
    assert test_asset.project_id is None


def test_a_label_for_another_project_is_left_for_review(db, test_asset, usage):
    test_asset.labels = {"account_id": str(uuid4())}
    db.commit()

    assert _outcome(db, usage) == AssignmentOutcome.LABEL_DIFFERS
    usage.reviewed = True
    assert _outcome(db, usage) == AssignmentOutcome.ASSIGN


def test_an_uploader_from_outside_is_left_for_review(db, test_asset, usage):
    usage.allowed_uploader_ids = [uuid4()]

    assert _outcome(db, usage) == AssignmentOutcome.UPLOADER_UNKNOWN
    db.refresh(test_asset)
    assert test_asset.project_id is None


def test_a_missing_asset_is_reported(db, usage):
    usage.asset_id = uuid4()

    assert _outcome(db, usage) == AssignmentOutcome.NOT_FOUND


def _run(db, text, *args):
    @contextmanager
    def session():
        yield db

    with (
        patch.object(assign_asset_projects, "session_scope", session),
        patch("sys.stdin", io.StringIO(text)),
    ):
        return assign_asset_projects.main(list(args))


def test_cli_only_writes_with_apply(db, test_asset, usage, capsys):
    line = usage.model_dump_json() + "\n"

    assert _run(db, line) == 0
    db.refresh(test_asset)
    assert test_asset.project_id is None
    assert "report only" in capsys.readouterr().out

    assert _run(db, line, "--apply") == 0
    db.refresh(test_asset)
    assert test_asset.project_id == PROJECT


def test_cli_writes_nothing_when_a_line_is_invalid(db, test_asset, usage):
    with pytest.raises(ValueError):
        _run(db, usage.model_dump_json() + "\nnot json\n", "--apply")
    db.refresh(test_asset)
    assert test_asset.project_id is None
