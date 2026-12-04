"""Persistent ROM provider download and index jobs."""

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import TIMESTAMP, BigInteger, Float, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from models.base import BaseModel
from utils.database import CustomJSON


class ProviderJobRecord(BaseModel):
    __tablename__ = "provider_jobs"

    id: Mapped[str] = mapped_column(
        String(64), primary_key=True, default=lambda: uuid4().hex
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    phase: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    method: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    name: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    platform_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    platform_slug: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    result_id: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    option_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    collision_policy: Mapped[str] = mapped_column(
        String(32), nullable=False, default="skip"
    )
    extract_mode: Mapped[str] = mapped_column(
        String(32), nullable=False, default="auto"
    )
    progress: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    completed_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    speed_bps: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    eta_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    seeders: Mapped[int | None] = mapped_column(Integer, nullable=True)
    peers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    records: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    torrent_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    torrent_state: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    rom_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    existing_rom_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    dest_name: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    warning: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        CustomJSON(), nullable=False, default=dict
    )
    started_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        Index("ix_provider_jobs_state_priority", "state", "priority", "created_at"),
        Index("ix_provider_jobs_torrent_hash", "torrent_hash"),
        Index("ix_provider_jobs_created_at", "created_at"),
    )
