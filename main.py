"""
SiteGuard Machinery Breakdown Tracker - FastAPI backend (SOP workflow)
=====================================================================
- PostgreSQL via DATABASE_URL (Render/Neon/Supabase/local); SQLite fallback if unset.
- Creates tables and seeds demo users, machines and tickets on first startup.
- Workflow follows the plant breakdown SOP: report -> inspect -> in-house (site store check,
  requisition, central store dispatch, receipt) or outside (quotation, management approval)
  -> repair -> cleared -> closure record. Every status change is logged in ticket_events.
- Serves the REST API (`/api/...`) and the mobile web app at `/`.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import time
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path as FilePath
from typing import Callable, Generator, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Table,
    Text,
    create_engine,
    event,
    func,
    inspect,
    text,
)
from sqlalchemy.exc import DataError, IntegrityError, OperationalError, StatementError
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    Session,
    mapped_column,
    relationship,
    selectinload,
    sessionmaker,
)

# ============================================================================
# 1. Database configuration
# ============================================================================

raw_db_url = os.getenv("DATABASE_URL", "sqlite:///./siteguard_local.db")
if raw_db_url.startswith("postgres://"):
    DATABASE_URL = raw_db_url.replace("postgres://", "postgresql+psycopg2://", 1)
elif raw_db_url.startswith("postgresql://"):
    DATABASE_URL = raw_db_url.replace("postgresql://", "postgresql+psycopg2://", 1)
else:
    DATABASE_URL = raw_db_url

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, pool_pre_ping=True, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# ============================================================================
# 2. Domain enums, workflow rules, SLA
# ============================================================================


class UserRole(str, Enum):
    SITE_OFFICE = "site_office"  # Senior Civil Engineer: reports breakdowns
    DEO = "deo"  # P&M Data Entry Operator: reports breakdowns
    MECH_ENGINEER = "mech_engineer"  # Mechanical Engineer: inspects, repairs
    PM_INCHARGE = "pm_incharge"  # P&M In-charge: inspects, repairs, closes
    SITE_STORE = "site_store"  # confirms receipt of dispatched spares
    CENTRAL_STORE = "central_store"  # dispatches spares to site
    MANAGEMENT = "management"  # approves outside-repair quotations, oversight
    ADMIN = "admin"  # manages users, sites and machines; takes no part in the breakdown workflow


class MachineStatus(str, Enum):
    ACTIVE = "active"
    BROKEN_DOWN = "broken_down"


class TicketStatus(str, Enum):
    PENDING_INSPECTION = "pending_inspection"
    PENDING_PARTS_CHECK = "pending_parts_check"  # in-house: mechanical team checks site store
    PENDING_DISPATCH = "pending_dispatch"  # requisition raised, central store to dispatch
    PENDING_LOCAL_PURCHASE = "pending_local_purchase"  # central store asked the mechanical team to buy at site
    IN_TRANSIT = "in_transit"  # dispatched; site store confirms receipt
    QUOTATION_REQUESTED = "quotation_requested"  # outside: waiting for the vendor to send a quotation
    PENDING_QUOTATION = "pending_quotation"  # outside: quotation received, details to be submitted
    PENDING_APPROVAL = "pending_approval"  # management approves quotation
    PENDING_VENDOR_DISPATCH = "pending_vendor_dispatch"  # outside: mech logs vehicle sent to vendor
    VENDOR_REPAIR_IN_PROGRESS = "vendor_repair_in_progress"  # outside: repair at vendor workshop
    REPAIR_IN_PROGRESS = "repair_in_progress"  # in-house repair at site
    CLEARED = "cleared"  # breakdown cleared, closure record pending
    CLOSED = "closed"


class RepairVenue(str, Enum):
    IN_HOUSE = "in_house"
    OUTSIDE = "outside"


S = TicketStatus
ALLOWED_TRANSITIONS = {
    S.PENDING_INSPECTION: {S.PENDING_PARTS_CHECK, S.QUOTATION_REQUESTED},
    S.QUOTATION_REQUESTED: {S.PENDING_QUOTATION},
    S.PENDING_QUOTATION: {S.PENDING_APPROVAL},
    S.PENDING_PARTS_CHECK: {S.REPAIR_IN_PROGRESS, S.PENDING_DISPATCH},
    # Parts phase: each part moves on its own; the ticket shows the earliest step any outstanding part is at
    # (see parts_headline) and moves to repair once every part is received.
    S.PENDING_DISPATCH: {S.PENDING_DISPATCH, S.IN_TRANSIT, S.PENDING_LOCAL_PURCHASE, S.REPAIR_IN_PROGRESS},
    S.PENDING_LOCAL_PURCHASE: {S.PENDING_LOCAL_PURCHASE, S.IN_TRANSIT, S.PENDING_DISPATCH, S.REPAIR_IN_PROGRESS},
    S.IN_TRANSIT: {S.IN_TRANSIT, S.PENDING_DISPATCH, S.PENDING_LOCAL_PURCHASE, S.REPAIR_IN_PROGRESS},
    S.PENDING_APPROVAL: {S.PENDING_VENDOR_DISPATCH, S.QUOTATION_REQUESTED, S.PENDING_QUOTATION},  # approve / reject
    S.PENDING_VENDOR_DISPATCH: {S.VENDOR_REPAIR_IN_PROGRESS},
    S.VENDOR_REPAIR_IN_PROGRESS: {S.CLEARED},
    S.REPAIR_IN_PROGRESS: {S.CLEARED},
    S.CLEARED: {S.CLOSED},
    S.CLOSED: set(),
}


def as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# Hours allowed in each stage before it counts as overdue (placeholders; override with env
# vars such as SLA_PENDING_INSPECTION_HOURS=2).
_SLA_DEFAULTS = {
    S.PENDING_INSPECTION: 2,
    S.PENDING_PARTS_CHECK: 4,
    S.PENDING_DISPATCH: 24,
    S.PENDING_LOCAL_PURCHASE: 24,
    S.IN_TRANSIT: 48,
    S.QUOTATION_REQUESTED: 48,
    S.PENDING_QUOTATION: 24,
    S.PENDING_APPROVAL: 24,
    S.PENDING_VENDOR_DISPATCH: 24,
    S.VENDOR_REPAIR_IN_PROGRESS: 72,
    S.REPAIR_IN_PROGRESS: 72,
    S.CLEARED: 24,
}
SLA_HOURS = {s: float(os.getenv(f"SLA_{s.name}_HOURS", h)) for s, h in _SLA_DEFAULTS.items()}
# In these stages an ETA date, when given, replaces the hour limit (due at end of that day).
ETA_BASED_STAGES = {S.IN_TRANSIT, S.REPAIR_IN_PROGRESS, S.VENDOR_REPAIR_IN_PROGRESS}
SITE_TZ = timezone(timedelta(minutes=int(os.getenv("SITE_UTC_OFFSET_MINUTES", "330"))))  # IST


def sla_due_at(status_: TicketStatus, stage_entered_at: datetime, eta_date: Optional[date]) -> Optional[datetime]:
    if status_ not in SLA_HOURS:
        return None
    if status_ in ETA_BASED_STAGES and eta_date:
        end_of_eta = datetime.combine(eta_date + timedelta(days=1), datetime.min.time(), tzinfo=SITE_TZ)
        return end_of_eta.astimezone(timezone.utc)
    return as_utc(stage_entered_at) + timedelta(hours=SLA_HOURS[status_])


# ============================================================================
# 3. Auth helpers (stdlib only): PBKDF2 passwords + HMAC-signed bearer tokens
# ============================================================================

SECRET_KEY = os.getenv("SECRET_KEY", "dev-insecure-secret-change-me").encode()
TOKEN_TTL_SECONDS = 12 * 3600
DEMO_PASSWORD = os.getenv("DEMO_PASSWORD") or "siteguard123"  # `or`: blank env var falls back too
APP_UI_VERSION = os.getenv("APP_UI_VERSION", "3.15.0")
# APP_MODE=production: no demo data, no demo reset, no demo password hint, real secret required.
PRODUCTION = os.getenv("APP_MODE", "demo").strip().lower() == "production"
if PRODUCTION and SECRET_KEY == b"dev-insecure-secret-change-me":
    raise RuntimeError("APP_MODE=production needs SECRET_KEY set to a long random value.")
MIN_PASSWORD_LENGTH = 8


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    salt, digest = stored.split("$", 1)
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000).hex()
    return hmac.compare_digest(candidate, digest)


def make_token(user_id: str) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"uid": user_id, "exp": int(time.time()) + TOKEN_TTL_SECONDS}).encode()
    ).decode()
    sig = hmac.new(SECRET_KEY, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def read_token(token: str) -> Optional[str]:
    try:
        payload, sig = token.rsplit(".", 1)
        expected = hmac.new(SECRET_KEY, payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        return data["uid"] if data["exp"] > time.time() else None
    except Exception:
        return None


# ============================================================================
# 4. ORM models
# ============================================================================


def _enum(enum_cls, name):
    return SAEnum(enum_cls, name=name, values_callable=lambda e: [m.value for m in e])


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Site(Base):
    __tablename__ = "sites"

    site_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


user_sites = Table(
    "user_sites",
    Base.metadata,
    Column("user_id", String(36), ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True),
    Column("site_id", String(36), ForeignKey("sites.site_id", ondelete="CASCADE"), primary_key=True),
)


class User(Base):
    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[UserRole] = mapped_column(_enum(UserRole, "user_role"), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sites: Mapped[List["Site"]] = relationship("Site", secondary=user_sites, lazy="selectin")


class Machine(Base):
    __tablename__ = "machines"

    machine_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    location: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[MachineStatus] = mapped_column(
        _enum(MachineStatus, "machine_status"), nullable=False, default=MachineStatus.ACTIVE
    )
    site_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("sites.site_id"), nullable=True)
    asset_code: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    make_model: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    retired: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # kept for history, hidden from reporting
    site: Mapped[Optional["Site"]] = relationship("Site", lazy="joined")


class AdminAudit(Base):
    """Who changed users, sites or machines, and when."""

    __tablename__ = "admin_audit"

    audit_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    actor_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    actor_name: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    action: Mapped[str] = mapped_column(String(60), nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")


class Ticket(Base):
    __tablename__ = "tickets"
    # DB-level guarantee: one active breakdown per machine (blocks race conditions). A machine can
    # be reported again once its previous breakdown is cleared, even if the register entry is open.
    __table_args__ = (
        Index(
            "uq_one_active_breakdown_per_machine",
            "machine_id",
            unique=True,
            postgresql_where=text("status NOT IN ('cleared', 'closed')"),
            sqlite_where=text("status NOT IN ('cleared', 'closed')"),
        ),
    )

    ticket_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    machine_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("machines.machine_id", ondelete="RESTRICT"), nullable=False, index=True
    )
    reported_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False, index=True
    )
    status: Mapped[TicketStatus] = mapped_column(
        _enum(TicketStatus, "ticket_status"),
        nullable=False,
        default=TicketStatus.PENDING_INSPECTION,
        index=True,
    )
    issue_description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    repair_venue: Mapped[Optional[RepairVenue]] = mapped_column(_enum(RepairVenue, "repair_venue"), nullable=True)
    # in-house path
    parts_required: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    requisition_by: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("users.user_id", ondelete="SET NULL"), nullable=True, index=True
    )
    dispatch_details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    parts_source: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # "central" | "local"
    parts_issue_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # wrong/defective parts, until resolved
    # outside path
    vendor_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    quote_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    quote_details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    approval_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    quotation_request_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    vendor_dispatch_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    vehicle_received_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    parts_received_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # site store GRN / receipt
    # ETA of the current stage (spares arrival or vendor completion)
    eta_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    # closure record
    root_cause: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    repair_cost: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    closure_notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    invoice_number: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now, index=True)
    stage_entered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)
    inspected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    cleared_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    machine: Mapped["Machine"] = relationship("Machine")
    reporter: Mapped["User"] = relationship("User", foreign_keys=[reported_by])
    files: Mapped[List["TicketFile"]] = relationship("TicketFile", order_by="TicketFile.uploaded_at")
    parts: Mapped[List["TicketPart"]] = relationship(
        "TicketPart", order_by="TicketPart.part_id", cascade="all, delete-orphan"
    )


PART_RECEIVED = "received"
# A part is always at one of the three supply steps (named like the ticket statuses they roll up into) or received.
PART_STATES = ("pending_dispatch", "pending_local_purchase", "in_transit", PART_RECEIVED)


class TicketPart(Base):
    """One spare part on an in-house breakdown, with its own supply path (central / local) and state."""

    __tablename__ = "ticket_parts"

    part_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tickets.ticket_id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String(30), nullable=False, default="pending_dispatch")
    source: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # "central" | "local"
    dispatch_details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    eta_date: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    issue_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # wrong/defective at GRN, until resolved
    issue_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    received_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class TicketFile(Base):
    """Vendor quotation / bill attachments, stored in the database (see storage notes in README)."""

    __tablename__ = "ticket_files"

    file_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    ticket_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tickets.ticket_id", ondelete="CASCADE"), nullable=False, index=True
    )
    kind: Mapped[str] = mapped_column(String(20), nullable=False)  # "quotation" | "bill"
    filename: Mapped[str] = mapped_column(String(150), nullable=False)
    content_type: Mapped[str] = mapped_column(String(50), nullable=False)
    size: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, deferred=True)  # not loaded with listings
    uploaded_by: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


class TicketEvent(Base):
    """Append-only audit log: one row per ticket state change."""

    __tablename__ = "ticket_events"

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ticket_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("tickets.ticket_id", ondelete="CASCADE"), nullable=False, index=True
    )
    actor_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.user_id", ondelete="RESTRICT"), nullable=False
    )
    from_status: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    to_status: Mapped[str] = mapped_column(String(30), nullable=False)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # the user's own words only
    # What happened, independent of workflow columns. The UI builds titles from event_type (+ payload),
    # so wording can change without touching stored data.
    event_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    phase: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    tone: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)  # success | pending | problem
    payload: Mapped[Optional[str]] = mapped_column(Text, nullable=True)  # JSON: structured facts (venue, eta, parts...)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_now)


# (from_status, to_status) -> (event_type, phase, tone). A move between two stages is an attribute of the
# event; remarks that keep the same stage are events too (from == to).
_EVENT_KINDS: dict[tuple[Optional[str], str], tuple[str, str, str]] = {
    (None, "pending_inspection"): ("breakdown.reported", "report", "pending"),
    ("pending_inspection", "pending_parts_check"): ("inspection.completed_in_house", "inspection", "success"),
    ("pending_inspection", "quotation_requested"): ("inspection.completed_outside", "inspection", "success"),
    ("quotation_requested", "quotation_requested"): ("quotation.remark_added", "quotation", "pending"),
    ("quotation_requested", "pending_quotation"): ("quotation.requested", "quotation", "pending"),
    ("pending_quotation", "pending_quotation"): ("quotation.remark_added", "quotation", "pending"),
    ("pending_quotation", "pending_approval"): ("quotation.submitted", "quotation", "pending"),
    ("pending_approval", "pending_vendor_dispatch"): ("quotation.approved", "quotation", "success"),
    ("pending_approval", "quotation_requested"): ("quotation.rejected", "quotation", "problem"),
    ("pending_approval", "pending_quotation"): ("quotation.rejected", "quotation", "problem"),
    ("pending_vendor_dispatch", "pending_vendor_dispatch"): ("vendor.not_sent", "repair", "pending"),
    ("pending_vendor_dispatch", "vendor_repair_in_progress"): ("vendor.machine_sent", "repair", "success"),
    ("vendor_repair_in_progress", "cleared"): ("vendor.machine_received", "repair", "success"),
    ("pending_parts_check", "repair_in_progress"): ("parts.available", "parts", "success"),
    ("pending_parts_check", "pending_dispatch"): ("parts.requested", "parts", "pending"),
    ("pending_dispatch", "in_transit"): ("parts.dispatched", "parts", "success"),
    ("pending_dispatch", "pending_local_purchase"): ("parts.local_purchase_requested", "parts", "pending"),
    ("pending_local_purchase", "in_transit"): ("parts.ordered_locally", "parts", "success"),
    ("in_transit", "repair_in_progress"): ("parts.received", "parts", "success"),
    ("in_transit", "pending_dispatch"): ("parts.wrong_returned", "parts", "problem"),
    ("in_transit", "in_transit"): ("parts.wrong_exchange", "parts", "problem"),
    ("repair_in_progress", "cleared"): ("repair.cleared", "repair", "success"),
    ("cleared", "closed"): ("record.closed", "close", "success"),
}


def classify_event(from_status: Optional[str], to_status: str) -> tuple[str, str, str]:
    return _EVENT_KINDS.get((from_status, to_status), ("status.changed", "other", "pending"))


@event.listens_for(TicketEvent, "before_insert")
def _fill_event_kind(mapper, connection, target: TicketEvent) -> None:
    """Every code path that logs an event (including seed data) gets its type, phase and tone."""
    if target.event_type is None:
        target.event_type, target.phase, target.tone = classify_event(target.from_status, target.to_status)


# ============================================================================
# 5. Seed data and startup
# ============================================================================

U_SITE = "11111111-1111-4111-8111-111111111111"
U_DEO = "22222222-2222-4222-8222-222222222222"
U_MECH = "33333333-3333-4333-8333-333333333333"
U_CENTRAL = "44444444-4444-4444-8444-444444444444"
U_MGMT = "55555555-5555-4555-8555-555555555555"
U_PM = "66666666-6666-4666-8666-666666666666"
U_STORE = "77777777-7777-4777-8777-777777777777"
U_ADMIN = "88888888-8888-4888-8888-888888888888"
SITE_A_ID = "20000000-0000-4000-8000-00000000000a"
SITE_B_ID = "20000000-0000-4000-8000-00000000000b"


def _m(n: int) -> str:
    return f"10000000-0000-4000-8000-{n:012d}"


def sync_demo_passwords_if_needed(db: Session) -> None:
    """SQLite local DB: re-hash demo users when DEMO_PASSWORD no longer matches (e.g. after env change)."""
    if PRODUCTION or not DATABASE_URL.startswith("sqlite"):
        return
    user = db.query(User).order_by(User.username).first()
    if not user or verify_password(DEMO_PASSWORD, user.password_hash):
        return
    stored = hash_password(DEMO_PASSWORD)
    for u in db.query(User).all():
        u.password_hash = stored
    db.commit()


def ensure_demo_admin() -> None:
    """Demo databases created before the admin role existed get a demo admin account."""
    if PRODUCTION:
        return
    with SessionLocal() as db:
        if db.query(User).filter(User.role == UserRole.ADMIN).first() or not db.query(User).count():
            return
        db.add(User(user_id=U_ADMIN, name="Admin (Demo)", username="admin", password_hash=hash_password(DEMO_PASSWORD), role=UserRole.ADMIN))
        db.commit()


def seed_first_admin(db: Session) -> None:
    """Production: create the first admin from ADMIN_USERNAME / ADMIN_PASSWORD when there are no users."""
    if db.query(User).count() > 0:
        return
    username = (os.getenv("ADMIN_USERNAME") or "").strip().lower()
    password = os.getenv("ADMIN_PASSWORD") or ""
    if not username or len(password) < MIN_PASSWORD_LENGTH:
        raise RuntimeError(
            f"APP_MODE=production with an empty database needs ADMIN_USERNAME and ADMIN_PASSWORD (min {MIN_PASSWORD_LENGTH} characters)."
        )
    db.add(
        User(
            name="Administrator",
            username=username,
            password_hash=hash_password(password),
            role=UserRole.ADMIN,
            must_change_password=True,
        )
    )
    db.commit()


def seed_initial_data(db: Session) -> None:
    if db.query(User).count() > 0:
        return
    if PRODUCTION:
        seed_first_admin(db)
        return

    now = _now()
    ago = lambda **kw: now - timedelta(**kw)  # noqa: E731
    pw = lambda: hash_password(DEMO_PASSWORD)  # noqa: E731
    users = [
        User(user_id=U_SITE, name="Ramesh Kumar (Sr Civil Engineer)", username="ramesh", password_hash=pw(), role=UserRole.SITE_OFFICE),
        User(user_id=U_DEO, name="Deepak Verma (P&M DEO)", username="deepak", password_hash=pw(), role=UserRole.DEO),
        User(user_id=U_MECH, name="Vikram Singh (Mechanical Manager)", username="vikram", password_hash=pw(), role=UserRole.MECH_ENGINEER),
        User(user_id=U_PM, name="Meera Joshi (P&M In-charge)", username="meera", password_hash=pw(), role=UserRole.PM_INCHARGE),
        User(user_id=U_STORE, name="Suresh Patil (Site Store)", username="suresh", password_hash=pw(), role=UserRole.SITE_STORE),
        User(user_id=U_CENTRAL, name="Ananya Nair (Central Store)", username="ananya", password_hash=pw(), role=UserRole.CENTRAL_STORE),
        User(user_id=U_MGMT, name="Rajeshwari Iyer (Management)", username="rajeshwari", password_hash=pw(), role=UserRole.MANAGEMENT),
        User(user_id=U_ADMIN, name="Admin (Demo)", username="admin", password_hash=pw(), role=UserRole.ADMIN),
    ]
    site_a, site_b = Site(site_id=SITE_A_ID, name="Site A"), Site(site_id=SITE_B_ID, name="Site B")
    for u in users:  # demo staff work at both sites; management, central store and admin see every site anyway
        if u.role not in ALL_SITE_ROLES:
            u.sites = [site_a, site_b]
    B, A = MachineStatus.BROKEN_DOWN, MachineStatus.ACTIVE
    machines = [
        Machine(machine_id=_m(1), name="Excavator 3000 (CAT 320D)", location="Site A - Zone 1", status=B),
        Machine(machine_id=_m(2), name="Tower Crane TC-6015", location="Site A - Zone 2", status=B),
        Machine(machine_id=_m(3), name="Transit Mixer TM-09", location="Site B - Batching Plant", status=B),
        Machine(machine_id=_m(4), name="Backhoe Loader JCB-3DX", location="Site B - Utility Trench", status=B),
        Machine(machine_id=_m(5), name="Motor Grader MG-140", location="Site A - Access Road", status=B),
        Machine(machine_id=_m(6), name="Vibro Roller VR-210", location="Site A - Embankment", status=A),
        Machine(machine_id=_m(7), name="Concrete Boom Placer BP-42", location="Site B - Podium Slab", status=A),
        Machine(machine_id=_m(8), name="Wheel Loader WL-950", location="Site A - Stockpile", status=A),
        Machine(machine_id=_m(9), name="Soil Compactor SC-80", location="Site B - Foundation Pit", status=B),
        Machine(machine_id=_m(10), name="Dump Truck DT-22", location="Site A - Haul Road", status=B),
    ]

    for m in machines:
        m.site_id = SITE_A_ID if m.location.startswith("Site A") else SITE_B_ID
    tickets, events, files = [], [], []
    PDF_DEMO = b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Count 1/Kids[3 0 R]>>endobj\n3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 120]>>endobj\ntrailer<</Root 1 0 R>>\n%%EOF\n"
    PNG_DEMO = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

    def add(n: int, machine: int, status_: TicketStatus, steps, parts=(), attach=(), **fields):
        """steps: [(actor, to_status, hours_ago[, note[, payload[, (event_type, phase, tone)]]])] oldest first;
        the first step is the report. parts: [TicketPart]; attach: [(kind, filename, content_type, data, uploader, hours_ago)]."""
        tid = f"90000000-0000-4000-8000-{n:012d}"
        prev = None
        for actor, to, hrs, *extra in steps:
            note, payload, kind = (list(extra) + [None, None, None])[:3]
            ev = TicketEvent(
                ticket_id=tid, actor_id=actor, from_status=prev, to_status=to, created_at=ago(hours=hrs),
                note=note, payload=json.dumps(payload, default=str) if payload else None,
            )
            if kind:
                ev.event_type, ev.phase, ev.tone = kind
            events.append(ev)
            prev = to
        row = dict(ticket_id=tid, machine_id=_m(machine), reported_by=steps[0][0], status=status_,
                   created_at=ago(hours=steps[0][2]), stage_entered_at=ago(hours=steps[-1][2]))
        row.update(fields)  # a ticket can override when it entered its current stage
        t = Ticket(**row)
        t.parts = list(parts)
        tickets.append(t)
        for kind, filename, ctype, data, who, hrs in attach:
            files.append(TicketFile(ticket_id=tid, kind=kind, filename=filename, content_type=ctype, size=len(data),
                                    data=data, uploaded_by=who, uploaded_at=ago(hours=hrs)))

    PI, PPC, PD = "pending_inspection", "pending_parts_check", "pending_dispatch"
    QR, PQ, PA, PVD, RIP, CL = (
        "quotation_requested",
        "pending_quotation",
        "pending_approval",
        "pending_vendor_dispatch",
        "repair_in_progress",
        "cleared",
    )
    add(101, 1, S.PENDING_INSPECTION, [(U_SITE, PI, 3.3)])  # overdue
    add(102, 2, S.PENDING_INSPECTION, [(U_SITE, PI, 0.7)])
    PLP, IT = "pending_local_purchase", "in_transit"
    tomorrow, in5 = date.today() + timedelta(days=1), date.today() + timedelta(days=5)
    IN_HOUSE_NOTE, OUTSIDE_NOTE = {"venue": "in_house"}, {"venue": "outside"}
    K_DISPATCHED = ("parts.dispatched", "parts", "success")
    K_LOCAL_ASKED = ("parts.local_purchase_requested", "parts", "pending")
    K_RECEIVED = ("parts.received", "parts", "success")

    # 103: one part waiting on the central store (central store's task)
    add(
        103, 3, S.PENDING_DISPATCH,
        [(U_DEO, PI, 7), (U_MECH, PPC, 6.5, "Main planetary drum gearbox bearing seized.", IN_HOUSE_NOTE),
         (U_MECH, PD, 5, "OEM planetary gearbox bearing assembly x1 (not in site store)")],
        parts=[TicketPart(name="OEM planetary gearbox bearing assembly x1 (not in site store)", state="pending_dispatch")],
        attach=[("parts_request", "bearing-label.png", "image/png", PNG_DEMO, U_MECH, 5)],
        issue_description="Main planetary drum gearbox bearing seized.",
        repair_venue=RepairVenue.IN_HOUSE,
        parts_required="OEM planetary gearbox bearing assembly x1 (not in site store)",
        requisition_by=U_MECH,
        inspected_at=ago(hours=6.5),
    )
    # 104: outside repair, quote approved, machine still to be sent to the vendor
    add(
        104, 4, S.PENDING_VENDOR_DISPATCH,
        [(U_SITE, PI, 10), (U_PM, QR, 9.5, "Stabiliser hydraulic cylinder leaking; seals and rod damaged.", OUTSIDE_NOTE),
         (U_PM, PQ, 9, "Asked Shree Hydraulics and one other vendor for quotes."),
         (U_PM, PA, 3, "Rebuild cylinder, new seal kit, 5 working days"),
         (U_MGMT, PVD, 2, "Approved. Go ahead with Shree Hydraulics.")],
        attach=[("quotation", "shree-hydraulics-quote.pdf", "application/pdf", PDF_DEMO, U_PM, 3)],
        issue_description="Stabiliser hydraulic cylinder leaking; seals and rod damaged.",
        repair_venue=RepairVenue.OUTSIDE,
        vendor_name="Shree Hydraulics, Pune",
        quote_amount=48500.0,
        quote_details="Rebuild cylinder, new seal kit, 5 working days",
        approval_note="Approved. Go ahead with Shree Hydraulics.",
        eta_date=in5,
        inspected_at=ago(hours=9),
    )
    # 105: parts were in the site store, repair under way (mechanical team's task)
    add(
        105, 5, S.REPAIR_IN_PROGRESS,
        [(U_SITE, PI, 14), (U_MECH, PPC, 13, "Tandem drive chain snapped; link kit in site store.", IN_HOUSE_NOTE),
         (U_MECH, RIP, 12)],
        issue_description="Tandem drive chain snapped; link kit in site store.",
        repair_venue=RepairVenue.IN_HOUSE,
        inspected_at=ago(hours=13),
    )
    # 106: repaired from site stock and already closed (machine is back in service)
    add(
        106, 6, S.CLOSED,
        [(U_SITE, PI, 28), (U_MECH, PPC, 27, "Alternator belt tensioner pulley failed.", IN_HOUSE_NOTE),
         (U_MECH, RIP, 26), (U_MECH, CL, 20),
         (U_MECH, "closed", 20, "Alternator belt tensioner pulley failed; replaced from site store.")],
        issue_description="Alternator belt tensioner pulley failed; replaced from site store.",
        repair_venue=RepairVenue.IN_HOUSE,
        root_cause="Alternator belt tensioner pulley failed; replaced from site store.",
        repair_cost=1800.0,
        inspected_at=ago(hours=27),
        cleared_at=ago(hours=20),
        closed_at=ago(hours=20),
    )
    # 112: three parts, each on its own path. Hose received, seal kit on its way from central,
    # filter to be bought locally. Repair is held until all three are in (mechanical team's task now).
    hose_n, seal_n, filt_n = "Hydraulic hose 1in x2", "Seal kit SK-42", "Return filter RF-9"
    add(
        112, 9, S.PENDING_LOCAL_PURCHASE,
        [(U_SITE, PI, 30), (U_MECH, PPC, 29, "Hydraulic pump leaking and return line damaged.", IN_HOUSE_NOTE),
         (U_MECH, PD, 28, f"{hose_n}; {seal_n}; {filt_n}", {"parts": [hose_n, seal_n, filt_n]}),
         (U_CENTRAL, PD, 22, "Blue Dart AWB 4412", {"eta_date": tomorrow, "part": hose_n}, K_DISPATCHED),
         (U_CENTRAL, PD, 20, "Not in central stock. Please buy at site.", {"part": filt_n}, K_LOCAL_ASKED),
         (U_CENTRAL, PLP, 16, "Blue Dart AWB 4430", {"eta_date": tomorrow, "part": seal_n}, K_DISPATCHED),
         (U_STORE, PLP, 6, "GRN-2231", {"part": hose_n}, K_RECEIVED)],
        parts=[
            TicketPart(name=hose_n, state="received", source="central", dispatch_details="Blue Dart AWB 4412", received_note="GRN-2231"),
            TicketPart(name=seal_n, state="in_transit", source="central", dispatch_details="Blue Dart AWB 4430", eta_date=tomorrow),
            TicketPart(name=filt_n, state="pending_local_purchase", source="local",
                       dispatch_details="Central store asks site to purchase locally: Not in central stock. Please buy at site."),
        ],
        attach=[("parts_request", "pump-photo.png", "image/png", PNG_DEMO, U_MECH, 28),
                ("dispatch", "challan-4412.pdf", "application/pdf", PDF_DEMO, U_CENTRAL, 22),
                ("dispatch", "challan-4430.pdf", "application/pdf", PDF_DEMO, U_CENTRAL, 16)],
        issue_description="Hydraulic pump leaking and return line damaged.",
        repair_venue=RepairVenue.IN_HOUSE,
        parts_required=f"{hose_n}; {seal_n}; {filt_n}",
        requisition_by=U_MECH,
        parts_source="local",
        dispatch_details="Central store asks site to purchase locally: Not in central stock. Please buy at site.",
        parts_received_note="GRN-2231",
        eta_date=tomorrow,
        inspected_at=ago(hours=29),
        stage_entered_at=ago(hours=16),
    )
    # 113: outside repair, vendor quote waiting for management (management's task)
    add(
        113, 10, S.PENDING_APPROVAL,
        [(U_SITE, PI, 20), (U_PM, QR, 19.5, "Turbocharger bearing failed; oil starvation suspected.", OUTSIDE_NOTE),
         (U_PM, PQ, 18, "Asked two vendors; Turbo Care quoted lowest."),
         (U_PM, PA, 4, "Overhaul turbocharger, new bearings and seals, 4 working days")],
        attach=[("quotation", "turbo-care-quote.pdf", "application/pdf", PDF_DEMO, U_PM, 4)],
        issue_description="Turbocharger bearing failed; oil starvation suspected.",
        repair_venue=RepairVenue.OUTSIDE,
        vendor_name="Turbo Care Services, Nashik",
        quote_amount=62000.0,
        quote_details="Overhaul turbocharger, new bearings and seals, 4 working days",
        inspected_at=ago(hours=19.5),
    )

    # Past repairs so the dashboard's 12-month machine history has something to show (111 is older than a year).
    CLO = "closed"
    for n, machine, days, issue, cause, cost in [
        (107, 1, 40, "Hydraulic hose burst", "Worn hose", 3200.0),
        (108, 1, 130, "Track chain tension loose", "Pin and bush wear", 5400.0),
        (109, 1, 250, "Engine overheating", "Radiator clogged with dust", 12800.0),
        (110, 5, 200, "Blade cutting edge worn", "Normal wear, late replacement", 7600.0),
        (111, 1, 400, "Swing bearing noise", "Bearing wear", 9100.0),
    ]:
        h = days * 24
        add(
            n, machine, S.CLOSED,
            [(U_SITE, PI, h), (U_MECH, PPC, h - 1), (U_MECH, RIP, h - 2), (U_MECH, CL, h - 10), (U_PM, CLO, h - 12)],
            issue_description=issue,
            repair_venue=RepairVenue.IN_HOUSE,
            root_cause=cause,
            repair_cost=cost,
            inspected_at=ago(hours=h - 1),
            cleared_at=ago(hours=h - 10),
            closed_at=ago(hours=h - 12),
        )

    db.add_all([site_a, site_b])
    db.add_all(users)
    db.add_all(machines)
    db.flush()  # parents must exist before dependent rows
    db.add_all(tickets)
    db.flush()
    db.add_all(events)
    db.add_all(files)
    db.commit()


def check_schema() -> None:
    """Fail fast with a clear message if the DB still has the pre-SOP table layout."""
    insp = inspect(engine)
    if insp.has_table("tickets") and "repair_venue" not in {c["name"] for c in insp.get_columns("tickets")}:
        raise RuntimeError(
            "Database has an old SiteGuard schema (missing repair_venue on tickets). "
            "Render/GitHub deploy will fail until DATABASE_URL points at a fresh Neon database, "
            "or you run DROP SCHEMA public CASCADE; CREATE SCHEMA public; in the Neon SQL editor."
        )


def add_missing_columns() -> None:
    """Tiny forward migration for databases created before a column existed (create_all skips those)."""
    insp = inspect(engine)
    if not insp.has_table("tickets"):
        return
    cols = {c["name"] for c in insp.get_columns("tickets")}
    with engine.begin() as conn:
        if "invoice_number" not in cols:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN invoice_number VARCHAR(100)"))
        if "quotation_request_note" not in cols:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN quotation_request_note TEXT"))
        if "vendor_dispatch_note" not in cols:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN vendor_dispatch_note TEXT"))
        if "vehicle_received_note" not in cols:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN vehicle_received_note TEXT"))
        if "requisition_by" not in cols:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN requisition_by VARCHAR(36)"))
        if "parts_source" not in cols:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN parts_source VARCHAR(10)"))
        if "parts_issue_note" not in cols:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN parts_issue_note TEXT"))
        if "parts_received_note" not in cols:
            conn.execute(text("ALTER TABLE tickets ADD COLUMN parts_received_note TEXT"))
        if insp.has_table("ticket_events"):
            ev_cols = {c["name"] for c in insp.get_columns("ticket_events")}
            for name, ddl in (("event_type", "VARCHAR(50)"), ("phase", "VARCHAR(20)"), ("tone", "VARCHAR(10)"), ("payload", "TEXT")):
                if name not in ev_cols:
                    conn.execute(text(f"ALTER TABLE ticket_events ADD COLUMN {name} {ddl}"))


def add_account_columns() -> None:
    """Forward migration for the user / site / machine management columns."""
    insp = inspect(engine)
    wanted = {
        "users": (("is_active", "BOOLEAN NOT NULL DEFAULT TRUE"), ("must_change_password", "BOOLEAN NOT NULL DEFAULT FALSE")),
        "machines": (
            ("site_id", "VARCHAR(36)"),
            ("asset_code", "VARCHAR(50)"),
            ("make_model", "VARCHAR(120)"),
            ("retired", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ),
    }
    with engine.begin() as conn:
        for table, columns in wanted.items():
            if not insp.has_table(table):
                continue
            have = {c["name"] for c in insp.get_columns(table)}
            for name, ddl in columns:
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


def backfill_sites() -> None:
    """Databases from before sites existed: one site per 'Site X - area' prefix; existing staff keep seeing everything."""
    with SessionLocal() as db:
        orphans = db.query(Machine).filter(Machine.site_id.is_(None)).all()
        if not orphans:
            return
        sites = {s.name: s for s in db.query(Site).all()}
        for m in orphans:
            name = (m.location.split(" - ", 1)[0].strip() if " - " in m.location else "") or "Main site"
            if name not in sites:
                sites[name] = Site(name=name)
                db.add(sites[name])
                db.flush()
            m.site_id = sites[name].site_id
        first_time = db.query(user_sites).count() == 0
        if first_time:
            for u in db.query(User).all():
                if effective_role(u.role) not in ALL_SITE_ROLES:
                    u.sites = list(sites.values())
        db.commit()


def _requisition_raiser_from_events(db: Session, ticket_id: str) -> Optional[str]:
    """Who moved the ticket to pending_dispatch (parts requisition)."""
    ev = (
        db.query(TicketEvent)
        .filter(TicketEvent.ticket_id == ticket_id, TicketEvent.to_status == S.PENDING_DISPATCH.value)
        .order_by(TicketEvent.created_at.desc(), TicketEvent.event_id.desc())
        .first()
    )
    return ev.actor_id if ev else None


def migrate_stuck_quotation_request_logs() -> None:
    """No-op: pending_quotation is the submit-to-management step after vendor RFQ remarks."""
    return


def migrate_cleared_to_closed() -> None:
    """Closing is automatic now: tickets left 'cleared' by older builds close with their inspection findings."""
    if not inspect(engine).has_table("tickets"):
        return
    with SessionLocal() as db:
        now = _now()
        for ticket in db.query(Ticket).filter(Ticket.status == S.CLEARED).all():
            ticket.root_cause = ticket.issue_description
            ticket.closed_at = ticket.cleared_at or now
            ticket.status = S.CLOSED
            ticket.stage_entered_at = now
        db.commit()


def backfill_requisition_by() -> None:
    """Tickets requisitioned before requisition_by existed stay routed to site store otherwise."""
    if not inspect(engine).has_table("tickets") or not inspect(engine).has_table("ticket_events"):
        return
    with SessionLocal() as db:
        open_req = (
            db.query(Ticket)
            .filter(
                Ticket.requisition_by.is_(None),
                Ticket.status.in_((S.PENDING_DISPATCH, S.IN_TRANSIT)),
            )
            .all()
        )
        if not open_req:
            return
        for ticket in open_req:
            raiser = _requisition_raiser_from_events(db, ticket.ticket_id)
            if raiser:
                ticket.requisition_by = raiser
        db.commit()


# Old events stored display text in `note` ("Rejected: ...", "Root cause: ..."). One-time clean-up when
# a row has no event_type yet: classify it and keep only what the user actually wrote.
_OLD_NOTE_PREFIXES = (
    "in_house: ", "outside: ", "Requisition: ", "Purchase locally: ", "Ordered locally: ", "Wrong parts: ",
    "Rejected: ", "Sent to vendor: ", "Not sent yet: ", "Received at site: ", "Spares received at site: ", "Root cause: ",
)
_OLD_GENERIC_NOTES = {
    "Spares available in site store", "Spares received at site", "Breakdown cleared", "Quotation request logged",
    "Quotation approved",
}


def clean_legacy_note(note: Optional[str]) -> Optional[str]:
    text_ = (note or "").strip()
    if not text_ or text_ in _OLD_GENERIC_NOTES:
        return None
    for prefix in _OLD_NOTE_PREFIXES:
        if text_.startswith(prefix):
            return text_[len(prefix):].strip() or None
    return text_.replace("📎 ", "").strip() or None


def backfill_event_types() -> None:
    if not inspect(engine).has_table("ticket_events"):
        return
    with SessionLocal() as db:
        old = db.query(TicketEvent).filter(TicketEvent.event_type.is_(None)).all()
        for ev in old:
            ev.event_type, ev.phase, ev.tone = classify_event(ev.from_status, ev.to_status)
            ev.note = clean_legacy_note(ev.note)
        if old:
            db.commit()


def sync_postgres_enum_labels(type_name: str, labels: list[str]) -> None:
    """create_all does not add new values to an existing PostgreSQL ENUM type."""
    if "postgresql" not in DATABASE_URL:
        return
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT e.enumlabel FROM pg_enum e "
                "JOIN pg_type t ON e.enumtypid = t.oid "
                "WHERE t.typname = :typ"
            ),
            {"typ": type_name},
        ).fetchall()
        conn.commit()
    if not rows:
        return
    existing = {r[0] for r in rows}
    # Must use a separate engine with AUTOCOMMIT; cannot change isolation on a connection mid-transaction.
    autocommit_engine = engine.execution_options(isolation_level="AUTOCOMMIT")
    for label in labels:
        if label in existing:
            continue
        with autocommit_engine.connect() as conn:
            conn.execute(text(f"ALTER TYPE {type_name} ADD VALUE '{label}'"))
        existing.add(label)


@asynccontextmanager
async def lifespan(app: FastAPI):
    check_schema()
    Base.metadata.create_all(bind=engine)
    sync_postgres_enum_labels("ticket_status", [s.value for s in TicketStatus])
    sync_postgres_enum_labels("user_role", [r.value for r in UserRole])
    sync_postgres_enum_labels("repair_venue", [v.value for v in RepairVenue])
    add_missing_columns()
    add_account_columns()
    backfill_event_types()
    migrate_legacy_user_roles()
    backfill_requisition_by()
    migrate_stuck_quotation_request_logs()
    migrate_cleared_to_closed()
    with SessionLocal() as db:
        seed_initial_data(db)
        sync_demo_passwords_if_needed(db)
    backfill_sites()
    ensure_demo_admin()
    backfill_parts()
    yield


# ============================================================================
# 6. Pydantic schemas
# ============================================================================


class LoginRequest(BaseModel):
    username: str = Field(..., max_length=50)
    password: str = Field(..., max_length=200)


class TicketCreateRequest(BaseModel):
    machine_id: str


class InspectRequest(BaseModel):
    issue_description: str = Field(..., min_length=3, max_length=2000)
    repair_venue: RepairVenue


class PartsCheckRequest(BaseModel):
    available: bool
    parts_required: Optional[str] = Field(default=None, max_length=1000)  # one part, or free text
    parts: Optional[List[str]] = Field(default=None, max_length=20)  # parts to get from the central store
    stock_parts: Optional[List[str]] = Field(default=None, max_length=20)  # parts taken from the site store

    @model_validator(mode="after")
    def need_parts_list(self) -> "PartsCheckRequest":
        if not self.available:
            items = [p.strip() for p in (self.parts or []) if p and p.strip()] or (
                [self.parts_required.strip()] if (self.parts_required or "").strip() else []
            )
            if not items:
                raise ValueError("List the parts required when they are not in the site store.")
            stock = [p.strip() for p in (self.stock_parts or []) if p and p.strip()]
            if any(len(p) > 300 for p in items + stock):
                raise ValueError("Each part description must be 300 characters or fewer.")
            self.parts, self.stock_parts = items, stock
        return self


class DispatchRequest(BaseModel):
    dispatch_details: str = Field(..., min_length=2, max_length=500)
    eta_date: date
    part_id: Optional[int] = None  # optional while only one part is waiting


class LocalPurchaseRequest(BaseModel):
    """Central store asks the mechanical team to purchase the parts at site."""

    note: str = Field(..., min_length=3, max_length=500)
    part_id: Optional[int] = None


class LocalPurchaseOrdered(BaseModel):
    """Mechanical team confirms the parts were ordered locally."""

    note: str = Field(..., min_length=3, max_length=1000)
    eta_date: date
    part_id: Optional[int] = None


class WrongPartsRequest(BaseModel):
    note: str = Field(..., min_length=3, max_length=1000)
    eta_date: Optional[date] = None  # expected arrival of the exchange, when buying locally


class ReceiveRequest(BaseModel):
    accepted: bool = True
    note: Optional[str] = Field(default=None, max_length=1000)  # GRN when accepted; what's wrong when rejected
    eta_date: Optional[date] = None  # expected exchange arrival (local purchase), when rejected at GRN
    part_id: Optional[int] = None

    @model_validator(mode="after")
    def receipt_rules(self) -> "ReceiveRequest":
        text = (self.note or "").strip()
        if not self.accepted:
            if len(text) < 3:
                raise ValueError("Describe what is wrong with the parts.")
            self.note = text
        elif text:
            self.note = text
        return self


class QuotationRequestMessage(BaseModel):
    note: str = Field(default="", max_length=1000)
    attachment_name: Optional[str] = Field(default=None, max_length=150)


class QuotationRequestContinue(BaseModel):
    note: str = Field(..., min_length=3, max_length=1000)


class QuotationRequest(BaseModel):
    quote_details: str = Field(..., min_length=3, max_length=1000)  # remarks; amounts live on the attachment


class ApprovalRequest(BaseModel):
    approved: bool
    note: Optional[str] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def rejection_needs_note(self) -> "ApprovalRequest":
        if not self.approved and not (self.note or "").strip():
            raise ValueError("Give a reason when rejecting a quotation.")
        return self


class VendorDispatchRequest(BaseModel):
    sent_to_vendor: bool
    note: str = Field(..., min_length=3, max_length=1000)


class VehicleReceiveRequest(BaseModel):
    note: str = Field(..., min_length=3, max_length=1000)


class FileInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    file_id: str
    kind: str
    filename: str
    content_type: str
    size: int
    uploaded_at: datetime

    @field_validator("uploaded_at")
    @classmethod
    def force_utc(cls, v: datetime) -> datetime:
        return as_utc(v)


class PartInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    part_id: int
    name: str
    state: str
    source: Optional[str] = None
    dispatch_details: Optional[str] = None
    eta_date: Optional[date] = None
    issue_note: Optional[str] = None
    received_note: Optional[str] = None


class TicketResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    parts: List[PartInfo] = []
    ticket_id: str
    machine_id: str
    reported_by: str
    status: TicketStatus
    issue_description: Optional[str] = None
    repair_venue: Optional[RepairVenue] = None
    parts_required: Optional[str] = None
    requisition_by: Optional[str] = None
    dispatch_details: Optional[str] = None
    parts_source: Optional[str] = None
    parts_issue_note: Optional[str] = None
    vendor_name: Optional[str] = None
    quote_amount: Optional[float] = None
    quote_details: Optional[str] = None
    approval_note: Optional[str] = None
    quotation_request_note: Optional[str] = None
    vendor_dispatch_note: Optional[str] = None
    vehicle_received_note: Optional[str] = None
    parts_received_note: Optional[str] = None
    eta_date: Optional[date] = None
    root_cause: Optional[str] = None
    repair_cost: Optional[float] = None
    closure_notes: Optional[str] = None
    invoice_number: Optional[str] = None
    files: List[FileInfo] = []
    cost_over_quote: Optional[float] = None  # set when the final cost exceeds the approved quotation
    created_at: datetime
    stage_entered_at: datetime
    inspected_at: Optional[datetime] = None
    cleared_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    sla_due_at: Optional[datetime] = None
    is_overdue: bool = False
    downtime_hours: float = 0.0

    @field_validator("created_at", "stage_entered_at", "inspected_at", "cleared_at", "closed_at")
    @classmethod
    def force_utc(cls, v: Optional[datetime]) -> Optional[datetime]:
        # SQLite returns naive datetimes; without a timezone the browser would read them as local time.
        return as_utc(v) if v else v

    @model_validator(mode="after")
    def compute_derived(self) -> "TicketResponse":
        self.sla_due_at = sla_due_at(self.status, self.stage_entered_at, self.eta_date)
        self.is_overdue = self.sla_due_at is not None and _now() > self.sla_due_at
        end = as_utc(self.cleared_at) if self.cleared_at else _now()
        self.downtime_hours = round((end - as_utc(self.created_at)).total_seconds() / 3600.0, 2)
        if self.repair_cost is not None and self.quote_amount is not None and self.repair_cost > self.quote_amount:
            self.cost_over_quote = round(self.repair_cost - self.quote_amount, 2)
        return self


# ============================================================================
# 7. App, auth dependencies, helpers
# ============================================================================

app = FastAPI(title="SiteGuard Machinery Breakdown Tracker", version="3.0.0", lifespan=lifespan)


@app.exception_handler(StatementError)
@app.exception_handler(DataError)
@app.exception_handler(OperationalError)
def database_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Return JSON (not plain text) so the mobile UI can show a useful message."""
    msg = str(exc.orig) if getattr(exc, "orig", None) else str(exc)
    if "quotation_requested" in msg and "enum" in msg.lower():
        detail = (
            "Database enum is missing the quotation_requested status. "
            "Restart the app so startup migrations can run, or use a fresh database."
        )
    else:
        detail = "A database error occurred. Restart the app or reset the demo database."
    return JSONResponse(status_code=500, content={"detail": detail})


