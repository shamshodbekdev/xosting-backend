"""registrar jobs, TLD price catalogue, pricing settings, registrant contacts

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04 17:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("domains") as batch:
        batch.add_column(
            sa.Column("provider", sa.String(16), nullable=False, server_default="auto")
        )
        batch.add_column(sa.Column("job_op", sa.String(16), nullable=True))
        batch.add_column(sa.Column("job_state", sa.String(24), nullable=True))
        batch.add_column(sa.Column("job_years", sa.Integer(), nullable=False, server_default="1"))
        batch.add_column(sa.Column("operation_id", sa.String(64), nullable=True))
        batch.add_column(sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"))
        batch.add_column(sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("last_error", sa.Text(), nullable=True))
        batch.add_column(sa.Column("auth_code", sa.String(64), nullable=True))
        batch.add_column(
            sa.Column("queued_renew_years", sa.Integer(), nullable=False, server_default="0")
        )
        batch.add_column(sa.Column("subscription_id", sa.Uuid(), nullable=True))
        batch.add_column(
            sa.Column("registrar_synced_at", sa.DateTime(timezone=True), nullable=True)
        )
    op.create_index(op.f("ix_domains_job_state"), "domains", ["job_state"], unique=False)
    # orders placed before this release: registration requested, payment not seen yet
    op.execute(
        "UPDATE domains SET job_op = 'register', job_state = 'awaiting_payment', "
        "job_years = years WHERE status = 'pending_registration'"
    )
    op.execute("UPDATE domains SET provider = 'manual' WHERE tld = 'uz'")

    op.create_table(
        "tld_prices",
        sa.Column("tld", sa.String(63), nullable=False),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("cost_register", sa.Numeric(12, 2), nullable=True),
        sa.Column("cost_renew", sa.Numeric(12, 2), nullable=True),
        sa.Column("cost_transfer", sa.Numeric(12, 2), nullable=True),
        sa.Column("cost_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("markup_percent", sa.Numeric(6, 2), nullable=True),
        sa.Column("manual_register", sa.Numeric(14, 0), nullable=True),
        sa.Column("manual_renew", sa.Numeric(14, 0), nullable=True),
        sa.Column("manual_transfer", sa.Numeric(14, 0), nullable=True),
        sa.Column("price_register", sa.Numeric(14, 0), nullable=True),
        sa.Column("price_renew", sa.Numeric(14, 0), nullable=True),
        sa.Column("price_transfer", sa.Numeric(14, 0), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("tld", name=op.f("pk_tld_prices")),
    )
    op.create_table(
        "pricing_settings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("markup_percent", sa.Numeric(6, 2), nullable=False),
        sa.Column("round_to", sa.Integer(), nullable=False),
        sa.Column("rate_mode", sa.String(8), nullable=False),
        sa.Column("manual_rate", sa.Numeric(12, 2), nullable=True),
        sa.Column("cbu_rate", sa.Numeric(12, 2), nullable=True),
        sa.Column("cbu_rate_date", sa.String(16), nullable=True),
        sa.Column("auto_register", sa.Boolean(), nullable=False),
        sa.Column("registrant_mode", sa.String(16), nullable=False),
        sa.Column("company_contact", sa.JSON(), nullable=False),
        sa.Column("company_contact_id", sa.String(64), nullable=True),
        sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_sync_error", sa.Text(), nullable=True),
        sa.Column("sync_requested", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pricing_settings")),
    )
    op.create_table(
        "registrant_contacts",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("data", sa.JSON(), nullable=False),
        sa.Column("registrar_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_registrant_contacts")),
    )


def downgrade() -> None:
    op.drop_table("registrant_contacts")
    op.drop_table("pricing_settings")
    op.drop_table("tld_prices")
    op.drop_index(op.f("ix_domains_job_state"), table_name="domains")
    with op.batch_alter_table("domains") as batch:
        for column in (
            "registrar_synced_at",
            "subscription_id",
            "queued_renew_years",
            "auth_code",
            "last_error",
            "next_attempt_at",
            "attempts",
            "operation_id",
            "job_years",
            "job_state",
            "job_op",
            "provider",
        ):
            batch.drop_column(column)
