"""billing: temporary Pro testing access (no payment)

Adds ``pro_test_access``: one row per user who activated Pro *testing* access with the
server-side ``PRO_TEST_ACCESS_KEY`` (granted_at, optional expires_at, revocation fields).
Kept apart from ``subscriptions`` so the testing mechanism can be switched off or dropped
without touching paid-subscription data. No key, secret or payment data is stored.

RLS with no policies and no API-role privileges, like every SharkHire table (0007).
New table only: no existing data is touched.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Read by tests/test_foundation.py::test_every_table_is_covered_by_rls_lockdown.
TABLES = ("pro_test_access",)
API_ROLES = ("anon", "authenticated")


def _is_postgres() -> bool:
    return op.get_bind().dialect.name == "postgresql"


def upgrade() -> None:
    op.create_table(
        "pro_test_access",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("revoked_by", sa.String(length=16), nullable=True),
        sa.Column("reactivation_blocked", sa.Boolean(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name=op.f("fk_pro_test_access_user_id_users"), ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["revoked_by_user_id"], ["users.id"],
                                name=op.f("fk_pro_test_access_revoked_by_user_id_users"), ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pro_test_access")),
        sa.UniqueConstraint("user_id", name=op.f("uq_pro_test_access_user_id")),
    )

    if _is_postgres():
        for table in TABLES:
            op.execute(f'ALTER TABLE public."{table}" ENABLE ROW LEVEL SECURITY')
        roles = ", ".join(f"'{r}'" for r in API_ROLES)
        tables = ", ".join(f"'{t}'" for t in TABLES)
        # Built only from the hard-coded constants above (no external input).
        op.execute(f"""
            DO $$
            DECLARE r text; t text;
            BEGIN
              FOREACH r IN ARRAY ARRAY[{roles}] LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
                  FOREACH t IN ARRAY ARRAY[{tables}] LOOP
                    EXECUTE format('REVOKE ALL ON TABLE public.%I FROM %I', t, r);
                  END LOOP;
                END IF;
              END LOOP;
            END $$;
        """)  # noqa: S608


def downgrade() -> None:
    op.drop_table("pro_test_access")