# The UI is served from the same origin, so CORS is off unless origins are listed explicitly.
_cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def get_current_user(authorization: Optional[str] = Header(default=None), db: Session = Depends(get_db)) -> User:
    scheme, _, token = (authorization or "").partition(" ")
    user_id = read_token(token) if scheme.lower() == "bearer" else None
    user = db.get(User, user_id) if user_id else None
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Please log in again.")
    db.info["user"] = user  # lets get_ticket enforce site access without threading the user through every route
    return user


def require_roles(*roles: UserRole) -> Callable[..., User]:
    def checker(user: User = Depends(get_current_user)) -> User:
        if effective_role(user.role) not in roles:
            raise HTTPException(status_code=403, detail="Your role cannot do this action.")
        return user

    return checker


MECH = (UserRole.MECH_ENGINEER, UserRole.PM_INCHARGE)

_MECH_TASK_STATUSES = (
    S.PENDING_INSPECTION,
    S.PENDING_PARTS_CHECK,
    S.PENDING_LOCAL_PURCHASE,
    S.QUOTATION_REQUESTED,
    S.PENDING_QUOTATION,
    S.PENDING_VENDOR_DISPATCH,
    S.VENDOR_REPAIR_IN_PROGRESS,
    S.REPAIR_IN_PROGRESS,
)
# Single source of truth for the "My tasks" queue (mirrored in bootstrap for the SPA).
TASK_STATUSES_BY_ROLE: dict[UserRole, tuple[TicketStatus, ...]] = {
    UserRole.SITE_OFFICE: (),
    UserRole.DEO: (),
    UserRole.MECH_ENGINEER: _MECH_TASK_STATUSES,
    UserRole.PM_INCHARGE: _MECH_TASK_STATUSES + (S.CLEARED,),
    UserRole.SITE_STORE: (S.IN_TRANSIT,),
    UserRole.CENTRAL_STORE: (S.PENDING_DISPATCH,),
    UserRole.MANAGEMENT: (S.PENDING_APPROVAL,),
    UserRole.ADMIN: (),
}

