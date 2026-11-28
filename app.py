import os
import sys
import uuid
from datetime import timedelta
from functools import wraps
from flask import Flask, render_template, request, jsonify, session, redirect, url_for

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from database import (
    init_db, get_all_products, get_product, get_product_by_code,
    update_stock, add_product, record_sale, get_sales_history, get_z_report,
    close_db_session, register_customer, authenticate_customer,
    get_customer_by_id, get_customer_by_email, get_customer_orders,
    authenticate_staff, create_staff_user, change_staff_password,
    get_staff_user_by_id, get_all_staff_users,
    get_cart_db, add_to_cart_db, remove_from_cart_db, clear_cart_db, merge_cart_on_login,
    create_product, update_product, delete_product,
    reserve_stock_and_add_to_cart, release_stock_and_remove_from_cart,
    release_stock_and_clear_cart, atomic_checkout, get_inventory_movements,
    get_dashboard_metrics, get_suppliers, save_supplier, deactivate_supplier,
    get_purchase_orders, create_purchase_order, receive_purchase_order,
    get_low_stock_alerts, quick_restock_product,
    get_expiry_alerts, write_off_expired_stock, markdown_product_price,
    create_product_batch, get_product_batches, get_product_batch_by_id,
    adjust_product_batch, recall_product_batch, write_off_product_batch
)

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static")
)
app.secret_key = os.environ.get('SECRET_KEY', 'kiryana_store_secret_key_2024')
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.permanent_session_lifetime = timedelta(hours=8)

# Cleanup SQLAlchemy scoped session on application context teardown
@app.teardown_appcontext
def shutdown_session(exception=None):
    close_db_session()

# ── Initialise database on startup ──────────────────────────────────
init_db()


# ── Role-Based Access Control (RBAC) Decorators ─────────────────────
def admin_required(view_func):
    """Ensure user has authenticated administrator session."""
    @wraps(view_func)
    def decorated_function(*args, **kwargs):
        if not session.get("admin"):
            if request.path.startswith("/api/"):
                return jsonify({"success": False, "message": "Unauthorized: Administrator privileges required."}), 403
            return redirect(url_for("index", role="admin", error="Admin session required"))
        return view_func(*args, **kwargs)
    return decorated_function


def cashier_required(view_func):
    """Ensure user has authenticated cashier or admin session."""
    @wraps(view_func)
    def decorated_function(*args, **kwargs):
        if not (session.get("cashier") or session.get("admin")):
            if request.path.startswith("/api/"):
                return jsonify({"success": False, "message": "Unauthorized: Cashier or Admin access required."}), 403
            return redirect(url_for("index", role="cashier", error="Cashier session required"))
        return view_func(*args, **kwargs)
    return decorated_function


def get_cart():
    sid = session.get("sid")
    if not sid:
        sid = str(uuid.uuid4())
        session["sid"] = sid
    cust_id = session.get("customer_id")
    return get_cart_db(session_id=sid, customer_id=cust_id), sid


# ── Pages ────────────────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/user")
def user_page():
    return render_template("user.html")

@app.route("/cashier")
@cashier_required
def cashier_page():
    return render_template("cashier.html")

@app.route("/admin")
@admin_required
def admin_page():
    return render_template("admin.html")


# ── Public API ───────────────────────────────────────────────────────
@app.route("/api/items")
def api_items():
    products = get_all_products()
    items = []
    for i, p in enumerate(products, 1):
        item = dict(p)
        item["sku"] = item.get("sku") or f"GP-{i:05d}"
        items.append(item)
    return jsonify(items)


@app.route("/api/items/<item_name>")
def api_get_item(item_name):
    prod = get_product(item_name)
    if not prod:
        return jsonify({"success": False, "message": f"Product '{item_name}' not found."}), 404
    return jsonify({"success": True, "product": prod})


@app.route("/api/items/lookup/<code>")
def api_lookup_item(code):
    """Scanner-safe lookup by EAN/UPC, SKU, or exact product name."""
    product = get_product_by_code(code)
    if not product:
        return jsonify({"success": False, "message": "Barcode or SKU is not in the active catalog."}), 404
    return jsonify({"success": True, "product": product})


@app.route("/api/cart")
def api_cart():
    cart, _ = get_cart()
    items = []
    for name, qty in cart.items():
        prod = get_product(name)
        price = prod["price"] if prod else 0
        items.append({"name": name, "qty": qty, "price": price, "total": price * qty})
    subtotal = round(sum(i["total"] for i in items), 2)
    gst_bps = int(os.environ.get("GST_RATE_BPS", "0"))
    tax = round(subtotal * gst_bps / 10000, 2)
    return jsonify({"items": items, "grand_total": subtotal, "tax": tax,
                    "final_due": round(subtotal + tax, 2), "tax_rate_bps": gst_bps})


