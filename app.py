import os
import secrets
import sys
import uuid
from datetime import timedelta
from functools import wraps

try:
    from flask import (
        Flask, Response, render_template, request, jsonify, session,
        redirect, url_for, render_template_string
    )
    HAS_FLASK = True
except ImportError:
    from standalone_flask_shim import (
        Flask, Response, render_template, request, jsonify, session,
        redirect, url_for, render_template_string
    )
    HAS_FLASK = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


def get_or_create_secret_key():
    """
    Retrieve or generate a cryptographically strong 256-bit secret key.
    Checks environment variable FLASK_SECRET_KEY/SECRET_KEY first.
    If absent, loads or persists a generated key in data/.secret_key,
    eliminating insecure hardcoded default values.
    """
    env_key = os.environ.get("FLASK_SECRET_KEY") or os.environ.get("SECRET_KEY")
    if env_key and str(env_key).strip():
        return str(env_key).strip()

    data_dir = os.path.join(BASE_DIR, "data")
    os.makedirs(data_dir, exist_ok=True)
    key_file = os.path.join(data_dir, ".secret_key")

    if os.path.exists(key_file):
        try:
            with open(key_file, "r", encoding="utf-8") as f:
                saved = f.read().strip()
                if saved and len(saved) >= 32:
                    return saved
        except Exception:
            pass

    token = secrets.token_hex(32)
    try:
        with open(key_file, "w", encoding="utf-8") as f:
            f.write(token)
        if hasattr(os, "chmod"):
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass
    except Exception:
        pass
    return token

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
    adjust_product_batch, recall_product_batch, write_off_product_batch,
    get_gst_config, update_gst_config, get_invoices, get_invoice_by_id_or_number, get_gst_tax_report,
    get_migration_status, get_migration_history, run_migrations,
    get_profit_and_loss_report, add_operating_expense, update_operating_expense,
    get_operating_expenses, get_expense_summary, delete_operating_expense,
    get_product_profit_analysis, get_periodic_financial_reports,
    process_invoice_refund_or_cancel, get_refunds, get_refund_by_identifier, cancel_customer_order,
    get_upi_gateway_config, update_upi_gateway_config, create_upi_payment_intent,
    verify_upi_payment, handle_upi_webhook, get_upi_transactions, get_upi_transaction_status,
    get_email_config, update_email_config, send_invoice_email, get_email_delivery_logs,
    generate_excel_report_bytes,
    SUPPLIER_PAYMENT_METHODS, record_supplier_payment, update_supplier_payment_status, get_supplier_payments,
    get_product_barcode_svg, build_barcode_labels_html, test_physical_barcode_scan,
    log_audit_event, get_advance_audit_logs,
    RETURN_SETTLEMENT_MODES, create_purchase_return, get_purchase_returns,
    get_expiry_notification_config, update_expiry_notification_config,
    evaluate_and_dispatch_expiry_notifications, get_expiry_notification_logs,
    get_store_locations, create_store_location, dispatch_stock_transfer,
    receive_stock_transfer, cancel_stock_transfer, get_stock_transfers,
    get_sales_analytics_dashboard, get_best_selling_products_analysis,
    get_automation_rules, update_automation_rule, run_analytics_automations, get_automation_logs,
    get_slow_moving_products_analysis, get_sales_forecast_analysis,
    get_reorder_recommendations, create_auto_reorder_purchase_orders
)

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static")
)
app.secret_key = get_or_create_secret_key()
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
    customer_gstin = data.get("customer_gstin")
    customer_address = data.get("customer_address")
    customer_state = data.get("customer_state")
    customer_state_code = data.get("customer_state_code")
    company_name = data.get("company_name")
    if data.get("customer_name"):
        cust_name = data.get("customer_name")
    if data.get("customer_email"):
        cust_email = data.get("customer_email")
    upi_order_ref = data.get("upi_order_ref")
    utr_number = data.get("utr_number")

    result = atomic_checkout(
        session_id=sid,
        payment_method=payment_method,
        tender_amount=tender_amount,
        customer_id=cust_id,
        customer_name=cust_name,
        customer_email=cust_email,
        customer_gstin=customer_gstin,
        customer_address=customer_address,
        customer_state=customer_state,
        customer_state_code=customer_state_code,
        company_name=company_name,
        upi_order_ref=upi_order_ref,
        utr_number=utr_number
    )
    status_code = result.pop("status", 200 if result.get("success") else 400)
    if result.get("success"):
        target_email = data.get("customer_email") or cust_email or (result.get("customer") or {}).get("email")
        if target_email:
            try:
                email_cfg = get_email_config().get("config", {})
                if email_cfg.get("is_enabled") and email_cfg.get("auto_send_on_checkout"):
                    result["email_delivery"] = send_invoice_email(
                        result["invoice_number"],
                        recipient_email=target_email,
                        triggered_by="auto_checkout"
                    )
            except Exception as email_exc:
                result["email_delivery"] = {"success": False, "message": str(email_exc)}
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
            try:
                log_audit_event("security", "ADMIN_LOGIN", "staff", str(staff["id"]), f"Admin session started: {staff['email']}", actor=staff["name"], severity="INFO")
            except Exception:
                pass
            return jsonify({"success": True, "role": "admin", "user": staff})
        elif staff["role"] == "cashier":
            session["cashier"] = True
            try:
                log_audit_event("security", "CASHIER_LOGIN", "staff", str(staff["id"]), f"Cashier POS session started: {staff['email']}", actor=staff["name"], severity="INFO")
            except Exception:
                pass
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
        updated = update_product(item, price=price, stock=qty, category=category,
                                 hsn_code=data.get("hsn_code"), gst_rate=data.get("gst_rate"))
        return jsonify(updated), (200 if updated.get("success") else 400)
    result = create_product(item, price, qty, category, data.get("sku"), data.get("barcode"),
                            data.get("purchase_cost", 0), data.get("min_stock", 3),
                            data.get("expiry_date"), data.get("image_url"), data.get("batch_number"),
                            hsn_code=data.get("hsn_code"), gst_rate=data.get("gst_rate"))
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
                            data.get("expiry_date"), data.get("image_url"), data.get("batch_number"),
                            hsn_code=data.get("hsn_code"), gst_rate=data.get("gst_rate"))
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
        batch_number=data.get("batch_number"), image_url=data.get("image_url"),
        hsn_code=data.get("hsn_code"), gst_rate=data.get("gst_rate")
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
    try:
        exp_cfg = get_expiry_notification_config().get("config", {})
        if exp_cfg.get("is_enabled") and exp_cfg.get("auto_send_on_dashboard"):
            evaluate_and_dispatch_expiry_notifications(triggered_by="auto_dashboard", force_send=False, actor="Scheduler")
    except Exception:
        pass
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


