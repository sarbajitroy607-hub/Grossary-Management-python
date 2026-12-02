"""
database.py — SQLite & SQLAlchemy persistent storage for GroceryPro
-------------------------------------------------------------------
Replaces legacy CSV storage with an ACID-compliant SQLite relational
database managed via SQLAlchemy ORM. Includes automatic backward-compatible
migration for existing CSV records.
"""

import base64
import csv
import hashlib
import hmac
import importlib.util
import json
import math
import os
import re
import secrets
import smtplib
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from decimal import Decimal, ROUND_HALF_UP, InvalidOperation
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

# Ensure SQLAlchemy pure-Python fallbacks are resolved if compiled Cython .pyd modules
# are blocked by Windows Application Control or environment policies.
class _SQLAlchemyPurePythonFinder:
    def find_spec(self, fullname, path, target=None):
        leaf = fullname.rsplit(".", 1)[-1]
        if fullname.startswith("sqlalchemy.") and leaf.endswith("_cy"):
            for p in (path or []):
                py_path = os.path.join(p, leaf + ".py")
                if os.path.isfile(py_path):
                    return importlib.util.spec_from_file_location(fullname, py_path)
        return None

if not any(isinstance(f, _SQLAlchemyPurePythonFinder) for f in sys.meta_path):
    sys.meta_path.insert(0, _SQLAlchemyPurePythonFinder())

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Integer,
    Numeric,
    String,
    Text,
    create_engine,
    desc,
    func,
    text,
)
from sqlalchemy.orm import declarative_base, scoped_session, sessionmaker

try:
    from werkzeug.security import check_password_hash, generate_password_hash
except ImportError:
    import hashlib
    import secrets

    def generate_password_hash(password: str, method: str = "pbkdf2:sha256") -> str:
        salt = secrets.token_hex(16)
        h = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt.encode("utf-8"), 100000)
        return f"pbkdf2:sha256:100000${salt}${h.hex()}"

    def check_password_hash(pwhash: str, password: str) -> bool:
        try:
            parts = str(pwhash).split("$")
            if len(parts) == 3:
                salt = parts[1]
                expected = parts[2]
                h = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt.encode("utf-8"), 100000)
                return secrets.compare_digest(h.hex(), expected)
        except Exception:
            pass
        return False

# ── Financial Precision & Currency Engine (Decimal & Paise) ───────────
TWOPLACES = Decimal("0.01")
FOURPLACES = Decimal("0.0001")


def to_decimal(val, default="0.00") -> Decimal:
    """Safely convert any numeric, string, or float input to a 2-decimal Decimal."""
    if val is None:
        return Decimal(default)
    if isinstance(val, Decimal):
        return val.quantize(TWOPLACES, rounding=ROUND_HALF_UP)
    try:
        return Decimal(str(val)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return Decimal(default)


def to_paise(val) -> int:
    """Convert an amount in INR/Rupees to an exact integer amount in paise (1 INR = 100 paise)."""
    d = to_decimal(val)
    return int((d * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))


def from_paise(paise_amount: int) -> Decimal:
    """Convert an integer amount in paise back to a 2-decimal Decimal in INR."""
    return (Decimal(int(paise_amount or 0)) / Decimal(100)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)


def quantize_money(val) -> Decimal:
    """Quantize any monetary value to exactly 2 decimal places with standard commercial rounding."""
    return to_decimal(val)

# ── Paths & Configuration ───────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
OUTBOX_DIR = os.path.join(DATA_DIR, "outbox")
DB_PATH = os.path.join(DATA_DIR, "store.db")
DATABASE_URL = os.environ.get("DATABASE_URL", f"sqlite:///{DB_PATH}")

PRODUCTS_CSV = os.path.join(DATA_DIR, "products.csv")
SALES_CSV = os.path.join(DATA_DIR, "sales.csv")

# Default stock seeded when no existing data or CSV is found
DEFAULT_PRODUCTS = [
    {"name": "rice", "price": 50.0, "stock": 10, "category": "Staples"},
    {"name": "wheat", "price": 40.0, "stock": 10, "category": "Staples"},
    {"name": "flour", "price": 30.0, "stock": 10, "category": "Staples"},
    {"name": "oil", "price": 100.0, "stock": 10, "category": "Oils"},
    {"name": "daal", "price": 60.0, "stock": 10, "category": "Staples"},
    {"name": "soap", "price": 20.0, "stock": 10, "category": "Cleaning"},
    {"name": "surf", "price": 25.0, "stock": 10, "category": "Cleaning"},
]


def generate_ean13(product_id):
    """Return a valid, deterministic EAN-13 retail barcode for a product ID."""
    body = f"890{int(product_id):09d}"  # GS1 India prefix + nine-digit internal item number
    check = (10 - sum((3 if index % 2 else 1) * int(digit) for index, digit in enumerate(body)) % 10) % 10
    return f"{body}{check}"

# ── SQLAlchemy Setup ─────────────────────────────────────────────────
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
    echo=False,
)

SessionLocal = scoped_session(
    sessionmaker(autocommit=False, autoflush=False, bind=engine)
)

Base = declarative_base()


# ── Models ───────────────────────────────────────────────────────────
class StaffUser(Base):
    __tablename__ = "staff_users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    email = Column(String(120), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    role = Column(String(20), nullable=False, default="cashier")  # "admin" or "cashier"
    name = Column(String(100), nullable=False)
    is_active = Column(Integer, nullable=False, default=1)
    last_login = Column(String(30), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "role": self.role,
            "name": self.name,
            "is_active": bool(self.is_active),
            "last_login": self.last_login or "",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class Customer(Base):
    __tablename__ = "customers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    email = Column(String(120), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    phone = Column(String(20), nullable=True)
    address = Column(String(255), nullable=True)
    gstin = Column(String(20), nullable=True)
    company_name = Column(String(120), nullable=True)
    state_code = Column(String(10), nullable=True)
    billing_address = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "phone": self.phone or "",
            "address": self.address or "",
            "gstin": self.gstin or "",
            "company_name": self.company_name or "",
            "state_code": self.state_code or "",
            "billing_address": self.billing_address or "",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), unique=True, nullable=False, index=True)
    price = Column(Numeric(12, 2, asdecimal=True), nullable=False)
    stock = Column(Integer, nullable=False, default=0)
    category = Column(String(100), nullable=False, default="General")
    sku = Column(String(64), nullable=True, index=True)
    barcode = Column(String(64), nullable=True, index=True)
    purchase_cost = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    min_stock = Column(Integer, nullable=False, default=3)
    expiry_date = Column(String(10), nullable=True)
    batch_number = Column(String(50), nullable=True)
    hsn_code = Column(String(20), nullable=True, default="1006")
    gst_rate = Column(Numeric(5, 2, asdecimal=True), nullable=False, default=Decimal("5.00"))
    image_url = Column(String(255), nullable=True)
    is_active = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        days_to_expiry = None
        expiry_status = "NOT_SET"
        expiry_urgency = "NONE"
        if self.expiry_date:
            try:
                exp_d = datetime.strptime(str(self.expiry_date).strip(), "%Y-%m-%d").date()
                days_to_expiry = (exp_d - date.today()).days
                if days_to_expiry < 0:
                    expiry_status = "EXPIRED"
                    expiry_urgency = "EXPIRED"
                elif days_to_expiry <= 3:
                    expiry_status = "EXPIRING_SOON"
                    expiry_urgency = "CRITICAL"
                elif days_to_expiry <= 7:
                    expiry_status = "EXPIRING_SOON"
                    expiry_urgency = "WARNING"
                elif days_to_expiry <= 30:
                    expiry_status = "GOOD"
                    expiry_urgency = "LOW"
                else:
                    expiry_status = "GOOD"
                    expiry_urgency = "GOOD"
            except Exception:
                pass

        price_dec = to_decimal(self.price)
        cost_dec = to_decimal(self.purchase_cost)
        gst_dec = to_decimal(self.gst_rate if self.gst_rate is not None else Decimal("5.00"))

        return {
            "name": self.name,
            "price": float(price_dec),
            "price_paise": to_paise(price_dec),
            "price_decimal": str(price_dec),
            "stock": int(self.stock),
            "category": self.category or "General",
            "sku": self.sku or f"GP-{self.id:05d}",
            "barcode": self.barcode or "",
            "hsn_code": self.hsn_code or "1006",
            "gst_rate": float(gst_dec),
            "purchase_cost": float(cost_dec),
            "purchase_cost_paise": to_paise(cost_dec),
            "min_stock": int(self.min_stock or 0),
            "expiry_date": self.expiry_date or "",
            "batch_number": self.batch_number or "",
            "days_to_expiry": days_to_expiry,
            "expiry_status": expiry_status,
            "expiry_urgency": expiry_urgency,
            "image_url": self.image_url or "",
            "is_active": bool(self.is_active),
        }


class Sale(Base):
    __tablename__ = "sales"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String(100), index=True, nullable=True)
    invoice_number = Column(String(50), nullable=True, index=True)
    customer_id = Column(Integer, index=True, nullable=True)
    customer_name = Column(String(100), nullable=True)
    item_name = Column(String(100), nullable=False)
    qty = Column(Integer, nullable=False, default=1)
    unit_price = Column(Numeric(12, 2, asdecimal=True), nullable=False)
    total = Column(Numeric(12, 2, asdecimal=True), nullable=False)
    unit_cost = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    cogs_total = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    hsn_code = Column(String(20), nullable=True, default="1006")
    taxable_value = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    gst_rate = Column(Numeric(5, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    cgst_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    sgst_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    igst_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    sold_at = Column(String(30), nullable=False, index=True)
    payment_method = Column(String(50), nullable=False, default="Cash")
    tender_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    change_due = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    refunded_qty = Column(Integer, nullable=False, default=0)
    refunded_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    status = Column(String(20), nullable=False, default="completed")  # 'completed', 'partial_refund', 'refunded', 'cancelled'

    def to_dict(self):
        unit_price_dec = to_decimal(self.unit_price)
        total_dec = to_decimal(self.total)
        unit_cost_dec = to_decimal(self.unit_cost)
        cogs_dec = to_decimal(self.cogs_total)
        taxable_dec = to_decimal(self.taxable_value)
        gst_rate_dec = to_decimal(self.gst_rate)
        cgst_dec = to_decimal(self.cgst_amount)
        sgst_dec = to_decimal(self.sgst_amount)
        igst_dec = to_decimal(self.igst_amount)
        tender_dec = to_decimal(self.tender_amount)
        change_dec = to_decimal(self.change_due)
        refunded_dec = to_decimal(self.refunded_amount)
        net_rev_dec = taxable_dec if taxable_dec > Decimal("0.00") else total_dec
        gross_profit_dec = net_rev_dec - cogs_dec

        return {
            "id": self.id,
            "session_id": self.session_id,
            "invoice_number": self.invoice_number or "",
            "customer_id": self.customer_id,
            "customer_name": self.customer_name,
            "item_name": self.item_name,
            "qty": self.qty,
            "refunded_qty": int(self.refunded_qty or 0),
            "remaining_qty": max(0, int(self.qty or 0) - int(self.refunded_qty or 0)),
            "unit_price": float(unit_price_dec),
            "unit_price_paise": to_paise(unit_price_dec),
            "total": float(total_dec),
            "total_paise": to_paise(total_dec),
            "refunded_amount": float(refunded_dec),
            "refunded_amount_paise": to_paise(refunded_dec),
            "status": self.status or "completed",
            "unit_cost": float(unit_cost_dec),
            "unit_cost_paise": to_paise(unit_cost_dec),
            "cogs_total": float(cogs_dec),
            "cogs_total_paise": to_paise(cogs_dec),
            "gross_profit": float(gross_profit_dec),
            "gross_profit_paise": to_paise(gross_profit_dec),
            "hsn_code": self.hsn_code or "1006",
            "taxable_value": float(taxable_dec),
            "gst_rate": float(gst_rate_dec),
            "cgst_amount": float(cgst_dec),
            "sgst_amount": float(sgst_dec),
            "igst_amount": float(igst_dec),
            "sold_at": self.sold_at,
            "payment_method": self.payment_method,
            "tender_amount": float(tender_dec),
            "change_due": float(change_dec),
        }


class CartItem(Base):
    __tablename__ = "cart_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    session_id = Column(String(100), index=True, nullable=True)
    customer_id = Column(Integer, index=True, nullable=True)
    item_name = Column(String(100), nullable=False)
    qty = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "id": self.id,
            "session_id": self.session_id,
            "customer_id": self.customer_id,
            "item_name": self.item_name,
            "qty": self.qty,
        }


class InventoryMovement(Base):
    """Append-only stock audit trail for all operational inventory changes."""
    __tablename__ = "inventory_movements"
    id = Column(Integer, primary_key=True, autoincrement=True)
    product_name = Column(String(100), nullable=False, index=True)
    quantity_delta = Column(Integer, nullable=False)
    quantity_after = Column(Integer, nullable=False)
    movement_type = Column(String(30), nullable=False)
    unit_cost = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    reason = Column(String(255), nullable=True)
    reference = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    def to_dict(self):
        cost_dec = to_decimal(self.unit_cost)
        impact_dec = cost_dec * Decimal(abs(int(self.quantity_delta or 0)))
        return {"id": self.id, "product_name": self.product_name, "quantity_delta": self.quantity_delta,
                "quantity_after": self.quantity_after, "movement_type": self.movement_type,
                "unit_cost": float(cost_dec), "cost_impact": float(impact_dec),
                "reason": self.reason or "", "reference": self.reference or "",
                "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else ""}


class Supplier(Base):
    __tablename__ = "suppliers"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), nullable=False, unique=True)
    contact_name = Column(String(100), nullable=True)
    email = Column(String(120), nullable=True)
    phone = Column(String(30), nullable=True)
    address = Column(String(255), nullable=True)
    is_active = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {"id": self.id, "name": self.name, "contact_name": self.contact_name or "",
                "email": self.email or "", "phone": self.phone or "", "address": self.address or "",
                "is_active": bool(self.is_active)}


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    id = Column(Integer, primary_key=True, autoincrement=True)
    supplier_id = Column(Integer, nullable=False, index=True)
    reference = Column(String(64), unique=True, nullable=False, index=True)
    status = Column(String(20), nullable=False, default="open")  # open, partial, received, cancelled
    notes = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self, supplier_name="", lines=None):
        return {"id": self.id, "reference": self.reference, "supplier_id": self.supplier_id,
                "supplier_name": supplier_name, "status": self.status, "notes": self.notes or "",
                "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
                "lines": lines or []}


class PurchaseOrderLine(Base):
    __tablename__ = "purchase_order_lines"
    id = Column(Integer, primary_key=True, autoincrement=True)
    purchase_order_id = Column(Integer, nullable=False, index=True)
    product_name = Column(String(100), nullable=False)
    ordered_qty = Column(Integer, nullable=False)
    received_qty = Column(Integer, nullable=False, default=0)
    unit_cost = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))

    def to_dict(self):
        cost_dec = to_decimal(self.unit_cost)
        return {
            "id": self.id,
            "product_name": self.product_name,
            "ordered_qty": self.ordered_qty,
            "received_qty": self.received_qty,
            "remaining_qty": self.ordered_qty - self.received_qty,
            "unit_cost": float(cost_dec),
            "unit_cost_paise": to_paise(cost_dec),
            "unit_cost_decimal": str(cost_dec),
        }


class ProductBatch(Base):
    """
    Tracks distinct inventory lots/batches per product with manufacturing and expiry dates,
    procurement cost, supplier linkage, and lifecycle states (active, depleted, recalled).
    """
    __tablename__ = "product_batches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    product_name = Column(String(100), nullable=False, index=True)
    batch_number = Column(String(64), nullable=False, index=True)
    quantity = Column(Integer, nullable=False, default=0)
    initial_quantity = Column(Integer, nullable=False, default=0)
    purchase_cost = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    manufacturing_date = Column(String(10), nullable=True)
    expiry_date = Column(String(10), nullable=True, index=True)
    supplier_name = Column(String(120), nullable=True)
    status = Column(String(20), nullable=False, default="active")  # active, depleted, recalled, quarantined
    notes = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        days_to_expiry = None
        expiry_status = "NOT_SET"
        if self.expiry_date:
            try:
                exp_d = datetime.strptime(str(self.expiry_date).strip(), "%Y-%m-%d").date()
                days_to_expiry = (exp_d - date.today()).days
                if days_to_expiry < 0:
                    expiry_status = "EXPIRED"
                elif days_to_expiry <= 7:
                    expiry_status = "EXPIRING_SOON"
                else:
                    expiry_status = "GOOD"
            except Exception:
                pass

        cost_dec = to_decimal(self.purchase_cost)
        return {
            "id": self.id,
            "product_name": self.product_name,
            "display_name": self.product_name.capitalize(),
            "batch_number": self.batch_number,
            "quantity": int(self.quantity),
            "initial_quantity": int(self.initial_quantity),
            "purchase_cost": float(cost_dec),
            "purchase_cost_paise": to_paise(cost_dec),
            "purchase_cost_decimal": str(cost_dec),
            "manufacturing_date": self.manufacturing_date or "",
            "expiry_date": self.expiry_date or "",
            "days_to_expiry": days_to_expiry,
            "expiry_status": expiry_status,
            "supplier_name": self.supplier_name or "",
            "status": self.status,
            "notes": self.notes or "",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
            "updated_at": self.updated_at.strftime("%Y-%m-%d %H:%M:%S") if self.updated_at else "",
        }


class GSTConfig(Base):
    """
    Store GST & Tax Configuration settings.
    Maintains legal entity details, GSTIN, default tax slabs, and invoice sequencing.
    """
    __tablename__ = "gst_settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    store_name = Column(String(150), nullable=False, default="Apna Grocery Mart")
    store_address = Column(String(255), nullable=False, default="123 Market Road, Sector 4, Indiranagar, Bengaluru, Karnataka 560038")
    store_gstin = Column(String(20), nullable=False, default="29AABCU9603R1ZM")
    store_state = Column(String(60), nullable=False, default="Karnataka")
    store_state_code = Column(String(10), nullable=False, default="29")
    store_phone = Column(String(30), nullable=False, default="+91 98765 43210")
    store_email = Column(String(100), nullable=False, default="billing@apnagrocery.com")
    is_gst_enabled = Column(Integer, nullable=False, default=1)
    tax_mode = Column(String(20), nullable=False, default="inclusive")  # 'inclusive' or 'exclusive'
    invoice_prefix = Column(String(20), nullable=False, default="INV-")
    next_invoice_number = Column(Integer, nullable=False, default=1)
    default_gst_rate = Column(Numeric(5, 2, asdecimal=True), nullable=False, default=Decimal("5.00"))
    reverse_charge = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        gst_dec = to_decimal(self.default_gst_rate)
        return {
            "id": self.id,
            "store_name": self.store_name,
            "store_address": self.store_address,
            "store_gstin": self.store_gstin,
            "store_state": self.store_state,
            "store_state_code": self.store_state_code,
            "store_phone": self.store_phone,
            "store_email": self.store_email,
            "is_gst_enabled": bool(self.is_gst_enabled),
            "tax_mode": self.tax_mode,
            "invoice_prefix": self.invoice_prefix,
            "next_invoice_number": self.next_invoice_number,
            "default_gst_rate": float(gst_dec),
            "default_gst_rate_decimal": str(gst_dec),
            "reverse_charge": bool(self.reverse_charge),
            "updated_at": self.updated_at.strftime("%Y-%m-%d %H:%M:%S") if self.updated_at else ""
        }


class Invoice(Base):
    """
    Immutable GST-compliant tax invoices for POS and online customer sales.
    Contains complete HSN breakdowns, CGST, SGST, IGST, and customer B2B/B2C metadata.
    """
    __tablename__ = "invoices"

    id = Column(Integer, primary_key=True, autoincrement=True)
    invoice_number = Column(String(50), unique=True, nullable=False, index=True)
    session_id = Column(String(100), index=True, nullable=True)
    invoice_type = Column(String(30), nullable=False, default="B2C_RETAIL_INVOICE")  # 'B2B_TAX_INVOICE' or 'B2C_RETAIL_INVOICE'
    invoice_date = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    # Store snapshot at invoice generation
    store_name = Column(String(150), nullable=False)
    store_gstin = Column(String(20), nullable=False)
    store_address = Column(String(255), nullable=False)
    store_state = Column(String(60), nullable=False)
    store_state_code = Column(String(10), nullable=False)
    store_phone = Column(String(30), nullable=True)

    # Customer snapshot
    customer_id = Column(Integer, index=True, nullable=True)
    customer_name = Column(String(100), nullable=True)
    customer_gstin = Column(String(20), nullable=True)
    customer_address = Column(String(255), nullable=True)
    customer_state = Column(String(60), nullable=True)
    customer_state_code = Column(String(10), nullable=True)
    place_of_supply = Column(String(100), nullable=False, default="Intra-State")

    # Financial breakdown stored with exact 2-decimal precision
    total_taxable_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    total_cgst = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    total_sgst = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    total_igst = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    total_tax = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    round_off = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    grand_total = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))

    # Payment & Refund/Cancellation details
    payment_method = Column(String(50), nullable=False, default="Cash")
    tender_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    change_due = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    status = Column(String(20), nullable=False, default="issued")  # 'issued', 'refunded', 'cancelled'
    refunded_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    refund_status = Column(String(25), nullable=False, default="none")  # 'none', 'partial_refund', 'full_refund', 'cancelled'
    cancelled_at = Column(DateTime, nullable=True)
    cancel_reason = Column(String(255), nullable=True)

    # Detailed serialized lines
    items_json = Column(Text, nullable=False, default="[]")
    tax_summary_json = Column(Text, nullable=False, default="[]")

    def to_dict(self):
        try:
            items = json.loads(self.items_json) if self.items_json else []
        except Exception:
            items = []
        try:
            tax_summary = json.loads(self.tax_summary_json) if self.tax_summary_json else []
        except Exception:
            tax_summary = []

        taxable_dec = to_decimal(self.total_taxable_amount)
        cgst_dec = to_decimal(self.total_cgst)
        sgst_dec = to_decimal(self.total_sgst)
        igst_dec = to_decimal(self.total_igst)
        total_tax_dec = to_decimal(self.total_tax)
        round_off_dec = to_decimal(self.round_off)
        grand_total_dec = to_decimal(self.grand_total)
        tender_dec = to_decimal(self.tender_amount)
        change_dec = to_decimal(self.change_due)
        refunded_dec = to_decimal(self.refunded_amount)
        net_remaining_dec = max(Decimal("0.00"), grand_total_dec - refunded_dec)

        return {
            "id": self.id,
            "invoice_number": self.invoice_number,
            "session_id": self.session_id,
            "invoice_type": self.invoice_type,
            "invoice_date": self.invoice_date.strftime("%Y-%m-%d %H:%M:%S") if self.invoice_date else "",
            "created_at": self.invoice_date.strftime("%Y-%m-%d %H:%M:%S") if self.invoice_date else "",
            "store_name": self.store_name,
            "store_gstin": self.store_gstin,
            "store_address": self.store_address,
            "store_state": self.store_state,
            "store_state_code": self.store_state_code,
            "store_phone": self.store_phone or "",
            "customer_id": self.customer_id,
            "customer_name": self.customer_name or "Walk-in Customer",
            "customer_gstin": self.customer_gstin or "",
            "customer_address": self.customer_address or "",
            "customer_state": self.customer_state or self.store_state,
            "customer_state_code": self.customer_state_code or self.store_state_code,
            "place_of_supply": self.place_of_supply,
            "taxable_value": float(taxable_dec),
            "taxable_value_paise": to_paise(taxable_dec),
            "total_taxable_amount": float(taxable_dec),
            "cgst_amount": float(cgst_dec),
            "total_cgst": float(cgst_dec),
            "sgst_amount": float(sgst_dec),
            "total_sgst": float(sgst_dec),
            "igst_amount": float(igst_dec),
            "total_igst": float(igst_dec),
            "total_tax": float(total_tax_dec),
            "total_tax_paise": to_paise(total_tax_dec),
            "round_off": float(round_off_dec),
            "grand_total": float(grand_total_dec),
            "grand_total_paise": to_paise(grand_total_dec),
            "grand_total_decimal": str(grand_total_dec),
            "refunded_amount": float(refunded_dec),
            "refunded_amount_paise": to_paise(refunded_dec),
            "net_remaining_amount": float(net_remaining_dec),
            "refund_status": self.refund_status or "none",
            "cancelled_at": self.cancelled_at.strftime("%Y-%m-%d %H:%M:%S") if self.cancelled_at else "",
            "cancel_reason": self.cancel_reason or "",
            "payment_method": self.payment_method,
            "tender_amount": float(tender_dec),
            "change_due": float(change_dec),
            "status": self.status,
            "items": items,
            "line_items": items,
            "tax_summary": tax_summary,
            "hsn_summary": tax_summary
        }


class OperatingExpense(Base):
    """
    Tracks store operating overhead (Rent, Utilities, Salaries, Transport,
    Packaging, Marketing, Maintenance) for Profit & Loss accounting.
    """
    __tablename__ = "operating_expenses"

    id = Column(Integer, primary_key=True, autoincrement=True)
    title = Column(String(150), nullable=False)
    category = Column(String(60), nullable=False, default="Miscellaneous", index=True)
    amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    expense_date = Column(String(10), nullable=False, index=True)  # YYYY-MM-DD
    payment_method = Column(String(50), nullable=False, default="Cash")
    vendor_name = Column(String(120), nullable=True)
    status = Column(String(20), nullable=False, default="paid", index=True)  # 'paid', 'pending', 'reimbursed'
    receipt_number = Column(String(80), nullable=True)
    reference = Column(String(100), nullable=True)
    notes = Column(String(255), nullable=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        amt_dec = to_decimal(self.amount)
        return {
            "id": self.id,
            "title": self.title,
            "category": self.category or "Miscellaneous",
            "amount": float(amt_dec),
            "amount_paise": to_paise(amt_dec),
            "amount_decimal": str(amt_dec),
            "expense_date": self.expense_date,
            "payment_method": self.payment_method or "Cash",
            "vendor_name": self.vendor_name or "",
            "status": self.status or "paid",
            "receipt_number": self.receipt_number or "",
            "reference": self.reference or "",
            "notes": self.notes or "",
            "created_by": self.created_by or "Admin",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
            "updated_at": self.updated_at.strftime("%Y-%m-%d %H:%M:%S") if self.updated_at else "",
        }


class RefundRecord(Base):
    """
    Immutable Credit Note / Refund & Cancellation audit log tied to Invoices and Sales.
    Maintains exact GST tax reversals, COGS reversals, and inventory restock decisions.
    """
    __tablename__ = "refunds"

    id = Column(Integer, primary_key=True, autoincrement=True)
    refund_number = Column(String(50), unique=True, nullable=False, index=True)
    invoice_number = Column(String(50), nullable=False, index=True)
    invoice_id = Column(Integer, nullable=True, index=True)
    action_type = Column(String(30), nullable=False, default="full_cancellation")  # 'full_cancellation', 'partial_refund', 'full_refund'
    customer_id = Column(Integer, nullable=True, index=True)
    customer_name = Column(String(100), nullable=True)
    reason = Column(String(255), nullable=False)
    refund_method = Column(String(50), nullable=False, default="Cash")
    restock_items = Column(Integer, nullable=False, default=1)
    items_json = Column(Text, nullable=False, default="[]")

    taxable_refunded = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    cgst_refunded = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    sgst_refunded = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    igst_refunded = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    total_tax_refunded = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    total_refund_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    cogs_reversed = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))

    status = Column(String(20), nullable=False, default="completed")
    processed_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    def to_dict(self):
        try:
            items = json.loads(self.items_json) if self.items_json else []
        except Exception:
            items = []

        taxable_dec = to_decimal(self.taxable_refunded)
        cgst_dec = to_decimal(self.cgst_refunded)
        sgst_dec = to_decimal(self.sgst_refunded)
        igst_dec = to_decimal(self.igst_refunded)
        tax_dec = to_decimal(self.total_tax_refunded)
        tot_dec = to_decimal(self.total_refund_amount)
        cogs_dec = to_decimal(self.cogs_reversed)

        return {
            "id": self.id,
            "refund_number": self.refund_number,
            "invoice_number": self.invoice_number,
            "invoice_id": self.invoice_id,
            "action_type": self.action_type,
            "customer_id": self.customer_id,
            "customer_name": self.customer_name or "Walk-in Customer",
            "reason": self.reason,
            "refund_method": self.refund_method,
            "restock_items": bool(self.restock_items),
            "items": items,
            "units_refunded": sum(int(it.get("qty", 0)) for it in items),
            "taxable_refunded": float(taxable_dec),
            "taxable_refunded_paise": to_paise(taxable_dec),
            "cgst_refunded": float(cgst_dec),
            "sgst_refunded": float(sgst_dec),
            "igst_refunded": float(igst_dec),
            "total_tax_refunded": float(tax_dec),
            "total_tax_refunded_paise": to_paise(tax_dec),
            "total_refund_amount": float(tot_dec),
            "total_refund_amount_paise": to_paise(tot_dec),
            "total_refund_decimal": str(tot_dec),
            "cogs_reversed": float(cogs_dec),
            "cogs_reversed_paise": to_paise(cogs_dec),
            "status": self.status,
            "processed_by": self.processed_by or "Admin",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class PaymentGatewayConfig(Base):
    """Persistent UPI & online payment gateway settings (NPCI Direct, Razorpay, Cashfree, PhonePe)."""
    __tablename__ = "payment_gateway_settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(40), nullable=False, default="npci_upi_direct")
    mode = Column(String(20), nullable=False, default="sandbox")  # sandbox | live
    merchant_vpa = Column(String(120), nullable=False, default="grocerypro@okaxis")
    merchant_name = Column(String(150), nullable=False, default="GroceryPro Enterprise Pvt Ltd")
    merchant_code = Column(String(20), nullable=False, default="5411")
    gateway_key_id = Column(String(120), nullable=True)
    gateway_key_secret = Column(String(200), nullable=True)
    webhook_secret = Column(String(200), nullable=True)
    is_enabled = Column(Integer, nullable=False, default=1)
    auto_verify_utr = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self, include_secrets=False):
        key_secret = self.gateway_key_secret or ""
        wh_secret = self.webhook_secret or ""
        return {
            "provider": self.provider or "npci_upi_direct",
            "mode": self.mode or "sandbox",
            "merchant_vpa": self.merchant_vpa or "grocerypro@okaxis",
            "merchant_name": self.merchant_name or "GroceryPro Enterprise Pvt Ltd",
            "merchant_code": self.merchant_code or "5411",
            "gateway_key_id": self.gateway_key_id or "",
            "gateway_key_secret": key_secret if include_secrets else ("••••••••" if key_secret else ""),
            "has_key_secret": bool(key_secret),
            "webhook_secret": wh_secret if include_secrets else ("••••••••" if wh_secret else ""),
            "has_webhook_secret": bool(wh_secret),
            "is_enabled": bool(self.is_enabled),
            "auto_verify_utr": bool(self.auto_verify_utr),
            "updated_at": self.updated_at.strftime("%Y-%m-%d %H:%M:%S") if self.updated_at else "",
        }


class UpiTransaction(Base):
    """Persistent ledger of UPI payment intents, gateway orders, HMAC verification, and UTR settlements."""
    __tablename__ = "upi_transactions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    order_ref = Column(String(64), nullable=False, unique=True, index=True)
    provider = Column(String(40), nullable=False, default="npci_upi_direct")
    gateway_order_id = Column(String(100), nullable=True)
    gateway_payment_id = Column(String(100), nullable=True)
    utr_number = Column(String(64), nullable=True)
    payer_vpa = Column(String(120), nullable=True)
    payee_vpa = Column(String(120), nullable=False)
    amount = Column(Numeric(12, 2), nullable=False)
    amount_paise = Column(Integer, nullable=False)
    currency = Column(String(10), nullable=False, default="INR")
    upi_uri = Column(Text, nullable=False)
    signature = Column(String(128), nullable=True)
    status = Column(String(30), nullable=False, default="created")  # created | paid | failed | refunded
    session_id = Column(String(64), nullable=True)
    customer_id = Column(Integer, nullable=True)
    invoice_number = Column(String(60), nullable=True, index=True)
    raw_response_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    paid_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        amt_dec = to_decimal(self.amount)
        return {
            "id": self.id,
            "order_ref": self.order_ref,
            "provider": self.provider,
            "gateway_order_id": self.gateway_order_id or "",
            "gateway_payment_id": self.gateway_payment_id or "",
            "utr_number": self.utr_number or "",
            "payer_vpa": self.payer_vpa or "",
            "payee_vpa": self.payee_vpa,
            "amount": float(amt_dec),
            "amount_paise": int(self.amount_paise or to_paise(amt_dec)),
            "amount_decimal": str(amt_dec),
            "currency": self.currency or "INR",
            "upi_uri": self.upi_uri,
            "status": self.status,
            "session_id": self.session_id or "",
            "customer_id": self.customer_id,
            "invoice_number": self.invoice_number or "",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
            "paid_at": self.paid_at.strftime("%Y-%m-%d %H:%M:%S") if self.paid_at else "",
        }


class EmailConfig(Base):
    """Persistent SMTP & Automated Invoice Email Delivery configuration."""
    __tablename__ = "email_settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    delivery_mode = Column(String(30), nullable=False, default="outbox_sandbox")  # outbox_sandbox | smtp
    is_enabled = Column(Integer, nullable=False, default=1)
    auto_send_on_checkout = Column(Integer, nullable=False, default=1)
    smtp_host = Column(String(150), nullable=False, default="smtp.gmail.com")
    smtp_port = Column(Integer, nullable=False, default=587)
    smtp_username = Column(String(150), nullable=True)
    smtp_password = Column(String(200), nullable=True)
    use_tls = Column(Integer, nullable=False, default=1)
    use_ssl = Column(Integer, nullable=False, default=0)
    from_name = Column(String(120), nullable=False, default="GroceryPro Billing")
    from_email = Column(String(150), nullable=False, default="billing@grocerypro.in")
    reply_to = Column(String(150), nullable=True)
    cc_admin_email = Column(String(150), nullable=True)
    subject_template = Column(String(200), nullable=False, default="Tax Invoice {invoice_number} — {store_name}")
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self, include_secret=False):
        pwd = self.smtp_password or ""
        return {
            "delivery_mode": self.delivery_mode or "outbox_sandbox",
            "is_enabled": bool(self.is_enabled),
            "auto_send_on_checkout": bool(self.auto_send_on_checkout),
            "smtp_host": self.smtp_host or "smtp.gmail.com",
            "smtp_port": int(self.smtp_port or 587),
            "smtp_username": self.smtp_username or "",
            "smtp_password": pwd if include_secret else ("••••••••" if pwd else ""),
            "has_smtp_password": bool(pwd),
            "use_tls": bool(self.use_tls),
            "use_ssl": bool(self.use_ssl),
            "from_name": self.from_name or "GroceryPro Billing",
            "from_email": self.from_email or "billing@grocerypro.in",
            "reply_to": self.reply_to or "",
            "cc_admin_email": self.cc_admin_email or "",
            "subject_template": self.subject_template or "Tax Invoice {invoice_number} — {store_name}",
            "updated_at": self.updated_at.strftime("%Y-%m-%d %H:%M:%S") if self.updated_at else "",
        }


class EmailDeliveryLog(Base):
    """Audit trail of automated & manual invoice email dispatches."""
    __tablename__ = "email_delivery_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    invoice_number = Column(String(60), nullable=True, index=True)
    recipient_email = Column(String(150), nullable=False)
    subject = Column(String(255), nullable=False)
    delivery_mode = Column(String(30), nullable=False, default="outbox_sandbox")
    status = Column(String(30), nullable=False, default="simulated_outbox")  # sent | simulated_outbox | failed
    outbox_file = Column(String(255), nullable=True)
    message_id = Column(String(150), nullable=True)
    triggered_by = Column(String(40), nullable=False, default="manual")
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "id": self.id,
            "invoice_number": self.invoice_number or "",
            "recipient_email": self.recipient_email,
            "subject": self.subject,
            "delivery_mode": self.delivery_mode,
            "status": self.status,
            "outbox_file": self.outbox_file or "",
            "message_id": self.message_id or "",
            "triggered_by": self.triggered_by or "manual",
            "error_message": self.error_message or "",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class SupplierPayment(Base):
    """Accounts Payable ledger tracking supplier payments against Purchase Orders and vendor accounts."""
    __tablename__ = "supplier_payments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    payment_number = Column(String(40), unique=True, nullable=False, index=True)
    supplier_id = Column(Integer, nullable=False, index=True)
    purchase_order_id = Column(Integer, nullable=True, index=True)
    purchase_order_ref = Column(String(64), nullable=True)
    amount = Column(Numeric(12, 2, asdecimal=True), nullable=False)
    payment_method = Column(String(50), nullable=False, default="Bank Transfer (NEFT/RTGS)")
    payment_reference = Column(String(120), nullable=True)
    payment_date = Column(String(20), nullable=False)
    status = Column(String(24), nullable=False, default="completed")  # completed | pending | cancelled
    notes = Column(String(255), nullable=True)
    recorded_by = Column(String(100), nullable=False, default="Admin")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self, supplier_name=""):
        amt_dec = to_decimal(self.amount)
        return {
            "id": self.id,
            "payment_number": self.payment_number,
            "supplier_id": self.supplier_id,
            "supplier_name": supplier_name,
            "purchase_order_id": self.purchase_order_id,
            "purchase_order_ref": self.purchase_order_ref or "",
            "amount": float(amt_dec),
            "amount_paise": to_paise(amt_dec),
            "amount_decimal": str(amt_dec),
            "payment_method": self.payment_method,
            "payment_reference": self.payment_reference or "",
            "payment_date": self.payment_date,
            "status": self.status,
            "notes": self.notes or "",
            "recorded_by": self.recorded_by or "Admin",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class PurchaseReturn(Base):
    """Tracks Return-to-Vendor (Debit Note) transactions with stock reversal & AP credit notes."""
    __tablename__ = "purchase_returns"

    id = Column(Integer, primary_key=True, autoincrement=True)
    return_number = Column(String(48), unique=True, nullable=False, index=True)
    supplier_id = Column(Integer, nullable=False, index=True)
    purchase_order_id = Column(Integer, nullable=True, index=True)
    purchase_order_ref = Column(String(64), nullable=True)
    product_name = Column(String(100), nullable=False, index=True)
    batch_number = Column(String(64), nullable=True)
    quantity = Column(Integer, nullable=False)
    unit_cost = Column(Numeric(12, 2, asdecimal=True), nullable=False)
    total_return_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False)
    settlement_mode = Column(String(32), nullable=False, default="credit_note")  # credit_note | bank_refund | cash_refund | replacement
    credit_payment_number = Column(String(48), nullable=True)
    reason = Column(String(255), nullable=False)
    status = Column(String(24), nullable=False, default="completed")
    processed_by = Column(String(100), nullable=False, default="Admin")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self, supplier_name=""):
        uc_dec = to_decimal(self.unit_cost)
        tot_dec = to_decimal(self.total_return_amount)
        return {
            "id": self.id,
            "return_number": self.return_number,
            "supplier_id": self.supplier_id,
            "supplier_name": supplier_name,
            "purchase_order_id": self.purchase_order_id,
            "purchase_order_ref": self.purchase_order_ref or "",
            "product_name": self.product_name,
            "display_name": (self.product_name or "").capitalize(),
            "batch_number": self.batch_number or "",
            "quantity": int(self.quantity or 0),
            "unit_cost": float(uc_dec),
            "unit_cost_paise": to_paise(uc_dec),
            "total_return_amount": float(tot_dec),
            "total_return_amount_paise": to_paise(tot_dec),
            "total_return_decimal": str(tot_dec),
            "settlement_mode": self.settlement_mode,
            "credit_payment_number": self.credit_payment_number or "",
            "reason": self.reason,
            "status": self.status,
            "processed_by": self.processed_by or "Admin",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class ExpiryNotificationRule(Base):
    """Configurable rules & schedule window for automated expiry warning notifications."""
    __tablename__ = "expiry_notification_settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    is_enabled = Column(Integer, nullable=False, default=1)
    lead_days_warning = Column(Integer, nullable=False, default=7)
    include_expired = Column(Integer, nullable=False, default=1)
    notify_email = Column(String(150), nullable=False, default="inventory-alerts@grocerypro.in")
    check_interval_hours = Column(Integer, nullable=False, default=24)
    auto_send_on_dashboard = Column(Integer, nullable=False, default=1)
    last_checked_at = Column(DateTime, nullable=True)
    last_dispatched_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "is_enabled": bool(self.is_enabled),
            "lead_days_warning": int(self.lead_days_warning or 7),
            "include_expired": bool(self.include_expired),
            "notify_email": self.notify_email or "inventory-alerts@grocerypro.in",
            "check_interval_hours": int(self.check_interval_hours or 24),
            "auto_send_on_dashboard": bool(self.auto_send_on_dashboard),
            "last_checked_at": self.last_checked_at.strftime("%Y-%m-%d %H:%M:%S") if self.last_checked_at else "",
            "last_dispatched_at": self.last_dispatched_at.strftime("%Y-%m-%d %H:%M:%S") if self.last_dispatched_at else "",
        }


class ExpiryAlertDispatchLog(Base):
    """Audit log of automated and manual expiry alert notifications dispatched."""
    __tablename__ = "expiry_notification_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    dispatch_number = Column(String(48), unique=True, nullable=False, index=True)
    recipient_email = Column(String(150), nullable=False)
    expired_count = Column(Integer, nullable=False, default=0)
    expiring_soon_count = Column(Integer, nullable=False, default=0)
    at_risk_value = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    delivery_mode = Column(String(30), nullable=False, default="outbox_sandbox")
    status = Column(String(30), nullable=False, default="simulated_outbox")
    outbox_file = Column(String(255), nullable=True)
    triggered_by = Column(String(40), nullable=False, default="manual")
    summary_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        val_dec = to_decimal(self.at_risk_value)
        return {
            "id": self.id,
            "dispatch_number": self.dispatch_number,
            "recipient_email": self.recipient_email,
            "expired_count": int(self.expired_count or 0),
            "expiring_soon_count": int(self.expiring_soon_count or 0),
            "at_risk_value": float(val_dec),
            "at_risk_value_paise": to_paise(val_dec),
            "delivery_mode": self.delivery_mode,
            "status": self.status,
            "outbox_file": self.outbox_file or "",
            "triggered_by": self.triggered_by or "manual",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class StoreLocation(Base):
    """Multi-store & warehouse location registry for inter-store stock transfers."""
    __tablename__ = "store_locations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    code = Column(String(32), unique=True, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    location_type = Column(String(32), nullable=False, default="branch_store")  # primary_store | branch_store | warehouse
    address = Column(String(255), nullable=True)
    manager_name = Column(String(100), nullable=True)
    phone = Column(String(30), nullable=True)
    is_primary = Column(Integer, nullable=False, default=0)
    is_active = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "location_type": self.location_type,
            "address": self.address or "",
            "manager_name": self.manager_name or "",
            "phone": self.phone or "",
            "is_primary": bool(self.is_primary),
            "is_active": bool(self.is_active),
        }


class StoreStockBalance(Base):
    """Tracks SKU stock quantities held in secondary branches and regional warehouses."""
    __tablename__ = "store_stock_balances"

    id = Column(Integer, primary_key=True, autoincrement=True)
    store_id = Column(Integer, nullable=False, index=True)
    product_name = Column(String(100), nullable=False, index=True)
    quantity = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self, store_name="", store_code=""):
        return {
            "id": self.id,
            "store_id": self.store_id,
            "store_name": store_name,
            "store_code": store_code,
            "product_name": self.product_name,
            "display_name": (self.product_name or "").capitalize(),
            "quantity": int(self.quantity or 0),
            "updated_at": self.updated_at.strftime("%Y-%m-%d %H:%M:%S") if self.updated_at else "",
        }


class StockTransfer(Base):
    """Inter-store and warehouse-to-store inventory transfer orders."""
    __tablename__ = "stock_transfers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    transfer_number = Column(String(48), unique=True, nullable=False, index=True)
    from_store_id = Column(Integer, nullable=False, index=True)
    to_store_id = Column(Integer, nullable=False, index=True)
    from_store_name = Column(String(120), nullable=False)
    to_store_name = Column(String(120), nullable=False)
    product_name = Column(String(100), nullable=False, index=True)
    batch_number = Column(String(64), nullable=True)
    quantity = Column(Integer, nullable=False)
    unit_cost = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    total_value = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    status = Column(String(24), nullable=False, default="in_transit")  # in_transit | completed | cancelled
    notes = Column(String(255), nullable=True)
    dispatched_by = Column(String(100), nullable=False, default="Admin")
    received_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    completed_at = Column(DateTime, nullable=True)

    def to_dict(self):
        uc = to_decimal(self.unit_cost)
        tv = to_decimal(self.total_value)
        return {
            "id": self.id,
            "transfer_number": self.transfer_number,
            "from_store_id": self.from_store_id,
            "to_store_id": self.to_store_id,
            "from_store_name": self.from_store_name,
            "to_store_name": self.to_store_name,
            "product_name": self.product_name,
            "display_name": (self.product_name or "").capitalize(),
            "batch_number": self.batch_number or "",
            "quantity": int(self.quantity or 0),
            "unit_cost": float(uc),
            "unit_cost_paise": to_paise(uc),
            "total_value": float(tv),
            "total_value_paise": to_paise(tv),
            "status": self.status,
            "notes": self.notes or "",
            "dispatched_by": self.dispatched_by or "Admin",
            "received_by": self.received_by or "",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
            "completed_at": self.completed_at.strftime("%Y-%m-%d %H:%M:%S") if self.completed_at else "",
        }


class AuditLog(Base):
    """Unified enterprise forensic audit log across inventory, purchasing, financials, transfers, and security."""
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    audit_number = Column(String(48), unique=True, nullable=False, index=True)
    category = Column(String(40), nullable=False, index=True)
    action = Column(String(64), nullable=False, index=True)
    entity_type = Column(String(50), nullable=True)
    entity_id = Column(String(80), nullable=True)
    summary = Column(String(255), nullable=False)
    details_json = Column(Text, nullable=True)
    actor = Column(String(100), nullable=False, default="System")
    severity = Column(String(20), nullable=False, default="INFO")  # INFO | WARNING | CRITICAL
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        try:
            details_obj = json.loads(self.details_json) if self.details_json else {}
        except Exception:
            details_obj = {"raw": self.details_json}
        return {
            "id": self.id,
            "audit_number": self.audit_number,
            "category": self.category,
            "action": self.action,
            "entity_type": self.entity_type or "",
            "entity_id": self.entity_id or "",
            "summary": self.summary,
            "details": details_obj,
            "actor": self.actor or "System",
            "severity": self.severity or "INFO",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class AutomationRule(Base):
    """Persistent rule configurations for Analytics & Sales/Inventory Automations."""
    __tablename__ = "automation_rules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    rule_code = Column(String(48), unique=True, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    description = Column(String(255), nullable=True)
    is_enabled = Column(Integer, nullable=False, default=1)
    recipient_email = Column(String(150), nullable=False, default="ops-analytics@grocerypro.in")
    threshold_days = Column(Integer, nullable=False, default=5)
    auto_create_po = Column(Integer, nullable=False, default=0)
    last_run_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "id": self.id,
            "rule_code": self.rule_code,
            "name": self.name,
            "description": self.description or "",
            "is_enabled": bool(self.is_enabled),
            "recipient_email": self.recipient_email or "ops-analytics@grocerypro.in",
            "threshold_days": int(self.threshold_days or 5),
            "auto_create_po": bool(self.auto_create_po),
            "last_run_at": self.last_run_at.strftime("%Y-%m-%d %H:%M:%S") if self.last_run_at else "",
        }


class AutomationRunLog(Base):
    """Execution audit ledger for analytics & replenishment automations."""
    __tablename__ = "automation_run_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    run_number = Column(String(48), unique=True, nullable=False, index=True)
    rule_code = Column(String(48), nullable=False, index=True)
    status = Column(String(24), nullable=False, default="success")  # success | skipped | failed
    items_processed = Column(Integer, nullable=False, default=0)
    actions_taken = Column(Integer, nullable=False, default=0)
    summary = Column(String(255), nullable=False)
    details_json = Column(Text, nullable=True)
    triggered_by = Column(String(40), nullable=False, default="manual")
    actor = Column(String(100), nullable=False, default="Admin")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        try:
            d = json.loads(self.details_json) if self.details_json else {}
        except Exception:
            d = {}
        return {
            "id": self.id,
            "run_number": self.run_number,
            "rule_code": self.rule_code,
            "status": self.status,
            "items_processed": int(self.items_processed or 0),
            "actions_taken": int(self.actions_taken or 0),
            "summary": self.summary,
            "details": d,
            "triggered_by": self.triggered_by or "manual",
            "actor": self.actor or "Admin",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


# ── Database Session Context Manager ─────────────────────────────────
@contextmanager
def get_db():
    """Transactional database session scope context manager."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def close_db_session():
    """Removes current thread's scoped session."""
    SessionLocal.remove()


# ── Versioned Database Migrations Architecture ───────────────────────
class SchemaMigration(Base):
    """
    Structured, versioned database migration tracking model.
    Records applied schema changes with monotonic versions, descriptors,
    and timestamps for auditability and zero-downtime evolution.
    """
    __tablename__ = "schema_migrations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    version = Column(Integer, unique=True, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    applied_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    execution_time_ms = Column(Integer, nullable=False, default=0)

    def to_dict(self):
        return {
            "version": self.version,
            "name": self.name,
            "applied_at": self.applied_at.strftime("%Y-%m-%d %H:%M:%S") if self.applied_at else "",
            "execution_time_ms": self.execution_time_ms,
        }


def _migration_001_core_schema(conn):
    """Ensure core tables (products, sales, customers, sessions, cart_items, users) exist."""
    pass


def _migration_002_sales_gst_columns(conn):
    """Add customer linkage, invoice number, HSN, and GST split columns to sales."""
    res = conn.execute(text("PRAGMA table_info(sales);")).fetchall()
    cols = [r[1] for r in res]
    additions = {
        "customer_id": "INTEGER",
        "customer_name": "VARCHAR(100)",
        "invoice_number": "VARCHAR(50)",
        "hsn_code": "VARCHAR(20) DEFAULT '1006'",
        "taxable_value": "NUMERIC(12, 2) DEFAULT 0",
        "gst_rate": "NUMERIC(5, 2) DEFAULT 0",
        "cgst_amount": "NUMERIC(12, 2) DEFAULT 0",
        "sgst_amount": "NUMERIC(12, 2) DEFAULT 0",
        "igst_amount": "NUMERIC(12, 2) DEFAULT 0",
    }
    for col, col_type in additions.items():
        if col not in cols:
            conn.execute(text(f"ALTER TABLE sales ADD COLUMN {col} {col_type};"))


def _migration_003_customer_b2b_fields(conn):
    """Add GSTIN, company name, state code, and billing address to customers."""
    customer_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(customers);")).fetchall()]
    cust_migrations = {
        "gstin": "VARCHAR(20)",
        "company_name": "VARCHAR(120)",
        "state_code": "VARCHAR(10)",
        "billing_address": "VARCHAR(255)",
    }
    for col, col_type in cust_migrations.items():
        if col not in customer_cols:
            conn.execute(text(f"ALTER TABLE customers ADD COLUMN {col} {col_type};"))


def _migration_004_product_catalog_fields(conn):
    """Add SKU, barcode, purchase cost, min stock, expiry, and HSN to products."""
    product_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(products);")).fetchall()]
    migrations = {
        "sku": "VARCHAR(64)",
        "barcode": "VARCHAR(64)",
        "purchase_cost": "NUMERIC(12, 2) DEFAULT 0",
        "min_stock": "INTEGER DEFAULT 3",
        "expiry_date": "VARCHAR(10)",
        "batch_number": "VARCHAR(50)",
        "hsn_code": "VARCHAR(20) DEFAULT '1006'",
        "gst_rate": "NUMERIC(5, 2) DEFAULT 5.0",
        "image_url": "VARCHAR(255)",
        "is_active": "INTEGER DEFAULT 1",
    }
    for column, definition in migrations.items():
        if column not in product_cols:
            conn.execute(text(f"ALTER TABLE products ADD COLUMN {column} {definition};"))


def _migration_005_enterprise_tables(conn):
    """Ensure product_batches, suppliers, purchase_orders, gst_settings, and invoices exist."""
    pass


def _migration_006_financial_indexes(conn):
    """Ensure performance indexes on invoice numbers, product names, and audit timestamps."""
    indexes = [
        "CREATE INDEX IF NOT EXISTS ix_sales_sold_at ON sales(sold_at);",
        "CREATE INDEX IF NOT EXISTS ix_sales_invoice_number ON sales(invoice_number);",
        "CREATE INDEX IF NOT EXISTS ix_invoices_invoice_number ON invoices(invoice_number);",
        "CREATE INDEX IF NOT EXISTS ix_invoices_invoice_date ON invoices(invoice_date);",
        "CREATE INDEX IF NOT EXISTS ix_product_batches_expiry ON product_batches(expiry_date);",
        "CREATE INDEX IF NOT EXISTS ix_inventory_movements_prod ON inventory_movements(product_name);",
    ]
    for idx_sql in indexes:
        try:
            conn.execute(text(idx_sql))
        except Exception:
            pass


def _migration_007_pnl_and_expenses(conn):
    """Add COGS tracking columns to sales/movements and ensure operating_expenses indexes exist."""
    sales_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sales);")).fetchall()]
    if "unit_cost" not in sales_cols:
        conn.execute(text("ALTER TABLE sales ADD COLUMN unit_cost NUMERIC(12, 2) DEFAULT 0;"))
    if "cogs_total" not in sales_cols:
        conn.execute(text("ALTER TABLE sales ADD COLUMN cogs_total NUMERIC(12, 2) DEFAULT 0;"))

    mov_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(inventory_movements);")).fetchall()]
    if "unit_cost" not in mov_cols:
        conn.execute(text("ALTER TABLE inventory_movements ADD COLUMN unit_cost NUMERIC(12, 2) DEFAULT 0;"))

    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS ix_operating_expenses_date ON operating_expenses(expense_date);",
        "CREATE INDEX IF NOT EXISTS ix_operating_expenses_category ON operating_expenses(category);",
    ]:
        try:
            conn.execute(text(idx_sql))
        except Exception:
            pass


def _migration_008_expense_and_refund_tables(conn):
    """Add expense vendor/status columns, invoice/sale refund tracking columns, and refunds indexes."""
    exp_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(operating_expenses);")).fetchall()]
    exp_additions = {
        "vendor_name": "VARCHAR(120)",
        "status": "VARCHAR(20) DEFAULT 'paid'",
        "receipt_number": "VARCHAR(80)",
        "updated_at": "DATETIME",
    }
    for col, col_type in exp_additions.items():
        if col not in exp_cols:
            conn.execute(text(f"ALTER TABLE operating_expenses ADD COLUMN {col} {col_type};"))

    inv_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(invoices);")).fetchall()]
    inv_additions = {
        "refunded_amount": "NUMERIC(12, 2) DEFAULT 0",
        "refund_status": "VARCHAR(25) DEFAULT 'none'",
        "cancelled_at": "DATETIME",
        "cancel_reason": "VARCHAR(255)",
    }
    for col, col_type in inv_additions.items():
        if col not in inv_cols:
            conn.execute(text(f"ALTER TABLE invoices ADD COLUMN {col} {col_type};"))

    sales_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sales);")).fetchall()]
    sales_additions = {
        "refunded_qty": "INTEGER DEFAULT 0",
        "refunded_amount": "NUMERIC(12, 2) DEFAULT 0",
        "status": "VARCHAR(20) DEFAULT 'completed'",
    }
    for col, col_type in sales_additions.items():
        if col not in sales_cols:
            conn.execute(text(f"ALTER TABLE sales ADD COLUMN {col} {col_type};"))

    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS ix_operating_expenses_status ON operating_expenses(status);",
        "CREATE INDEX IF NOT EXISTS ix_refunds_refund_number ON refunds(refund_number);",
        "CREATE INDEX IF NOT EXISTS ix_refunds_invoice_number ON refunds(invoice_number);",
    ]:
        try:
            conn.execute(text(idx_sql))
        except Exception:
            pass


def _migration_009_gateway_email_export(conn):
    """Add UPI payment gateway config/transactions and automated invoice email settings/logs."""
    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS ix_upi_transactions_order_ref ON upi_transactions(order_ref);",
        "CREATE INDEX IF NOT EXISTS ix_upi_transactions_invoice_number ON upi_transactions(invoice_number);",
        "CREATE INDEX IF NOT EXISTS ix_upi_transactions_status ON upi_transactions(status);",
        "CREATE INDEX IF NOT EXISTS ix_email_delivery_logs_invoice ON email_delivery_logs(invoice_number);",
        "CREATE INDEX IF NOT EXISTS ix_email_delivery_logs_status ON email_delivery_logs(status);",
    ]:
        try:
            conn.execute(text(idx_sql))
        except Exception:
            pass
    os.makedirs(OUTBOX_DIR, exist_ok=True)


def _migration_010_supplier_payments_and_barcodes(conn):
    """Add indexes for supplier_payments Accounts Payable tracking."""
    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS ix_supplier_payments_supplier_id ON supplier_payments(supplier_id);",
        "CREATE INDEX IF NOT EXISTS ix_supplier_payments_po_id ON supplier_payments(purchase_order_id);",
        "CREATE INDEX IF NOT EXISTS ix_supplier_payments_date ON supplier_payments(payment_date);",
        "CREATE INDEX IF NOT EXISTS ix_supplier_payments_status ON supplier_payments(status);",
    ]:
        try:
            conn.execute(text(idx_sql))
        except Exception:
            pass


def _migration_011_returns_expiry_transfer_audit(conn):
    """Add indexes for Purchase Returns, Expiry Notifications, Inter-Store Transfers, and Advance Audit Logs."""
    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS ix_purchase_returns_sup ON purchase_returns(supplier_id);",
        "CREATE INDEX IF NOT EXISTS ix_purchase_returns_po ON purchase_returns(purchase_order_id);",
        "CREATE INDEX IF NOT EXISTS ix_expiry_notif_logs_status ON expiry_notification_logs(status);",
        "CREATE INDEX IF NOT EXISTS ix_store_stock_store_prod ON store_stock_balances(store_id, product_name);",
        "CREATE INDEX IF NOT EXISTS ix_stock_transfers_status ON stock_transfers(status);",
        "CREATE INDEX IF NOT EXISTS ix_audit_logs_cat_sev ON audit_logs(category, severity);",
    ]:
        try:
            conn.execute(text(idx_sql))
        except Exception:
            pass


def _migration_012_analytics_and_automation(conn):
    """Add indexes for Analytics Automation rules and execution logs."""
    for idx_sql in [
        "CREATE INDEX IF NOT EXISTS ix_automation_rules_code ON automation_rules(rule_code);",
        "CREATE INDEX IF NOT EXISTS ix_automation_runs_rule ON automation_run_logs(rule_code);",
    ]:
        try:
            conn.execute(text(idx_sql))
        except Exception:
            pass


AVAILABLE_MIGRATIONS = [
    (1, "001_core_schema", _migration_001_core_schema),
    (2, "002_sales_gst_columns", _migration_002_sales_gst_columns),
    (3, "003_customer_b2b_fields", _migration_003_customer_b2b_fields),
    (4, "004_product_catalog_fields", _migration_004_product_catalog_fields),
    (5, "005_enterprise_tables", _migration_005_enterprise_tables),
    (6, "006_financial_indexes", _migration_006_financial_indexes),
    (7, "007_pnl_and_expenses", _migration_007_pnl_and_expenses),
    (8, "008_expense_and_refund_tables", _migration_008_expense_and_refund_tables),
    (9, "009_gateway_email_export", _migration_009_gateway_email_export),
    (10, "010_supplier_payments_and_barcodes", _migration_010_supplier_payments_and_barcodes),
    (11, "011_returns_expiry_transfer_audit", _migration_011_returns_expiry_transfer_audit),
    (12, "012_analytics_and_automation", _migration_012_analytics_and_automation),
]


def run_migrations(target_engine=None):
    """
    Executes all unapplied schema migrations in strict version order.
    Ensures the schema_migrations table exists, executes each migration
    within an isolated transaction, and records execution metrics.
    """
    eng = target_engine or engine
    with eng.connect() as conn:
        conn.execute(text(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                version INTEGER UNIQUE NOT NULL,
                name VARCHAR(120) NOT NULL,
                applied_at DATETIME NOT NULL,
                execution_time_ms INTEGER NOT NULL DEFAULT 0
            );
            """
        ))
        conn.commit()

        res = conn.execute(text("SELECT version FROM schema_migrations;")).fetchall()
        applied_versions = {r[0] for r in res}

        applied_now = []
        for version, name, migration_func in AVAILABLE_MIGRATIONS:
            if version not in applied_versions:
                import time
                t0 = time.perf_counter()
                migration_func(conn)
                elapsed_ms = int((time.perf_counter() - t0) * 1000)
                now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
                conn.execute(
                    text(
                        "INSERT INTO schema_migrations (version, name, applied_at, execution_time_ms) VALUES (:v, :n, :a, :t);"
                    ),
                    {"v": version, "n": name, "a": now_str, "t": elapsed_ms}
                )
                conn.commit()
                applied_now.append(version)

        return {
            "success": True,
            "applied_now": applied_now,
            "total_available": len(AVAILABLE_MIGRATIONS),
            "total_applied": len(applied_versions) + len(applied_now),
        }


def get_migration_history():
    """Returns an ordered list of all applied schema migrations."""
    with get_db() as db:
        records = db.query(SchemaMigration).order_by(SchemaMigration.version.asc()).all()
        return [r.to_dict() for r in records]


def get_migration_status():
    """Returns comprehensive migration health and pending status."""
    history = get_migration_history()
    applied_versions = {m["version"] for m in history}
    pending = [
        {"version": v, "name": n}
        for v, n, _ in AVAILABLE_MIGRATIONS
        if v not in applied_versions
    ]
    latest = max([m["version"] for m in history], default=0)
    return {
        "current_version": latest,
        "total_migrations": len(AVAILABLE_MIGRATIONS),
        "applied_count": len(history),
        "pending_count": len(pending),
        "pending": pending,
        "history": history,
        "is_up_to_date": len(pending) == 0,
    }


# ── Initialization & Migration ───────────────────────────────────────
def init_db():
    """
    Ensure the data/ folder exists, create all SQLite tables,
    execute all versioned migrations, and migrate CSV data if present.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(OUTBOX_DIR, exist_ok=True)
    Base.metadata.create_all(bind=engine)
    run_migrations(engine)

    with get_db() as db:
        # Check products table
        product_count = db.query(Product).count()
        if product_count == 0:
            migrated = False
            if os.path.exists(PRODUCTS_CSV):
                try:
                    with open(PRODUCTS_CSV, "r", newline="", encoding="utf-8") as f:
                        reader = csv.DictReader(f)
                        for row in reader:
                            name = (row.get("name") or "").strip().lower()
                            if not name:
                                continue
                            price = float(row.get("price", 0.0))
                            stock = int(row.get("stock", 0))
                            category = (row.get("category") or "General").strip()
                            db.add(Product(name=name, price=price, stock=stock, category=category))
                    db.flush()
                    migrated = True
                except Exception as e:
                    print(f"Warning: Failed migrating products from CSV: {e}")

            if not migrated or db.query(Product).count() == 0:
                for item in DEFAULT_PRODUCTS:
                    db.add(Product(
                        name=item["name"],
                        price=float(item["price"]),
                        stock=int(item["stock"]),
                        category=item.get("category", "General")
                    ))

        # Seed default multi-store locations & expiry notification rule if absent
        if db.query(StoreLocation).count() == 0:
            db.add(StoreLocation(code="MAIN-STR", name="Main Flagship Store", location_type="primary_store", address="Bengaluru Central", manager_name="Store Admin", is_primary=1, is_active=1))
            db.add(StoreLocation(code="BR-NORTH", name="North Express Branch", location_type="branch_store", address="Hebbal Annex", manager_name="Branch Lead", is_primary=0, is_active=1))
            db.add(StoreLocation(code="WH-HUB", name="Central Cold-Chain Warehouse", location_type="warehouse", address="Peenya Logistics Park", manager_name="Warehouse Ops", is_primary=0, is_active=1))
        if db.query(ExpiryNotificationRule).count() == 0:
            db.add(ExpiryNotificationRule())
        _ensure_automation_rules(db)

        # Check sales table
        sales_count = db.query(Sale).count()
        if sales_count == 0 and os.path.exists(SALES_CSV):
            try:
                with open(SALES_CSV, "r", newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    for row in reader:
                        item_name = (row.get("item_name") or "").strip().lower()
                        if not item_name:
                            continue
                        session_id = row.get("session_id", "")
                        qty = int(row.get("qty", 1))
                        unit_price = float(row.get("unit_price", 0.0))
                        total = float(row.get("total", qty * unit_price))
                        sold_at = row.get("sold_at") or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        payment_method = row.get("payment_method") or "Cash"
                        tender_amount = float(row.get("tender_amount") or total)
                        change_due = float(row.get("change_due") or 0.0)

                        db.add(Sale(
                            session_id=session_id,
                            item_name=item_name,
                            qty=qty,
                            unit_price=unit_price,
                            total=total,
                            sold_at=sold_at,
                            payment_method=payment_method,
                            tender_amount=tender_amount,
                            change_due=change_due
                        ))
            except Exception as e:
                print(f"Warning: Failed migrating sales from CSV: {e}")

        # Seed demo customer if empty
        if db.query(Customer).count() == 0:
            demo_cust = Customer(
                name="Demo Shopper",
                email="customer@gmail.com",
                password_hash=generate_password_hash("customer123"),
                phone="9876543210",
                address="123 Market Street"
            )
            db.add(demo_cust)

        # Seed default Admin and Cashier accounts if empty
        if db.query(StaffUser).count() == 0:
            admin_user = StaffUser(
                username="admin",
                email="admin@gmail.com",
                password_hash=generate_password_hash("123456"),
                role="admin",
                name="Store Administrator",
                is_active=1
            )
            cashier_user = StaffUser(
                username="cashier",
                email="cashier@store.io",
                password_hash=generate_password_hash("123456"),
                role="cashier",
                name="Lane 04 Cashier",
                is_active=1
            )
            db.add(admin_user)
            db.add(cashier_user)

        # Seed default GST configuration if empty
        if db.query(GSTConfig).count() == 0:
            db.add(GSTConfig(
                store_name="Apna Grocery Mart",
                store_address="123 Market Road, Sector 4, Indiranagar, Bengaluru, Karnataka 560038",
                store_gstin="29AABCU9603R1ZM",
                store_state="Karnataka",
                store_state_code="29",
                store_phone="+91 98765 43210",
                store_email="billing@apnagrocery.com",
                is_gst_enabled=1,
                tax_mode="inclusive",
                invoice_prefix="INV-",
                next_invoice_number=1,
                default_gst_rate=5.0
            ))

        # Assign durable identifiers and GST defaults to legacy products.
        for product in db.query(Product).all():
            if not product.sku:
                product.sku = f"GP-{product.id:05d}"
            if not product.barcode:
                product.barcode = generate_ean13(product.id)
            if not product.hsn_code:
                cat = (product.category or "").lower()
                if "clean" in cat or "soap" in cat or "detergent" in cat:
                    product.hsn_code = "3401"
                    product.gst_rate = 18.0
                elif "beverage" in cat:
                    product.hsn_code = "2202"
                    product.gst_rate = 18.0
                elif "oil" in cat:
                    product.hsn_code = "1509"
                    product.gst_rate = 5.0
                elif "dairy" in cat:
                    product.hsn_code = "0401"
                    product.gst_rate = 5.0
                elif "flour" in cat:
                    product.hsn_code = "1101"
                    product.gst_rate = 5.0
                else:
                    product.hsn_code = "1006"
                    product.gst_rate = 5.0


# ── Product API ───────────────────────────────────────────────────────
def get_all_products():
    """Return list of all product dicts sorted by ID."""
    with get_db() as db:
        products = db.query(Product).filter(Product.is_active == 1).order_by(Product.id.asc()).all()
        return [p.to_dict() for p in products]


def get_product(name):
    """Return one product dict by name, or None."""
    if not name:
        return None
    clean_name = str(name).lower().strip()
    with get_db() as db:
        p = db.query(Product).filter(Product.name == clean_name).first()
        return p.to_dict() if p else None


def update_stock(name, new_qty, reason="Manual stock adjustment", reference=""):
    """Set the stock of a product. Returns True on success, False if not found."""
    if not name:
        return False
    clean_name = str(name).lower().strip()
    with get_db() as db:
        p = db.query(Product).filter(Product.name == clean_name).first()
        if p:
            target = int(new_qty)
            if target < 0:
                return False
            delta = target - p.stock
            p.stock = target
            p.updated_at = datetime.now(timezone.utc)
            if delta:
                db.add(InventoryMovement(product_name=clean_name, quantity_delta=delta,
                       quantity_after=target, movement_type="adjustment", reason=reason, reference=reference))
            return True
        return False


def add_product(name, price, qty, category="General"):
    """Add a new product or update an existing one."""
    if not name:
        return
    clean_name = str(name).lower().strip()
    clean_cat = (category or "General").strip()
    with get_db() as db:
        p = db.query(Product).filter(Product.name == clean_name).first()
        if p:
            p.price = float(price)
            p.stock = int(qty)
            p.category = clean_cat
            p.updated_at = datetime.now(timezone.utc)
        else:
            new_p = Product(
                name=clean_name,
                price=float(price),
                stock=int(qty),
                category=clean_cat
            )
            db.add(new_p)


def create_product(name, price, stock, category="General", sku=None, barcode=None,
                   purchase_cost=0, min_stock=3, expiry_date=None, image_url=None, batch_number=None,
                   hsn_code=None, gst_rate=None):
    """
    Explicitly create a new product.
    Returns error if the product name already exists or inputs are invalid.
    """
    clean_name = str(name or "").lower().strip()
    if not clean_name:
        return {"success": False, "message": "Product name is required."}
    try:
        price_val = float(price)
        stock_val = int(stock)
    except (ValueError, TypeError):
        return {"success": False, "message": "Valid price and stock quantity are required."}

    if price_val <= 0:
        return {"success": False, "message": "Price must be greater than zero."}
    if stock_val < 0:
        return {"success": False, "message": "Stock cannot be negative."}

    clean_cat = str(category or "General").strip() or "General"
    cat_lower = clean_cat.lower()
    hsn_clean = str(hsn_code).strip() if hsn_code else None
    if not hsn_clean:
        if "clean" in cat_lower or "soap" in cat_lower or "detergent" in cat_lower:
            hsn_clean = "3401"
        elif "beverage" in cat_lower:
            hsn_clean = "2202"
        elif "oil" in cat_lower:
            hsn_clean = "1509"
        elif "dairy" in cat_lower:
            hsn_clean = "0401"
        elif "flour" in cat_lower:
            hsn_clean = "1101"
        else:
            hsn_clean = "1006"

    gst_rate_val = 5.0
    if gst_rate is not None:
        try:
            gst_rate_val = float(gst_rate)
        except (ValueError, TypeError):
            gst_rate_val = 5.0
    else:
        if "clean" in cat_lower or "beverage" in cat_lower:
            gst_rate_val = 18.0
        else:
            gst_rate_val = 5.0

    sku_clean = str(sku or "").strip().upper()
    barcode_clean = str(barcode or "").strip()
    try:
        cost_val, min_stock_val = float(purchase_cost or 0), int(min_stock or 0)
    except (ValueError, TypeError):
        return {"success": False, "message": "Purchase cost and minimum stock must be valid."}
    if cost_val < 0 or min_stock_val < 0:
        return {"success": False, "message": "Purchase cost and minimum stock cannot be negative."}

    exp_clean = str(expiry_date).strip() if expiry_date else None
    if exp_clean:
        try:
            datetime.strptime(exp_clean, "%Y-%m-%d")
        except ValueError:
            return {"success": False, "message": "Expiry date must be in YYYY-MM-DD format."}

    batch_clean = str(batch_number).strip() if batch_number else None

    with get_db() as db:
        existing = db.query(Product).filter(Product.name == clean_name).first()
        if existing:
            return {"success": False, "message": f"Product '{clean_name.capitalize()}' already exists."}
        if sku_clean and db.query(Product).filter(Product.sku == sku_clean).first():
            return {"success": False, "message": "That SKU is already assigned to another product."}
        if barcode_clean and db.query(Product).filter(Product.barcode == barcode_clean).first():
            return {"success": False, "message": "That barcode is already assigned to another product."}

        prod = Product(
            name=clean_name,
            price=price_val,
            stock=stock_val,
            category=clean_cat, sku=sku_clean or None, barcode=barcode_clean or None,
            purchase_cost=cost_val, min_stock=min_stock_val, expiry_date=exp_clean or None,
            batch_number=batch_clean or None,
            hsn_code=hsn_clean,
            gst_rate=gst_rate_val,
            image_url=image_url or None
        )
        db.add(prod)
        db.flush()
        if not prod.sku:
            prod.sku = f"GP-{prod.id:05d}"
        if not prod.barcode:
            prod.barcode = generate_ean13(prod.id)
        if stock_val:
            db.add(InventoryMovement(product_name=clean_name, quantity_delta=stock_val,
                   quantity_after=stock_val, movement_type="opening", reason="Initial product stock"))
            b_num = batch_clean or f"INIT-{datetime.now().strftime('%y%m%d%H%M')}"
            db.add(ProductBatch(
                product_name=clean_name,
                batch_number=b_num,
                quantity=stock_val,
                initial_quantity=stock_val,
                purchase_cost=cost_val,
                expiry_date=exp_clean or None,
                status="active",
                notes="Initial opening inventory batch"
            ))
            prod.batch_number = b_num
        return {"success": True, "product": prod.to_dict(), "message": f"'{clean_name.capitalize()}' created successfully!"}


def get_product_by_code(code):
    """Find an active product by EAN/UPC barcode, SKU, or exact product name."""
    clean_code = str(code or "").strip()
    if not clean_code:
        return None
    with get_db() as db:
        product = db.query(Product).filter(
            Product.is_active == 1,
            (Product.barcode == clean_code) | (func.lower(Product.sku) == clean_code.lower()) |
            (func.lower(Product.name) == clean_code.lower())
        ).first()
        return product.to_dict() if product else None


def update_product(name, new_name=None, price=None, stock=None, category=None, **metadata):
    """
    Update details (name, price, stock, category) of an existing product.
    """
    clean_name = str(name or "").lower().strip()
    if not clean_name:
        return {"success": False, "message": "Product name is required."}

    with get_db() as db:
        prod = db.query(Product).filter(Product.name == clean_name).first()
        if not prod:
            return {"success": False, "message": f"Product '{clean_name.capitalize()}' not found."}

        # Rename check if new_name provided
        if new_name is not None:
            clean_new_name = str(new_name).lower().strip()
            if clean_new_name and clean_new_name != clean_name:
                conflict = db.query(Product).filter(Product.name == clean_new_name).first()
                if conflict:
                    return {"success": False, "message": f"A product named '{clean_new_name.capitalize()}' already exists."}
                prod.name = clean_new_name
                # Update any associated cart items
                db.query(CartItem).filter(CartItem.item_name == clean_name).update(
                    {CartItem.item_name: clean_new_name}, synchronize_session=False
                )

        if price is not None:
            try:
                p_val = float(price)
                if p_val <= 0:
                    return {"success": False, "message": "Price must be greater than zero."}
                prod.price = p_val
            except (ValueError, TypeError):
                return {"success": False, "message": "Invalid price value."}

        if stock is not None:
            try:
                s_val = int(stock)
                if s_val < 0:
                    return {"success": False, "message": "Stock cannot be negative."}
                delta = s_val - prod.stock
                prod.stock = s_val
                if delta:
                    db.add(InventoryMovement(product_name=prod.name, quantity_delta=delta,
                           quantity_after=s_val, movement_type="adjustment", reason="Product edit"))
            except (ValueError, TypeError):
                return {"success": False, "message": "Invalid stock value."}

        if category is not None:
            prod.category = str(category).strip() or "General"

        for field in ("sku", "barcode", "batch_number", "image_url", "hsn_code"):
            if field in metadata and metadata[field] is not None:
                value = str(metadata[field]).strip() or None
                if field in ("sku", "barcode") and value:
                    conflict = db.query(Product).filter(getattr(Product, field) == value, Product.id != prod.id).first()
                    if conflict:
                        return {"success": False, "message": f"That {field} is already assigned to another product."}
                setattr(prod, field, value)
        if "gst_rate" in metadata and metadata["gst_rate"] is not None:
            try:
                g_val = float(metadata["gst_rate"])
                if 0 <= g_val <= 40:
                    prod.gst_rate = g_val
            except (ValueError, TypeError):
                pass
        if "expiry_date" in metadata and metadata["expiry_date"] is not None:
            exp_val = str(metadata["expiry_date"]).strip() or None
            if exp_val:
                try:
                    datetime.strptime(exp_val, "%Y-%m-%d")
                except ValueError:
                    return {"success": False, "message": "Expiry date must be in YYYY-MM-DD format."}
            prod.expiry_date = exp_val
        for field in ("purchase_cost", "min_stock"):
            if field in metadata and metadata[field] is not None:
                try:
                    value = float(metadata[field]) if field == "purchase_cost" else int(metadata[field])
                except (ValueError, TypeError):
                    return {"success": False, "message": f"Invalid {field.replace('_', ' ')}."}
                if value < 0:
                    return {"success": False, "message": f"{field.replace('_', ' ').capitalize()} cannot be negative."}
                setattr(prod, field, value)

        prod.updated_at = datetime.now(timezone.utc)
        return {"success": True, "product": prod.to_dict(), "message": "Product updated successfully."}


def delete_product(name):
    """
    Delete a product and its active cart reservations.
    """
    clean_name = str(name or "").lower().strip()
    if not clean_name:
        return {"success": False, "message": "Product name is required."}

    with get_db() as db:
        prod = db.query(Product).filter(Product.name == clean_name).first()
        if not prod:
            return {"success": False, "message": f"Product '{clean_name.capitalize()}' not found."}

        # Clean up any active cart items for this product
        db.query(CartItem).filter(CartItem.item_name == clean_name).delete(synchronize_session=False)

        db.delete(prod)
        return {"success": True, "message": f"Product '{clean_name.capitalize()}' deleted successfully."}


# ── Sales API ─────────────────────────────────────────────────────────
def record_sale(
    session_id,
    item_name,
    qty,
    unit_price,
    payment_method="Cash",
    tender_amount=0.0,
    change_due=0.0,
    customer_id=None,
    customer_name=None,
    unit_cost=None,
):
    """Insert one sale record with tender reconciliation and COGS tracking into SQLite."""
    sold_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    qty_int = int(qty)
    price_dec = to_decimal(unit_price)
    total_dec = (Decimal(qty_int) * price_dec).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
    clean_item = str(item_name).lower().strip()

    with get_db() as db:
        if unit_cost is None:
            prod = db.query(Product).filter(Product.name == clean_item).first()
            cost_dec = to_decimal(prod.purchase_cost) if prod else Decimal("0.00")
        else:
            cost_dec = to_decimal(unit_cost)
        cogs_dec = (Decimal(qty_int) * cost_dec).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

        sale = Sale(
            session_id=session_id,
            customer_id=int(customer_id) if customer_id else None,
            customer_name=str(customer_name).strip() if customer_name else None,
            item_name=clean_item,
            qty=qty_int,
            unit_price=price_dec,
            total=total_dec,
            unit_cost=cost_dec,
            cogs_total=cogs_dec,
            sold_at=sold_at,
            payment_method=payment_method or "Cash",
            tender_amount=to_decimal(tender_amount),
            change_due=to_decimal(change_due),
        )
        db.add(sale)


def get_sales_history(limit=50):
    """Return the last `limit` sales rows as list of dicts (newest first)."""
    with get_db() as db:
        sales = db.query(Sale).order_by(desc(Sale.id)).limit(limit).all()
        return [s.to_dict() for s in sales]


def get_z_report(target_date=None):
    """
    Generate an End-of-Day (EOD) Z-Report summary for the specified date (YYYY-MM-DD).
    Defaults to today's date if target_date is None.
    """
    if not target_date:
        target_date = datetime.now().strftime("%Y-%m-%d")

    with get_db() as db:
        sales_models = db.query(Sale).filter(Sale.sold_at.like(f"{target_date}%")).all()
        prod_map = {p.name: p for p in db.query(Product).all()}
        sales = []
        for s_m in sales_models:
            fin = _extract_sale_financials(s_m, prod_map.get(s_m.item_name))
            if fin["qty"] <= 0:
                continue
            d = s_m.to_dict()
            d["qty"] = fin["qty"]
            d["total"] = float(fin["gross"])
            sales.append(d)

    total_items_sold = sum(int(s.get("qty", 1)) for s in sales)
    net_sales = sum(float(s.get("total", 0.0)) for s in sales)
    tax_rate = int(os.environ.get("GST_RATE_BPS", "0")) / 10000
    tax_collected = round(net_sales * tax_rate, 2)
    gross_total = round(net_sales + tax_collected, 2)

    # Unique transactions (by session_id)
    unique_sessions = set(s.get("session_id") for s in sales if s.get("session_id"))
    transaction_count = len(unique_sessions) if unique_sessions else (1 if sales else 0)

    # Breakdown by payment method
    by_payment = {"Cash": 0.0, "UPI": 0.0, "Card": 0.0}
    for s in sales:
        method = s.get("payment_method") or "Cash"
        if method not in by_payment:
            by_payment[method] = 0.0
        by_payment[method] += float(s.get("total", 0.0))

    # Top selling products
    product_counts = {}
    product_revenue = {}
    for s in sales:
        item = s.get("item_name", "Unknown")
        qty = int(s.get("qty", 1))
        tot = float(s.get("total", 0.0))
        product_counts[item] = product_counts.get(item, 0) + qty
        product_revenue[item] = product_revenue.get(item, 0.0) + tot

    top_products = []
    for item in sorted(product_counts, key=product_counts.get, reverse=True)[:5]:
        top_products.append({
            "name": item,
            "qty": product_counts[item],
            "revenue": round(product_revenue[item] * (1 + tax_rate), 2)
        })

    return {
        "date": target_date,
        "lane": "Lane 04",
        "cashier": "Lane 04 Terminal",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "transaction_count": transaction_count,
        "total_items_sold": total_items_sold,
        "net_sales": round(net_sales, 2),
        "tax_rate": f"{tax_rate * 100:g}%",
        "tax_collected": tax_collected,
        "gross_total": gross_total,
        "payment_breakdown": {
            "Cash": round(by_payment.get("Cash", 0.0) * (1 + tax_rate), 2),
            "UPI": round(by_payment.get("UPI", 0.0) * (1 + tax_rate), 2),
            "Card": round(by_payment.get("Card", 0.0) * (1 + tax_rate), 2),
        },
        "top_products": top_products
    }


# ── Customer Authentication & Management API ──────────────────────────
def register_customer(name, email, password, phone="", address=""):
    """Register a new customer with a securely hashed password."""
    name_clean = str(name or "").strip()
    email_clean = str(email or "").strip().lower()
    pass_clean = str(password or "").strip()

    if not name_clean:
        return {"success": False, "message": "Customer name is required."}
    if not email_clean or "@" not in email_clean or "." not in email_clean:
        return {"success": False, "message": "A valid email address is required."}
    if len(pass_clean) < 4:
        return {"success": False, "message": "Password must be at least 4 characters long."}

    with get_db() as db:
        existing = db.query(Customer).filter(Customer.email == email_clean).first()
        if existing:
            return {"success": False, "message": f"An account with email '{email_clean}' already exists."}

        new_customer = Customer(
            name=name_clean,
            email=email_clean,
            password_hash=generate_password_hash(pass_clean),
            phone=str(phone or "").strip(),
            address=str(address or "").strip()
        )
        db.add(new_customer)
        db.flush()
        return {"success": True, "customer": new_customer.to_dict(), "message": "Account created successfully!"}


def authenticate_customer(email, password):
    """Verify customer credentials. Returns customer dict on success, None on failure."""
    email_clean = str(email or "").strip().lower()
    pass_clean = str(password or "").strip()
    if not email_clean or not pass_clean:
        return None

    with get_db() as db:
        cust = db.query(Customer).filter(Customer.email == email_clean).first()
        if cust and check_password_hash(cust.password_hash, pass_clean):
            return cust.to_dict()
    return None


def get_customer_by_id(customer_id):
    """Retrieve customer by ID."""
    if not customer_id:
        return None
    with get_db() as db:
        cust = db.query(Customer).filter(Customer.id == int(customer_id)).first()
        return cust.to_dict() if cust else None


def get_customer_by_email(email):
    """Retrieve customer by email."""
    if not email:
        return None
    email_clean = str(email).strip().lower()
    with get_db() as db:
        cust = db.query(Customer).filter(Customer.email == email_clean).first()
        return cust.to_dict() if cust else None


def get_customer_orders(customer_id=None, customer_name=None, limit=50):
    """Retrieve orders placed by a specific customer."""
    with get_db() as db:
        query = db.query(Sale)
        if customer_id:
            query = query.filter(Sale.customer_id == int(customer_id))
        elif customer_name:
            query = query.filter(Sale.customer_name == str(customer_name).strip())
        sales = query.order_by(desc(Sale.id)).limit(limit).all()
        return [s.to_dict() for s in sales]


# ── Staff (Admin & Cashier) Authentication API ───────────────────────
def authenticate_staff(identifier, password):
    """
    Authenticate an Admin or Cashier staff member using either their email or username.
    Verifies passwords securely against salted cryptographic hashes.
    """
    id_clean = str(identifier or "").strip().lower()
    pass_clean = str(password or "").strip()
    if not id_clean or not pass_clean:
        return None

    with get_db() as db:
        staff = db.query(StaffUser).filter(
            ((StaffUser.email == id_clean) | (StaffUser.username == id_clean)),
            StaffUser.is_active == 1
        ).first()

        if staff and check_password_hash(staff.password_hash, pass_clean):
            staff.last_login = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return staff.to_dict()
    return None


def create_staff_user(username, email, password, role="cashier", name=""):
    """Create a new staff user (Admin or Cashier)."""
    uname_clean = str(username or "").strip().lower()
    email_clean = str(email or "").strip().lower()
    pass_clean = str(password or "").strip()
    role_clean = str(role or "cashier").strip().lower()

    if role_clean not in ["admin", "cashier"]:
        return {"success": False, "message": "Role must be 'admin' or 'cashier'."}
    if not uname_clean or len(uname_clean) < 3:
        return {"success": False, "message": "Username must be at least 3 characters."}
    if not email_clean or "@" not in email_clean:
        return {"success": False, "message": "A valid email is required."}
    if len(pass_clean) < 6:
        return {"success": False, "message": "Password must be at least 6 characters."}

    with get_db() as db:
        existing = db.query(StaffUser).filter(
            (StaffUser.username == uname_clean) | (StaffUser.email == email_clean)
        ).first()
        if existing:
            return {"success": False, "message": "A user with this username or email already exists."}

        new_staff = StaffUser(
            username=uname_clean,
            email=email_clean,
            password_hash=generate_password_hash(pass_clean),
            role=role_clean,
            name=name.strip() or uname_clean.capitalize(),
            is_active=1
        )
        db.add(new_staff)
        db.flush()
        return {"success": True, "user": new_staff.to_dict(), "message": f"{role_clean.capitalize()} created successfully!"}


def change_staff_password(user_id, old_password, new_password):
    """Securely change staff user password."""
    if not user_id or not old_password or not new_password:
        return {"success": False, "message": "All password fields are required."}
    if len(str(new_password).strip()) < 6:
        return {"success": False, "message": "New password must be at least 6 characters."}

    with get_db() as db:
        staff = db.query(StaffUser).filter(StaffUser.id == int(user_id)).first()
        if not staff or not check_password_hash(staff.password_hash, str(old_password).strip()):
            return {"success": False, "message": "Current password incorrect."}

        staff.password_hash = generate_password_hash(str(new_password).strip())
        return {"success": True, "message": "Password updated successfully."}


def get_staff_user_by_id(user_id):
    """Retrieve staff user by ID."""
    if not user_id:
        return None
    with get_db() as db:
        staff = db.query(StaffUser).filter(StaffUser.id == int(user_id)).first()
        return staff.to_dict() if staff else None


def get_all_staff_users():
    """List all staff users."""
    with get_db() as db:
        users = db.query(StaffUser).order_by(StaffUser.id.asc()).all()
        return [u.to_dict() for u in users]


# ── Persistent Shopping Cart Operations ─────────────────────────────
def get_cart_db(session_id=None, customer_id=None):
    """
    Retrieve shopping cart contents as a {item_name: qty} dictionary.
    Prioritizes customer_id when logged in; falls back to session_id for guest users.
    """
    with get_db() as db:
        items = []
        if customer_id:
            items = db.query(CartItem).filter(CartItem.customer_id == int(customer_id)).all()
            if not items and session_id:
                items = db.query(CartItem).filter(
                    CartItem.session_id == str(session_id),
                    CartItem.customer_id.is_(None)
                ).all()
        elif session_id:
            items = db.query(CartItem).filter(
                CartItem.session_id == str(session_id),
                CartItem.customer_id.is_(None)
            ).all()

        cart = {}
        for it in items:
            cart[it.item_name] = cart.get(it.item_name, 0) + it.qty
        return cart


def add_to_cart_db(session_id, item_name, qty, customer_id=None):
    """Add or increment item quantity in persistent cart."""
    item_clean = str(item_name).lower().strip()
    qty = int(qty)
    if qty <= 0:
        return False

    with get_db() as db:
        query = db.query(CartItem).filter(CartItem.item_name == item_clean)
        if customer_id:
            cart_row = query.filter(CartItem.customer_id == int(customer_id)).first()
        else:
            cart_row = query.filter(
                CartItem.session_id == str(session_id),
                CartItem.customer_id.is_(None)
            ).first()

        if cart_row:
            cart_row.qty += qty
            cart_row.updated_at = datetime.now(timezone.utc)
        else:
            cart_row = CartItem(
                session_id=str(session_id) if session_id else None,
                customer_id=int(customer_id) if customer_id else None,
                item_name=item_clean,
                qty=qty,
            )
            db.add(cart_row)
        return True


def remove_from_cart_db(session_id, item_name, qty, customer_id=None):
    """Remove or decrement item quantity in persistent cart."""
    item_clean = str(item_name).lower().strip()
    qty = int(qty)
    if qty <= 0:
        return False

    with get_db() as db:
        query = db.query(CartItem).filter(CartItem.item_name == item_clean)
        if customer_id:
            cart_row = query.filter(CartItem.customer_id == int(customer_id)).first()
        else:
            cart_row = query.filter(
                CartItem.session_id == str(session_id),
                CartItem.customer_id.is_(None)
            ).first()

        if not cart_row:
            return False

        if qty >= cart_row.qty:
            db.delete(cart_row)
        else:
            cart_row.qty -= qty
            cart_row.updated_at = datetime.now(timezone.utc)
        return True


def clear_cart_db(session_id=None, customer_id=None):
    """Clear all items in persistent cart for session or customer."""
    with get_db() as db:
        query = db.query(CartItem)
        if customer_id:
            query.filter(CartItem.customer_id == int(customer_id)).delete(synchronize_session=False)
        if session_id:
            query.filter(
                CartItem.session_id == str(session_id),
                CartItem.customer_id.is_(None)
            ).delete(synchronize_session=False)
        return True


def merge_cart_on_login(session_id, customer_id):
    """Merge guest cart items into customer's persistent cart upon login or registration."""
    if not session_id or not customer_id:
        return
    with get_db() as db:
        guest_items = db.query(CartItem).filter(
            CartItem.session_id == str(session_id),
            CartItem.customer_id.is_(None)
        ).all()
        if not guest_items:
            return

        for g_item in guest_items:
            cust_item = db.query(CartItem).filter(
                CartItem.customer_id == int(customer_id),
                CartItem.item_name == g_item.item_name
            ).first()
            if cust_item:
                cust_item.qty += g_item.qty
                cust_item.updated_at = datetime.now(timezone.utc)
                db.delete(g_item)
            else:
                g_item.customer_id = int(customer_id)
                g_item.updated_at = datetime.now(timezone.utc)


# ── Transaction-Safe Inventory & Cart Operations ────────────────────
def reserve_stock_and_add_to_cart(session_id, item_name, qty, customer_id=None):
    """
    Add to a cart without changing inventory. Stock is checked both here and
    again under a checkout transaction; only a completed sale decrements stock.
    """
    clean_name = str(item_name or "").lower().strip()
    try:
        qty_int = int(qty)
    except (ValueError, TypeError):
        return {"success": False, "message": "Invalid quantity.", "status": 400}

    if qty_int <= 0:
        return {"success": False, "message": "Quantity must be > 0.", "status": 400}

    with get_db() as db:
        prod = db.query(Product).filter(Product.name == clean_name).with_for_update().first()
        if not prod:
            return {"success": False, "message": f"'{clean_name.capitalize()}' is not available.", "status": 404}
        if prod.expiry_date:
            try:
                exp_d = datetime.strptime(str(prod.expiry_date).strip(), "%Y-%m-%d").date()
                if exp_d < date.today():
                    return {"success": False, "message": f"Cannot add expired product '{clean_name.capitalize()}' (Expired on {prod.expiry_date}).", "status": 400}
            except Exception:
                pass
        existing_qty = 0
        query = db.query(CartItem).filter(CartItem.item_name == clean_name)
        if customer_id:
            cart_row = query.filter(CartItem.customer_id == int(customer_id)).first()
        else:
            cart_row = query.filter(CartItem.session_id == str(session_id), CartItem.customer_id.is_(None)).first()
        existing_qty = cart_row.qty if cart_row else 0
        if qty_int + existing_qty > prod.stock:
            return {"success": False, "message": f"Only {prod.stock} units in stock.", "status": 400}

        if cart_row:
            cart_row.qty += qty_int
            cart_row.updated_at = datetime.now(timezone.utc)
        else:
            cart_row = CartItem(
                session_id=str(session_id) if session_id else None,
                customer_id=int(customer_id) if customer_id else None,
                item_name=clean_name,
                qty=qty_int,
            )
            db.add(cart_row)

        return {
            "success": True,
            "message": f"Added {qty_int}x {clean_name.capitalize()} to cart!",
            "available_stock": prod.stock,
            "status": 200
        }


def release_stock_and_remove_from_cart(session_id, item_name, qty, customer_id=None):
    """
    Remove/decrement a cart line. Inventory was never reserved by the cart.
    """
    clean_name = str(item_name or "").lower().strip()
    try:
        qty_int = int(qty)
    except (ValueError, TypeError):
        return {"success": False, "message": "Invalid quantity.", "status": 400}

    with get_db() as db:
        query = db.query(CartItem).filter(CartItem.item_name == clean_name)
        if customer_id:
            cart_row = query.filter(CartItem.customer_id == int(customer_id)).first()
        else:
            cart_row = query.filter(
                CartItem.session_id == str(session_id),
                CartItem.customer_id.is_(None)
            ).first()

        if not cart_row:
            return {"success": False, "message": f"'{clean_name.capitalize()}' not in cart.", "status": 404}
        if qty_int <= 0 or qty_int > cart_row.qty:
            return {"success": False, "message": f"You only have {cart_row.qty} in cart.", "status": 400}

        # Update cart
        if qty_int >= cart_row.qty:
            db.delete(cart_row)
        else:
            cart_row.qty -= qty_int
            cart_row.updated_at = datetime.now(timezone.utc)

        return {
            "success": True,
            "message": f"Removed {qty_int}x {clean_name.capitalize()} from cart.",
            "status": 200
        }


def release_stock_and_clear_cart(session_id=None, customer_id=None):
    """
    Clears a cart; no inventory restoration is needed because carts are not
    reservations.
    """
    with get_db() as db:
        query = db.query(CartItem)
        if customer_id:
            items = query.filter(CartItem.customer_id == int(customer_id)).all()
        elif session_id:
            items = query.filter(
                CartItem.session_id == str(session_id),
                CartItem.customer_id.is_(None)
            ).all()
        else:
            items = []

        for it in items:
            db.delete(it)

        return {"success": True, "message": "Cart cleared."}


def atomic_checkout(session_id, payment_method="Cash", tender_amount=0.0,
                    customer_id=None, customer_name=None, customer_email=None,
                    customer_gstin=None, customer_address=None, customer_state=None,
                    customer_state_code=None, company_name=None,
                    upi_order_ref=None, utr_number=None):
    """
    Executes checkout as a single atomic ACID transaction:
    1. Validates and locks all cart items
    2. Depletes stock in FEFO / FIFO lot order
    3. Calculates line-item GST, HSN code allocation, and CGST/SGST/IGST breakdown
    4. Generates an official sequential GST Tax Invoice (B2B or B2C)
    5. Persists each sale line and invoice into the relational database
    6. Clears active cart lines
    All within a SINGLE transaction. Any failure triggers full rollback.
    """
    with get_db() as db:
        query = db.query(CartItem)
        if customer_id:
            cart_rows = query.filter(CartItem.customer_id == int(customer_id)).all()
            if not cart_rows and session_id:
                cart_rows = db.query(CartItem).filter(
                    CartItem.session_id == str(session_id),
                    CartItem.customer_id.is_(None)
                ).all()
        elif session_id:
            cart_rows = query.filter(
                CartItem.session_id == str(session_id),
                CartItem.customer_id.is_(None)
            ).all()
        else:
            cart_rows = []

        if not cart_rows:
            return {"success": False, "message": "Your cart is empty!", "status": 400}

        # Retrieve store GST configuration
        gst_config = db.query(GSTConfig).first()
        if not gst_config:
            gst_config = GSTConfig()
            db.add(gst_config)
            db.flush()

        # Retrieve registered customer details if available
        if customer_id:
            cust_obj = db.query(Customer).filter(Customer.id == int(customer_id)).first()
            if cust_obj:
                customer_name = customer_name or cust_obj.name
                customer_email = customer_email or cust_obj.email
                customer_gstin = customer_gstin or cust_obj.gstin
                customer_address = customer_address or cust_obj.address or cust_obj.billing_address
                customer_state_code = customer_state_code or cust_obj.state_code
                company_name = company_name or cust_obj.company_name

        clean_gstin = str(customer_gstin or "").strip().upper()
        is_b2b = bool(clean_gstin)
        invoice_type = "B2B_TAX_INVOICE" if is_b2b else "B2C_RETAIL_INVOICE"
        store_state_code = str(gst_config.store_state_code or "29").strip()
        cust_state_code = str(customer_state_code or "").strip()
        is_inter_state = bool(cust_state_code and cust_state_code != store_state_code)
        pos = f"{cust_state_code} - {customer_state or 'Inter-State'}" if is_inter_state else f"{store_state_code} - {gst_config.store_state}"

        # Lock every product and validate stock at the last responsible moment.
        receipt = []
        for it in cart_rows:
            prod = db.query(Product).filter(Product.name == it.item_name).with_for_update().first()
            if not prod or not prod.is_active:
                return {"success": False, "message": f"'{it.item_name}' is no longer available.", "status": 400}
            if prod.expiry_date:
                try:
                    exp_d = datetime.strptime(str(prod.expiry_date).strip(), "%Y-%m-%d").date()
                    if exp_d < date.today():
                        return {"success": False, "message": f"Cannot checkout expired product '{prod.name.capitalize()}' (Expired on {prod.expiry_date}). Please remove it.", "status": 400}
                except Exception:
                    pass
            if it.qty > prod.stock:
                return {"success": False, "message": f"Insufficient stock for {it.item_name}. Available: {prod.stock}.", "status": 409}

            unit_price = to_decimal(prod.price)
            item_hsn = str(prod.hsn_code or "1006").strip()
            item_gst_rate = to_decimal(prod.gst_rate if prod.gst_rate is not None else gst_config.default_gst_rate)
            if os.environ.get("GST_RATE_BPS"):
                try:
                    item_gst_rate = (Decimal(os.environ["GST_RATE_BPS"]) / Decimal(100)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                except Exception:
                    pass

            qty_dec = Decimal(it.qty)
            if gst_config.tax_mode == "inclusive":
                line_total = (qty_dec * unit_price).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                taxable_val = (line_total / (Decimal(1) + (item_gst_rate / Decimal(100)))).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                line_tax = line_total - taxable_val
            else:  # exclusive
                taxable_val = (qty_dec * unit_price).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                line_tax = (taxable_val * (item_gst_rate / Decimal(100))).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                line_total = taxable_val + line_tax

            if is_inter_state:
                cgst_rate = Decimal("0.00")
                cgst_amt = Decimal("0.00")
                sgst_rate = Decimal("0.00")
                sgst_amt = Decimal("0.00")
                igst_rate = item_gst_rate
                igst_amt = line_tax
            else:
                cgst_rate = (item_gst_rate / Decimal(2)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                sgst_rate = cgst_rate
                igst_rate = Decimal("0.00")
                igst_amt = Decimal("0.00")
                cgst_amt = (taxable_val * (cgst_rate / Decimal(100))).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                sgst_amt = cgst_amt
                line_tax = cgst_amt + sgst_amt

            receipt.append({
                "name": it.item_name,
                "qty": it.qty,
                "price": float(unit_price),
                "price_paise": to_paise(unit_price),
                "total": float(line_total),
                "total_paise": to_paise(line_total),
                "hsn_code": item_hsn,
                "gst_rate": float(item_gst_rate),
                "taxable_value": float(taxable_val),
                "taxable_value_paise": to_paise(taxable_val),
                "tax_amount": float(line_tax),
                "tax_amount_paise": to_paise(line_tax),
                "cgst_rate": float(cgst_rate),
                "cgst_amount": float(cgst_amt),
                "sgst_rate": float(sgst_rate),
                "sgst_amount": float(sgst_amt),
                "igst_rate": float(igst_rate),
                "igst_amount": float(igst_amt)
            })

        total_taxable = sum((to_decimal(i["taxable_value"]) for i in receipt), Decimal("0.00"))
        total_cgst = sum((to_decimal(i["cgst_amount"]) for i in receipt), Decimal("0.00"))
        total_sgst = sum((to_decimal(i["sgst_amount"]) for i in receipt), Decimal("0.00"))
        total_igst = sum((to_decimal(i["igst_amount"]) for i in receipt), Decimal("0.00"))
        total_tax = total_cgst + total_sgst + total_igst
        grand_total = sum((to_decimal(i["total"]) for i in receipt), Decimal("0.00"))

        gst_bps = int(os.environ.get("GST_RATE_BPS", "0"))
        if gst_bps > 0 and gst_config.tax_mode == "exclusive":
            final_due = grand_total + total_tax
        else:
            final_due = grand_total
        tax = total_tax

        tender_val = to_decimal(tender_amount)
        clean_payment = str(payment_method or "Cash").strip()
        if clean_payment not in ["Cash", "UPI", "Card"]:
            clean_payment = "Cash"

        actual_tender = tender_val if (clean_payment == "Cash" and tender_val > Decimal("0.00")) else final_due
        change_due = max(Decimal("0.00"), actual_tender - final_due) if clean_payment == "Cash" else Decimal("0.00")
        sold_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # Validate & reserve linked UPI Gateway transaction if upi_order_ref is supplied
        upi_txn = None
        if clean_payment == "UPI" and upi_order_ref:
            clean_ref = str(upi_order_ref).strip()
            upi_txn = db.query(UpiTransaction).filter(UpiTransaction.order_ref == clean_ref).with_for_update().first()
            if not upi_txn:
                return {"success": False, "message": f"UPI transaction '{clean_ref}' not found.", "status": 404}
            if upi_txn.status != "paid":
                return {"success": False, "message": f"UPI payment '{clean_ref}' is not yet verified (status: {upi_txn.status}).", "status": 400}
            if upi_txn.invoice_number:
                return {"success": False, "message": f"UPI transaction '{clean_ref}' has already been settled to invoice {upi_txn.invoice_number}.", "status": 409}
            if abs(int(upi_txn.amount_paise or 0) - to_paise(final_due)) > 1:
                return {"success": False, "message": f"UPI paid amount (₹{float(to_decimal(upi_txn.amount)):.2f}) does not match invoice due (₹{float(final_due):.2f}).", "status": 400}

        # Generate consecutive sequential GST invoice number
        now_dt = datetime.now(timezone.utc)
        prefix = gst_config.invoice_prefix or "INV-"
        if not prefix.endswith("-"):
            prefix = prefix + "-"
        while True:
            inv_number = f"{prefix}{now_dt.strftime('%Y%m')}-{gst_config.next_invoice_number:04d}"
            gst_config.next_invoice_number += 1
            existing = db.query(Invoice).filter(Invoice.invoice_number == inv_number).first()
            if not existing:
                break

        # Calculate HSN tax summary table
        hsn_map = {}
        for r_line in receipt:
            hsn = r_line["hsn_code"]
            rate = r_line["gst_rate"]
            key = (hsn, rate)
            if key not in hsn_map:
                hsn_map[key] = {
                    "hsn_code": hsn,
                    "gst_rate": rate,
                    "taxable_value": 0.0,
                    "cgst_rate": r_line["cgst_rate"],
                    "cgst_amount": 0.0,
                    "sgst_rate": r_line["sgst_rate"],
                    "sgst_amount": 0.0,
                    "igst_rate": r_line["igst_rate"],
                    "igst_amount": 0.0,
                    "total_tax": 0.0,
                    "total_amount": 0.0
                }
            hsn_map[key]["taxable_value"] += r_line["taxable_value"]
            hsn_map[key]["cgst_amount"] += r_line["cgst_amount"]
            hsn_map[key]["sgst_amount"] += r_line["sgst_amount"]
            hsn_map[key]["igst_amount"] += r_line["igst_amount"]
            hsn_map[key]["total_tax"] += r_line["tax_amount"]
            hsn_map[key]["total_amount"] += r_line["total"]

        tax_summary = []
        for k, v in hsn_map.items():
            tax_summary.append({
                "hsn_code": v["hsn_code"],
                "gst_rate": v["gst_rate"],
                "taxable_value": round(v["taxable_value"], 2),
                "cgst_rate": v["cgst_rate"],
                "cgst_amount": round(v["cgst_amount"], 2),
                "sgst_rate": v["sgst_rate"],
                "sgst_amount": round(v["sgst_amount"], 2),
                "igst_rate": v["igst_rate"],
                "igst_amount": round(v["igst_amount"], 2),
                "total_tax": round(v["total_tax"], 2),
                "total_amount": round(v["total_amount"], 2),
            })
        tax_summary.sort(key=lambda x: (x["hsn_code"], x["gst_rate"]))

        # Persist full tax invoice record
        invoice = Invoice(
            invoice_number=inv_number,
            session_id=str(session_id) if session_id else "",
            invoice_type=invoice_type,
            invoice_date=now_dt,
            store_name=gst_config.store_name,
            store_gstin=gst_config.store_gstin,
            store_address=gst_config.store_address,
            store_state=gst_config.store_state,
            store_state_code=gst_config.store_state_code,
            store_phone=gst_config.store_phone,
            customer_id=int(customer_id) if customer_id else None,
            customer_name=str(customer_name or company_name or "Walk-in Customer"),
            customer_gstin=clean_gstin,
            customer_address=str(customer_address or ""),
            customer_state=str(customer_state or gst_config.store_state),
            customer_state_code=str(customer_state_code or gst_config.store_state_code),
            place_of_supply=pos,
            total_taxable_amount=total_taxable,
            total_cgst=total_cgst,
            total_sgst=total_sgst,
            total_igst=total_igst,
            total_tax=total_tax,
            round_off=Decimal("0.00"),
            grand_total=grand_total,
            payment_method=clean_payment,
            tender_amount=actual_tender,
            change_due=change_due,
            status="issued",
            items_json=json.dumps(receipt),
            tax_summary_json=json.dumps(tax_summary)
        )
        db.add(invoice)
        db.flush()

        low_stock_alerts = []
        expiry_alerts = []
        # Persist sale lines and update stock
        for item in receipt:
            prod = db.query(Product).filter(Product.name == item["name"]).with_for_update().first()
            prod.stock -= item["qty"]
            prod.updated_at = datetime.now(timezone.utc)
            db.add(InventoryMovement(product_name=item["name"], quantity_delta=-item["qty"],
                   quantity_after=prod.stock, movement_type="sale", reason="Completed checkout", reference=inv_number))

            # FEFO / FIFO Batch Stock Depletion & Exact COGS Calculation
            needed_batch_qty = item["qty"]
            line_cogs = Decimal("0.00")
            prod_default_cost = to_decimal(prod.purchase_cost)

            active_batches = db.query(ProductBatch).filter(
                ProductBatch.product_name == prod.name,
                ProductBatch.status == "active",
                ProductBatch.quantity > 0
            ).all()

            active_batches.sort(key=lambda b: (
                1 if not b.expiry_date else 0,
                b.expiry_date or "",
                b.id
            ))

            for b in active_batches:
                if needed_batch_qty <= 0:
                    break
                deduct_qty = min(b.quantity, needed_batch_qty)
                batch_unit_cost = to_decimal(b.purchase_cost)
                if batch_unit_cost == Decimal("0.00") and prod_default_cost > Decimal("0.00"):
                    batch_unit_cost = prod_default_cost
                line_cogs += (Decimal(deduct_qty) * batch_unit_cost).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

                b.quantity -= deduct_qty
                needed_batch_qty -= deduct_qty
                if b.quantity == 0:
                    b.status = "depleted"
                b.updated_at = datetime.now(timezone.utc)

            if needed_batch_qty > 0:
                line_cogs += (Decimal(needed_batch_qty) * prod_default_cost).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

            unit_cost_dec = (line_cogs / Decimal(item["qty"])).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if item["qty"] > 0 else prod_default_cost
            item["unit_cost"] = float(unit_cost_dec)
            item["cogs_total"] = float(line_cogs)

            remaining_batches = [b for b in active_batches if b.quantity > 0]
            if not remaining_batches:
                remaining_batches = db.query(ProductBatch).filter(
                    ProductBatch.product_name == prod.name,
                    ProductBatch.status == "active",
                    ProductBatch.quantity > 0
                ).all()
            if remaining_batches:
                remaining_batches.sort(key=lambda b: (
                    1 if not b.expiry_date else 0,
                    b.expiry_date or "",
                    b.id
                ))
                prod.batch_number = remaining_batches[0].batch_number
                if remaining_batches[0].expiry_date:
                    prod.expiry_date = remaining_batches[0].expiry_date

            if prod.stock <= prod.min_stock:
                low_stock_alerts.append({
                    "name": prod.name,
                    "stock": prod.stock,
                    "min_stock": prod.min_stock,
                    "status": "OUT_OF_STOCK" if prod.stock == 0 else "LOW_STOCK",
                    "message": f"'{prod.name.capitalize()}' is now {'depleted (0 units)' if prod.stock == 0 else f'low stock ({prod.stock} units remaining)'}."
                })
            if prod.expiry_date:
                try:
                    exp_d = datetime.strptime(str(prod.expiry_date).strip(), "%Y-%m-%d").date()
                    days_left = (exp_d - date.today()).days
                    if 0 <= days_left <= 7:
                        expiry_alerts.append({
                            "name": prod.name,
                            "expiry_date": prod.expiry_date,
                            "days_remaining": days_left,
                            "message": f"'{prod.name.capitalize()}' expires in {days_left} day{'s' if days_left != 1 else ''} ({prod.expiry_date})."
                        })
                except Exception:
                    pass

            sale = Sale(
                session_id=str(session_id) if session_id else "",
                customer_id=int(customer_id) if customer_id else None,
                customer_name=str(customer_name) if customer_name else None,
                invoice_number=inv_number,
                item_name=item["name"],
                qty=item["qty"],
                unit_price=item["price"],
                total=item["total"],
                unit_cost=to_decimal(item.get("unit_cost", 0)),
                cogs_total=to_decimal(item.get("cogs_total", 0)),
                hsn_code=item["hsn_code"],
                taxable_value=item["taxable_value"],
                gst_rate=item["gst_rate"],
                cgst_amount=item["cgst_amount"],
                sgst_amount=item["sgst_amount"],
                igst_amount=item["igst_amount"],
                sold_at=sold_at,
                payment_method=clean_payment,
                tender_amount=actual_tender,
                change_due=change_due
            )
            db.add(sale)

        # Clear cart rows
        for it in cart_rows:
            db.delete(it)

        # Finalize UPI transaction linkage if present
        if upi_txn:
            upi_txn.invoice_number = invoice.invoice_number
            if utr_number and not upi_txn.utr_number:
                upi_txn.utr_number = str(utr_number).strip()[:64]
            upi_txn.updated_at = now_dt

        return {
            "success": True,
            "invoice_number": invoice.invoice_number,
            "invoice_id": invoice.id,
            "invoice_type": invoice.invoice_type,
            "is_inter_state": is_inter_state,
            "store_gstin": invoice.store_gstin,
            "customer_gstin": invoice.customer_gstin,
            "customer_name": invoice.customer_name,
            "place_of_supply": invoice.place_of_supply,
            "taxable_value": float(total_taxable),
            "taxable_value_paise": to_paise(total_taxable),
            "cgst_amount": float(total_cgst),
            "sgst_amount": float(total_sgst),
            "igst_amount": float(total_igst),
            "total_tax": float(total_tax),
            "total_tax_paise": to_paise(total_tax),
            "hsn_tax_summary": tax_summary,
            "receipt": receipt,
            "grand_total": float(grand_total),
            "grand_total_paise": to_paise(grand_total),
            "tax": float(tax),
            "tax_rate_bps": gst_bps,
            "total_taxable_amount": float(total_taxable),
            "total_cgst": float(total_cgst),
            "total_sgst": float(total_sgst),
            "total_igst": float(total_igst),
            "tax_summary": tax_summary,
            "final_due": float(final_due),
            "final_due_paise": to_paise(final_due),
            "payment_method": clean_payment,
            "tender_amount": float(actual_tender),
            "tender_amount_paise": to_paise(actual_tender),
            "change_due": float(change_due),
            "change_due_paise": to_paise(change_due),
            "low_stock_alerts": low_stock_alerts,
            "expiry_alerts": expiry_alerts,
            "gst_config": gst_config.to_dict(),
            "invoice": invoice.to_dict(),
            "upi_transaction": upi_txn.to_dict() if upi_txn else None,
            "customer": {
                "id": customer_id,
                "name": customer_name,
                "email": customer_email,
                "gstin": clean_gstin
            } if (customer_id or customer_email) else None,
            "status": 200
        }


# ── GST Configuration & Invoicing API ──────────────────────────────
def get_gst_config():
    """Retrieve the current store GST configuration; seeds default if none exists."""
    with get_db() as db:
        cfg = db.query(GSTConfig).first()
        if not cfg:
            cfg = GSTConfig(
                store_name="Apna Grocery Mart",
                store_address="123 Market Road, Sector 4, Indiranagar, Bengaluru, Karnataka 560038",
                store_gstin="29AABCU9603R1ZM",
                store_state="Karnataka",
                store_state_code="29",
                store_phone="+91 98765 43210",
                store_email="billing@apnagrocery.com",
                is_gst_enabled=1,
                tax_mode="inclusive",
                invoice_prefix="INV-",
                next_invoice_number=1,
                default_gst_rate=5.0
            )
            db.add(cfg)
            db.flush()
        return cfg.to_dict()


def update_gst_config(data):
    """Update store GST details, tax modes, and invoice prefixes with validation."""
    data = data or {}
    with get_db() as db:
        cfg = db.query(GSTConfig).first()
        if not cfg:
            cfg = GSTConfig()
            db.add(cfg)

        if "store_name" in data and str(data["store_name"]).strip():
            cfg.store_name = str(data["store_name"]).strip()
        if "store_address" in data and str(data["store_address"]).strip():
            cfg.store_address = str(data["store_address"]).strip()
        if "store_gstin" in data:
            gstin = str(data["store_gstin"]).strip().upper()
            if gstin:
                if not re.match(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$", gstin):
                    return {"success": False, "message": "Invalid GSTIN format. Expected 15 characters (e.g. 29AABCU9603R1ZM)."}
                cfg.store_gstin = gstin
        if "store_state" in data and str(data["store_state"]).strip():
            cfg.store_state = str(data["store_state"]).strip()
        if "store_state_code" in data and str(data["store_state_code"]).strip():
            sc = str(data["store_state_code"]).strip()
            if not sc.isdigit() or len(sc) > 3:
                return {"success": False, "message": "State code must be 2 digits (e.g. 29 for Karnataka)."}
            cfg.store_state_code = sc.zfill(2)
        if "store_phone" in data:
            cfg.store_phone = str(data["store_phone"]).strip()
        if "store_email" in data:
            cfg.store_email = str(data["store_email"]).strip()
        if "is_gst_enabled" in data:
            cfg.is_gst_enabled = 1 if data["is_gst_enabled"] in (True, 1, "1", "true") else 0
        if "tax_mode" in data:
            tm = str(data["tax_mode"]).strip().lower()
            if tm in ("inclusive", "exclusive"):
                cfg.tax_mode = tm
        if "invoice_prefix" in data and str(data["invoice_prefix"]).strip():
            cfg.invoice_prefix = str(data["invoice_prefix"]).strip().upper()
        if "default_gst_rate" in data:
            try:
                rate = float(data["default_gst_rate"])
                if 0 <= rate <= 40:
                    cfg.default_gst_rate = rate
            except (ValueError, TypeError):
                pass
        if "next_invoice_number" in data:
            try:
                num = int(data["next_invoice_number"])
                if num > 0:
                    cfg.next_invoice_number = num
            except (ValueError, TypeError):
                pass

        cfg.updated_at = datetime.now(timezone.utc)
        return {
            "success": True,
            "message": "GST configuration updated successfully.",
            "config": cfg.to_dict()
        }


def get_invoices(limit=50, invoice_type=None, search=None, start_date=None, end_date=None):
    """Retrieve list of invoices with optional filtering."""
    with get_db() as db:
        query = db.query(Invoice)
        if invoice_type:
            query = query.filter(Invoice.invoice_type == str(invoice_type).strip().upper())
        if search:
            s = f"%{str(search).strip()}%"
            query = query.filter(
                (Invoice.invoice_number.ilike(s)) |
                (Invoice.customer_name.ilike(s)) |
                (Invoice.customer_gstin.ilike(s))
            )
        if start_date:
            query = query.filter(Invoice.invoice_date >= start_date)
        if end_date:
            query = query.filter(Invoice.invoice_date <= end_date)

        rows = query.order_by(desc(Invoice.id)).limit(int(limit)).all()
        return [r.to_dict() for r in rows]


def get_invoice_by_id_or_number(identifier):
    """Retrieve detailed invoice by numeric ID or invoice number string."""
    with get_db() as db:
        if str(identifier).isdigit():
            inv = db.query(Invoice).filter(Invoice.id == int(identifier)).first()
        else:
            inv = db.query(Invoice).filter(Invoice.invoice_number == str(identifier).strip()).first()
        return inv.to_dict() if inv else None


def get_gst_tax_report(start_date=None, end_date=None):
    """Generate GSTR-1 ready tax summary report aggregating B2B, B2C, HSN breakdown."""
    with get_db() as db:
        query = db.query(Invoice).filter(Invoice.status == "issued")
        if start_date:
            query = query.filter(Invoice.invoice_date >= start_date)
        if end_date:
            query = query.filter(Invoice.invoice_date <= end_date)

        invoices = query.all()
        total_invoices = len(invoices)
        b2b_invoices = [i for i in invoices if i.invoice_type == "B2B_TAX_INVOICE"]
        b2c_invoices = [i for i in invoices if i.invoice_type != "B2B_TAX_INVOICE"]

        b2b_taxable = sum(i.total_taxable_amount for i in b2b_invoices)
        b2b_tax = sum(i.total_tax for i in b2b_invoices)
        b2b_total = sum(i.grand_total for i in b2b_invoices)

        b2c_taxable = sum(i.total_taxable_amount for i in b2c_invoices)
        b2c_tax = sum(i.total_tax for i in b2c_invoices)
        b2c_total = sum(i.grand_total for i in b2c_invoices)

        total_taxable = sum((to_decimal(i.total_taxable_amount) for i in invoices), Decimal("0.00"))
        total_cgst = sum((to_decimal(i.total_cgst) for i in invoices), Decimal("0.00"))
        total_sgst = sum((to_decimal(i.total_sgst) for i in invoices), Decimal("0.00"))
        total_igst = sum((to_decimal(i.total_igst) for i in invoices), Decimal("0.00"))
        total_tax = sum((to_decimal(i.total_tax) for i in invoices), Decimal("0.00"))
        total_turnover = sum((to_decimal(i.grand_total) for i in invoices), Decimal("0.00"))

        # Subtract partial refunds/credit notes applied against still-issued invoices
        issued_inv_nums = {i.invoice_number for i in invoices}
        if issued_inv_nums:
            partial_refunds = db.query(RefundRecord).filter(
                RefundRecord.invoice_number.in_(list(issued_inv_nums)),
                RefundRecord.status == "completed",
            ).all()
            inv_type_map = {i.invoice_number: i.invoice_type for i in invoices}
            for r in partial_refunds:
                r_taxable = to_decimal(r.taxable_refunded)
                r_cgst = to_decimal(r.cgst_refunded)
                r_sgst = to_decimal(r.sgst_refunded)
                r_igst = to_decimal(r.igst_refunded)
                r_tax = to_decimal(r.total_tax_refunded)
                r_tot = to_decimal(r.total_refund_amount)
                total_taxable = max(Decimal("0.00"), total_taxable - r_taxable)
                total_cgst = max(Decimal("0.00"), total_cgst - r_cgst)
                total_sgst = max(Decimal("0.00"), total_sgst - r_sgst)
                total_igst = max(Decimal("0.00"), total_igst - r_igst)
                total_tax = max(Decimal("0.00"), total_tax - r_tax)
                total_turnover = max(Decimal("0.00"), total_turnover - r_tot)
                if inv_type_map.get(r.invoice_number) == "B2B_TAX_INVOICE":
                    b2b_taxable = max(Decimal("0.00"), to_decimal(b2b_taxable) - r_taxable)
                    b2b_tax = max(Decimal("0.00"), to_decimal(b2b_tax) - r_tax)
                    b2b_total = max(Decimal("0.00"), to_decimal(b2b_total) - r_tot)
                else:
                    b2c_taxable = max(Decimal("0.00"), to_decimal(b2c_taxable) - r_taxable)
                    b2c_tax = max(Decimal("0.00"), to_decimal(b2c_tax) - r_tax)
                    b2c_total = max(Decimal("0.00"), to_decimal(b2c_total) - r_tot)

        # Aggregate HSN breakdown
        hsn_map = {}
        for inv in invoices:
            try:
                lines = json.loads(inv.tax_summary_json) if inv.tax_summary_json else []
                for line in lines:
                    hsn = line.get("hsn_code", "1006")
                    rate = float(line.get("gst_rate", 5.0))
                    key = (hsn, rate)
                    if key not in hsn_map:
                        hsn_map[key] = {
                            "hsn_code": hsn,
                            "gst_rate": rate,
                            "taxable_value": 0.0,
                            "cgst_amount": 0.0,
                            "sgst_amount": 0.0,
                            "igst_amount": 0.0,
                            "total_tax": 0.0,
                            "total_amount": 0.0
                        }
                    hsn_map[key]["taxable_value"] += float(line.get("taxable_value", 0.0))
                    hsn_map[key]["cgst_amount"] += float(line.get("cgst_amount", 0.0))
                    hsn_map[key]["sgst_amount"] += float(line.get("sgst_amount", 0.0))
                    hsn_map[key]["igst_amount"] += float(line.get("igst_amount", 0.0))
                    hsn_map[key]["total_tax"] += float(line.get("total_tax", 0.0))
                    hsn_map[key]["total_amount"] += float(line.get("total_amount", 0.0))
            except Exception:
                pass

        hsn_summary = []
        for k, v in hsn_map.items():
            hsn_summary.append({
                "hsn_code": v["hsn_code"],
                "gst_rate": v["gst_rate"],
                "taxable_value": round(v["taxable_value"], 2),
                "cgst_amount": round(v["cgst_amount"], 2),
                "sgst_amount": round(v["sgst_amount"], 2),
                "igst_amount": round(v["igst_amount"], 2),
                "total_tax": round(v["total_tax"], 2),
                "total_amount": round(v["total_amount"], 2),
            })
        hsn_summary.sort(key=lambda x: (x["hsn_code"], x["gst_rate"]))

        return {
            "success": True,
            "period": {"start_date": start_date or "All time", "end_date": end_date or "Present"},
            "summary": {
                "total_invoices": int(total_invoices),
                "total_turnover": float(total_turnover),
                "total_turnover_paise": to_paise(total_turnover),
                "total_taxable": float(total_taxable),
                "total_taxable_value": float(total_taxable),
                "total_taxable_paise": to_paise(total_taxable),
                "total_cgst": float(total_cgst),
                "total_sgst": float(total_sgst),
                "total_igst": float(total_igst),
                "total_tax": float(total_tax),
                "total_tax_collected": float(total_tax),
                "total_tax_paise": to_paise(total_tax),
            },
            "b2b": {
                "count": len(b2b_invoices),
                "taxable": float(b2b_taxable),
                "tax": float(b2b_tax),
                "total": float(b2b_total)
            },
            "b2c": {
                "count": len(b2c_invoices),
                "taxable": float(b2c_taxable),
                "tax": float(b2c_tax),
                "total": float(b2c_total)
            },
            "hsn_summary": hsn_summary
        }


def get_inventory_movements(limit=100, product_name=None, direction=None, product=None):
    clean_target = product_name or product
    with get_db() as db:
        query = db.query(InventoryMovement)
        if clean_target:
            query = query.filter(InventoryMovement.product_name == str(clean_target).strip().lower())
        if direction == "in":
            query = query.filter(InventoryMovement.quantity_delta > 0)
        elif direction == "out":
            query = query.filter(InventoryMovement.quantity_delta < 0)
        rows = query.order_by(desc(InventoryMovement.id)).limit(min(max(int(limit), 1), 500)).all()
        return [row.to_dict() for row in rows]


def get_dashboard_metrics():
    """Analytics derived exclusively from persisted products, customers, expenses and active sales."""
    with get_db() as db:
        products = db.query(Product).filter(Product.is_active == 1).all()
        prod_map = {p.name: p for p in products}
        sales = db.query(Sale).all()

        total_revenue_dec = Decimal("0.00")
        net_sales_dec = Decimal("0.00")
        total_cogs_dec = Decimal("0.00")
        days = {}
        payments = {"Cash": Decimal("0.00"), "UPI": Decimal("0.00"), "Card": Decimal("0.00")}
        best = {}
        orders_set = set()
        for sale in sales:
            fin = _extract_sale_financials(sale, prod_map.get(sale.item_name))
            if fin["qty"] <= 0:
                continue
            orders_set.add(sale.invoice_number or f"{sale.session_id}:{sale.sold_at}")
            total_revenue_dec += fin["gross"]
            net_sales_dec += fin["net_rev"]
            total_cogs_dec += fin["cogs"]

            day = (sale.sold_at or "")[:10]
            days[day] = days.get(day, Decimal("0.00")) + fin["gross"]
            pm = sale.payment_method or "Cash"
            payments[pm] = payments.get(pm, Decimal("0.00")) + fin["gross"]
            best[sale.item_name] = best.get(sale.item_name, 0) + fin["qty"]

        gross_profit_dec = net_sales_dec - total_cogs_dec
        opex_dec = sum((to_decimal(e.amount) for e in db.query(OperatingExpense).all()), Decimal("0.00"))
        inventory_value_dec = sum((to_decimal(p.purchase_cost) * Decimal(int(p.stock or 0)) for p in products), Decimal("0.00"))

        return {
            "total_revenue": float(total_revenue_dec),
            "net_revenue": float(net_sales_dec),
            "total_cogs": float(total_cogs_dec),
            "total_orders": len(orders_set),
            "total_products": len(products),
            "low_stock_products": sum(p.stock <= p.min_stock for p in products),
            "total_customers": db.query(Customer).count(),
            "estimated_gross_profit": float(gross_profit_dec),
            "operating_expenses": float(opex_dec),
            "net_profit": float(gross_profit_dec - opex_dec),
            "inventory_value": float(inventory_value_dec),
            "daily_sales": [{"date": k, "total": float(v)} for k, v in sorted(days.items())[-31:]],
            "payment_distribution": {k: float(v) for k, v in payments.items()},
            "best_selling_products": [{"name": k, "qty": v} for k, v in sorted(best.items(), key=lambda x: x[1], reverse=True)[:5]],
        }


# ── Operating Expenses & Profit & Loss (P&L) Analytics Engine ─────────
EXPENSE_CATEGORIES = [
    "Rent",
    "Salaries & Wages",
    "Utilities",
    "Transport & Delivery",
    "Packaging",
    "Marketing",
    "Maintenance",
    "Miscellaneous",
]
EXPENSE_STATUSES = ("paid", "pending", "reimbursed")


def add_operating_expense(title, category, amount, expense_date=None, payment_method="Cash",
                          reference=None, notes=None, created_by="Admin",
                          vendor_name=None, status="paid", receipt_number=None):
    """Record a store operating expense using exact Decimal precision."""
    clean_title = str(title or "").strip()
    if not clean_title:
        return {"success": False, "message": "Expense description/title is required."}

    clean_cat = str(category or "Miscellaneous").strip() or "Miscellaneous"
    try:
        amt_dec = to_decimal(amount)
    except Exception:
        return {"success": False, "message": "Valid positive expense amount is required."}
    if amt_dec <= Decimal("0.00"):
        return {"success": False, "message": "Expense amount must be greater than zero."}

    exp_date = str(expense_date or date.today().strftime("%Y-%m-%d")).strip()
    try:
        datetime.strptime(exp_date, "%Y-%m-%d")
    except ValueError:
        return {"success": False, "message": "Expense date must be in YYYY-MM-DD format."}

    pm = str(payment_method or "Cash").strip() or "Cash"
    clean_status = str(status or "paid").strip().lower()
    if clean_status not in EXPENSE_STATUSES:
        return {"success": False, "message": "Expense status must be paid, pending, or reimbursed."}

    with get_db() as db:
        exp = OperatingExpense(
            title=clean_title[:150],
            category=clean_cat[:60],
            amount=amt_dec,
            expense_date=exp_date,
            payment_method=pm[:50],
            vendor_name=str(vendor_name or "").strip()[:120] or None,
            status=clean_status,
            receipt_number=str(receipt_number or "").strip()[:80] or None,
            reference=str(reference or "").strip()[:100] or None,
            notes=str(notes or "").strip()[:255] or None,
            created_by=str(created_by or "Admin")[:100],
        )
        db.add(exp)
        db.flush()
        return {
            "success": True,
            "message": f"Recorded expense '{clean_title}' (₹{float(amt_dec):.2f}).",
            "expense": exp.to_dict(),
        }


def update_operating_expense(expense_id, title=None, category=None, amount=None, expense_date=None,
                             payment_method=None, vendor_name=None, status=None,
                             receipt_number=None, reference=None, notes=None):
    """Update an existing operating expense entry or approve pending bill as paid."""
    try:
        eid = int(expense_id)
    except (TypeError, ValueError):
        return {"success": False, "message": "Invalid expense ID."}

    with get_db() as db:
        exp = db.query(OperatingExpense).filter(OperatingExpense.id == eid).with_for_update().first()
        if not exp:
            return {"success": False, "message": "Expense entry not found."}

        if title is not None:
            clean_t = str(title).strip()
            if not clean_t:
                return {"success": False, "message": "Expense title cannot be empty."}
            exp.title = clean_t[:150]
        if category is not None:
            exp.category = (str(category).strip() or "Miscellaneous")[:60]
        if amount is not None:
            amt_dec = to_decimal(amount)
            if amt_dec <= Decimal("0.00"):
                return {"success": False, "message": "Expense amount must be greater than zero."}
            exp.amount = amt_dec
        if expense_date is not None:
            ed = str(expense_date).strip()
            try:
                datetime.strptime(ed, "%Y-%m-%d")
            except ValueError:
                return {"success": False, "message": "Expense date must be in YYYY-MM-DD format."}
            exp.expense_date = ed
        if payment_method is not None:
            exp.payment_method = (str(payment_method).strip() or "Cash")[:50]
        if vendor_name is not None:
            exp.vendor_name = str(vendor_name).strip()[:120] or None
        if status is not None:
            st = str(status).strip().lower()
            if st not in EXPENSE_STATUSES:
                return {"success": False, "message": "Expense status must be paid, pending, or reimbursed."}
            exp.status = st
        if receipt_number is not None:
            exp.receipt_number = str(receipt_number).strip()[:80] or None
        if reference is not None:
            exp.reference = str(reference).strip()[:100] or None
        if notes is not None:
            exp.notes = str(notes).strip()[:255] or None

        exp.updated_at = datetime.now(timezone.utc)
        db.flush()
        return {
            "success": True,
            "message": f"Updated expense '{exp.title}'.",
            "expense": exp.to_dict(),
        }


def get_operating_expenses(start_date=None, end_date=None, category=None, status=None, search=None, limit=200):
    """Retrieve recorded operating expenses with optional date, category, status & search filters."""
    with get_db() as db:
        query = db.query(OperatingExpense)
        if start_date:
            query = query.filter(OperatingExpense.expense_date >= str(start_date).strip())
        if end_date:
            query = query.filter(OperatingExpense.expense_date <= str(end_date).strip())
        if category:
            query = query.filter(OperatingExpense.category == str(category).strip())
        if status:
            query = query.filter(OperatingExpense.status == str(status).strip().lower())
        if search:
            q = f"%{str(search).strip()}%"
            query = query.filter(
                (OperatingExpense.title.ilike(q)) |
                (OperatingExpense.vendor_name.ilike(q)) |
                (OperatingExpense.reference.ilike(q)) |
                (OperatingExpense.receipt_number.ilike(q))
            )
        rows = query.order_by(desc(OperatingExpense.expense_date), desc(OperatingExpense.id)).limit(
            min(max(int(limit), 1), 500)
        ).all()
        return [r.to_dict() for r in rows]


def get_expense_summary(start_date=None, end_date=None, category=None, status=None, search=None):
    """Return aggregate Expense Management telemetry with exact Decimal & integer paise."""
    items = get_operating_expenses(
        start_date=start_date, end_date=end_date, category=category, status=status, search=search, limit=500
    )
    total_all = Decimal("0.00")
    total_paid = Decimal("0.00")
    total_pending = Decimal("0.00")
    total_reimbursed = Decimal("0.00")
    pending_count = 0
    cat_totals = {}
    pm_totals = {}

    for e in items:
        amt = to_decimal(e["amount"])
        total_all += amt
        st = (e.get("status") or "paid").lower()
        if st == "pending":
            total_pending += amt
            pending_count += 1
        elif st == "reimbursed":
            total_reimbursed += amt
        else:
            total_paid += amt

        cat = e.get("category") or "Miscellaneous"
        cat_totals[cat] = cat_totals.get(cat, Decimal("0.00")) + amt
        pm = e.get("payment_method") or "Cash"
        pm_totals[pm] = pm_totals.get(pm, Decimal("0.00")) + amt

    by_category = [
        {
            "category": k,
            "amount": float(v),
            "amount_paise": to_paise(v),
            "share_pct": _calc_pct(v, total_all),
        }
        for k, v in sorted(cat_totals.items(), key=lambda x: x[1], reverse=True)
    ]
    top_category = by_category[0] if by_category else None

    return {
        "entries_count": len(items),
        "pending_count": pending_count,
        "total_all": float(total_all),
        "total_all_paise": to_paise(total_all),
        "total_paid": float(total_paid),
        "total_paid_paise": to_paise(total_paid),
        "total_pending": float(total_pending),
        "total_pending_paise": to_paise(total_pending),
        "total_reimbursed": float(total_reimbursed),
        "top_category": top_category,
        "by_category": by_category,
        "by_payment_method": {k: float(v) for k, v in pm_totals.items()},
    }


def delete_operating_expense(expense_id):
    """Delete an operating expense entry by ID."""
    try:
        eid = int(expense_id)
    except (TypeError, ValueError):
        return {"success": False, "message": "Invalid expense ID."}
    with get_db() as db:
        exp = db.query(OperatingExpense).filter(OperatingExpense.id == eid).first()
        if not exp:
            return {"success": False, "message": "Expense entry not found."}
        title = exp.title
        db.delete(exp)
        return {"success": True, "message": f"Deleted expense '{title}'."}


def _resolve_pnl_date_range(start_date=None, end_date=None, period=None):
    """Resolve preset period tokens ('today', '7d', '30d', 'this_month', 'all') into YYYY-MM-DD bounds."""
    today = date.today()
    p = str(period or "").strip().lower()
    if p == "today":
        s = today.strftime("%Y-%m-%d")
        return s, s, "Today"
    if p == "7d":
        return (today - timedelta(days=6)).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d"), "Last 7 Days"
    if p == "30d":
        return (today - timedelta(days=29)).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d"), "Last 30 Days"
    if p == "this_month":
        return today.replace(day=1).strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d"), "This Month"
    if p == "all":
        return None, None, "All Time"

    s_clean = str(start_date).strip() if start_date else None
    e_clean = str(end_date).strip() if end_date else None
    if s_clean or e_clean:
        label = f"{s_clean or 'Start'} to {e_clean or 'Present'}"
        return s_clean, e_clean, label
    return None, None, "All Time"


def get_profit_and_loss_report(start_date=None, end_date=None, period=None):
    """
    Generate an enterprise Profit & Loss (P&L) Income Statement with Decimal & Paise precision:
    - Gross Sales Receipts, GST/Tax Liability Collected, Net Sales Revenue (Excl. Tax)
    - Cost of Goods Sold (COGS) from batch/unit cost snapshots (with product cost fallback)
    - Gross Profit & Gross Margin %
    - Operating Expenses (OPEX) by category
    - Inventory Shrinkage & Spoilage Write-Offs (write_off / recall movements)
    - Net Profit (Operating Income) & Net Margin %
    - Daily P&L Trend, Category Profitability, Product Profitability, and Inventory Valuation
    """
    s_date, e_date, period_label = _resolve_pnl_date_range(start_date, end_date, period)

    with get_db() as db:
        all_products = db.query(Product).all()
        prod_map = {p.name: p for p in all_products}

        sales_q = db.query(Sale)
        if s_date:
            sales_q = sales_q.filter(Sale.sold_at >= f"{s_date} 00:00:00")
        if e_date:
            sales_q = sales_q.filter(Sale.sold_at <= f"{e_date} 23:59:59")
        sales = sales_q.order_by(Sale.sold_at.asc()).all()

        exp_q = db.query(OperatingExpense)
        if s_date:
            exp_q = exp_q.filter(OperatingExpense.expense_date >= s_date)
        if e_date:
            exp_q = exp_q.filter(OperatingExpense.expense_date <= e_date)
        expenses = exp_q.order_by(desc(OperatingExpense.expense_date), desc(OperatingExpense.id)).all()

        mov_q = db.query(InventoryMovement).filter(InventoryMovement.movement_type.in_(["write_off", "recall"]))
        shrink_movements = mov_q.all()
        if s_date or e_date:
            filtered_movs = []
            for m in shrink_movements:
                m_day = m.created_at.strftime("%Y-%m-%d") if m.created_at else ""
                if s_date and m_day < s_date:
                    continue
                if e_date and m_day > e_date:
                    continue
                filtered_movs.append(m)
            shrink_movements = filtered_movs

        gross_sales_dec = Decimal("0.00")
        net_revenue_dec = Decimal("0.00")
        tax_collected_dec = Decimal("0.00")
        total_cogs_dec = Decimal("0.00")
        total_units_sold = 0
        orders_set = set()
        revenue_with_cost_dec = Decimal("0.00")

        daily_map = {}
        cat_map = {}
        prod_perf = {}

        for s in sales:
            prod_obj = prod_map.get(s.item_name)
            fin = _extract_sale_financials(s, prod_obj)
            if fin["qty"] <= 0:
                continue

            qty_int = fin["qty"]
            s_gross = fin["gross"]
            s_net_rev = fin["net_rev"]
            s_tax = fin["tax"]
            s_cogs = fin["cogs"]
            s_gp = fin["gross_profit"]

            total_units_sold += qty_int
            orders_set.add(s.invoice_number or f"{s.session_id}:{s.sold_at}")

            if s_cogs > Decimal("0.00"):
                revenue_with_cost_dec += s_net_rev

            gross_sales_dec += s_gross
            net_revenue_dec += s_net_rev
            tax_collected_dec += s_tax
            total_cogs_dec += s_cogs

            day_key = (s.sold_at or "")[:10] or date.today().strftime("%Y-%m-%d")
            if day_key not in daily_map:
                daily_map[day_key] = {
                    "date": day_key,
                    "gross_sales": Decimal("0.00"),
                    "revenue": Decimal("0.00"),
                    "cogs": Decimal("0.00"),
                    "gross_profit": Decimal("0.00"),
                    "expenses": Decimal("0.00"),
                    "shrinkage": Decimal("0.00"),
                }
            daily_map[day_key]["gross_sales"] += s_gross
            daily_map[day_key]["revenue"] += s_net_rev
            daily_map[day_key]["cogs"] += s_cogs
            daily_map[day_key]["gross_profit"] += s_gp

            cat_name = (prod_obj.category if prod_obj and prod_obj.category else "General")
            if cat_name not in cat_map:
                cat_map[cat_name] = {
                    "category": cat_name,
                    "units_sold": 0,
                    "revenue": Decimal("0.00"),
                    "cogs": Decimal("0.00"),
                    "gross_profit": Decimal("0.00"),
                }
            cat_map[cat_name]["units_sold"] += qty_int
            cat_map[cat_name]["revenue"] += s_net_rev
            cat_map[cat_name]["cogs"] += s_cogs
            cat_map[cat_name]["gross_profit"] += s_gp

            if s.item_name not in prod_perf:
                prod_perf[s.item_name] = {
                    "item_name": s.item_name,
                    "display_name": s.item_name.capitalize(),
                    "category": cat_name,
                    "units_sold": 0,
                    "revenue": Decimal("0.00"),
                    "cogs": Decimal("0.00"),
                    "gross_profit": Decimal("0.00"),
                }
            prod_perf[s.item_name]["units_sold"] += qty_int
            prod_perf[s.item_name]["revenue"] += s_net_rev
            prod_perf[s.item_name]["cogs"] += s_cogs
            prod_perf[s.item_name]["gross_profit"] += s_gp

        total_opex_dec = Decimal("0.00")
        exp_cat_map = {}
        for exp in expenses:
            e_amt = to_decimal(exp.amount)
            total_opex_dec += e_amt
            ec = exp.category or "Miscellaneous"
            if ec not in exp_cat_map:
                exp_cat_map[ec] = {"category": ec, "amount": Decimal("0.00"), "count": 0}
            exp_cat_map[ec]["amount"] += e_amt
            exp_cat_map[ec]["count"] += 1

            e_day = exp.expense_date or date.today().strftime("%Y-%m-%d")
            if e_day not in daily_map:
                daily_map[e_day] = {
                    "date": e_day,
                    "gross_sales": Decimal("0.00"),
                    "revenue": Decimal("0.00"),
                    "cogs": Decimal("0.00"),
                    "gross_profit": Decimal("0.00"),
                    "expenses": Decimal("0.00"),
                    "shrinkage": Decimal("0.00"),
                }
            daily_map[e_day]["expenses"] += e_amt

        shrinkage_loss_dec = Decimal("0.00")
        shrinkage_units = 0
        for m in shrink_movements:
            lost_qty = abs(int(m.quantity_delta or 0))
            shrinkage_units += lost_qty
            m_cost = to_decimal(m.unit_cost)
            if m_cost == Decimal("0.00"):
                prod_obj = prod_map.get(m.product_name)
                if prod_obj:
                    m_cost = to_decimal(prod_obj.purchase_cost)
            loss_amt = (m_cost * Decimal(lost_qty)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            shrinkage_loss_dec += loss_amt
            m_day = m.created_at.strftime("%Y-%m-%d") if m.created_at else date.today().strftime("%Y-%m-%d")
            if m_day in daily_map:
                daily_map[m_day]["shrinkage"] += loss_amt

        gross_profit_dec = net_revenue_dec - total_cogs_dec
        total_operating_deductions_dec = total_opex_dec + shrinkage_loss_dec
        net_profit_dec = gross_profit_dec - total_operating_deductions_dec

        def _pct(num: Decimal, den: Decimal) -> float:
            if den <= Decimal("0.00"):
                return 0.0
            return float(((num / den) * Decimal(100)).quantize(TWOPLACES, rounding=ROUND_HALF_UP))

        gross_margin_pct = _pct(gross_profit_dec, net_revenue_dec)
        net_margin_pct = _pct(net_profit_dec, net_revenue_dec)
        cogs_coverage_pct = _pct(revenue_with_cost_dec, net_revenue_dec)

        daily_trend = []
        for day_k in sorted(daily_map.keys()):
            d = daily_map[day_k]
            d_net_profit = d["gross_profit"] - d["expenses"] - d["shrinkage"]
            daily_trend.append({
                "date": day_k,
                "gross_sales": float(d["gross_sales"]),
                "revenue": float(d["revenue"]),
                "cogs": float(d["cogs"]),
                "gross_profit": float(d["gross_profit"]),
                "expenses": float(d["expenses"]),
                "shrinkage": float(d["shrinkage"]),
                "net_profit": float(d_net_profit),
            })

        category_breakdown = []
        for c in cat_map.values():
            category_breakdown.append({
                "category": c["category"],
                "units_sold": c["units_sold"],
                "revenue": float(c["revenue"]),
                "revenue_paise": to_paise(c["revenue"]),
                "cogs": float(c["cogs"]),
                "gross_profit": float(c["gross_profit"]),
                "gross_profit_paise": to_paise(c["gross_profit"]),
                "margin_pct": _pct(c["gross_profit"], c["revenue"]),
            })
        category_breakdown.sort(key=lambda x: x["gross_profit"], reverse=True)

        product_profitability = []
        for p in prod_perf.values():
            product_profitability.append({
                "item_name": p["item_name"],
                "display_name": p["display_name"],
                "category": p["category"],
                "units_sold": p["units_sold"],
                "revenue": float(p["revenue"]),
                "cogs": float(p["cogs"]),
                "gross_profit": float(p["gross_profit"]),
                "gross_profit_paise": to_paise(p["gross_profit"]),
                "margin_pct": _pct(p["gross_profit"], p["revenue"]),
            })
        product_profitability.sort(key=lambda x: x["gross_profit"], reverse=True)

        expense_breakdown = []
        for ec in exp_cat_map.values():
            expense_breakdown.append({
                "category": ec["category"],
                "amount": float(ec["amount"]),
                "amount_paise": to_paise(ec["amount"]),
                "count": ec["count"],
                "share_pct": _pct(ec["amount"], total_opex_dec),
            })
        expense_breakdown.sort(key=lambda x: x["amount"], reverse=True)

        active_prods = [p for p in all_products if p.is_active == 1]
        inv_cost_val = sum((to_decimal(p.purchase_cost) * Decimal(int(p.stock or 0)) for p in active_prods), Decimal("0.00"))
        inv_retail_val = sum((to_decimal(p.price) * Decimal(int(p.stock or 0)) for p in active_prods), Decimal("0.00"))

        return {
            "success": True,
            "period": {
                "label": period_label,
                "start_date": s_date or "All time",
                "end_date": e_date or "Present",
                "preset": period or "custom",
            },
            "statement": {
                "gross_sales": float(gross_sales_dec),
                "gross_sales_paise": to_paise(gross_sales_dec),
                "tax_collected": float(tax_collected_dec),
                "tax_collected_paise": to_paise(tax_collected_dec),
                "net_revenue": float(net_revenue_dec),
                "net_revenue_paise": to_paise(net_revenue_dec),
                "cogs": float(total_cogs_dec),
                "cogs_paise": to_paise(total_cogs_dec),
                "gross_profit": float(gross_profit_dec),
                "gross_profit_paise": to_paise(gross_profit_dec),
                "gross_margin_pct": gross_margin_pct,
                "operating_expenses": float(total_opex_dec),
                "operating_expenses_paise": to_paise(total_opex_dec),
                "shrinkage_loss": float(shrinkage_loss_dec),
                "shrinkage_loss_paise": to_paise(shrinkage_loss_dec),
                "shrinkage_units": shrinkage_units,
                "total_expenses": float(total_operating_deductions_dec),
                "total_expenses_paise": to_paise(total_operating_deductions_dec),
                "net_profit": float(net_profit_dec),
                "net_profit_paise": to_paise(net_profit_dec),
                "net_margin_pct": net_margin_pct,
                "orders_count": len(orders_set),
                "units_sold": total_units_sold,
                "cogs_coverage_pct": cogs_coverage_pct,
            },
            "inventory_valuation": {
                "cost_value": float(inv_cost_val),
                "cost_value_paise": to_paise(inv_cost_val),
                "retail_value": float(inv_retail_val),
                "retail_value_paise": to_paise(inv_retail_val),
                "potential_profit": float(inv_retail_val - inv_cost_val),
            },
            "daily_trend": daily_trend,
            "category_breakdown": category_breakdown,
            "product_profitability": product_profitability,
            "expense_breakdown": expense_breakdown,
            "expenses": [e.to_dict() for e in expenses],
            "expense_categories": EXPENSE_CATEGORIES,
        }


def _extract_sale_financials(sale, prod_obj=None):
    """
    Extract exact Decimal revenue, tax, COGS, and active unit quantity from a Sale row,
    netting out cancelled or refunded line quantities and falling back to product cost basis.
    """
    qty_int = int(sale.qty or 0)
    refunded_qty = int(getattr(sale, "refunded_qty", 0) or 0)
    sale_status = str(getattr(sale, "status", "completed") or "completed").lower()

    if qty_int <= 0 or sale_status in ("cancelled", "refunded") or refunded_qty >= qty_int:
        return {
            "qty": 0,
            "gross": Decimal("0.00"),
            "net_rev": Decimal("0.00"),
            "tax": Decimal("0.00"),
            "cgst": Decimal("0.00"),
            "sgst": Decimal("0.00"),
            "igst": Decimal("0.00"),
            "cogs": Decimal("0.00"),
            "gross_profit": Decimal("0.00"),
        }

    eff_qty = qty_int - max(0, refunded_qty)
    ratio = (Decimal(eff_qty) / Decimal(qty_int)) if eff_qty < qty_int else Decimal("1")

    s_total = to_decimal(sale.total)
    s_taxable = to_decimal(sale.taxable_value)
    s_cgst = to_decimal(sale.cgst_amount)
    s_sgst = to_decimal(sale.sgst_amount)
    s_igst = to_decimal(sale.igst_amount)
    s_tax = s_cgst + s_sgst + s_igst

    if s_taxable > Decimal("0.00"):
        s_net_rev = s_taxable
        s_gross = s_total if s_total >= s_net_rev else (s_net_rev + s_tax)
    else:
        s_net_rev = s_total
        s_gross = s_total + s_tax

    s_cogs = to_decimal(sale.cogs_total)
    if s_cogs == Decimal("0.00"):
        u_cost = to_decimal(sale.unit_cost)
        if u_cost == Decimal("0.00") and prod_obj:
            u_cost = to_decimal(prod_obj.purchase_cost)
        s_cogs = (u_cost * Decimal(qty_int)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

    if ratio < Decimal("1"):
        s_gross = (s_gross * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        s_net_rev = (s_net_rev * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        s_cgst = (s_cgst * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        s_sgst = (s_sgst * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        s_igst = (s_igst * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        s_tax = s_cgst + s_sgst + s_igst
        s_cogs = (s_cogs * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

    return {
        "qty": eff_qty,
        "gross": s_gross,
        "net_rev": s_net_rev,
        "tax": s_tax,
        "cgst": s_cgst,
        "sgst": s_sgst,
        "igst": s_igst,
        "cogs": s_cogs,
        "gross_profit": s_net_rev - s_cogs,
    }


def _calc_pct(num: Decimal, den: Decimal) -> float:
    """Compute a 2-decimal percentage safely without ZeroDivisionError."""
    if den <= Decimal("0.00"):
        return 0.0
    return float(((num / den) * Decimal(100)).quantize(TWOPLACES, rounding=ROUND_HALF_UP))


def get_product_profit_analysis(
    start_date=None,
    end_date=None,
    period=None,
    category=None,
    sort_by="gross_profit",
    sort_dir="desc",
    search=None,
):
    """
    Generate detailed SKU/product-wise profitability analysis:
    - Net revenue, COGS, gross profit, gross margin %, average selling price vs cost
    - Product-level shrinkage/write-off losses & net product profit
    - Revenue share %, profit contribution share %, current stock valuation, & performance tier
    """
    s_date, e_date, period_label = _resolve_pnl_date_range(start_date, end_date, period)
    cat_filter = str(category or "").strip()
    search_q = str(search or "").strip().lower()

    with get_db() as db:
        all_products = db.query(Product).all()
        prod_map = {p.name: p for p in all_products}

        sales_q = db.query(Sale)
        if s_date:
            sales_q = sales_q.filter(Sale.sold_at >= f"{s_date} 00:00:00")
        if e_date:
            sales_q = sales_q.filter(Sale.sold_at <= f"{e_date} 23:59:59")
        sales = sales_q.all()

        shrink_movs = db.query(InventoryMovement).filter(
            InventoryMovement.movement_type.in_(["write_off", "recall"])
        ).all()
        if s_date or e_date:
            shrink_movs = [
                m for m in shrink_movs
                if (not s_date or (m.created_at and m.created_at.strftime("%Y-%m-%d") >= s_date))
                and (not e_date or (m.created_at and m.created_at.strftime("%Y-%m-%d") <= e_date))
            ]

        sku_data = {}
        # Initialize with active catalog products so dead/unsold stock is also visible
        for p in all_products:
            if p.is_active != 1:
                continue
            sku_data[p.name] = {
                "item_name": p.name,
                "display_name": p.name.capitalize(),
                "sku": p.sku or f"GP-{p.id:05d}",
                "category": p.category or "General",
                "current_price": to_decimal(p.price),
                "current_cost": to_decimal(p.purchase_cost),
                "current_stock": int(p.stock or 0),
                "units_sold": 0,
                "orders_set": set(),
                "gross_sales": Decimal("0.00"),
                "tax_collected": Decimal("0.00"),
                "net_revenue": Decimal("0.00"),
                "cogs": Decimal("0.00"),
                "shrinkage_units": 0,
                "shrinkage_loss": Decimal("0.00"),
            }

        for s in sales:
            prod_obj = prod_map.get(s.item_name)
            if s.item_name not in sku_data:
                sku_data[s.item_name] = {
                    "item_name": s.item_name,
                    "display_name": s.item_name.capitalize(),
                    "sku": prod_obj.sku if prod_obj and prod_obj.sku else "ARCHIVED",
                    "category": (prod_obj.category if prod_obj and prod_obj.category else "General"),
                    "current_price": to_decimal(prod_obj.price if prod_obj else s.unit_price),
                    "current_cost": to_decimal(prod_obj.purchase_cost if prod_obj else s.unit_cost),
                    "current_stock": int(prod_obj.stock or 0) if prod_obj else 0,
                    "units_sold": 0,
                    "orders_set": set(),
                    "gross_sales": Decimal("0.00"),
                    "tax_collected": Decimal("0.00"),
                    "net_revenue": Decimal("0.00"),
                    "cogs": Decimal("0.00"),
                    "shrinkage_units": 0,
                    "shrinkage_loss": Decimal("0.00"),
                }

            fin = _extract_sale_financials(s, prod_obj)
            if fin["qty"] <= 0:
                continue
            entry = sku_data[s.item_name]
            entry["units_sold"] += fin["qty"]
            entry["orders_set"].add(s.invoice_number or f"{s.session_id}:{s.sold_at}")
            entry["gross_sales"] += fin["gross"]
            entry["tax_collected"] += fin["tax"]
            entry["net_revenue"] += fin["net_rev"]
            entry["cogs"] += fin["cogs"]

        for m in shrink_movs:
            prod_obj = prod_map.get(m.product_name)
            if m.product_name not in sku_data:
                continue
            lost_qty = abs(int(m.quantity_delta or 0))
            u_cost = to_decimal(m.unit_cost)
            if u_cost == Decimal("0.00") and prod_obj:
                u_cost = to_decimal(prod_obj.purchase_cost)
            loss_amt = (u_cost * Decimal(lost_qty)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            sku_data[m.product_name]["shrinkage_units"] += lost_qty
            sku_data[m.product_name]["shrinkage_loss"] += loss_amt

        total_net_rev = Decimal("0.00")
        total_cogs = Decimal("0.00")
        total_gross_profit = Decimal("0.00")
        total_shrinkage = Decimal("0.00")
        total_net_prod_profit = Decimal("0.00")

        filtered_entries = []
        for entry in sku_data.values():
            if cat_filter and entry["category"] != cat_filter:
                continue
            if search_q and (
                search_q not in entry["item_name"].lower()
                and search_q not in entry["sku"].lower()
                and search_q not in entry["category"].lower()
            ):
                continue
            filtered_entries.append(entry)

            gp = entry["net_revenue"] - entry["cogs"]
            net_p = gp - entry["shrinkage_loss"]
            total_net_rev += entry["net_revenue"]
            total_cogs += entry["cogs"]
            total_gross_profit += gp
            total_shrinkage += entry["shrinkage_loss"]
            total_net_prod_profit += net_p

        products_out = []
        sold_units_list = [e["units_sold"] for e in filtered_entries if e["units_sold"] > 0]
        avg_volume = (sum(sold_units_list) / len(sold_units_list)) if sold_units_list else 0

        profitable_count = 0
        low_or_loss_count = 0
        unsold_count = 0

        for entry in filtered_entries:
            u_sold = entry["units_sold"]
            net_rev = entry["net_revenue"]
            cogs = entry["cogs"]
            gp = net_rev - cogs
            shrink = entry["shrinkage_loss"]
            net_p = gp - shrink

            gross_margin_pct = _calc_pct(gp, net_rev)
            net_margin_pct = _calc_pct(net_p, net_rev)

            avg_sell = (net_rev / Decimal(u_sold)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if u_sold > 0 else entry["current_price"]
            avg_cost = (cogs / Decimal(u_sold)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if u_sold > 0 else entry["current_cost"]
            profit_per_unit = (gp / Decimal(u_sold)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if u_sold > 0 else (entry["current_price"] - entry["current_cost"])

            stock_cost_val = (entry["current_cost"] * Decimal(entry["current_stock"])).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            stock_retail_val = (entry["current_price"] * Decimal(entry["current_stock"])).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

            if u_sold == 0:
                tier = "NO_SALES"
                unsold_count += 1
            elif net_p <= Decimal("0.00") or gross_margin_pct < 10.0:
                tier = "LOW_MARGIN_WATCH"
                low_or_loss_count += 1
            elif u_sold >= avg_volume and gross_margin_pct >= 20.0:
                tier = "STAR"
                profitable_count += 1
            elif gross_margin_pct >= 25.0:
                tier = "HIGH_MARGIN_NICHE"
                profitable_count += 1
            else:
                tier = "VOLUME_DRIVER"
                profitable_count += 1

            products_out.append({
                "item_name": entry["item_name"],
                "display_name": entry["display_name"],
                "sku": entry["sku"],
                "category": entry["category"],
                "units_sold": u_sold,
                "orders_count": len(entry["orders_set"]),
                "avg_selling_price": float(avg_sell),
                "avg_unit_cost": float(avg_cost),
                "profit_per_unit": float(profit_per_unit),
                "gross_sales": float(entry["gross_sales"]),
                "tax_collected": float(entry["tax_collected"]),
                "net_revenue": float(net_rev),
                "net_revenue_paise": to_paise(net_rev),
                "cogs": float(cogs),
                "cogs_paise": to_paise(cogs),
                "gross_profit": float(gp),
                "gross_profit_paise": to_paise(gp),
                "gross_margin_pct": gross_margin_pct,
                "shrinkage_units": entry["shrinkage_units"],
                "shrinkage_loss": float(shrink),
                "shrinkage_loss_paise": to_paise(shrink),
                "net_product_profit": float(net_p),
                "net_product_profit_paise": to_paise(net_p),
                "net_margin_pct": net_margin_pct,
                "revenue_share_pct": _calc_pct(net_rev, total_net_rev),
                "profit_share_pct": _calc_pct(gp, total_gross_profit) if total_gross_profit > Decimal("0.00") else 0.0,
                "current_stock": entry["current_stock"],
                "stock_cost_value": float(stock_cost_val),
                "stock_retail_value": float(stock_retail_val),
                "potential_stock_profit": float(stock_retail_val - stock_cost_val),
                "performance_tier": tier,
            })

        valid_sorts = {
            "gross_profit", "net_product_profit", "gross_margin_pct", "margin_pct",
            "net_revenue", "revenue", "units_sold", "cogs", "shrinkage_loss", "display_name"
        }
        sort_key = sort_by if sort_by in valid_sorts else "gross_profit"
        if sort_key == "margin_pct":
            sort_key = "gross_margin_pct"
        elif sort_key == "revenue":
            sort_key = "net_revenue"

        reverse_sort = str(sort_dir or "desc").lower() != "asc"
        products_out.sort(key=lambda r: r[sort_key], reverse=reverse_sort)

        sold_items = [p for p in products_out if p["units_sold"] > 0]
        top_profit_item = max(sold_items, key=lambda x: x["gross_profit"], default=None)
        top_margin_item = max(sold_items, key=lambda x: x["gross_margin_pct"], default=None)
        highest_shrink_item = max(products_out, key=lambda x: x["shrinkage_loss"], default=None)
        if highest_shrink_item and highest_shrink_item["shrinkage_loss"] <= 0:
            highest_shrink_item = None

        categories = sorted({p["category"] for p in sku_data.values()})

        return {
            "success": True,
            "period": {
                "label": period_label,
                "start_date": s_date or "All time",
                "end_date": e_date or "Present",
                "preset": period or "custom",
            },
            "summary": {
                "total_products_analyzed": len(products_out),
                "products_with_sales": len(sold_items),
                "profitable_count": profitable_count,
                "low_or_loss_margin_count": low_or_loss_count,
                "unsold_count": unsold_count,
                "total_net_revenue": float(total_net_rev),
                "total_net_revenue_paise": to_paise(total_net_rev),
                "total_cogs": float(total_cogs),
                "total_cogs_paise": to_paise(total_cogs),
                "total_gross_profit": float(total_gross_profit),
                "total_gross_profit_paise": to_paise(total_gross_profit),
                "total_shrinkage_loss": float(total_shrinkage),
                "total_shrinkage_loss_paise": to_paise(total_shrinkage),
                "total_net_product_profit": float(total_net_prod_profit),
                "total_net_product_profit_paise": to_paise(total_net_prod_profit),
                "overall_gross_margin_pct": _calc_pct(total_gross_profit, total_net_rev),
                "top_profit_product": top_profit_item,
                "top_margin_product": top_margin_item,
                "highest_shrinkage_product": highest_shrink_item,
            },
            "categories": categories,
            "products": products_out,
        }


def _period_bucket_for_date(date_str: str, granularity: str):
    """Map a YYYY-MM-DD date string to (bucket_key, label, start_date, end_date)."""
    try:
        d_obj = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
    except Exception:
        d_obj = date.today()

    g = str(granularity or "daily").strip().lower()
    if g == "weekly":
        iso_year, iso_week, _ = d_obj.isocalendar()
        week_start = d_obj - timedelta(days=d_obj.weekday())
        week_end = week_start + timedelta(days=6)
        key = f"{iso_year}-W{iso_week:02d}"
        label = f"{key} ({week_start.strftime('%d %b')}–{week_end.strftime('%d %b')})"
        return key, label, week_start.strftime("%Y-%m-%d"), week_end.strftime("%Y-%m-%d")
    if g == "monthly":
        key = d_obj.strftime("%Y-%m")
        label = d_obj.strftime("%b %Y")
        next_month = (d_obj.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_end = next_month - timedelta(days=1)
        return key, label, d_obj.replace(day=1).strftime("%Y-%m-%d"), month_end.strftime("%Y-%m-%d")

    key = d_obj.strftime("%Y-%m-%d")
    return key, key, key, key


def get_periodic_financial_reports(granularity="daily", start_date=None, end_date=None, limit=60):
    """
    Generate chronological Daily, Weekly, or Monthly Financial Reports:
    - Exact Decimal & integer paise accounting per period bucket
    - Revenue, Tax Split (CGST/SGST/IGST), COGS, Gross Profit & Margin %
    - Operating Expenses (OPEX), Shrinkage Losses, Net Profit & Margin %
    - Payment tender distribution (Cash / UPI / Card), Average Order Value, and Period-over-Period Growth %
    """
    g = str(granularity or "daily").strip().lower()
    if g not in ("daily", "weekly", "monthly"):
        g = "daily"

    s_clean = str(start_date).strip() if start_date else None
    e_clean = str(end_date).strip() if end_date else None
    max_rows = min(max(int(limit or 60), 1), 365)

    with get_db() as db:
        prod_map = {p.name: p for p in db.query(Product).all()}

        sales_q = db.query(Sale)
        if s_clean:
            sales_q = sales_q.filter(Sale.sold_at >= f"{s_clean} 00:00:00")
        if e_clean:
            sales_q = sales_q.filter(Sale.sold_at <= f"{e_clean} 23:59:59")
        sales = sales_q.order_by(Sale.sold_at.asc()).all()

        exp_q = db.query(OperatingExpense)
        if s_clean:
            exp_q = exp_q.filter(OperatingExpense.expense_date >= s_clean)
        if e_clean:
            exp_q = exp_q.filter(OperatingExpense.expense_date <= e_clean)
        expenses = exp_q.all()

        shrink_movs = db.query(InventoryMovement).filter(
            InventoryMovement.movement_type.in_(["write_off", "recall"])
        ).all()
        if s_clean or e_clean:
            shrink_movs = [
                m for m in shrink_movs
                if (not s_clean or (m.created_at and m.created_at.strftime("%Y-%m-%d") >= s_clean))
                and (not e_clean or (m.created_at and m.created_at.strftime("%Y-%m-%d") <= e_clean))
            ]

        buckets = {}

        def _ensure_bucket(date_str):
            b_key, b_label, b_start, b_end = _period_bucket_for_date(date_str, g)
            if b_key not in buckets:
                buckets[b_key] = {
                    "period_key": b_key,
                    "label": b_label,
                    "period_start": b_start,
                    "period_end": b_end,
                    "orders_set": set(),
                    "units_sold": 0,
                    "gross_sales": Decimal("0.00"),
                    "tax_collected": Decimal("0.00"),
                    "cgst": Decimal("0.00"),
                    "sgst": Decimal("0.00"),
                    "igst": Decimal("0.00"),
                    "net_revenue": Decimal("0.00"),
                    "cogs": Decimal("0.00"),
                    "operating_expenses": Decimal("0.00"),
                    "shrinkage_loss": Decimal("0.00"),
                    "payments": {"Cash": Decimal("0.00"), "UPI": Decimal("0.00"), "Card": Decimal("0.00")},
                }
            return buckets[b_key]

        for s in sales:
            fin = _extract_sale_financials(s, prod_map.get(s.item_name))
            if fin["qty"] <= 0:
                continue
            d_str = (s.sold_at or "")[:10] or date.today().strftime("%Y-%m-%d")
            b = _ensure_bucket(d_str)
            b["orders_set"].add(s.invoice_number or f"{s.session_id}:{s.sold_at}")
            b["units_sold"] += fin["qty"]
            b["gross_sales"] += fin["gross"]
            b["tax_collected"] += fin["tax"]
            b["cgst"] += fin["cgst"]
            b["sgst"] += fin["sgst"]
            b["igst"] += fin["igst"]
            b["net_revenue"] += fin["net_rev"]
            b["cogs"] += fin["cogs"]
            pm = s.payment_method or "Cash"
            b["payments"][pm] = b["payments"].get(pm, Decimal("0.00")) + fin["gross"]

        for exp in expenses:
            b = _ensure_bucket(exp.expense_date or date.today().strftime("%Y-%m-%d"))
            b["operating_expenses"] += to_decimal(exp.amount)

        for m in shrink_movs:
            m_day = m.created_at.strftime("%Y-%m-%d") if m.created_at else date.today().strftime("%Y-%m-%d")
            b = _ensure_bucket(m_day)
            lost_qty = abs(int(m.quantity_delta or 0))
            u_cost = to_decimal(m.unit_cost)
            if u_cost == Decimal("0.00") and prod_map.get(m.product_name):
                u_cost = to_decimal(prod_map[m.product_name].purchase_cost)
            b["shrinkage_loss"] += (u_cost * Decimal(lost_qty)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

        sorted_keys = sorted(buckets.keys())[-max_rows:]
        periods_chron = []

        prev_rev = None
        prev_net_profit = None
        for k in sorted_keys:
            b = buckets[k]
            orders_count = len(b["orders_set"])
            net_rev = b["net_revenue"]
            cogs = b["cogs"]
            gp = net_rev - cogs
            opex = b["operating_expenses"]
            shrink = b["shrinkage_loss"]
            net_profit = gp - opex - shrink
            aov = (net_rev / Decimal(orders_count)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if orders_count > 0 else Decimal("0.00")

            rev_growth_pct = None
            if prev_rev is not None and prev_rev > Decimal("0.00"):
                rev_growth_pct = _calc_pct(net_rev - prev_rev, prev_rev)

            net_profit_growth_pct = None
            if prev_net_profit is not None and prev_net_profit != Decimal("0.00"):
                denom = abs(prev_net_profit)
                net_profit_growth_pct = float((((net_profit - prev_net_profit) / denom) * Decimal(100)).quantize(TWOPLACES, rounding=ROUND_HALF_UP))

            periods_chron.append({
                "period_key": b["period_key"],
                "label": b["label"],
                "period_start": b["period_start"],
                "period_end": b["period_end"],
                "orders_count": orders_count,
                "units_sold": b["units_sold"],
                "gross_sales": float(b["gross_sales"]),
                "gross_sales_paise": to_paise(b["gross_sales"]),
                "tax_collected": float(b["tax_collected"]),
                "tax_collected_paise": to_paise(b["tax_collected"]),
                "cgst": float(b["cgst"]),
                "sgst": float(b["sgst"]),
                "igst": float(b["igst"]),
                "net_revenue": float(net_rev),
                "net_revenue_paise": to_paise(net_rev),
                "cogs": float(cogs),
                "cogs_paise": to_paise(cogs),
                "gross_profit": float(gp),
                "gross_profit_paise": to_paise(gp),
                "gross_margin_pct": _calc_pct(gp, net_rev),
                "operating_expenses": float(opex),
                "operating_expenses_paise": to_paise(opex),
                "shrinkage_loss": float(shrink),
                "shrinkage_loss_paise": to_paise(shrink),
                "net_profit": float(net_profit),
                "net_profit_paise": to_paise(net_profit),
                "net_margin_pct": _calc_pct(net_profit, net_rev),
                "avg_order_value": float(aov),
                "payment_breakdown": {pm_k: float(pm_v) for pm_k, pm_v in b["payments"].items()},
                "revenue_growth_pct": rev_growth_pct,
                "net_profit_growth_pct": net_profit_growth_pct,
            })
            prev_rev = net_rev
            prev_net_profit = net_profit

        tot_gross_sales = sum((to_decimal(r["gross_sales"]) for r in periods_chron), Decimal("0.00"))
        tot_tax = sum((to_decimal(r["tax_collected"]) for r in periods_chron), Decimal("0.00"))
        tot_net_rev = sum((to_decimal(r["net_revenue"]) for r in periods_chron), Decimal("0.00"))
        tot_cogs = sum((to_decimal(r["cogs"]) for r in periods_chron), Decimal("0.00"))
        tot_gp = tot_net_rev - tot_cogs
        tot_opex = sum((to_decimal(r["operating_expenses"]) for r in periods_chron), Decimal("0.00"))
        tot_shrink = sum((to_decimal(r["shrinkage_loss"]) for r in periods_chron), Decimal("0.00"))
        tot_net_profit = tot_gp - tot_opex - tot_shrink
        tot_orders = sum(r["orders_count"] for r in periods_chron)
        tot_units = sum(r["units_sold"] for r in periods_chron)

        n_periods = len(periods_chron)
        avg_rev = (tot_net_rev / Decimal(n_periods)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if n_periods > 0 else Decimal("0.00")
        avg_profit = (tot_net_profit / Decimal(n_periods)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if n_periods > 0 else Decimal("0.00")

        best_period = max(periods_chron, key=lambda r: r["net_profit"], default=None)
        worst_period = min(periods_chron, key=lambda r: r["net_profit"], default=None)

        return {
            "success": True,
            "granularity": g,
            "filter": {
                "start_date": s_clean or "All time",
                "end_date": e_clean or "Present",
                "periods_count": n_periods,
            },
            "totals": {
                "periods_count": n_periods,
                "orders_count": tot_orders,
                "units_sold": tot_units,
                "gross_sales": float(tot_gross_sales),
                "gross_sales_paise": to_paise(tot_gross_sales),
                "tax_collected": float(tot_tax),
                "tax_collected_paise": to_paise(tot_tax),
                "net_revenue": float(tot_net_rev),
                "net_revenue_paise": to_paise(tot_net_rev),
                "cogs": float(tot_cogs),
                "cogs_paise": to_paise(tot_cogs),
                "gross_profit": float(tot_gp),
                "gross_profit_paise": to_paise(tot_gp),
                "gross_margin_pct": _calc_pct(tot_gp, tot_net_rev),
                "operating_expenses": float(tot_opex),
                "operating_expenses_paise": to_paise(tot_opex),
                "shrinkage_loss": float(tot_shrink),
                "shrinkage_loss_paise": to_paise(tot_shrink),
                "net_profit": float(tot_net_profit),
                "net_profit_paise": to_paise(tot_net_profit),
                "net_margin_pct": _calc_pct(tot_net_profit, tot_net_rev),
                "avg_period_revenue": float(avg_rev),
                "avg_period_net_profit": float(avg_profit),
                "best_period": best_period,
                "worst_period": worst_period,
            },
            "periods": list(reversed(periods_chron)),
            "chart_series": periods_chron,
        }


# ── Refund & Cancellation Management Engine ──────────────────────────
REFUND_ACTIONS = ("full_cancellation", "partial_refund", "full_refund")
REFUND_METHODS = ("Cash", "UPI", "Card", "Store Credit", "Original Mode")


def process_invoice_refund_or_cancel(
    invoice_identifier,
    action_type="full_cancellation",
    items=None,
    reason="Customer request",
    refund_method=None,
    restock_items=True,
    actor="Admin",
):
    """
    Atomically process an invoice cancellation or full/partial item refund:
    1. Locks Invoice, associated Sale lines, Products, and Batches
    2. Validates remaining refundable quantities per item
    3. Reverses revenue, GST tax pools (CGST/SGST/IGST), and COGS with exact Decimal math
    4. Restores inventory & batches if restock_items=True, logging InventoryMovement audit trail
    5. Issues an immutable Credit Note / RefundRecord (CN-YYYYMM-XXXX)
    """
    action = str(action_type or "full_cancellation").strip().lower()
    if action not in REFUND_ACTIONS:
        return {"success": False, "message": f"Invalid action_type. Must be one of {REFUND_ACTIONS}."}

    clean_reason = str(reason or "").strip() or "Customer request"
    do_restock = bool(restock_items)

    with get_db() as db:
        if str(invoice_identifier).isdigit():
            invoice = db.query(Invoice).filter(Invoice.id == int(invoice_identifier)).with_for_update().first()
        else:
            invoice = db.query(Invoice).filter(
                Invoice.invoice_number == str(invoice_identifier or "").strip()
            ).with_for_update().first()

        if not invoice:
            return {"success": False, "message": "Invoice not found.", "status": 404}

        if invoice.status == "cancelled" or invoice.refund_status in ("cancelled", "full_refund"):
            return {
                "success": False,
                "message": f"Invoice {invoice.invoice_number} is already {invoice.refund_status or invoice.status}.",
                "status": 400,
            }

        sale_lines = db.query(Sale).filter(Sale.invoice_number == invoice.invoice_number).with_for_update().all()
        if not sale_lines:
            return {"success": False, "message": f"No sale lines found for invoice {invoice.invoice_number}.", "status": 400}

        if action == "partial_refund" and to_decimal(invoice.refunded_amount) >= to_decimal(invoice.grand_total):
            return {"success": False, "message": "Invoice has already been fully refunded.", "status": 400}

        # Map requested refund quantities
        refund_plan = []
        if action in ("full_cancellation", "full_refund"):
            if action == "full_cancellation" and to_decimal(invoice.refunded_amount) > Decimal("0.00"):
                return {
                    "success": False,
                    "message": "Cannot cancel an invoice that already has partial refunds. Issue a remaining refund instead.",
                    "status": 400,
                }
            for s in sale_lines:
                rem = int(s.qty or 0) - int(s.refunded_qty or 0)
                if rem > 0:
                    refund_plan.append((s, rem))
        else:
            # partial_refund
            if not isinstance(items, list) or not items:
                return {"success": False, "message": "Specify at least one item and quantity for a partial refund.", "status": 400}
            sale_by_name = {s.item_name: s for s in sale_lines}
            seen_names = set()
            for req_it in items:
                iname = str((req_it or {}).get("item_name") or (req_it or {}).get("name") or "").strip().lower()
                if not iname or iname not in sale_by_name:
                    return {"success": False, "message": f"Item '{iname}' is not on invoice {invoice.invoice_number}.", "status": 400}
                if iname in seen_names:
                    return {"success": False, "message": f"Duplicate item '{iname}' in refund request.", "status": 400}
                seen_names.add(iname)
                try:
                    r_qty = int((req_it or {}).get("qty", 0))
                except (TypeError, ValueError):
                    return {"success": False, "message": f"Invalid refund quantity for '{iname}'.", "status": 400}
                sale_line = sale_by_name[iname]
                rem = int(sale_line.qty or 0) - int(sale_line.refunded_qty or 0)
                if r_qty <= 0 or r_qty > rem:
                    return {
                        "success": False,
                        "message": f"Refund quantity for '{iname}' must be between 1 and {rem}.",
                        "status": 400,
                    }
                refund_plan.append((sale_line, r_qty))

        if not refund_plan:
            return {"success": False, "message": "No refundable quantities remain on this invoice.", "status": 400}

        now_dt = datetime.now(timezone.utc)
        existing_cn_count = db.query(RefundRecord).count() + 1
        while True:
            cn_num = f"CN-{now_dt.strftime('%Y%m')}-{existing_cn_count:04d}"
            if not db.query(RefundRecord).filter(RefundRecord.refund_number == cn_num).first():
                break
            existing_cn_count += 1

        tot_taxable_ref = Decimal("0.00")
        tot_cgst_ref = Decimal("0.00")
        tot_sgst_ref = Decimal("0.00")
        tot_igst_ref = Decimal("0.00")
        tot_tax_ref = Decimal("0.00")
        tot_amount_ref = Decimal("0.00")
        tot_cogs_rev = Decimal("0.00")
        refund_items_payload = []

        for sale_line, r_qty in refund_plan:
            orig_qty = int(sale_line.qty or 0)
            ratio = Decimal(r_qty) / Decimal(orig_qty) if orig_qty > 0 else Decimal("0")

            line_gross = to_decimal(sale_line.total)
            line_taxable = to_decimal(sale_line.taxable_value)
            line_cgst = to_decimal(sale_line.cgst_amount)
            line_sgst = to_decimal(sale_line.sgst_amount)
            line_igst = to_decimal(sale_line.igst_amount)
            line_cogs = to_decimal(sale_line.cogs_total)

            if r_qty == orig_qty and int(sale_line.refunded_qty or 0) == 0:
                r_gross = line_gross
                r_taxable = line_taxable
                r_cgst = line_cgst
                r_sgst = line_sgst
                r_igst = line_igst
                r_cogs = line_cogs
            else:
                # Cap final unit refund to exact remaining balance to eliminate rounding remainders
                already_ref = to_decimal(sale_line.refunded_amount)
                if int(sale_line.refunded_qty or 0) + r_qty >= orig_qty:
                    r_gross = max(Decimal("0.00"), line_gross - already_ref)
                else:
                    r_gross = (line_gross * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                r_taxable = (line_taxable * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                r_cgst = (line_cgst * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                r_sgst = (line_sgst * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                r_igst = (line_igst * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                r_cogs = (line_cogs * ratio).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

            r_tax = r_cgst + r_sgst + r_igst
            # Update sale line
            sale_line.refunded_qty = int(sale_line.refunded_qty or 0) + r_qty
            sale_line.refunded_amount = to_decimal(sale_line.refunded_amount) + r_gross
            if action == "full_cancellation":
                sale_line.status = "cancelled"
            elif sale_line.refunded_qty >= orig_qty:
                sale_line.status = "refunded"
            else:
                sale_line.status = "partial_refund"

            tot_taxable_ref += r_taxable
            tot_cgst_ref += r_cgst
            tot_sgst_ref += r_sgst
            tot_igst_ref += r_igst
            tot_tax_ref += r_tax
            tot_amount_ref += r_gross
            tot_cogs_rev += r_cogs

            # Handle inventory & batch restoration
            prod = db.query(Product).filter(Product.name == sale_line.item_name).with_for_update().first()
            unit_cogs = (r_cogs / Decimal(r_qty)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if r_qty > 0 else Decimal("0.00")

            if prod:
                if do_restock:
                    prod.stock += r_qty
                    prod.updated_at = now_dt
                    # Restore to latest non-recalled batch if present
                    target_batch = db.query(ProductBatch).filter(
                        ProductBatch.product_name == prod.name,
                        ProductBatch.status.in_(["active", "depleted"]),
                    ).order_by(desc(ProductBatch.id)).first()
                    if target_batch:
                        target_batch.quantity += r_qty
                        if target_batch.status == "depleted":
                            target_batch.status = "active"
                        target_batch.updated_at = now_dt
                        _sync_product_active_batch(db, prod)

                    mov_type = "cancellation_restock" if action == "full_cancellation" else "refund_restock"
                    db.add(InventoryMovement(
                        product_name=prod.name,
                        quantity_delta=r_qty,
                        quantity_after=prod.stock,
                        movement_type=mov_type,
                        unit_cost=unit_cogs,
                        reason=f"{action.replace('_', ' ').title()}: {clean_reason}",
                        reference=f"{cn_num} / {invoice.invoice_number}",
                    ))
                else:
                    db.add(InventoryMovement(
                        product_name=prod.name,
                        quantity_delta=0,
                        quantity_after=prod.stock,
                        movement_type="refund_damaged",
                        unit_cost=unit_cogs,
                        reason=f"Non-restock return ({clean_reason})",
                        reference=f"{cn_num} / {invoice.invoice_number}",
                    ))

            refund_items_payload.append({
                "item_name": sale_line.item_name,
                "display_name": sale_line.item_name.capitalize(),
                "qty": r_qty,
                "unit_price": float(to_decimal(sale_line.unit_price)),
                "taxable_value": float(r_taxable),
                "cgst_amount": float(r_cgst),
                "sgst_amount": float(r_sgst),
                "igst_amount": float(r_igst),
                "tax_amount": float(r_tax),
                "total": float(r_gross),
                "total_paise": to_paise(r_gross),
                "cogs_reversed": float(r_cogs),
                "restocked": do_restock,
            })

        # Update Invoice status & refunded balances
        new_inv_refunded = to_decimal(invoice.refunded_amount) + tot_amount_ref
        inv_grand = to_decimal(invoice.grand_total)
        invoice.refunded_amount = min(inv_grand, new_inv_refunded)

        all_lines_done = all(int(s.refunded_qty or 0) >= int(s.qty or 0) for s in sale_lines)
        if action == "full_cancellation":
            invoice.status = "cancelled"
            invoice.refund_status = "cancelled"
            invoice.cancelled_at = now_dt
            invoice.cancel_reason = clean_reason[:255]
        elif all_lines_done or invoice.refunded_amount >= inv_grand:
            invoice.status = "refunded"
            invoice.refund_status = "full_refund"
            invoice.cancelled_at = now_dt
            invoice.cancel_reason = clean_reason[:255]
        else:
            invoice.refund_status = "partial_refund"

        if invoice.status in ("cancelled", "refunded"):
            linked_upi = db.query(UpiTransaction).filter(
                UpiTransaction.invoice_number == invoice.invoice_number,
                UpiTransaction.status == "paid",
            ).all()
            for utx in linked_upi:
                utx.status = "refunded"
                utx.updated_at = now_dt

        clean_method = str(refund_method or invoice.payment_method or "Cash").strip()
        if clean_method == "Original Mode":
            clean_method = invoice.payment_method or "Cash"
        if clean_method not in REFUND_METHODS:
            clean_method = invoice.payment_method or "Cash"

        refund_rec = RefundRecord(
            refund_number=cn_num,
            invoice_number=invoice.invoice_number,
            invoice_id=invoice.id,
            action_type=action,
            customer_id=invoice.customer_id,
            customer_name=invoice.customer_name or "Walk-in Customer",
            reason=clean_reason[:255],
            refund_method=clean_method,
            restock_items=1 if do_restock else 0,
            items_json=json.dumps(refund_items_payload),
            taxable_refunded=tot_taxable_ref,
            cgst_refunded=tot_cgst_ref,
            sgst_refunded=tot_sgst_ref,
            igst_refunded=tot_igst_ref,
            total_tax_refunded=tot_tax_ref,
            total_refund_amount=tot_amount_ref,
            cogs_reversed=tot_cogs_rev,
            status="completed",
            processed_by=str(actor or "Admin")[:100],
        )
        db.add(refund_rec)
        db.flush()

        return {
            "success": True,
            "message": f"Processed {action.replace('_', ' ')} ({cn_num}) for invoice {invoice.invoice_number}: ₹{float(tot_amount_ref):.2f} refunded.",
            "refund": refund_rec.to_dict(),
            "invoice": invoice.to_dict(),
        }


def get_refunds(limit=100, action_type=None, search=None, start_date=None, end_date=None):
    """Retrieve Refund & Cancellation ledger along with aggregate financial summary."""
    with get_db() as db:
        query = db.query(RefundRecord)
        if action_type:
            query = query.filter(RefundRecord.action_type == str(action_type).strip().lower())
        if search:
            q = f"%{str(search).strip()}%"
            query = query.filter(
                (RefundRecord.refund_number.ilike(q)) |
                (RefundRecord.invoice_number.ilike(q)) |
                (RefundRecord.customer_name.ilike(q)) |
                (RefundRecord.reason.ilike(q))
            )
        if start_date:
            query = query.filter(RefundRecord.created_at >= f"{str(start_date).strip()} 00:00:00")
        if end_date:
            query = query.filter(RefundRecord.created_at <= f"{str(end_date).strip()} 23:59:59")

        rows = query.order_by(desc(RefundRecord.id)).limit(min(max(int(limit or 100), 1), 500)).all()
        items = [r.to_dict() for r in rows]

        tot_refunded = Decimal("0.00")
        tot_tax_rev = Decimal("0.00")
        tot_cogs_rev = Decimal("0.00")
        tot_units = 0
        cancellations_cnt = 0
        partial_cnt = 0
        full_refund_cnt = 0

        for r in items:
            tot_refunded += to_decimal(r["total_refund_amount"])
            tot_tax_rev += to_decimal(r["total_tax_refunded"])
            tot_cogs_rev += to_decimal(r["cogs_reversed"])
            tot_units += int(r.get("units_refunded", 0))
            if r["action_type"] == "full_cancellation":
                cancellations_cnt += 1
            elif r["action_type"] == "partial_refund":
                partial_cnt += 1
            else:
                full_refund_cnt += 1

        return {
            "success": True,
            "refunds": items,
            "summary": {
                "total_refunds_count": len(items),
                "full_cancellations_count": cancellations_cnt,
                "partial_refunds_count": partial_cnt,
                "full_refunds_count": full_refund_cnt,
                "total_refunded_amount": float(tot_refunded),
                "total_refunded_paise": to_paise(tot_refunded),
                "total_tax_reversed": float(tot_tax_rev),
                "total_tax_reversed_paise": to_paise(tot_tax_rev),
                "total_cogs_reversed": float(tot_cogs_rev),
                "total_restocked_units": tot_units,
            },
        }


def get_refund_by_identifier(identifier):
    """Fetch a single refund/credit note by numeric ID or refund_number (CN-...)."""
    with get_db() as db:
        if str(identifier).isdigit():
            rec = db.query(RefundRecord).filter(RefundRecord.id == int(identifier)).first()
        else:
            rec = db.query(RefundRecord).filter(RefundRecord.refund_number == str(identifier or "").strip()).first()
        return rec.to_dict() if rec else None


def cancel_customer_order(invoice_identifier, customer_id, reason="Cancelled by customer"):
    """Allow an authenticated customer to cancel their own un-refunded order/invoice."""
    if not customer_id:
        return {"success": False, "message": "Customer authentication required.", "status": 401}

    with get_db() as db:
        if str(invoice_identifier).isdigit():
            inv = db.query(Invoice).filter(Invoice.id == int(invoice_identifier)).first()
        else:
            inv = db.query(Invoice).filter(Invoice.invoice_number == str(invoice_identifier or "").strip()).first()
        if not inv:
            return {"success": False, "message": "Order invoice not found.", "status": 404}
        if inv.customer_id != int(customer_id):
            return {"success": False, "message": "Access denied: invoice belongs to another account.", "status": 403}
        actor_name = inv.customer_name or f"Customer #{customer_id}"
        inv_num = inv.invoice_number

    return process_invoice_refund_or_cancel(
        invoice_identifier=inv_num,
        action_type="full_cancellation",
        reason=reason or "Cancelled by customer",
        refund_method="Original Mode",
        restock_items=True,
        actor=actor_name,
    )


def get_suppliers():
    with get_db() as db:
        return [s.to_dict() for s in db.query(Supplier).order_by(Supplier.name.asc()).all()]


def save_supplier(data, supplier_id=None):
    name = str((data or {}).get("name") or "").strip()
    if not name:
        return {"success": False, "message": "Supplier name is required."}
    if len(name) > 120:
        return {"success": False, "message": "Supplier name must be 120 characters or fewer."}
    email = str((data or {}).get("email") or "").strip().lower()
    phone = str((data or {}).get("phone") or "").strip()
    if email and ("@" not in email or "." not in email.rsplit("@", 1)[-1]):
        return {"success": False, "message": "Enter a valid supplier email address."}
    if phone and len(phone) < 7:
        return {"success": False, "message": "Enter a valid supplier phone number."}
    with get_db() as db:
        supplier = db.query(Supplier).filter(Supplier.id == int(supplier_id)).first() if supplier_id else None
        if not supplier:
            if db.query(Supplier).filter(func.lower(Supplier.name) == name.lower()).first():
                return {"success": False, "message": "A supplier with that name already exists."}
            supplier = Supplier(name=name)
            db.add(supplier)
        for field in ("name", "contact_name", "email", "phone", "address"):
            if field in data:
                value = email if field == "email" else phone if field == "phone" else str(data[field] or "").strip()
                setattr(supplier, field, value or None)
        supplier.is_active = 1
        db.flush()
        return {"success": True, "supplier": supplier.to_dict(), "message": "Supplier saved."}


def deactivate_supplier(supplier_id):
    with get_db() as db:
        supplier = db.query(Supplier).filter(Supplier.id == int(supplier_id)).first()
        if not supplier:
            return {"success": False, "message": "Supplier not found."}
        supplier.is_active = 0
        return {"success": True, "message": "Supplier deactivated."}


def get_purchase_orders():
    with get_db() as db:
        orders = db.query(PurchaseOrder).order_by(desc(PurchaseOrder.id)).all()
        suppliers = {s.id: s.name for s in db.query(Supplier).all()}
        pay_rows = db.query(SupplierPayment).filter(SupplierPayment.status == "completed").all()
        paid_by_po = {}
        for p in pay_rows:
            if p.purchase_order_id:
                paid_by_po[p.purchase_order_id] = paid_by_po.get(p.purchase_order_id, Decimal("0.00")) + to_decimal(p.amount)

        out = []
        for order in orders:
            lines = [line.to_dict() for line in db.query(PurchaseOrderLine).filter(PurchaseOrderLine.purchase_order_id == order.id).all()]
            d = order.to_dict(suppliers.get(order.supplier_id, "Unknown supplier"), lines)
            po_total = sum((Decimal(int(l["ordered_qty"])) * to_decimal(l["unit_cost"]) for l in lines), Decimal("0.00")).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            rec_total = sum((Decimal(int(l["received_qty"])) * to_decimal(l["unit_cost"]) for l in lines), Decimal("0.00")).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            paid_dec = paid_by_po.get(order.id, Decimal("0.00")).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            bal_dec = max(Decimal("0.00"), po_total - paid_dec).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            if po_total == Decimal("0.00") or paid_dec >= po_total:
                p_status = "paid" if paid_dec > Decimal("0.00") else "unpaid"
            elif paid_dec > Decimal("0.00"):
                p_status = "partial"
            else:
                p_status = "unpaid"
            d["total_cost"] = float(po_total)
            d["total_cost_paise"] = to_paise(po_total)
            d["received_cost"] = float(rec_total)
            d["paid_amount"] = float(paid_dec)
            d["paid_amount_paise"] = to_paise(paid_dec)
            d["balance_due"] = float(bal_dec)
            d["balance_due_paise"] = to_paise(bal_dec)
            d["payment_status"] = p_status
            out.append(d)
        return out


def create_purchase_order(supplier_id, lines, notes=""):
    try:
        supplier_id = int(supplier_id)
    except (TypeError, ValueError):
        return {"success": False, "message": "Select an active supplier."}
    if not isinstance(lines, list) or not lines:
        return {"success": False, "message": "Add at least one product line to the purchase order."}
    with get_db() as db:
        supplier = db.query(Supplier).filter(Supplier.id == supplier_id, Supplier.is_active == 1).first()
        if not supplier:
            return {"success": False, "message": "Selected supplier is not active."}
        checked = []
        for line in lines:
            name = str(line.get("product_name") or "").strip().lower()
            try:
                qty, cost = int(line.get("ordered_qty")), float(line.get("unit_cost", 0))
            except (TypeError, ValueError):
                return {"success": False, "message": "Each line needs a valid quantity and unit cost."}
            if qty <= 0 or cost < 0:
                return {"success": False, "message": "Ordered quantity must be positive and unit cost cannot be negative."}
            if not db.query(Product).filter(Product.name == name, Product.is_active == 1).first():
                return {"success": False, "message": f"Product '{name}' is not in the active catalog."}
            checked.append((name, qty, cost))
        reference = f"PO-{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        order = PurchaseOrder(supplier_id=supplier_id, reference=reference, notes=str(notes or "").strip()[:255])
        db.add(order); db.flush()
        for name, qty, cost in checked:
            db.add(PurchaseOrderLine(purchase_order_id=order.id, product_name=name, ordered_qty=qty, unit_cost=cost))
        db.flush()
        return {"success": True, "order": order.to_dict(supplier.name, [line.to_dict() for line in db.query(PurchaseOrderLine).filter_by(purchase_order_id=order.id)]), "message": f"Purchase order {reference} created."}


def receive_purchase_order(order_id, receipts):
    if not isinstance(receipts, list) or not receipts:
        return {"success": False, "message": "Enter at least one received quantity."}
    with get_db() as db:
        order = db.query(PurchaseOrder).filter(PurchaseOrder.id == int(order_id)).with_for_update().first()
        if not order or order.status in ("received", "cancelled"):
            return {"success": False, "message": "This purchase order cannot receive stock."}
        lines = {line.id: line for line in db.query(PurchaseOrderLine).filter_by(purchase_order_id=order.id).with_for_update().all()}
        changes = []
        for receipt in receipts:
            try: line_id, qty = int(receipt.get("line_id")), int(receipt.get("received_qty", 0))
            except (TypeError, ValueError): return {"success": False, "message": "Invalid received quantity."}
            if qty == 0: continue
            line = lines.get(line_id)
            if not line or qty < 0 or qty > line.ordered_qty - line.received_qty:
                return {"success": False, "message": "Received quantity exceeds the outstanding order amount."}
            product = db.query(Product).filter(Product.name == line.product_name).with_for_update().first()
            if not product: return {"success": False, "message": f"Product '{line.product_name}' is unavailable."}
            line.received_qty += qty; product.stock += qty; product.purchase_cost = line.unit_cost; product.updated_at = datetime.now(timezone.utc)
            db.add(InventoryMovement(product_name=product.name, quantity_delta=qty, quantity_after=product.stock, movement_type="purchase_receipt", reason=f"Received against {order.reference}", reference=order.reference))

            # Automatically track received stock in ProductBatch
            po_batch_num = f"PO-{order.reference}-{line.id}"
            db.add(ProductBatch(
                product_name=product.name,
                batch_number=po_batch_num,
                quantity=qty,
                initial_quantity=qty,
                purchase_cost=line.unit_cost,
                expiry_date=product.expiry_date,
                status="active",
                notes=f"Auto-receipt from Purchase Order {order.reference}"
            ))
            product.batch_number = po_batch_num
            changes.append(f"{qty} × {product.name}")
        if not changes: return {"success": False, "message": "Enter a quantity greater than zero."}
        order.status = "received" if all(line.received_qty == line.ordered_qty for line in lines.values()) else "partial"
        return {"success": True, "message": f"Received {', '.join(changes)}. Order is now {order.status}."}


# ── Low Stock Notification System API ────────────────────────────────
def get_low_stock_alerts():
    """
    Retrieve all active products currently at or below their configured minimum stock threshold.
    Categorizes alerts by urgency, calculates shortage, and provides suggested reorder amounts.
    """
    with get_db() as db:
        products = db.query(Product).filter(
            Product.is_active == 1,
            Product.stock <= Product.min_stock
        ).order_by(Product.stock.asc()).all()

        alerts = []
        critical_count = 0
        warning_count = 0

        for p in products:
            is_depleted = (p.stock == 0)
            if is_depleted:
                critical_count += 1
                urgency = "CRITICAL"
            elif p.stock <= max(1, p.min_stock // 2):
                critical_count += 1
                urgency = "HIGH"
            else:
                warning_count += 1
                urgency = "MEDIUM"

            shortage = max(0, p.min_stock - p.stock)
            suggested_reorder = max(p.min_stock * 2 - p.stock, 10)

            alerts.append({
                "name": p.name,
                "display_name": p.name.capitalize(),
                "sku": f"GP-{p.name[:3].upper()}",
                "barcode": p.barcode or "",
                "category": p.category or "General",
                "price": float(p.price),
                "stock": int(p.stock),
                "min_stock": int(p.min_stock),
                "shortage": shortage,
                "suggested_reorder": suggested_reorder,
                "urgency": urgency,
                "is_depleted": is_depleted,
                "status_label": "OUT OF STOCK" if is_depleted else "LOW STOCK"
            })

        return {
            "success": True,
            "total_alerts": len(alerts),
            "critical_count": critical_count,
            "warning_count": warning_count,
            "alerts": alerts
        }


def quick_restock_product(name, restock_qty, reference="Quick Restock Alert"):
    """
    Rapidly replenish stock for a low-inventory product.
    Updates product stock and logs an InventoryMovement record.
    """
    clean_name = str(name or "").lower().strip()
    try:
        qty_int = int(restock_qty)
    except (ValueError, TypeError):
        return {"success": False, "message": "Invalid restock quantity."}

    if qty_int <= 0:
        return {"success": False, "message": "Restock quantity must be greater than zero."}

    with get_db() as db:
        prod = db.query(Product).filter(Product.name == clean_name).with_for_update().first()
        if not prod:
            return {"success": False, "message": f"Product '{clean_name.capitalize()}' not found."}

        prod.stock += qty_int
        prod.updated_at = datetime.now(timezone.utc)
        db.add(InventoryMovement(
            product_name=prod.name,
            quantity_delta=qty_int,
            quantity_after=prod.stock,
            movement_type="restock",
            reason="Quick restock alert trigger",
            reference=reference or "Quick Alert"
        ))
        return {
            "success": True,
            "message": f"Successfully restocked {qty_int} units for '{prod.name.capitalize()}'. New stock: {prod.stock}.",
            "product": prod.to_dict()
        }


# ── Expiry Tracking & Alert Operations ──────────────────────────────
def get_expiry_alerts(days_threshold=7):
    """
    Retrieve all products that have an expiry date configured and are either
    already EXPIRED or EXPIRING_SOON (within days_threshold days).
    Provides urgency classification, days remaining, at-risk inventory value,
    and batch numbers for stock management and compliance.
    """
    with get_db() as db:
        products = db.query(Product).filter(
            Product.is_active == 1,
            Product.expiry_date.isnot(None),
            Product.expiry_date != ""
        ).all()

        today = date.today()
        expired_list = []
        expiring_soon_list = []
        total_at_risk_value = 0.0

        for p in products:
            try:
                exp_d = datetime.strptime(str(p.expiry_date).strip(), "%Y-%m-%d").date()
            except Exception:
                continue

            days_remaining = (exp_d - today).days
            inventory_value = round(float(p.price) * int(p.stock), 2)

            if days_remaining < 0:
                status = "EXPIRED"
                urgency = "EXPIRED"
                status_label = f"EXPIRED ({abs(days_remaining)}d ago)"
            elif days_remaining <= 3:
                status = "EXPIRING_SOON"
                urgency = "CRITICAL"
                status_label = f"EXPIRING ({days_remaining}d left)"
            elif days_remaining <= days_threshold:
                status = "EXPIRING_SOON"
                urgency = "WARNING"
                status_label = f"EXPIRING ({days_remaining}d left)"
            else:
                continue  # Fresh / not nearing expiry

            item_info = {
                "name": p.name,
                "display_name": p.name.capitalize(),
                "sku": p.sku or f"GP-{p.id:05d}",
                "barcode": p.barcode or "",
                "category": p.category or "General",
                "price": float(p.price),
                "stock": int(p.stock),
                "batch_number": p.batch_number or "",
                "expiry_date": p.expiry_date,
                "days_remaining": days_remaining,
                "status": status,
                "urgency": urgency,
                "status_label": status_label,
                "inventory_value": inventory_value,
                "is_expired": days_remaining < 0
            }

            if days_remaining < 0:
                expired_list.append(item_info)
            else:
                expiring_soon_list.append(item_info)

            total_at_risk_value += inventory_value

        expired_list.sort(key=lambda x: x["days_remaining"])
        expiring_soon_list.sort(key=lambda x: x["days_remaining"])
        all_alerts = expired_list + expiring_soon_list

        return {
            "success": True,
            "total_alerts": len(all_alerts),
            "expired_count": len(expired_list),
            "expiring_soon_count": len(expiring_soon_list),
            "total_at_risk_value": round(total_at_risk_value, 2),
            "expired": expired_list,
            "expiring_soon": expiring_soon_list,
            "alerts": all_alerts
        }


def write_off_expired_stock(name, qty=None, reason="Expired Stock Write-Off", reference="Expiry Audit"):
    """
    Safely write off and dispose expired inventory.
    Reduces stock to 0 (or by qty) and writes an append-only audit trail in InventoryMovement.
    """
    clean_name = str(name or "").lower().strip()
    if not clean_name:
        return {"success": False, "message": "Product name is required."}

    with get_db() as db:
        prod = db.query(Product).filter(Product.name == clean_name).with_for_update().first()
        if not prod:
            return {"success": False, "message": f"Product '{clean_name.capitalize()}' not found."}

        current_stock = int(prod.stock)
        if current_stock <= 0:
            return {"success": False, "message": f"Product '{clean_name.capitalize()}' has no stock to write off (0 units)."}

        if qty is not None:
            try:
                write_off_qty = int(qty)
            except (ValueError, TypeError):
                return {"success": False, "message": "Invalid write-off quantity."}
            if write_off_qty <= 0 or write_off_qty > current_stock:
                return {"success": False, "message": f"Write-off quantity must be between 1 and {current_stock}."}
        else:
            write_off_qty = current_stock

        prod.stock -= write_off_qty
        prod.updated_at = datetime.now(timezone.utc)

        db.add(InventoryMovement(
            product_name=prod.name,
            quantity_delta=-write_off_qty,
            quantity_after=prod.stock,
            movement_type="write_off",
            unit_cost=to_decimal(prod.purchase_cost),
            reason=reason or "Expired Stock Write-Off",
            reference=reference or f"Batch: {prod.batch_number or 'N/A'}"
        ))

        return {
            "success": True,
            "message": f"Successfully wrote off {write_off_qty} expired units of '{prod.name.capitalize()}'. Remaining stock: {prod.stock}.",
            "product": prod.to_dict(),
            "written_off_qty": write_off_qty,
            "remaining_stock": prod.stock
        }


def markdown_product_price(name, discount_percent=20):
    """
    Apply a clearance markdown discount to an expiring product to promote rapid liquidation.
    """
    clean_name = str(name or "").lower().strip()
    try:
        disc = float(discount_percent)
    except (ValueError, TypeError):
        return {"success": False, "message": "Invalid discount percentage."}

    if disc <= 0 or disc >= 100:
        return {"success": False, "message": "Discount percentage must be between 1 and 99."}

    with get_db() as db:
        prod = db.query(Product).filter(Product.name == clean_name).with_for_update().first()
        if not prod:
            return {"success": False, "message": f"Product '{clean_name.capitalize()}' not found."}

        old_price = float(prod.price)
        new_price = round(old_price * (1.0 - (disc / 100.0)), 2)
        if new_price <= 0:
            new_price = 0.01

        prod.price = new_price
        prod.updated_at = datetime.now(timezone.utc)

        return {
            "success": True,
            "message": f"Applied {disc}% clearance markdown on '{prod.name.capitalize()}'. Price reduced from ₹{old_price:.2f} to ₹{new_price:.2f}.",
            "old_price": old_price,
            "new_price": new_price,
            "discount_percent": disc,
            "product": prod.to_dict()
        }


# ── Product Batch Management Operations ─────────────────────────────
def create_product_batch(product_name, batch_number, quantity, expiry_date=None,
                         purchase_cost=0.0, manufacturing_date=None, supplier_name=None, notes=None,
                         unit_cost=None):
    """
    Register a newly received or manufactured inventory batch for a product.
    Updates the product's total inventory count and logs an InventoryMovement record.
    """
    if unit_cost is not None and (purchase_cost is None or purchase_cost == 0.0):
        purchase_cost = unit_cost

    clean_pname = str(product_name or "").lower().strip()
    clean_batch = str(batch_number or "").strip()
    if not clean_pname:
        return {"success": False, "message": "Product name is required."}
    if not clean_batch:
        return {"success": False, "message": "Batch/Lot number is required."}

    try:
        qty_val = int(quantity)
    except (ValueError, TypeError):
        return {"success": False, "message": "Valid batch quantity is required."}
    if qty_val <= 0:
        return {"success": False, "message": "Batch quantity must be greater than zero."}

    cost_val = 0.0
    if purchase_cost is not None:
        try:
            cost_val = float(purchase_cost)
            if cost_val < 0:
                return {"success": False, "message": "Purchase cost cannot be negative."}
        except (ValueError, TypeError):
            return {"success": False, "message": "Invalid purchase cost."}

    exp_clean = str(expiry_date).strip() if expiry_date else None
    if exp_clean:
        try:
            datetime.strptime(exp_clean, "%Y-%m-%d")
        except ValueError:
            return {"success": False, "message": "Expiry date must be in YYYY-MM-DD format."}

    mfg_clean = str(manufacturing_date).strip() if manufacturing_date else None
    if mfg_clean:
        try:
            datetime.strptime(mfg_clean, "%Y-%m-%d")
        except ValueError:
            return {"success": False, "message": "Manufacturing date must be in YYYY-MM-DD format."}

    with get_db() as db:
        prod = db.query(Product).filter(Product.name == clean_pname).with_for_update().first()
        if not prod:
            return {"success": False, "message": f"Product '{clean_pname.capitalize()}' does not exist in catalog."}

        # Check for duplicate batch number under this product
        existing = db.query(ProductBatch).filter(
            ProductBatch.product_name == clean_pname,
            ProductBatch.batch_number == clean_batch
        ).first()
        if existing:
            return {"success": False, "message": f"Batch '{clean_batch}' already exists for product '{clean_pname.capitalize()}'."}

        new_batch = ProductBatch(
            product_name=clean_pname,
            batch_number=clean_batch,
            quantity=qty_val,
            initial_quantity=qty_val,
            purchase_cost=cost_val if cost_val > 0 else float(prod.purchase_cost or 0),
            manufacturing_date=mfg_clean or None,
            expiry_date=exp_clean or None,
            supplier_name=str(supplier_name or "").strip() or None,
            status="active",
            notes=str(notes or "").strip() or None
        )
        db.add(new_batch)
        db.flush()

        # Increment product stock
        prod.stock += qty_val
        if cost_val > 0:
            prod.purchase_cost = cost_val
        prod.batch_number = clean_batch
        if exp_clean and (not prod.expiry_date or exp_clean < prod.expiry_date):
            prod.expiry_date = exp_clean
        prod.updated_at = datetime.now(timezone.utc)

        db.add(InventoryMovement(
            product_name=prod.name,
            quantity_delta=qty_val,
            quantity_after=prod.stock,
            movement_type="batch_receipt",
            reason=f"Batch {clean_batch} created",
            reference=clean_batch
        ))

        return {
            "success": True,
            "message": f"Batch '{clean_batch}' registered with {qty_val} units for '{prod.name.capitalize()}'. New stock: {prod.stock}.",
            "batch": new_batch.to_dict(),
            "product": prod.to_dict()
        }


def get_product_batches(product_name=None, status=None, limit=100):
    """
    Retrieve product batches with optional filtering by product or lifecycle status.
    Provides batch summary metrics (active, depleted, recalled, total units).
    """
    with get_db() as db:
        query = db.query(ProductBatch)
        if product_name:
            query = query.filter(ProductBatch.product_name == str(product_name).strip().lower())
        if status:
            query = query.filter(ProductBatch.status == str(status).strip().lower())

        batches = query.order_by(ProductBatch.created_at.desc()).limit(int(limit)).all()
        batch_dicts = [b.to_dict() for b in batches]

        # Calculate high-level summary telemetry
        all_q = db.query(ProductBatch)
        if product_name:
            all_q = all_q.filter(ProductBatch.product_name == str(product_name).strip().lower())
        all_for_summary = all_q.all()

        total_batches = len(all_for_summary)
        active_count = sum(1 for b in all_for_summary if b.status == "active" and b.quantity > 0)
        recalled_count = sum(1 for b in all_for_summary if b.status in ("recalled", "quarantined"))
        depleted_count = sum(1 for b in all_for_summary if b.status == "depleted" or (b.quantity == 0 and b.status == "active"))
        total_batch_stock = sum(b.quantity for b in all_for_summary if b.status == "active")

        return {
            "success": True,
            "total_batches": total_batches,
            "active_count": active_count,
            "recalled_count": recalled_count,
            "depleted_count": depleted_count,
            "total_batch_stock": total_batch_stock,
            "telemetry": {
                "total_batches": total_batches,
                "active_batches": active_count,
                "depleted_batches": depleted_count,
                "recalled_batches": recalled_count,
                "total_active_stock": total_batch_stock
            },
            "batches": batch_dicts
        }


def get_product_batch_by_id(batch_id):
    """Retrieve single batch by primary key ID."""
    with get_db() as db:
        batch = db.query(ProductBatch).filter(ProductBatch.id == int(batch_id)).first()
        return batch.to_dict() if batch else None


def _sync_product_active_batch(db, prod):
    """Synchronize product's batch_number and expiry_date with the next available FEFO batch."""
    db.flush()
    remaining = (
        db.query(ProductBatch)
        .filter(
            ProductBatch.product_name == prod.name,
            ProductBatch.status == "active",
            ProductBatch.quantity > 0
        )
        .all()
    )
    if remaining:
        remaining.sort(key=lambda b: (
            1 if not b.expiry_date else 0,
            b.expiry_date or "",
            b.id
        ))
        prod.batch_number = remaining[0].batch_number
        if remaining[0].expiry_date:
            prod.expiry_date = remaining[0].expiry_date


def adjust_product_batch(batch_id, new_quantity, reason="Batch count adjustment", reference=None, actor=None, **kwargs):
    """
    Adjust on-hand inventory quantity for a specific batch.
    Synchronizes the overall product stock and writes an InventoryMovement record.
    """
    try:
        qty_int = int(new_quantity)
    except (ValueError, TypeError):
        return {"success": False, "message": "Invalid batch quantity."}
    if qty_int < 0:
        return {"success": False, "message": "Batch quantity cannot be negative."}

    with get_db() as db:
        batch = db.query(ProductBatch).filter(ProductBatch.id == int(batch_id)).with_for_update().first()
        if not batch:
            return {"success": False, "message": "Batch not found."}

        prod = db.query(Product).filter(Product.name == batch.product_name).with_for_update().first()
        if not prod:
            return {"success": False, "message": f"Product '{batch.product_name}' not found."}

        delta = qty_int - batch.quantity
        batch.quantity = qty_int
        if qty_int == 0:
            batch.status = "depleted"
        elif batch.status == "depleted" and qty_int > 0:
            batch.status = "active"
        batch.updated_at = datetime.now(timezone.utc)

        prod.stock = max(0, prod.stock + delta)
        prod.updated_at = datetime.now(timezone.utc)

        # Update product active batch and expiry
        _sync_product_active_batch(db, prod)

        if delta != 0:
            db.add(InventoryMovement(
                product_name=prod.name,
                quantity_delta=delta,
                quantity_after=prod.stock,
                movement_type="batch_adjustment",
                reason=reason or "Batch stock manual adjustment",
                reference=reference or f"Batch #{batch.batch_number}"
            ))

        return {
            "success": True,
            "message": f"Batch '{batch.batch_number}' quantity adjusted to {qty_int}. Product stock is now {prod.stock}.",
            "new_quantity": qty_int,
            "delta": delta,
            "batch": batch.to_dict(),
            "product": prod.to_dict()
        }


def recall_product_batch(batch_id, reason="Quality or contamination recall", actor=None, **kwargs):
    """
    Quarantine/recall an entire batch from sale due to contamination, spoilage, or regulatory recall.
    Deducts remaining units from active product stock and logs an audit movement.
    """
    with get_db() as db:
        batch = db.query(ProductBatch).filter(ProductBatch.id == int(batch_id)).with_for_update().first()
        if not batch:
            return {"success": False, "message": "Batch not found."}

        if batch.status == "recalled":
            return {"success": False, "message": f"Batch '{batch.batch_number}' is already recalled."}

        prod = db.query(Product).filter(Product.name == batch.product_name).with_for_update().first()
        recalled_units = int(batch.quantity)

        if recalled_units > 0 and prod:
            prod.stock = max(0, prod.stock - recalled_units)
            prod.updated_at = datetime.now(timezone.utc)
            db.add(InventoryMovement(
                product_name=prod.name,
                quantity_delta=-recalled_units,
                quantity_after=prod.stock,
                movement_type="recall",
                unit_cost=to_decimal(batch.purchase_cost or (prod.purchase_cost if prod else 0)),
                reason=f"Batch Recall: {reason}",
                reference=f"Batch #{batch.batch_number}"
            ))

        batch.quantity = 0
        batch.status = "recalled"
        batch.notes = f"{batch.notes or ''} [RECALLED: {reason}]".strip()
        batch.updated_at = datetime.now(timezone.utc)

        # Advance product pointer to next active non-recalled batch
        if prod:
            _sync_product_active_batch(db, prod)

        return {
            "success": True,
            "message": f"Batch '{batch.batch_number}' successfully recalled. {recalled_units} units quarantined from store inventory.",
            "recalled_units": recalled_units,
            "quarantined_qty": recalled_units,
            "batch": batch.to_dict(),
            "product": prod.to_dict() if prod else None
        }


def write_off_product_batch(batch_id, qty=None, reason="Expired or damaged batch write-off", reference=None, actor=None, **kwargs):
    """
    Dispose a specific quantity (or all) of an expired or damaged batch.
    """
    with get_db() as db:
        batch = db.query(ProductBatch).filter(ProductBatch.id == int(batch_id)).with_for_update().first()
        if not batch:
            return {"success": False, "message": "Batch not found."}

        current_qty = int(batch.quantity)
        if current_qty <= 0:
            return {"success": False, "message": f"Batch '{batch.batch_number}' has 0 available units."}

        if qty is not None:
            try:
                write_off_qty = int(qty)
            except (ValueError, TypeError):
                return {"success": False, "message": "Invalid write-off quantity."}
            if write_off_qty <= 0 or write_off_qty > current_qty:
                return {"success": False, "message": f"Write-off quantity must be between 1 and {current_qty}."}
        else:
            write_off_qty = current_qty

        prod = db.query(Product).filter(Product.name == batch.product_name).with_for_update().first()

        batch.quantity -= write_off_qty
        if batch.quantity == 0:
            batch.status = "depleted"
        batch.updated_at = datetime.now(timezone.utc)

        if prod:
            prod.stock = max(0, prod.stock - write_off_qty)
            prod.updated_at = datetime.now(timezone.utc)
            _sync_product_active_batch(db, prod)

            db.add(InventoryMovement(
                product_name=prod.name,
                quantity_delta=-write_off_qty,
                quantity_after=prod.stock,
                movement_type="write_off",
                unit_cost=to_decimal(batch.purchase_cost or prod.purchase_cost),
                reason=reason or "Batch stock write-off",
                reference=reference or f"Batch #{batch.batch_number}"
            ))

        return {
            "success": True,
            "message": f"Successfully wrote off {write_off_qty} units from Batch '{batch.batch_number}'. Remaining in batch: {batch.quantity}.",
            "written_off_qty": write_off_qty,
            "batch": batch.to_dict(),
            "product": prod.to_dict() if prod else None
        }


# ── Real UPI Payment Gateway Engine ──────────────────────────────────
UPI_PROVIDERS = (
    {"id": "npci_upi_direct", "name": "NPCI UPI Direct (Merchant VPA + UTR/HMAC)"},
    {"id": "razorpay_upi", "name": "Razorpay UPI Gateway (Orders + HMAC-SHA256)"},
    {"id": "cashfree_upi", "name": "Cashfree Payments UPI (Intent + Webhook)"},
    {"id": "phonepe_pg", "name": "PhonePe Business PG (QR + Callback)"},
)


def _ensure_upi_config(db):
    cfg = db.query(PaymentGatewayConfig).first()
    if not cfg:
        cfg = PaymentGatewayConfig()
        db.add(cfg)
        db.flush()
    return cfg


def get_upi_gateway_config(include_secrets=False):
    """Retrieve persistent UPI payment gateway configuration."""
    with get_db() as db:
        cfg = _ensure_upi_config(db)
        return {
            "success": True,
            "config": cfg.to_dict(include_secrets=include_secrets),
            "providers": list(UPI_PROVIDERS),
        }


def update_upi_gateway_config(data):
    """Update persistent UPI payment gateway settings safely."""
    valid_provider_ids = {p["id"] for p in UPI_PROVIDERS}
    with get_db() as db:
        cfg = _ensure_upi_config(db)
        if "provider" in data and data["provider"]:
            prov = str(data["provider"]).strip()
            if prov not in valid_provider_ids:
                return {"success": False, "message": f"Unsupported UPI provider '{prov}'.", "status": 400}
            cfg.provider = prov
        if "mode" in data and data["mode"]:
            mode = str(data["mode"]).strip().lower()
            if mode not in ("sandbox", "live"):
                return {"success": False, "message": "Mode must be 'sandbox' or 'live'.", "status": 400}
            cfg.mode = mode
        if "merchant_vpa" in data:
            vpa = str(data.get("merchant_vpa") or "").strip()
            if not vpa or "@" not in vpa:
                return {"success": False, "message": "Valid merchant UPI VPA (e.g. store@okaxis) is required.", "status": 400}
            cfg.merchant_vpa = vpa[:120]
        if "merchant_name" in data and str(data.get("merchant_name") or "").strip():
            cfg.merchant_name = str(data["merchant_name"]).strip()[:150]
        if "merchant_code" in data and str(data.get("merchant_code") or "").strip():
            cfg.merchant_code = str(data["merchant_code"]).strip()[:20]
        if "gateway_key_id" in data:
            cfg.gateway_key_id = str(data.get("gateway_key_id") or "").strip()[:120] or None
        if "gateway_key_secret" in data:
            val = str(data.get("gateway_key_secret") or "").strip()
            if val and not val.startswith("••••"):
                cfg.gateway_key_secret = val[:200]
        if "webhook_secret" in data:
            val = str(data.get("webhook_secret") or "").strip()
            if val and not val.startswith("••••"):
                cfg.webhook_secret = val[:200]
        if "is_enabled" in data:
            cfg.is_enabled = 1 if data["is_enabled"] else 0
        if "auto_verify_utr" in data:
            cfg.auto_verify_utr = 1 if data["auto_verify_utr"] else 0
        cfg.updated_at = datetime.now(timezone.utc)
        db.flush()
        return {
            "success": True,
            "message": f"UPI gateway settings updated ({cfg.provider} / {cfg.mode}).",
            "config": cfg.to_dict(include_secrets=False),
        }


def _build_npci_upi_uri(payee_vpa, merchant_name, merchant_code, order_ref, amount_dec, note="GroceryPro POS"):
    q_pa = urllib.parse.quote(str(payee_vpa or "grocerypro@okaxis"), safe="@")
    q_pn = urllib.parse.quote(str(merchant_name or "GroceryPro"), safe="")
    q_mc = urllib.parse.quote(str(merchant_code or "5411"), safe="")
    q_tr = urllib.parse.quote(str(order_ref), safe="")
    q_tn = urllib.parse.quote(str(note or f"Order {order_ref}"), safe="")
    amt_str = f"{to_decimal(amount_dec):.2f}"
    return f"upi://pay?pa={q_pa}&pn={q_pn}&mc={q_mc}&tr={q_tr}&tn={q_tn}&am={amt_str}&cu=INR"


def _compute_upi_hmac(secret, order_id, payment_id):
    msg = f"{order_id}|{payment_id}".encode("utf-8")
    return hmac.new(str(secret).encode("utf-8"), msg, hashlib.sha256).hexdigest()


def create_upi_payment_intent(session_id=None, customer_id=None, amount=None, payer_vpa=None, description=None):
    """
    Create a persistent UPI payment intent/order with NPCI deep-link URI.
    When provider='razorpay_upi' and mode='live' with credentials, creates an authentic
    Razorpay Orders API order over HTTPS; otherwise issues a signed gateway/NPCI intent.
    """
    with get_db() as db:
        cfg = _ensure_upi_config(db)
        if not cfg.is_enabled:
            return {"success": False, "message": "UPI Payment Gateway is disabled in Admin Settings.", "status": 400}

        if amount is not None and str(amount).strip() != "":
            amount_dec = to_decimal(amount)
        else:
            # Compute live due directly from active cart using atomic_checkout tax rules
            gst_config = db.query(GSTConfig).first() or GSTConfig()
            query = db.query(CartItem)
            if customer_id:
                cart_rows = query.filter(CartItem.customer_id == int(customer_id)).all()
                if not cart_rows and session_id:
                    cart_rows = db.query(CartItem).filter(
                        CartItem.session_id == str(session_id),
                        CartItem.customer_id.is_(None),
                    ).all()
            elif session_id:
                cart_rows = query.filter(
                    CartItem.session_id == str(session_id),
                    CartItem.customer_id.is_(None),
                ).all()
            else:
                cart_rows = []
            if not cart_rows:
                return {"success": False, "message": "Cart is empty. Add items before initiating UPI payment.", "status": 400}

            total_due = Decimal("0.00")
            total_tax = Decimal("0.00")
            gst_bps = int(os.environ.get("GST_RATE_BPS", "0"))
            for it in cart_rows:
                prod = db.query(Product).filter(Product.name == it.item_name).first()
                if not prod or not prod.is_active:
                    return {"success": False, "message": f"Product '{it.item_name}' is unavailable.", "status": 400}
                unit_p = to_decimal(prod.price)
                rate = to_decimal(prod.gst_rate if prod.gst_rate is not None else gst_config.default_gst_rate)
                if gst_bps > 0:
                    rate = (Decimal(gst_bps) / Decimal(100)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                qty_d = Decimal(int(it.qty or 0))
                if gst_config.tax_mode == "inclusive":
                    line_tot = (qty_d * unit_p).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                    taxable = (line_tot / (Decimal(1) + rate / Decimal(100))).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                    line_tax = line_tot - taxable
                else:
                    taxable = (qty_d * unit_p).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                    line_tax = (taxable * (rate / Decimal(100))).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
                    line_tot = taxable + line_tax
                total_due += line_tot
                total_tax += line_tax
            amount_dec = (total_due + total_tax) if (gst_bps > 0 and gst_config.tax_mode == "exclusive") else total_due

        if amount_dec <= Decimal("0.00"):
            return {"success": False, "message": "Payment amount must be greater than ₹0.00.", "status": 400}

        paise = to_paise(amount_dec)
        now_dt = datetime.now(timezone.utc)
        order_ref = f"UPI-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}"
        note = str(description or f"GroceryPro Order {order_ref}")[:80]
        upi_uri = _build_npci_upi_uri(cfg.merchant_vpa, cfg.merchant_name, cfg.merchant_code, order_ref, amount_dec, note=note)

        gateway_order_id = f"ord_{secrets.token_hex(8)}"
        raw_resp = {"provider": cfg.provider, "mode": cfg.mode, "order_ref": order_ref, "amount_paise": paise}

        # Live Razorpay Orders API integration via stdlib urllib + HTTP Basic Auth
        if cfg.provider == "razorpay_upi" and cfg.mode == "live":
            if not cfg.gateway_key_id or not cfg.gateway_key_secret:
                return {"success": False, "message": "Razorpay live mode requires Key ID and Key Secret in Admin Settings.", "status": 400}
            creds = base64.b64encode(f"{cfg.gateway_key_id}:{cfg.gateway_key_secret}".encode("utf-8")).decode("ascii")
            payload = json.dumps({
                "amount": paise,
                "currency": "INR",
                "receipt": order_ref[:40],
                "notes": {"merchant_vpa": cfg.merchant_vpa, "source": "GroceryPro"},
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://api.razorpay.com/v1/orders",
                data=payload,
                headers={
                    "Authorization": f"Basic {creds}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    rzp_data = json.loads(resp.read().decode("utf-8"))
                    gateway_order_id = rzp_data.get("id") or gateway_order_id
                    raw_resp["gateway_response"] = rzp_data
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                return {"success": False, "message": f"Razorpay API rejected order ({exc.code}): {err_body[:200]}", "status": 502}
            except Exception as exc:
                return {"success": False, "message": f"Unable to reach Razorpay live API: {exc}", "status": 502}

        txn = UpiTransaction(
            order_ref=order_ref,
            provider=cfg.provider,
            gateway_order_id=gateway_order_id,
            payer_vpa=str(payer_vpa or "").strip()[:120] or None,
            payee_vpa=cfg.merchant_vpa,
            amount=amount_dec,
            amount_paise=paise,
            currency="INR",
            upi_uri=upi_uri,
            status="created",
            session_id=str(session_id)[:64] if session_id else None,
            customer_id=int(customer_id) if customer_id else None,
            raw_response_json=json.dumps(raw_resp),
        )
        db.add(txn)
        db.flush()

        return {
            "success": True,
            "message": f"UPI payment intent {order_ref} created for ₹{float(amount_dec):.2f}.",
            "transaction": txn.to_dict(),
            "upi_uri": upi_uri,
            "mode": cfg.mode,
            "provider": cfg.provider,
            "key_id": cfg.gateway_key_id or "",
        }


def verify_upi_payment(order_ref, payment_id=None, signature=None, utr_number=None, payer_vpa=None, approve_sandbox=False):
    """
    Verify & settle a UPI payment using either:
    1. Cryptographic HMAC-SHA256 gateway signature (gateway_order_id|payment_id or order_ref|payment_id)
    2. 10-24 character NPCI Bank UTR / RRN reference number (when auto_verify_utr or sandbox)
    3. Explicit sandbox confirmation when gateway mode='sandbox'
    """
    clean_ref = str(order_ref or "").strip()
    if not clean_ref:
        return {"success": False, "message": "UPI order reference is required.", "status": 400}

    with get_db() as db:
        cfg = _ensure_upi_config(db)
        txn = db.query(UpiTransaction).filter(UpiTransaction.order_ref == clean_ref).with_for_update().first()
        if not txn:
            return {"success": False, "message": f"UPI transaction '{clean_ref}' not found.", "status": 404}
        if txn.status == "paid":
            return {"success": True, "already_verified": True, "message": "UPI payment already verified.", "transaction": txn.to_dict()}

        clean_pid = str(payment_id or "").strip()
        clean_sig = str(signature or "").strip()
        clean_utr = str(utr_number or "").strip()
        verified_by = None

        if clean_sig:
            secret = cfg.gateway_key_secret or cfg.webhook_secret or "grocerypro_sandbox_hmac"
            pid_for_sig = clean_pid or txn.gateway_payment_id or f"pay_{clean_ref}"
            exp_gw = _compute_upi_hmac(secret, txn.gateway_order_id or clean_ref, pid_for_sig)
            exp_ref = _compute_upi_hmac(secret, clean_ref, pid_for_sig)
            if not (hmac.compare_digest(clean_sig, exp_gw) or hmac.compare_digest(clean_sig, exp_ref)):
                return {"success": False, "message": "UPI HMAC-SHA256 signature verification failed.", "status": 400}
            verified_by = "hmac_signature"
            if not clean_pid:
                clean_pid = pid_for_sig
        elif clean_utr:
            if not re.match(r"^[A-Za-z0-9]{10,24}$", clean_utr):
                return {"success": False, "message": "Invalid NPCI UTR / RRN format (expected 10-24 alphanumeric characters).", "status": 400}
            if cfg.mode == "live" and not cfg.auto_verify_utr:
                return {"success": False, "message": "Live mode requires HMAC gateway signature verification.", "status": 400}
            verified_by = "utr_reference"
            if not clean_pid:
                clean_pid = f"upi_{clean_utr[-10:].lower()}"
        elif approve_sandbox:
            if cfg.mode != "sandbox":
                return {"success": False, "message": "Sandbox instant confirmation is disabled when gateway is in Live mode.", "status": 400}
            verified_by = "sandbox_simulator"
            clean_pid = clean_pid or f"pay_{secrets.token_hex(7)}"
            clean_utr = f"4{int(datetime.now(timezone.utc).timestamp()) % 100000000000:011d}"
        else:
            return {"success": False, "message": "Provide gateway HMAC signature or 12-digit Bank UTR reference to verify UPI payment.", "status": 400}

        now_dt = datetime.now(timezone.utc)
        txn.status = "paid"
        txn.paid_at = now_dt
        txn.updated_at = now_dt
        if clean_pid:
            txn.gateway_payment_id = clean_pid[:100]
        if clean_utr:
            txn.utr_number = clean_utr[:64]
        if clean_sig:
            txn.signature = clean_sig[:128]
        if payer_vpa:
            txn.payer_vpa = str(payer_vpa).strip()[:120]

        try:
            raw_obj = json.loads(txn.raw_response_json or "{}")
        except Exception:
            raw_obj = {}
        raw_obj["verified_by"] = verified_by
        raw_obj["verified_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S")
        txn.raw_response_json = json.dumps(raw_obj)
        db.flush()

        return {
            "success": True,
            "verified_by": verified_by,
            "message": f"UPI payment {txn.order_ref} verified ({verified_by}).",
            "transaction": txn.to_dict(),
        }


def handle_upi_webhook(payload_dict, raw_body=None, header_signature=None):
    """Process asynchronous payment gateway webhooks with optional HMAC-SHA256 verification."""
    data = payload_dict if isinstance(payload_dict, dict) else {}
    with get_db() as db:
        cfg = _ensure_upi_config(db)
        if cfg.webhook_secret and (header_signature is not None or cfg.mode == "live"):
            body_bytes = raw_body if isinstance(raw_body, (bytes, bytearray)) else json.dumps(data, separators=(",", ":")).encode("utf-8")
            expected = hmac.new(cfg.webhook_secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()
            sig = str(header_signature or "").strip()
            if not sig or not hmac.compare_digest(sig, expected):
                return {"success": False, "message": "Invalid webhook HMAC signature.", "status": 401}

        order_ref = str(data.get("order_ref") or "").strip()
        gw_order_id = str(data.get("gateway_order_id") or data.get("order_id") or "").strip()
        txn = None
        if order_ref:
            txn = db.query(UpiTransaction).filter(UpiTransaction.order_ref == order_ref).with_for_update().first()
        if not txn and gw_order_id:
            txn = db.query(UpiTransaction).filter(UpiTransaction.gateway_order_id == gw_order_id).with_for_update().first()
        if not txn:
            return {"success": False, "message": "Matching UPI transaction not found for webhook.", "status": 404}

        event = str(data.get("event") or data.get("status") or "payment.captured").strip().lower()
        now_dt = datetime.now(timezone.utc)
        if event in ("payment.captured", "order.paid", "payment_success", "paid", "success"):
            txn.status = "paid"
            txn.paid_at = txn.paid_at or now_dt
            if data.get("payment_id") or data.get("gateway_payment_id"):
                txn.gateway_payment_id = str(data.get("payment_id") or data.get("gateway_payment_id"))[:100]
            if data.get("utr_number") or data.get("utr"):
                txn.utr_number = str(data.get("utr_number") or data.get("utr"))[:64]
            if data.get("payer_vpa"):
                txn.payer_vpa = str(data["payer_vpa"])[:120]
        elif event in ("payment.failed", "failed", "payment_failed"):
            if txn.status != "paid":
                txn.status = "failed"
        txn.updated_at = now_dt
        txn.raw_response_json = json.dumps({"webhook_event": event, "payload": data})[:4000]
        db.flush()

        return {
            "success": True,
            "message": f"Webhook processed for {txn.order_ref} -> {txn.status}.",
            "transaction": txn.to_dict(),
        }


def get_upi_transactions(limit=50, status=None, search=None):
    """List UPI transactions with summary settlement metrics."""
    with get_db() as db:
        query = db.query(UpiTransaction)
        if status and str(status).strip().lower() != "all":
            query = query.filter(UpiTransaction.status == str(status).strip().lower())
        if search:
            q = f"%{str(search).strip()}%"
            query = query.filter(
                (UpiTransaction.order_ref.ilike(q)) |
                (UpiTransaction.utr_number.ilike(q)) |
                (UpiTransaction.invoice_number.ilike(q)) |
                (UpiTransaction.payer_vpa.ilike(q))
            )
        rows = query.order_by(desc(UpiTransaction.id)).limit(min(max(int(limit or 50), 1), 300)).all()
        items = [r.to_dict() for r in rows]

        paid_total = sum((to_decimal(r["amount"]) for r in items if r["status"] == "paid"), Decimal("0.00"))
        paid_cnt = sum(1 for r in items if r["status"] == "paid")
        pending_cnt = sum(1 for r in items if r["status"] == "created")
        refunded_cnt = sum(1 for r in items if r["status"] == "refunded")
        return {
            "success": True,
            "transactions": items,
            "summary": {
                "total_count": len(items),
                "paid_count": paid_cnt,
                "pending_count": pending_cnt,
                "refunded_count": refunded_cnt,
                "paid_volume": float(paid_total),
                "paid_volume_paise": to_paise(paid_total),
            },
        }


def get_upi_transaction_status(order_ref):
    with get_db() as db:
        txn = db.query(UpiTransaction).filter(UpiTransaction.order_ref == str(order_ref or "").strip()).first()
        if not txn:
            return {"success": False, "message": "UPI transaction not found.", "status": 404}
        return {"success": True, "transaction": txn.to_dict()}


# ── Automated Invoice Email Delivery Engine ──────────────────────────
def _ensure_email_config(db):
    cfg = db.query(EmailConfig).first()
    if not cfg:
        cfg = EmailConfig()
        db.add(cfg)
        db.flush()
    return cfg


def get_email_config(include_secret=False):
    """Retrieve persistent SMTP / automated invoice email configuration."""
    with get_db() as db:
        cfg = _ensure_email_config(db)
        return {"success": True, "config": cfg.to_dict(include_secret=include_secret)}


def update_email_config(data):
    """Update persistent SMTP / automated invoice email settings."""
    with get_db() as db:
        cfg = _ensure_email_config(db)
        if "delivery_mode" in data and data["delivery_mode"]:
            dm = str(data["delivery_mode"]).strip().lower()
            if dm not in ("outbox_sandbox", "smtp"):
                return {"success": False, "message": "delivery_mode must be 'outbox_sandbox' or 'smtp'.", "status": 400}
            cfg.delivery_mode = dm
        if "is_enabled" in data:
            cfg.is_enabled = 1 if data["is_enabled"] else 0
        if "auto_send_on_checkout" in data:
            cfg.auto_send_on_checkout = 1 if data["auto_send_on_checkout"] else 0
        if "smtp_host" in data and str(data.get("smtp_host") or "").strip():
            cfg.smtp_host = str(data["smtp_host"]).strip()[:150]
        if "smtp_port" in data and str(data.get("smtp_port") or "").strip():
            try:
                cfg.smtp_port = int(data["smtp_port"])
            except Exception:
                return {"success": False, "message": "Invalid SMTP port.", "status": 400}
        if "smtp_username" in data:
            cfg.smtp_username = str(data.get("smtp_username") or "").strip()[:150] or None
        if "smtp_password" in data:
            pwd = str(data.get("smtp_password") or "").strip()
            if pwd and not pwd.startswith("••••"):
                cfg.smtp_password = pwd[:200]
        if "use_tls" in data:
            cfg.use_tls = 1 if data["use_tls"] else 0
        if "use_ssl" in data:
            cfg.use_ssl = 1 if data["use_ssl"] else 0
        if "from_name" in data and str(data.get("from_name") or "").strip():
            cfg.from_name = str(data["from_name"]).strip()[:120]
        if "from_email" in data:
            fe = str(data.get("from_email") or "").strip()
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", fe):
                return {"success": False, "message": "Invalid sender From Email address.", "status": 400}
            cfg.from_email = fe[:150]
        if "reply_to" in data:
            cfg.reply_to = str(data.get("reply_to") or "").strip()[:150] or None
        if "cc_admin_email" in data:
            cfg.cc_admin_email = str(data.get("cc_admin_email") or "").strip()[:150] or None
        if "subject_template" in data and str(data.get("subject_template") or "").strip():
            cfg.subject_template = str(data["subject_template"]).strip()[:200]
        cfg.updated_at = datetime.now(timezone.utc)
        db.flush()
        return {
            "success": True,
            "message": f"Email delivery settings updated ({cfg.delivery_mode}).",
            "config": cfg.to_dict(include_secret=False),
        }


def _render_invoice_email_html(inv_dict, gst_cfg_dict):
    """Build crisp branded Tax Invoice HTML suitable for email body & attachment."""
    store_name = gst_cfg_dict.get("store_name") or "GroceryPro Enterprise Pvt Ltd"
    store_gstin = gst_cfg_dict.get("store_gstin") or "29AABCG1234F1Z5"
    store_addr = gst_cfg_dict.get("store_address") or ""
    inv_no = inv_dict.get("invoice_number", "INV-PREVIEW")
    inv_date = inv_dict.get("invoice_date", date.today().strftime("%Y-%m-%d"))
    cust_name = inv_dict.get("customer_name") or "Valued Customer"
    cust_gstin = inv_dict.get("customer_gstin") or ""
    pay_mode = inv_dict.get("payment_method") or "Cash"
    pos = inv_dict.get("place_of_supply") or "29 - Karnataka"
    items = inv_dict.get("items") or []

    rows_html = ""
    for idx, it in enumerate(items, start=1):
        name = str(it.get("name") or it.get("item_name") or "Item").capitalize()
        hsn = it.get("hsn_code", "1006")
        qty = int(it.get("qty", 1))
        rate = float(it.get("price", it.get("unit_price", 0.0)))
        taxable = float(it.get("taxable_value", 0.0))
        gst_pct = float(it.get("gst_rate", 5.0))
        tot = float(it.get("total", 0.0))
        rows_html += (
            f"<tr>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{idx}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;font-weight:600;'>{name}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{hsn}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{qty}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;'>₹{rate:,.2f}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;'>₹{taxable:,.2f} ({gst_pct:.0f}%)</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:600;'>₹{tot:,.2f}</td>"
            f"</tr>"
        )

    grand_total = float(inv_dict.get("grand_total", 0.0))
    total_taxable = float(inv_dict.get("total_taxable_amount", 0.0))
    total_tax = float(inv_dict.get("total_tax", 0.0))
    b2b_row = f"<p style='margin:2px 0;font-size:13px;color:#374151;'>Buyer GSTIN: <strong>{cust_gstin}</strong> (B2B)</p>" if cust_gstin else ""

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Tax Invoice {inv_no}</title></head>
<body style="font-family:Arial,Helvetica,sans-serif;background:#f4f7f5;margin:0;padding:24px;color:#111827;">
  <div style="max-width:680px;margin:0 auto;background:#ffffff;border-radius:12px;overflow:hidden;border:1px solid #e5e7eb;">
    <div style="background:#064e3b;color:#ffffff;padding:22px 26px;">
      <div style="font-size:20px;font-weight:700;">{store_name}</div>
      <div style="font-size:12px;opacity:0.9;margin-top:4px;">GSTIN: {store_gstin} &bull; {store_addr}</div>
    </div>
    <div style="padding:24px 26px;">
      <div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:18px;border-bottom:1px solid #e5e7eb;padding-bottom:14px;">
        <div>
          <div style="font-size:11px;text-transform:uppercase;color:#6b7280;font-weight:700;">Billed To</div>
          <div style="font-size:15px;font-weight:700;margin-top:2px;">{cust_name}</div>
          {b2b_row}
          <div style="font-size:12px;color:#4b5563;">Place of Supply: {pos}</div>
        </div>
        <div style="text-align:right;">
          <div style="font-size:11px;text-transform:uppercase;color:#6b7280;font-weight:700;">Tax Invoice</div>
          <div style="font-size:16px;font-weight:700;color:#065f46;">{inv_no}</div>
          <div style="font-size:12px;color:#4b5563;">Date: {inv_date} &bull; Paid via {pay_mode}</div>
        </div>
      </div>
      <table style="width:100%;border-collapse:collapse;font-size:13px;">
        <thead>
          <tr style="background:#f9fafb;color:#374151;text-align:left;">
            <th style="padding:8px;border-bottom:2px solid #d1d5db;">#</th>
            <th style="padding:8px;border-bottom:2px solid #d1d5db;">Item</th>
            <th style="padding:8px;border-bottom:2px solid #d1d5db;">HSN</th>
            <th style="padding:8px;border-bottom:2px solid #d1d5db;text-align:right;">Qty</th>
            <th style="padding:8px;border-bottom:2px solid #d1d5db;text-align:right;">Rate</th>
            <th style="padding:8px;border-bottom:2px solid #d1d5db;text-align:right;">Taxable (GST)</th>
            <th style="padding:8px;border-bottom:2px solid #d1d5db;text-align:right;">Total</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
      <div style="margin-top:18px;background:#ecfdf5;border:1px solid #a7f3d0;border-radius:8px;padding:14px 18px;">
        <div style="font-size:13px;color:#374151;">Taxable Value: <strong>₹{total_taxable:,.2f}</strong> &nbsp;|&nbsp; Total GST: <strong>₹{total_tax:,.2f}</strong></div>
        <div style="font-size:18px;font-weight:700;color:#065f46;margin-top:6px;">Grand Total Paid: ₹{grand_total:,.2f}</div>
      </div>
      <p style="font-size:12px;color:#6b7280;margin-top:18px;">Thank you for shopping with {store_name}. Your itemized Tax Invoice is also attached to this email.</p>
    </div>
  </div>
</body>
</html>"""


def send_invoice_email(invoice_identifier, recipient_email=None, triggered_by="manual", test_mode=False):
    """
    Build a complete MIME invoice email (HTML body + attached .html Tax Invoice)
    and deliver it via configured SMTP server or persistent local outbox_sandbox (.eml).
    """
    os.makedirs(OUTBOX_DIR, exist_ok=True)
    with get_db() as db:
        cfg = _ensure_email_config(db)
        gst_cfg = (db.query(GSTConfig).first() or GSTConfig()).to_dict()

        if not cfg.is_enabled:
            return {"success": False, "skipped": True, "message": "Automated Email Delivery is disabled in settings.", "status": 400}

        if test_mode:
            inv_dict = {
                "invoice_number": f"TEST-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M')}",
                "invoice_date": date.today().strftime("%Y-%m-%d"),
                "customer_name": "GroceryPro Test Recipient",
                "payment_method": "UPI",
                "place_of_supply": f"{gst_cfg.get('store_state_code', '29')} - {gst_cfg.get('store_state', 'Karnataka')}",
                "total_taxable_amount": 100.00,
                "total_tax": 5.00,
                "grand_total": 105.00,
                "items": [{"name": "Basmati Rice (Test Line)", "hsn_code": "1006", "qty": 2, "price": 52.50, "taxable_value": 100.00, "gst_rate": 5.0, "total": 105.00}],
            }
            target_email = str(recipient_email or cfg.from_email or "").strip()
        else:
            if str(invoice_identifier).isdigit():
                inv_obj = db.query(Invoice).filter(Invoice.id == int(invoice_identifier)).first()
            else:
                inv_obj = db.query(Invoice).filter(Invoice.invoice_number == str(invoice_identifier or "").strip()).first()
            if not inv_obj:
                return {"success": False, "message": f"Invoice '{invoice_identifier}' not found.", "status": 404}
            inv_dict = inv_obj.to_dict()
            target_email = str(recipient_email or "").strip()
            if not target_email and inv_obj.customer_id:
                cust = db.query(Customer).filter(Customer.id == int(inv_obj.customer_id)).first()
                if cust and cust.email:
                    target_email = cust.email.strip()

        if not target_email or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", target_email):
            return {"success": False, "message": "Valid recipient email address is required to send invoice.", "status": 400}

        inv_no = inv_dict.get("invoice_number", "INV")
        store_name = gst_cfg.get("store_name") or "GroceryPro"
        subject = (cfg.subject_template or "Tax Invoice {invoice_number} — {store_name}").format(
            invoice_number=inv_no,
            store_name=store_name,
        )[:240]

        html_body = _render_invoice_email_html(inv_dict, gst_cfg)
        plain_body = (
            f"Thank you for shopping with {store_name}.\n"
            f"Invoice Number: {inv_no}\n"
            f"Date: {inv_dict.get('invoice_date', '')}\n"
            f"Payment Method: {inv_dict.get('payment_method', 'Cash')}\n"
            f"Taxable Value: ₹{float(inv_dict.get('total_taxable_amount', 0.0)):.2f}\n"
            f"Total GST: ₹{float(inv_dict.get('total_tax', 0.0)):.2f}\n"
            f"Grand Total: ₹{float(inv_dict.get('grand_total', 0.0)):.2f}\n"
        )

        msg_id = f"<{inv_no}.{secrets.token_hex(4)}@grocerypro.local>"
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{cfg.from_name} <{cfg.from_email}>"
        msg["To"] = target_email
        if cfg.cc_admin_email:
            msg["Cc"] = cfg.cc_admin_email
        if cfg.reply_to:
            msg["Reply-To"] = cfg.reply_to
        msg["Message-ID"] = msg_id
        msg.set_content(plain_body)
        msg.add_alternative(html_body, subtype="html")
        safe_att_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{inv_no}_Tax_Invoice.html")
        msg.add_attachment(html_body.encode("utf-8"), maintype="text", subtype="html", filename=safe_att_name)

        status_val = "simulated_outbox"
        outbox_rel = ""
        err_msg = None

        if cfg.delivery_mode == "smtp":
            try:
                timeout_s = 12
                if cfg.use_ssl:
                    ctx = ssl.create_default_context()
                    with smtplib.SMTP_SSL(cfg.smtp_host, int(cfg.smtp_port or 465), timeout=timeout_s, context=ctx) as server:
                        if cfg.smtp_username and cfg.smtp_password:
                            server.login(cfg.smtp_username, cfg.smtp_password)
                        server.send_message(msg)
                else:
                    with smtplib.SMTP(cfg.smtp_host, int(cfg.smtp_port or 587), timeout=timeout_s) as server:
                        if cfg.use_tls:
                            ctx = ssl.create_default_context()
                            server.starttls(context=ctx)
                        if cfg.smtp_username and cfg.smtp_password:
                            server.login(cfg.smtp_username, cfg.smtp_password)
                        server.send_message(msg)
                status_val = "sent"
            except Exception as exc:
                status_val = "failed"
                err_msg = str(exc)[:500]
        else:
            eml_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{inv_no}_{secrets.token_hex(2)}.eml")
            eml_path = os.path.join(OUTBOX_DIR, eml_name)
            with open(eml_path, "wb") as f:
                f.write(msg.as_bytes())
            outbox_rel = f"data/outbox/{eml_name}"
            status_val = "simulated_outbox"

        log_row = EmailDeliveryLog(
            invoice_number=inv_no,
            recipient_email=target_email,
            subject=subject,
            delivery_mode=cfg.delivery_mode,
            status=status_val,
            outbox_file=outbox_rel or None,
            message_id=msg_id,
            triggered_by=str(triggered_by or "manual")[:40],
            error_message=err_msg,
        )
        db.add(log_row)
        db.flush()

        if status_val == "failed":
            return {
                "success": False,
                "message": f"SMTP delivery failed: {err_msg}",
                "log": log_row.to_dict(),
                "status": 502,
            }

        desc_mode = "SMTP live server" if status_val == "sent" else f"Outbox sandbox ({outbox_rel})"
        return {
            "success": True,
            "message": f"Invoice email dispatched to {target_email} via {desc_mode}.",
            "log": log_row.to_dict(),
        }


def get_email_delivery_logs(limit=50, status=None, search=None):
    """Retrieve invoice email delivery audit history & summary counters."""
    with get_db() as db:
        query = db.query(EmailDeliveryLog)
        if status and str(status).strip().lower() != "all":
            query = query.filter(EmailDeliveryLog.status == str(status).strip().lower())
        if search:
            q = f"%{str(search).strip()}%"
            query = query.filter(
                (EmailDeliveryLog.invoice_number.ilike(q)) |
                (EmailDeliveryLog.recipient_email.ilike(q)) |
                (EmailDeliveryLog.subject.ilike(q))
            )
        rows = query.order_by(desc(EmailDeliveryLog.id)).limit(min(max(int(limit or 50), 1), 300)).all()
        items = [r.to_dict() for r in rows]
        return {
            "success": True,
            "logs": items,
            "summary": {
                "total": len(items),
                "sent": sum(1 for i in items if i["status"] == "sent"),
                "simulated_outbox": sum(1 for i in items if i["status"] == "simulated_outbox"),
                "failed": sum(1 for i in items if i["status"] == "failed"),
            },
        }


# ── Native Excel (.xlsx) Workbook Report Builder ─────────────────────
def generate_excel_report_bytes(
    report_type="pnl",
    start_date=None,
    end_date=None,
    period=None,
    granularity="daily",
    category=None,
    search=None,
):
    """
    Assemble multi-sheet native OOXML (.xlsx) workbooks directly from live
    Decimal-backed financial datasets using zero external dependencies.
    """
    from xlsx_exporter import build_xlsx_workbook

    r_type = str(report_type or "pnl").strip().lower()
    today_tag = date.today().strftime("%Y%m%d")
    sheets = []

    def _build_pnl_sheets():
        pnl = get_profit_and_loss_report(start_date=start_date, end_date=end_date, period=period)
        stmt = pnl.get("statement", {})
        inv_val = pnl.get("inventory_valuation", {})
        p_info = pnl.get("period", {})
        out = [
            {
                "title": "P&L Statement",
                "headers": ["Line Item", "Amount (INR)", "Share / Notes"],
                "rows": [
                    ["Report Period", p_info.get("label", "Custom"), f"{p_info.get('start_date', '')} to {p_info.get('end_date', '')}"],
                    ["Gross Sales (incl. GST)", stmt.get("gross_sales", 0.0), f"{stmt.get('orders_count', 0)} orders / {stmt.get('units_sold', 0)} units"],
                    ["Output GST Collected", stmt.get("tax_collected", 0.0), "CGST + SGST + IGST"],
                    ["Net Revenue (excl. GST)", stmt.get("net_revenue", 0.0), "100.00% Base"],
                    ["Cost of Goods Sold (COGS)", stmt.get("cogs", 0.0), f"COGS coverage {stmt.get('cogs_coverage_pct', 100.0):.1f}%"],
                    ["Gross Profit", stmt.get("gross_profit", 0.0), f"Gross Margin: {stmt.get('gross_margin_pct', 0.0):.2f}%"],
                    ["Operating Expenses (OPEX)", stmt.get("operating_expenses", 0.0), "Rent, Salaries, Utilities & Ops"],
                    ["Shrinkage & Write-Off Loss", stmt.get("shrinkage_loss", 0.0), f"{stmt.get('shrinkage_units', 0)} units written off/recalled"],
                    ["Net Profit", stmt.get("net_profit", 0.0), f"Net Margin: {stmt.get('net_margin_pct', 0.0):.2f}%"],
                    ["Stock Cost Valuation", inv_val.get("cost_value", 0.0), "Current active stock at cost"],
                    ["Stock Retail Valuation", inv_val.get("retail_value", 0.0), f"Unrealized Margin: ₹{inv_val.get('potential_profit', 0.0):,.2f}"],
                ],
                "currency_cols": [1],
            },
            {
                "title": "Category Breakdown",
                "headers": ["Category", "Units Sold", "Net Revenue", "COGS", "Gross Profit", "Margin %"],
                "rows": [
                    [
                        c.get("category", ""),
                        c.get("units_sold", 0),
                        c.get("revenue", 0.0),
                        c.get("cogs", 0.0),
                        c.get("gross_profit", 0.0),
                        c.get("margin_pct", 0.0),
                    ]
                    for c in pnl.get("category_breakdown", [])
                ],
                "currency_cols": [2, 3, 4],
                "percent_cols": [5],
            },
            {
                "title": "Daily Trend",
                "headers": ["Date", "Orders", "Net Revenue", "COGS", "Operating Expenses", "Net Profit"],
                "rows": [
                    [
                        d.get("date", ""),
                        d.get("orders", 0),
                        d.get("revenue", 0.0),
                        d.get("cogs", 0.0),
                        d.get("expenses", 0.0),
                        d.get("net_profit", 0.0),
                    ]
                    for d in pnl.get("daily_trend", [])
                ],
                "currency_cols": [2, 3, 4, 5],
            },
        ]
        return out

    def _build_product_profit_sheet():
        ppa = get_product_profit_analysis(
            start_date=start_date, end_date=end_date, period=period, category=category, search=search
        )
        return {
            "title": "Product Profit Analysis",
            "headers": [
                "SKU", "Product", "Category", "Units Sold", "Orders",
                "Avg Price", "Avg Cost", "Net Revenue", "COGS", "Gross Profit",
                "Gross Margin %", "Shrinkage Loss", "Net Product Profit",
                "Net Margin %", "Stock Qty", "Performance Tier",
            ],
            "rows": [
                [
                    p.get("sku", ""),
                    p.get("display_name", ""),
                    p.get("category", ""),
                    p.get("units_sold", 0),
                    p.get("orders_count", 0),
                    p.get("avg_selling_price", 0.0),
                    p.get("avg_unit_cost", 0.0),
                    p.get("net_revenue", 0.0),
                    p.get("cogs", 0.0),
                    p.get("gross_profit", 0.0),
                    p.get("gross_margin_pct", 0.0),
                    p.get("shrinkage_loss", 0.0),
                    p.get("net_product_profit", 0.0),
                    p.get("net_margin_pct", 0.0),
                    p.get("current_stock", 0),
                    p.get("performance_tier", ""),
                ]
                for p in ppa.get("products", [])
            ],
            "currency_cols": [5, 6, 7, 8, 9, 11, 12],
            "percent_cols": [10, 13],
        }

    def _build_periodic_sheet():
        rep = get_periodic_financial_reports(granularity=granularity, start_date=start_date, end_date=end_date, limit=120)
        return {
            "title": f"{granularity.capitalize()} Financial Report",
            "headers": [
                "Period Key", "Label", "Start Date", "End Date", "Orders", "Units Sold",
                "Gross Sales", "GST Tax", "Net Revenue", "COGS", "Gross Profit",
                "Gross Margin %", "OPEX", "Shrinkage Loss", "Net Profit", "Net Margin %",
                "Avg Order Value", "Rev Growth %", "Net Profit Growth %",
            ],
            "rows": [
                [
                    r.get("period_key", ""),
                    r.get("label", ""),
                    r.get("period_start", ""),
                    r.get("period_end", ""),
                    r.get("orders_count", 0),
                    r.get("units_sold", 0),
                    r.get("gross_sales", 0.0),
                    r.get("tax_collected", 0.0),
                    r.get("net_revenue", 0.0),
                    r.get("cogs", 0.0),
                    r.get("gross_profit", 0.0),
                    r.get("gross_margin_pct", 0.0),
                    r.get("operating_expenses", 0.0),
                    r.get("shrinkage_loss", 0.0),
                    r.get("net_profit", 0.0),
                    r.get("net_margin_pct", 0.0),
                    r.get("avg_order_value", 0.0),
                    r.get("revenue_growth_pct") if r.get("revenue_growth_pct") is not None else 0.0,
                    r.get("net_profit_growth_pct") if r.get("net_profit_growth_pct") is not None else 0.0,
                ]
                for r in rep.get("periods", [])
            ],
            "currency_cols": [6, 7, 8, 9, 10, 12, 13, 14, 16],
            "percent_cols": [11, 15, 17, 18],
        }

    def _build_expense_sheets():
        exps = get_operating_expenses(start_date=start_date, end_date=end_date, category=category, search=search, limit=500)
        summary = get_expense_summary(start_date=start_date, end_date=end_date, category=category, search=search)
        s1 = {
            "title": "Operating Expenses",
            "headers": ["Date", "Category", "Title / Vendor", "Payment Method", "Status", "Amount (INR)", "Reference", "Created By"],
            "rows": [
                [
                    e.get("expense_date", ""),
                    e.get("category", ""),
                    e.get("title", ""),
                    e.get("payment_method", ""),
                    e.get("status", ""),
                    e.get("amount", 0.0),
                    e.get("reference_no", ""),
                    e.get("created_by", ""),
                ]
                for e in exps
            ],
            "currency_cols": [5],
        }
        s2 = {
            "title": "Expense Summary",
            "headers": ["Category", "Entries", "Total Amount", "Share %"],
            "rows": [
                [c.get("category", ""), c.get("count", 0), c.get("amount", 0.0), c.get("share_pct", 0.0)]
                for c in summary.get("category_breakdown", [])
            ],
            "currency_cols": [2],
            "percent_cols": [3],
        }
        return [s1, s2]

    def _build_refunds_sheet():
        ref = get_refunds(limit=300, search=search, start_date=start_date, end_date=end_date)
        return {
            "title": "Refunds & Cancellations",
            "headers": [
                "Credit Note #", "Invoice #", "Action Type", "Customer", "Refund Method",
                "Units Refunded", "Taxable Reversed", "GST Reversed", "Total Refunded",
                "COGS Reversed", "Reason", "Processed By", "Timestamp",
            ],
            "rows": [
                [
                    r.get("refund_number", ""),
                    r.get("invoice_number", ""),
                    r.get("action_type", ""),
                    r.get("customer_name", ""),
                    r.get("refund_method", ""),
                    r.get("units_refunded", 0),
                    r.get("taxable_refunded", 0.0),
                    r.get("total_tax_refunded", 0.0),
                    r.get("total_refund_amount", 0.0),
                    r.get("cogs_reversed", 0.0),
                    r.get("reason", ""),
                    r.get("processed_by", ""),
                    r.get("created_at", ""),
                ]
                for r in ref.get("refunds", [])
            ],
            "currency_cols": [6, 7, 8, 9],
        }

    def _build_gst_sheets():
        gst = get_gst_tax_report(start_date=start_date, end_date=end_date)
        invs = get_invoices(limit=300, search=search, start_date=start_date, end_date=end_date)
        summ = gst.get("summary", {})
        b2b = gst.get("b2b", {})
        b2c = gst.get("b2c", {})
        s1 = {
            "title": "GSTR-1 Summary",
            "headers": ["Segment", "Invoices", "Taxable Value", "Total GST Tax", "Gross Turnover"],
            "rows": [
                ["All Issued (Net of CN)", summ.get("total_invoices", 0), summ.get("total_taxable", 0.0), summ.get("total_tax", 0.0), summ.get("total_turnover", 0.0)],
                ["B2B (GSTIN Registered)", b2b.get("count", 0), b2b.get("taxable", 0.0), b2b.get("tax", 0.0), b2b.get("total", 0.0)],
                ["B2C (Retail Consumers)", b2c.get("count", 0), b2c.get("taxable", 0.0), b2c.get("tax", 0.0), b2c.get("total", 0.0)],
            ],
            "currency_cols": [2, 3, 4],
        }
        s2 = {
            "title": "HSN Tax Summary",
            "headers": ["HSN Code", "GST Rate %", "Taxable Value", "CGST", "SGST", "IGST", "Total Tax", "Total Amount"],
            "rows": [
                [
                    h.get("hsn_code", ""),
                    h.get("gst_rate", 0.0),
                    h.get("taxable_value", 0.0),
                    h.get("cgst_amount", 0.0),
                    h.get("sgst_amount", 0.0),
                    h.get("igst_amount", 0.0),
                    h.get("total_tax", 0.0),
                    h.get("total_amount", 0.0),
                ]
                for h in gst.get("hsn_summary", [])
            ],
            "currency_cols": [2, 3, 4, 5, 6, 7],
            "percent_cols": [1],
        }
        s3 = {
            "title": "Tax Invoices",
            "headers": ["Invoice #", "Date", "Type", "Customer", "Customer GSTIN", "Payment", "Status", "Taxable", "GST", "Grand Total", "Refunded"],
            "rows": [
                [
                    i.get("invoice_number", ""),
                    i.get("invoice_date", ""),
                    i.get("invoice_type", ""),
                    i.get("customer_name", ""),
                    i.get("customer_gstin", ""),
                    i.get("payment_method", ""),
                    i.get("status", ""),
                    i.get("total_taxable_amount", 0.0),
                    i.get("total_tax", 0.0),
                    i.get("grand_total", 0.0),
                    i.get("refunded_amount", 0.0),
                ]
                for i in invs
            ],
            "currency_cols": [7, 8, 9, 10],
        }
        return [s1, s2, s3]

    def _build_inventory_sheet():
        prods = get_all_products()
        return {
            "title": "Inventory Catalog",
            "headers": ["SKU", "Barcode", "Product", "Category", "Retail Price", "Purchase Cost", "Stock", "Min Stock", "GST %", "HSN", "Batch #", "Expiry"],
            "rows": [
                [
                    p.get("sku", ""),
                    p.get("barcode", ""),
                    p.get("name", "").capitalize(),
                    p.get("category", ""),
                    p.get("price", 0.0),
                    p.get("purchase_cost", 0.0),
                    p.get("stock", 0),
                    p.get("min_stock", 0),
                    p.get("gst_rate", 5.0),
                    p.get("hsn_code", ""),
                    p.get("batch_number", ""),
                    p.get("expiry_date", ""),
                ]
                for p in prods
            ],
            "currency_cols": [4, 5],
            "percent_cols": [8],
        }

    def _build_supplier_payment_sheets():
        sp = get_supplier_payments(start_date=start_date, end_date=end_date, search=search, limit=300)
        s1 = {
            "title": "Supplier Payments",
            "headers": ["Voucher #", "Date", "Supplier", "PO Reference", "Method", "Bank Ref / UTR", "Amount (INR)", "Status", "Recorded By"],
            "rows": [
                [
                    p.get("payment_number", ""),
                    p.get("payment_date", ""),
                    p.get("supplier_name", ""),
                    p.get("purchase_order_ref", "") or "On-Account",
                    p.get("payment_method", ""),
                    p.get("payment_reference", ""),
                    p.get("amount", 0.0),
                    p.get("status", ""),
                    p.get("recorded_by", ""),
                ]
                for p in sp.get("payments", [])
            ],
            "currency_cols": [6],
        }
        s2 = {
            "title": "Supplier Balances",
            "headers": ["Supplier", "PO Count", "Total PO Billed", "Total Paid", "Outstanding Balance"],
            "rows": [
                [
                    b.get("supplier_name", ""),
                    b.get("po_count", 0),
                    b.get("total_billed", 0.0),
                    b.get("total_paid", 0.0),
                    b.get("balance_due", 0.0),
                ]
                for b in sp.get("supplier_balances", [])
            ],
            "currency_cols": [2, 3, 4],
        }
        return [s1, s2]

    if r_type == "pnl":
        sheets.extend(_build_pnl_sheets())
        sheets.append(_build_product_profit_sheet())
        filename = f"GroceryPro_PnL_Statement_{today_tag}.xlsx"
    elif r_type == "product_profit":
        sheets.append(_build_product_profit_sheet())
        filename = f"GroceryPro_Product_Profit_{today_tag}.xlsx"
    elif r_type == "financial_report":
        sheets.append(_build_periodic_sheet())
        filename = f"GroceryPro_{granularity.capitalize()}_Financial_Report_{today_tag}.xlsx"
    elif r_type == "expenses":
        sheets.extend(_build_expense_sheets())
        filename = f"GroceryPro_Expenses_Ledger_{today_tag}.xlsx"
    elif r_type == "refunds":
        sheets.append(_build_refunds_sheet())
        filename = f"GroceryPro_Refunds_CreditNotes_{today_tag}.xlsx"
    elif r_type == "gst":
        sheets.extend(_build_gst_sheets())
        filename = f"GroceryPro_GSTR1_Invoices_{today_tag}.xlsx"
    elif r_type == "inventory":
        sheets.append(_build_inventory_sheet())
        filename = f"GroceryPro_Inventory_Catalog_{today_tag}.xlsx"
    elif r_type == "supplier_payments":
        sheets.extend(_build_supplier_payment_sheets())
        filename = f"GroceryPro_Supplier_Payables_{today_tag}.xlsx"
    elif r_type == "purchase_returns":
        pr_res = get_purchase_returns(limit=300, search=search)
        sheets.append({
            "title": "Purchase Returns",
            "headers": ["Return #", "Date", "Supplier", "PO Ref", "Product", "Batch", "Qty", "Unit Cost", "Total Value", "Settlement", "Credit Note Ref", "Reason", "Processed By"],
            "rows": [
                [
                    r.get("return_number", ""),
                    r.get("created_at", ""),
                    r.get("supplier_name", ""),
                    r.get("purchase_order_ref", ""),
                    r.get("display_name", ""),
                    r.get("batch_number", ""),
                    r.get("quantity", 0),
                    r.get("unit_cost", 0.0),
                    r.get("total_return_amount", 0.0),
                    r.get("settlement_mode", ""),
                    r.get("credit_payment_number", ""),
                    r.get("reason", ""),
                    r.get("processed_by", ""),
                ]
                for r in pr_res.get("returns", [])
            ],
            "currency_cols": [7, 8],
        })
        filename = f"GroceryPro_Purchase_Returns_{today_tag}.xlsx"
    elif r_type == "stock_transfers":
        trf_res = get_stock_transfers(limit=300, search=search)
        sheets.append({
            "title": "Inter-Store Transfers",
            "headers": ["Transfer #", "Created", "From Store", "To Store", "Product", "Batch", "Qty", "Unit Cost", "Total Value", "Status", "Dispatched By", "Received By", "Completed"],
            "rows": [
                [
                    t.get("transfer_number", ""),
                    t.get("created_at", ""),
                    t.get("from_store_name", ""),
                    t.get("to_store_name", ""),
                    t.get("display_name", ""),
                    t.get("batch_number", ""),
                    t.get("quantity", 0),
                    t.get("unit_cost", 0.0),
                    t.get("total_value", 0.0),
                    t.get("status", ""),
                    t.get("dispatched_by", ""),
                    t.get("received_by", ""),
                    t.get("completed_at", ""),
                ]
                for t in trf_res.get("transfers", [])
            ],
            "currency_cols": [7, 8],
        })
        filename = f"GroceryPro_Stock_Transfers_{today_tag}.xlsx"
    elif r_type == "audit_trail":
        aud = get_advance_audit_logs(limit=400, search=search)
        sheets.append({
            "title": "Audit Trail",
            "headers": ["Audit #", "Timestamp", "Severity", "Category", "Action", "Entity Type", "Entity ID", "Actor", "Summary"],
            "rows": [
                [
                    a.get("audit_number", ""),
                    a.get("created_at", ""),
                    a.get("severity", ""),
                    a.get("category", ""),
                    a.get("action", ""),
                    a.get("entity_type", ""),
                    a.get("entity_id", ""),
                    a.get("actor", ""),
                    a.get("summary", ""),
                ]
                for a in aud.get("logs", [])
            ],
        })
        filename = f"GroceryPro_Advance_Audit_Trail_{today_tag}.xlsx"
    elif r_type == "sales_analytics":
        sa = get_sales_analytics_dashboard(
            period=period, start_date=start_date, end_date=end_date, granularity=granularity, category=category
        )
        sheets.append({
            "title": "Sales Time Series",
            "headers": ["Bucket", "Label", "Orders", "Units Sold", "Gross Sales", "Net Revenue", "COGS", "Gross Profit", "Avg Order Value", "Cumulative Sales"],
            "rows": [
                [
                    b.get("bucket", ""),
                    b.get("label", ""),
                    b.get("orders_count", 0),
                    b.get("units_sold", 0),
                    b.get("gross_sales", 0.0),
                    b.get("net_revenue", 0.0),
                    b.get("cogs", 0.0),
                    b.get("gross_profit", 0.0),
                    b.get("avg_order_value", 0.0),
                    b.get("cumulative_sales", 0.0),
                ]
                for b in sa.get("series", [])
            ],
            "currency_cols": [4, 5, 6, 7, 8, 9],
        })
        sheets.append({
            "title": "Category Breakdown",
            "headers": ["Category", "Units", "Gross Sales", "Net Revenue", "Gross Profit", "Share %"],
            "rows": [
                [c.get("category", ""), c.get("units_sold", 0), c.get("gross_sales", 0.0), c.get("net_revenue", 0.0), c.get("gross_profit", 0.0), c.get("share_pct", 0.0)]
                for c in sa.get("category_breakdown", [])
            ],
            "currency_cols": [2, 3, 4],
            "percent_cols": [5],
        })
        filename = f"GroceryPro_Sales_Analytics_{today_tag}.xlsx"
    elif r_type == "best_sellers":
        bs = get_best_selling_products_analysis(
            period=period, start_date=start_date, end_date=end_date, category=category, limit=200
        )
        sheets.append({
            "title": "Best-Selling Products",
            "headers": ["Rank", "ABC", "SKU", "Product", "Category", "Units Sold", "Orders", "Velocity /Day", "Gross Sales", "Net Revenue", "Gross Profit", "Margin %", "Rev Share %", "Stock", "Days Cover", "Urgency"],
            "rows": [
                [
                    p.get("rank", 0),
                    p.get("abc_class", ""),
                    p.get("sku", ""),
                    p.get("display_name", ""),
                    p.get("category", ""),
                    p.get("units_sold", 0),
                    p.get("orders_count", 0),
                    p.get("units_per_day", 0.0),
                    p.get("gross_sales", 0.0),
                    p.get("net_revenue", 0.0),
                    p.get("gross_profit", 0.0),
                    p.get("margin_pct", 0.0),
                    p.get("revenue_share_pct", 0.0),
                    p.get("current_stock", 0),
                    p.get("days_of_stock_left", 0.0),
                    p.get("reorder_urgency", ""),
                ]
                for p in bs.get("products", [])
            ],
            "currency_cols": [8, 9, 10],
            "percent_cols": [11, 12],
        })
        filename = f"GroceryPro_Best_Selling_Products_{today_tag}.xlsx"
    elif r_type == "slow_movers":
        sm = get_slow_moving_products_analysis(lookback_days=30, category=category, search=search, limit=200)
        sheets.append({
            "title": "Slow-Moving & Dead Stock",
            "headers": ["Status", "SKU", "Product", "Category", "Stock", "Units Sold (Win)", "Days Since Sale", "Days of Supply", "Cost Tied Up", "Retail Value", "Suggested Markdown %", "Recommended Action"],
            "rows": [
                [
                    p.get("stagnation_tier", ""),
                    p.get("sku", ""),
                    p.get("display_name", ""),
                    p.get("category", ""),
                    p.get("current_stock", 0),
                    p.get("units_sold_in_window", 0),
                    p.get("days_since_last_sale") if p.get("days_since_last_sale") is not None else "Never",
                    p.get("days_of_supply", 0),
                    p.get("tied_up_cost_value", 0.0),
                    p.get("tied_up_retail_value", 0.0),
                    p.get("suggested_markdown_pct", 0),
                    p.get("recommended_action", ""),
                ]
                for p in sm.get("products", [])
            ],
            "currency_cols": [8, 9],
        })
        filename = f"GroceryPro_Slow_Moving_Stock_{today_tag}.xlsx"
    elif r_type == "sales_forecast":
        fc = get_sales_forecast_analysis(horizon_days=14, lookback_days=30, category=category)
        sheets.append({
            "title": "Daily Sales Forecast",
            "headers": ["Date", "Type", "Projected / Actual Sales", "Lower Bound (80%)", "Upper Bound (80%)", "Projected Profit", "Predicted Orders"],
            "rows": [
                [
                    r.get("date", ""),
                    "FORECAST",
                    r.get("forecast_sales", 0.0),
                    r.get("lower_bound", 0.0),
                    r.get("upper_bound", 0.0),
                    r.get("forecast_profit", 0.0),
                    r.get("forecast_orders", 0.0),
                ]
                for r in fc.get("forecast_series", [])
            ],
            "currency_cols": [2, 3, 4, 5],
        })
        sheets.append({
            "title": "SKU Demand Forecast",
            "headers": ["SKU", "Product", "Category", "Avg Daily Demand", "Forecast Horizon Units", "Current Stock", "Predicted Revenue"],
            "rows": [
                [
                    s.get("sku", ""),
                    s.get("display_name", ""),
                    s.get("category", ""),
                    s.get("avg_daily_demand", 0.0),
                    s.get("forecast_units", 0),
                    s.get("current_stock", 0),
                    s.get("forecast_revenue", 0.0),
                ]
                for s in fc.get("sku_forecasts", [])
            ],
            "currency_cols": [6],
        })
        filename = f"GroceryPro_Sales_Forecast_{today_tag}.xlsx"
    elif r_type == "reorder_recommendations":
        rr = get_reorder_recommendations(category=category, search=search)
        sheets.append({
            "title": "Reorder Recommendations",
            "headers": ["Priority", "SKU", "Product", "Category", "Stock", "Incoming PO", "Reorder Point", "Daily Demand", "Days to Stockout", "Recommended Order Qty", "Unit Cost", "Est PO Cost", "Suggested Supplier"],
            "rows": [
                [
                    r.get("priority", ""),
                    r.get("sku", ""),
                    r.get("display_name", ""),
                    r.get("category", ""),
                    r.get("current_stock", 0),
                    r.get("incoming_po_qty", 0),
                    r.get("reorder_point", 0),
                    r.get("daily_demand", 0.0),
                    r.get("days_until_stockout", 0.0),
                    r.get("recommended_order_qty", 0),
                    r.get("unit_cost", 0.0),
                    r.get("estimated_po_cost", 0.0),
                    r.get("supplier_name", ""),
                ]
                for r in rr.get("recommendations", [])
            ],
            "currency_cols": [10, 11],
        })
        filename = f"GroceryPro_Auto_Reorder_Recommendations_{today_tag}.xlsx"
    elif r_type == "full_financial_pack":
        sheets.extend(_build_pnl_sheets()[:2])
        sheets.append(_build_product_profit_sheet())
        sheets.append(_build_periodic_sheet())
        sheets.extend(_build_expense_sheets())
        sheets.append(_build_refunds_sheet())
        sheets.extend(_build_gst_sheets()[:2])
        sheets.append(_build_supplier_payment_sheets()[1])
        filename = f"GroceryPro_Complete_Financial_Pack_{today_tag}.xlsx"
    else:
        return None, None

    return build_xlsx_workbook(sheets), filename


# ── Supplier Payment Tracking (Accounts Payable) Engine ──────────────
SUPPLIER_PAYMENT_METHODS = (
    "Bank Transfer (NEFT/RTGS)",
    "UPI",
    "Cheque",
    "Cash",
    "Card",
    "Credit Note",
)


def record_supplier_payment(
    supplier_id,
    amount,
    purchase_order_id=None,
    payment_method="Bank Transfer (NEFT/RTGS)",
    payment_reference="",
    payment_date=None,
    status="completed",
    notes="",
    recorded_by="Admin",
):
    """Record a vendor payment (partial, full PO settlement, or on-account remittance) in Decimal/paise."""
    try:
        sup_id = int(supplier_id)
    except (TypeError, ValueError):
        return {"success": False, "message": "Valid supplier selection is required.", "status": 400}

    amt_dec = to_decimal(amount)
    if amt_dec <= Decimal("0.00"):
        return {"success": False, "message": "Payment amount must be greater than ₹0.00.", "status": 400}

    clean_status = str(status or "completed").strip().lower()
    if clean_status not in ("completed", "pending"):
        clean_status = "completed"

    clean_method = str(payment_method or "Bank Transfer (NEFT/RTGS)").strip()
    if clean_method not in SUPPLIER_PAYMENT_METHODS:
        clean_method = "Bank Transfer (NEFT/RTGS)"

    p_date = str(payment_date or date.today().strftime("%Y-%m-%d")).strip()
    try:
        datetime.strptime(p_date, "%Y-%m-%d")
    except ValueError:
        return {"success": False, "message": "Invalid payment_date format (expected YYYY-MM-DD).", "status": 400}

    with get_db() as db:
        sup = db.query(Supplier).filter(Supplier.id == sup_id).first()
        if not sup:
            return {"success": False, "message": "Supplier not found.", "status": 404}

        po_id = None
        po_ref = None
        if purchase_order_id is not None and str(purchase_order_id).strip() != "":
            try:
                po_id = int(purchase_order_id)
            except (TypeError, ValueError):
                return {"success": False, "message": "Invalid purchase_order_id.", "status": 400}
            po = db.query(PurchaseOrder).filter(PurchaseOrder.id == po_id).with_for_update().first()
            if not po:
                return {"success": False, "message": "Purchase order not found.", "status": 404}
            if po.supplier_id != sup.id:
                return {"success": False, "message": "Purchase order belongs to a different supplier.", "status": 400}
            if po.status == "cancelled":
                return {"success": False, "message": "Cannot record payment against a cancelled PO.", "status": 400}
            po_ref = po.reference

            po_lines = db.query(PurchaseOrderLine).filter(PurchaseOrderLine.purchase_order_id == po.id).all()
            po_total = sum((Decimal(int(l.ordered_qty)) * to_decimal(l.unit_cost) for l in po_lines), Decimal("0.00")).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            prior_paid = sum(
                (to_decimal(p.amount) for p in db.query(SupplierPayment).filter(
                    SupplierPayment.purchase_order_id == po.id,
                    SupplierPayment.status == "completed",
                ).all()),
                Decimal("0.00"),
            )
            remaining_due = max(Decimal("0.00"), po_total - prior_paid).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            if clean_status == "completed" and amt_dec > (remaining_due + Decimal("0.01")):
                return {
                    "success": False,
                    "message": f"Payment ₹{float(amt_dec):.2f} exceeds remaining PO balance due (₹{float(remaining_due):.2f}).",
                    "status": 400,
                }

        now_dt = datetime.now(timezone.utc)
        pay_num = f"SPAY-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
        rec = SupplierPayment(
            payment_number=pay_num,
            supplier_id=sup.id,
            purchase_order_id=po_id,
            purchase_order_ref=po_ref,
            amount=amt_dec,
            payment_method=clean_method,
            payment_reference=str(payment_reference or "").strip()[:120] or None,
            payment_date=p_date,
            status=clean_status,
            notes=str(notes or "").strip()[:255] or None,
            recorded_by=str(recorded_by or "Admin").strip()[:100],
        )
        db.add(rec)
        db.flush()

        return {
            "success": True,
            "message": f"Supplier payment {pay_num} (₹{float(amt_dec):.2f}) recorded for {sup.name}.",
            "payment": rec.to_dict(supplier_name=sup.name),
        }


def update_supplier_payment_status(payment_id, status, payment_reference=None, notes=None):
    """Settle a pending supplier payment to completed or mark cancelled."""
    clean_status = str(status or "").strip().lower()
    if clean_status not in ("completed", "pending", "cancelled"):
        return {"success": False, "message": "Status must be 'completed', 'pending', or 'cancelled'.", "status": 400}

    with get_db() as db:
        rec = db.query(SupplierPayment).filter(SupplierPayment.id == int(payment_id)).with_for_update().first()
        if not rec:
            return {"success": False, "message": "Supplier payment record not found.", "status": 404}
        if clean_status == "completed" and rec.status != "completed" and rec.purchase_order_id:
            po_lines = db.query(PurchaseOrderLine).filter(PurchaseOrderLine.purchase_order_id == rec.purchase_order_id).all()
            po_total = sum((Decimal(int(l.ordered_qty)) * to_decimal(l.unit_cost) for l in po_lines), Decimal("0.00")).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            prior_paid = sum(
                (to_decimal(p.amount) for p in db.query(SupplierPayment).filter(
                    SupplierPayment.purchase_order_id == rec.purchase_order_id,
                    SupplierPayment.status == "completed",
                    SupplierPayment.id != rec.id,
                ).all()),
                Decimal("0.00"),
            )
            rem = max(Decimal("0.00"), po_total - prior_paid).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            if to_decimal(rec.amount) > (rem + Decimal("0.01")):
                return {"success": False, "message": f"Settlement exceeds remaining PO balance due (₹{float(rem):.2f}).", "status": 400}

        rec.status = clean_status
        if payment_reference is not None:
            rec.payment_reference = str(payment_reference).strip()[:120] or None
        if notes is not None:
            rec.notes = str(notes).strip()[:255] or None
        sup = db.query(Supplier).filter(Supplier.id == rec.supplier_id).first()
        db.flush()
        return {
            "success": True,
            "message": f"Payment {rec.payment_number} updated to {clean_status}.",
            "payment": rec.to_dict(supplier_name=sup.name if sup else ""),
        }


def get_supplier_payments(
    supplier_id=None,
    purchase_order_id=None,
    status=None,
    search=None,
    start_date=None,
    end_date=None,
    limit=150,
):
    """Retrieve Supplier Payment ledger, per-supplier payable balances, and aggregate AP summary."""
    with get_db() as db:
        suppliers = db.query(Supplier).order_by(Supplier.name.asc()).all()
        sup_map = {s.id: s for s in suppliers}

        # Aggregate PO billing across all non-cancelled POs
        all_pos = db.query(PurchaseOrder).filter(PurchaseOrder.status != "cancelled").all()
        all_po_lines = db.query(PurchaseOrderLine).all()
        po_totals = {}
        po_rec_totals = {}
        for l in all_po_lines:
            uc = to_decimal(l.unit_cost)
            po_totals[l.purchase_order_id] = po_totals.get(l.purchase_order_id, Decimal("0.00")) + (Decimal(int(l.ordered_qty)) * uc)
            po_rec_totals[l.purchase_order_id] = po_rec_totals.get(l.purchase_order_id, Decimal("0.00")) + (Decimal(int(l.received_qty)) * uc)

        all_completed_pays = db.query(SupplierPayment).filter(SupplierPayment.status == "completed").all()
        paid_by_sup = {}
        paid_by_po = {}
        for p in all_completed_pays:
            amt = to_decimal(p.amount)
            paid_by_sup[p.supplier_id] = paid_by_sup.get(p.supplier_id, Decimal("0.00")) + amt
            if p.purchase_order_id:
                paid_by_po[p.purchase_order_id] = paid_by_po.get(p.purchase_order_id, Decimal("0.00")) + amt

        billed_by_sup = {}
        po_cnt_by_sup = {}
        unpaid_po_cnt = 0
        for po in all_pos:
            tot = po_totals.get(po.id, Decimal("0.00")).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            billed_by_sup[po.supplier_id] = billed_by_sup.get(po.supplier_id, Decimal("0.00")) + tot
            po_cnt_by_sup[po.supplier_id] = po_cnt_by_sup.get(po.supplier_id, 0) + 1
            if paid_by_po.get(po.id, Decimal("0.00")) < tot:
                unpaid_po_cnt += 1

        supplier_balances = []
        tot_billed = Decimal("0.00")
        tot_paid = Decimal("0.00")
        tot_outstanding = Decimal("0.00")
        for s in suppliers:
            s_billed = billed_by_sup.get(s.id, Decimal("0.00")).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            s_paid = paid_by_sup.get(s.id, Decimal("0.00")).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            s_due = max(Decimal("0.00"), s_billed - s_paid).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            tot_billed += s_billed
            tot_paid += s_paid
            tot_outstanding += s_due
            if s.is_active or s_billed > Decimal("0.00") or s_paid > Decimal("0.00"):
                supplier_balances.append({
                    "supplier_id": s.id,
                    "supplier_name": s.name,
                    "po_count": po_cnt_by_sup.get(s.id, 0),
                    "total_billed": float(s_billed),
                    "total_billed_paise": to_paise(s_billed),
                    "total_paid": float(s_paid),
                    "total_paid_paise": to_paise(s_paid),
                    "balance_due": float(s_due),
                    "balance_due_paise": to_paise(s_due),
                })

        # Filtered payment query
        q = db.query(SupplierPayment)
        if supplier_id:
            try:
                q = q.filter(SupplierPayment.supplier_id == int(supplier_id))
            except (TypeError, ValueError):
                pass
        if purchase_order_id:
            try:
                q = q.filter(SupplierPayment.purchase_order_id == int(purchase_order_id))
            except (TypeError, ValueError):
                pass
        if status and str(status).strip().lower() != "all":
            q = q.filter(SupplierPayment.status == str(status).strip().lower())
        if start_date:
            q = q.filter(SupplierPayment.payment_date >= str(start_date).strip())
        if end_date:
            q = q.filter(SupplierPayment.payment_date <= str(end_date).strip())
        if search:
            pat = f"%{str(search).strip()}%"
            q = q.filter(
                (SupplierPayment.payment_number.ilike(pat)) |
                (SupplierPayment.purchase_order_ref.ilike(pat)) |
                (SupplierPayment.payment_reference.ilike(pat)) |
                (SupplierPayment.notes.ilike(pat))
            )

        rows = q.order_by(desc(SupplierPayment.id)).limit(min(max(int(limit or 150), 1), 500)).all()
        payments_out = [
            r.to_dict(supplier_name=sup_map[r.supplier_id].name if r.supplier_id in sup_map else "Unknown")
            for r in rows
        ]

        pending_pays = sum((to_decimal(p["amount"]) for p in payments_out if p["status"] == "pending"), Decimal("0.00"))
        return {
            "success": True,
            "payments": payments_out,
            "supplier_balances": supplier_balances,
            "payment_methods": list(SUPPLIER_PAYMENT_METHODS),
            "summary": {
                "payments_count": len(payments_out),
                "total_po_billed": float(tot_billed),
                "total_po_billed_paise": to_paise(tot_billed),
                "total_paid": float(tot_paid),
                "total_paid_paise": to_paise(tot_paid),
                "outstanding_payable": float(tot_outstanding),
                "outstanding_payable_paise": to_paise(tot_outstanding),
                "pending_payments_amount": float(pending_pays),
                "unpaid_po_count": unpaid_po_cnt,
            },
        }


# ── Barcode Label Printing & Physical Scanner Diagnostic Engine ──────
def get_product_barcode_svg(identifier_or_code):
    """Render SVG barcode for either an active product identifier or a raw code."""
    from barcode_engine import render_barcode_svg

    prod = get_product_by_code(identifier_or_code)
    code = (prod.get("barcode") or prod.get("sku") or prod.get("name")) if prod else str(identifier_or_code or "").strip()
    if not code:
        return None
    return render_barcode_svg(code)


def build_barcode_labels_html(
    items_spec=None,
    item_name=None,
    copies=1,
    layout="grid",
    batch_number=None,
    show_price=True,
    show_batch=True,
    show_expiry=True,
):
    """
    Build a print-ready HTML barcode label sheet from catalog items.
    Supports `items_spec="rice:2,wheat:4"` or single `item_name` + `copies`.
    """
    from barcode_engine import render_label_sheet_html

    requested = []
    if items_spec:
        for chunk in str(items_spec).split(","):
            chunk = chunk.strip()
            if not chunk:
                continue
            if ":" in chunk:
                name_part, cnt_part = chunk.rsplit(":", 1)
                try:
                    c_val = max(1, min(int(cnt_part.strip()), 60))
                except ValueError:
                    c_val = 1
                requested.append((name_part.strip(), c_val))
            else:
                requested.append((chunk, 1))
    elif item_name:
        try:
            c_val = max(1, min(int(copies or 1), 60))
        except (TypeError, ValueError):
            c_val = 1
        requested.append((str(item_name).strip(), c_val))

    labels = []
    with get_db() as db:
        gst_cfg = db.query(GSTConfig).first()
        store_name = (gst_cfg.store_name if gst_cfg and gst_cfg.store_name else "GroceryPro Enterprise")[:36]

        if not requested:
            prods = db.query(Product).filter(Product.is_active == 1).order_by(Product.name.asc()).limit(12).all()
            for p in prods:
                pd = p.to_dict()
                pd["display_name"] = pd["name"].capitalize()
                pd["copies"] = 1
                labels.append(pd)
        else:
            for ident, cnt in requested:
                prod = db.query(Product).filter(
                    Product.is_active == 1,
                    (func.lower(Product.name) == ident.lower()) |
                    (func.lower(Product.sku) == ident.lower()) |
                    (Product.barcode == ident)
                ).first()
                if prod:
                    pd = prod.to_dict()
                    pd["display_name"] = pd["name"].capitalize()
                    pd["copies"] = cnt
                    if batch_number:
                        pd["batch_number"] = str(batch_number).strip()
                    labels.append(pd)

    if not labels:
        return None

    return render_label_sheet_html(
        labels,
        layout=layout,
        store_name=store_name,
        show_price=bool(show_price),
        show_batch=bool(show_batch),
        show_expiry=bool(show_expiry),
    )


def test_physical_barcode_scan(code, keystroke_intervals_ms=None, scan_duration_ms=None, device_hint=None):
    """
    Validate a scanned payload from a physical USB HID / Bluetooth scanner:
    - Computes EAN-13 ISO check-digit integrity or Code-128 classification
    - Classifies rapid keystroke bursts (<=80ms avg interval) as genuine hardware scanner input
    - Performs live Product & ProductBatch lookup for instant inventory verification
    """
    from barcode_engine import analyze_scanner_input

    clean_code = str(code or "").strip()
    if not clean_code:
        return {"success": False, "message": "Scanned barcode payload cannot be empty.", "status": 400}

    diag = analyze_scanner_input(
        clean_code,
        intervals_ms=keystroke_intervals_ms,
        scan_duration_ms=scan_duration_ms,
    )
    prod = get_product_by_code(clean_code)
    batch_match = None
    if not prod:
        with get_db() as db:
            b = db.query(ProductBatch).filter(func.lower(ProductBatch.batch_number) == clean_code.lower()).first()
            if b:
                batch_match = b.to_dict()
                p_obj = db.query(Product).filter(Product.name == b.product_name, Product.is_active == 1).first()
                if p_obj:
                    prod = p_obj.to_dict()

    diag["catalog_matched"] = bool(prod)
    diag["product"] = prod
    diag["matched_batch"] = batch_match
    diag["device_hint"] = str(device_hint or ("USB/BT Hardware HID" if diag["is_hardware_burst"] else "Manual Keyboard / Probe"))
    diag["ready_for_pos"] = bool(prod and prod.get("expiry_status") != "EXPIRED" and int(prod.get("stock", 0)) > 0)
    return {
        "success": True,
        "diagnostic": diag,
    }


# ── Unified Advance Audit Interface Engine ───────────────────────────
def _write_audit_log(
    db,
    category,
    action,
    entity_type=None,
    entity_id=None,
    summary="",
    details=None,
    actor="System",
    severity="INFO",
):
    """Persist a forensic AuditLog event within the caller's active database transaction."""
    now_dt = datetime.now(timezone.utc)
    aud_num = f"AUD-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}"
    sev = str(severity or "INFO").strip().upper()
    if sev not in ("INFO", "WARNING", "CRITICAL"):
        sev = "INFO"
    row = AuditLog(
        audit_number=aud_num,
        category=str(category or "system")[:40].lower(),
        action=str(action or "EVENT")[:64].upper(),
        entity_type=str(entity_type)[:50] if entity_type else None,
        entity_id=str(entity_id)[:80] if entity_id else None,
        summary=str(summary or action)[:255],
        details_json=json.dumps(details or {}, default=str)[:4000],
        actor=str(actor or "System")[:100],
        severity=sev,
    )
    db.add(row)
    return row


def log_audit_event(category, action, entity_type=None, entity_id=None, summary="", details=None, actor="System", severity="INFO"):
    """Public standalone helper for recording forensic audit events from API handlers."""
    with get_db() as db:
        row = _write_audit_log(
            db,
            category=category,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            summary=summary,
            details=details,
            actor=actor,
            severity=severity,
        )
        db.flush()
        return row.to_dict()


def get_advance_audit_logs(
    category=None,
    severity=None,
    actor=None,
    start_date=None,
    end_date=None,
    search=None,
    limit=150,
):
    """
    Query unified forensic audit trail AND compute real-time cross-ledger integrity reconciliations
    across Inventory/Batches, Sales/Invoices, PO Billing/Payments, Purchase Returns, and Transfers.
    """
    with get_db() as db:
        q = db.query(AuditLog)
        if category and str(category).strip().lower() != "all":
            q = q.filter(AuditLog.category == str(category).strip().lower())
        if severity and str(severity).strip().upper() != "ALL":
            q = q.filter(AuditLog.severity == str(severity).strip().upper())
        if actor:
            q = q.filter(AuditLog.actor.ilike(f"%{str(actor).strip()}%"))
        if start_date:
            q = q.filter(AuditLog.created_at >= f"{str(start_date).strip()} 00:00:00")
        if end_date:
            q = q.filter(AuditLog.created_at <= f"{str(end_date).strip()} 23:59:59")
        if search:
            pat = f"%{str(search).strip()}%"
            q = q.filter(
                (AuditLog.audit_number.ilike(pat)) |
                (AuditLog.action.ilike(pat)) |
                (AuditLog.summary.ilike(pat)) |
                (AuditLog.entity_id.ilike(pat)) |
                (AuditLog.actor.ilike(pat))
            )

        rows = q.order_by(desc(AuditLog.id)).limit(min(max(int(limit or 150), 1), 500)).all()
        logs_out = [r.to_dict() for r in rows]

        # Real-time cross-ledger integrity metrics
        active_prods = db.query(Product).filter(Product.is_active == 1).all()
        catalog_units = sum(int(p.stock or 0) for p in active_prods)
        active_batches = db.query(ProductBatch).filter(ProductBatch.status == "active").all()
        batch_units = sum(int(b.quantity or 0) for b in active_batches)

        movements_cnt = db.query(InventoryMovement).count()
        returns_cnt = db.query(PurchaseReturn).count()
        transfers_cnt = db.query(StockTransfer).count()
        in_transit_cnt = db.query(StockTransfer).filter(StockTransfer.status == "in_transit").count()
        expiry_dispatch_cnt = db.query(ExpiryAlertDispatchLog).count()

        all_aud = db.query(AuditLog).all()
        crit_cnt = sum(1 for a in all_aud if a.severity == "CRITICAL")
        warn_cnt = sum(1 for a in all_aud if a.severity == "WARNING")

        return {
            "success": True,
            "logs": logs_out,
            "reconciliation": {
                "catalog_active_units": catalog_units,
                "active_batch_units": batch_units,
                "stock_movements_total": movements_cnt,
                "purchase_returns_total": returns_cnt,
                "stock_transfers_total": transfers_cnt,
                "transfers_in_transit": in_transit_cnt,
                "expiry_notifications_sent": expiry_dispatch_cnt,
                "audit_events_total": len(all_aud),
                "critical_events": crit_cnt,
                "warning_events": warn_cnt,
            },
        }


# ── Purchase Return Management (Return-to-Vendor) Engine ─────────────
RETURN_SETTLEMENT_MODES = ("credit_note", "bank_refund", "cash_refund", "replacement")


def create_purchase_return(
    supplier_id,
    product_name,
    quantity,
    unit_cost=None,
    purchase_order_id=None,
    batch_number=None,
    settlement_mode="credit_note",
    reason="Damaged / Expired Stock Return",
    processed_by="Admin",
):
    """
    Atomically process a vendor Purchase Return (Debit Note):
    - Validates active Supplier, Product, and sufficient primary stock
    - Deducts Product.stock and depletes matching ProductBatch (or FEFO active batches)
    - Logs InventoryMovement(movement_type='purchase_return')
    - Optionally applies a 'Credit Note' offset into SupplierPayment if PO has unpaid balance
    - Writes a forensic AuditLog event
    """
    try:
        sup_id = int(supplier_id)
    except (TypeError, ValueError):
        return {"success": False, "message": "Valid supplier selection is required.", "status": 400}

    try:
        qty = int(quantity)
    except (TypeError, ValueError):
        return {"success": False, "message": "Return quantity must be a positive whole number.", "status": 400}
    if qty <= 0:
        return {"success": False, "message": "Return quantity must be greater than zero.", "status": 400}

    clean_prod = str(product_name or "").strip().lower()
    if not clean_prod:
        return {"success": False, "message": "Product selection is required.", "status": 400}

    clean_mode = str(settlement_mode or "credit_note").strip().lower()
    if clean_mode not in RETURN_SETTLEMENT_MODES:
        clean_mode = "credit_note"

    clean_reason = str(reason or "Return to Vendor").strip()[:255] or "Return to Vendor"

    with get_db() as db:
        sup = db.query(Supplier).filter(Supplier.id == sup_id).first()
        if not sup:
            return {"success": False, "message": "Supplier not found.", "status": 404}

        prod = db.query(Product).filter(Product.name == clean_prod).with_for_update().first()
        if not prod or not prod.is_active:
            return {"success": False, "message": f"Product '{clean_prod}' not found in active catalog.", "status": 404}
        if int(prod.stock or 0) < qty:
            return {"success": False, "message": f"Insufficient primary stock for return. Available: {prod.stock}, requested: {qty}.", "status": 409}

        po_id = None
        po_ref = None
        po_remaining_due = None
        if purchase_order_id is not None and str(purchase_order_id).strip() != "":
            try:
                po_id = int(purchase_order_id)
            except (TypeError, ValueError):
                return {"success": False, "message": "Invalid purchase_order_id.", "status": 400}
            po = db.query(PurchaseOrder).filter(PurchaseOrder.id == po_id).first()
            if not po:
                return {"success": False, "message": "Linked Purchase Order not found.", "status": 404}
            if po.supplier_id != sup.id:
                return {"success": False, "message": "Purchase Order belongs to a different supplier.", "status": 400}
            po_ref = po.reference
            po_lines = db.query(PurchaseOrderLine).filter(PurchaseOrderLine.purchase_order_id == po.id).all()
            po_tot = sum((Decimal(int(l.ordered_qty)) * to_decimal(l.unit_cost) for l in po_lines), Decimal("0.00"))
            po_paid = sum((to_decimal(p.amount) for p in db.query(SupplierPayment).filter(
                SupplierPayment.purchase_order_id == po.id,
                SupplierPayment.status == "completed",
            ).all()), Decimal("0.00"))
            po_remaining_due = max(Decimal("0.00"), po_tot - po_paid)

        uc_dec = to_decimal(unit_cost if (unit_cost is not None and str(unit_cost).strip() != "") else prod.purchase_cost)
        if uc_dec < Decimal("0.00"):
            return {"success": False, "message": "Unit cost cannot be negative.", "status": 400}

        total_ret_dec = (Decimal(qty) * uc_dec).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        now_dt = datetime.now(timezone.utc)
        pr_num = f"PRTN-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"

        # Deduct stock & deplete specified batch or FEFO batches
        prod.stock -= qty
        prod.updated_at = now_dt

        rem_to_deduct = qty
        used_batch_label = str(batch_number or "").strip() or None
        if used_batch_label:
            spec_b = db.query(ProductBatch).filter(
                ProductBatch.product_name == prod.name,
                ProductBatch.batch_number == used_batch_label,
                ProductBatch.status == "active",
            ).with_for_update().first()
            if spec_b:
                take = min(int(spec_b.quantity or 0), rem_to_deduct)
                spec_b.quantity -= take
                rem_to_deduct -= take
                if spec_b.quantity <= 0:
                    spec_b.status = "depleted"
                spec_b.updated_at = now_dt

        if rem_to_deduct > 0:
            active_batches = db.query(ProductBatch).filter(
                ProductBatch.product_name == prod.name,
                ProductBatch.status == "active",
                ProductBatch.quantity > 0,
            ).with_for_update().all()
            active_batches.sort(key=lambda b: (b.expiry_date or "9999-12-31", b.id))
            for b in active_batches:
                if rem_to_deduct <= 0:
                    break
                take = min(int(b.quantity or 0), rem_to_deduct)
                b.quantity -= take
                rem_to_deduct -= take
                if not used_batch_label:
                    used_batch_label = b.batch_number
                if b.quantity <= 0:
                    b.status = "depleted"
                b.updated_at = now_dt

        _sync_product_active_batch(db, prod)

        db.add(InventoryMovement(
            product_name=prod.name,
            quantity_delta=-qty,
            quantity_after=prod.stock,
            movement_type="purchase_return",
            unit_cost=uc_dec,
            reason=f"Vendor Return to {sup.name}: {clean_reason}",
            reference=pr_num,
        ))

        credit_pay_num = None
        if clean_mode == "credit_note" and total_ret_dec > Decimal("0.00"):
            credit_amt = total_ret_dec if po_remaining_due is None else min(total_ret_dec, po_remaining_due)
            if credit_amt > Decimal("0.00"):
                credit_pay_num = f"SPAY-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
                db.add(SupplierPayment(
                    payment_number=credit_pay_num,
                    supplier_id=sup.id,
                    purchase_order_id=po_id,
                    purchase_order_ref=po_ref,
                    amount=credit_amt,
                    payment_method="Credit Note",
                    payment_reference=pr_num,
                    payment_date=date.today().strftime("%Y-%m-%d"),
                    status="completed",
                    notes=f"Auto Credit Note from Purchase Return {pr_num}",
                    recorded_by=str(processed_by or "Admin")[:100],
                ))

        ret_row = PurchaseReturn(
            return_number=pr_num,
            supplier_id=sup.id,
            purchase_order_id=po_id,
            purchase_order_ref=po_ref,
            product_name=prod.name,
            batch_number=used_batch_label,
            quantity=qty,
            unit_cost=uc_dec,
            total_return_amount=total_ret_dec,
            settlement_mode=clean_mode,
            credit_payment_number=credit_pay_num,
            reason=clean_reason,
            status="completed",
            processed_by=str(processed_by or "Admin")[:100],
        )
        db.add(ret_row)

        _write_audit_log(
            db,
            category="purchasing",
            action="PURCHASE_RETURN_CREATED",
            entity_type="purchase_return",
            entity_id=pr_num,
            summary=f"Returned {qty} × {prod.name.capitalize()} to {sup.name} (₹{float(total_ret_dec):.2f}, {clean_mode})",
            details={"supplier": sup.name, "product": prod.name, "qty": qty, "amount_paise": to_paise(total_ret_dec), "credit_note": credit_pay_num},
            actor=processed_by,
            severity="WARNING",
        )
        db.flush()

        return {
            "success": True,
            "message": f"Purchase return {pr_num} processed: {qty} × {prod.name.capitalize()} returned to {sup.name} (₹{float(total_ret_dec):.2f}).",
            "purchase_return": ret_row.to_dict(supplier_name=sup.name),
            "product": prod.to_dict(),
        }


def get_purchase_returns(supplier_id=None, search=None, limit=100):
    """Retrieve Vendor Purchase Return ledger and aggregate debit note summary."""
    with get_db() as db:
        suppliers = {s.id: s.name for s in db.query(Supplier).all()}
        q = db.query(PurchaseReturn)
        if supplier_id:
            try:
                q = q.filter(PurchaseReturn.supplier_id == int(supplier_id))
            except (TypeError, ValueError):
                pass
        if search:
            pat = f"%{str(search).strip()}%"
            q = q.filter(
                (PurchaseReturn.return_number.ilike(pat)) |
                (PurchaseReturn.product_name.ilike(pat)) |
                (PurchaseReturn.purchase_order_ref.ilike(pat)) |
                (PurchaseReturn.reason.ilike(pat))
            )
        rows = q.order_by(desc(PurchaseReturn.id)).limit(min(max(int(limit or 100), 1), 400)).all()
        items = [r.to_dict(supplier_name=suppliers.get(r.supplier_id, "Unknown")) for r in rows]

        tot_val = sum((to_decimal(r["total_return_amount"]) for r in items), Decimal("0.00"))
        tot_units = sum(int(r["quantity"] or 0) for r in items)
        return {
            "success": True,
            "returns": items,
            "settlement_modes": list(RETURN_SETTLEMENT_MODES),
            "summary": {
                "returns_count": len(items),
                "total_units_returned": tot_units,
                "total_return_value": float(tot_val),
                "total_return_value_paise": to_paise(tot_val),
            },
        }


# ── Automated Expiry Notification Engine ─────────────────────────────
def _ensure_expiry_rule(db):
    rule = db.query(ExpiryNotificationRule).first()
    if not rule:
        rule = ExpiryNotificationRule()
        db.add(rule)
        db.flush()
    return rule


def get_expiry_notification_config():
    """Fetch automated expiry alert rule settings."""
    with get_db() as db:
        rule = _ensure_expiry_rule(db)
        return {"success": True, "config": rule.to_dict()}


def update_expiry_notification_config(data, actor="Admin"):
    """Update automated expiry notification thresholds, recipient email, and frequency."""
    with get_db() as db:
        rule = _ensure_expiry_rule(db)
        if "is_enabled" in data:
            rule.is_enabled = 1 if data["is_enabled"] else 0
        if "lead_days_warning" in data and str(data["lead_days_warning"]).strip() != "":
            days = int(data["lead_days_warning"])
            if not (1 <= days <= 90):
                return {"success": False, "message": "lead_days_warning must be between 1 and 90 days.", "status": 400}
            rule.lead_days_warning = days
        if "include_expired" in data:
            rule.include_expired = 1 if data["include_expired"] else 0
        if "auto_send_on_dashboard" in data:
            rule.auto_send_on_dashboard = 1 if data["auto_send_on_dashboard"] else 0
        if "check_interval_hours" in data and str(data["check_interval_hours"]).strip() != "":
            hrs = int(data["check_interval_hours"])
            if not (1 <= hrs <= 168):
                return {"success": False, "message": "check_interval_hours must be between 1 and 168 hours.", "status": 400}
            rule.check_interval_hours = hrs
        if "notify_email" in data:
            em = str(data.get("notify_email") or "").strip()
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", em):
                return {"success": False, "message": "Valid alert recipient email address is required.", "status": 400}
            rule.notify_email = em[:150]
        rule.updated_at = datetime.now(timezone.utc)
        _write_audit_log(
            db,
            category="expiry",
            action="EXPIRY_RULE_UPDATED",
            entity_type="expiry_rule",
            entity_id=str(rule.id),
            summary=f"Expiry notification rule updated (lead={rule.lead_days_warning}d -> {rule.notify_email})",
            actor=actor,
            severity="INFO",
        )
        db.flush()
        return {"success": True, "message": "Automated expiry alert settings saved.", "config": rule.to_dict()}


def _render_expiry_digest_html(alerts_data, store_name, lead_days):
    rows_html = ""
    for a in alerts_data.get("alerts", []):
        st = a.get("status", "EXPIRING_SOON")
        badge_bg = "#fee2e2" if st == "EXPIRED" else "#fef3c7"
        badge_fg = "#b91c1c" if st == "EXPIRED" else "#b45309"
        rows_html += (
            f"<tr>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;font-weight:700;'>{a.get('display_name', '')}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;font-family:monospace;'>{a.get('batch_number') or a.get('sku', '')}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{a.get('expiry_date', '')}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'><span style='background:{badge_bg};color:{badge_fg};padding:2px 8px;border-radius:99px;font-size:11px;font-weight:700;'>{a.get('status_label', st)}</span></td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;'>{a.get('stock', 0)}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;text-align:right;font-weight:700;'>₹{float(a.get('inventory_value', 0.0)):,.2f}</td>"
            f"</tr>"
        )
    if not rows_html:
        rows_html = "<tr><td colspan='6' style='padding:16px;text-align:center;color:#15803d;'>All perishable inventory is fresh!</td></tr>"

    return f"""<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><title>Automated Expiry Alert Digest</title></head>
<body style="font-family:Arial,Helvetica,sans-serif;background:#f8fafc;padding:20px;color:#0f172a;">
  <div style="max-width:700px;margin:0 auto;background:#fff;border-radius:12px;border:1px solid #e2e8f0;overflow:hidden;">
    <div style="background:#7f1d1d;color:#fff;padding:18px 24px;">
      <div style="font-size:18px;font-weight:700;">{store_name} — Automated Expiry Risk Alert</div>
      <div style="font-size:12px;opacity:0.9;margin-top:4px;">Threshold: ≤ {lead_days} days remaining · Generated {date.today().strftime('%Y-%m-%d')}</div>
    </div>
    <div style="padding:20px 24px;">
      <p style="margin:0 0 14px;font-size:13px;">
        <strong>{alerts_data.get('expired_count', 0)} Expired</strong> &bull;
        <strong>{alerts_data.get('expiring_soon_count', 0)} Expiring Soon</strong> &bull;
        Total At-Risk Value: <strong>₹{float(alerts_data.get('total_at_risk_value', 0.0)):,.2f}</strong>
      </p>
      <table style="width:100%;border-collapse:collapse;font-size:12.5px;">
        <thead>
          <tr style="background:#f1f5f9;text-align:left;">
            <th style="padding:8px;border-bottom:2px solid #cbd5e1;">Product</th>
            <th style="padding:8px;border-bottom:2px solid #cbd5e1;">Batch / SKU</th>
            <th style="padding:8px;border-bottom:2px solid #cbd5e1;">Expiry Date</th>
            <th style="padding:8px;border-bottom:2px solid #cbd5e1;">Status</th>
            <th style="padding:8px;border-bottom:2px solid #cbd5e1;text-align:right;">Stock</th>
            <th style="padding:8px;border-bottom:2px solid #cbd5e1;text-align:right;">At-Risk Value</th>
          </tr>
        </thead>
        <tbody>{rows_html}</tbody>
      </table>
    </div>
  </div>
</body>
</html>"""


def evaluate_and_dispatch_expiry_notifications(triggered_by="manual", force_send=False, recipient_override=None, actor="System"):
    """
    Evaluate expiring/expired stock against ExpiryNotificationRule and automatically
    dispatch an HTML + .html attached digest via SMTP or local Outbox (.eml).
    """
    os.makedirs(OUTBOX_DIR, exist_ok=True)
    with get_db() as db:
        rule = _ensure_expiry_rule(db)
        now_dt = datetime.now(timezone.utc)
        rule.last_checked_at = now_dt

        if not rule.is_enabled and not force_send:
            return {"success": True, "skipped": True, "reason": "Automated expiry notifications disabled.", "config": rule.to_dict()}

        if not force_send and rule.last_dispatched_at:
            last_disp = rule.last_dispatched_at
            if last_disp.tzinfo is None:
                last_disp = last_disp.replace(tzinfo=timezone.utc)
            elapsed_hrs = (now_dt - last_disp).total_seconds() / 3600.0
            if elapsed_hrs < float(rule.check_interval_hours or 24):
                return {"success": True, "skipped": True, "reason": "Cooldown window active.", "config": rule.to_dict()}

        lead_days = int(rule.lead_days_warning or 7)
        target_email = str(recipient_override or rule.notify_email or "").strip()

    alerts_data = get_expiry_alerts(days_threshold=lead_days)
    exp_cnt = int(alerts_data.get("expired_count", 0))
    soon_cnt = int(alerts_data.get("expiring_soon_count", 0))
    at_risk_dec = to_decimal(alerts_data.get("total_at_risk_value", 0.0))

    with get_db() as db:
        rule = _ensure_expiry_rule(db)
        email_cfg = _ensure_email_config(db)
        gst_cfg = db.query(GSTConfig).first()
        store_name = (gst_cfg.store_name if gst_cfg and gst_cfg.store_name else "GroceryPro Enterprise")
        now_dt = datetime.now(timezone.utc)
        disp_num = f"EXPD-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"

        if not rule.include_expired:
            soon_only = [a for a in alerts_data.get("alerts", []) if not a.get("is_expired")]
            filtered_count = len(soon_only)
        else:
            soon_only = alerts_data.get("alerts", [])
            filtered_count = len(soon_only)

        if filtered_count == 0 and not force_send:
            log_entry = ExpiryAlertDispatchLog(
                dispatch_number=disp_num,
                recipient_email=target_email,
                expired_count=0,
                expiring_soon_count=0,
                at_risk_value=Decimal("0.00"),
                delivery_mode=email_cfg.delivery_mode,
                status="no_alerts",
                triggered_by=str(triggered_by)[:40],
                summary_json=json.dumps({"total": 0}),
            )
            db.add(log_entry)
            db.flush()
            return {"success": True, "dispatched": False, "message": "No expiring or expired items found.", "log": log_entry.to_dict(), "alerts": alerts_data}

        if not target_email or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", target_email):
            return {"success": False, "message": "Valid alert recipient email is required.", "status": 400}

        subject = f"[Expiry Alert] {exp_cnt} Expired, {soon_cnt} Expiring (≤{lead_days}d) — {store_name}"[:240]
        digest_html = _render_expiry_digest_html(alerts_data, store_name, lead_days)
        plain_body = (
            f"{store_name} — Automated Expiry Risk Digest\n"
            f"Expired: {exp_cnt} | Expiring Soon (<= {lead_days}d): {soon_cnt}\n"
            f"At-Risk Retail Value: ₹{float(at_risk_dec):.2f}\n"
        )

        msg_id = f"<{disp_num}@grocerypro.local>"
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{email_cfg.from_name} <{email_cfg.from_email}>"
        msg["To"] = target_email
        msg["Message-ID"] = msg_id
        msg.set_content(plain_body)
        msg.add_alternative(digest_html, subtype="html")
        msg.add_attachment(digest_html.encode("utf-8"), maintype="text", subtype="html", filename=f"{disp_num}_Expiry_Digest.html")

        status_val = "simulated_outbox"
        outbox_rel = ""
        err_msg = None
        if email_cfg.delivery_mode == "smtp":
            try:
                if email_cfg.use_ssl:
                    ctx = ssl.create_default_context()
                    with smtplib.SMTP_SSL(email_cfg.smtp_host, int(email_cfg.smtp_port or 465), timeout=12, context=ctx) as s:
                        if email_cfg.smtp_username and email_cfg.smtp_password:
                            s.login(email_cfg.smtp_username, email_cfg.smtp_password)
                        s.send_message(msg)
                else:
                    with smtplib.SMTP(email_cfg.smtp_host, int(email_cfg.smtp_port or 587), timeout=12) as s:
                        if email_cfg.use_tls:
                            s.starttls(context=ssl.create_default_context())
                        if email_cfg.smtp_username and email_cfg.smtp_password:
                            s.login(email_cfg.smtp_username, email_cfg.smtp_password)
                        s.send_message(msg)
                status_val = "sent"
            except Exception as exc:
                status_val = "failed"
                err_msg = str(exc)[:400]
        else:
            eml_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{now_dt.strftime('%Y%m%d_%H%M%S')}_{disp_num}.eml")
            with open(os.path.join(OUTBOX_DIR, eml_name), "wb") as f:
                f.write(msg.as_bytes())
            outbox_rel = f"data/outbox/{eml_name}"
            status_val = "simulated_outbox"

        rule.last_dispatched_at = now_dt
        log_entry = ExpiryAlertDispatchLog(
            dispatch_number=disp_num,
            recipient_email=target_email,
            expired_count=exp_cnt,
            expiring_soon_count=soon_cnt,
            at_risk_value=at_risk_dec,
            delivery_mode=email_cfg.delivery_mode,
            status=status_val,
            outbox_file=outbox_rel or None,
            triggered_by=str(triggered_by)[:40],
            summary_json=json.dumps({"expired_count": exp_cnt, "expiring_soon_count": soon_cnt, "error": err_msg}),
        )
        db.add(log_entry)
        db.add(EmailDeliveryLog(
            invoice_number=disp_num,
            recipient_email=target_email,
            subject=subject,
            delivery_mode=email_cfg.delivery_mode,
            status=status_val,
            outbox_file=outbox_rel or None,
            message_id=msg_id,
            triggered_by=f"expiry_{triggered_by}"[:40],
            error_message=err_msg,
        ))
        _write_audit_log(
            db,
            category="expiry",
            action="EXPIRY_ALERT_DISPATCHED",
            entity_type="expiry_digest",
            entity_id=disp_num,
            summary=f"Dispatched expiry alert ({exp_cnt} expired, {soon_cnt} expiring soon) to {target_email}",
            details={"expired": exp_cnt, "expiring_soon": soon_cnt, "at_risk_paise": to_paise(at_risk_dec), "status": status_val},
            actor=actor,
            severity="CRITICAL" if exp_cnt > 0 else "WARNING",
        )
        db.flush()
        if status_val == "failed":
            return {"success": False, "message": f"Expiry SMTP alert failed: {err_msg}", "log": log_entry.to_dict(), "status": 502}
        return {
            "success": True,
            "dispatched": True,
            "message": f"Expiry notification {disp_num} dispatched to {target_email} ({status_val}).",
            "log": log_entry.to_dict(),
            "alerts": alerts_data,
        }


def get_expiry_notification_logs(limit=50):
    with get_db() as db:
        rows = db.query(ExpiryAlertDispatchLog).order_by(desc(ExpiryAlertDispatchLog.id)).limit(min(max(int(limit or 50), 1), 200)).all()
        return {"success": True, "logs": [r.to_dict() for r in rows]}


# ── Inter-Store Stock Transfer Engine ────────────────────────────────
def get_store_locations():
    """Return all active store & warehouse nodes."""
    with get_db() as db:
        if db.query(StoreLocation).count() == 0:
            db.add(StoreLocation(code="MAIN-STR", name="Main Flagship Store", location_type="primary_store", address="Bengaluru Central", is_primary=1, is_active=1))
            db.add(StoreLocation(code="BR-NORTH", name="North Express Branch", location_type="branch_store", address="Hebbal Annex", is_primary=0, is_active=1))
            db.add(StoreLocation(code="WH-HUB", name="Central Cold-Chain Warehouse", location_type="warehouse", address="Peenya Logistics Park", is_primary=0, is_active=1))
            db.flush()
        rows = db.query(StoreLocation).filter(StoreLocation.is_active == 1).order_by(desc(StoreLocation.is_primary), StoreLocation.id.asc()).all()
        return [r.to_dict() for r in rows]


def create_store_location(data, actor="Admin"):
    """Register a new branch store or regional warehouse node."""
    code = str((data or {}).get("code") or "").strip().upper()
    name = str((data or {}).get("name") or "").strip()
    loc_type = str((data or {}).get("location_type") or "branch_store").strip().lower()
    if not code or not name:
        return {"success": False, "message": "Store code and name are required.", "status": 400}
    if loc_type not in ("branch_store", "warehouse", "primary_store"):
        loc_type = "branch_store"
    with get_db() as db:
        if db.query(StoreLocation).filter(func.lower(StoreLocation.code) == code.lower()).first():
            return {"success": False, "message": f"Store code '{code}' already exists.", "status": 400}
        node = StoreLocation(
            code=code[:32],
            name=name[:120],
            location_type=loc_type,
            address=str((data or {}).get("address") or "").strip()[:255] or None,
            manager_name=str((data or {}).get("manager_name") or "").strip()[:100] or None,
            phone=str((data or {}).get("phone") or "").strip()[:30] or None,
            is_primary=0,
            is_active=1,
        )
        db.add(node)
        _write_audit_log(
            db,
            category="transfers",
            action="STORE_LOCATION_CREATED",
            entity_type="store",
            entity_id=code,
            summary=f"Added {loc_type}: {name} ({code})",
            actor=actor,
        )
        db.flush()
        return {"success": True, "message": f"Store '{name}' added.", "store": node.to_dict()}


def _adjust_branch_balance(db, store_id, product_name, delta_qty):
    bal = db.query(StoreStockBalance).filter(
        StoreStockBalance.store_id == store_id,
        StoreStockBalance.product_name == product_name,
    ).with_for_update().first()
    if not bal:
        bal = StoreStockBalance(store_id=store_id, product_name=product_name, quantity=0)
        db.add(bal)
        db.flush()
    bal.quantity = max(0, int(bal.quantity or 0) + int(delta_qty))
    bal.updated_at = datetime.now(timezone.utc)
    return bal


def dispatch_stock_transfer(
    from_store_id,
    to_store_id,
    product_name,
    quantity,
    batch_number=None,
    notes="",
    dispatched_by="Admin",
    immediate_complete=False,
):
    """
    Create and dispatch an inter-store / warehouse-to-store inventory transfer:
    - Reserves/deducts stock at source (Primary Store or Branch Balance) immediately upon dispatch
    - Places transfer into 'in_transit' (or 'completed' directly when immediate_complete=True)
    - Records InventoryMovement & AuditLog telemetry
    """
    try:
        src_id = int(from_store_id)
        dst_id = int(to_store_id)
        qty = int(quantity)
    except (TypeError, ValueError):
        return {"success": False, "message": "Valid source store, destination store, and quantity are required.", "status": 400}

    if src_id == dst_id:
        return {"success": False, "message": "Source and destination store must be different.", "status": 400}
    if qty <= 0:
        return {"success": False, "message": "Transfer quantity must be greater than zero.", "status": 400}

    clean_prod = str(product_name or "").strip().lower()
    if not clean_prod:
        return {"success": False, "message": "Product selection is required.", "status": 400}

    with get_db() as db:
        src = db.query(StoreLocation).filter(StoreLocation.id == src_id, StoreLocation.is_active == 1).first()
        dst = db.query(StoreLocation).filter(StoreLocation.id == dst_id, StoreLocation.is_active == 1).first()
        if not src or not dst:
            return {"success": False, "message": "Active source and destination stores are required.", "status": 404}

        prod = db.query(Product).filter(Product.name == clean_prod, Product.is_active == 1).with_for_update().first()
        if not prod:
            return {"success": False, "message": f"Product '{clean_prod}' not found.", "status": 404}

        now_dt = datetime.now(timezone.utc)
        trf_num = f"STRF-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
        uc_dec = to_decimal(prod.purchase_cost)
        tot_val = (Decimal(qty) * uc_dec).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
        used_batch = str(batch_number or "").strip() or (prod.batch_number or "")

        # Deduct source stock
        if src.is_primary:
            if int(prod.stock or 0) < qty:
                return {"success": False, "message": f"Insufficient primary store stock for {prod.name}. Available: {prod.stock}.", "status": 409}
            prod.stock -= qty
            prod.updated_at = now_dt
            rem = qty
            batches = db.query(ProductBatch).filter(
                ProductBatch.product_name == prod.name,
                ProductBatch.status == "active",
                ProductBatch.quantity > 0,
            ).with_for_update().all()
            batches.sort(key=lambda b: (0 if used_batch and b.batch_number == used_batch else 1, b.expiry_date or "9999-12-31", b.id))
            for b in batches:
                if rem <= 0:
                    break
                take = min(int(b.quantity or 0), rem)
                b.quantity -= take
                rem -= take
                if b.quantity <= 0:
                    b.status = "depleted"
                b.updated_at = now_dt
            _sync_product_active_batch(db, prod)
            db.add(InventoryMovement(
                product_name=prod.name,
                quantity_delta=-qty,
                quantity_after=prod.stock,
                movement_type="transfer_out",
                unit_cost=uc_dec,
                reason=f"Inter-store transfer to {dst.name}",
                reference=trf_num,
            ))
        elif src.location_type == "branch_store":
            bal = db.query(StoreStockBalance).filter(
                StoreStockBalance.store_id == src.id,
                StoreStockBalance.product_name == prod.name,
            ).with_for_update().first()
            if not bal or int(bal.quantity or 0) < qty:
                avail = int(bal.quantity or 0) if bal else 0
                return {"success": False, "message": f"Insufficient stock at {src.name}. Available: {avail}.", "status": 409}
            bal.quantity -= qty
            bal.updated_at = now_dt
        else:
            # Warehouse hub: deduct if balance exists, or replenish outbound cleanly
            bal = db.query(StoreStockBalance).filter(
                StoreStockBalance.store_id == src.id,
                StoreStockBalance.product_name == prod.name,
            ).with_for_update().first()
            if bal and int(bal.quantity or 0) >= qty:
                bal.quantity -= qty
                bal.updated_at = now_dt

        trf = StockTransfer(
            transfer_number=trf_num,
            from_store_id=src.id,
            to_store_id=dst.id,
            from_store_name=src.name,
            to_store_name=dst.name,
            product_name=prod.name,
            batch_number=used_batch or None,
            quantity=qty,
            unit_cost=uc_dec,
            total_value=tot_val,
            status="completed" if immediate_complete else "in_transit",
            notes=str(notes or "").strip()[:255] or None,
            dispatched_by=str(dispatched_by or "Admin")[:100],
            received_by=str(dispatched_by or "Admin")[:100] if immediate_complete else None,
            completed_at=now_dt if immediate_complete else None,
        )
        db.add(trf)

        if immediate_complete:
            if dst.is_primary:
                prod.stock += qty
                prod.updated_at = now_dt
                db.add(ProductBatch(
                    product_name=prod.name,
                    batch_number=used_batch or f"TRF-{trf_num}",
                    quantity=qty,
                    initial_quantity=qty,
                    purchase_cost=uc_dec,
                    expiry_date=prod.expiry_date,
                    supplier_name=src.name,
                    status="active",
                    notes=f"Inbound transfer from {src.name}",
                ))
                _sync_product_active_batch(db, prod)
                db.add(InventoryMovement(
                    product_name=prod.name,
                    quantity_delta=qty,
                    quantity_after=prod.stock,
                    movement_type="transfer_in",
                    unit_cost=uc_dec,
                    reason=f"Inbound transfer from {src.name}",
                    reference=trf_num,
                ))
            else:
                _adjust_branch_balance(db, dst.id, prod.name, qty)

        _write_audit_log(
            db,
            category="transfers",
            action="STOCK_TRANSFER_DISPATCHED",
            entity_type="stock_transfer",
            entity_id=trf_num,
            summary=f"Transfer {trf_num}: {qty} × {prod.name.capitalize()} ({src.name} -> {dst.name}) [{trf.status}]",
            details={"from": src.code, "to": dst.code, "qty": qty, "value_paise": to_paise(tot_val)},
            actor=dispatched_by,
        )
        db.flush()
        return {
            "success": True,
            "message": f"Stock transfer {trf_num} ({qty} × {prod.name.capitalize()}) {trf.status.replace('_', ' ')}.",
            "transfer": trf.to_dict(),
        }


def receive_stock_transfer(transfer_id, received_by="Admin"):
    """Confirm physical receipt of an in-transit inter-store transfer and credit destination inventory."""
    with get_db() as db:
        trf = db.query(StockTransfer).filter(StockTransfer.id == int(transfer_id)).with_for_update().first()
        if not trf:
            return {"success": False, "message": "Stock transfer not found.", "status": 404}
        if trf.status != "in_transit":
            return {"success": False, "message": f"Transfer {trf.transfer_number} cannot be received (status: {trf.status}).", "status": 400}

        dst = db.query(StoreLocation).filter(StoreLocation.id == trf.to_store_id).first()
        now_dt = datetime.now(timezone.utc)
        qty = int(trf.quantity or 0)
        uc_dec = to_decimal(trf.unit_cost)

        if dst and dst.is_primary:
            prod = db.query(Product).filter(Product.name == trf.product_name).with_for_update().first()
            if prod:
                prod.stock += qty
                prod.updated_at = now_dt
                db.add(ProductBatch(
                    product_name=prod.name,
                    batch_number=trf.batch_number or f"TRF-{trf.transfer_number}",
                    quantity=qty,
                    initial_quantity=qty,
                    purchase_cost=uc_dec,
                    expiry_date=prod.expiry_date,
                    supplier_name=trf.from_store_name,
                    status="active",
                    notes=f"Received via transfer {trf.transfer_number}",
                ))
                _sync_product_active_batch(db, prod)
                db.add(InventoryMovement(
                    product_name=prod.name,
                    quantity_delta=qty,
                    quantity_after=prod.stock,
                    movement_type="transfer_in",
                    unit_cost=uc_dec,
                    reason=f"Received transfer {trf.transfer_number} from {trf.from_store_name}",
                    reference=trf.transfer_number,
                ))
        else:
            _adjust_branch_balance(db, trf.to_store_id, trf.product_name, qty)

        trf.status = "completed"
        trf.received_by = str(received_by or "Admin")[:100]
        trf.completed_at = now_dt
        _write_audit_log(
            db,
            category="transfers",
            action="STOCK_TRANSFER_RECEIVED",
            entity_type="stock_transfer",
            entity_id=trf.transfer_number,
            summary=f"Confirmed receipt of {trf.transfer_number}: {qty} × {trf.product_name.capitalize()} at {trf.to_store_name}",
            actor=received_by,
        )
        db.flush()
        return {"success": True, "message": f"Transfer {trf.transfer_number} received & completed.", "transfer": trf.to_dict()}


def cancel_stock_transfer(transfer_id, actor="Admin"):
    """Cancel an in-transit stock transfer and atomically restore stock back to source location."""
    with get_db() as db:
        trf = db.query(StockTransfer).filter(StockTransfer.id == int(transfer_id)).with_for_update().first()
        if not trf:
            return {"success": False, "message": "Stock transfer not found.", "status": 404}
        if trf.status != "in_transit":
            return {"success": False, "message": f"Only in-transit transfers can be cancelled (current: {trf.status}).", "status": 400}

        src = db.query(StoreLocation).filter(StoreLocation.id == trf.from_store_id).first()
        qty = int(trf.quantity or 0)
        uc_dec = to_decimal(trf.unit_cost)
        now_dt = datetime.now(timezone.utc)

        if src and src.is_primary:
            prod = db.query(Product).filter(Product.name == trf.product_name).with_for_update().first()
            if prod:
                prod.stock += qty
                prod.updated_at = now_dt
                db.add(ProductBatch(
                    product_name=prod.name,
                    batch_number=trf.batch_number or f"TRFCNL-{trf.transfer_number}",
                    quantity=qty,
                    initial_quantity=qty,
                    purchase_cost=uc_dec,
                    expiry_date=prod.expiry_date,
                    status="active",
                    notes=f"Restocked cancelled transfer {trf.transfer_number}",
                ))
                _sync_product_active_batch(db, prod)
                db.add(InventoryMovement(
                    product_name=prod.name,
                    quantity_delta=qty,
                    quantity_after=prod.stock,
                    movement_type="transfer_cancel_restock",
                    unit_cost=uc_dec,
                    reason=f"Cancelled transfer {trf.transfer_number}",
                    reference=trf.transfer_number,
                ))
        elif src and src.location_type == "branch_store":
            _adjust_branch_balance(db, src.id, trf.product_name, qty)

        trf.status = "cancelled"
        trf.completed_at = now_dt
        _write_audit_log(
            db,
            category="transfers",
            action="STOCK_TRANSFER_CANCELLED",
            entity_type="stock_transfer",
            entity_id=trf.transfer_number,
            summary=f"Cancelled transfer {trf.transfer_number} ({qty} × {trf.product_name.capitalize()} restored to {trf.from_store_name})",
            actor=actor,
            severity="WARNING",
        )
        db.flush()
        return {"success": True, "message": f"Transfer {trf.transfer_number} cancelled & stock restored.", "transfer": trf.to_dict()}


def get_stock_transfers(status=None, store_id=None, search=None, limit=100):
    """Retrieve inter-store transfers along with multi-branch stock balances."""
    with get_db() as db:
        q = db.query(StockTransfer)
        if status and str(status).strip().lower() != "all":
            q = q.filter(StockTransfer.status == str(status).strip().lower())
        if store_id:
            try:
                sid = int(store_id)
                q = q.filter((StockTransfer.from_store_id == sid) | (StockTransfer.to_store_id == sid))
            except (TypeError, ValueError):
                pass
        if search:
            pat = f"%{str(search).strip()}%"
            q = q.filter(
                (StockTransfer.transfer_number.ilike(pat)) |
                (StockTransfer.product_name.ilike(pat)) |
                (StockTransfer.from_store_name.ilike(pat)) |
                (StockTransfer.to_store_name.ilike(pat))
            )
        rows = q.order_by(desc(StockTransfer.id)).limit(min(max(int(limit or 100), 1), 300)).all()
        transfers = [r.to_dict() for r in rows]

        stores_map = {s.id: s for s in db.query(StoreLocation).all()}
        branch_rows = db.query(StoreStockBalance).filter(StoreStockBalance.quantity > 0).order_by(StoreStockBalance.store_id.asc()).all()
        branch_balances = [
            b.to_dict(
                store_name=stores_map[b.store_id].name if b.store_id in stores_map else "",
                store_code=stores_map[b.store_id].code if b.store_id in stores_map else "",
            )
            for b in branch_rows
        ]
        tot_val = sum((to_decimal(t["total_value"]) for t in transfers if t["status"] != "cancelled"), Decimal("0.00"))
        return {
            "success": True,
            "transfers": transfers,
            "branch_balances": branch_balances,
            "summary": {
                "total_transfers": len(transfers),
                "in_transit_count": sum(1 for t in transfers if t["status"] == "in_transit"),
                "completed_count": sum(1 for t in transfers if t["status"] == "completed"),
                "active_transfer_value": float(tot_val),
                "active_transfer_value_paise": to_paise(tot_val),
            },
        }


# ── Interactive Sales Analytics, Best Sellers & Automation Engine ────
DEFAULT_AUTOMATION_RULES = (
    {
        "rule_code": "daily_sales_digest",
        "name": "Daily Sales & Best-Sellers Executive Digest",
        "description": "Compiles interactive revenue, margin, payment mix & top 5 best sellers into an email digest.",
        "is_enabled": 1,
        "recipient_email": "ops-analytics@grocerypro.in",
        "threshold_days": 1,
        "auto_create_po": 0,
    },
    {
        "rule_code": "fast_mover_restock",
        "name": "Fast-Mover Best-Seller Replenishment Automation",
        "description": "Detects high-velocity SKUs running low on days-of-cover and dispatches alerts or auto-drafts a PO.",
        "is_enabled": 1,
        "recipient_email": "purchasing@grocerypro.in",
        "threshold_days": 5,
        "auto_create_po": 0,
    },
    {
        "rule_code": "slow_mover_watch",
        "name": "Slow-Mover & Dead Stock Clearance Watch",
        "description": "Identifies low-velocity or stagnant SKUs holding capital for promotional markdowns.",
        "is_enabled": 1,
        "recipient_email": "merchandising@grocerypro.in",
        "threshold_days": 30,
        "auto_create_po": 0,
    },
)


def _ensure_automation_rules(db):
    existing = {r.rule_code for r in db.query(AutomationRule).all()}
    added = False
    for spec in DEFAULT_AUTOMATION_RULES:
        if spec["rule_code"] not in existing:
            db.add(AutomationRule(**spec))
            added = True
    if added:
        db.flush()


def get_sales_analytics_dashboard(
    period=None,
    start_date=None,
    end_date=None,
    granularity="daily",
    category=None,
    payment_method=None,
):
    """
    Build rich interactive chart time-series (hourly/daily/weekly/monthly), payment mode share,
    category breakdown, and peak-hour insights backed strictly by Decimal & integer paise math.
    """
    g = str(granularity or "daily").strip().lower()
    if g not in ("hourly", "daily", "weekly", "monthly"):
        g = "daily"

    s_date, e_date, period_label = _resolve_pnl_date_range(start_date, end_date, period)
    cat_filter = str(category or "").strip()
    pm_filter = str(payment_method or "").strip()

    def _pct(num, den):
        if den <= Decimal("0.00"):
            return 0.0
        return round(float((num / den) * Decimal(100)), 2)

    with get_db() as db:
        prods = db.query(Product).all()
        prod_map = {p.name: p for p in prods}
        categories = sorted({(p.category or "General") for p in prods if p.is_active == 1})

        q = db.query(Sale)
        if s_date:
            q = q.filter(Sale.sold_at >= f"{s_date} 00:00:00")
        if e_date:
            q = q.filter(Sale.sold_at <= f"{e_date} 23:59:59")
        sales = q.order_by(Sale.sold_at.asc()).all()

        buckets = {}
        cat_map = {}
        pay_map = {"Cash": Decimal("0.00"), "UPI": Decimal("0.00"), "Card": Decimal("0.00")}
        hour_map = {h: {"hour": h, "label": f"{h:02d}:00", "gross_sales": Decimal("0.00"), "orders": set(), "units": 0} for h in range(24)}
        tot_gross = Decimal("0.00")
        tot_net = Decimal("0.00")
        tot_cogs = Decimal("0.00")
        tot_units = 0
        orders_set = set()

        for s in sales:
            prod_obj = prod_map.get(s.item_name)
            item_cat = (prod_obj.category if prod_obj and prod_obj.category else "General")
            if cat_filter and item_cat.lower() != cat_filter.lower():
                continue
            pm = (s.payment_method or "Cash").strip()
            if pm_filter and pm.lower() != pm_filter.lower():
                continue

            fin = _extract_sale_financials(s, prod_obj)
            if fin["qty"] <= 0:
                continue

            ts = str(s.sold_at or date.today().strftime("%Y-%m-%d 12:00:00"))
            d_part = ts[:10]
            try:
                hr = int(ts[11:13]) if len(ts) >= 13 else 12
                if not (0 <= hr <= 23):
                    hr = 12
            except ValueError:
                hr = 12

            if g == "hourly":
                b_key = f"{hr:02d}:00"
                b_label = f"{hr:02d}:00–{hr:02d}:59"
            elif g == "daily":
                b_key = d_part
                b_label = d_part
            else:
                b_key, b_label, _, _ = _period_bucket_for_date(d_part, g)

            if b_key not in buckets:
                buckets[b_key] = {
                    "bucket": b_key,
                    "label": b_label,
                    "gross_sales": Decimal("0.00"),
                    "net_revenue": Decimal("0.00"),
                    "cogs": Decimal("0.00"),
                    "units_sold": 0,
                    "orders_set": set(),
                    "payments": {"Cash": Decimal("0.00"), "UPI": Decimal("0.00"), "Card": Decimal("0.00")},
                }
            b = buckets[b_key]
            order_ref = s.invoice_number or f"{s.session_id}:{s.sold_at}"
            b["orders_set"].add(order_ref)
            b["units_sold"] += fin["qty"]
            b["gross_sales"] += fin["gross"]
            b["net_revenue"] += fin["net_rev"]
            b["cogs"] += fin["cogs"]
            b["payments"][pm] = b["payments"].get(pm, Decimal("0.00")) + fin["gross"]

            if item_cat not in cat_map:
                cat_map[item_cat] = {"category": item_cat, "units_sold": 0, "gross_sales": Decimal("0.00"), "net_revenue": Decimal("0.00"), "cogs": Decimal("0.00")}
            cat_map[item_cat]["units_sold"] += fin["qty"]
            cat_map[item_cat]["gross_sales"] += fin["gross"]
            cat_map[item_cat]["net_revenue"] += fin["net_rev"]
            cat_map[item_cat]["cogs"] += fin["cogs"]

            pay_map[pm] = pay_map.get(pm, Decimal("0.00")) + fin["gross"]
            hour_map[hr]["gross_sales"] += fin["gross"]
            hour_map[hr]["orders"].add(order_ref)
            hour_map[hr]["units"] += fin["qty"]

            orders_set.add(order_ref)
            tot_units += fin["qty"]
            tot_gross += fin["gross"]
            tot_net += fin["net_rev"]
            tot_cogs += fin["cogs"]

        series = []
        running_gross = Decimal("0.00")
        for key in sorted(buckets.keys()):
            b = buckets[key]
            gp = b["net_revenue"] - b["cogs"]
            running_gross += b["gross_sales"]
            ord_cnt = len(b["orders_set"])
            aov = (b["gross_sales"] / Decimal(ord_cnt)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if ord_cnt > 0 else Decimal("0.00")
            series.append({
                "bucket": b["bucket"],
                "label": b["label"],
                "orders_count": ord_cnt,
                "units_sold": b["units_sold"],
                "gross_sales": float(b["gross_sales"]),
                "gross_sales_paise": to_paise(b["gross_sales"]),
                "net_revenue": float(b["net_revenue"]),
                "net_revenue_paise": to_paise(b["net_revenue"]),
                "cogs": float(b["cogs"]),
                "gross_profit": float(gp),
                "gross_profit_paise": to_paise(gp),
                "margin_pct": _pct(gp, b["net_revenue"]),
                "avg_order_value": float(aov),
                "cumulative_sales": float(running_gross),
                "payment_breakdown": {k: float(v) for k, v in b["payments"].items()},
            })

        tot_gp = tot_net - tot_cogs
        tot_orders = len(orders_set)
        tot_aov = (tot_gross / Decimal(tot_orders)).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if tot_orders > 0 else Decimal("0.00")

        cat_out = []
        for c in cat_map.values():
            cgp = c["net_revenue"] - c["cogs"]
            cat_out.append({
                "category": c["category"],
                "units_sold": c["units_sold"],
                "gross_sales": float(c["gross_sales"]),
                "gross_sales_paise": to_paise(c["gross_sales"]),
                "net_revenue": float(c["net_revenue"]),
                "gross_profit": float(cgp),
                "margin_pct": _pct(cgp, c["net_revenue"]),
                "share_pct": _pct(c["gross_sales"], tot_gross),
            })
        cat_out.sort(key=lambda x: x["gross_sales"], reverse=True)

        pay_out = [
            {"method": pm_k, "amount": float(pm_v), "amount_paise": to_paise(pm_v), "share_pct": _pct(pm_v, tot_gross)}
            for pm_k, pm_v in pay_map.items()
        ]
        pay_out.sort(key=lambda x: x["amount"], reverse=True)

        hourly_series = [
            {
                "hour": h["hour"],
                "label": h["label"],
                "gross_sales": float(h["gross_sales"]),
                "orders_count": len(h["orders"]),
                "units_sold": h["units"],
            }
            for h in hour_map.values()
        ]
        peak_hour = max(hourly_series, key=lambda x: x["gross_sales"], default=None)
        if peak_hour and peak_hour["gross_sales"] <= 0:
            peak_hour = None
        peak_bucket = max(series, key=lambda x: x["gross_sales"], default=None)

        return {
            "success": True,
            "granularity": g,
            "period": {
                "label": period_label,
                "start_date": s_date or "All time",
                "end_date": e_date or "Present",
                "preset": period or "all",
            },
            "summary": {
                "gross_sales": float(tot_gross),
                "gross_sales_paise": to_paise(tot_gross),
                "net_revenue": float(tot_net),
                "net_revenue_paise": to_paise(tot_net),
                "cogs": float(tot_cogs),
                "gross_profit": float(tot_gp),
                "gross_profit_paise": to_paise(tot_gp),
                "gross_margin_pct": _pct(tot_gp, tot_net),
                "orders_count": tot_orders,
                "units_sold": tot_units,
                "avg_order_value": float(tot_aov),
                "avg_order_value_paise": to_paise(tot_aov),
                "peak_bucket": peak_bucket,
                "peak_hour": peak_hour,
            },
            "series": series,
            "category_breakdown": cat_out,
            "payment_breakdown": pay_out,
            "hourly_heatmap": hourly_series,
            "categories": categories,
        }


def get_best_selling_products_analysis(
    period=None,
    start_date=None,
    end_date=None,
    category=None,
    rank_by="units_sold",
    search=None,
    limit=25,
):
    """
    Generate detailed Best-Selling Product leaderboard with:
    - Daily sales velocity (units/day) & Days-of-Stock Cover
    - ABC Pareto revenue segmentation (Class A: top 70%, Class B: next 20%, Class C: tail)
    - Reorder Urgency flags (CRITICAL_FAST_MOVER / FAST_MOVER / STEADY / SLOW_MOVER)
    - Market-Basket Frequently Bought Together item pairs across invoices
    """
    s_date, e_date, period_label = _resolve_pnl_date_range(start_date, end_date, period)
    cat_filter = str(category or "").strip()
    search_q = str(search or "").strip().lower()
    max_n = min(max(int(limit or 25), 1), 2000)

    def _pct(num, den):
        if den <= Decimal("0.00"):
            return 0.0
        return round(float((num / den) * Decimal(100)), 2)

    with get_db() as db:
        all_prods = db.query(Product).filter(Product.is_active == 1).all()
        prod_map = {p.name: p for p in all_prods}

        q = db.query(Sale)
        if s_date:
            q = q.filter(Sale.sold_at >= f"{s_date} 00:00:00")
        if e_date:
            q = q.filter(Sale.sold_at <= f"{e_date} 23:59:59")
        sales = q.all()

        # Compute effective observation span in days for accurate velocity
        if s_date and e_date:
            try:
                span_days = max(1, (datetime.strptime(e_date, "%Y-%m-%d").date() - datetime.strptime(s_date, "%Y-%m-%d").date()).days + 1)
            except ValueError:
                span_days = 1
        elif sales:
            dates_seen = {str(s.sold_at or "")[:10] for s in sales if s.sold_at}
            span_days = max(1, len(dates_seen))
        else:
            span_days = 1

        sku_stats = {}
        order_baskets = {}

        for p in all_prods:
            sku_stats[p.name] = {
                "item_name": p.name,
                "display_name": p.name.capitalize(),
                "sku": p.sku or f"GP-{p.id:05d}",
                "barcode": p.barcode or "",
                "category": p.category or "General",
                "current_price": to_decimal(p.price),
                "current_cost": to_decimal(p.purchase_cost),
                "current_stock": int(p.stock or 0),
                "min_stock": int(p.min_stock or 3),
                "units_sold": 0,
                "orders_set": set(),
                "gross_sales": Decimal("0.00"),
                "net_revenue": Decimal("0.00"),
                "cogs": Decimal("0.00"),
            }

        for s in sales:
            prod_obj = prod_map.get(s.item_name)
            fin = _extract_sale_financials(s, prod_obj)
            if fin["qty"] <= 0:
                continue
            if s.item_name not in sku_stats:
                sku_stats[s.item_name] = {
                    "item_name": s.item_name,
                    "display_name": s.item_name.capitalize(),
                    "sku": prod_obj.sku if prod_obj and prod_obj.sku else "ARCHIVED",
                    "barcode": prod_obj.barcode if prod_obj and prod_obj.barcode else "",
                    "category": (prod_obj.category if prod_obj and prod_obj.category else "General"),
                    "current_price": to_decimal(prod_obj.price if prod_obj else s.unit_price),
                    "current_cost": to_decimal(prod_obj.purchase_cost if prod_obj else s.unit_cost),
                    "current_stock": int(prod_obj.stock or 0) if prod_obj else 0,
                    "min_stock": int(prod_obj.min_stock or 3) if prod_obj else 3,
                    "units_sold": 0,
                    "orders_set": set(),
                    "gross_sales": Decimal("0.00"),
                    "net_revenue": Decimal("0.00"),
                    "cogs": Decimal("0.00"),
                }
            st = sku_stats[s.item_name]
            ord_id = s.invoice_number or f"{s.session_id}:{s.sold_at}"
            st["units_sold"] += fin["qty"]
            st["orders_set"].add(ord_id)
            st["gross_sales"] += fin["gross"]
            st["net_revenue"] += fin["net_rev"]
            st["cogs"] += fin["cogs"]
            order_baskets.setdefault(ord_id, set()).add(s.item_name)

        # Market Basket co-occurrence pairs
        pair_counts = {}
        for basket in order_baskets.values():
            if len(basket) < 2:
                continue
            sorted_items = sorted(basket)
            for i in range(len(sorted_items)):
                for j in range(i + 1, len(sorted_items)):
                    pair = (sorted_items[i], sorted_items[j])
                    pair_counts[pair] = pair_counts.get(pair, 0) + 1
        top_pairs = [
            {
                "item_a": a,
                "item_b": b,
                "label": f"{a.capitalize()} + {b.capitalize()}",
                "co_occurrence_count": cnt,
            }
            for (a, b), cnt in sorted(pair_counts.items(), key=lambda x: x[1], reverse=True)
            if (not search_q or search_q in a.lower() or search_q in b.lower())
        ][:8]

        # Compute totals before filtering for accurate global share & ABC Pareto classification
        tot_rev_all = sum((v["net_revenue"] for v in sku_stats.values()), Decimal("0.00"))
        tot_units_all = sum(v["units_sold"] for v in sku_stats.values())

        # Assign ABC Pareto Class strictly by revenue share
        by_rev = sorted(sku_stats.values(), key=lambda v: v["net_revenue"], reverse=True)
        cum_rev = Decimal("0.00")
        abc_map = {}
        for row in by_rev:
            if row["units_sold"] == 0 or tot_rev_all <= Decimal("0.00"):
                abc_map[row["item_name"]] = "C"
                continue
            share_before = (cum_rev / tot_rev_all) * Decimal(100)
            cum_rev += row["net_revenue"]
            if share_before < Decimal("70"):
                abc_map[row["item_name"]] = "A"
            elif share_before < Decimal("90"):
                abc_map[row["item_name"]] = "B"
            else:
                abc_map[row["item_name"]] = "C"

        products_out = []
        fast_movers_low_stock = []
        slow_movers = []
        for st in sku_stats.values():
            if cat_filter and st["category"].lower() != cat_filter.lower():
                continue
            if search_q and search_q not in st["item_name"].lower() and search_q not in st["sku"].lower():
                continue

            u_sold = st["units_sold"]
            gp = st["net_revenue"] - st["cogs"]
            velocity = round(u_sold / span_days, 2)
            days_left = round(st["current_stock"] / velocity, 1) if velocity > 0 else (999.0 if st["current_stock"] > 0 else 0.0)

            if u_sold == 0:
                urgency = "SLOW_MOVER"
            elif (days_left <= 5.0 or st["current_stock"] <= st["min_stock"]) and (velocity >= 0.5 or u_sold >= 5):
                urgency = "CRITICAL_FAST_MOVER"
            elif velocity >= 1.0 or abc_map.get(st["item_name"]) == "A":
                urgency = "FAST_MOVER"
            elif velocity >= 0.25:
                urgency = "STEADY"
            else:
                urgency = "SLOW_MOVER"

            entry = {
                "item_name": st["item_name"],
                "display_name": st["display_name"],
                "sku": st["sku"],
                "barcode": st["barcode"],
                "category": st["category"],
                "units_sold": u_sold,
                "orders_count": len(st["orders_set"]),
                "units_per_day": velocity,
                "gross_sales": float(st["gross_sales"]),
                "gross_sales_paise": to_paise(st["gross_sales"]),
                "net_revenue": float(st["net_revenue"]),
                "net_revenue_paise": to_paise(st["net_revenue"]),
                "cogs": float(st["cogs"]),
                "gross_profit": float(gp),
                "gross_profit_paise": to_paise(gp),
                "margin_pct": _pct(gp, st["net_revenue"]),
                "revenue_share_pct": _pct(st["net_revenue"], tot_rev_all),
                "units_share_pct": round((u_sold / tot_units_all) * 100, 2) if tot_units_all > 0 else 0.0,
                "abc_class": abc_map.get(st["item_name"], "C"),
                "current_stock": st["current_stock"],
                "min_stock": st["min_stock"],
                "days_of_stock_left": days_left,
                "reorder_urgency": urgency,
                "suggested_reorder_qty": max(int(round(velocity * 14)) - st["current_stock"], st["min_stock"] * 2) if urgency in ("CRITICAL_FAST_MOVER", "FAST_MOVER") else 0,
            }
            products_out.append(entry)
            if urgency == "CRITICAL_FAST_MOVER":
                fast_movers_low_stock.append(entry)
            if urgency == "SLOW_MOVER" and st["current_stock"] > 0:
                slow_movers.append(entry)

        rank_key = rank_by if rank_by in ("units_sold", "net_revenue", "revenue", "gross_profit", "profit", "units_per_day", "velocity") else "units_sold"
        if rank_key == "revenue":
            rank_key = "net_revenue"
        elif rank_key == "profit":
            rank_key = "gross_profit"
        elif rank_key == "velocity":
            rank_key = "units_per_day"

        products_out.sort(key=lambda r: (r[rank_key], r["net_revenue"], r["units_sold"]), reverse=True)
        for idx, item in enumerate(products_out, start=1):
            item["rank"] = idx

        top_sold = [p for p in products_out if p["units_sold"] > 0]
        cat_leaders = {}
        for p in sorted(top_sold, key=lambda x: x["units_sold"], reverse=True):
            if p["category"] not in cat_leaders:
                cat_leaders[p["category"]] = p

        return {
            "success": True,
            "period": {
                "label": period_label,
                "start_date": s_date or "All time",
                "end_date": e_date or "Present",
                "observation_days": span_days,
            },
            "summary": {
                "total_skus_evaluated": len(products_out),
                "active_selling_skus": len(top_sold),
                "total_units_sold": tot_units_all,
                "total_net_revenue": float(tot_rev_all),
                "total_net_revenue_paise": to_paise(tot_rev_all),
                "class_a_count": sum(1 for p in products_out if p["abc_class"] == "A"),
                "fast_movers_at_risk": len(fast_movers_low_stock),
                "slow_movers_with_stock": len(slow_movers),
                "champion_sku": top_sold[0] if top_sold else None,
            },
            "products": products_out[:max_n],
            "fast_movers_needing_reorder": fast_movers_low_stock[:10],
            "slow_movers": slow_movers[:10],
            "category_leaders": list(cat_leaders.values()),
            "frequently_bought_together": top_pairs,
        }


def get_automation_rules():
    with get_db() as db:
        _ensure_automation_rules(db)
        rows = db.query(AutomationRule).order_by(AutomationRule.id.asc()).all()
        return {"success": True, "rules": [r.to_dict() for r in rows]}


def update_automation_rule(rule_code, data, actor="Admin"):
    with get_db() as db:
        _ensure_automation_rules(db)
        rule = db.query(AutomationRule).filter(AutomationRule.rule_code == str(rule_code or "").strip()).first()
        if not rule:
            return {"success": False, "message": f"Automation rule '{rule_code}' not found.", "status": 404}
        if "is_enabled" in data:
            rule.is_enabled = 1 if data["is_enabled"] else 0
        if "recipient_email" in data:
            em = str(data.get("recipient_email") or "").strip()
            if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", em):
                return {"success": False, "message": "Valid recipient email address is required.", "status": 400}
            rule.recipient_email = em[:150]
        if "threshold_days" in data and str(data["threshold_days"]).strip() != "":
            td = int(data["threshold_days"])
            if not (1 <= td <= 365):
                return {"success": False, "message": "threshold_days must be between 1 and 365.", "status": 400}
            rule.threshold_days = td
        if "auto_create_po" in data:
            rule.auto_create_po = 1 if data["auto_create_po"] else 0
        rule.updated_at = datetime.now(timezone.utc)
        _write_audit_log(
            db,
            category="system",
            action="AUTOMATION_RULE_UPDATED",
            entity_type="automation_rule",
            entity_id=rule.rule_code,
            summary=f"Updated automation rule {rule.rule_code} (enabled={bool(rule.is_enabled)})",
            actor=actor,
        )
        db.flush()
        return {"success": True, "message": f"Automation rule '{rule.name}' updated.", "rule": rule.to_dict()}


def _deliver_automation_email(db, recipient_email, subject, html_body, plain_body, tag_prefix, triggered_by):
    os.makedirs(OUTBOX_DIR, exist_ok=True)
    email_cfg = _ensure_email_config(db)
    gst_cfg = db.query(GSTConfig).first()
    store_name = (gst_cfg.store_name if gst_cfg and gst_cfg.store_name else "GroceryPro Enterprise")
    now_dt = datetime.now(timezone.utc)
    msg_id = f"<{tag_prefix}.{secrets.token_hex(4)}@grocerypro.local>"

    msg = EmailMessage()
    msg["Subject"] = subject[:240]
    msg["From"] = f"{email_cfg.from_name} <{email_cfg.from_email}>"
    msg["To"] = recipient_email
    msg["Message-ID"] = msg_id
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    msg.add_attachment(html_body.encode("utf-8"), maintype="text", subtype="html", filename=f"{tag_prefix}_{store_name.replace(' ', '_')}.html")

    outbox_rel = None
    status_val = "simulated_outbox"
    err_msg = None
    if email_cfg.delivery_mode == "smtp":
        try:
            if email_cfg.use_ssl:
                with smtplib.SMTP_SSL(email_cfg.smtp_host, int(email_cfg.smtp_port or 465), timeout=12, context=ssl.create_default_context()) as s:
                    if email_cfg.smtp_username and email_cfg.smtp_password:
                        s.login(email_cfg.smtp_username, email_cfg.smtp_password)
                    s.send_message(msg)
            else:
                with smtplib.SMTP(email_cfg.smtp_host, int(email_cfg.smtp_port or 587), timeout=12) as s:
                    if email_cfg.use_tls:
                        s.starttls(context=ssl.create_default_context())
                    if email_cfg.smtp_username and email_cfg.smtp_password:
                        s.login(email_cfg.smtp_username, email_cfg.smtp_password)
                    s.send_message(msg)
            status_val = "sent"
        except Exception as exc:
            status_val = "failed"
            err_msg = str(exc)[:400]
    else:
        eml_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{now_dt.strftime('%Y%m%d_%H%M%S')}_{tag_prefix}.eml")
        with open(os.path.join(OUTBOX_DIR, eml_name), "wb") as f:
            f.write(msg.as_bytes())
        outbox_rel = f"data/outbox/{eml_name}"
        status_val = "simulated_outbox"

    db.add(EmailDeliveryLog(
        invoice_number=tag_prefix,
        recipient_email=recipient_email,
        subject=subject[:240],
        delivery_mode=email_cfg.delivery_mode,
        status=status_val,
        outbox_file=outbox_rel,
        message_id=msg_id,
        triggered_by=f"auto_{triggered_by}"[:40],
        error_message=err_msg,
    ))
    return status_val, outbox_rel, err_msg


def run_analytics_automations(rule_code=None, recipient_email=None, triggered_by="manual", actor="Admin"):
    """
    Execute analytics & inventory automation rules:
    - daily_sales_digest: generates sales KPI + top 5 best-sellers executive HTML email digest
    - fast_mover_restock: detects high-velocity low-cover SKUs, sends alert & optionally auto-creates a Purchase Order
    - slow_mover_watch: highlights stagnant stocked items for markdown/clearance
    """
    sa_data = get_sales_analytics_dashboard(period="30d", granularity="daily")
    bs_data = get_best_selling_products_analysis(period="30d", rank_by="units_sold", limit=2000)
    slow_days = 30
    with get_db() as db:
        _ensure_automation_rules(db)
        sm_rule = db.query(AutomationRule).filter(AutomationRule.rule_code == "slow_mover_watch").first()
        if sm_rule and sm_rule.threshold_days:
            slow_days = int(sm_rule.threshold_days)
    sm_data = get_slow_moving_products_analysis(lookback_days=slow_days)
    runs_out = []

    with get_db() as db:
        _ensure_automation_rules(db)
        q = db.query(AutomationRule)
        if rule_code:
            q = q.filter(AutomationRule.rule_code == str(rule_code).strip())
        else:
            q = q.filter(AutomationRule.is_enabled == 1)
        rules = q.all()
        if not rules:
            return {"success": False, "message": "No matching enabled automation rules found.", "status": 404}

        now_dt = datetime.now(timezone.utc)
        for rule in rules:
            run_num = f"ARUN-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
            target_email = str(recipient_email or rule.recipient_email or "ops-analytics@grocerypro.in").strip()

            if rule.rule_code == "daily_sales_digest":
                summ = sa_data.get("summary", {})
                top5 = bs_data.get("products", [])[:5]
                rows_html = "".join(
                    f"<tr><td style='padding:6px;border-bottom:1px solid #e5e7eb;'>#{p['rank']}</td>"
                    f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;font-weight:700;'>{p['display_name']}</td>"
                    f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;'>{p['units_sold']}</td>"
                    f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;'>₹{p['net_revenue']:,.2f}</td>"
                    f"<td style='padding:6px;border-bottom:1px solid #e5e7eb;text-align:right;'>{p['abc_class']}</td></tr>"
                    for p in top5
                ) or "<tr><td colspan='5' style='padding:12px;text-align:center;'>No sales in period yet.</td></tr>"
                html_body = (
                    f"<html><body style='font-family:Arial,sans-serif;padding:20px;background:#f8fafc;'>"
                    f"<div style='max-width:640px;margin:0 auto;background:#fff;border-radius:10px;border:1px solid #e2e8f0;padding:20px;'>"
                    f"<h2 style='margin:0 0 8px;color:#065f46;'>Sales Analytics &amp; Best-Sellers Digest</h2>"
                    f"<p style='font-size:13px;color:#374151;'>Gross Sales: <strong>₹{summ.get('gross_sales', 0.0):,.2f}</strong> &bull; Orders: <strong>{summ.get('orders_count', 0)}</strong> &bull; Gross Profit: <strong>₹{summ.get('gross_profit', 0.0):,.2f}</strong></p>"
                    f"<table style='width:100%;border-collapse:collapse;font-size:12.5px;margin-top:10px;'><thead><tr style='background:#f1f5f9;'><th>Rank</th><th style='text-align:left;'>Product</th><th style='text-align:right;'>Units</th><th style='text-align:right;'>Revenue</th><th style='text-align:right;'>ABC</th></tr></thead><tbody>{rows_html}</tbody></table>"
                    f"</div></body></html>"
                )
                plain_body = f"Sales Digest: Gross ₹{summ.get('gross_sales', 0.0):.2f} across {summ.get('orders_count', 0)} orders. Top SKUs analyzed: {len(top5)}."
                em_status, outbox_rel, err_msg = _deliver_automation_email(
                    db, target_email, f"GroceryPro Sales & Best-Sellers Digest ({date.today().strftime('%Y-%m-%d')})",
                    html_body, plain_body, run_num, triggered_by
                )
                run_row = AutomationRunLog(
                    run_number=run_num,
                    rule_code=rule.rule_code,
                    status="failed" if em_status == "failed" else "success",
                    items_processed=len(top5),
                    actions_taken=1 if em_status != "failed" else 0,
                    summary=f"Dispatched Sales & Best-Sellers Digest to {target_email} ({em_status})",
                    details_json=json.dumps({"outbox_file": outbox_rel, "top_skus": [p["item_name"] for p in top5], "error": err_msg}),
                    triggered_by=triggered_by,
                    actor=actor,
                )

            elif rule.rule_code == "fast_mover_restock":
                at_risk = sorted(
                    [
                        p for p in bs_data.get("products", [])
                        if p["units_sold"] > 0 and (p["days_of_stock_left"] <= float(rule.threshold_days or 5) or p["current_stock"] <= p["min_stock"])
                    ],
                    key=lambda x: (x["days_of_stock_left"], -x["units_per_day"]),
                )
                created_po_ref = None
                if at_risk and rule.auto_create_po:
                    active_sup = db.query(Supplier).filter(Supplier.is_active == 1).order_by(Supplier.id.asc()).first()
                    if active_sup:
                        po_ref = f"PO-AUTO-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
                        po = PurchaseOrder(supplier_id=active_sup.id, reference=po_ref, notes="Auto-generated by Fast-Mover Replenishment Rule")
                        db.add(po)
                        db.flush()
                        for item in at_risk[:5]:
                            p_obj = db.query(Product).filter(Product.name == item["item_name"]).first()
                            rec_qty = max(10, int(item.get("suggested_reorder_qty") or 10))
                            cost_d = to_decimal(p_obj.purchase_cost if p_obj else 0)
                            db.add(PurchaseOrderLine(purchase_order_id=po.id, product_name=item["item_name"], ordered_qty=rec_qty, unit_cost=cost_d))
                        created_po_ref = po_ref

                outbox_rel = None
                if at_risk:
                    list_items_html = "".join(
                        f"<li><strong>{x['display_name']}</strong> — Stock: {x['current_stock']}, Velocity: {x['units_per_day']}/day, Suggest PO: +{x['suggested_reorder_qty']}</li>"
                        for x in at_risk[:10]
                    )
                    po_line_html = f"<p>Auto-drafted PO: <strong>{created_po_ref}</strong></p>" if created_po_ref else ""
                    html_body = (
                        f"<html><body style='font-family:Arial,sans-serif;padding:20px;'>"
                        f"<h3>Fast-Mover Replenishment Alert ({len(at_risk)} SKUs &le; {rule.threshold_days}d cover)</h3>"
                        f"<ul>{list_items_html}</ul>"
                        f"{po_line_html}"
                        f"</body></html>"
                    )
                    _, outbox_rel, _ = _deliver_automation_email(
                        db, target_email, f"[Replenishment] {len(at_risk)} Fast-Moving SKUs Low Stock",
                        html_body, f"{len(at_risk)} fast movers low stock.", run_num, triggered_by
                    )
                run_row = AutomationRunLog(
                    run_number=run_num,
                    rule_code=rule.rule_code,
                    status="success",
                    items_processed=len(bs_data.get("products", [])),
                    actions_taken=len(at_risk) + (1 if created_po_ref else 0),
                    summary=f"Flagged {len(at_risk)} fast-movers below {rule.threshold_days}d stock cover" + (f" & drafted {created_po_ref}" if created_po_ref else ""),
                    details_json=json.dumps({"at_risk_skus": [x["item_name"] for x in at_risk], "auto_po": created_po_ref, "outbox_file": outbox_rel}),
                    triggered_by=triggered_by,
                    actor=actor,
                )

            else:  # slow_mover_watch
                slow = sm_data.get("products", [])
                outbox_rel = None
                if slow:
                    slow_list_html = "".join(
                        f"<li><strong>{x['display_name']}</strong> ({x['stagnation_tier']}) — Stock: {x['current_stock']} u, Tied Cost: ₹{x['tied_up_cost_value']:,.2f}, Suggest {x['suggested_markdown_pct']}% markdown</li>"
                        for x in slow[:10]
                    )
                    html_body = (
                        f"<html><body style='font-family:Arial,sans-serif;padding:20px;'>"
                        f"<h3>Slow-Moving &amp; Dead Stock Capital Recovery Report ({len(slow)} SKUs)</h3>"
                        f"<p>Total Tied-Up Cost Capital: <strong>₹{sm_data['summary']['total_tied_up_cost']:,.2f}</strong></p>"
                        f"<ul>{slow_list_html}</ul></body></html>"
                    )
                    _, outbox_rel, _ = _deliver_automation_email(
                        db, target_email, f"[Clearance Watch] {len(slow)} Slow-Moving / Dead Stock SKUs",
                        html_body, f"{len(slow)} slow-moving SKUs identified.", run_num, triggered_by
                    )
                run_row = AutomationRunLog(
                    run_number=run_num,
                    rule_code=rule.rule_code,
                    status="success",
                    items_processed=sm_data["summary"]["total_active_skus_checked"],
                    actions_taken=len(slow),
                    summary=f"Identified {len(slow)} slow/dead stock SKUs (₹{sm_data['summary']['total_tied_up_cost']:.2f} capital tied up)",
                    details_json=json.dumps({"slow_skus": [x["item_name"] for x in slow[:10]], "outbox_file": outbox_rel}),
                    triggered_by=triggered_by,
                    actor=actor,
                )

            rule.last_run_at = now_dt
            db.add(run_row)
            _write_audit_log(
                db,
                category="inventory",
                action="ANALYTICS_AUTOMATION_EXECUTED",
                entity_type="automation_run",
                entity_id=run_num,
                summary=run_row.summary,
                actor=actor,
            )
            db.flush()
            runs_out.append(run_row.to_dict())

    return {
        "success": True,
        "message": f"Executed {len(runs_out)} analytics automation rule(s).",
        "runs": runs_out,
    }


def get_automation_logs(limit=50):
    with get_db() as db:
        rows = db.query(AutomationRunLog).order_by(desc(AutomationRunLog.id)).limit(min(max(int(limit or 50), 1), 200)).all()
        return {"success": True, "logs": [r.to_dict() for r in rows]}


# ── Slow-Moving Stock, Sales Forecasting & Automatic Reorder Engine ──
def get_slow_moving_products_analysis(
    lookback_days=30,
    category=None,
    min_stock_only=True,
    search=None,
    limit=100,
):
    """
    Analyze inventory stagnation, dead stock, tied-up capital, turnover ratios,
    and actionable clearance markdown percentages over a configurable lookback window.
    """
    win_days = min(max(int(lookback_days or 30), 7), 365)
    today_d = date.today()
    start_str = (today_d - timedelta(days=win_days - 1)).strftime("%Y-%m-%d")
    cat_filter = str(category or "").strip()
    search_q = str(search or "").strip().lower()
    max_n = min(max(int(limit or 100), 1), 500)

    with get_db() as db:
        prods = db.query(Product).filter(Product.is_active == 1).all()
        prod_map = {p.name: p for p in prods}
        all_sales = db.query(Sale).order_by(Sale.sold_at.asc()).all()

        win_units = {}
        last_sale_date = {}
        for s in all_sales:
            fin = _extract_sale_financials(s, prod_map.get(s.item_name))
            if fin["qty"] <= 0:
                continue
            d_part = str(s.sold_at or "")[:10]
            if d_part and (s.item_name not in last_sale_date or d_part > last_sale_date[s.item_name]):
                last_sale_date[s.item_name] = d_part
            if not d_part or d_part >= start_str:
                win_units[s.item_name] = win_units.get(s.item_name, 0) + fin["qty"]

        slow_items = []
        tot_tied_cost = Decimal("0.00")
        tot_tied_retail = Decimal("0.00")
        dead_cnt = 0
        crit_slow_cnt = 0
        mod_slow_cnt = 0

        for p in prods:
            stock = int(p.stock or 0)
            if min_stock_only and stock <= 0:
                continue
            p_cat = p.category or "General"
            if cat_filter and p_cat.lower() != cat_filter.lower():
                continue
            p_sku = p.sku or f"GP-{p.id:05d}"
            if search_q and search_q not in p.name.lower() and search_q not in p_sku.lower():
                continue

            sold_qty = int(win_units.get(p.name, 0))
            vel = sold_qty / win_days
            days_supply = round(stock / vel, 1) if vel > 0 else 999.0
            last_d_str = last_sale_date.get(p.name)
            days_since = None
            if last_d_str:
                try:
                    days_since = max(0, (today_d - datetime.strptime(last_d_str, "%Y-%m-%d").date()).days)
                except ValueError:
                    days_since = None

            unit_cost = to_decimal(p.purchase_cost)
            unit_price = to_decimal(p.price)
            tied_cost = (Decimal(stock) * unit_cost).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            tied_retail = (Decimal(stock) * unit_price).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            turnover = round(sold_qty / stock, 2) if stock > 0 else 0.0

            p_dict = p.to_dict()
            exp_status = p_dict.get("expiry_status", "NO_EXPIRY")

            # Classify stagnation tier
            if stock > 0 and sold_qty == 0:
                tier = "DEAD_STOCK"
                dead_cnt += 1
            elif stock > 0 and (days_supply >= 90.0 or vel <= 0.15 or exp_status in ("EXPIRED", "EXPIRING_SOON")):
                tier = "CRITICAL_SLOW"
                crit_slow_cnt += 1
            elif stock > 0 and (days_supply >= 30.0 or turnover < 0.5):
                tier = "MODERATE_SLOW"
                mod_slow_cnt += 1
            else:
                continue  # Moving healthily!

            if exp_status == "EXPIRED":
                rec_action = "WRITE_OFF_EXPIRED"
                md_pct = 100
            elif exp_status == "EXPIRING_SOON":
                rec_action = "URGENT_CLEARANCE_MARKDOWN"
                md_pct = 35
            elif tier == "DEAD_STOCK":
                rec_action = "CLEARANCE_OR_BUNDLE"
                md_pct = 25
            elif tier == "CRITICAL_SLOW":
                rec_action = "MARKDOWN_PROMOTION"
                md_pct = 20
            else:
                rec_action = "COMBO_UPSELL"
                md_pct = 10

            est_unlock = (tied_retail * (Decimal(100 - md_pct) / Decimal(100))).quantize(TWOPLACES, rounding=ROUND_HALF_UP) if md_pct < 100 else Decimal("0.00")
            tot_tied_cost += tied_cost
            tot_tied_retail += tied_retail

            slow_items.append({
                "item_name": p.name,
                "display_name": p.name.capitalize(),
                "sku": p_sku,
                "category": p_cat,
                "current_stock": stock,
                "unit_price": float(unit_price),
                "unit_cost": float(unit_cost),
                "units_sold_in_window": sold_qty,
                "velocity_per_day": round(vel, 3),
                "days_of_supply": days_supply,
                "turnover_ratio": turnover,
                "last_sold_date": last_d_str or "Never",
                "days_since_last_sale": days_since,
                "expiry_date": p.expiry_date or "",
                "expiry_status": exp_status,
                "stagnation_tier": tier,
                "recommended_action": rec_action,
                "suggested_markdown_pct": md_pct,
                "tied_up_cost_value": float(tied_cost),
                "tied_up_cost_paise": to_paise(tied_cost),
                "tied_up_retail_value": float(tied_retail),
                "tied_up_retail_paise": to_paise(tied_retail),
                "estimated_recovery_value": float(est_unlock),
            })

        tier_rank = {"DEAD_STOCK": 0, "CRITICAL_SLOW": 1, "MODERATE_SLOW": 2}
        slow_items.sort(key=lambda x: (tier_rank.get(x["stagnation_tier"], 9), -x["tied_up_cost_paise"], -x["days_of_supply"]))

        return {
            "success": True,
            "lookback_days": win_days,
            "summary": {
                "total_active_skus_checked": len(prods),
                "slow_or_dead_count": len(slow_items),
                "dead_stock_count": dead_cnt,
                "critical_slow_count": crit_slow_cnt,
                "moderate_slow_count": mod_slow_cnt,
                "total_tied_up_cost": float(tot_tied_cost),
                "total_tied_up_cost_paise": to_paise(tot_tied_cost),
                "total_tied_up_retail": float(tot_tied_retail),
                "total_tied_up_retail_paise": to_paise(tot_tied_retail),
            },
            "products": slow_items[:max_n],
        }


def get_sales_forecast_analysis(horizon_days=14, lookback_days=30, category=None):
    """
    Generate zero-dependency statistical time-series Sales Forecast & SKU Demand Forecast:
    - Aggregates continuous daily sales series over lookback window
    - Fits least-squares linear trend + day-of-week seasonality index + 80% confidence interval
    - Projects daily gross sales, profit, order volume, and per-SKU unit demand for horizon_days
    """
    h_days = min(max(int(horizon_days or 14), 1), 90)
    l_days = min(max(int(lookback_days or 30), 7), 180)
    today_d = date.today()
    start_d = today_d - timedelta(days=l_days - 1)
    start_str = start_d.strftime("%Y-%m-%d")
    cat_filter = str(category or "").strip()

    with get_db() as db:
        prods = db.query(Product).filter(Product.is_active == 1).all()
        prod_map = {p.name: p for p in prods}
        sales = db.query(Sale).filter(Sale.sold_at >= f"{start_str} 00:00:00").all()

        # Pre-seed continuous calendar days so zero-sale days are modeled honestly
        daily_map = {}
        for offset in range(l_days):
            d_str = (start_d + timedelta(days=offset)).strftime("%Y-%m-%d")
            daily_map[d_str] = {"gross": Decimal("0.00"), "net": Decimal("0.00"), "cogs": Decimal("0.00"), "orders": set(), "units": 0}

        sku_units = {}
        for s in sales:
            prod_obj = prod_map.get(s.item_name)
            item_cat = (prod_obj.category if prod_obj and prod_obj.category else "General")
            if cat_filter and item_cat.lower() != cat_filter.lower():
                continue
            fin = _extract_sale_financials(s, prod_obj)
            if fin["qty"] <= 0:
                continue
            d_part = str(s.sold_at or "")[:10]
            if d_part in daily_map:
                b = daily_map[d_part]
                b["gross"] += fin["gross"]
                b["net"] += fin["net_rev"]
                b["cogs"] += fin["cogs"]
                b["orders"].add(s.invoice_number or f"{s.session_id}:{s.sold_at}")
                b["units"] += fin["qty"]
            sku_units[s.item_name] = sku_units.get(s.item_name, 0) + fin["qty"]

        sorted_dates = sorted(daily_map.keys())
        y_vals = [float(daily_map[d]["gross"]) for d in sorted_dates]
        profit_vals = [float(daily_map[d]["net"] - daily_map[d]["cogs"]) for d in sorted_dates]
        order_vals = [len(daily_map[d]["orders"]) for d in sorted_dates]

        # Focus regression on active span starting from first day with non-zero sales (if any) so brand-new stores don't over-smooth toward zero
        first_nz = next((idx for idx, val in enumerate(y_vals) if val > 0), max(0, len(y_vals) - 7))
        active_y = y_vals[first_nz:]
        active_dates = sorted_dates[first_nz:]
        active_p = profit_vals[first_nz:]
        active_o = order_vals[first_nz:]

        n = len(active_y)
        mean_y = sum(active_y) / n if n else 0.0
        mean_margin = (sum(active_p) / sum(active_y)) if sum(active_y) > 0 else 0.20
        avg_ord_val = (sum(active_y) / sum(active_o)) if sum(active_o) > 0 else max(mean_y, 1.0)

        # Linear least squares regression y = a + b*x
        if n >= 2:
            x_mean = (n - 1) / 2.0
            num = sum((i - x_mean) * (active_y[i] - mean_y) for i in range(n))
            den = sum((i - x_mean) ** 2 for i in range(n))
            raw_slope = (num / den) if den > 0 else 0.0
            # Dampen extreme slope spikes on short active history (e.g. single-day test spikes)
            max_slope = max(mean_y * 0.12, 1.0)
            slope = max(-max_slope, min(max_slope, raw_slope))
            intercept = mean_y - slope * x_mean
        else:
            slope = 0.0
            intercept = mean_y

        # Residual standard error for 80% prediction interval (z ~ 1.28)
        residuals = [active_y[i] - max(0.0, intercept + slope * i) for i in range(n)]
        rmse = math.sqrt(sum(r * r for r in residuals) / max(1, n - 1)) if n > 1 else mean_y * 0.20
        if rmse <= 0.0:
            rmse = mean_y * 0.15

        # Day-of-week seasonal index (bounded [0.75, 1.35])
        dow_buckets = {d: [] for d in range(7)}
        for d_str, y_v in zip(active_dates, active_y):
            try:
                dow = datetime.strptime(d_str, "%Y-%m-%d").weekday()
                dow_buckets[dow].append(y_v)
            except ValueError:
                pass
        dow_factors = {}
        for dow in range(7):
            vals = dow_buckets[dow]
            if vals and mean_y > 0:
                ratio = (sum(vals) / len(vals)) / mean_y
                dow_factors[dow] = max(0.75, min(1.35, ratio))
            else:
                dow_factors[dow] = 1.0

        historical_series = [
            {
                "date": d_str,
                "actual_sales": round(y_vals[i], 2),
                "actual_profit": round(profit_vals[i], 2),
                "orders_count": order_vals[i],
            }
            for i, d_str in enumerate(sorted_dates)
        ]

        forecast_series = []
        tot_fc_sales = Decimal("0.00")
        tot_fc_profit = Decimal("0.00")
        tot_fc_orders = 0.0

        for step in range(1, h_days + 1):
            fut_d = today_d + timedelta(days=step)
            fut_str = fut_d.strftime("%Y-%m-%d")
            x_idx = (n - 1) + step
            base_proj = max(0.0, intercept + slope * x_idx)
            # If mean_y > 0 and linear trend decayed far, anchor gently with moving mean
            blended = 0.7 * base_proj + 0.3 * mean_y
            seasonal = blended * dow_factors.get(fut_d.weekday(), 1.0)
            proj_dec = to_decimal(max(0.0, seasonal))
            margin_band = 1.28 * rmse * math.sqrt(1.0 + step / max(n, 7))
            low_dec = to_decimal(max(0.0, float(proj_dec) - margin_band))
            high_dec = to_decimal(float(proj_dec) + margin_band)
            prof_dec = (proj_dec * to_decimal(max(0.0, mean_margin))).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            est_ords = round(float(proj_dec) / avg_ord_val, 1) if avg_ord_val > 0 else 0.0

            tot_fc_sales += proj_dec
            tot_fc_profit += prof_dec
            tot_fc_orders += est_ords

            forecast_series.append({
                "date": fut_str,
                "forecast_sales": float(proj_dec),
                "forecast_sales_paise": to_paise(proj_dec),
                "lower_bound": float(low_dec),
                "upper_bound": float(high_dec),
                "forecast_profit": float(prof_dec),
                "forecast_orders": est_ords,
            })

        growth_factor = 1.0 + max(-0.25, min(0.50, (slope / mean_y))) if mean_y > 0 else 1.0
        obs_active_days = max(1, len(active_dates))

        sku_forecasts = []
        for p in prods:
            p_cat = p.category or "General"
            if cat_filter and p_cat.lower() != cat_filter.lower():
                continue
            sold_q = int(sku_units.get(p.name, 0))
            if sold_q <= 0:
                continue
            avg_daily = (sold_q / obs_active_days) * growth_factor
            pred_units = max(1, int(math.ceil(avg_daily * h_days)))
            pred_rev = (Decimal(pred_units) * to_decimal(p.price)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            sku_forecasts.append({
                "item_name": p.name,
                "display_name": p.name.capitalize(),
                "sku": p.sku or f"GP-{p.id:05d}",
                "category": p_cat,
                "current_stock": int(p.stock or 0),
                "avg_daily_demand": round(avg_daily, 2),
                "forecast_units": pred_units,
                "forecast_revenue": float(pred_rev),
                "forecast_revenue_paise": to_paise(pred_rev),
            })
        sku_forecasts.sort(key=lambda x: x["forecast_units"], reverse=True)

        trend_dir = "UPWARD" if slope > (mean_y * 0.015) else ("DOWNWARD" if slope < -(mean_y * 0.015) else "STABLE")
        return {
            "success": True,
            "horizon_days": h_days,
            "lookback_days": l_days,
            "summary": {
                "historical_avg_daily_sales": round(mean_y, 2),
                "daily_trend_slope": round(slope, 2),
                "trend_direction": trend_dir,
                "forecast_total_revenue": float(tot_fc_sales),
                "forecast_total_revenue_paise": to_paise(tot_fc_sales),
                "forecast_total_profit": float(tot_fc_profit),
                "forecast_total_profit_paise": to_paise(tot_fc_profit),
                "forecast_estimated_orders": round(tot_fc_orders, 1),
            },
            "historical_series": historical_series,
            "forecast_series": forecast_series,
            "sku_forecasts": sku_forecasts[:30],
        }


def get_reorder_recommendations(
    lead_time_days=3,
    safety_days=4,
    target_cover_days=14,
    lookback_days=30,
    category=None,
    only_needs_reorder=False,
    search=None,
):
    """
    Compute data-driven Automatic Reorder Recommendations per SKU:
    - Factors in SKU demand velocity + active open/partial incoming Purchase Orders
    - Calculates Reorder Point (ROP), Days Until Stockout, Net Available Inventory, and Recommended Order Qty
    - Links suggested supplier & exact Decimal/paise estimated PO spend
    """
    lt_days = min(max(int(lead_time_days or 3), 1), 60)
    sf_days = min(max(int(safety_days or 4), 1), 60)
    cov_days = min(max(int(target_cover_days or 14), lt_days + sf_days), 120)
    win_days = min(max(int(lookback_days or 30), 7), 180)
    start_str = (date.today() - timedelta(days=win_days - 1)).strftime("%Y-%m-%d")
    cat_filter = str(category or "").strip()
    search_q = str(search or "").strip().lower()

    with get_db() as db:
        prods = db.query(Product).filter(Product.is_active == 1).all()
        prod_map = {p.name: p for p in prods}
        sales = db.query(Sale).filter(Sale.sold_at >= f"{start_str} 00:00:00").all()

        active_days_seen = {str(s.sold_at or "")[:10] for s in sales if s.sold_at}
        span = max(1, len(active_days_seen))
        sold_units = {}
        for s in sales:
            fin = _extract_sale_financials(s, prod_map.get(s.item_name))
            if fin["qty"] > 0:
                sold_units[s.item_name] = sold_units.get(s.item_name, 0) + fin["qty"]

        # Open / partial Purchase Orders -> incoming stock & preferred supplier mapping
        suppliers = db.query(Supplier).filter(Supplier.is_active == 1).order_by(Supplier.id.asc()).all()
        sup_by_id = {s.id: s for s in suppliers}
        sup_by_name = {s.name.lower(): s for s in suppliers}
        default_sup = suppliers[0] if suppliers else None

        open_pos = db.query(PurchaseOrder).filter(PurchaseOrder.status.in_(["open", "partial"])).all()
        all_pos = db.query(PurchaseOrder).order_by(desc(PurchaseOrder.id)).all()
        po_map = {po.id: po for po in all_pos}
        open_po_ids = {po.id for po in open_pos}

        incoming_by_prod = {}
        pref_sup_by_prod = {}
        for l in db.query(PurchaseOrderLine).order_by(desc(PurchaseOrderLine.id)).all():
            po = po_map.get(l.purchase_order_id)
            if l.purchase_order_id in open_po_ids:
                rem = max(0, int(l.ordered_qty or 0) - int(l.received_qty or 0))
                incoming_by_prod[l.product_name] = incoming_by_prod.get(l.product_name, 0) + rem
            if l.product_name not in pref_sup_by_prod and po and po.supplier_id in sup_by_id:
                pref_sup_by_prod[l.product_name] = sup_by_id[po.supplier_id]

        # Check batch supplier names as fallback
        for b in db.query(ProductBatch).filter(ProductBatch.supplier_name.isnot(None)).order_by(desc(ProductBatch.id)).all():
            if b.product_name not in pref_sup_by_prod and b.supplier_name:
                m = sup_by_name.get(b.supplier_name.strip().lower())
                if m:
                    pref_sup_by_prod[b.product_name] = m

        recs = []
        tot_est_spend = Decimal("0.00")
        crit_cnt = 0
        high_cnt = 0
        med_cnt = 0
        needs_cnt = 0

        for p in prods:
            p_cat = p.category or "General"
            if cat_filter and p_cat.lower() != cat_filter.lower():
                continue
            p_sku = p.sku or f"GP-{p.id:05d}"
            if search_q and search_q not in p.name.lower() and search_q not in p_sku.lower():
                continue

            cur_stock = int(p.stock or 0)
            min_stk = int(p.min_stock or 3)
            incoming = int(incoming_by_prod.get(p.name, 0))
            net_avail = cur_stock + incoming
            sold_q = int(sold_units.get(p.name, 0))
            daily_demand = sold_q / span if sold_q > 0 else 0.0

            rop = max(min_stk, int(math.ceil(daily_demand * (lt_days + sf_days))))
            target_stock = max(min_stk * 3, int(math.ceil(daily_demand * (cov_days + sf_days))))
            days_to_out = round(cur_stock / daily_demand, 1) if daily_demand > 0 else (999.0 if cur_stock > 0 else 0.0)

            needs = bool(net_avail <= min_stk or (daily_demand > 0 and net_avail <= rop) or cur_stock == 0)
            if only_needs_reorder and not needs:
                continue

            rec_qty = max(0, target_stock - net_avail) if needs else 0
            if cur_stock <= 0 or (daily_demand > 0 and days_to_out <= 2.0 and incoming == 0):
                priority = "CRITICAL_STOCKOUT"
                if needs:
                    crit_cnt += 1
            elif needs and (net_avail <= min_stk or days_to_out <= (lt_days + 2)):
                priority = "HIGH"
                high_cnt += 1
            elif needs:
                priority = "MEDIUM"
                med_cnt += 1
            else:
                priority = "OK"

            if needs:
                needs_cnt += 1

            unit_cost = to_decimal(p.purchase_cost)
            est_cost = (Decimal(rec_qty) * unit_cost).quantize(TWOPLACES, rounding=ROUND_HALF_UP)
            tot_est_spend += est_cost
            sup = pref_sup_by_prod.get(p.name) or default_sup

            recs.append({
                "item_name": p.name,
                "display_name": p.name.capitalize(),
                "sku": p_sku,
                "category": p_cat,
                "current_stock": cur_stock,
                "min_stock": min_stk,
                "incoming_po_qty": incoming,
                "net_available": net_avail,
                "units_sold_in_window": sold_q,
                "daily_demand": round(daily_demand, 2),
                "days_until_stockout": days_to_out,
                "reorder_point": rop,
                "needs_reorder": needs,
                "recommended_order_qty": rec_qty,
                "unit_cost": float(unit_cost),
                "unit_cost_paise": to_paise(unit_cost),
                "estimated_po_cost": float(est_cost),
                "estimated_po_cost_paise": to_paise(est_cost),
                "priority": priority,
                "supplier_id": sup.id if sup else None,
                "supplier_name": sup.name if sup else "Unassigned",
            })

        prio_order = {"CRITICAL_STOCKOUT": 0, "HIGH": 1, "MEDIUM": 2, "OK": 3}
        recs.sort(key=lambda r: (prio_order.get(r["priority"], 9), -r["daily_demand"], r["days_until_stockout"]))

        return {
            "success": True,
            "parameters": {
                "lead_time_days": lt_days,
                "safety_days": sf_days,
                "target_cover_days": cov_days,
                "lookback_days": win_days,
            },
            "summary": {
                "skus_evaluated": len(recs),
                "skus_needing_reorder": needs_cnt,
                "critical_count": crit_cnt,
                "high_count": high_cnt,
                "medium_count": med_cnt,
                "total_recommended_units": sum(r["recommended_order_qty"] for r in recs),
                "estimated_total_po_cost": float(tot_est_spend),
                "estimated_total_po_cost_paise": to_paise(tot_est_spend),
                "incoming_po_units_total": sum(incoming_by_prod.values()),
            },
            "recommendations": recs,
        }


def create_auto_reorder_purchase_orders(
    items=None,
    supplier_id=None,
    lead_time_days=3,
    safety_days=4,
    target_cover_days=14,
    actor="Admin",
):
    """
    Convert Automatic Reorder Recommendations into real open Purchase Orders grouped by supplier.
    """
    if not items:
        rec_data = get_reorder_recommendations(
            lead_time_days=lead_time_days,
            safety_days=safety_days,
            target_cover_days=target_cover_days,
            only_needs_reorder=True,
        )
        items = [
            {
                "product_name": r["item_name"],
                "ordered_qty": r["recommended_order_qty"],
                "unit_cost": r["unit_cost"],
                "supplier_id": supplier_id or r["supplier_id"],
            }
            for r in rec_data.get("recommendations", [])
            if r["recommended_order_qty"] > 0 and r["priority"] in ("CRITICAL_STOCKOUT", "HIGH")
        ]

    if not items:
        return {"success": False, "message": "No critical/high reorder items available to generate a Purchase Order.", "status": 400}

    with get_db() as db:
        active_sups = db.query(Supplier).filter(Supplier.is_active == 1).order_by(Supplier.id.asc()).all()
        if not active_sups:
            return {"success": False, "message": "Register at least one active Supplier before generating Purchase Orders.", "status": 400}
        sup_map = {s.id: s for s in active_sups}
        fallback_sup = sup_map.get(int(supplier_id)) if (supplier_id and str(supplier_id).isdigit() and int(supplier_id) in sup_map) else active_sups[0]

        grouped = {}
        for row in items:
            p_name = str(row.get("product_name") or row.get("item_name") or "").strip().lower()
            qty = int(row.get("ordered_qty") or row.get("qty") or 0)
            if not p_name or qty <= 0:
                continue
            prod = db.query(Product).filter(Product.name == p_name, Product.is_active == 1).first()
            if not prod:
                continue
            cost_dec = to_decimal(row.get("unit_cost") if row.get("unit_cost") is not None else prod.purchase_cost)
            sid = row.get("supplier_id") or supplier_id
            sup = sup_map.get(int(sid)) if (sid and str(sid).isdigit() and int(sid) in sup_map) else fallback_sup
            grouped.setdefault(sup.id, []).append((prod.name, qty, cost_dec))

        if not grouped:
            return {"success": False, "message": "No valid product lines provided for Purchase Order creation.", "status": 400}

        created_orders = []
        now_dt = datetime.now(timezone.utc)
        for sid, lines in grouped.items():
            sup = sup_map[sid]
            ref = f"PO-REC-{now_dt.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(2).upper()}"
            po = PurchaseOrder(
                supplier_id=sid,
                reference=ref,
                notes=f"Auto-Reorder Recommendation PO ({len(lines)} SKU(s))",
            )
            db.add(po)
            db.flush()
            po_lines = []
            for p_name, qty, cost_dec in lines:
                ln = PurchaseOrderLine(purchase_order_id=po.id, product_name=p_name, ordered_qty=qty, unit_cost=cost_dec)
                db.add(ln)
                db.flush()
                po_lines.append(ln.to_dict())
            created_orders.append(po.to_dict(supplier_name=sup.name, lines=po_lines))
            _write_audit_log(
                db,
                category="purchasing",
                action="AUTO_REORDER_PO_CREATED",
                entity_type="purchase_order",
                entity_id=ref,
                summary=f"Auto-created PO {ref} for {sup.name} ({len(lines)} SKU(s))",
                actor=actor,
            )

        return {
            "success": True,
            "message": f"Created {len(created_orders)} Purchase Order(s) from reorder recommendations.",
            "orders": created_orders,
        }