# These roles see every site. Everyone else only sees the sites an administrator assigned to them.
ALL_SITE_ROLES = (UserRole.ADMIN, UserRole.MANAGEMENT, UserRole.CENTRAL_STORE)


def visible_site_ids(user: User) -> Optional[set]:
    """None means every site."""
    if effective_role(user.role) in ALL_SITE_ROLES:
        return None
    return {s.site_id for s in user.sites}


def machine_visible(user: User, machine: Optional[Machine]) -> bool:
    ids = visible_site_ids(user)
    return ids is None or (machine is not None and machine.site_id in ids)


def ticket_visible(user: User, ticket: Ticket) -> bool:
    return machine_visible(user, ticket.machine)

STAGE_LABELS: dict[str, str] = {
    "pending_inspection": "Awaiting inspection",
    "pending_parts_check": "Checking site store stock",
    "pending_dispatch": "Awaiting central store",
    "pending_local_purchase": "Buy parts at site",
    "in_transit": "Parts on the way",
    "quotation_requested": "Awaiting vendor quotes",
    "pending_quotation": "Submit quote to management",
    "pending_approval": "Awaiting management OK",
    "pending_vendor_dispatch": "Send machine to vendor",
    "vendor_repair_in_progress": "At vendor workshop",
    "repair_in_progress": "Workshop repair on site",
    "cleared": "Machine ready (closing)",
    "closed": "Closed",
}


