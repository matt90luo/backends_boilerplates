"""add wallet check constraints and operational indexes

Revision ID: 0002_constraints_and_indexes
Revises: 0001_initial
Create Date: 2026-12-03
"""

from __future__ import annotations

from alembic import op

revision = "0002_constraints_and_indexes"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_check_constraint("ck_wallets_balance_non_negative", "wallets", "balance >= 0")
    op.create_check_constraint("ck_wallets_reserved_non_negative", "wallets", "reserved >= 0")
    op.create_index("ix_credit_ledger_invocation", "credit_ledger", ["invocation_id"])
    op.create_index("ix_invocations_status_created", "invocations", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_invocations_status_created", table_name="invocations")
    op.drop_index("ix_credit_ledger_invocation", table_name="credit_ledger")
    op.drop_constraint("ck_wallets_reserved_non_negative", "wallets", type_="check")
    op.drop_constraint("ck_wallets_balance_non_negative", "wallets", type_="check")
