"""Let's Encrypt state per hosting account

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-03 14:40:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    ("ssl_cert", sa.String(length=255)),
    ("ssl_names", sa.Text()),
    ("ssl_state", sa.String(length=16)),
    ("ssl_updated_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    for name, type_ in COLUMNS:
        op.add_column("hosting_accounts", sa.Column(name, type_, nullable=True))


def downgrade() -> None:
    for name, _ in reversed(COLUMNS):
        op.drop_column("hosting_accounts", name)