_LEGACY_USER_ROLE: dict[str, UserRole] = {
    "supervisor": UserRole.MECH_ENGINEER,
    "head_office": UserRole.CENTRAL_STORE,
}


def effective_role(role: UserRole) -> UserRole:
    return _LEGACY_USER_ROLE.get(role.value, role)


def task_statuses_for_role(role: UserRole) -> list[str]:
    return [s.value for s in TASK_STATUSES_BY_ROLE.get(effective_role(role), ())]


# Parts are acted on one by one, so a ticket with several parts can sit in several queues at once.
PART_STATES_BY_ROLE: dict[UserRole, tuple[str, ...]] = {
    UserRole.MECH_ENGINEER: ("pending_local_purchase",),
    UserRole.PM_INCHARGE: ("pending_local_purchase",),
    UserRole.SITE_STORE: ("in_transit",),
    UserRole.CENTRAL_STORE: ("pending_dispatch",),
}


def ticket_in_my_queue(me: User, ticket: Ticket) -> bool:
    if ticket.status.value in task_statuses_for_role(me.role):
        return True
    mine = PART_STATES_BY_ROLE.get(effective_role(me.role), ())
    if any(p.state in mine for p in ticket.parts):
        return True
    return False


BOARD_ROLES = (UserRole.MANAGEMENT, UserRole.PM_INCHARGE)


def can_view_board(user: User) -> bool:
    return effective_role(user.role) in BOARD_ROLES


def migrate_legacy_user_roles() -> None:
    """Databases created from sql/seed.sql still label Vikram as supervisor, etc."""
    if not inspect(engine).has_table("users"):
        return
    pairs = (("supervisor", "mech_engineer"), ("head_office", "central_store"))
    with engine.begin() as conn:
        for old, new in pairs:
            if "postgresql" in DATABASE_URL:
                conn.execute(
                    text("UPDATE users SET role = CAST(:new AS user_role) WHERE role::text = :old"),
                    {"old": old, "new": new},
                )
            else:
                conn.execute(text("UPDATE users SET role = :new WHERE role = :old"), {"old": old, "new": new})


def get_ticket(db: Session, ticket_id: str) -> Ticket:
    ticket = db.get(Ticket, ticket_id)
    user = db.info.get("user")
    if not ticket or (user is not None and not ticket_visible(user, ticket)):
        raise HTTPException(status_code=404, detail="Ticket not found.")
    return ticket


def log_event(
    ticket: Ticket,
    actor: User,
    from_status: Optional[str],
    to_status: str,
    note: Optional[str] = None,
    payload: Optional[dict] = None,
    when: Optional[datetime] = None,
    kind: Optional[tuple[str, str, str]] = None,  # (event_type, phase, tone); default: from the stage pair
) -> TicketEvent:
    event_type, phase, tone = kind or (None, None, None)
    return TicketEvent(
        event_type=event_type,
        phase=phase,
        tone=tone,
        ticket_id=ticket.ticket_id,
        actor_id=actor.user_id,
        from_status=from_status,
        to_status=to_status,
        note=(note or "").strip() or None,
        payload=json.dumps(payload, default=str) if payload else None,
        created_at=when or _now(),
    )


def move_ticket(
    db: Session,
    ticket: Ticket,
    new_status: TicketStatus,
    actor: User,
    note: Optional[str] = None,
    payload: Optional[dict] = None,
) -> None:
    """Single entry point for status changes: validates the transition and logs it.

    `note` is only what the user typed (None when they typed nothing); structured facts go in `payload`.
    """
    if new_status not in ALLOWED_TRANSITIONS[ticket.status]:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot move ticket from '{ticket.status.value}' to '{new_status.value}'.",
        )
    now = _now()
    db.add(log_event(ticket, actor, ticket.status.value, new_status.value, note, payload, now))
    ticket.status = new_status
    ticket.stage_entered_at = now


