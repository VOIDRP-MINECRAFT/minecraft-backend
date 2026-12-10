"""Build-tournament (турнир стройки) results and registrations.

Kept apart from the server row like Royale: ``server_id`` goes to NULL when the server is
deleted and ``server_slug`` stays, so the contest history survives a temporary tournament
server. ``BuildContest`` is one finished contest; ``BuildParticipant`` is one person's entry
(their plot, score and place). ``BuildRegistration`` is the allowed-participant list the admin
manages for the registered mode, independent of any single contest.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from apps.api.app.models.base import Base, TimestampMixin, UuidPrimaryKeyMixin


class BuildContest(UuidPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "build_contests"

    server_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("game_servers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    server_slug: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    contest_uuid: Mapped[str] = mapped_column(String(36), nullable=False, unique=True)
    theme: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="event")
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    participants_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # The whole results payload as the plugin sent it (entries with scores, plots, categories).
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)


class BuildParticipant(UuidPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "build_participants"
    __table_args__ = (
        UniqueConstraint("contest_id", "nick_normalized", name="uq_build_participants_contest_nick"),
    )

    contest_id: Mapped[UUID] = mapped_column(
        ForeignKey("build_contests.id", ondelete="CASCADE"), nullable=False, index=True
    )
    server_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("game_servers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    nick: Mapped[str] = mapped_column(String(32), nullable=False)
    nick_normalized: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    uuid: Mapped[str | None] = mapped_column(String(40), nullable=True)
    category: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    plot: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    score: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    votes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    place: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class BuildRegistration(UuidPrimaryKeyMixin, TimestampMixin, Base):
    """An allowed/registered participant for a server (used by the registered mode and sign-ups)."""

    __tablename__ = "build_registrations"
    __table_args__ = (
        UniqueConstraint("server_id", "nick_normalized", name="uq_build_registrations_server_nick"),
    )

    server_id: Mapped[UUID] = mapped_column(
        ForeignKey("game_servers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    nick: Mapped[str] = mapped_column(String(32), nullable=False)
    nick_normalized: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    uuid: Mapped[str | None] = mapped_column(String(40), nullable=True)
    category: Mapped[str] = mapped_column(String(16), nullable=False, default="")
    # "admin" (added in the panel) or "ingame" (signed up via /турнир).
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="admin")
