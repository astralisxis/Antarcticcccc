"""Browser-bound Telegram challenges and opaque customer sessions.

Revision ID: 0002_customer_auth
Revises: 0001_foundation
"""

import sqlalchemy as sa
from alembic import op

revision = "0002_customer_auth"
down_revision = "0001_foundation"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "telegram_login_challenges",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("browser_hash", sa.String(64), nullable=False),
        sa.Column("telegram_id", sa.BigInteger(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("telegram_id IS NULL OR telegram_id > 0", name="ck_login_telegram_id"),
        sa.CheckConstraint(
            "(approved_at IS NULL AND telegram_id IS NULL) OR (approved_at IS NOT NULL AND telegram_id IS NOT NULL)",
            name="ck_login_approval_identity",
        ),
    )
    op.create_index("ix_telegram_login_challenges_expires_at", "telegram_login_challenges", ["expires_at"])
    op.create_table(
        "customer_sessions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_customer_sessions_user_id", "customer_sessions", ["user_id"])
    op.create_index("ix_customer_sessions_expires_at", "customer_sessions", ["expires_at"])


def downgrade():
    op.drop_table("customer_sessions")
    op.drop_table("telegram_login_challenges")