def finish(db: Session, ticket: Ticket) -> TicketResponse:
    tid = ticket.ticket_id
    db.commit()
    loaded = (
        db.query(Ticket)
        .options(selectinload(Ticket.files), selectinload(Ticket.parts))
        .filter(Ticket.ticket_id == tid)
        .one()
    )
    return TicketResponse.model_validate(loaded)


# ---- parts phase: per-part actions roll up into one ticket status ------------------------------------

PARTS_PHASE = (S.PENDING_DISPATCH, S.PENDING_LOCAL_PURCHASE, S.IN_TRANSIT)


def parts_headline(ticket: Ticket) -> TicketStatus:
    """The ticket shows the earliest supply step any outstanding part is at; repair starts when none is left."""
    outstanding = {p.state for p in ticket.parts if p.state != PART_RECEIVED}
    return next((s for s in PARTS_PHASE if s.value in outstanding), S.REPAIR_IN_PROGRESS)


def pick_part(ticket: Ticket, part_id: Optional[int], state_: str, busy_detail: str) -> TicketPart:
    """The part an action is about. part_id may be left out while exactly one part is at that step."""
    if part_id is not None:
        part = next((p for p in ticket.parts if p.part_id == part_id), None)
        if not part:
            raise HTTPException(status_code=404, detail="Part not found on this ticket.")
        if part.state != state_:
            raise HTTPException(status_code=409, detail=busy_detail)
        return part
    waiting = [p for p in ticket.parts if p.state == state_]
    if not waiting:
        raise HTTPException(status_code=409, detail=busy_detail)
    if len(waiting) > 1:
        raise HTTPException(status_code=422, detail="Choose which part this is for.")
    return waiting[0]


def part_event(
    db: Session,
    ticket: Ticket,
    actor: User,
    part: TicketPart,
    kind: tuple[str, str, str],
    note: Optional[str] = None,
    payload: Optional[dict] = None,
) -> None:
    """Log one per-part action and re-derive the ticket status from all its parts."""
    before = ticket.status
    target = parts_headline(ticket)
    if target not in ALLOWED_TRANSITIONS[before]:
        raise HTTPException(status_code=409, detail=f"Cannot move ticket from '{before.value}' to '{target.value}'.")
    now = _now()
    # Name the part in the history only when there is more than one to tell apart.
    facts = {**({"part_id": part.part_id, "part": part.name} if len(ticket.parts) > 1 else {}), **(payload or {})}
    db.add(log_event(ticket, actor, before.value, target.value, note, facts, now, kind=kind))
    if target != before:  # the stage clock only restarts when the ticket really moves on
        ticket.status = target
        ticket.stage_entered_at = now
    etas = [p.eta_date for p in ticket.parts if p.state == "in_transit" and p.eta_date]
    ticket.eta_date = max(etas) if etas else None  # due when the last part is due
    issues = [f"{p.name}: {p.issue_note}" for p in ticket.parts if p.issue_note and p.state != PART_RECEIVED]
    ticket.parts_issue_note = "; ".join(issues) or None


_PART_KIND = {
    "dispatched": ("parts.dispatched", "parts", "success"),
    "local_requested": ("parts.local_purchase_requested", "parts", "pending"),
    "ordered_locally": ("parts.ordered_locally", "parts", "success"),
    "received": ("parts.received", "parts", "success"),
    "wrong_returned": ("parts.wrong_returned", "parts", "problem"),
    "wrong_exchange": ("parts.wrong_exchange", "parts", "problem"),
}


def backfill_parts() -> None:
    """Tickets created before per-part tracking get one part row that mirrors their ticket-level fields."""
    if not inspect(engine).has_table("ticket_parts"):
        return
    with SessionLocal() as db:
        for t in db.query(Ticket).options(selectinload(Ticket.parts)).filter(Ticket.status.in_(PARTS_PHASE)).all():
            if t.parts:
                continue
            db.add(
                TicketPart(
                    ticket_id=t.ticket_id,
                    name=t.parts_required or "Spare parts",
                    state=t.status.value,
                    source=t.parts_source,
                    dispatch_details=t.dispatch_details,
                    eta_date=t.eta_date,
                    issue_note=t.parts_issue_note,
                    issue_at=t.stage_entered_at if t.parts_issue_note else None,
                )
            )
        db.commit()


def close_cleared(db: Session, ticket: Ticket, actor: User) -> None:
    """Breakdown cleared = report closed. The inspection findings are the root cause."""
    ticket.cleared_at = ticket.stage_entered_at
    move_ticket(db, ticket, S.CLOSED, actor, note=ticket.issue_description)
    ticket.root_cause = ticket.issue_description
    ticket.closed_at = ticket.stage_entered_at


def user_payload(u: User) -> dict:
    return {
        "user_id": u.user_id,
        "name": u.name,
        "role": u.role.value,
        "must_change_password": bool(u.must_change_password),
        "sites": [s.name for s in sorted(u.sites, key=lambda s: s.name)],
    }


# ============================================================================
# 8. Routes
# ============================================================================


@app.get("/api/public/config")
def public_config() -> dict:
    """Unauthenticated metadata for the login screen (demo password only on local SQLite)."""
    out: dict = {"app_version": APP_UI_VERSION}
    if DATABASE_URL.startswith("sqlite") and not PRODUCTION:
        out["demo_username"] = "ramesh"
        out["demo_password"] = DEMO_PASSWORD
    return out


@app.post("/api/auth/login")
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> dict:
    user = db.query(User).filter(User.username == payload.username.strip().lower()).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Wrong username or password.")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="This account is switched off. Ask your administrator.")
    return {"token": make_token(user.user_id), "user": user_payload(user)}


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., max_length=200)
    new_password: str = Field(..., max_length=200)


