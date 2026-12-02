# GroceryPro — Grocery Store Management & POS System

A modern, full-featured **Grocery Store Management & Point of Sale (POS)** web application built with **Python**, **Flask**, **SQLAlchemy**, and **SQLite**. The system provides separate portals for online customers, in-store cashiers, and store managers/administrators with role-based access control, cryptographic password hashing, real-time inventory management, and automated sales reporting.

---

## 🚀 Key Features

### 1. 🗄️ SQLite Database with SQLAlchemy ORM & Transaction-Safe Inventory
- **ACID-Compliant Persistence**: Replaced flat CSV files with an SQLite relational database (`data/store.db`) managed via SQLAlchemy ORM.
- **Transaction-Safe Inventory Updates**: Stock validation, reservation, decrementing, and restoration are executed within isolated atomic database transactions (`with_for_update` row locking / single-transaction commits). Prevents race conditions, overselling, and inventory leakage.
- **Atomic Checkout**: Receipt calculation, sale line item persistence, and active cart cleanup run as a single atomic transaction. Any error triggers an immediate, full rollback.
- **Automatic Migration**: Automatically scans and migrates existing CSV catalog items and sales history on startup without data loss.
- **Connection Management**: Scoped session lifecycle with automatic cleanup handlers on teardown.

### 2. 🔐 Secure Authentication & Role-Based Access Control (RBAC)
- **Cryptographic Password Hashing**: Passwords for customers and staff (Admins and Cashiers) are hashed using salted cryptographic hashing (Werkzeug `generate_password_hash` / `check_password_hash`).
- **Route & API Guards**:
  - `@admin_required`: Restricts inventory restocking, new product creation, staff management, and sales audits to verified administrators.
  - `@cashier_required`: Protects POS transaction terminals and end-of-day Z-Report generation.
  - Unauthenticated access to protected pages automatically redirects to the login portal with informative alerts.
  - Protected API endpoints reject unauthorized calls with `403 Forbidden`.
- **Session Security**: Session cookies configured with `HttpOnly` and `SameSite=Lax` flags, 8-hour lifetime, and session fixation prevention upon login.

### 3. 🛒 Customer Shopping Portal & Persistent Carts (`/user`)
- **Persistent Shopping Carts in SQLite**: Cart items are stored in the `cart_items` table in SQLite rather than volatile server memory. Carts survive server restarts, crashes, and browser reloads.
- **Guest-to-Customer Cart Merge**: Unauthenticated shoppers who add items to their cart retain those items seamlessly when registering or logging in.
- **Cross-Session Retrieval**: Logged-in customers can access their saved shopping cart across different sessions or devices.
- **Customer Registration & Login**: Customers can self-register with their name, email, password, phone, and delivery address.
- **Live Catalog & Cart**: Browse products by category with real-time stock indicators, add/remove quantities, and view live totals.
- **Customer Profiles & Order History**: View previous receipts and order history directly linked to customer accounts.

### 4. 🧾 Cashier Point of Sale (POS) (`/cashier`)
- **Fast Checkout Flow**: Quick product addition, barcode/SKU lookup, and touch keypad.
- **Multiple Payment Tender**: Supports Cash, UPI, and Card. Cash transactions include real-time change calculation.
- **Z-Report Daily Totals**: Generates daily financial summaries showing gross total, tax, net sales, payment method breakdowns, and top-selling items.

### 5. 📊 Admin Dashboard & Full Product CRUD (`/admin`)
- **Full Product CRUD Lifecycle**:
  - **Create**: Add new products with name, price, stock, and category (`POST /api/admin/product/create`, `POST /api/admin/add_item`).
  - **Read**: Fetch catalog listings (`GET /api/items`) or inspect individual products (`GET /api/items/<item_name>`).
  - **Update**: Edit product prices, stock quantities, categories, or rename products with real-time cart synchronization (`PUT /api/admin/product/<item_name>`).
  - **Delete**: Permanently remove items and clean up corresponding active cart reservations (`DELETE /api/admin/product/<item_name>`).
- **Stock Management**: Live stock level tracking, instant inventory adjustment, and low-stock warnings.
- **Staff Administration**: Create new cashier or admin accounts and update passwords.
- **Sales Analytics**: Full transaction log showing date, session, payment method, customer details, and line totals.