@app.route("/api/cart/add", methods=["POST"])
def api_cart_add():
    data = request.json or {}
    item = data.get("item", "").lower().strip()
    qty = data.get("qty", 0)

    cart, sid = get_cart()
    cust_id = session.get("customer_id")
    result = reserve_stock_and_add_to_cart(session_id=sid, item_name=item, qty=qty, customer_id=cust_id)
    status_code = result.pop("status", 200 if result.get("success") else 400)
    return jsonify(result), status_code


@app.route("/api/cart/remove", methods=["POST"])
def api_cart_remove():
    data = request.json or {}
    item = data.get("item", "").lower().strip()
    qty = data.get("qty", 0)

    cart, sid = get_cart()
    cust_id = session.get("customer_id")
    result = release_stock_and_remove_from_cart(session_id=sid, item_name=item, qty=qty, customer_id=cust_id)
    status_code = result.pop("status", 200 if result.get("success") else 400)
    return jsonify(result), status_code


@app.route("/api/cart/clear", methods=["POST"])
def api_cart_clear():
    cart, sid = get_cart()
    cust_id = session.get("customer_id")
    result = release_stock_and_clear_cart(session_id=sid, customer_id=cust_id)
    return jsonify(result)


@app.route("/api/checkout", methods=["POST"])
def api_checkout():
    cart, sid = get_cart()
    cust_id = session.get("customer_id")
    cust_name = session.get("customer_name")
    cust_email = session.get("customer_email")

    data = request.json or {}
    payment_method = data.get("payment_method", "Cash")
    tender_amount = data.get("tender_amount", 0.0)

    result = atomic_checkout(
        session_id=sid,
        payment_method=payment_method,
        tender_amount=tender_amount,
        customer_id=cust_id,
        customer_name=cust_name,
        customer_email=cust_email
    )
    status_code = result.pop("status", 200 if result.get("success") else 400)
    return jsonify(result), status_code


@app.route("/api/cashier/z_report")
@cashier_required
def api_cashier_z_report():
    target_date = request.args.get("date")
    report = get_z_report(target_date)
    return jsonify({"success": True, "report": report})


# ── Staff (Admin & Cashier) Auth API ─────────────────────────────────
@app.route("/api/admin/login", methods=["POST"])
def api_admin_login():
    data = request.json or {}
    identifier = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", "")).strip()

    if not identifier or not password:
        return jsonify({"success": False, "message": "Email/Username and password required."}), 400

    staff = authenticate_staff(identifier, password)
    if staff:
        # Prevent session fixation
        sid = session.get("sid")
        session.clear()
        if sid:
            session["sid"] = sid
        session["user_id"] = staff["id"]
        session["user_name"] = staff["name"]
        session["user_email"] = staff["email"]
        session["role"] = staff["role"]

        if staff["role"] == "admin":
            session["admin"] = True
            session["cashier"] = True
            return jsonify({"success": True, "role": "admin", "user": staff})
        elif staff["role"] == "cashier":
            session["cashier"] = True
            return jsonify({"success": True, "role": "cashier", "user": staff})

    return jsonify({"success": False, "message": "Invalid credentials. For Admin use admin@gmail.com / 123456; For Cashier use cashier@store.io / 123456"}), 401


@app.route("/api/admin/logout", methods=["POST"])
def api_admin_logout():
    session.pop("admin", None)
    session.pop("cashier", None)
    session.pop("role", None)
    session.pop("user_id", None)
    session.pop("user_name", None)
    session.pop("user_email", None)
    return jsonify({"success": True, "message": "Logged out successfully."})


@app.route("/api/admin/change_password", methods=["POST"])
@cashier_required
def api_admin_change_password():
    data = request.json or {}
    old_password = str(data.get("old_password", "")).strip()
    new_password = str(data.get("new_password", "")).strip()
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"success": False, "message": "Staff session required."}), 401
    result = change_staff_password(user_id, old_password, new_password)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


@app.route("/api/admin/staff", methods=["GET", "POST"])
@admin_required
def api_admin_staff():
    if request.method == "POST":
        data = request.json or {}
        username = data.get("username", "")
        email = data.get("email", "")
        password = data.get("password", "")
        role = data.get("role", "cashier")
        name = data.get("name", "")
        result = create_staff_user(username, email, password, role, name)
        status_code = 201 if result.get("success") else 400
        return jsonify(result), status_code
    else:
        staff_list = get_all_staff_users()
        return jsonify({"success": True, "staff": staff_list})


