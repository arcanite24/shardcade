"""Create persistent provider_jobs table for ROM provider queue and history.

Revision ID: 0129_provider_jobs
Revises: 0128_hltb_main_story_column
Create Date: 2026-12-04 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op  # type: ignore[attr-defined]

from utils.database import CustomJSON

revision = "0129_provider_jobs"
down_revision = "0128_hltb_main_story_column"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    if sa.inspect(conn).has_table("provider_jobs"):
        return

    op.create_table(
        "provider_jobs",
        sa.Column("id", sa.String(length=64), primary_key=True, nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column(
            "state", sa.String(length=32), nullable=False, server_default="queued"
        ),
        sa.Column(
            "phase", sa.String(length=32), nullable=False, server_default="queued"
        ),
        sa.Column(
            "provider", sa.String(length=32), nullable=False, server_default=""
        ),
        sa.Column("method", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("name", sa.String(length=500), nullable=False, server_default=""),
        sa.Column("platform_id", sa.Integer(), nullable=True),
        sa.Column(
            "platform_slug", sa.String(length=100), nullable=False, server_default=""
        ),
        sa.Column(
            "result_id", sa.String(length=255), nullable=False, server_default=""
        ),
        sa.Column(
            "option_index", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "collision_policy",
            sa.String(length=32),
            nullable=False,
            server_default="skip",
        ),
        sa.Column(
            "extract_mode",
            sa.String(length=32),
            nullable=False,
            server_default="auto",
        ),
        sa.Column("progress", sa.Float(), nullable=False, server_default="0"),
        sa.Column(
            "completed_bytes", sa.BigInteger(), nullable=False, server_default="0"
        ),
        sa.Column("total_bytes", sa.BigInteger(), nullable=True),
        sa.Column("speed_bps", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("eta_seconds", sa.Integer(), nullable=True),
        sa.Column("seeders", sa.Integer(), nullable=True),
        sa.Column("peers", sa.Integer(), nullable=True),
        sa.Column("records", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "torrent_hash", sa.String(length=64), nullable=False, server_default=""
        ),
        sa.Column(
            "torrent_state", sa.String(length=32), nullable=False, server_default=""
        ),
        sa.Column("rom_id", sa.Integer(), nullable=True),
        sa.Column("existing_rom_id", sa.Integer(), nullable=True),
        sa.Column(
            "dest_name", sa.String(length=500), nullable=False, server_default=""
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("warning", sa.Text(), nullable=True),
        sa.Column("payload", CustomJSON(), nullable=False),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )
    op.create_index(
        "ix_provider_jobs_state_priority",
        "provider_jobs",
        ["state", "priority", "created_at"],
    )
    op.create_index(
        "ix_provider_jobs_torrent_hash",
        "provider_jobs",
        ["torrent_hash"],
    )
    op.create_index(
        "ix_provider_jobs_created_at",
        "provider_jobs",
        ["created_at"],
    )


def downgrade() -> None:
    conn = op.get_bind()
    if not sa.inspect(conn).has_table("provider_jobs"):
        return
    op.drop_table("provider_jobs")