### 6. 🔔 Advanced Low Stock Notification System
- **Live Inventory Telemetry**: Automatic detection of products below safety thresholds (`stock <= min_stock`), categorizing into **CRITICAL** (depleted, stock = 0) and **WARNING** (low stock).
- **Interactive Notification Bell & Badge**: Real-time counter badge in the admin navigation header displaying active alerts.
- **Actionable Low-Stock Drawer**: Complete breakdown of item shortages, safety thresholds, and recommended replenishment quantities (`suggested_reorder`).
- **1-Click Quick Restock**: Instant restocking directly from notification alerts (`POST /api/admin/product/quick_restock`) with automated inventory movement audit logging.
- **POS Terminal Checkout Warnings**: Real-time warning toasts dispatched to cashier terminals whenever a sale causes a product to breach its safety threshold.
- **Clickable Dashboard KPI Filtering**: 1-click filtering by clicking "Low Stock Warning" or "Depleted" KPI cards to isolate impacted catalog items.

### 7. ⏳ Product Expiry & Lot/Batch Tracking
- **Batch & Expiry Date Management**: Products track manufacturing/lot numbers (`batch_number`) and expiration dates (`expiry_date`, YYYY-MM-DD) with ISO validation.
- **Automated Urgency Classification**:
  - **`EXPIRED`** (Past expiry date): Red critical alerts, immediate disposal required.
  - **`EXPIRING_SOON`** (≤ 7 days remaining): Amber warning, clearance markdown recommended.
  - **`GOOD` / `FRESH`** (> 7 days remaining): Healthy shelf inventory.
- **Telemetry & Expiry Alerts API (`GET /api/admin/expiry_alerts`)**: Computes days remaining, at-risk inventory value (`stock * price`), and urgency breakdown.
- **POS Sale Guard**: Prevents selling expired products at checkout with automated cashier terminal blocks (`BLOCKED: Cannot sell expired product`). Expiring-soon items trigger informational POS toasts.
- **1-Click Expired Stock Disposal (`POST /api/admin/product/write_off_expired`)**: Safely removes expired inventory with automated `InventoryMovement` audit logging (`movement_type: "write_off"`).
- **Clearance Markdown Promotion (`POST /api/admin/product/markdown`)**: 1-click markdown discount (e.g., -20%) on near-expiry stock to promote fast sell-through.
- **Admin UI Integration**:
  - Expiry Risk KPI card with 1-click catalog filter.
  - Expiry filter dropdown (`All`, `Expired Only`, `Expiring Soon ≤7d`, `Fresh >7d`).
  - Catalog table `Expiry / Batch` column with visual status badges and lot tags.
  - Dual-tab Alert Drawer with dedicated **Expiry Risk** monitoring and disposal controls.

### 8. 📦 Product Batch & Lot Management (FEFO Allocation)
- **Multi-Batch / Lot Architecture**: Real-world grocery inventory tracks multiple independent incoming shipments/batches (`ProductBatch` model) for each SKU with lot numbers, unit purchase costs, manufacturing dates, expiry dates, supplier linkages, and states (`active`, `depleted`, `recalled`, `quarantined`).
- **Automated FEFO (First-Expired, First-Out) Depletion**: Atomic checkout consumes units in strict earliest-expiry order first, falling back to FIFO by batch ID for non-perishable lots. As batches deplete (`quantity = 0`), they automatically transition to `depleted`, advancing product shelf pointers to the next active batch.
- **Batch Lifecycle Operations**:
  - **Receive / Add Batch (`POST /api/admin/batches`)**: Add fresh lots with automatic product stock increment and audit movement trail.
  - **Batch Quantity Adjustment (`POST /api/admin/batches/<id>/adjust`)**: Modify lot counts with required reason and inventory delta tracking.
  - **Safety Recall / Quarantine (`POST /api/admin/batches/<id>/recall`)**: Immediately isolates contaminated or defective lots, deducting remaining units from active salable stock to prevent checkout while maintaining full traceability.
  - **Disposal Write-Off (`POST /api/admin/batches/<id>/write_off`)**: Disposes spoiled or damaged lot units with immutable `write_off` audit logging.
- **Admin Batch & Lot Matrix UI**: Dedicated management section with product and status filters, live batch telemetry chips (Active Batches, Total Units, Recalled Lots), and interactive Receive/Adjust/Recall modals.

### 9. 🧾 Enterprise GST Configuration & Invoicing (HSN & B2B/B2C)
- **Store GST Configuration (`gst_settings` table)**:
  - Stores store legal name, trading address, GSTIN (15-character statutory format with checksum), state name, 2-digit state code, contact details, default tax rate, and configurable invoice prefixes.
  - Tax Calculation Modes:
    - **`inclusive`** (MRP retail pricing): Taxable turnover is back-calculated from shelf price (`taxable = line_total / (1 + rate/100)`).
    - **`exclusive`** (+Tax wholesale pricing): GST is added on top of the shelf price.