# ── GST Configuration & Invoices API ────────────────────────────────
INVOICE_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <title>Tax Invoice - {{ inv.invoice_number }}</title>
  <style>
    @page { size: A4 portrait; margin: 15mm; }
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif; color: #1e293b; margin: 0; padding: 20px; background: #f8fafc; font-size: 13px; line-height: 1.4; }
    .invoice-card { max-width: 800px; margin: 0 auto; background: #fff; padding: 32px; border-radius: 8px; box-shadow: 0 4px 6px -1px rgba(0,0,0,0.1), 0 2px 4px -2px rgba(0,0,0,0.1); }
    .header-table { width: 100%; border-collapse: collapse; margin-bottom: 24px; }
    .header-table td { vertical-align: top; }
    .store-name { font-size: 22px; font-weight: 800; color: #0f172a; margin-bottom: 4px; }
    .invoice-badge { display: inline-block; padding: 4px 10px; border-radius: 4px; font-weight: 700; font-size: 12px; letter-spacing: 0.5px; background: #e0f2fe; color: #0369a1; text-transform: uppercase; margin-bottom: 8px; }
    .meta-box { background: #f1f5f9; padding: 12px 16px; border-radius: 6px; font-size: 12px; }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 20px; margin-bottom: 24px; padding-bottom: 16px; border-bottom: 1px solid #e2e8f0; }
    .section-title { font-size: 11px; font-weight: 700; text-transform: uppercase; color: #64748b; letter-spacing: 0.5px; margin-bottom: 6px; }
    .data-table { width: 100%; border-collapse: collapse; margin-bottom: 20px; font-size: 12px; }
    .data-table th { background: #f8fafc; border: 1px solid #cbd5e1; padding: 8px 10px; text-align: left; font-weight: 700; color: #334155; }
    .data-table td { border: 1px solid #e2e8f0; padding: 8px 10px; }
    .data-table th.num, .data-table td.num { text-align: right; }
    .totals-area { display: flex; justify-content: flex-end; margin-bottom: 24px; }
    .totals-table { width: 340px; border-collapse: collapse; font-size: 13px; }
    .totals-table td { padding: 6px 10px; }
    .totals-table td.label { color: #64748b; }
    .totals-table td.val { text-align: right; font-weight: 600; }
    .grand-row td { border-top: 2px solid #0f172a; border-bottom: 2px solid #0f172a; font-size: 15px; font-weight: 800; color: #0f172a; padding: 8px 10px; }
    .print-btn { display: inline-flex; align-items: center; gap: 6px; background: #0284c7; color: white; border: none; padding: 8px 16px; border-radius: 6px; font-weight: 600; cursor: pointer; text-decoration: none; }
    @media print {
      body { background: white; padding: 0; }
      .invoice-card { box-shadow: none; padding: 0; max-width: 100%; }
      .no-print { display: none !important; }
    }
  </style>
</head>
<body>
  <div class="no-print" style="max-width:800px;margin:0 auto 12px;display:flex;justify-content:space-between;align-items:center;">
    <button class="print-btn" onclick="window.print()">
      🖨️ Print / Save as PDF
    </button>
    <span style="color:#64748b;font-size:12px;">Official GST Tax Invoice (GST Compliant)</span>
  </div>

  <div class="invoice-card">
    <table class="header-table">
      <tr>
        <td>
          <div class="invoice-badge">{{ inv.invoice_type.replace('_', ' ') }}</div>
          <div class="store-name">{{ inv.store_name }}</div>
          <div style="color:#475569;margin-bottom:4px;">{{ inv.store_address }}</div>
          <div style="font-size:12px;"><strong>GSTIN:</strong> {{ inv.store_gstin }} | <strong>State:</strong> {{ inv.store_state }} ({{ inv.store_state_code }})</div>
          {% if inv.store_phone %}<div style="font-size:12px;"><strong>Phone:</strong> {{ inv.store_phone }}</div>{% endif %}
        </td>
        <td style="width:280px;text-align:right;">
          <div class="meta-box" style="text-align:left;">
            <div><strong>Invoice No:</strong> {{ inv.invoice_number }}</div>
            <div><strong>Date &amp; Time:</strong> {{ inv.invoice_date }}</div>
            <div><strong>Place of Supply:</strong> {{ inv.place_of_supply }}</div>
            <div><strong>Payment Mode:</strong> {{ inv.payment_method }}</div>
          </div>
        </td>
      </tr>
    </table>

    <div class="grid-2">
      <div>
        <div class="section-title">Billed To (Recipient / Customer)</div>
        <div style="font-weight:700;font-size:14px;color:#0f172a;">{{ inv.customer_name }}</div>
        {% if inv.customer_address %}<div>{{ inv.customer_address }}</div>{% endif %}
        {% if inv.customer_gstin %}
          <div style="margin-top:4px;"><strong>Customer GSTIN:</strong> <span style="font-family:monospace;font-weight:700;">{{ inv.customer_gstin }}</span></div>
        {% else %}
          <div style="color:#64748b;font-size:11px;margin-top:2px;">Unregistered End Consumer (B2C)</div>
        {% endif %}
        <div><strong>State / Code:</strong> {{ inv.customer_state }} ({{ inv.customer_state_code }})</div>
      </div>
      <div>
        <div class="section-title">Tax &amp; Supply Details</div>
        <div><strong>Place of Supply:</strong> {{ inv.place_of_supply }}</div>
        <div><strong>Supply Category:</strong> {{ 'Inter-State Supply (IGST)' if inv.total_igst > 0 else 'Intra-State Supply (CGST + SGST)' }}</div>
        <div><strong>Reverse Charge Applicable:</strong> No</div>
      </div>
    </div>

    <!-- Line items table -->
    <table class="data-table">
      <thead>
        <tr>
          <th style="width:24px;">#</th>
          <th>Item Description</th>
          <th style="width:60px;">HSN</th>
          <th class="num" style="width:40px;">Qty</th>
          <th class="num" style="width:65px;">Rate (₹)</th>
          <th class="num" style="width:75px;">Taxable (₹)</th>
          <th class="num" style="width:50px;">GST %</th>
          {% if inv.total_igst > 0 %}
            <th class="num" style="width:70px;">IGST (₹)</th>
          {% else %}
            <th class="num" style="width:65px;">CGST (₹)</th>
            <th class="num" style="width:65px;">SGST (₹)</th>
          {% endif %}
          <th class="num" style="width:80px;">Total (₹)</th>
        </tr>
      </thead>
      <tbody>
        {% for it in inv.line_items %}
        <tr>
          <td>{{ loop.index }}</td>
          <td><strong>{{ it.name.capitalize() }}</strong></td>
          <td>{{ it.hsn_code }}</td>
          <td class="num">{{ it.qty }}</td>
          <td class="num">{{ "%.2f"|format(it.price) }}</td>
          <td class="num">{{ "%.2f"|format(it.taxable_value) }}</td>
          <td class="num">{{ "%.1f"|format(it.gst_rate) }}%</td>
          {% if inv.total_igst > 0 %}
            <td class="num">{{ "%.2f"|format(it.igst_amount) }}</td>
          {% else %}
            <td class="num">{{ "%.2f"|format(it.cgst_amount) }}</td>
            <td class="num">{{ "%.2f"|format(it.sgst_amount) }}</td>
          {% endif %}
          <td class="num"><strong>{{ "%.2f"|format(it.total) }}</strong></td>
        </tr>
        {% endfor %}
      </tbody>
    </table>

    <!-- HSN Tax Breakdown Table -->
    <div style="margin-bottom:16px;">
      <div class="section-title">GST Tax Summary (HSN / SAC Breakdown)</div>
      <table class="data-table" style="font-size:11px;">
        <thead>
          <tr>
            <th>HSN / SAC</th>
            <th class="num">Taxable Value</th>
            {% if inv.total_igst > 0 %}
              <th class="num">IGST Rate</th>
              <th class="num">IGST Amount</th>
            {% else %}
              <th class="num">CGST Rate</th>
              <th class="num">CGST Amount</th>
              <th class="num">SGST Rate</th>
              <th class="num">SGST Amount</th>
            {% endif %}
            <th class="num">Total Tax Amount</th>
          </tr>
        </thead>
        <tbody>
          {% for h in inv.tax_summary %}
          <tr>
            <td><strong>{{ h.hsn_code }}</strong></td>
            <td class="num">₹{{ "%.2f"|format(h.taxable_value) }}</td>
            {% if inv.total_igst > 0 %}
              <td class="num">{{ "%.1f"|format(h.gst_rate) }}%</td>
              <td class="num">₹{{ "%.2f"|format(h.igst_amount) }}</td>
            {% else %}
              <td class="num">{{ "%.1f"|format(h.cgst_rate) }}%</td>
              <td class="num">₹{{ "%.2f"|format(h.cgst_amount) }}</td>
              <td class="num">{{ "%.1f"|format(h.sgst_rate) }}%</td>
              <td class="num">₹{{ "%.2f"|format(h.sgst_amount) }}</td>
            {% endif %}
            <td class="num"><strong>₹{{ "%.2f"|format(h.total_tax) }}</strong></td>
          </tr>
          {% endfor %}
        </tbody>
      </table>
    </div>

    <!-- Totals and Signatory -->
    <div style="display:flex;justify-content:space-between;align-items:flex-end;">
      <div style="font-size:11px;color:#64748b;max-width:380px;">
        <div><strong>Terms &amp; Conditions:</strong></div>
        <div>1. Goods returnable within 14 days with original tax invoice.</div>
        <div>2. Certified that all particulars given above are true and correct.</div>
        <div style="margin-top:28px;border-top:1px dashed #cbd5e1;padding-top:4px;display:inline-block;width:180px;text-align:center;">
          Authorised Signatory
        </div>
      </div>
      <div class="totals-area" style="margin-bottom:0;">
        <table class="totals-table">
          <tr>
            <td class="label">Total Taxable Value:</td>
            <td class="val">₹{{ "%.2f"|format(inv.total_taxable_amount) }}</td>
          </tr>
          {% if inv.total_igst > 0 %}
          <tr>
            <td class="label">Integrated Tax (IGST):</td>
            <td class="val">₹{{ "%.2f"|format(inv.total_igst) }}</td>
          </tr>
          {% else %}
          <tr>
            <td class="label">Central Tax (CGST):</td>
            <td class="val">₹{{ "%.2f"|format(inv.total_cgst) }}</td>
          </tr>
          <tr>
            <td class="label">State Tax (SGST):</td>
            <td class="val">₹{{ "%.2f"|format(inv.total_sgst) }}</td>
          </tr>
          {% endif %}
          <tr>
            <td class="label">Total Tax:</td>
            <td class="val">₹{{ "%.2f"|format(inv.total_tax) }}</td>
          </tr>
          <tr class="grand-row">
            <td>Grand Total (₹):</td>
            <td style="text-align:right;">₹{{ "%.2f"|format(inv.grand_total) }}</td>
          </tr>
          {% if inv.payment_method == 'Cash' and inv.tender_amount > 0 %}
          <tr>
            <td class="label">Cash Tendered:</td>
            <td class="val">₹{{ "%.2f"|format(inv.tender_amount) }}</td>
          </tr>
          <tr>
            <td class="label">Change Returned:</td>
            <td class="val" style="color:#16a34a;">₹{{ "%.2f"|format(inv.change_due) }}</td>
          </tr>
          {% endif %}
        </table>
      </div>
    </div>
  </div>
</body>
</html>
"""

@app.route("/api/admin/gst/config", methods=["GET", "POST"])
@cashier_required
def api_admin_gst_config():
    """Retrieve or update store GST configuration."""
    if request.method == "GET":
        return jsonify({"success": True, "config": get_gst_config()})

    # POST requires Admin access
    if not session.get("admin"):
        return jsonify({"success": False, "message": "Admin privileges required."}), 403

    data = request.json or {}
    res = update_gst_config(data)
    status_code = 200 if res.get("success") else 400
    return jsonify(res), status_code


@app.route("/api/invoices", methods=["GET"])
@cashier_required
def api_invoices_list():
    """List issued tax invoices with search and type filters."""
    limit = request.args.get("limit", 50)
    inv_type = request.args.get("type")
    search = request.args.get("search")
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    invoices = get_invoices(limit=limit, invoice_type=inv_type, search=search,
                            start_date=start_date, end_date=end_date)
    return jsonify({"success": True, "invoices": invoices, "total": len(invoices)})


@app.route("/api/invoices/<identifier>", methods=["GET"])
def api_invoice_detail(identifier):
    """Retrieve detailed invoice record."""
    inv = get_invoice_by_id_or_number(identifier)
    if not inv:
        return jsonify({"success": False, "message": "Invoice not found."}), 404

    is_staff = session.get("admin") or session.get("cashier")
    curr_cust_id = session.get("customer_id")
    if not is_staff and (not curr_cust_id or inv.get("customer_id") != curr_cust_id):
        return jsonify({"success": False, "message": "Access denied."}), 403

    return jsonify({"success": True, "invoice": inv})


@app.route("/api/invoices/<identifier>/html", methods=["GET"])
def api_invoice_html(identifier):
    """Render an official, print-ready GST Tax Invoice document."""
    inv = get_invoice_by_id_or_number(identifier)
    if not inv:
        return "Invoice not found", 404

    is_staff = session.get("admin") or session.get("cashier")
    curr_cust_id = session.get("customer_id")
    if not is_staff and (not curr_cust_id or inv.get("customer_id") != curr_cust_id):
        return "Access denied", 403

    return render_template_string(INVOICE_HTML_TEMPLATE, inv=inv)


@app.route("/api/admin/gst/tax_report", methods=["GET"])
@admin_required
def api_admin_gst_tax_report():
    """Generate GSTR-1 tax summary report."""
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    report = get_gst_tax_report(start_date=start_date, end_date=end_date)
    return jsonify(report)


# ── Database Schema Migrations API ───────────────────────────────────
@app.route("/api/admin/migrations", methods=["GET", "POST"])
@admin_required
def api_admin_migrations():
    """Manage and inspect versioned database schema migrations."""
    if request.method == "POST":
        res = run_migrations()
        return jsonify(res)
    status = get_migration_status()
    return jsonify({"success": True, "status": status, "history": status.get("history", [])})


# ── Profit & Loss (P&L) & Operating Expenses API ─────────────────────
@app.route("/api/admin/pnl", methods=["GET"])
@admin_required
def api_admin_pnl_report():
    """Generate comprehensive Profit & Loss (P&L) statement and margin analytics."""
    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")
    period = request.args.get("period")
    report = get_profit_and_loss_report(start_date=start_date, end_date=end_date, period=period)
    return jsonify(report)


@app.route("/api/admin/expenses", methods=["GET", "POST"])
@admin_required
def api_admin_expenses():
    """List with summary metrics or record operating expenses (Rent, Utilities, Salaries, etc.)."""
    if request.method == "GET":
        start_d = request.args.get("start_date")
        end_d = request.args.get("end_date")
        cat = request.args.get("category")
        st = request.args.get("status")
        q = request.args.get("search")
        expenses = get_operating_expenses(
            start_date=start_d,
            end_date=end_d,
            category=cat,
            status=st,
            search=q,
            limit=request.args.get("limit", 200),
        )
        summary = get_expense_summary(
            start_date=start_d, end_date=end_d, category=cat, status=st, search=q
        )
        return jsonify({"success": True, "expenses": expenses, "summary": summary})

    data = request.json or {}
    actor = session.get("admin_name") or session.get("admin_email") or "Admin"
    res = add_operating_expense(
        title=data.get("title"),
        category=data.get("category", "Miscellaneous"),
        amount=data.get("amount"),
        expense_date=data.get("expense_date"),
        payment_method=data.get("payment_method", "Cash"),
        reference=data.get("reference"),
        notes=data.get("notes"),
        created_by=actor,
        vendor_name=data.get("vendor_name"),
        status=data.get("status", "paid"),
        receipt_number=data.get("receipt_number"),
    )
    status_code = 201 if res.get("success") else 400
    return jsonify(res), status_code


@app.route("/api/admin/expenses/<int:expense_id>", methods=["PUT", "DELETE"])
@admin_required
def api_admin_expense_detail(expense_id):
    """Update (or mark paid) / delete an operating expense entry."""
    if request.method == "PUT":
        data = request.json or {}
        res = update_operating_expense(
            expense_id,
            title=data.get("title"),
            category=data.get("category"),
            amount=data.get("amount"),
            expense_date=data.get("expense_date"),
            payment_method=data.get("payment_method"),
            vendor_name=data.get("vendor_name"),
            status=data.get("status"),
            receipt_number=data.get("receipt_number"),
            reference=data.get("reference"),
            notes=data.get("notes"),
        )
        status_code = 200 if res.get("success") else (404 if "not found" in res.get("message", "").lower() else 400)
        return jsonify(res), status_code

    res = delete_operating_expense(expense_id)
    status_code = 200 if res.get("success") else 404
    return jsonify(res), status_code


# ── Refund & Cancellation Management API ─────────────────────────────
@app.route("/api/admin/refunds", methods=["GET"])
@admin_required
def api_admin_refunds_list():
    """List processed refunds and invoice cancellations with financial summary."""
    res = get_refunds(
        limit=request.args.get("limit", 100),
        action_type=request.args.get("action_type"),
        search=request.args.get("search"),
        start_date=request.args.get("start_date"),
        end_date=request.args.get("end_date"),
    )
    return jsonify(res)


@app.route("/api/admin/refunds/<identifier>", methods=["GET"])
@admin_required
def api_admin_refund_detail(identifier):
    """Retrieve a single Credit Note / Refund record by ID or CN-... number."""
    rec = get_refund_by_identifier(identifier)
    if not rec:
        return jsonify({"success": False, "message": "Refund record not found."}), 404
    return jsonify({"success": True, "refund": rec})


@app.route("/api/admin/invoices/<identifier>/refund", methods=["POST"])
@admin_required
def api_admin_invoice_refund(identifier):
    """Atomically cancel an invoice or process full/partial item refund with optional restock."""
    data = request.json or {}
    actor = session.get("admin_name") or session.get("admin_email") or "Admin"
    res = process_invoice_refund_or_cancel(
        invoice_identifier=identifier,
        action_type=data.get("action_type", "full_cancellation"),
        items=data.get("items"),
        reason=data.get("reason", "Customer request"),
        refund_method=data.get("refund_method"),
        restock_items=data.get("restock_items", True),
        actor=actor,
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/financial/product-profit", methods=["GET"])
@admin_required
def api_admin_product_profit_analysis():
    """Return granular product-wise profit, margin, shrinkage, and stock valuation analysis."""
    report = get_product_profit_analysis(
        start_date=request.args.get("start_date"),
        end_date=request.args.get("end_date"),
        period=request.args.get("period"),
        category=request.args.get("category"),
        sort_by=request.args.get("sort_by", "gross_profit"),
        sort_dir=request.args.get("sort_dir", "desc"),
        search=request.args.get("search"),
    )
    return jsonify(report)


@app.route("/api/admin/financial/reports", methods=["GET"])
@admin_required
def api_admin_periodic_financial_reports():
    """Return chronological daily, weekly, or monthly financial reports with P&L and growth metrics."""
    report = get_periodic_financial_reports(
        granularity=request.args.get("granularity", "daily"),
        start_date=request.args.get("start_date"),
        end_date=request.args.get("end_date"),
        limit=request.args.get("limit", 60),
    )
    return jsonify(report)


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


@app.route("/api/customer/orders/<identifier>/cancel", methods=["POST"])
def api_customer_order_cancel(identifier):
    customer_id = session.get("customer_id")
    if not customer_id:
        return jsonify({"success": False, "message": "Unauthorized"}), 401
    data = request.json or {} if request.is_json else {}
    res = cancel_customer_order(identifier, customer_id, reason=data.get("reason", "Cancelled by customer"))
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


# ── Native Excel (.xlsx) Export API ──────────────────────────────────
@app.route("/api/admin/export/excel", methods=["GET"])
@admin_required
def api_admin_export_excel():
    """Export live financial, inventory, GST, expense, and refund reports as native .xlsx."""
    report_type = request.args.get("report_type", "pnl")
    xlsx_bytes, filename = generate_excel_report_bytes(
        report_type=report_type,
        start_date=request.args.get("start_date"),
        end_date=request.args.get("end_date"),
        period=request.args.get("period"),
        granularity=request.args.get("granularity", "daily"),
        category=request.args.get("category"),
        search=request.args.get("search"),
    )
    if xlsx_bytes is None:
        return jsonify({"success": False, "message": f"Unsupported report_type '{report_type}'."}), 400

    return Response(
        xlsx_bytes,
        status=200,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ── Real UPI Payment Gateway APIs ────────────────────────────────────
@app.route("/api/admin/upi/config", methods=["GET", "POST"])
@admin_required
def api_admin_upi_config():
    if request.method == "GET":
        return jsonify(get_upi_gateway_config(include_secrets=False))
    data = request.json or {}
    res = update_upi_gateway_config(data)
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/upi/transactions", methods=["GET"])
@admin_required
def api_admin_upi_transactions():
    res = get_upi_transactions(
        limit=request.args.get("limit", 50),
        status=request.args.get("status"),
        search=request.args.get("search"),
    )
    return jsonify(res)


@app.route("/api/payment/upi/create-order", methods=["POST"])
def api_upi_create_order():
    _, sid = get_cart()
    cust_id = session.get("customer_id")
    data = request.json or {}
    res = create_upi_payment_intent(
        session_id=sid,
        customer_id=cust_id,
        amount=data.get("amount"),
        payer_vpa=data.get("payer_vpa"),
        description=data.get("description"),
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/payment/upi/status/<order_ref>", methods=["GET"])
def api_upi_status(order_ref):
    res = get_upi_transaction_status(order_ref)
    status_code = 200 if res.get("success") else res.get("status", 404)
    return jsonify(res), status_code


@app.route("/api/payment/upi/verify", methods=["POST"])
def api_upi_verify():
    data = request.json or {}
    res = verify_upi_payment(
        order_ref=data.get("order_ref"),
        payment_id=data.get("payment_id"),
        signature=data.get("signature"),
        utr_number=data.get("utr_number"),
        payer_vpa=data.get("payer_vpa"),
        approve_sandbox=bool(data.get("approve_sandbox", False)),
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/webhooks/upi", methods=["POST"])
def api_upi_webhook():
    raw_body = request.get_data() if hasattr(request, "get_data") else None
    payload = request.json or {}
    sig = request.headers.get("X-Razorpay-Signature") or request.headers.get("X-Webhook-Signature") or request.headers.get("X-UPI-Signature")
    res = handle_upi_webhook(payload, raw_body=raw_body, header_signature=sig)
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


# ── Automated Invoice Email Delivery APIs ────────────────────────────
@app.route("/api/admin/email/config", methods=["GET", "POST"])
@admin_required
def api_admin_email_config():
    if request.method == "GET":
        return jsonify(get_email_config(include_secret=False))
    data = request.json or {}
    res = update_email_config(data)
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/email/logs", methods=["GET"])
@admin_required
def api_admin_email_logs():
    res = get_email_delivery_logs(
        limit=request.args.get("limit", 50),
        status=request.args.get("status"),
        search=request.args.get("search"),
    )
    return jsonify(res)


@app.route("/api/admin/email/test", methods=["POST"])
@admin_required
def api_admin_email_test():
    data = request.json or {}
    res = send_invoice_email(
        invoice_identifier=None,
        recipient_email=data.get("recipient_email"),
        triggered_by="test",
        test_mode=True,
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/invoices/<identifier>/send-email", methods=["POST"])
def api_send_invoice_email(identifier):
    """Dispatch tax invoice via SMTP or Outbox for staff or matching authenticated customer."""
    is_staff = bool(session.get("admin_logged_in") or session.get("role") in ("admin", "manager", "cashier"))
    cust_id = session.get("customer_id")
    if not is_staff and not cust_id:
        return jsonify({"success": False, "message": "Authentication required."}), 401

    inv = get_invoice_by_id_or_number(identifier)
    if not inv:
        return jsonify({"success": False, "message": "Invoice not found."}), 404
    if not is_staff and inv.get("customer_id") != cust_id:
        return jsonify({"success": False, "message": "Permission denied for this invoice."}), 403

    data = request.json or {} if request.is_json else {}
    triggered_by = "staff_manual" if is_staff else "customer_manual"
    res = send_invoice_email(
        invoice_identifier=identifier,
        recipient_email=data.get("recipient_email") or data.get("email"),
        triggered_by=triggered_by,
        test_mode=False,
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


# ── Supplier Payment Tracking (Accounts Payable) APIs ────────────────
@app.route("/api/admin/supplier-payments", methods=["GET", "POST"])
@admin_required
def api_admin_supplier_payments():
    if request.method == "GET":
        res = get_supplier_payments(
            supplier_id=request.args.get("supplier_id"),
            purchase_order_id=request.args.get("purchase_order_id"),
            status=request.args.get("status"),
            search=request.args.get("search"),
            start_date=request.args.get("start_date"),
            end_date=request.args.get("end_date"),
            limit=request.args.get("limit", 150),
        )
        return jsonify(res)

    data = request.json or {}
    actor = session.get("admin_name") or session.get("admin_email") or "Admin"
    res = record_supplier_payment(
        supplier_id=data.get("supplier_id"),
        amount=data.get("amount"),
        purchase_order_id=data.get("purchase_order_id"),
        payment_method=data.get("payment_method", "Bank Transfer (NEFT/RTGS)"),
        payment_reference=data.get("payment_reference", ""),
        payment_date=data.get("payment_date"),
        status=data.get("status", "completed"),
        notes=data.get("notes", ""),
        recorded_by=actor,
    )
    status_code = 201 if res.get("success") else res.get("status", 400)
    if res.get("success"):
        try:
            p = res.get("payment", {})
            log_audit_event("purchasing", "SUPPLIER_PAYMENT_RECORDED", "supplier_payment", p.get("payment_number"), f"Recorded ₹{p.get('amount', 0):.2f} via {p.get('payment_method')} to {p.get('supplier_name')}", actor=actor)
        except Exception:
            pass
    return jsonify(res), status_code


@app.route("/api/admin/supplier-payments/<int:payment_id>", methods=["PUT"])
@admin_required
def api_admin_supplier_payment_update(payment_id):
    data = request.json or {}
    res = update_supplier_payment_status(
        payment_id,
        status=data.get("status", "completed"),
        payment_reference=data.get("payment_reference"),
        notes=data.get("notes"),
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/purchase-orders/<int:order_id>/pay", methods=["POST"])
@admin_required
def api_admin_po_pay(order_id):
    """Shortcut endpoint to pay an open/received Purchase Order directly."""
    orders = get_purchase_orders()
    po = next((o for o in orders if o["id"] == order_id), None)
    if not po:
        return jsonify({"success": False, "message": "Purchase order not found."}), 404
    data = request.json or {}
    amt = data.get("amount", po.get("balance_due", 0))
    actor = session.get("admin_name") or session.get("admin_email") or "Admin"
    res = record_supplier_payment(
        supplier_id=po["supplier_id"],
        amount=amt,
        purchase_order_id=order_id,
        payment_method=data.get("payment_method", "Bank Transfer (NEFT/RTGS)"),
        payment_reference=data.get("payment_reference", ""),
        payment_date=data.get("payment_date"),
        status=data.get("status", "completed"),
        notes=data.get("notes", f"Settlement for {po['reference']}"),
        recorded_by=actor,
    )
    status_code = 201 if res.get("success") else res.get("status", 400)
    if res.get("success"):
        try:
            p = res.get("payment", {})
            log_audit_event("purchasing", "SUPPLIER_PAYMENT_RECORDED", "supplier_payment", p.get("payment_number"), f"Recorded ₹{p.get('amount', 0):.2f} via {p.get('payment_method')} to {p.get('supplier_name')}", actor=actor)
        except Exception:
            pass
    return jsonify(res), status_code


# ── Barcode Label Printing & Physical Scanner Testing APIs ───────────
@app.route("/api/admin/barcode/svg/<identifier>", methods=["GET"])
@cashier_required
def api_barcode_svg(identifier):
    svg = get_product_barcode_svg(identifier)
    if not svg:
        return jsonify({"success": False, "message": "Unable to render barcode SVG."}), 400
    return Response(svg, status=200, mimetype="image/svg+xml")


@app.route("/api/admin/barcode/labels/html", methods=["GET"])
@admin_required
def api_admin_barcode_labels_html():
    html_doc = build_barcode_labels_html(
        items_spec=request.args.get("items"),
        item_name=request.args.get("item"),
        copies=request.args.get("copies", 1),
        layout=request.args.get("layout", "grid"),
        batch_number=request.args.get("batch_number"),
        show_price=request.args.get("show_price", "1") not in ("0", "false", "no"),
        show_batch=request.args.get("show_batch", "1") not in ("0", "false", "no"),
        show_expiry=request.args.get("show_expiry", "1") not in ("0", "false", "no"),
    )
    if not html_doc:
        return jsonify({"success": False, "message": "No matching products found for barcode labels."}), 404
    return Response(html_doc, status=200, mimetype="text/html")


@app.route("/api/barcode/scanner-test", methods=["POST"])
@cashier_required
def api_barcode_scanner_test():
    """Verify physical USB HID / Bluetooth scanner input timings, EAN-13 checksum & catalog match."""
    data = request.json or {}
    res = test_physical_barcode_scan(
        code=data.get("code", ""),
        keystroke_intervals_ms=data.get("keystroke_intervals_ms"),
        scan_duration_ms=data.get("scan_duration_ms"),
        device_hint=data.get("device_hint"),
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


# ── Purchase Return Management APIs ──────────────────────────────────
@app.route("/api/admin/purchase-returns", methods=["GET", "POST"])
@admin_required
def api_admin_purchase_returns():
    if request.method == "GET":
        res = get_purchase_returns(
            supplier_id=request.args.get("supplier_id"),
            search=request.args.get("search"),
            limit=request.args.get("limit", 100),
        )
        return jsonify(res)

    data = request.json or {}
    actor = session.get("user_name") or session.get("admin_name") or session.get("user_email") or "Admin"
    res = create_purchase_return(
        supplier_id=data.get("supplier_id"),
        product_name=data.get("product_name"),
        quantity=data.get("quantity"),
        unit_cost=data.get("unit_cost"),
        purchase_order_id=data.get("purchase_order_id"),
        batch_number=data.get("batch_number"),
        settlement_mode=data.get("settlement_mode", "credit_note"),
        reason=data.get("reason", "Damaged / Expired Stock Return"),
        processed_by=actor,
    )
    status_code = 201 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


# ── Automated Expiry Notification APIs ───────────────────────────────
@app.route("/api/admin/expiry-notifications/config", methods=["GET", "POST"])
@admin_required
def api_admin_expiry_notif_config():
    if request.method == "GET":
        return jsonify(get_expiry_notification_config())
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = update_expiry_notification_config(request.json or {}, actor=actor)
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/expiry-notifications/run", methods=["POST"])
@admin_required
def api_admin_expiry_notif_run():
    data = request.json or {} if request.is_json else {}
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = evaluate_and_dispatch_expiry_notifications(
        triggered_by=data.get("triggered_by", "manual"),
        force_send=bool(data.get("force_send", True)),
        recipient_override=data.get("recipient_email"),
        actor=actor,
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/expiry-notifications/logs", methods=["GET"])
@admin_required
def api_admin_expiry_notif_logs():
    return jsonify(get_expiry_notification_logs(limit=request.args.get("limit", 50)))


# ── Inter-Store Stock Transfer APIs ──────────────────────────────────
@app.route("/api/admin/stores", methods=["GET", "POST"])
@admin_required
def api_admin_stores():
    if request.method == "GET":
        return jsonify({"success": True, "stores": get_store_locations()})
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = create_store_location(request.json or {}, actor=actor)
    status_code = 201 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/stock-transfers", methods=["GET", "POST"])
@admin_required
def api_admin_stock_transfers():
    if request.method == "GET":
        res = get_stock_transfers(
            status=request.args.get("status"),
            store_id=request.args.get("store_id"),
            search=request.args.get("search"),
            limit=request.args.get("limit", 100),
        )
        return jsonify(res)

    data = request.json or {}
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = dispatch_stock_transfer(
        from_store_id=data.get("from_store_id"),
        to_store_id=data.get("to_store_id"),
        product_name=data.get("product_name"),
        quantity=data.get("quantity"),
        batch_number=data.get("batch_number"),
        notes=data.get("notes", ""),
        dispatched_by=actor,
        immediate_complete=bool(data.get("immediate_complete", False)),
    )
    status_code = 201 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/stock-transfers/<int:transfer_id>/receive", methods=["POST"])
@admin_required
def api_admin_stock_transfer_receive(transfer_id):
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = receive_stock_transfer(transfer_id, received_by=actor)
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/stock-transfers/<int:transfer_id>/cancel", methods=["POST"])
@admin_required
def api_admin_stock_transfer_cancel(transfer_id):
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = cancel_stock_transfer(transfer_id, actor=actor)
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


# ── Advance Audit Interface & Ledger Forensics API ───────────────────
@app.route("/api/admin/audit/logs", methods=["GET"])
@admin_required
def api_admin_advance_audit_logs():
    res = get_advance_audit_logs(
        category=request.args.get("category"),
        severity=request.args.get("severity"),
        actor=request.args.get("actor"),
        start_date=request.args.get("start_date"),
        end_date=request.args.get("end_date"),
        search=request.args.get("search"),
        limit=request.args.get("limit", 150),
    )
    return jsonify(res)


# ── Interactive Sales Analytics, Best Sellers & Automation APIs ──────
@app.route("/api/admin/analytics/sales-chart", methods=["GET"])
@admin_required
def api_admin_sales_chart_analytics():
    res = get_sales_analytics_dashboard(
        period=request.args.get("period"),
        start_date=request.args.get("start_date"),
        end_date=request.args.get("end_date"),
        granularity=request.args.get("granularity", "daily"),
        category=request.args.get("category"),
        payment_method=request.args.get("payment_method"),
    )
    return jsonify(res)


@app.route("/api/admin/analytics/best-sellers", methods=["GET"])
@admin_required
def api_admin_best_selling_products():
    res = get_best_selling_products_analysis(
        period=request.args.get("period"),
        start_date=request.args.get("start_date"),
        end_date=request.args.get("end_date"),
        category=request.args.get("category"),
        rank_by=request.args.get("rank_by", "units_sold"),
        search=request.args.get("search"),
        limit=request.args.get("limit", 25),
    )
    return jsonify(res)


@app.route("/api/admin/automation/rules", methods=["GET", "POST"])
@admin_required
def api_admin_automation_rules():
    if request.method == "GET":
        return jsonify(get_automation_rules())
    data = request.json or {}
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = update_automation_rule(data.get("rule_code"), data, actor=actor)
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/automation/run", methods=["POST"])
@admin_required
def api_admin_automation_run():
    data = request.json or {} if request.is_json else {}
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = run_analytics_automations(
        rule_code=data.get("rule_code"),
        recipient_email=data.get("recipient_email"),
        triggered_by=data.get("triggered_by", "manual"),
        actor=actor,
    )
    status_code = 200 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


@app.route("/api/admin/automation/logs", methods=["GET"])
@admin_required
def api_admin_automation_logs():
    return jsonify(get_automation_logs(limit=request.args.get("limit", 50)))


@app.route("/api/admin/analytics/slow-movers", methods=["GET"])
@admin_required
def api_admin_slow_movers():
    res = get_slow_moving_products_analysis(
        lookback_days=request.args.get("lookback_days", 30),
        category=request.args.get("category"),
        min_stock_only=request.args.get("min_stock_only", "1") not in ("0", "false", "no"),
        search=request.args.get("search"),
        limit=request.args.get("limit", 100),
    )
    return jsonify(res)


@app.route("/api/admin/analytics/sales-forecast", methods=["GET"])
@admin_required
def api_admin_sales_forecast():
    res = get_sales_forecast_analysis(
        horizon_days=request.args.get("horizon_days", 14),
        lookback_days=request.args.get("lookback_days", 30),
        category=request.args.get("category"),
    )
    return jsonify(res)


@app.route("/api/admin/analytics/reorder-recommendations", methods=["GET"])
@admin_required
def api_admin_reorder_recommendations():
    res = get_reorder_recommendations(
        lead_time_days=request.args.get("lead_time_days", 3),
        safety_days=request.args.get("safety_days", 4),
        target_cover_days=request.args.get("target_cover_days", 14),
        lookback_days=request.args.get("lookback_days", 30),
        category=request.args.get("category"),
        only_needs_reorder=request.args.get("only_needs_reorder", "0") in ("1", "true", "yes"),
        search=request.args.get("search"),
    )
    return jsonify(res)


@app.route("/api/admin/analytics/reorder-recommendations/create-po", methods=["POST"])
@admin_required
def api_admin_reorder_create_po():
    data = request.json or {} if request.is_json else {}
    actor = session.get("user_name") or session.get("user_email") or "Admin"
    res = create_auto_reorder_purchase_orders(
        items=data.get("items"),
        supplier_id=data.get("supplier_id"),
        lead_time_days=data.get("lead_time_days", 3),
        safety_days=data.get("safety_days", 4),
        target_cover_days=data.get("target_cover_days", 14),
        actor=actor,
    )
    status_code = 201 if res.get("success") else res.get("status", 400)
    return jsonify(res), status_code


if __name__ == "__main__":
    app.run(debug=True, port=5000)
