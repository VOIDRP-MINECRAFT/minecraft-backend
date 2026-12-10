"""build_contests — building-tournament results, participants and registrations

Revision ID: 20261021_0001
Revises: 20261013_0001
Create Date: 2026-10-21
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261021_0001"
down_revision = "20261013_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "build_contests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("server_id", sa.Uuid(), sa.ForeignKey("game_servers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("server_slug", sa.String(64), nullable=False),
        sa.Column("contest_uuid", sa.String(36), nullable=False, unique=True),
        sa.Column("theme", sa.String(160), nullable=False, server_default=""),
        sa.Column("mode", sa.String(16), nullable=False, server_default="event"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("participants_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("payload", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_build_contests_server_id", "build_contests", ["server_id"])
    op.create_index("ix_build_contests_server_slug", "build_contests", ["server_slug"])
    op.create_index("ix_build_contests_started_at", "build_contests", ["started_at"])

    op.create_table(
        "build_participants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("contest_id", sa.Uuid(), sa.ForeignKey("build_contests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("server_id", sa.Uuid(), sa.ForeignKey("game_servers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("nick", sa.String(32), nullable=False),
        sa.Column("nick_normalized", sa.String(32), nullable=False),
        sa.Column("uuid", sa.String(40), nullable=True),
        sa.Column("category", sa.String(16), nullable=False, server_default=""),
        sa.Column("plot", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("score", sa.Float(), nullable=False, server_default="0"),
        sa.Column("votes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("place", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("contest_id", "nick_normalized", name="uq_build_participants_contest_nick"),
    )
    op.create_index("ix_build_participants_contest_id", "build_participants", ["contest_id"])
    op.create_index("ix_build_participants_server_id", "build_participants", ["server_id"])
    op.create_index("ix_build_participants_nick_normalized", "build_participants", ["nick_normalized"])

    op.create_table(
        "build_registrations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("server_id", sa.Uuid(), sa.ForeignKey("game_servers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("nick", sa.String(32), nullable=False),
        sa.Column("nick_normalized", sa.String(32), nullable=False),
        sa.Column("uuid", sa.String(40), nullable=True),
        sa.Column("category", sa.String(16), nullable=False, server_default=""),
        sa.Column("source", sa.String(16), nullable=False, server_default="admin"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("server_id", "nick_normalized", name="uq_build_registrations_server_nick"),
    )
    op.create_index("ix_build_registrations_server_id", "build_registrations", ["server_id"])
    op.create_index("ix_build_registrations_nick_normalized", "build_registrations", ["nick_normalized"])


def downgrade() -> None:
    op.drop_table("build_registrations")
    op.drop_table("build_participants")
    op.drop_table("build_contests")