- **Product-Level HSN & GST Mapping**:
  - Products track statutory HSN / SAC codes (e.g. 1006 for grains/staples, 3401 for soaps, 2202 for beverages, 1509 for oils, 0401 for dairy) and GST rates (0%, 5%, 12%, 18%, 28%).
  - Category-based smart defaults auto-populate HSN and GST rates during product creation.
- **B2B Tax Invoicing vs B2C Retail Invoicing**:
  - Supports customer GSTIN, trade name, billing address, and recipient state code.
  - Automatic classification: `B2B_TAX_INVOICE` when recipient GSTIN is provided; `B2C_RETAIL_INVOICE` for general consumer sales.
- **Intra-State vs Inter-State Tax Engine**:
  - **Intra-State Supply**: When customer state code matches store state code (e.g. Karnataka 29 -> 29), tax is split exactly 50/50 into **CGST** and **SGST** (0% IGST).
  - **Inter-State Supply**: When customer state code differs (e.g. Karnataka 29 -> Maharashtra 27), tax is charged as 100% **IGST** (0% CGST, 0% SGST).
- **Sequential Consecutive Invoicing (`INV-YYYYMM-XXXX`)**:
  - Automatically generates strictly sequential, collision-free tax invoice numbers with monthly formatting and transaction-safe sequence increments.
- **Official Print-Ready Tax Invoices**:
  - Dedicated endpoint (`GET /api/invoices/<identifier>/html`) rendering standard A4 print-ready tax invoices complete with store and buyer GSTINs, HSN tax summary table, place of supply, and authorized signatory blocks.
- **GSTR-1 Tax Reporting (`GET /api/admin/gst/tax_report`)**:
  - Aggregates taxable turnover, CGST, SGST, IGST pools, total tax liability, and line-item HSN summaries for statutory filing.
- **POS & Admin UI Integration**:
  - Admin GST Management dashboard with telemetry KPI cards, interactive GST configuration modal, invoice search & filter ledger, and full invoice detail inspection modal.
  - Cashier POS terminal with optional collapsible B2B recipient drawer, enhanced receipts showing HSN breakdown, and 1-click access to open official tax invoices.

### 10. 💰 Financial Precision & Currency Engine (Decimal & Paise)
- **Elimination of Floating-Point Inaccuracies**: All monetary values (product prices, purchase costs, taxable line items, CGST/SGST/IGST tax allocations, grand totals, cash tender, and change due) are computed using exact Python `Decimal` arithmetic with standard commercial rounding (`ROUND_HALF_UP`) and stored in relational database columns as `Numeric(12, 2, asdecimal=True)`.
- **Integer Paise Representation**: Every financial entity exposes exact integer values in paise (`1 INR = 100 paise`, e.g., `price_paise`, `total_paise`, `unit_cost_paise`, `grand_total_paise`, `taxable_value_paise`, `total_tax_paise`, `change_due_paise`). This guarantees 100% statutory precision for payment gateway reconciliation, GST reporting, and cash register change calculations.
- **Backward Compatibility**: JSON API responses provide standard numeric values for frontend display alongside integer paise fields for exact client validations.

### 11. 🛡️ Cryptographically Secure Secret Key Management
- **Persistent High-Entropy Key Generation**: Removed the hardcoded fallback secret key (`kiryana_store_secret_key_2024`). The application dynamically loads secret keys from environment variables (`FLASK_SECRET_KEY` or `SECRET_KEY`).
- **Secure File Persistence**: If no environment variable is provided, the application generates a cryptographically secure 256-bit random hex key (`secrets.token_hex(32)`) and securely persists it into `data/.secret_key` with strict read/write file permissions (`0o600`). The key remains stable across server restarts while preventing session invalidation or forgery.

### 12. 🔄 Versioned Database Schema Migrations Architecture
- **Monotonic Migration Tracker**: Replaced ad-hoc startup PRAGMA alteration scripts with an enterprise versioned migration architecture. The system tracks applied schema migrations in a dedicated `schema_migrations` SQLite table recording migration version numbers, descriptive names, application timestamps (UTC), and execution durations (ms).
- **Safe, Idempotent Execution**: Migrations execute in strict sequential version order within transactional boundaries. Already-applied migrations are safely skipped on subsequent server startups.
- **Admin Inspection & Execution API (`/api/admin/migrations`)**:
  - `GET /api/admin/migrations`: Inspect current database migration status, pending migrations, and complete chronological migration history.
  - `POST /api/admin/migrations`: Triggers unapplied migrations on demand.

### 13. 🧪 Zero-Dependency Universal Test Suite & Flask Shim
- **Bare-Environment Testing**: Includes `standalone_flask_shim.py`, a zero-dependency standard-library Flask API & Test Client emulator providing complete compatibility for `Flask`, `request`, `session`, `jsonify`, `render_template`, `render_template_string`, `redirect`, `url_for`, and `TestClient`.
- **Universal Test Runner (`run_tests.py`)**: Runs the entire test suite in any environment with a single command (`python run_tests.py`), automatically detecting if Flask is installed or falling back seamlessly to the standard-library shim.
- **100% Pass Rate in Inspection Environments**: Automated tests execute and pass without requiring external pip dependencies or internet access.

