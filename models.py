"""Persistent account, session, and versioned financial snapshot records."""
from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sessions: Mapped[list["AuthSession"]] = relationship(back_populates="user", cascade="all, delete-orphan")


class AuthSession(Base):
    __tablename__ = "auth_sessions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    refresh_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(300), nullable=True)
    user: Mapped[User] = relationship(back_populates="sessions")


class SyncState(Base):
    __tablename__ = "user_sync_state"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped_occurrences_json: Mapped[str] = mapped_column(Text, default="[]", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TransactionRecord(Base):
    __tablename__ = "transactions"
    __table_args__ = (Index("ix_transactions_user_date", "user_id", "date"),)
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    description: Mapped[str] = mapped_column(String(120))
    amount: Mapped[float] = mapped_column(Numeric(18, 2))
    planned_amount: Mapped[float | None] = mapped_column(Numeric(18, 2), nullable=True)
    amount_min: Mapped[float | None] = mapped_column(Numeric(18, 2), nullable=True)
    amount_max: Mapped[float | None] = mapped_column(Numeric(18, 2), nullable=True)
    type: Mapped[str] = mapped_column(String(16))
    category: Mapped[str] = mapped_column(String(60), default="Outros")
    date: Mapped[date] = mapped_column(Date)
    realized_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    recurrence: Mapped[str] = mapped_column(String(24), default="Única")
    status: Mapped[str] = mapped_column(String(16), default="realized")
    expense_kind: Mapped[str] = mapped_column(String(16), default="variable")
    series_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    generated: Mapped[bool] = mapped_column(default=False, nullable=False)
    extra_json: Mapped[str] = mapped_column(Text, default="{}")


class GoalRecord(Base):
    __tablename__ = "goals"
    __table_args__ = (Index("ix_goals_user_id", "user_id"),)
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    target: Mapped[float] = mapped_column(Numeric(18, 2))
    saved: Mapped[float] = mapped_column(Numeric(18, 2), default=0)
    description: Mapped[str] = mapped_column(Text, default="")
    due_iso: Mapped[str | None] = mapped_column(String(10), nullable=True)
    milestones_json: Mapped[str] = mapped_column(Text, default="[]")
    history_json: Mapped[str] = mapped_column(Text, default="[]")
    extra_json: Mapped[str] = mapped_column(Text, default="{}")


class InvestmentRecord(Base):
    __tablename__ = "investments"
    __table_args__ = (Index("ix_investments_user_id", "user_id"),)
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(60), default="Outro")
    amount: Mapped[float] = mapped_column(Numeric(18, 2), default=0)
    symbol: Mapped[str] = mapped_column(String(20), default="")
    quantity: Mapped[float] = mapped_column(Numeric(24, 8), default=0)
    extra_json: Mapped[str] = mapped_column(Text, default="{}")


class DebtRecord(Base):
    __tablename__ = "debts"
    __table_args__ = (Index("ix_debts_user_id", "user_id"),)
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    balance: Mapped[float] = mapped_column(Numeric(18, 2))
    monthly_interest_pct: Mapped[float] = mapped_column(Numeric(8, 4), default=0)
    minimum_payment: Mapped[float] = mapped_column(Numeric(18, 2), default=0)
    due_day: Mapped[int | None] = mapped_column(nullable=True)
    extra_json: Mapped[str] = mapped_column(Text, default="{}")


class FinancialAlert(Base):
    __tablename__ = "financial_alerts"
    __table_args__ = (UniqueConstraint("user_id", "event_key", name="uq_financial_alert_user_event"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    event_key: Mapped[str] = mapped_column(String(180))
    title: Mapped[str] = mapped_column(String(160))
    detail: Mapped[str] = mapped_column(Text)
    severity: Mapped[str] = mapped_column(String(16), default="info")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
