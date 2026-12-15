"""Replace draft grants with onboarding grants

Revision ID: 093_remove_draft_grant_status
Revises: 092_add_sandbox_grant_status
Create Date: 2026-12-11

"""

from alembic import op
from alembic_postgresql_enum import TableReference

revision = "093_remove_draft_grant_status"
down_revision = "092_add_sandbox_grant_status"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("UPDATE \"grant\" SET status = 'ONBOARDING' WHERE status = 'DRAFT'")
    op.sync_enum_values(
        enum_schema="public",
        enum_name="grantstatusenum",
        new_values=["ONBOARDING", "LIVE", "SANDBOX"],
        affected_columns=[TableReference(table_schema="public", table_name="grant", column_name="status")],
        enum_values_to_rename=[],
    )


def downgrade() -> None:
    op.sync_enum_values(
        enum_schema="public",
        enum_name="grantstatusenum",
        new_values=["DRAFT", "ONBOARDING", "LIVE", "SANDBOX"],
        affected_columns=[TableReference(table_schema="public", table_name="grant", column_name="status")],
        enum_values_to_rename=[],
    )
