"""Database models. SQLite by default, PostgreSQL via DATABASE_URL."""
import os
from datetime import date, datetime, timezone

from sqlalchemy import (JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer,
                        String, Text, create_engine)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///supplychain.db")
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)
Session = sessionmaker(engine, expire_on_commit=False)


def now():
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Supplier(Base):
    __tablename__ = "suppliers"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    email: Mapped[str] = mapped_column(String(120))
    reliability: Mapped[float] = mapped_column(Float)  # on-time share, 0..1
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Product(Base):
    __tablename__ = "products"
    sku: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    on_hand: Mapped[int] = mapped_column(Integer)
    safety_stock: Mapped[int] = mapped_column(Integer)
    sell_price: Mapped[float] = mapped_column(Float)


class Offer(Base):
    """What one supplier can sell for one product."""
    __tablename__ = "offers"
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    sku: Mapped[str] = mapped_column(ForeignKey("products.sku"))
    unit_price: Mapped[float] = mapped_column(Float)
    lead_days: Mapped[int] = mapped_column(Integer)
    capacity: Mapped[int] = mapped_column(Integer)
    shipping_fee: Mapped[float] = mapped_column(Float)


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    po_number: Mapped[str] = mapped_column(String(40), primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"))
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | received


class POLine(Base):
    __tablename__ = "po_lines"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_number: Mapped[str] = mapped_column(ForeignKey("purchase_orders.po_number"), index=True)
    sku: Mapped[str] = mapped_column(ForeignKey("products.sku"))
    qty: Mapped[int] = mapped_column(Integer)
    unit_price: Mapped[float] = mapped_column(Float)


class Shipment(Base):
    __tablename__ = "shipments"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_number: Mapped[str] = mapped_column(ForeignKey("purchase_orders.po_number"), unique=True)
    promised_date: Mapped[date] = mapped_column(Date)
    eta: Mapped[date] = mapped_column(Date)
    expedite_fee: Mapped[float] = mapped_column(Float, default=0)
    expedite_days: Mapped[int] = mapped_column(Integer, default=0)


class SalesOrder(Base):
    __tablename__ = "sales_orders"
    order_no: Mapped[str] = mapped_column(String(30), primary_key=True)
    customer: Mapped[str] = mapped_column(String(80))
    sku: Mapped[str] = mapped_column(ForeignKey("products.sku"))
    qty: Mapped[int] = mapped_column(Integer)
    due_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | shipped


class Demand(Base):
    __tablename__ = "demand_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(ForeignKey("products.sku"), index=True)
    day: Mapped[date] = mapped_column(Date)
    qty: Mapped[int] = mapped_column(Integer)
    promo: Mapped[bool] = mapped_column(Boolean, default=False)


class Delivery(Base):
    """Past deliveries, used to spot unusual supplier behaviour."""
    __tablename__ = "delivery_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    supplier_id: Mapped[int] = mapped_column(ForeignKey("suppliers.id"), index=True)
    day: Mapped[date] = mapped_column(Date)
    days_late: Mapped[int] = mapped_column(Integer)
    price_change_pct: Mapped[float] = mapped_column(Float)


class Case(Base):
    """One problem and the plan proposed for it."""
    __tablename__ = "cases"
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))        # delay | shortage | anomaly
    subject: Mapped[str] = mapped_column(String(60))     # PO number, SKU or supplier name
    status: Mapped[str] = mapped_column(String(30), index=True)
    report: Mapped[dict] = mapped_column(JSON)
    decided_by: Mapped[str] = mapped_column(String(80), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Outbox(Base):
    """Approved emails. Sent only when SMTP is configured."""
    __tablename__ = "outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("cases.id"))
    to: Mapped[str] = mapped_column(String(120))
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|sending|sent|failed
    error: Mapped[str] = mapped_column(String(200), default="")


class SupplierReply(Base):
    __tablename__ = "supplier_replies"
    id: Mapped[int] = mapped_column(primary_key=True)
    po_number: Mapped[str] = mapped_column(String(40))
    text: Mapped[str] = mapped_column(Text)
    parsed_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    parsed_by: Mapped[str] = mapped_column(String(20), default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|applied|dismissed


class User(Base):
    __tablename__ = "users"
    username: Mapped[str] = mapped_column(String(40), primary_key=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))        # viewer | approver | admin
    approval_limit: Mapped[float] = mapped_column(Float, default=0)


class ProcessedEvent(Base):
    __tablename__ = "processed_events"
    event_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    case_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Audit(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    case_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor: Mapped[str] = mapped_column(String(60))
    message: Mapped[str] = mapped_column(Text)


def init_db():
    Base.metadata.create_all(engine)
