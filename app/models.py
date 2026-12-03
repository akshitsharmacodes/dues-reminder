"""Data model. SQLite for the demo; Postgres (hash-partitioned by user_id) in production."""
from datetime import datetime, timezone

from sqlalchemy import (BigInteger, Boolean, Date, DateTime, ForeignKey, Integer, String,
                        UniqueConstraint, Index, create_engine, JSON)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # store naive UTC


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)         # demo identity (lower-cased)
    timezone: Mapped[str] = mapped_column(String(64), default="Asia/Kolkata")
    remind_hour: Mapped[int] = mapped_column(Integer, default=9)          # local hour to nudge
    remind_minute: Mapped[int] = mapped_column(Integer, default=0)        # 0..59
    channels: Mapped[list] = mapped_column(JSON, default=lambda: ["push"])
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Obligation(Base):
    """One row per thing to pay every month: a staff salary OR a bill."""
    __tablename__ = "obligations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))            # salary | bill
    category: Mapped[str] = mapped_column(String(20))        # cook, cleaner, driver, dog_walker, rent, electricity
    payee_name: Mapped[str] = mapped_column(String(80))
    amount_paise: Mapped[int] = mapped_column(BigInteger)    # integer money, never float
    due_day: Mapped[int] = mapped_column(Integer)            # 1..31, clamped to month length
    remind_offsets: Mapped[list] = mapped_column(JSON)       # days before due, e.g. [3, 1, 0]
    upi_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # soft delete
    version: Mapped[int] = mapped_column(Integer, default=1)  # optimistic locking
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Payment(Base):
    """User marks a cycle (YYYY-MM) as paid. One per obligation per cycle."""
    __tablename__ = "payments"
    __table_args__ = (UniqueConstraint("obligation_id", "cycle"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    obligation_id: Mapped[int] = mapped_column(ForeignKey("obligations.id"), index=True)
    cycle: Mapped[str] = mapped_column(String(7))            # "2026-12"
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    paid_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Reminder(Base):
    """Materialised reminders for the CURRENT cycle only (not infinite future rows)."""
    __tablename__ = "reminders"
    __table_args__ = (
        UniqueConstraint("obligation_id", "cycle", "offset_days"),   # dedupe guarantee
        Index("ix_reminders_due", "status", "fire_at"),              # scheduler's hot index
        Index("ix_reminders_user", "user_id", "status", "due_date"),  # dashboard "upcoming" query
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    obligation_id: Mapped[int] = mapped_column(ForeignKey("obligations.id"), index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    cycle: Mapped[str] = mapped_column(String(7))
    due_date: Mapped[datetime] = mapped_column(Date)
    offset_days: Mapped[int] = mapped_column(Integer)
    fire_at: Mapped[datetime] = mapped_column(DateTime)       # UTC
    status: Mapped[str] = mapped_column(String(12), default="pending")  # pending|processing|sent|cancelled|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class IdempotencyKey(Base):
    __tablename__ = "idempotency_keys"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status_code: Mapped[int] = mapped_column(Integer)
    response: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


def make_session_factory(url: str = "sqlite:///./dues.db"):
    """SQLite for the demo; set DATABASE_URL to Postgres in production (Render/Neon/RDS)."""
    if url.startswith("postgres://"):  # Render/Heroku style URL -> SQLAlchemy + psycopg3 driver
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    if url.startswith("sqlite"):
        engine = create_engine(url, connect_args={"check_same_thread": False})
    else:  # pooled connections; pre_ping drops dead ones after DB failover
        engine = create_engine(url, pool_size=10, max_overflow=20, pool_pre_ping=True, pool_recycle=1800)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, expire_on_commit=False)
