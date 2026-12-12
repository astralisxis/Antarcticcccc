"""Initial persistent foundation. No payments or external purchases are performed.

Revision ID: 0001_foundation
"""

import sqlalchemy as sa
from alembic import op

revision = "0001_foundation"
down_revision = None
branch_labels = None
depends_on = None


def ident():
    return sa.Column("id", sa.String(36), primary_key=True)


def created():
    return sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())


def ref(name, target, *, primary_key=False, nullable=False):
    return sa.Column(name, sa.String(36), sa.ForeignKey(target, ondelete="RESTRICT"), primary_key=primary_key, nullable=nullable)


def upgrade():
    op.create_table("users", ident(), created(),
        sa.Column("disabled", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table("auth_identities", ident(), ref("user_id", "users.id"),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("subject", sa.String(255), nullable=False), created(),
        sa.UniqueConstraint("provider", "subject", name="uq_identity_provider_subject"),
        sa.UniqueConstraint("user_id", "provider", name="uq_identity_user_provider"),
        sa.CheckConstraint("provider IN ('telegram', 'google')", name="ck_identity_provider"))
    op.create_index("ix_auth_identities_user_id", "auth_identities", ["user_id"])
    op.create_table("wallets", ref("user_id", "users.id", primary_key=True),
        sa.Column("balance_kopecks", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("reserved_kopecks", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.CheckConstraint("balance_kopecks >= 0", name="ck_wallet_balance_nonnegative"),
        sa.CheckConstraint("reserved_kopecks >= 0 AND reserved_kopecks <= balance_kopecks", name="ck_wallet_reserve"))
    op.create_table("ledger_entries", ident(), ref("user_id", "users.id"),
        sa.Column("amount_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("operation_key", sa.String(255), nullable=False), created(),
        sa.UniqueConstraint("operation_key", name="uq_ledger_operation"),
        sa.CheckConstraint("amount_kopecks != 0", name="ck_ledger_nonzero"))
    op.create_index("ix_ledger_entries_user_id", "ledger_entries", ["user_id"])
    op.create_table("catalog_lots", ident(),
        sa.Column("title", sa.String(255), nullable=False),
        sa.Column("market_filters", sa.JSON(), nullable=False),
        sa.Column("price_rules", sa.JSON(), nullable=False),
        sa.Column("visible", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("availability_checked_at", sa.DateTime(timezone=True)), created())
    op.create_table("orders", ident(), ref("user_id", "users.id"), ref("lot_id", "catalog_lots.id"),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("price_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("market_item_id", sa.BigInteger()), created(),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_order_user_key"),
        sa.UniqueConstraint("market_item_id", name="uq_order_market_item"),
        sa.CheckConstraint("price_kopecks > 0", name="ck_order_positive_price"),
        sa.CheckConstraint("status IN ('pending', 'reserved', 'purchasing', 'reconciling', 'purchased', 'delivered', 'failed', 'refunded')", name="ck_order_status"))
    op.create_index("ix_orders_user_id", "orders", ["user_id"])
    op.create_table("topup_intents", ident(), ref("user_id", "users.id"),
        sa.Column("credit_kopecks", sa.BigInteger(), nullable=False), created(),
        sa.CheckConstraint("credit_kopecks > 0", name="ck_topup_positive_credit"))
    op.create_index("ix_topup_intents_user_id", "topup_intents", ["user_id"])
    op.create_table("payment_attempts", ident(), ref("intent_id", "topup_intents.id"),
        sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("provider_invoice_id", sa.String(255)),
        sa.Column("asset", sa.String(16), nullable=False),
        sa.Column("expected_amount", sa.Numeric(38, 18), nullable=False),
        sa.Column("credit_kopecks", sa.BigInteger(), nullable=False),
        sa.Column("fee_kopecks", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("quote", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="created"),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False), created(),
        sa.UniqueConstraint("provider", "provider_invoice_id", name="uq_payment_provider_invoice"),
        sa.CheckConstraint("expected_amount > 0", name="ck_payment_expected_positive"),
        sa.CheckConstraint("credit_kopecks > 0 AND fee_kopecks >= 0", name="ck_payment_credit_fee"))
    op.create_index("ix_payment_attempts_intent_id", "payment_attempts", ["intent_id"])
    op.create_table("incoming_payments", ident(), ref("attempt_id", "payment_attempts.id", nullable=True),
        sa.Column("provider", sa.String(24), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("asset", sa.String(16), nullable=False),
        sa.Column("amount", sa.Numeric(38, 18), nullable=False),
        ref("ledger_entry_id", "ledger_entries.id", nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="unmatched"), created(),
        sa.UniqueConstraint("provider", "external_id", name="uq_incoming_provider_external"),
        sa.UniqueConstraint("ledger_entry_id"),
        sa.CheckConstraint("amount > 0", name="ck_incoming_positive"))
    op.create_table("promo_codes", ident(),
        sa.Column("code", sa.String(64), nullable=False),
        sa.Column("discount_bps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("discount_kopecks", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("max_uses", sa.Integer(), nullable=False),
        sa.Column("used_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.UniqueConstraint("code", name="uq_promo_code"),
        sa.CheckConstraint("discount_bps >= 0 AND discount_bps <= 10000", name="ck_promo_bps"),
        sa.CheckConstraint("discount_kopecks >= 0", name="ck_promo_discount_nonnegative"),
        sa.CheckConstraint("max_uses > 0 AND used_count >= 0 AND used_count <= max_uses", name="ck_promo_uses"))
    op.create_table("promo_redemptions", ident(), ref("promo_id", "promo_codes.id"),
        ref("order_id", "orders.id"), ref("user_id", "users.id"), created(),
        sa.UniqueConstraint("promo_id", "order_id", name="uq_promo_order"), sa.UniqueConstraint("order_id"))
    op.create_table("runtime_state", sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("paused", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name="ck_runtime_singleton"))
    op.execute(sa.text("INSERT INTO runtime_state (id, paused, reason, revision) VALUES (1, true, 'Initial infrastructure setup', 0)"))
    op.create_table("audit_logs", ident(),
        sa.Column("actor", sa.String(255), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("details", sa.JSON(), nullable=False), created())
    op.create_table("system_alerts", ident(),
        sa.Column("kind", sa.String(64), nullable=False),
        sa.Column("dedup_key", sa.String(255), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("delivered_to", sa.JSON(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("delivered_at", sa.DateTime(timezone=True)), created(),
        sa.UniqueConstraint("dedup_key", name="uq_alert_dedup"))
    op.create_index("ix_system_alerts_kind", "system_alerts", ["kind"])
    op.create_table("outbox_events", ident(),
        sa.Column("topic", sa.String(64), nullable=False),
        sa.Column("dedup_key", sa.String(255), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False), created(),
        sa.Column("processed_at", sa.DateTime(timezone=True)), sa.UniqueConstraint("dedup_key"))
    op.create_index("ix_outbox_unprocessed", "outbox_events", ["processed_at", "created_at"])

    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute("""CREATE FUNCTION reject_ledger_mutation() RETURNS trigger AS $$
            BEGIN RAISE EXCEPTION 'Ledger entries are append-only'; END;
            $$ LANGUAGE plpgsql""")
        op.execute("CREATE TRIGGER ledger_append_only BEFORE UPDATE OR DELETE ON ledger_entries FOR EACH ROW EXECUTE FUNCTION reject_ledger_mutation()")
    elif dialect == "sqlite":
        op.execute("CREATE TRIGGER ledger_no_update BEFORE UPDATE ON ledger_entries BEGIN SELECT RAISE(ABORT, 'Ledger entries are append-only'); END")
        op.execute("CREATE TRIGGER ledger_no_delete BEFORE DELETE ON ledger_entries BEGIN SELECT RAISE(ABORT, 'Ledger entries are append-only'); END")


def downgrade():
    for table in (
        "outbox_events", "system_alerts", "audit_logs", "runtime_state", "promo_redemptions",
        "promo_codes", "incoming_payments", "payment_attempts", "topup_intents", "orders",
        "catalog_lots", "ledger_entries", "wallets", "auth_identities", "users",
    ):
        op.drop_table(table)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION reject_ledger_mutation()")
