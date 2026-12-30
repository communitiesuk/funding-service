"""Add grant sandbox status

Revision ID: 092_add_sandbox_grant_status
Revises: 091_collection_audit_event
Create Date: 2026-12-03

"""

from alembic import op
from alembic_postgresql_enum import TableReference

revision = "092_add_sandbox_grant_status"
down_revision = "091_collection_audit_event"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.sync_enum_values(
        enum_schema="public",
        enum_name="grantstatusenum",
        new_values=["DRAFT", "ONBOARDING", "LIVE", "SANDBOX"],
        affected_columns=[TableReference(table_schema="public", table_name="grant", column_name="status")],
        enum_values_to_rename=[],
    )


def downgrade() -> None:
    op.execute("""UPDATE "grant" SET status = 'DRAFT' WHERE status = 'SANDBOX'""")
    op.sync_enum_values(
        enum_schema="public",
        enum_name="grantstatusenum",
        new_values=["DRAFT", "ONBOARDING", "LIVE"],
        affected_columns=[TableReference(table_schema="public", table_name="grant", column_name="status")],
        enum_values_to_rename=[],
    )