@app.route("/api/admin/stock", methods=["POST"])
@admin_required
def api_admin_stock():
    data = request.json or {}
    item = data.get("item", "").lower().strip()
    try:
        qty = int(data.get("qty", 0))
    except Exception:
        return jsonify({"success": False, "message": "Invalid quantity."}), 400

    if not get_product(item):
        return jsonify({"success": False, "message": f"'{item}' does not exist."}), 404
    if qty < 0:
        return jsonify({"success": False, "message": "Stock cannot be negative."}), 400
    if not update_stock(item, qty, data.get("reason", "Manual stock adjustment"), data.get("reference", "")):
        return jsonify({"success": False, "message": "Unable to update stock."}), 400
    return jsonify({"success": True, "message": f"Stock for '{item.capitalize()}' updated to {qty}."})


@app.route("/api/admin/add_item", methods=["POST"])
@admin_required
def api_admin_add_item():
    data = request.json or {}
    item = data.get("item", "").lower().strip()
    category = data.get("category", "General")
    try:
        qty   = int(data.get("qty", 0))
        price = float(data.get("price", 0))
    except Exception:
        return jsonify({"success": False, "message": "Invalid quantity or price."}), 400
    if not item:
        return jsonify({"success": False, "message": "Item name required."}), 400

    # This older endpoint historically acted as an add-or-update shortcut.
    # Keep that contract; the strict /product/create endpoint rejects duplicates.
    if get_product(item):
        updated = update_product(item, price=price, stock=qty, category=category)
        return jsonify(updated), (200 if updated.get("success") else 400)
    result = create_product(item, price, qty, category, data.get("sku"), data.get("barcode"),
                            data.get("purchase_cost", 0), data.get("min_stock", 3),
                            data.get("expiry_date"), data.get("image_url"), data.get("batch_number"))
    return jsonify(result), (200 if result.get("success") else 400)


@app.route("/api/admin/product/create", methods=["POST"])
@admin_required
def api_admin_product_create():
    """Create a new product with full validation."""
    data = request.json or {}
    name = data.get("name") or data.get("item")
    price = data.get("price", 0)
    stock = data.get("stock") if "stock" in data else data.get("qty", 0)
    category = data.get("category", "General")
    result = create_product(name, price, stock, category, data.get("sku"), data.get("barcode"),
                            data.get("purchase_cost", 0), data.get("min_stock", 3),
                            data.get("expiry_date"), data.get("image_url"), data.get("batch_number"))
    status_code = 201 if result.get("success") else 400
    return jsonify(result), status_code


@app.route("/api/admin/product/update", methods=["POST", "PUT"])
@app.route("/api/admin/product/<item_name>", methods=["PUT", "POST"])
@admin_required
def api_admin_product_update(item_name=None):
    """Update an existing product's details (price, stock, category, rename)."""
    data = request.json or {}
    target_name = item_name or data.get("name") or data.get("item")
    if not target_name:
        return jsonify({"success": False, "message": "Target product name is required."}), 400

    new_name = data.get("new_name")
    price = data.get("price")
    stock = data.get("stock") if "stock" in data else data.get("qty")
    category = data.get("category")

    result = update_product(
        name=target_name,
        new_name=new_name,
        price=price,
        stock=stock,
        category=category,
        sku=data.get("sku"), barcode=data.get("barcode"), purchase_cost=data.get("purchase_cost"),
        min_stock=data.get("min_stock"), expiry_date=data.get("expiry_date"),
        batch_number=data.get("batch_number"), image_url=data.get("image_url")
    )
    status_code = 200 if result.get("success") else (404 if "not found" in result.get("message", "").lower() else 400)
    return jsonify(result), status_code


@app.route("/api/admin/product/delete", methods=["POST", "DELETE"])
@app.route("/api/admin/product/<item_name>", methods=["DELETE"])
@admin_required
def api_admin_product_delete(item_name=None):
    """Delete a product from the catalog and active cart reservations."""
    data = request.json or {} if request.is_json else {}
    target_name = item_name or data.get("name") or data.get("item") or request.args.get("name")
    if not target_name:
        return jsonify({"success": False, "message": "Target product name is required."}), 400

    result = delete_product(target_name)
    status_code = 200 if result.get("success") else 404
    return jsonify(result), status_code


@app.route("/api/admin/sales")
@admin_required
def api_admin_sales():
    """Bonus endpoint: recent sales history."""
    return jsonify(get_sales_history())


@app.route("/api/admin/dashboard")
@admin_required
def api_admin_dashboard():
    return jsonify({"success": True, "dashboard": get_dashboard_metrics()})