### 14. 📈 Financial Management: Profit & Loss (P&L) Dashboard & Expense Ledger
- **Exact Income Statement Waterfall (`GET /api/admin/pnl`)**: Real-time accounting summary breaking down Gross Sales Receipts, GST/Tax Liability Passthrough, Net Sales Revenue, Cost of Goods Sold (COGS), Gross Profit & Gross Margin %, Operating Overhead (OPEX), Inventory Shrinkage/Spoilage Losses, and Net Operating Profit/Loss.
- **Automated FEFO/Batch COGS Snapshots**: Every sale item automatically records its exact `unit_cost` and `cogs_total` derived from depleted FEFO inventory lots (with fallback to product unit cost).
- **Operating Expenses Ledger (`/api/admin/expenses`)**: Track rent, salaries & wages, utilities, transport, packaging, marketing, and maintenance with category breakdown and CSV export.
- **Margin & Valuation Analytics**: Category margin tables, SKU profitability rankings, daily Revenue vs. Net Profit trend chart, and active warehouse stock valuation (Cost vs. Retail liquidation value).

### 15. 📊 Product-Wise Profit Analysis & Daily / Weekly / Monthly Financial Reports
- **Product-Wise Profit Analysis (`GET /api/admin/financial/product-profit`)**: Granular SKU unit economics reporting Avg Selling Price vs. Unit Cost, Net Revenue, FEFO COGS, Gross Profit & Margin %, SKU-level Shrinkage Losses, Net Product Profit, Revenue/Profit Share %, Dead/Unsold Stock Watchlist, and Strategic Tier tags (`STAR`, `HIGH_MARGIN_NICHE`, `VOLUME_DRIVER`, `LOW_MARGIN_WATCH`, `NO_SALES`).
- **Daily / Weekly / Monthly Financial Reports (`GET /api/admin/financial/reports`)**: Multi-granularity chronological financial rollups (`YYYY-MM-DD`, ISO Week `YYYY-Www`, Monthly `YYYY-MM`) comparing Revenue, GST Split, COGS, OPEX, Shrinkage, Net Profit, Payment Tender Mix (`Cash / UPI / Card`), Average Order Value (AOV), and Period-over-Period Growth Δ% with CSV export.

### 16. 💸 Expense Management & 🔄 Refund / Cancellation Management
- **Expense Management & Accounts Payable (`/api/admin/expenses`)**: Full CRUD lifecycle supporting Vendor/Payee tracking, Receipt/Voucher numbers, Bill Statuses (`paid`, `pending`, `reimbursed`), 1-click **Mark Paid** approval, multi-dimensional search/date/category/status filtering, aggregate payable KPIs, and CSV export.
- **Refund & Cancellation Management (`/api/admin/refunds`, `/api/admin/invoices/<id>/refund`, `/api/customer/orders/<id>/cancel`)**:
  - Atomic processing of Full Order Cancellations, Full Refunds, and Partial Line-Item Returns with sequential Credit Note issuance (`CN-YYYYMM-XXXX`).
  - Optional inventory & batch restocking toggle (`restock_items`) separating resalable returns (`refund_restock`) from damaged/spoiled write-offs (`refund_damaged`).
  - Exact `Decimal`/paise reversal of revenue, COGS, and CGST/SGST/IGST pools synchronized automatically across Z-Reports, P&L statements, Product Profitability, and GSTR tax reporting.

### 17. 📊 Native Multi-Sheet Excel (`.xlsx`) Report Export
- **Zero-Dependency OOXML Generator (`xlsx_exporter.py`)**: Builds valid OOXML `.xlsx` spreadsheets natively using Python's standard library (`zipfile`, XML stylesheet, shared styles, dark-green frozen table headers, INR `₹#,##0.00` currency formatting, `%` formatting, and auto-sized column widths).
- **Comprehensive Export Endpoint (`GET /api/admin/export/excel`)**: Download filtered native `.xlsx` workbooks across `pnl`, `product_profit`, `financial_report`, `expenses`, `refunds`, `gst`, `inventory`, and `full_financial_pack` (7-sheet executive financial workbook Pack).

