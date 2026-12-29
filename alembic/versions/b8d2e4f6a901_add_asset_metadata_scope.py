"""Add explicit scope without reclassifying existing assets.

Revision ID: b8d2e4f6a901
Revises: a7c3e9d1f2b4

Nullable with no default so previous API/worker writers remain compatible.
"""

import sqlalchemy as sa

from alembic import op

revision = "b8d2e4f6a901"
down_revision = "a7c3e9d1f2b4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("assets", sa.Column("scope", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("assets", "scope")