@app.route("/api/admin/inventory/movements")
@admin_required
def api_admin_inventory_movements():
    return jsonify({"success": True, "movements": get_inventory_movements(
        request.args.get("limit", 100), request.args.get("product"), request.args.get("direction"))})


@app.route("/api/admin/suppliers", methods=["GET", "POST"])
@app.route("/api/admin/suppliers/<int:supplier_id>", methods=["PUT", "DELETE"])
@admin_required
def api_admin_suppliers(supplier_id=None):
    if request.method == "GET":
        return jsonify({"success": True, "suppliers": get_suppliers()})
    if request.method == "DELETE":
        result = deactivate_supplier(supplier_id)
        return jsonify(result), (200 if result.get("success") else 404)
    result = save_supplier(request.json or {}, supplier_id)
    return jsonify(result), (200 if supplier_id and result.get("success") else 201 if result.get("success") else 400)


@app.route("/api/admin/purchase-orders", methods=["GET", "POST"])
@app.route("/api/admin/purchase-orders/<int:order_id>/receive", methods=["POST"])
@admin_required
def api_admin_purchase_orders(order_id=None):
    if request.method == "GET":
        return jsonify({"success": True, "orders": get_purchase_orders()})
    data = request.json or {}
    if order_id is not None:
        result = receive_purchase_order(order_id, data.get("receipts", []))
        return jsonify(result), (200 if result.get("success") else 400)
    result = create_purchase_order(data.get("supplier_id"), data.get("lines", []), data.get("notes", ""))
    return jsonify(result), (201 if result.get("success") else 400)


# ── Low Stock Notification & Alert API ───────────────────────────────
@app.route("/api/admin/low_stock_alerts")
@app.route("/api/inventory/low_stock_alerts")
@cashier_required
def api_low_stock_alerts():
    """Retrieve detailed low stock and out-of-stock telemetry with reorder suggestions."""
    alerts_data = get_low_stock_alerts()
    return jsonify(alerts_data)


@app.route("/api/admin/product/quick_restock", methods=["POST"])
@admin_required
def api_admin_quick_restock():
    """1-Click quick restock endpoint for products flagged by low stock alerts."""
    data = request.json or {}
    item_name = data.get("name") or data.get("item")
    qty = data.get("qty", 10)
    ref = data.get("reference", "Quick Alert Restock")
    result = quick_restock_product(item_name, qty, reference=ref)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


# ── Expiry Tracking & Alert API ──────────────────────────────────────
@app.route("/api/admin/expiry_alerts")
@app.route("/api/inventory/expiry_alerts")
@cashier_required
def api_expiry_alerts():
    """Retrieve items that are expired or expiring soon with urgency classification and at-risk value."""
    try:
        threshold = int(request.args.get("days", 7))
    except (ValueError, TypeError):
        threshold = 7
    return jsonify(get_expiry_alerts(days_threshold=threshold))


@app.route("/api/admin/product/write_off_expired", methods=["POST"])
@admin_required
def api_admin_write_off_expired():
    """Safely write off and dispose expired inventory with movement audit logging."""
    data = request.json or {}
    item_name = data.get("name") or data.get("item")
    qty = data.get("qty")
    reason = data.get("reason", "Expired Stock Write-Off")
    reference = data.get("reference", "Expiry Audit")
    result = write_off_expired_stock(item_name, qty=qty, reason=reason, reference=reference)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


@app.route("/api/admin/product/markdown", methods=["POST"])
@admin_required
def api_admin_markdown_product():
    """Apply promotional clearance markdown discount to expiring stock."""
    data = request.json or {}
    item_name = data.get("name") or data.get("item")
    discount = data.get("discount_percent", 20)
    result = markdown_product_price(item_name, discount_percent=discount)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


# ── Product Batch & Lot Management API ──────────────────────────────
@app.route("/api/admin/batches", methods=["GET", "POST"])
@cashier_required
def api_admin_batches():
    """List batches or create a new product batch."""
    if request.method == "GET":
        product = request.args.get("product")
        status = request.args.get("status")
        limit = request.args.get("limit", 100)
        return jsonify(get_product_batches(product_name=product, status=status, limit=limit))

    # POST requires Admin access
    if not session.get("admin"):
        return jsonify({"success": False, "message": "Admin privileges required."}), 403

    data = request.json or {}
    product_name = data.get("product_name") or data.get("product") or data.get("item")
    batch_number = data.get("batch_number") or data.get("batch")
    quantity = data.get("quantity") if "quantity" in data else data.get("qty")
    expiry_date = data.get("expiry_date")
    purchase_cost = data.get("purchase_cost", 0.0)
    manufacturing_date = data.get("manufacturing_date")
    supplier_name = data.get("supplier_name")
    notes = data.get("notes")

    result = create_product_batch(
        product_name=product_name,
        batch_number=batch_number,
        quantity=quantity,
        expiry_date=expiry_date,
        purchase_cost=purchase_cost,
        manufacturing_date=manufacturing_date,
        supplier_name=supplier_name,
        notes=notes
    )
    status_code = 201 if result.get("success") else 400
    return jsonify(result), status_code