### 18. 💳 Real UPI Payment Gateway Integration
- **Persistent Gateway Configuration (`/api/admin/upi/config`)**: Configure `npci_upi_direct`, `razorpay_upi`, `cashfree_upi`, or `phonepe_pg` in `sandbox` or `live` mode with Merchant VPA, MCC (`5411`), API Key ID/Secret, and Webhook Signing Secret (returned masked on reads).
- **Live UPI Intent & Order Creation (`POST /api/payment/upi/create-order`)**: Generates compliant NPCI `upi://pay?pa=...&am=...&cu=INR` QR deep-links calculated cleanly in paise, and calls Razorpay Orders API over HTTPS Basic Auth when `razorpay_upi` is configured in `live` mode.
- **HMAC-SHA256, UTR & Webhook Verification (`POST /api/payment/upi/verify`, `POST /api/webhooks/upi`)**: Cryptographically validates gateway signatures (`hmac.compare_digest`), 10–24 char Bank UTR/RRN references, and asynchronous webhook callbacks, enforcing replay-safe 1-to-1 settlement linkage inside `atomic_checkout` and automatic `"refunded"` status updates on full invoice cancellation.

### 19. 📧 Automated Invoice Email Delivery
- **Configurable Transport (`/api/admin/email/config`, `/api/admin/email/logs`, `/api/admin/email/test`)**: Supports live SMTP with TLS/SSL (`smtplib`) as well as persistent local `outbox_sandbox` MIME `.eml` generation in `data/outbox/` for zero-network inspection and auditing.
- **Rich MIME HTML + Attached Tax Invoice (`POST /api/invoices/<id>/send-email`)**: Automatically dispatches itemized GST Tax Invoices on successful `/api/checkout` when `auto_send_on_checkout` is enabled, or on-demand from Cashier POS and Admin Invoices ledger with full RBAC checks and database audit logs (`EmailDeliveryLog`).

### 20. 🏷️ Barcode Label Printing Studio (`barcode_engine.py`)
- **Zero-Dependency SVG Vector Barcodes (`GET /api/admin/barcode/svg/<id>`)**: Encodes valid 13-digit ISO/IEC 15420 **EAN-13** barcodes with full L/G/R parity tables, and falls back automatically to **Code-128B** for alphanumeric SKUs and batch numbers.
- **Printable Sticker & Shelf Label Sheets (`GET /api/admin/barcode/labels/html`)**: Supports both **A4 3-Column Sticky Label Grids** and **Thermal 50×25mm Continuous Rolls** displaying store name, MRP (`₹`), product title, scannable vector barcode, SKU, Batch/Lot #, and Expiry Date.

### 21. 🔫 Physical Barcode Scanner Calibration & Diagnostic Testing
- **Hardware HID Keystroke Burst Telemetry (`POST /api/barcode/scanner-test`)**: Measures keystroke arrival cadence (`<=80ms` avg interval = USB/Bluetooth HID scanner burst vs manual typing), validates EAN-13 check digits (`INVALID_CHECKSUM` detection), and verifies catalog/batch readiness.
- **Safe Calibration Sandboxes**: Dedicated **Physical Barcode Scanner Test Modal** in Cashier POS (isolated so diagnostic scans never ring onto an active customer receipt) and **Barcode Label Printing & Physical Scanner Test Studio** in Admin.

### 22. 🧾 Inventory & Purchasing: Supplier Payment Tracking (Accounts Payable)
- **Accounts Payable Ledger (`SupplierPayment` model, `SPAY-...` vouchers)**: Tracks vendor settlements via NEFT/RTGS, UPI, Cheque, Cash, Card, or Credit Notes in exact `Decimal` & integer paise (`GET/POST /api/admin/supplier-payments`, `PUT /api/admin/supplier-payments/<id>`, `POST /api/admin/purchase-orders/<id>/pay`).
- **PO Balance Reconciliation & Overpayment Guard**: Enriches Purchase Orders with `total_cost`, `paid_amount`, `balance_due`, and `payment_status` (`unpaid` / `partial` / `paid`), prevents accidental overpayment beyond remaining PO balance, supports pending cheque settlement, and exports multi-sheet Payables Excel workbooks (`?report_type=supplier_payments`).

### 23. ↩️ Purchase Return Management (Return-to-Vendor / Debit Notes)
- **Atomic Vendor Returns (`PurchaseReturn` model, `PRTN-...` vouchers)**: Deducts returned stock from catalog & matching/FEFO `ProductBatch` lots with immutable `purchase_return` inventory movements (`GET/POST /api/admin/purchase-returns`).
- **Automated AP Credit Note Offset**: When `settlement_mode="credit_note"`, automatically records an offsetting `Credit Note` settlement against linked Purchase Order payables and exports Returns Excel workbooks (`?report_type=purchase_returns`).

