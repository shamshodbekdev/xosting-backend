"""free subdomain per hosting account

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03 13:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "hosting_accounts", sa.Column("free_subdomain", sa.String(length=253), nullable=True)
    )
    op.create_unique_constraint(
        op.f("uq_hosting_accounts_free_subdomain"), "hosting_accounts", ["free_subdomain"]
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("uq_hosting_accounts_free_subdomain"), "hosting_accounts", type_="unique"
    )
    op.drop_column("hosting_accounts", "free_subdomain")