@app.post("/api/auth/change-password")
def change_password(payload: ChangePasswordRequest, me: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    if not verify_password(payload.current_password, me.password_hash):
        raise HTTPException(status_code=422, detail="Your current password is not right.")
    if len(payload.new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=422, detail=f"Use at least {MIN_PASSWORD_LENGTH} characters for the new password.")
    if payload.new_password == payload.current_password:
        raise HTTPException(status_code=422, detail="Choose a password different from the current one.")
    me.password_hash = hash_password(payload.new_password)
    me.must_change_password = False
    db.commit()
    return {"ok": True}


@app.get("/api/bootstrap")
def get_bootstrap_data(me: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    """Current user, machines and all tickets (one call keeps every device in sync)."""
    machines = [m for m in db.query(Machine).all() if machine_visible(me, m)]
    tickets = [
        t
        for t in db.query(Ticket).options(selectinload(Ticket.files), selectinload(Ticket.parts), selectinload(Ticket.machine)).order_by(Ticket.created_at.desc()).all()
        if ticket_visible(me, t)
    ]
    ticket_payloads = [TicketResponse.model_validate(t).model_dump(mode="json") for t in tickets]
    queue = set(task_statuses_for_role(me.role))
    my_tasks = [p for t, p in zip(tickets, ticket_payloads) if ticket_in_my_queue(me, t)]
    return {
        "me": user_payload(me),
        "users": [user_payload(u) for u in db.query(User).all()],  # inactive users stay: old history still names them
        "machines": [
            {
                "machine_id": m.machine_id,
                "name": m.name,
                "location": m.location,
                "status": m.status.value,
                "retired": bool(m.retired),
                "site": m.site.name if m.site else None,
            }
            for m in machines
        ],
        # Only management and the P&M In-charge may see every breakdown (Board, history, machine history).
        # Everyone else receives just the tickets waiting on them.
        "tickets": ticket_payloads if can_view_board(me) else my_tasks,
        "task_statuses": sorted(queue),
        "my_tasks": my_tasks,
        "stage_labels": STAGE_LABELS,
        "app_version": APP_UI_VERSION,
        "demo_mode": not PRODUCTION,
        "server_time": _now().isoformat(),  # lets the UI correct for a wrong device clock
    }


# SOP 1: breakdown reported by Senior Civil Engineer or P&M DEO
@app.post("/api/tickets/create", response_model=TicketResponse, status_code=status.HTTP_201_CREATED)
def create_ticket(
    payload: TicketCreateRequest,
    reporter: User = Depends(require_roles(UserRole.SITE_OFFICE, UserRole.DEO)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    machine = db.get(Machine, payload.machine_id)
    if not machine or not machine_visible(reporter, machine):
        raise HTTPException(status_code=404, detail="Machine not found.")
    if machine.retired:
        raise HTTPException(status_code=409, detail=f"{machine.name} is retired and cannot be reported.")
    existing = (
        db.query(Ticket)
        .filter(Ticket.machine_id == payload.machine_id, Ticket.status.notin_([S.CLEARED, S.CLOSED]))
        .first()
    )
    if existing:
        raise HTTPException(status_code=409, detail=f"{machine.name} already has an open breakdown.")

    ticket = Ticket(reported_by=reporter.user_id, machine_id=machine.machine_id, status=S.PENDING_INSPECTION)
    machine.status = MachineStatus.BROKEN_DOWN
    db.add(ticket)
    db.flush()
    db.add(log_event(ticket, reporter, None, S.PENDING_INSPECTION.value))
    try:
        return finish(db, ticket)
    except IntegrityError:  # two reports raced; the partial unique index caught it
        db.rollback()
        raise HTTPException(status_code=409, detail=f"{machine.name} already has an open breakdown.")


# SOP 2-3: inspection and repair venue decision (Mechanical Engineer / P&M In-charge)
@app.put("/api/tickets/{ticket_id}/inspect", response_model=TicketResponse)
def inspect_ticket(
    ticket_id: str,
    payload: InspectRequest,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    target = S.PENDING_PARTS_CHECK if payload.repair_venue == RepairVenue.IN_HOUSE else S.QUOTATION_REQUESTED
    description = payload.issue_description.strip()
    move_ticket(db, ticket, target, actor, note=description, payload={"venue": payload.repair_venue.value})
    ticket.issue_description = description
    ticket.repair_venue = payload.repair_venue
    ticket.inspected_at = _now()
    return finish(db, ticket)


# SOP 4: site store spare parts check; if unavailable, requisition goes to central store
@app.put("/api/tickets/{ticket_id}/parts-check", response_model=TicketResponse)
def parts_check(
    ticket_id: str,
    payload: PartsCheckRequest,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    if payload.available:
        move_ticket(db, ticket, S.REPAIR_IN_PROGRESS, actor)
    else:
        items, stock = payload.parts or [], payload.stock_parts or []
        summary = "; ".join(items)  # what the central store is asked for
        facts = {**({"parts": items} if len(items) > 1 else {}), **({"from_site_store": stock} if stock else {})}
        move_ticket(db, ticket, S.PENDING_DISPATCH, actor, note=summary, payload=facts or None)
        ticket.parts_required = summary
        ticket.requisition_by = actor.user_id
        for name in stock:  # the mechanical team's word is enough: these count as already in
            ticket.parts.append(
                TicketPart(name=name, state=PART_RECEIVED, source="site", received_note="Taken from site store")
            )
        for name in items:
            ticket.parts.append(TicketPart(name=name, state=S.PENDING_DISPATCH.value))
    return finish(db, ticket)


# SOP 5: central store arranges and dispatches spares
@app.put("/api/tickets/{ticket_id}/dispatch", response_model=TicketResponse)
def dispatch_spares(
    ticket_id: str,
    payload: DispatchRequest,
    actor: User = Depends(require_roles(UserRole.CENTRAL_STORE)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    part = pick_part(ticket, payload.part_id, "pending_dispatch", "This ticket is not waiting on the central store.")
    dispatch_files = db.query(TicketFile).filter(TicketFile.ticket_id == ticket_id, TicketFile.kind == "dispatch")
    if REQUIRE_DISPATCH_DOCS and not dispatch_files.count():
        raise HTTPException(status_code=422, detail="Attach the dispatch documents (PDF) before confirming dispatch.")
    if part.issue_note and part.source == "central":
        since = part.issue_at or ticket.stage_entered_at
        if not dispatch_files.filter(TicketFile.uploaded_at >= since).count():
            raise HTTPException(
                status_code=422,
                detail="Attach a new replacement dispatch document before confirming this shipment.",
            )
    if not ticket.requisition_by:
        raiser = _requisition_raiser_from_events(db, ticket.ticket_id)
        if raiser:
            ticket.requisition_by = raiser
    details = payload.dispatch_details.strip()
    part.state, part.source, part.dispatch_details, part.eta_date = "in_transit", "central", details, payload.eta_date
    part_event(db, ticket, actor, part, _PART_KIND["dispatched"], note=details, payload={"eta_date": payload.eta_date.isoformat()})
    ticket.dispatch_details = details
    ticket.parts_source = "central"
    return finish(db, ticket)


# SOP 5b: central store cannot supply the parts and asks the mechanical team to purchase them at site
@app.put("/api/tickets/{ticket_id}/request-local-purchase", response_model=TicketResponse)
def request_local_purchase(
    ticket_id: str,
    payload: LocalPurchaseRequest,
    actor: User = Depends(require_roles(UserRole.CENTRAL_STORE)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    part = pick_part(ticket, payload.part_id, "pending_dispatch", "This ticket is not waiting on the central store.")
    note = payload.note.strip()
    part.state, part.source = "pending_local_purchase", "local"
    part.dispatch_details = f"Central store asks site to purchase locally: {note}"  # shown to the mechanical team
    part_event(db, ticket, actor, part, _PART_KIND["local_requested"], note=note)
    ticket.dispatch_details = part.dispatch_details
    ticket.parts_source = "local"
    return finish(db, ticket)


# Mechanical team orders the parts at site and tells the site store what to expect
@app.put("/api/tickets/{ticket_id}/local-purchase", response_model=TicketResponse)
def confirm_local_purchase(
    ticket_id: str,
    payload: LocalPurchaseOrdered,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    part = pick_part(
        ticket, payload.part_id, "pending_local_purchase",
        "The central store has not asked for a local purchase on this ticket.",
    )
    note = payload.note.strip()
    part.state, part.source, part.eta_date = "in_transit", "local", payload.eta_date
    part.dispatch_details = f"Ordered locally: {note}"
    part_event(db, ticket, actor, part, _PART_KIND["ordered_locally"], note=note, payload={"eta_date": payload.eta_date.isoformat()})
    ticket.dispatch_details = part.dispatch_details
    ticket.parts_source = "local"
    return finish(db, ticket)


# SOP 6: site store checks delivery at GRN — accept to workshop or send back / request exchange
@app.put("/api/tickets/{ticket_id}/receive", response_model=TicketResponse)
def receive_spares(
    ticket_id: str,
    payload: Optional[ReceiveRequest] = None,
    actor: User = Depends(require_roles(UserRole.SITE_STORE)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    body = payload or ReceiveRequest()
    part = pick_part(ticket, body.part_id, "in_transit", "This ticket is not awaiting spare receipt.")
    if not body.accepted:
        if part.source not in ("central", "local"):
            raise HTTPException(
                status_code=409,
                detail="This delivery did not come from a central or local requisition.",
            )
        note = body.note.strip()
        back_to_central = part.source == "central"
        part.state = "pending_dispatch" if back_to_central else "in_transit"
        part.issue_note, part.issue_at = note, _now()
        part.eta_date = None if back_to_central else body.eta_date
        part_event(
            db, ticket, actor, part,
            _PART_KIND["wrong_returned" if back_to_central else "wrong_exchange"],
            note=note,
            payload={"eta_date": body.eta_date.isoformat()} if body.eta_date and not back_to_central else None,
        )
        ticket.parts_received_note = None
        return finish(db, ticket)
    receipt = body.note or "Received at site"
    part.state, part.eta_date, part.issue_note, part.received_note = PART_RECEIVED, None, None, receipt
    part_event(db, ticket, actor, part, _PART_KIND["received"], note=receipt)
    ticket.parts_received_note = receipt
    return finish(db, ticket)


@app.put("/api/tickets/{ticket_id}/wrong-parts", response_model=TicketResponse)
def report_wrong_parts(
    ticket_id: str,
    payload: WrongPartsRequest,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    """ponytail: retired — site store reports wrong parts at GRN via PUT /receive."""
    raise HTTPException(
        status_code=409,
        detail="Wrong parts are reported by site store when logging GRN.",
    )


# SOP 7a: outside repair — optional notes while preparing the vendor quote (same stage as submission)
@app.put("/api/tickets/{ticket_id}/quotation-request/message", response_model=TicketResponse)
def send_quotation_request_message(
    ticket_id: str,
    payload: QuotationRequestMessage,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    if ticket.status != S.QUOTATION_REQUESTED:
        raise HTTPException(status_code=409, detail="This ticket is not awaiting the vendor quote.")
    note = payload.note.strip()
    attach = (payload.attachment_name or "").strip()
    if not note and not attach:
        raise HTTPException(status_code=422, detail="Enter a remark or attach a file.")
    line = f"{note} 📎 {attach}".strip() if attach and note else (note or f"📎 {attach}")
    ticket.quotation_request_note = (
        f"{ticket.quotation_request_note}\n{line}" if ticket.quotation_request_note else line
    )
    st = S.QUOTATION_REQUESTED.value
    db.add(
        log_event(
            ticket, actor, st, st,
            note=note, payload={"attachment": attach} if attach else None,
        )
    )
    return finish(db, ticket)


@app.put("/api/tickets/{ticket_id}/quotation-request/continue", response_model=TicketResponse)
def quotation_request_continue(
    ticket_id: str,
    payload: QuotationRequestContinue,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    """Mechanical team logs that vendors were asked; waiting for quotes before management submission."""
    ticket = get_ticket(db, ticket_id)
    if ticket.status != S.QUOTATION_REQUESTED:
        raise HTTPException(status_code=409, detail="This ticket is not at the vendor RFQ step.")
    note = payload.note.strip()
    move_ticket(db, ticket, S.PENDING_QUOTATION, actor, note=note)
    ticket.quotation_request_note = (
        f"{ticket.quotation_request_note}\n{note}" if ticket.quotation_request_note else note
    )
    return finish(db, ticket)


# SOP 7b: vendor quotation details submitted for management approval
@app.put("/api/tickets/{ticket_id}/quotation", response_model=TicketResponse)
def submit_quotation(
    ticket_id: str,
    payload: QuotationRequest,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    if ticket.status != S.PENDING_QUOTATION:
        raise HTTPException(status_code=409, detail="Log the vendor RFQ first, then submit the quote here.")
    has_file = (
        db.query(TicketFile).filter(TicketFile.ticket_id == ticket_id, TicketFile.kind == "quotation").count()
    )
    if not has_file:
        raise HTTPException(status_code=422, detail="Attach at least one vendor quotation file before submitting.")
    remarks = payload.quote_details.strip()
    move_ticket(db, ticket, S.PENDING_APPROVAL, actor, note=remarks)
    ticket.quote_details = remarks
    ticket.approval_note = None
    return finish(db, ticket)


# SOP 7: management approves (or sends back) the quotation before work starts
@app.put("/api/tickets/{ticket_id}/approval", response_model=TicketResponse)
def decide_quotation(
    ticket_id: str,
    payload: ApprovalRequest,
    actor: User = Depends(require_roles(UserRole.MANAGEMENT)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    note = (payload.note or "").strip() or None
    if payload.approved:
        move_ticket(db, ticket, S.PENDING_VENDOR_DISPATCH, actor, note=note)
    else:
        # Back to RFQ remarks, or straight to quote submit if a quotation file is already on the ticket.
        has_quote = (
            db.query(TicketFile).filter(TicketFile.ticket_id == ticket_id, TicketFile.kind == "quotation").count()
        )
        back = S.PENDING_QUOTATION if has_quote else S.QUOTATION_REQUESTED
        move_ticket(db, ticket, back, actor, note=note)
    ticket.approval_note = note
    return finish(db, ticket)


# Outside repair: mech / PM logs whether the machine was sent to the vendor workshop
@app.put("/api/tickets/{ticket_id}/vendor-dispatch", response_model=TicketResponse)
def log_vendor_dispatch(
    ticket_id: str,
    payload: VendorDispatchRequest,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    if ticket.repair_venue != RepairVenue.OUTSIDE:
        raise HTTPException(status_code=409, detail="Vendor dispatch applies to outside repairs only.")
    if ticket.status != S.PENDING_VENDOR_DISPATCH:
        raise HTTPException(status_code=409, detail="This ticket is not awaiting vendor dispatch.")
    note = payload.note.strip()
    ticket.vendor_dispatch_note = note
    if payload.sent_to_vendor:
        move_ticket(db, ticket, S.VENDOR_REPAIR_IN_PROGRESS, actor, note=note)
    else:
        db.add(log_event(ticket, actor, S.PENDING_VENDOR_DISPATCH.value, S.PENDING_VENDOR_DISPATCH.value, note=note))
    return finish(db, ticket)


# Outside repair: vehicle returned to site — breakdown cleared, machine active again
@app.put("/api/tickets/{ticket_id}/vehicle-receive", response_model=TicketResponse)
def receive_vehicle_from_vendor(
    ticket_id: str,
    payload: VehicleReceiveRequest,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    if ticket.status != S.VENDOR_REPAIR_IN_PROGRESS:
        raise HTTPException(status_code=409, detail="Confirm receipt only after the machine is at the vendor for repair.")
    note = payload.note.strip()
    move_ticket(db, ticket, S.CLEARED, actor, note=note)
    ticket.vehicle_received_note = note
    close_cleared(db, ticket, actor)
    machine = db.get(Machine, ticket.machine_id)
    if machine:
        machine.status = MachineStatus.ACTIVE
    return finish(db, ticket)


# In-house repair: mechanical department confirms the breakdown is cleared; machine is active again
@app.put("/api/tickets/{ticket_id}/clear", response_model=TicketResponse)
def clear_breakdown(
    ticket_id: str,
    actor: User = Depends(require_roles(*MECH)),
    db: Session = Depends(get_db),
) -> TicketResponse:
    ticket = get_ticket(db, ticket_id)
    if ticket.status != S.REPAIR_IN_PROGRESS:
        raise HTTPException(
            status_code=409,
            detail="In-house repairs use Mark breakdown cleared; outside repairs use vehicle receipt at site.",
        )
    move_ticket(db, ticket, S.CLEARED, actor)
    close_cleared(db, ticket, actor)
    machine = db.get(Machine, ticket.machine_id)
    if machine:
        machine.status = MachineStatus.ACTIVE
    return finish(db, ticket)


# ---- Attachments: vendor quotation (before submitting it) and vendor bill (before closing) -------------

MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(5 * 1024 * 1024)))
MAX_FILES_PER_KIND = 5
REQUIRE_DISPATCH_DOCS = os.getenv("REQUIRE_DISPATCH_DOCS", "1") != "0"
# Type is decided from the file's own first bytes, never from the client's claim.
FILE_SIGNATURES = (
    (b"%PDF", "application/pdf"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
)


class FileKind(str, Enum):
    QUOTATION = "quotation"
    QUOTATION_REQUEST = "quotation_request"  # optional proof when the vendor was asked (not the quote itself)
    PARTS_REQUEST = "parts_request"  # optional photo/PDF when raising central store requisition
    DISPATCH = "dispatch"
    BILL = "bill"


def safe_filename(name: str) -> str:
    base = (name or "file").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in base).strip() or "file"
    return cleaned[:150]


def assert_may_manage_file_kind(user: User, ticket: Ticket, kind: FileKind) -> None:
    """Same stage/role rules for upload and delete."""
    if kind == FileKind.QUOTATION:
        if effective_role(user.role) not in MECH:
            raise HTTPException(status_code=403, detail="Your role cannot do this action.")
        if ticket.status != S.PENDING_QUOTATION:
            raise HTTPException(
                status_code=409,
                detail="Quotation files can only be changed while submitting the quote to management.",
            )
    elif kind == FileKind.QUOTATION_REQUEST:
        if effective_role(user.role) not in MECH:
            raise HTTPException(status_code=403, detail="Your role cannot do this action.")
        if ticket.status != S.QUOTATION_REQUESTED:
            raise HTTPException(
                status_code=409,
                detail="Support files can only be added while the vendor quote is being prepared.",
            )
    elif kind == FileKind.PARTS_REQUEST:
        if effective_role(user.role) not in MECH:
            raise HTTPException(status_code=403, detail="Your role cannot do this action.")
        if ticket.status != S.PENDING_PARTS_CHECK:
            raise HTTPException(
                status_code=409,
                detail="Parts request photos can only be attached while submitting the stock check.",
            )
    elif kind == FileKind.DISPATCH:
        if effective_role(user.role) != UserRole.CENTRAL_STORE:
            raise HTTPException(status_code=403, detail="Your role cannot do this action.")
        if ticket.status != S.PENDING_DISPATCH:
            raise HTTPException(status_code=409, detail="Dispatch documents can only be changed before dispatch is confirmed.")
    elif kind == FileKind.BILL:
        if effective_role(user.role) != UserRole.PM_INCHARGE:
            raise HTTPException(status_code=403, detail="Your role cannot do this action.")
        if ticket.status != S.CLEARED or ticket.repair_venue != RepairVenue.OUTSIDE:
            raise HTTPException(status_code=409, detail="Vendor bills can only be changed before the report is closed.")
    else:
        raise HTTPException(status_code=422, detail="Unknown attachment type.")


@app.post("/api/tickets/{ticket_id}/files", status_code=status.HTTP_201_CREATED)
async def upload_file(
    ticket_id: str,
    request: Request,
    kind: FileKind,
    filename: str = "file",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Raw-body upload (no multipart dependency): POST the file bytes with ?kind=...&filename=..."""
    ticket = get_ticket(db, ticket_id)
    assert_may_manage_file_kind(user, ticket, kind)

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"File is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    data = await request.body()
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"File is larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB.")
    if not data:
        raise HTTPException(status_code=422, detail="The file is empty.")
    content_type = next((ct for sig, ct in FILE_SIGNATURES if data.startswith(sig)), None)
    if not content_type:
        raise HTTPException(status_code=415, detail="Only PDF, JPG or PNG files are accepted.")
    existing = db.query(TicketFile).filter(TicketFile.ticket_id == ticket_id, TicketFile.kind == kind.value).count()
    if existing >= MAX_FILES_PER_KIND:
        raise HTTPException(status_code=409, detail=f"At most {MAX_FILES_PER_KIND} files per {kind.value}.")

    record = TicketFile(
        ticket_id=ticket_id,
        kind=kind.value,
        filename=safe_filename(filename),
        content_type=content_type,
        size=len(data),
        data=data,
        uploaded_by=user.user_id,
    )
    db.add(record)
    db.commit()
    return {"file_id": record.file_id}


@app.get("/api/files/{file_id}")
def download_file(file_id: str, _: User = Depends(get_current_user), db: Session = Depends(get_db)) -> Response:
    record = db.get(TicketFile, file_id)
    if not record:
        raise HTTPException(status_code=404, detail="File not found.")
    get_ticket(db, record.ticket_id)  # 404s when the file belongs to a site this user cannot see
    return Response(
        content=record.data,
        media_type=record.content_type,
        headers={
            "Content-Disposition": f'inline; filename="{record.filename}"',
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@app.delete("/api/files/{file_id}")
def delete_file(file_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    record = db.get(TicketFile, file_id)
    if not record:
        raise HTTPException(status_code=404, detail="File not found.")
    ticket = get_ticket(db, record.ticket_id)
    try:
        kind = FileKind(record.kind)
    except ValueError:
        raise HTTPException(status_code=409, detail="Unknown attachment type.")
    assert_may_manage_file_kind(user, ticket, kind)
    db.delete(record)
    db.commit()
    return {"ok": True}


def _csv_response(filename: str, header: list[str], rows: list[list]) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(header)
    for row in rows:
        w.writerow(row)
    # UTF-8 BOM helps Excel on Windows recognise encoding.
    body = "\ufeff" + buf.getvalue()
    return Response(
        content=body,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


def _iso_dt(v: Optional[datetime]) -> str:
    """Exports show site-local time (IST by default) as 'YYYY-MM-DD HH:MM', which Excel reads as a date."""
    return as_utc(v).astimezone(SITE_TZ).strftime("%Y-%m-%d %H:%M") if v else ""


def _num(v: Optional[float]):
    """Amounts without a trailing '.0' (62000 not 62000.0)."""
    if v is None:
        return ""
    return int(v) if float(v).is_integer() else round(float(v), 2)


# Readable names for the history export (the screen builds its own wording from the same codes).
_EVENT_TITLES = {
    "breakdown.reported": "Breakdown reported",
    "inspection.completed_in_house": "Inspection done - repair on site",
    "inspection.completed_outside": "Inspection done - repair at vendor",
    "quotation.remark_added": "Remark added to quote request",
    "quotation.requested": "Quote requested from vendor",
    "quotation.submitted": "Quote submitted for approval",
    "quotation.approved": "Quote approved",
    "quotation.rejected": "Quote rejected - revision needed",
    "vendor.not_sent": "Machine not yet sent to vendor",
    "vendor.machine_sent": "Machine sent to vendor",
    "vendor.machine_received": "Machine received from vendor",
    "parts.available": "Spares in site store - repair started",
    "parts.requested": "Parts requested",
    "parts.dispatched": "Parts dispatched by central store",
    "parts.local_purchase_requested": "Central store asked for local purchase",
    "parts.ordered_locally": "Parts ordered locally",
    "parts.received": "Parts received at site store",
    "parts.wrong_returned": "Wrong parts - sent back to central store",
    "parts.wrong_exchange": "Wrong parts - exchange requested",
    "repair.cleared": "Repair done - machine ready",
    "record.closed": "Breakdown closed",
}
_PART_STATE_TEXT = {
    "pending_dispatch": "waiting for central store",
    "pending_local_purchase": "to be bought locally",
    "in_transit": "on the way",
}


def _event_csv_rows(
    db: Session, ticket_id: Optional[str] = None, user: Optional[User] = None
) -> tuple[list[str], list[list]]:
    """History export: who did what and when, in words. Internal codes and raw JSON are left out."""
    q = (
        db.query(TicketEvent, Machine, User)
        .join(Ticket, Ticket.ticket_id == TicketEvent.ticket_id)
        .join(Machine, Machine.machine_id == Ticket.machine_id)
        .join(User, User.user_id == TicketEvent.actor_id)
        .order_by(TicketEvent.created_at.asc(), TicketEvent.event_id.asc())
    )
    if ticket_id is not None:
        q = q.filter(TicketEvent.ticket_id == ticket_id)
    header = ["ticket_id", "machine_name", "time", "event", "part", "stage_after", "done_by", "note", "expected_by"]
    rows: list[list] = []
    for ev, machine, actor in q.all():
        if user is not None and not machine_visible(user, machine):
            continue
        facts = json.loads(ev.payload) if ev.payload else {}
        kind = ev.event_type or classify_event(ev.from_status, ev.to_status)[0]
        rows.append(
            [
                ev.ticket_id,
                machine.name,
                _iso_dt(ev.created_at),
                _EVENT_TITLES.get(kind, kind),
                facts.get("part", ""),
                STAGE_LABELS.get(ev.to_status, ev.to_status),
                actor.name,
                ev.note or "",
                facts.get("eta_date", ""),
            ]
        )
    return header, rows


def _parts_summary(t: Ticket) -> tuple[str, str]:
    """(parts text, 'x of y received'). Parts already in are listed by name; the rest with where they are."""
    if not t.parts:
        return t.parts_required or "", ""
    def label(p: TicketPart) -> str:
        if p.state == PART_RECEIVED:
            return f"{p.name} (from site store)" if p.source == "site" else p.name
        return f"{p.name} ({_PART_STATE_TEXT.get(p.state, p.state)})"

    items = [label(p) for p in t.parts]
    got = sum(1 for p in t.parts if p.state == PART_RECEIVED)
    return "; ".join(items), f"{got} of {len(t.parts)}"


@app.get("/api/export/tickets.csv")
def export_tickets_csv(
    include_closed: bool = True,
    me: User = Depends(require_roles(*BOARD_ROLES)),
    db: Session = Depends(get_db),
) -> Response:
    """Breakdown register — one row per ticket (management / P&M In-charge)."""
    q = db.query(Ticket).options(
        selectinload(Ticket.machine), selectinload(Ticket.reporter), selectinload(Ticket.parts)
    ).order_by(Ticket.created_at.desc())
    if not include_closed:
        q = q.filter(Ticket.status != S.CLOSED)
    tickets = [t for t in q.all() if ticket_visible(me, t)]
    # One row per breakdown. Only what the workflow actually records: no cost/invoice fields (nothing
    # collects them), no copy of the problem as "root cause", no ticket-level supply details (see parts).
    header = [
        "ticket_id",
        "machine_name",
        "machine_location",
        "status",
        "created_at",
        "reported_by",
        "repair_venue",
        "issue_description",
        "parts",
        "parts_received",
        "vendor_name",
        "quote_amount",
        "quote_details",
        "approval_note",
        "eta_date",
        "inspected_at",
        "closed_at",
        "downtime_hours",
        "sla_due_at",
        "is_overdue",
    ]
    rows: list[list] = []
    for raw in tickets:
        t = TicketResponse.model_validate(raw)
        machine = raw.machine
        reporter = raw.reporter
        parts_text, parts_received = _parts_summary(raw)
        rows.append(
            [
                t.ticket_id,
                machine.name if machine else "",
                machine_where(machine),
                STAGE_LABELS.get(t.status.value, t.status.value),
                _iso_dt(t.created_at),
                reporter.name if reporter else t.reported_by,
                {"in_house": "On site", "outside": "Vendor"}.get(t.repair_venue.value, "") if t.repair_venue else "",
                t.issue_description or "",
                parts_text,
                parts_received,
                t.vendor_name or "",
                _num(t.quote_amount),
                t.quote_details or "",
                t.approval_note or "",
                t.eta_date.isoformat() if t.eta_date else "",
                _iso_dt(t.inspected_at),
                _iso_dt(t.closed_at),
                t.downtime_hours,
                _iso_dt(t.sla_due_at),
                "yes" if t.is_overdue else "no",
            ]
        )
    return _csv_response("siteguard-breakdowns.csv", header, rows)


@app.get("/api/export/events.csv")
def export_events_csv(me: User = Depends(require_roles(*BOARD_ROLES)), db: Session = Depends(get_db)) -> Response:
    """Full activity log — every ticket_events row."""
    header, rows = _event_csv_rows(db, user=me)
    return _csv_response("siteguard-activity-log.csv", header, rows)


@app.get("/api/tickets/{ticket_id}/events.csv")
def export_ticket_events_csv(
    ticket_id: str, _: User = Depends(require_roles(*BOARD_ROLES)), db: Session = Depends(get_db)
) -> Response:
    get_ticket(db, ticket_id)
    header, rows = _event_csv_rows(db, ticket_id=ticket_id)  # site rule already enforced by get_ticket
    return _csv_response(f"siteguard-history-{ticket_id[:8]}.csv", header, rows)


@app.get("/api/export/machines.csv")
def export_machines_csv(
    months: int = 12,
    me: User = Depends(require_roles(*BOARD_ROLES)),
    db: Session = Depends(get_db),
) -> Response:
    """Per-machine breakdown summary for the last N months (default 12)."""
    months = max(1, min(months, 60))
    since = _now() - timedelta(days=months * 30)
    machines = [m for m in db.query(Machine).order_by(Machine.name).all() if machine_visible(me, m)]
    tickets = [
        TicketResponse.model_validate(t)
        for t in db.query(Ticket).filter(Ticket.created_at >= since).all()
        if ticket_visible(me, t)
    ]
    by_machine: dict[str, list[TicketResponse]] = {}
    for t in tickets:
        by_machine.setdefault(t.machine_id, []).append(t)
    # The period is in the column name; no cost column (repair cost is not recorded by the workflow).
    header = [
        "machine_name",
        "location",
        "machine_status",
        f"breakdowns_last_{months}_months",
        "still_open",
        "closed",
        "total_downtime_hours",
    ]
    rows: list[list] = []
    for m in machines:
        list_t = by_machine.get(m.machine_id, [])
        downtime = round(sum(t.downtime_hours for t in list_t), 2)
        open_n = sum(1 for t in list_t if t.status not in (S.CLOSED, S.CLEARED))
        closed_n = sum(1 for t in list_t if t.status == S.CLOSED)
        rows.append(
            [
                m.name,
                machine_where(m),
                "Broken down" if m.status == MachineStatus.BROKEN_DOWN else "Running",
                len(list_t),
                open_n,
                closed_n,
                downtime,
            ]
        )
    return _csv_response("siteguard-machine-summary.csv", header, rows)


@app.get("/api/export/stage-metrics.csv")
def export_stage_metrics_csv(
    me: User = Depends(require_roles(*BOARD_ROLES)), db: Session = Depends(get_db)
) -> Response:
    """Open counts, SLA breaches and average time per workflow stage."""
    tickets = [TicketResponse.model_validate(t) for t in db.query(Ticket).options(selectinload(Ticket.files), selectinload(Ticket.parts)).all() if ticket_visible(me, t)]
    in_stage: dict[str, int] = {s.value: 0 for s in TicketStatus if s != S.CLOSED}
    overdue: dict[str, int] = {}
    for t in tickets:
        if t.status == S.CLOSED:
            continue
        in_stage[t.status.value] += 1
        if t.is_overdue:
            overdue[t.status.value] = overdue.get(t.status.value, 0) + 1
    stage_avg = stage_average_hours(db, None if visible_site_ids(me) is None else {t.ticket_id for t in tickets})
    header = ["stage", "open_count", "overdue_count", "avg_hours_in_stage"]
    rows: list[list] = []
    for stage in in_stage:
        rows.append(
            [
                STAGE_LABELS.get(stage, stage),
                in_stage.get(stage, 0),
                overdue.get(stage, 0),
                stage_avg.get(stage, ""),
            ]
        )
    return _csv_response("siteguard-stage-metrics.csv", header, rows)


@app.get("/api/tickets/{ticket_id}/events")
def get_ticket_events(
    ticket_id: str, _: User = Depends(require_roles(*BOARD_ROLES)), db: Session = Depends(get_db)
) -> list:
    get_ticket(db, ticket_id)  # same site rule as everywhere else
    rows = (
        db.query(TicketEvent, User.name, User.role)
        .join(User, User.user_id == TicketEvent.actor_id)
        .filter(TicketEvent.ticket_id == ticket_id)
        .order_by(TicketEvent.created_at.asc(), TicketEvent.event_id.asc())
        .all()
    )
    return [
        {
            "event_id": e.event_id,
            "type": e.event_type,
            "phase": e.phase,
            "tone": e.tone,
            "payload": json.loads(e.payload) if e.payload else {},
            "from_status": e.from_status,
            "to_status": e.to_status,
            "actor": name,
            "actor_role": role.value if hasattr(role, "value") else str(role),
            "note": e.note,
            "created_at": as_utc(e.created_at).isoformat(),
        }
        for e, name, role in rows
    ]


@app.post("/api/reset-demo")
def reset_demo(_: User = Depends(require_roles(UserRole.MANAGEMENT)), db: Session = Depends(get_db)) -> dict:
    """Wipes all data and re-seeds the demo set. Disable with DEMO_RESET=0; always off in production."""
    if PRODUCTION or os.getenv("DEMO_RESET", "1") == "0":
        raise HTTPException(status_code=403, detail="Demo reset is disabled.")
    db.query(TicketFile).delete()
    db.query(TicketEvent).delete()
    db.query(TicketPart).delete()
    db.query(Ticket).delete()
    db.query(Machine).delete()
    db.execute(user_sites.delete())
    db.query(User).delete()
    db.query(Site).delete()
    db.query(AdminAudit).delete()
    db.commit()
    seed_initial_data(db)
    backfill_parts()
    return {"ok": True}


def stage_average_hours(db: Session, ticket_ids: Optional[set] = None) -> dict:
    """Average hours tickets spent in each stage, from completed stays in the event log."""
    events = db.query(TicketEvent).order_by(TicketEvent.ticket_id, TicketEvent.created_at, TicketEvent.event_id).all()
    if ticket_ids is not None:
        events = [e for e in events if e.ticket_id in ticket_ids]
    totals: dict = {}
    for prev, nxt in zip(events, events[1:]):
        if prev.ticket_id != nxt.ticket_id:
            continue
        hours = (as_utc(nxt.created_at) - as_utc(prev.created_at)).total_seconds() / 3600.0
        bucket = totals.setdefault(prev.to_status, [0.0, 0])
        bucket[0] += hours
        bucket[1] += 1
    return {stage: round(total / n, 2) for stage, (total, n) in totals.items()}


@app.get("/api/dashboard/metrics")
def get_dashboard_metrics(me: User = Depends(get_current_user), db: Session = Depends(get_db)) -> dict:
    visible = [t for t in db.query(Ticket).options(selectinload(Ticket.files), selectinload(Ticket.parts)).all() if ticket_visible(me, t)]
    tickets = [TicketResponse.model_validate(t) for t in visible]
    broken_machines = sum(1 for m in db.query(Machine).filter(Machine.status == MachineStatus.BROKEN_DOWN).all() if machine_visible(me, m))
    open_stages = [s.value for s in TicketStatus if s != S.CLOSED]
    in_stage = {s: 0 for s in open_stages}
    overdue: dict = {}
    for t in tickets:
        if t.status == S.CLOSED:
            continue
        in_stage[t.status.value] += 1
        if t.is_overdue:
            overdue[t.status.value] = overdue.get(t.status.value, 0) + 1

    cleared = [t for t in tickets if t.cleared_at]
    closed = [t for t in tickets if t.status == S.CLOSED]
    return {
        "total_machines_broken": broken_machines,
        "tickets_by_stage": in_stage,
        "overdue_by_stage": overdue,
        "average_downtime_hours": round(sum(t.downtime_hours for t in cleared) / len(cleared), 2) if cleared else None,
        "cleared_tickets": len(cleared),
        "closed_tickets": len(closed),
        "total_repair_cost": round(sum(t.repair_cost or 0 for t in closed), 2),
        "stage_average_hours": stage_average_hours(db, None if visible_site_ids(me) is None else {t.ticket_id for t in visible}),
    }


# ============================================================================
# Administration: users, sites, machines (admin role only)
# ============================================================================

ADMIN_ONLY = Depends(require_roles(UserRole.ADMIN))
_USERNAME_RE = r"^[a-z0-9][a-z0-9._-]{2,49}$"


def audit(db: Session, actor: User, action: str, detail: str) -> None:
    db.add(AdminAudit(actor_id=actor.user_id, actor_name=actor.name, action=action, detail=detail))


def _sites_by_ids(db: Session, ids: list[str]) -> list[Site]:
    found = db.query(Site).filter(Site.site_id.in_(ids)).all() if ids else []
    if len(found) != len(set(ids)):
        raise HTTPException(status_code=422, detail="One of the selected sites does not exist.")
    return found


def _check_role_sites(role: UserRole, sites: list) -> None:
    if role not in ALL_SITE_ROLES and not sites:
        raise HTTPException(status_code=422, detail="Pick at least one site for this role. They only see the sites they are given.")


def machine_where(m: Optional[Machine]) -> str:
    """'Site - area', unless the area already starts with the site name."""
    if m is None:
        return ""
    if m.site and not m.location.lower().startswith(m.site.name.lower()):
        return f"{m.site.name} - {m.location}"
    return m.location


def _admin_user_row(u: User) -> dict:
    return {
        "user_id": u.user_id,
        "name": u.name,
        "username": u.username,
        "role": u.role.value,
        "is_active": bool(u.is_active),
        "must_change_password": bool(u.must_change_password),
        "all_sites": effective_role(u.role) in ALL_SITE_ROLES,
        "site_ids": [s.site_id for s in u.sites],
    }


def _admin_machine_row(m: Machine) -> dict:
    return {
        "machine_id": m.machine_id,
        "name": m.name,
        "location": m.location,
        "site_id": m.site_id,
        "site": m.site.name if m.site else None,
        "asset_code": m.asset_code or "",
        "make_model": m.make_model or "",
        "status": m.status.value,
        "retired": bool(m.retired),
    }


def _active_admin_count(db: Session, excluding: Optional[str] = None) -> int:
    q = db.query(User).filter(User.role == UserRole.ADMIN, User.is_active.is_(True))
    if excluding:
        q = q.filter(User.user_id != excluding)
    return q.count()


class AdminUserCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    username: str = Field(..., pattern=_USERNAME_RE)
    role: UserRole
    site_ids: List[str] = []
    password: Optional[str] = Field(default=None, max_length=200)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Enter the person's name.")
        return v


class AdminUserUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    role: Optional[UserRole] = None
    site_ids: Optional[List[str]] = None
    is_active: Optional[bool] = None


class AdminSiteCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)


class AdminSiteUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    active: Optional[bool] = None


class AdminMachineCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    location: str = Field(..., min_length=1, max_length=255)
    site_id: str
    asset_code: Optional[str] = Field(default=None, max_length=50)
    make_model: Optional[str] = Field(default=None, max_length=120)


class AdminMachineUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=255)
    location: Optional[str] = Field(default=None, min_length=1, max_length=255)
    site_id: Optional[str] = None
    asset_code: Optional[str] = Field(default=None, max_length=50)
    make_model: Optional[str] = Field(default=None, max_length=120)
    retired: Optional[bool] = None


class AdminMachineImport(BaseModel):
    csv: str = Field(..., max_length=2_000_000)


@app.get("/api/admin/overview")
def admin_overview(_: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    users = db.query(User).order_by(User.name).all()
    sites = db.query(Site).order_by(Site.name).all()
    machines = db.query(Machine).order_by(Machine.name).all()
    log = db.query(AdminAudit).order_by(AdminAudit.audit_id.desc()).limit(50).all()
    return {
        "users": [_admin_user_row(u) for u in users],
        "sites": [
            {
                "site_id": s.site_id,
                "name": s.name,
                "active": bool(s.active),
                "machines": sum(1 for m in machines if m.site_id == s.site_id and not m.retired),
                "users": sum(1 for u in users if any(x.site_id == s.site_id for x in u.sites)),
            }
            for s in sites
        ],
        "machines": [_admin_machine_row(m) for m in machines],
        "roles": [r.value for r in UserRole],
        "all_site_roles": [r.value for r in ALL_SITE_ROLES],
        "min_password_length": MIN_PASSWORD_LENGTH,
        "audit": [{"at": as_utc(a.at).isoformat(), "by": a.actor_name, "action": a.action, "detail": a.detail} for a in log],
    }


@app.post("/api/admin/users", status_code=status.HTTP_201_CREATED)
def admin_create_user(payload: AdminUserCreate, me: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    username = payload.username.strip().lower()
    if db.query(User).filter(User.username == username).first():
        raise HTTPException(status_code=409, detail=f"The username '{username}' is already taken.")
    sites = _sites_by_ids(db, payload.site_ids)
    _check_role_sites(payload.role, sites)
    if payload.password is not None and len(payload.password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(status_code=422, detail=f"Use at least {MIN_PASSWORD_LENGTH} characters, or leave the password blank to generate one.")
    password = payload.password or secrets.token_urlsafe(9)
    user = User(
        name=payload.name,
        username=username,
        password_hash=hash_password(password),
        role=payload.role,
        must_change_password=True,
        sites=sites,
    )
    db.add(user)
    audit(db, me, "user.create", f"{username} as {payload.role.value}")
    db.commit()
    return {"user": _admin_user_row(user), "temporary_password": password}


@app.put("/api/admin/users/{user_id}")
def admin_update_user(user_id: str, payload: AdminUserUpdate, me: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    changes: list[str] = []
    new_role = payload.role if payload.role is not None else user.role
    if user.user_id == me.user_id and (new_role != UserRole.ADMIN or payload.is_active is False):
        raise HTTPException(status_code=409, detail="You cannot switch off or demote your own admin account.")
    leaving_admin = user.role == UserRole.ADMIN and (new_role != UserRole.ADMIN or payload.is_active is False)
    if leaving_admin and _active_admin_count(db, excluding=user.user_id) == 0:
        raise HTTPException(status_code=409, detail="There must be at least one active administrator.")
    if payload.site_ids is not None:
        sites = _sites_by_ids(db, payload.site_ids)
    else:
        sites = list(user.sites)
    _check_role_sites(new_role, sites)
    if payload.name is not None and payload.name.strip() and payload.name.strip() != user.name:
        user.name = payload.name.strip()
        changes.append("name")
    if new_role != user.role:
        changes.append(f"role {user.role.value} -> {new_role.value}")
        user.role = new_role
    if payload.site_ids is not None:
        user.sites = sites
        changes.append("sites: " + (", ".join(sorted(s.name for s in sites)) or "none"))
    if payload.is_active is not None and payload.is_active != user.is_active:
        user.is_active = payload.is_active
        changes.append("switched on" if payload.is_active else "switched off")
    if changes:
        audit(db, me, "user.update", f"{user.username}: " + "; ".join(changes))
    db.commit()
    return {"user": _admin_user_row(user)}


@app.post("/api/admin/users/{user_id}/reset-password")
def admin_reset_password(user_id: str, me: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found.")
    password = secrets.token_urlsafe(9)
    user.password_hash = hash_password(password)
    user.must_change_password = True
    audit(db, me, "user.reset_password", user.username)
    db.commit()
    return {"user": _admin_user_row(user), "temporary_password": password}


@app.post("/api/admin/sites", status_code=status.HTTP_201_CREATED)
def admin_create_site(payload: AdminSiteCreate, me: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Enter the site name.")
    if db.query(Site).filter(func.lower(Site.name) == name.lower()).first():
        raise HTTPException(status_code=409, detail=f"A site called '{name}' already exists.")
    site = Site(name=name)
    db.add(site)
    audit(db, me, "site.create", name)
    db.commit()
    return {"site_id": site.site_id, "name": site.name}


@app.put("/api/admin/sites/{site_id}")
def admin_update_site(site_id: str, payload: AdminSiteUpdate, me: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    site = db.get(Site, site_id)
    if not site:
        raise HTTPException(status_code=404, detail="Site not found.")
    changes = []
    if payload.name is not None and payload.name.strip() and payload.name.strip() != site.name:
        new = payload.name.strip()
        if db.query(Site).filter(func.lower(Site.name) == new.lower(), Site.site_id != site.site_id).first():
            raise HTTPException(status_code=409, detail=f"A site called '{new}' already exists.")
        changes.append(f"renamed {site.name} -> {new}")
        site.name = new
    if payload.active is not None and payload.active != site.active:
        site.active = payload.active
        changes.append("switched on" if payload.active else "switched off")
    if changes:
        audit(db, me, "site.update", f"{site.name}: " + "; ".join(changes))
    db.commit()
    return {"site_id": site.site_id, "name": site.name, "active": bool(site.active)}


def _validated_site(db: Session, site_id: str) -> Site:
    site = db.get(Site, site_id)
    if not site:
        raise HTTPException(status_code=422, detail="Pick a site for this machine.")
    return site


@app.post("/api/admin/machines", status_code=status.HTTP_201_CREATED)
def admin_create_machine(payload: AdminMachineCreate, me: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    site = _validated_site(db, payload.site_id)
    code = (payload.asset_code or "").strip() or None
    if code and db.query(Machine).filter(func.lower(Machine.asset_code) == code.lower()).first():
        raise HTTPException(status_code=409, detail=f"Asset code '{code}' is already used by another machine.")
    machine = Machine(
        name=payload.name.strip(),
        location=payload.location.strip(),
        site_id=site.site_id,
        asset_code=code,
        make_model=(payload.make_model or "").strip() or None,
        status=MachineStatus.ACTIVE,
    )
    db.add(machine)
    audit(db, me, "machine.create", f"{machine.name} ({site.name})")
    db.commit()
    return _admin_machine_row(machine)


@app.put("/api/admin/machines/{machine_id}")
def admin_update_machine(machine_id: str, payload: AdminMachineUpdate, me: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    machine = db.get(Machine, machine_id)
    if not machine:
        raise HTTPException(status_code=404, detail="Machine not found.")
    changes = []
    if payload.name is not None and payload.name.strip():
        machine.name = payload.name.strip()
        changes.append("name")
    if payload.location is not None and payload.location.strip():
        machine.location = payload.location.strip()
        changes.append("location")
    if payload.site_id is not None and payload.site_id != machine.site_id:
        machine.site_id = _validated_site(db, payload.site_id).site_id
        changes.append("site")
    if payload.asset_code is not None:
        code = payload.asset_code.strip() or None
        if code and db.query(Machine).filter(func.lower(Machine.asset_code) == code.lower(), Machine.machine_id != machine.machine_id).first():
            raise HTTPException(status_code=409, detail=f"Asset code '{code}' is already used by another machine.")
        machine.asset_code = code
        changes.append("asset code")
    if payload.make_model is not None:
        machine.make_model = payload.make_model.strip() or None
        changes.append("make / model")
    if payload.retired is not None and payload.retired != machine.retired:
        if payload.retired and machine.status == MachineStatus.BROKEN_DOWN:
            raise HTTPException(status_code=409, detail=f"{machine.name} has an open breakdown. Finish it before retiring the machine.")
        machine.retired = payload.retired
        changes.append("retired" if payload.retired else "back in service")
    if changes:
        audit(db, me, "machine.update", f"{machine.name}: " + ", ".join(changes))
    db.commit()
    db.refresh(machine)
    return _admin_machine_row(machine)


@app.post("/api/admin/machines/import")
def admin_import_machines(payload: AdminMachineImport, me: User = ADMIN_ONLY, db: Session = Depends(get_db)) -> dict:
    """CSV columns: name, location, site (required); asset_code, make_model (optional). All rows or none."""
    reader = csv.DictReader(io.StringIO(payload.csv.lstrip("\ufeff")))
    headers = {(h or "").strip().lower() for h in (reader.fieldnames or [])}
    missing = {"name", "location", "site"} - headers
    if missing:
        raise HTTPException(status_code=422, detail="The file needs these columns: name, location, site. Missing: " + ", ".join(sorted(missing)) + ".")
    rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()} for r in reader]
    if not rows:
        raise HTTPException(status_code=422, detail="The file has no machines in it.")
    if len(rows) > 500:
        raise HTTPException(status_code=422, detail="Import up to 500 machines at a time.")
    sites = {s.name.lower(): s for s in db.query(Site).all()}
    seen_codes = {m.asset_code.lower() for m in db.query(Machine).all() if m.asset_code}
    seen_names = {(m.name.lower(), m.site_id) for m in db.query(Machine).all()}
    errors: list[str] = []
    new_sites: dict[str, Site] = {}
    plan: list[tuple[dict, str]] = []
    for i, r in enumerate(rows, start=2):  # row 1 is the header
        if not (r.get("name") and r.get("location") and r.get("site")):
            errors.append(f"Row {i}: name, location and site are all required.")
            continue
        key = r["site"].lower()
        site = sites.get(key) or new_sites.get(key)
        if site is None:
            site = Site(name=r["site"])
            new_sites[key] = site
        code = (r.get("asset_code") or "").lower()
        if code and code in seen_codes:
            errors.append(f"Row {i}: asset code '{r['asset_code']}' is already used.")
            continue
        sid = site.site_id  # None for a new site until it is saved
        ident = (r["name"].lower(), sid or key)
        if ident in seen_names:
            errors.append(f"Row {i}: '{r['name']}' already exists at {site.name}.")
            continue
        if code:
            seen_codes.add(code)
        seen_names.add(ident)
        plan.append((r, key))
    if errors:
        return {"created": 0, "sites_created": 0, "errors": errors[:50]}
    for s in new_sites.values():
        db.add(s)
    db.flush()
    sites.update(new_sites)
    for r, key in plan:
        db.add(
            Machine(
                name=r["name"],
                location=r["location"],
                site_id=sites[key].site_id,
                asset_code=r.get("asset_code") or None,
                make_model=r.get("make_model") or None,
                status=MachineStatus.ACTIVE,
            )
        )
    audit(db, me, "machine.import", f"{len(plan)} machines, {len(new_sites)} new sites")
    db.commit()
    return {"created": len(plan), "sites_created": len(new_sites), "errors": []}


# Serve static files & root UI
STATIC_DIR = FilePath(__file__).parent / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", response_class=HTMLResponse)
def serve_app():
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        html = index_file.read_text(encoding="utf-8").replace("{{SITEGUARD_BUILD}}", APP_UI_VERSION)
        return HTMLResponse(
            html,
            headers={
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "X-SiteGuard-Build": APP_UI_VERSION,
            },
        )
    return HTMLResponse("<h1>SiteGuard API Running — Visit /docs</h1>")