@app.route("/api/admin/batches/<int:batch_id>/adjust", methods=["POST"])
@admin_required
def api_admin_batch_adjust(batch_id):
    """Adjust quantity of an inventory batch."""
    data = request.json or {}
    new_quantity = data.get("quantity") if "quantity" in data else data.get("qty")
    reason = data.get("reason", "Batch inventory adjustment")
    reference = data.get("reference")
    result = adjust_product_batch(batch_id, new_quantity=new_quantity, reason=reason, reference=reference)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


@app.route("/api/admin/batches/<int:batch_id>/recall", methods=["POST"])
@admin_required
def api_admin_batch_recall(batch_id):
    """Quarantine and recall an entire batch from sale."""
    data = request.json or {}
    reason = data.get("reason", "Quality recall")
    result = recall_product_batch(batch_id, reason=reason)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


@app.route("/api/admin/batches/<int:batch_id>/write_off", methods=["POST"])
@admin_required
def api_admin_batch_write_off(batch_id):
    """Write off / dispose stock from a specific batch."""
    data = request.json or {}
    qty = data.get("quantity") if "quantity" in data else data.get("qty")
    reason = data.get("reason", "Expired or damaged batch write-off")
    reference = data.get("reference")
    result = write_off_product_batch(batch_id, qty=qty, reason=reason, reference=reference)
    status_code = 200 if result.get("success") else 400
    return jsonify(result), status_code


# ── Customer Auth API ────────────────────────────────────────────────
@app.route("/api/customer/register", methods=["POST"])
def api_customer_register():
    data = request.json or {}
    name = data.get("name", "")
    email = data.get("email", "")
    password = data.get("password", "")
    phone = data.get("phone", "")
    address = data.get("address", "")

    result = register_customer(name, email, password, phone, address)
    if not result.get("success"):
        return jsonify(result), 400

    customer = result["customer"]
    sid = session.get("sid")
    if sid:
        merge_cart_on_login(sid, customer["id"])

    session["customer_id"] = customer["id"]
    session["customer_name"] = customer["name"]
    session["customer_email"] = customer["email"]
    session["role"] = "customer"

    return jsonify({
        "success": True,
        "message": "Registration successful! You are now logged in.",
        "customer": customer
    })


@app.route("/api/customer/login", methods=["POST"])
def api_customer_login():
    data = request.json or {}
    email = data.get("email", "")
    password = data.get("password", "")

    customer = authenticate_customer(email, password)
    if not customer:
        return jsonify({"success": False, "message": "Invalid email or password."}), 401

    sid = session.get("sid")
    if sid:
        merge_cart_on_login(sid, customer["id"])

    session["customer_id"] = customer["id"]
    session["customer_name"] = customer["name"]
    session["customer_email"] = customer["email"]
    session["role"] = "customer"

    return jsonify({
        "success": True,
        "message": f"Welcome back, {customer['name']}!",
        "customer": customer
    })


@app.route("/api/customer/logout", methods=["POST"])
def api_customer_logout():
    session.pop("customer_id", None)
    session.pop("customer_name", None)
    session.pop("customer_email", None)
    if session.get("role") == "customer":
        session.pop("role", None)
    return jsonify({"success": True, "message": "Logged out successfully."})


@app.route("/api/customer/me")
def api_customer_me():
    customer_id = session.get("customer_id")
    if not customer_id:
        return jsonify({"logged_in": False})

    customer = get_customer_by_id(customer_id)
    if not customer:
        session.pop("customer_id", None)
        session.pop("customer_name", None)
        session.pop("customer_email", None)
        return jsonify({"logged_in": False})

    return jsonify({
        "logged_in": True,
        "customer": customer
    })


@app.route("/api/customer/orders")
def api_customer_orders():
    customer_id = session.get("customer_id")
    if not customer_id:
        return jsonify({"success": False, "message": "Unauthorized"}), 401
    orders = get_customer_orders(customer_id=customer_id)
    return jsonify({"success": True, "orders": orders})


if __name__ == "__main__":
    app.run(debug=True, port=5000)