### 24. ⏰ Automated Expiry Notification Engine
- **Scheduled & On-Demand Alert Rules (`ExpiryNotificationRule`, `ExpiryAlertDispatchLog`)**: Configurable lead-day thresholds (`1–90 days`), cooldown intervals (`check_interval_hours`), dashboard auto-checks, and SMTP / Outbox HTML digest emails with attached expiry action sheets (`/api/admin/expiry-notifications/config`, `/run`, `/logs`).

### 25. 🚚 Inter-Store & Warehouse Stock Transfers
- **Multi-Location Stock Registry (`StoreLocation`, `StoreStockBalance`, `StockTransfer`, `STRF-...`)**: Supports Flagship Store, Retail Branch Stores, and Cold-Chain Warehouses (`/api/admin/stores`, `/api/admin/stock-transfers`, `/receive`, `/cancel`) with immediate source stock reservation, in-transit locking, cancellation restock, and Excel export (`?report_type=stock_transfers`).

### 26. 🛡️ Advance Audit Interface & Ledger Forensics
- **Unified Forensic Stream (`AuditLog`, `AUD-...`)**: Records structured events across Purchasing, Transfers, Expiry Alerts, Inventory, and Security (`/api/admin/audit/logs`) alongside real-time cross-ledger reconciliation metrics and downloadable Excel Audit Trail workbooks (`?report_type=audit_trail`).

### 27. 📉 Analytics & Automation: Interactive Sales Chart & Best-Selling Products
- **Interactive SVG Sales Chart (`GET /api/admin/analytics/sales-chart`)**: Client-side interactive Area/Line and Bar chart engine supporting **Hourly**, **Daily**, **Weekly**, and **Monthly** granularities filtered by window (`7d`, `30d`, `90d`, `mtd`, `all`), Category, and Payment Method with hover bucket tooltips, Peak Hour telemetry, and `.xlsx` export (`?report_type=sales_analytics`).
- **Best-Selling Product Analysis (`GET /api/admin/analytics/best-sellers`)**: Ranks SKUs by Units Sold, Revenue, Gross Profit, or Daily Velocity (`units/day`), assigns **ABC Pareto Classes (`A`/`B`/`C`)**, computes Days-of-Stock Cover & `CRITICAL_FAST_MOVER` alerts, discovers **Frequently Bought Together** market-basket pairs, and exports `.xlsx` workbooks (`?report_type=best_sellers`).
- **Sales & Inventory Automation Engine (`AutomationRule`, `AutomationRunLog`, `/api/admin/automation/rules`, `/run`, `/logs`)**: Persistent configurable rules for **Daily Sales & Best-Sellers Executive Digest**, **Fast-Mover Replenishment Auto-PO / Alerting**, and **Slow-Mover Clearance Watch** with outbox/SMTP dispatch and forensic audit logs.

### 28. 🔮 Slow-Moving Stock Analysis, Sales Forecasting & Automatic Reorder Recommendations
- **Slow-Moving & Dead Stock Clearance Engine (`GET /api/admin/analytics/slow-movers`)**: Identifies stagnant stocked SKUs (`DEAD_STOCK`, `CRITICAL_SLOW`, `MODERATE_SLOW`), tracks `days_since_last_sale`, `days_of_supply`, tied-up wholesale/retail capital in integer paise, suggested markdown percentages, 1-click clearance markdown actions, automated `slow_mover_watch` HTML digest alerts, and `.xlsx` export (`?report_type=slow_movers`).
- **Zero-Dependency Statistical Sales & Demand Forecast (`GET /api/admin/analytics/sales-forecast`)**: Pure Python stdlib least-squares linear trend regression + day-of-week seasonality multipliers + 80% prediction confidence bounds rendered on an interactive SVG Historical vs Dashed Forecast chart, paired with per-SKU 14-day demand projections and `.xlsx` export (`?report_type=sales_forecast`).
- **Automatic Reorder Recommendations & 1-Click Auto-PO (`GET /api/admin/analytics/reorder-recommendations`, `POST .../create-po`)**: Calculates Reorder Point (`(Lead Time + Safety Days) × Velocity`) minus net available stock (`Current + Open Incoming POs`), ranks SKUs (`CRITICAL_STOCKOUT`, `HIGH`, `MEDIUM`, `OK`), links preferred suppliers, generates grouped `PO-REC-...` draft purchase orders in 1 click, and exports `.xlsx` replenishment plans (`?report_type=reorder_recommendations`).

---

## 📁 Project Structure

