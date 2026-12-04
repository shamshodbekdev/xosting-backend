"""Stop selling .uz: the upstream registrar does not offer it and xosting.net does not
register it by hand.

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(sa.text("UPDATE tld_prices SET enabled = false WHERE tld = 'uz'"))


def downgrade() -> None:
    op.execute(sa.text("UPDATE tld_prices SET enabled = true WHERE tld = 'uz'"))
