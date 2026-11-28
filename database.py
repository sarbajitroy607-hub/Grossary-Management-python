"""
database.py — SQLite & SQLAlchemy persistent storage for GroceryPro
-------------------------------------------------------------------
Replaces legacy CSV storage with an ACID-compliant SQLite relational
database managed via SQLAlchemy ORM. Includes automatic backward-compatible
migration for existing CSV records.
"""

import csv
import os
from decimal import Decimal, ROUND_HALF_UP
from contextlib import contextmanager
from datetime import date, datetime, timezone

from sqlalchemy import (
    Column,
    DateTime,
    Float,
    Integer,
    String,
    create_engine,
    desc,
    func,
    text,
)
from sqlalchemy.orm import declarative_base, scoped_session, sessionmaker
from werkzeug.security import check_password_hash, generate_password_hash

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
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "email": self.email,
            "phone": self.phone or "",
            "address": self.address or "",
            "created_at": self.created_at.strftime("%Y-%m-%d %H:%M:%S") if self.created_at else "",
        }


class Product(Base):
    __tablename__ = "products"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), unique=True, nullable=False, index=True)
    price = Column(Float, nullable=False)
    stock = Column(Integer, nullable=False, default=0)
    category = Column(String(100), nullable=False, default="General")
    sku = Column(String(64), nullable=True, index=True)
    barcode = Column(String(64), nullable=True, index=True)
    purchase_cost = Column(Float, nullable=False, default=0.0)
    min_stock = Column(Integer, nullable=False, default=3)
    expiry_date = Column(String(10), nullable=True)
    batch_number = Column(String(50), nullable=True)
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

        return {
            "name": self.name,
            "price": float(self.price),
            "stock": int(self.stock),
            "category": self.category or "General",
            "sku": self.sku or f"GP-{self.id:05d}",
            "barcode": self.barcode or "",
            "purchase_cost": float(self.purchase_cost or 0),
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
    customer_id = Column(Integer, index=True, nullable=True)
    customer_name = Column(String(100), nullable=True)
    item_name = Column(String(100), nullable=False)
    qty = Column(Integer, nullable=False, default=1)
    unit_price = Column(Float, nullable=False)
    total = Column(Float, nullable=False)
    sold_at = Column(String(30), nullable=False, index=True)
    payment_method = Column(String(50), nullable=False, default="Cash")
    tender_amount = Column(Float, nullable=False, default=0.0)
    change_due = Column(Float, nullable=False, default=0.0)

    def to_dict(self):
        return {
            "session_id": self.session_id,
            "customer_id": self.customer_id,
            "customer_name": self.customer_name,
            "item_name": self.item_name,
            "qty": self.qty,
            "unit_price": self.unit_price,
            "total": self.total,
            "sold_at": self.sold_at,
            "payment_method": self.payment_method,
            "tender_amount": self.tender_amount,
            "change_due": self.change_due,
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
    reason = Column(String(255), nullable=True)
    reference = Column(String(100), nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), index=True)

    def to_dict(self):
        return {"id": self.id, "product_name": self.product_name, "quantity_delta": self.quantity_delta,
                "quantity_after": self.quantity_after, "movement_type": self.movement_type,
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
    unit_cost = Column(Float, nullable=False, default=0.0)

    def to_dict(self):
        return {"id": self.id, "product_name": self.product_name, "ordered_qty": self.ordered_qty,
                "received_qty": self.received_qty, "remaining_qty": self.ordered_qty - self.received_qty,
                "unit_cost": float(self.unit_cost or 0)}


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
    purchase_cost = Column(Float, nullable=False, default=0.0)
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

        return {
            "id": self.id,
            "product_name": self.product_name,
            "display_name": self.product_name.capitalize(),
            "batch_number": self.batch_number,
            "quantity": int(self.quantity),
            "initial_quantity": int(self.initial_quantity),
            "purchase_cost": float(self.purchase_cost or 0),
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


# ── Initialization & Migration ───────────────────────────────────────
def init_db():
    """
    Ensure the data/ folder exists, create all SQLite tables,
    and seamlessly migrate existing data from CSV files if present.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    Base.metadata.create_all(bind=engine)

    # Lightweight, idempotent SQLite migrations for installations created before
    # the richer catalog and audit fields were introduced.
    try:
        with engine.connect() as conn:
            res = conn.execute(text("PRAGMA table_info(sales);")).fetchall()
            cols = [r[1] for r in res]
            if "customer_id" not in cols:
                conn.execute(text("ALTER TABLE sales ADD COLUMN customer_id INTEGER;"))
            if "customer_name" not in cols:
                conn.execute(text("ALTER TABLE sales ADD COLUMN customer_name VARCHAR(100);"))
            product_cols = [r[1] for r in conn.execute(text("PRAGMA table_info(products);")).fetchall()]
            migrations = {
                "sku": "VARCHAR(64)", "barcode": "VARCHAR(64)", "purchase_cost": "FLOAT DEFAULT 0",
                "min_stock": "INTEGER DEFAULT 3", "expiry_date": "VARCHAR(10)",
                "batch_number": "VARCHAR(50)",
                "image_url": "VARCHAR(255)", "is_active": "INTEGER DEFAULT 1",
            }
            for column, definition in migrations.items():
                if column not in product_cols:
                    conn.execute(text(f"ALTER TABLE products ADD COLUMN {column} {definition};"))
            conn.commit()
    except Exception:
        pass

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

        # Assign durable identifiers to legacy products. Existing supplied
        # identifiers are never overwritten.
        for product in db.query(Product).all():
            if not product.sku:
                product.sku = f"GP-{product.id:05d}"
            if not product.barcode:
                product.barcode = generate_ean13(product.id)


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
                   purchase_cost=0, min_stock=3, expiry_date=None, image_url=None, batch_number=None):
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

        for field in ("sku", "barcode", "batch_number", "image_url"):
            if field in metadata and metadata[field] is not None:
                value = str(metadata[field]).strip() or None
                if field in ("sku", "barcode") and value:
                    conflict = db.query(Product).filter(getattr(Product, field) == value, Product.id != prod.id).first()
                    if conflict:
                        return {"success": False, "message": f"That {field} is already assigned to another product."}
                setattr(prod, field, value)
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
):
    """Insert one sale record with tender reconciliation into SQLite."""
    sold_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    qty_int = int(qty)
    price_val = float(unit_price)
    total_val = round(qty_int * price_val, 2)
    clean_item = str(item_name).lower().strip()

    with get_db() as db:
        sale = Sale(
            session_id=session_id,
            customer_id=int(customer_id) if customer_id else None,
            customer_name=str(customer_name).strip() if customer_name else None,
            item_name=clean_item,
            qty=qty_int,
            unit_price=price_val,
            total=total_val,
            sold_at=sold_at,
            payment_method=payment_method or "Cash",
            tender_amount=round(float(tender_amount or 0.0), 2),
            change_due=round(float(change_due or 0.0), 2),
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


def atomic_checkout(session_id, payment_method="Cash", tender_amount=0.0, customer_id=None, customer_name=None, customer_email=None):
    """
    Executes checkout as a single atomic ACID transaction:
    1. Validates and reads all cart items
    2. Builds receipt and verifies final amounts
    3. Persists each sale line into the `sales` table
    4. Clears active cart lines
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
            unit_price = float(prod.price)
            line_total = round(it.qty * unit_price, 2)
            receipt.append({
                "name": it.item_name,
                "qty": it.qty,
                "price": unit_price,
                "total": line_total
            })

        # Currency arithmetic is performed in paise. GST is configuration, not
        # a made-up universal rate: set GST_RATE_BPS per deployment/category.
        grand_total_paise = sum(int((Decimal(str(i["total"])) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)) for i in receipt)
        grand_total = grand_total_paise / 100
        gst_bps = int(os.environ.get("GST_RATE_BPS", "0"))
        tax_paise = (grand_total_paise * gst_bps + 5000) // 10000
        tax = tax_paise / 100
        final_due = round(grand_total + tax, 2)
        try:
            tender_val = float(tender_amount or 0.0)
        except (ValueError, TypeError):
            tender_val = 0.0

        clean_payment = str(payment_method or "Cash").strip()
        if clean_payment not in ["Cash", "UPI", "Card"]:
            clean_payment = "Cash"

        actual_tender = tender_val if (clean_payment == "Cash" and tender_val > 0) else final_due
        change_due = max(0.0, round(actual_tender - final_due, 2)) if clean_payment == "Cash" else 0.0
        sold_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        low_stock_alerts = []
        expiry_alerts = []
        # Persist sale lines
        for item in receipt:
            prod = db.query(Product).filter(Product.name == item["name"]).with_for_update().first()
            prod.stock -= item["qty"]
            prod.updated_at = datetime.now(timezone.utc)
            db.add(InventoryMovement(product_name=item["name"], quantity_delta=-item["qty"],
                   quantity_after=prod.stock, movement_type="sale", reason="Completed checkout", reference=str(session_id)))

            # FEFO / FIFO Batch Stock Depletion
            needed_batch_qty = item["qty"]
            active_batches = db.query(ProductBatch).filter(
                ProductBatch.product_name == prod.name,
                ProductBatch.status == "active",
                ProductBatch.quantity > 0
            ).all()

            # FEFO: earliest expiry first; batches with no expiry come after (FIFO by id)
            active_batches.sort(key=lambda b: (
                1 if not b.expiry_date else 0,
                b.expiry_date or "",
                b.id
            ))

            for b in active_batches:
                if needed_batch_qty <= 0:
                    break
                deduct_qty = min(b.quantity, needed_batch_qty)
                b.quantity -= deduct_qty
                needed_batch_qty -= deduct_qty
                if b.quantity == 0:
                    b.status = "depleted"
                b.updated_at = datetime.now(timezone.utc)

            # Update product's active batch & expiry to next available batch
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
                item_name=item["name"],
                qty=item["qty"],
                unit_price=item["price"],
                total=item["total"],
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
            "receipt": receipt,
            "grand_total": grand_total,
            "tax": tax,
            "tax_rate_bps": gst_bps,
            "final_due": final_due,
            "payment_method": clean_payment,
            "tender_amount": actual_tender,
            "change_due": change_due,
            "low_stock_alerts": low_stock_alerts,
            "expiry_alerts": expiry_alerts,
            "customer": {
                "id": customer_id,
                "name": customer_name,
                "email": customer_email
            } if customer_id else None,
            "status": 200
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
    """Analytics derived exclusively from persisted products, customers and sales."""
    with get_db() as db:
        products = db.query(Product).filter(Product.is_active == 1).all()
        sales = db.query(Sale).all()
        total_revenue = round(sum(float(s.total or 0) for s in sales), 2)
        total_cost = round(sum(float(s.unit_price or 0) * s.qty for s in sales), 2)
        days = {}
        payments = {"Cash": 0, "UPI": 0, "Card": 0}
        best = {}
        for sale in sales:
            day = (sale.sold_at or "")[:10]
            days[day] = round(days.get(day, 0) + float(sale.total or 0), 2)
            payments[sale.payment_method] = round(payments.get(sale.payment_method, 0) + float(sale.total or 0), 2)
            best[sale.item_name] = best.get(sale.item_name, 0) + int(sale.qty or 0)
        inventory_value = round(sum(float(p.purchase_cost or 0) * p.stock for p in products), 2)
        return {
            "total_revenue": total_revenue, "total_orders": len({(s.session_id, s.sold_at) for s in sales}),
            "total_products": len(products), "low_stock_products": sum(p.stock <= p.min_stock for p in products),
            "total_customers": db.query(Customer).count(), "estimated_gross_profit": round(total_revenue - total_cost, 2),
            "inventory_value": inventory_value, "daily_sales": [{"date": k, "total": v} for k, v in sorted(days.items())[-31:]],
            "payment_distribution": payments,
            "best_selling_products": [{"name": k, "qty": v} for k, v in sorted(best.items(), key=lambda x: x[1], reverse=True)[:5]],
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