```text
Grossary-Management-python-main/
├── app.py                  # Core Flask web application & API routing
├── database.py             # SQLAlchemy models, SQLite configuration, Decimal engine & migrations
├── xlsx_exporter.py        # Zero-dependency native OOXML multi-sheet Excel (.xlsx) generator
├── barcode_engine.py       # Zero-dependency EAN-13 & Code-128B SVG barcode & print sheet engine
├── run_tests.py            # Zero-dependency universal test runner
├── standalone_flask_shim.py# Standard-library Flask API emulator for inspection environments
├── requirements.txt        # Python package dependencies
├── test_system.py          # Comprehensive 33-test automated test suite
├── data/
│   ├── store.db            # SQLite database file (auto-generated)
│   ├── .secret_key         # Cryptographically generated session secret key (auto-generated)
│   ├── outbox/             # Local RFC-2822 MIME .eml invoice audit files (outbox_sandbox mode)
│   ├── products.csv        # Legacy/migration product catalog
│   └── sales.csv           # Legacy/migration sales log
├── templates/
│   ├── index.html          # Portal gateway & staff login page
│   ├── user.html           # Customer storefront & shopping portal
│   ├── cashier.html        # Cashier POS terminal & Z-Report
│   └── admin.html          # Admin dashboard & inventory controls
└── static/
    ├── css/                # Responsive styling for POS & portals
    └── js/                 # Client-side cart, receipt & API integrations
```

---

## 🛠️ Installation & Setup

### 1. Prerequisites
- **Python 3.10+** installed on your system.

### 2. Install Dependencies (Optional for standard deployments)
Navigate to the project directory and install the required packages:

```bash
pip install -r requirements.txt
```

*(Dependencies: `Flask>=3.0.0`, `SQLAlchemy>=2.0.0`. Note: The test suite and application can also run with pure Python standard library via `standalone_flask_shim.py`)*

### 3. Run the Application
Start the Flask development server:

```bash
python app.py
```

The application will start at **`http://localhost:5000`**.

---

## 🌐 Portals & Default Credentials

| Portal | URL | Access Level | Default Credentials |
| :--- | :--- | :--- | :--- |
| **Main Portal Gateway** | `http://localhost:5000/` | Public | Select Staff Login or Customer Store |
| **Customer Store** | `http://localhost:5000/user` | Public / Customer | Self-register or log in with customer account |
| **Cashier POS** | `http://localhost:5000/cashier` | Cashier / Admin | **ID/Email:** `cashier@store.io`<br>**PIN/Password:** `123456` |
| **Admin Dashboard** | `http://localhost:5000/admin` | Admin Only | **ID/Email:** `admin@gmail.com`<br>**PIN/Password:** `123456` |

*Note: Default accounts are seeded automatically into SQLite on first startup with cryptographic password hashes.*

---

## 🧪 Automated Testing

A full automated test suite is provided to verify all core features:

```bash
# Universal test runner (works with or without Flask installed):
python run_tests.py

# Or standard unittest invocation:
python -m unittest test_system.py
```

