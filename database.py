"""
database.py — SQLite & SQLAlchemy persistent storage for GroceryPro
-------------------------------------------------------------------
Replaces legacy CSV storage with an ACID-compliant SQLite relational
database managed via SQLAlchemy ORM. Includes automatic backward-compatible
migration for existing CSV records.
"""

import csv
import importlib.util
import json
import os
import re
import sys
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
            "unit_price": float(unit_price_dec),
            "unit_price_paise": to_paise(unit_price_dec),
            "total": float(total_dec),
            "total_paise": to_paise(total_dec),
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

    # Payment details
    payment_method = Column(String(50), nullable=False, default="Cash")
    tender_amount = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    change_due = Column(Numeric(12, 2, asdecimal=True), nullable=False, default=Decimal("0.00"))
    status = Column(String(20), nullable=False, default="issued")  # 'issued', 'cancelled'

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

        return {
            "id": self.id,
            "invoice_number": self.invoice_number,
            "session_id": self.session_id,
            "invoice_type": self.invoice_type,
            "invoice_date": self.invoice_date.strftime("%Y-%m-%d %H:%M:%S") if self.invoice_date else "",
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
    reference = Column(String(100), nullable=True)
    notes = Column(String(255), nullable=True)
    created_by = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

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
            "reference": self.reference or "",
            "notes": self.notes or "",
            "created_by": self.created_by or "Admin",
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


AVAILABLE_MIGRATIONS = [
    (1, "001_core_schema", _migration_001_core_schema),
    (2, "002_sales_gst_columns", _migration_002_sales_gst_columns),
    (3, "003_customer_b2b_fields", _migration_003_customer_b2b_fields),
    (4, "004_product_catalog_fields", _migration_004_product_catalog_fields),
    (5, "005_enterprise_tables", _migration_005_enterprise_tables),
    (6, "006_financial_indexes", _migration_006_financial_indexes),
    (7, "007_pnl_and_expenses", _migration_007_pnl_and_expenses),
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
        sales = [s.to_dict() for s in sales_models]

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
                    customer_state_code=None, company_name=None):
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
            "customer": {
                "id": customer_id,
                "name": customer_name,
                "email": customer_email,
                "gstin": clean_gstin
            } if customer_id else None,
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

        total_taxable = sum(i.total_taxable_amount for i in invoices)
        total_cgst = sum(i.total_cgst for i in invoices)
        total_sgst = sum(i.total_sgst for i in invoices)
        total_igst = sum(i.total_igst for i in invoices)
        total_tax = sum(i.total_tax for i in invoices)
        total_turnover = sum(i.grand_total for i in invoices)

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
    """Analytics derived exclusively from persisted products, customers, expenses and sales."""
    with get_db() as db:
        products = db.query(Product).filter(Product.is_active == 1).all()
        prod_cost_map = {p.name: to_decimal(p.purchase_cost) for p in products}
        sales = db.query(Sale).all()

        total_revenue_dec = Decimal("0.00")
        net_sales_dec = Decimal("0.00")
        total_cogs_dec = Decimal("0.00")
        days = {}
        payments = {"Cash": Decimal("0.00"), "UPI": Decimal("0.00"), "Card": Decimal("0.00")}
        best = {}
        for sale in sales:
            s_total = to_decimal(sale.total)
            s_taxable = to_decimal(sale.taxable_value)
            s_net = s_taxable if s_taxable > Decimal("0.00") else s_total
            s_cogs = to_decimal(sale.cogs_total)
            if s_cogs == Decimal("0.00"):
                s_unit_cost = to_decimal(sale.unit_cost)
                if s_unit_cost == Decimal("0.00"):
                    s_unit_cost = prod_cost_map.get(sale.item_name, Decimal("0.00"))
                s_cogs = (s_unit_cost * Decimal(int(sale.qty or 0))).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

            total_revenue_dec += s_total
            net_sales_dec += s_net
            total_cogs_dec += s_cogs

            day = (sale.sold_at or "")[:10]
            days[day] = days.get(day, Decimal("0.00")) + s_total
            pm = sale.payment_method or "Cash"
            payments[pm] = payments.get(pm, Decimal("0.00")) + s_total
            best[sale.item_name] = best.get(sale.item_name, 0) + int(sale.qty or 0)

        gross_profit_dec = net_sales_dec - total_cogs_dec
        opex_dec = sum((to_decimal(e.amount) for e in db.query(OperatingExpense).all()), Decimal("0.00"))
        inventory_value_dec = sum((to_decimal(p.purchase_cost) * Decimal(int(p.stock or 0)) for p in products), Decimal("0.00"))

        return {
            "total_revenue": float(total_revenue_dec),
            "net_revenue": float(net_sales_dec),
            "total_cogs": float(total_cogs_dec),
            "total_orders": len({(s.session_id, s.sold_at) for s in sales}),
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


def add_operating_expense(title, category, amount, expense_date=None, payment_method="Cash",
                          reference=None, notes=None, created_by="Admin"):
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

    with get_db() as db:
        exp = OperatingExpense(
            title=clean_title[:150],
            category=clean_cat[:60],
            amount=amt_dec,
            expense_date=exp_date,
            payment_method=pm[:50],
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


def get_operating_expenses(start_date=None, end_date=None, category=None, limit=200):
    """Retrieve recorded operating expenses with optional date & category filters."""
    with get_db() as db:
        query = db.query(OperatingExpense)
        if start_date:
            query = query.filter(OperatingExpense.expense_date >= str(start_date).strip())
        if end_date:
            query = query.filter(OperatingExpense.expense_date <= str(end_date).strip())
        if category:
            query = query.filter(OperatingExpense.category == str(category).strip())
        rows = query.order_by(desc(OperatingExpense.expense_date), desc(OperatingExpense.id)).limit(
            min(max(int(limit), 1), 500)
        ).all()
        return [r.to_dict() for r in rows]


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
            qty_int = int(s.qty or 0)
            total_units_sold += qty_int
            orders_set.add(s.invoice_number or f"{s.session_id}:{s.sold_at}")

            s_total = to_decimal(s.total)
            s_taxable = to_decimal(s.taxable_value)
            s_tax = to_decimal(s.cgst_amount) + to_decimal(s.sgst_amount) + to_decimal(s.igst_amount)

            if s_taxable > Decimal("0.00"):
                s_net_rev = s_taxable
                # Handle inclusive vs exclusive invoice line total consistency
                if s_total >= s_net_rev:
                    s_gross = s_total
                else:
                    s_gross = s_net_rev + s_tax
            else:
                s_net_rev = s_total
                s_gross = s_total + s_tax

            prod_obj = prod_map.get(s.item_name)
            s_cogs = to_decimal(s.cogs_total)
            if s_cogs == Decimal("0.00"):
                u_cost = to_decimal(s.unit_cost)
                if u_cost == Decimal("0.00") and prod_obj:
                    u_cost = to_decimal(prod_obj.purchase_cost)
                s_cogs = (u_cost * Decimal(qty_int)).quantize(TWOPLACES, rounding=ROUND_HALF_UP)

            if s_cogs > Decimal("0.00"):
                revenue_with_cost_dec += s_net_rev

            gross_sales_dec += s_gross
            net_revenue_dec += s_net_rev
            tax_collected_dec += s_tax
            total_cogs_dec += s_cogs

            s_gp = s_net_rev - s_cogs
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
    Extract exact Decimal revenue, tax, COGS, and unit quantity from a Sale row
    with fallback to product cost basis for legacy records.
    """
    qty_int = int(sale.qty or 0)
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

    return {
        "qty": qty_int,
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
            d_str = (s.sold_at or "")[:10] or date.today().strftime("%Y-%m-%d")
            b = _ensure_bucket(d_str)
            fin = _extract_sale_financials(s, prod_map.get(s.item_name))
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
        return [order.to_dict(suppliers.get(order.supplier_id, "Unknown supplier"),
                [line.to_dict() for line in db.query(PurchaseOrderLine).filter(PurchaseOrderLine.purchase_order_id == order.id).all()]) for order in orders]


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