### Test Coverage (32 Comprehensive Tests)
1. `test_01_db_file_exists`: Verifies SQLite database file creation.
2. `test_02_products_migrated_or_seeded`: Verifies product seeding & CSV migration.
3. `test_03_product_crud`: Tests adding, updating, and querying products via SQLAlchemy.
4. `test_04_sales_and_z_report`: Validates sale persistence and Z-Report calculations.
5. `test_05_flask_api_items`: Checks public catalog API with SKU/barcode formatting.
6. `test_06_flask_cart_and_checkout_flow`: Validates cart lifecycle and tender calculation.
7. `test_07_flask_admin_endpoints`: Tests admin inventory management and stock updates.
8. `test_08_customer_registration_and_validation`: Tests registration, validation, and email uniqueness.
9. `test_09_customer_login_session_checkout_flow`: Tests customer auth, order history, and logout.
10. `test_10_staff_authentication_and_hashing`: Tests password hashing and staff login verification.
11. `test_11_role_based_access_control`: Verifies RBAC guards, unauthenticated redirects, and API 403 blocks.
12. `test_12_persistent_shopping_cart`: Verifies SQLite persistent cart storage, guest-to-customer login merge, and cross-session restoration.
13. `test_13_complete_product_crud`: Full CRUD lifecycle testing (Create with validation, Read single/all, Update price/stock/rename, Delete with cart cleanup, RBAC enforcement).
14. `test_14_transaction_safe_inventory_and_atomic_checkout`: Verifies ACID atomic stock reservations, overselling prevention, rollback safety, and atomic checkout.
15. `test_15_generated_ean13_and_scanner_lookup`: Verifies EAN-13 barcode generation, checksum validation, and scanner API lookup.
16. `test_16_supplier_management`: Tests supplier creation, contact details, product linkage, and catalog queries.
17. `test_17_purchase_order_partial_receipt`: Validates purchase order workflows, item receipt reconciliation, and automatic inventory adjustment.
18. `test_18_stock_movement_history_filters`: Verifies immutable inventory audit movement logging, filter queries, and historical transaction tracing.
19. `test_19_low_stock_notification_and_quick_restock`: Verifies real-time low-stock and depletion alert detection, telemetry calculation, 1-click quick restock with audit logging, and checkout warning alerts.
20. `test_20_product_expiry_tracking`: Tests batch/lot number and expiry tracking, date format validation, EXPIRED / EXPIRING_SOON categorization, POS sale blockage for expired goods, 1-click stock write-off with audit trail, and clearance markdown discounts.
21. `test_21_product_batch_management_and_fefo`: Tests multi-batch inventory model, automated FEFO depletion during checkout, lot adjustment, quarantine/recall isolation, write-off disposal, and RBAC endpoint protection.
22. `test_22_gst_configuration_and_invoices`: Tests Enterprise GST Configuration, B2B/B2C Tax Invoices, HSN summaries, intra-state CGST/SGST vs inter-state IGST splits, collision-free invoice numbering, printable HTML invoices, and GSTR reporting.
23. `test_23_financial_precision_and_paise_integrity`: Verifies Decimal financial arithmetic, integer paise conversions, Numeric column persistence, and exact paise fields across models.
24. `test_24_security_persistent_secret_key`: Verifies 256-bit cryptographically secure secret key generation, persistent file storage, removal of hardcoded fallback key, and environment variable override support.
25. `test_25_versioned_schema_migrations`: Verifies versioned migration runner, schema_migrations table tracking, idempotency, status reporting, and admin inspection endpoint.
26. `test_26_profit_and_loss_dashboard`: Verifies Profit & Loss income statement equations in Decimal/paise, batch-level COGS snapshots, operating expenses CRUD, shrinkage losses, category/product margins, and RBAC protection.
27. `test_27_productwise_profit_analysis_and_periodic_reports`: Verifies SKU-level profit analysis, margin filtering, dead-stock classification, and Daily/Weekly/Monthly financial report rollups with exact paise invariants.
28. `test_28_expense_management_and_refund_cancellations`: Verifies enhanced expense CRUD/status approvals, partial/full refunds with restock/damaged stock toggles, sequential credit notes (`CN-...`), customer self-cancellation, over-refund protection, and RBAC guards.
29. `test_29_excel_export_upi_gateway_and_invoice_email`: Verifies native multi-sheet OOXML `.xlsx` report generation (`pnl`, `product_profit`, `financial_report`, `expenses`, `refunds`, `gst`, `inventory`, `full_financial_pack`), UPI gateway configuration/masking, NPCI `upi://pay` intent creation, HMAC-SHA256 & webhook verification, replay-safe checkout linkage, refund status sync, automated checkout invoice emails, MIME `.eml` attachments, and RBAC protections.
30. `test_30_barcode_labels_scanner_testing_and_supplier_payments`: Verifies EAN-13 & Code-128B vector SVG generation, printable A4/thermal barcode label sheets, physical HID keystroke-burst scanner diagnostics with checksum validation, and Supplier Payment Tracking (partial/full PO settlements, pending cheque clearance, overpayment rejection, vendor balances, and Excel payables export).
31. `test_31_purchase_returns_expiry_alerts_transfers_and_audit`: Verifies vendor Purchase Returns with stock/FEFO deduction & AP credit notes, Automated Expiry Notification rules & MIME `.eml` digest dispatches, Inter-Store Stock Transfers (dispatch/in-transit/receive/cancel & branch balances), Advance Audit Interface reconciliation & filtering, and Excel exports across all new modules.
32. `test_32_sales_chart_analytics_bestsellers_and_automation`: Verifies Interactive Sales Chart time-series across hourly/daily/weekly/monthly granularities, category & payment splits, Best-Selling Product velocity/ABC Pareto/stock-cover/market-basket pairs, configurable Analytics Automation execution (MIME `.eml` sales digest & fast-mover replenishment auto-PO creation), automation logs, RBAC guards, and Excel exports (`sales_analytics`, `best_sellers`).
33. `test_33_slow_movers_sales_forecast_and_auto_reorder`: Verifies Slow-Moving & Dead Stock analysis (`DEAD_STOCK`, tied-up capital paise, clearance markdowns, `slow_mover_watch` digest dispatch), statistical Sales Forecasting (trend slope, day-of-week seasonality, 80% confidence bounds, SKU projections), Automatic Reorder Recommendations (`incoming_po_qty` deduction, `CRITICAL_STOCKOUT`/`HIGH` prioritization, 1-click `PO-REC-...` creation), RBAC guards, and Excel exports (`slow_movers`, `sales_forecast`, `reorder_recommendations`).

---

## 📄 License
This project is open-source and available for educational and commercial store management use.
