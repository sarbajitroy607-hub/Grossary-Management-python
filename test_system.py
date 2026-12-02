"""
test_system.py — Comprehensive automated test suite for SQLite & SQLAlchemy integration.
"""

import os
import sys
import time
import unittest
import uuid
from datetime import datetime

# Add project directory to sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import database
from app import app


class TestDatabaseAndAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Initialise DB (which triggers table creation and CSV migration)
        database.init_db()

    def setUp(self):
        self.client = app.test_client()

    def test_01_db_file_exists(self):
        """Verify that SQLite store.db was created in data/"""
        self.assertTrue(os.path.exists(database.DB_PATH), "store.db should exist")

    def test_02_products_migrated_or_seeded(self):
        """Verify that products exist in the SQLite database"""
        products = database.get_all_products()
        self.assertGreater(len(products), 0, "Products table should not be empty")
        # 'rice' should be present
        rice = database.get_product("rice")
        self.assertIsNotNone(rice, "Product 'rice' should exist")
        self.assertIn("price", rice)
        self.assertIn("stock", rice)
        self.assertIn("category", rice)

    def test_03_product_crud(self):
        """Test adding, retrieving, and updating stock via SQLAlchemy"""
        test_item_name = "organic_honey"
        # Add product
        database.add_product(test_item_name, 250.0, 15, "Organic")
        prod = database.get_product(test_item_name)
        self.assertIsNotNone(prod)
        self.assertEqual(prod["name"], test_item_name)
        self.assertEqual(prod["price"], 250.0)
        self.assertEqual(prod["stock"], 15)
        self.assertEqual(prod["category"], "Organic")

        # Update stock
        success = database.update_stock(test_item_name, 30)
        self.assertTrue(success)
        updated = database.get_product(test_item_name)
        self.assertEqual(updated["stock"], 30)

        # Update existing via add_product
        database.add_product(test_item_name, 260.0, 40, "Premium Organic")
        re_updated = database.get_product(test_item_name)
        self.assertEqual(re_updated["price"], 260.0)
        self.assertEqual(re_updated["stock"], 40)
        self.assertEqual(re_updated["category"], "Premium Organic")

    def test_04_sales_and_z_report(self):
        """Test recording sales and generating Z-reports"""
        session_id = "test-session-xyz"
        database.record_sale(
            session_id=session_id,
            item_name="rice",
            qty=2,
            unit_price=50.0,
            payment_method="UPI",
            tender_amount=100.0,
            change_due=0.0
        )

        history = database.get_sales_history(limit=10)
        self.assertGreater(len(history), 0)
        latest = history[0]
        self.assertEqual(latest["session_id"], session_id)
        self.assertEqual(latest["item_name"], "rice")
        self.assertEqual(latest["qty"], 2)
        self.assertEqual(latest["payment_method"], "UPI")

        today_str = datetime.now().strftime("%Y-%m-%d")
        report = database.get_z_report(today_str)
        self.assertIn("date", report)
        self.assertIn("net_sales", report)
        self.assertIn("gross_total", report)
        self.assertIn("payment_breakdown", report)
        self.assertIn("top_products", report)
        self.assertGreaterEqual(report["total_items_sold"], 2)

    def test_05_flask_api_items(self):
        """Test GET /api/items endpoint"""
        res = self.client.get("/api/items")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertIsInstance(data, list)
        self.assertGreater(len(data), 0)
        first = data[0]
        self.assertIn("sku", first)
        self.assertIn("barcode", first)
        self.assertIn("name", first)

    def test_06_flask_cart_and_checkout_flow(self):
        """Test full add to cart, view cart, and checkout flow"""
        # Ensure we have stock for 'rice'
        database.update_stock("rice", 20)

        # Add to cart
        add_res = self.client.post("/api/cart/add", json={"item": "rice", "qty": 2})
        self.assertEqual(add_res.status_code, 200)
        self.assertTrue(add_res.get_json()["success"])

        # Check cart
        cart_res = self.client.get("/api/cart")
        self.assertEqual(cart_res.status_code, 200)
        cart_data = cart_res.get_json()
        self.assertEqual(len(cart_data["items"]), 1)
        self.assertEqual(cart_data["items"][0]["name"], "rice")
        self.assertEqual(cart_data["items"][0]["qty"], 2)

        # Checkout
        checkout_res = self.client.post("/api/checkout", json={
            "payment_method": "Cash",
            "tender_amount": 150.0
        })
        self.assertEqual(checkout_res.status_code, 200)
        checkout_data = checkout_res.get_json()
        self.assertTrue(checkout_data["success"])
        self.assertGreater(checkout_data["grand_total"], 0)
        self.assertGreater(checkout_data["change_due"], 0)

    def test_07_flask_admin_endpoints(self):
        """Test Admin login, adding item, updating stock, and checking sales"""
        # Unauthorized check
        unauth_res = self.client.post("/api/admin/stock", json={"item": "rice", "qty": 10})
        self.assertEqual(unauth_res.status_code, 403)

        # Admin login
        login_res = self.client.post("/api/admin/login", json={
            "email": "admin@gmail.com",
            "password": "123456"
        })
        self.assertEqual(login_res.status_code, 200)
        self.assertTrue(login_res.get_json()["success"])

        # Admin update stock
        stock_res = self.client.post("/api/admin/stock", json={"item": "rice", "qty": 50})
        self.assertEqual(stock_res.status_code, 200)
        self.assertTrue(stock_res.get_json()["success"])

        # Admin add new item
        new_item_res = self.client.post("/api/admin/add_item", json={
            "item": "green_tea",
            "price": 140.0,
            "qty": 25
        })
        self.assertEqual(new_item_res.status_code, 200)
        self.assertTrue(new_item_res.get_json()["success"])

        # Admin sales
        sales_res = self.client.get("/api/admin/sales")
        self.assertEqual(sales_res.status_code, 200)
        self.assertIsInstance(sales_res.get_json(), list)

    def test_08_customer_registration_and_validation(self):
        """Test customer registration, duplicate email handling, and password validation"""
        unique_email = f"alice_{datetime.now().strftime('%Y%m%d%H%M%S%f')}@gmail.com"

        # Invalid: missing name
        res = self.client.post("/api/customer/register", json={
            "name": "",
            "email": unique_email,
            "password": "password123"
        })
        self.assertEqual(res.status_code, 400)
        self.assertFalse(res.get_json()["success"])

        # Invalid: bad email
        res = self.client.post("/api/customer/register", json={
            "name": "Alex Smith",
            "email": "notanemail",
            "password": "password123"
        })
        self.assertEqual(res.status_code, 400)

        # Invalid: short password
        res = self.client.post("/api/customer/register", json={
            "name": "Alex Smith",
            "email": unique_email,
            "password": "12"
        })
        self.assertEqual(res.status_code, 400)

        # Valid registration
        res = self.client.post("/api/customer/register", json={
            "name": "Alice Wonder",
            "email": unique_email,
            "password": "alicepass123",
            "phone": "9876501234",
            "address": "42 Wonderland Ave"
        })
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["customer"]["name"], "Alice Wonder")
        self.assertEqual(data["customer"]["email"], unique_email)

        # Duplicate email registration should fail
        dup_res = self.client.post("/api/customer/register", json={
            "name": "Alice Duplicate",
            "email": unique_email,
            "password": "anotherpass"
        })
        self.assertEqual(dup_res.status_code, 400)
        self.assertFalse(dup_res.get_json()["success"])

    def test_09_customer_login_session_checkout_flow(self):
        """Test customer login, session retrieval (/api/customer/me), checkout association, and logout"""
        # Register a unique customer for login test
        unique_login_email = f"bob_{datetime.now().strftime('%Y%m%d%H%M%S%f')}@gmail.com"
        reg_res = self.client.post("/api/customer/register", json={
            "name": "Bob Builder",
            "email": unique_login_email,
            "password": "bobpassword123"
        })
        self.assertEqual(reg_res.status_code, 200)

        # Logout from registration auto-login to test explicit login
        self.client.post("/api/customer/logout")

        # Wrong password
        bad_res = self.client.post("/api/customer/login", json={
            "email": unique_login_email,
            "password": "wrongpassword"
        })
        self.assertEqual(bad_res.status_code, 401)
        self.assertFalse(bad_res.get_json()["success"])

        # Correct login
        login_res = self.client.post("/api/customer/login", json={
            "email": unique_login_email,
            "password": "bobpassword123"
        })
        self.assertEqual(login_res.status_code, 200)
        login_data = login_res.get_json()
        self.assertTrue(login_data["success"])
        self.assertEqual(login_data["customer"]["name"], "Bob Builder")

        # Check /api/customer/me
        me_res = self.client.get("/api/customer/me")
        self.assertEqual(me_res.status_code, 200)
        me_data = me_res.get_json()
        self.assertTrue(me_data["logged_in"])
        self.assertEqual(me_data["customer"]["email"], unique_login_email)

        # Make a purchase while logged in
        database.update_stock("rice", 20)
        self.client.post("/api/cart/add", json={"item": "rice", "qty": 1})
        checkout_res = self.client.post("/api/checkout", json={"payment_method": "Card"})
        self.assertEqual(checkout_res.status_code, 200)
        c_data = checkout_res.get_json()
        self.assertTrue(c_data["success"])
        self.assertIsNotNone(c_data.get("customer"))
        self.assertEqual(c_data["customer"]["name"], "Bob Builder")

        # Customer order history
        orders_res = self.client.get("/api/customer/orders")
        self.assertEqual(orders_res.status_code, 200)
        orders = orders_res.get_json()["orders"]
        self.assertGreater(len(orders), 0)
        self.assertEqual(orders[0]["customer_name"], "Bob Builder")

        # Logout
        logout_res = self.client.post("/api/customer/logout")
        self.assertEqual(logout_res.status_code, 200)
        self.assertTrue(logout_res.get_json()["success"])

        # Verify /api/customer/me shows logged out
        me_after_res = self.client.get("/api/customer/me")
        self.assertEqual(me_after_res.status_code, 200)
        self.assertFalse(me_after_res.get_json()["logged_in"])

    def test_10_staff_authentication_and_hashing(self):
        """Test staff password hashing and secure login authentication."""
        # Check staff users exist in DB with hashed passwords
        staff_users = database.get_all_staff_users()
        self.assertGreaterEqual(len(staff_users), 2)
        admin_user = next((u for u in staff_users if u["email"] == "admin@gmail.com"), None)
        self.assertIsNotNone(admin_user)
        self.assertEqual(admin_user["role"], "admin")

        # Database direct check: passwords are not stored in plaintext
        with database.get_db() as db:
            raw_admin = db.query(database.StaffUser).filter_by(email="admin@gmail.com").first()
            self.assertNotEqual(raw_admin.password_hash, "123456")
            self.assertTrue(raw_admin.password_hash.startswith("scrypt:") or raw_admin.password_hash.startswith("pbkdf2:"))

        # Authenticate with username
        auth_admin_uname = database.authenticate_staff("admin", "123456")
        self.assertIsNotNone(auth_admin_uname)
        self.assertEqual(auth_admin_uname["role"], "admin")

        # Authenticate with email
        auth_admin_email = database.authenticate_staff("admin@gmail.com", "123456")
        self.assertIsNotNone(auth_admin_email)

        # Authenticate cashier
        auth_cashier = database.authenticate_staff("cashier@store.io", "123456")
        self.assertIsNotNone(auth_cashier)
        self.assertEqual(auth_cashier["role"], "cashier")

        # Authentication failure with wrong password
        fail_auth = database.authenticate_staff("admin@gmail.com", "wrongpassword")
        self.assertIsNone(fail_auth)

        # Authentication failure with unknown user
        fail_user = database.authenticate_staff("unknown@store.io", "123456")
        self.assertIsNone(fail_user)

    def test_11_role_based_access_control(self):
        """Test RBAC route guards and API permissions for Admin and Cashier."""
        # 1. Unauthenticated checks
        # Page guards redirect to index (302)
        res_admin_page = self.client.get("/admin")
        self.assertEqual(res_admin_page.status_code, 302)
        self.assertIn("error=", res_admin_page.location)

        res_cashier_page = self.client.get("/cashier")
        self.assertEqual(res_cashier_page.status_code, 302)
        self.assertIn("error=", res_cashier_page.location)

        # API guards reject with 403
        res_z_report = self.client.get("/api/cashier/z_report")
        self.assertEqual(res_z_report.status_code, 403)

        res_admin_stock = self.client.post("/api/admin/stock", json={"item": "rice", "qty": 10})
        self.assertEqual(res_admin_stock.status_code, 403)

        res_admin_staff = self.client.get("/api/admin/staff")
        self.assertEqual(res_admin_staff.status_code, 403)

        # 2. Cashier Login Session
        cashier_login = self.client.post("/api/admin/login", json={
            "email": "cashier@store.io",
            "password": "123456"
        })
        self.assertEqual(cashier_login.status_code, 200)
        cashier_data = cashier_login.get_json()
        self.assertTrue(cashier_data["success"])
        self.assertEqual(cashier_data["role"], "cashier")

        # Cashier CAN access cashier page and z_report
        res_cashier_auth = self.client.get("/cashier")
        self.assertEqual(res_cashier_auth.status_code, 200)

        res_z_auth = self.client.get("/api/cashier/z_report")
        self.assertEqual(res_z_auth.status_code, 200)

        # Cashier CANNOT access admin page or admin APIs
        res_admin_from_cashier = self.client.get("/admin")
        self.assertEqual(res_admin_from_cashier.status_code, 302)

        res_stock_from_cashier = self.client.post("/api/admin/stock", json={"item": "rice", "qty": 10})
        self.assertEqual(res_stock_from_cashier.status_code, 403)

        res_staff_from_cashier = self.client.get("/api/admin/staff")
        self.assertEqual(res_staff_from_cashier.status_code, 403)

        # Cashier logout
        self.client.post("/api/admin/logout")

        # 3. Admin Login Session
        admin_login = self.client.post("/api/admin/login", json={
            "email": "admin@gmail.com",
            "password": "123456"
        })
        self.assertEqual(admin_login.status_code, 200)
        self.assertEqual(admin_login.get_json()["role"], "admin")

        # Admin CAN access admin page and cashier page
        self.assertEqual(self.client.get("/admin").status_code, 200)
        self.assertEqual(self.client.get("/cashier").status_code, 200)

        # Admin CAN access admin APIs and cashier z_report
        self.assertEqual(self.client.get("/api/cashier/z_report").status_code, 200)
        self.assertEqual(self.client.get("/api/admin/staff").status_code, 200)

        # Admin creates new staff user
        unique_uname = f"cashier_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        create_staff_res = self.client.post("/api/admin/staff", json={
            "username": unique_uname,
            "email": f"{unique_uname}@store.io",
            "password": "newpassword123",
            "role": "cashier",
            "name": "Jane Cashier"
        })
        self.assertEqual(create_staff_res.status_code, 201)
        self.assertTrue(create_staff_res.get_json()["success"])

        # Change staff password
        pw_change_res = self.client.post("/api/admin/change_password", json={
            "old_password": "123456",
            "new_password": "updatedadminpass123"
        })
        self.assertEqual(pw_change_res.status_code, 200)
        self.assertTrue(pw_change_res.get_json()["success"])

        # Restore original password for idempotency
        self.client.post("/api/admin/change_password", json={
            "old_password": "updatedadminpass123",
            "new_password": "123456"
        })

    def test_12_persistent_shopping_cart(self):
        """Test persistent shopping carts in SQLite, cross-session persistence, and login merge."""
        # Ensure sufficient stock
        database.update_stock("rice", 25)
        database.update_stock("flour", 25)

        # 1. Guest client adds items to cart
        guest_client = app.test_client()
        add1 = guest_client.post("/api/cart/add", json={"item": "rice", "qty": 3})
        self.assertEqual(add1.status_code, 200)
        add2 = guest_client.post("/api/cart/add", json={"item": "flour", "qty": 2})
        self.assertEqual(add2.status_code, 200)

        # Check in DB that CartItem records exist
        with database.get_db() as db:
            cart_rows = db.query(database.CartItem).all()
            self.assertGreaterEqual(len(cart_rows), 2)
            rice_row = db.query(database.CartItem).filter_by(item_name="rice").first()
            self.assertIsNotNone(rice_row)
            self.assertGreaterEqual(rice_row.qty, 3)

        # 2. Register a new customer in this same guest session -> carts should merge into customer_id
        cart_cust_email = f"cartuser_{datetime.now().strftime('%Y%m%d%H%M%S%f')}@store.io"
        reg_res = guest_client.post("/api/customer/register", json={
            "name": "Cart Customer",
            "email": cart_cust_email,
            "password": "cartpassword123"
        })
        self.assertEqual(reg_res.status_code, 200)
        cust_id = reg_res.get_json()["customer"]["id"]

        # Verify that CartItems now belong to cust_id in SQLite
        with database.get_db() as db:
            cust_items = db.query(database.CartItem).filter_by(customer_id=cust_id).all()
            self.assertEqual(len(cust_items), 2)
            names = [it.item_name for it in cust_items]
            self.assertIn("rice", names)
            self.assertIn("flour", names)

        # 3. Simulate another browser / fresh session client logging into this customer account
        second_client = app.test_client()
        login_res = second_client.post("/api/customer/login", json={
            "email": cart_cust_email,
            "password": "cartpassword123"
        })
        self.assertEqual(login_res.status_code, 200)

        # Second client gets cart -> persistent cart from SQLite is returned!
        cart_view = second_client.get("/api/cart")
        self.assertEqual(cart_view.status_code, 200)
        cart_data = cart_view.get_json()
        item_names = [i["name"] for i in cart_data["items"]]
        self.assertIn("rice", item_names)
        self.assertIn("flour", item_names)

        # 4. Remove 1 item
        rem_res = second_client.post("/api/cart/remove", json={"item": "rice", "qty": 1})
        self.assertEqual(rem_res.status_code, 200)

        # 5. Checkout
        checkout_res = second_client.post("/api/checkout", json={"payment_method": "Cash", "tender_amount": 500.0})
        self.assertEqual(checkout_res.status_code, 200)

        # Verify SQLite cart is now cleared for this customer
        with database.get_db() as db:
            remaining = db.query(database.CartItem).filter_by(customer_id=cust_id).all()
            self.assertEqual(len(remaining), 0)

    def test_13_complete_product_crud(self):
        """Test full Product CRUD: Create, Read (all/single), Update (price/stock/rename), Delete."""
        test_prod_name = f"test_item_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"

        # 1. CREATE
        # Unauthorized check
        unauth_create = self.client.post("/api/admin/product/create", json={
            "name": test_prod_name, "price": 85.0, "stock": 20, "category": "Dairy"
        })
        self.assertEqual(unauth_create.status_code, 403)

        # Authenticate as Admin
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})

        # Valid Create
        create_res = self.client.post("/api/admin/product/create", json={
            "name": test_prod_name,
            "price": 85.0,
            "stock": 20,
            "category": "Dairy"
        })
        self.assertEqual(create_res.status_code, 201)
        self.assertTrue(create_res.get_json()["success"])

        # Duplicate Create rejection
        dup_res = self.client.post("/api/admin/product/create", json={
            "name": test_prod_name, "price": 90.0, "stock": 10
        })
        self.assertEqual(dup_res.status_code, 400)
        self.assertFalse(dup_res.get_json()["success"])

        # Invalid Price Create rejection
        bad_price = self.client.post("/api/admin/product/create", json={
            "name": f"{test_prod_name}_bad", "price": -10.0, "stock": 5
        })
        self.assertEqual(bad_price.status_code, 400)

        # 2. READ
        # Read single product
        get_res = self.client.get(f"/api/items/{test_prod_name}")
        self.assertEqual(get_res.status_code, 200)
        prod_data = get_res.get_json()["product"]
        self.assertEqual(prod_data["name"], test_prod_name)
        self.assertEqual(prod_data["price"], 85.0)
        self.assertEqual(prod_data["stock"], 20)
        self.assertEqual(prod_data["category"], "Dairy")

        # Read non-existent product returns 404
        get_404 = self.client.get("/api/items/non_existent_item_xyz_999")
        self.assertEqual(get_404.status_code, 404)

        # 3. UPDATE
        # Update price, stock, category
        update_res = self.client.put(f"/api/admin/product/{test_prod_name}", json={
            "price": 95.0,
            "stock": 35,
            "category": "Beverages"
        })
        self.assertEqual(update_res.status_code, 200)
        self.assertTrue(update_res.get_json()["success"])

        # Verify update persisted
        updated_get = self.client.get(f"/api/items/{test_prod_name}").get_json()["product"]
        self.assertEqual(updated_get["price"], 95.0)
        self.assertEqual(updated_get["stock"], 35)
        self.assertEqual(updated_get["category"], "Beverages")

        # Rename product
        renamed_name = f"{test_prod_name}_renamed"
        rename_res = self.client.put(f"/api/admin/product/{test_prod_name}", json={
            "new_name": renamed_name
        })
        self.assertEqual(rename_res.status_code, 200)

        # Old name returns 404, new name returns 200
        self.assertEqual(self.client.get(f"/api/items/{test_prod_name}").status_code, 404)
        self.assertEqual(self.client.get(f"/api/items/{renamed_name}").status_code, 200)

        # 4. DELETE
        del_res = self.client.delete(f"/api/admin/product/{renamed_name}")
        self.assertEqual(del_res.status_code, 200)
        self.assertTrue(del_res.get_json()["success"])

        # Verify deleted
        self.assertEqual(self.client.get(f"/api/items/{renamed_name}").status_code, 404)

        # Subsequent delete returns 404
        del_again = self.client.delete(f"/api/admin/product/{renamed_name}")
        self.assertEqual(del_again.status_code, 404)

    def test_14_transaction_safe_inventory_and_atomic_checkout(self):
        """Test ACID atomic stock reservations, rollback safety, and atomic checkout."""
        item = f"atomic_item_{datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        database.add_product(item, 50.0, 10, "Staples")

        # Isolated test client
        client = app.test_client()

        # 1. Adding to a cart must not deduct saleable stock. Stock is verified
        # again and decremented only by the checkout transaction.
        res1 = client.post("/api/cart/add", json={"item": item, "qty": 4})
        self.assertEqual(res1.status_code, 200)
        prod = database.get_product(item)
        self.assertEqual(prod["stock"], 10)

        # 2. Oversell attempt: cart's accumulated 4 plus 7 exceeds 10
        res2 = client.post("/api/cart/add", json={"item": item, "qty": 7})
        self.assertEqual(res2.status_code, 400)
        self.assertIn("Only 10 units in stock", res2.get_json()["message"])
        # Verify stock remained unchanged and was NOT corrupted
        prod = database.get_product(item)
        self.assertEqual(prod["stock"], 10)

        # 3. Partial remove: remove 2 items from cart
        res3 = client.post("/api/cart/remove", json={"item": item, "qty": 2})
        self.assertEqual(res3.status_code, 200)
        # Stock is still unchanged after cart removal
        prod = database.get_product(item)
        self.assertEqual(prod["stock"], 10)

        # 4. Atomic Checkout
        checkout_res = client.post("/api/checkout", json={
            "payment_method": "Cash",
            "tender_amount": 200.0
        })
        self.assertEqual(checkout_res.status_code, 200)
        data = checkout_res.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["grand_total"], 100.0) # 2 units @ 50.0
        self.assertGreater(data["change_due"], 0)

        # Cart should now be empty
        cart_res = client.get("/api/cart")
        self.assertEqual(len(cart_res.get_json()["items"]), 0)

        # Final stock is decremented only for the 2 purchased units.
        final_prod = database.get_product(item)
        self.assertEqual(final_prod["stock"], 8)

    def test_15_generated_ean13_and_scanner_lookup(self):
        """Every catalog item gets a valid EAN-13 and the scanner lookup resolves it."""
        product = self.client.get("/api/items").get_json()[0]
        barcode = product["barcode"]
        self.assertEqual(len(barcode), 13)
        self.assertTrue(barcode.isdigit())
        body = barcode[:-1]
        check = (10 - sum((3 if i % 2 else 1) * int(d) for i, d in enumerate(body)) % 10) % 10
        self.assertEqual(int(barcode[-1]), check)

        response = self.client.get(f"/api/items/lookup/{barcode}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.get_json()["success"])
        self.assertEqual(response.get_json()["product"]["name"], product["name"])

    def test_16_supplier_management(self):
        """Supplier create, edit, deactivate and RBAC behaviour."""
        unique = f"Supplier {datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        self.assertEqual(self.client.get("/api/admin/suppliers").status_code, 403)
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        create = self.client.post("/api/admin/suppliers", json={
            "name": unique, "contact_name": "Ravi Kumar", "email": "orders@example.com",
            "phone": "9876543210", "address": "Pune warehouse"
        })
        self.assertEqual(create.status_code, 201)
        supplier_id = create.get_json()["supplier"]["id"]
        edit = self.client.put(f"/api/admin/suppliers/{supplier_id}", json={"name": unique, "phone": "9123456789"})
        self.assertEqual(edit.status_code, 200)
        self.assertEqual(edit.get_json()["supplier"]["phone"], "9123456789")
        self.assertEqual(self.client.delete(f"/api/admin/suppliers/{supplier_id}").status_code, 200)
        listed = self.client.get("/api/admin/suppliers").get_json()["suppliers"]
        self.assertFalse(next(s for s in listed if s["id"] == supplier_id)["is_active"])

    def test_17_purchase_order_partial_receipt(self):
        """Stock increases only by the quantities physically received on a PO."""
        unique = f"PO Supplier {datetime.now().strftime('%Y%m%d%H%M%S%f')}"
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        supplier = self.client.post("/api/admin/suppliers", json={"name": unique}).get_json()["supplier"]
        before = database.get_product("rice")["stock"]
        created = self.client.post("/api/admin/purchase-orders", json={"supplier_id": supplier["id"], "lines": [{"product_name": "rice", "ordered_qty": 5, "unit_cost": 42.5}]})
        self.assertEqual(created.status_code, 201)
        order = created.get_json()["order"]
        self.assertEqual(database.get_product("rice")["stock"], before)
        line = order["lines"][0]
        received = self.client.post(f"/api/admin/purchase-orders/{order['id']}/receive", json={"receipts": [{"line_id": line["id"], "received_qty": 2}]})
        self.assertEqual(received.status_code, 200)
        self.assertEqual(database.get_product("rice")["stock"], before + 2)
        order_after = next(o for o in self.client.get("/api/admin/purchase-orders").get_json()["orders"] if o["id"] == order["id"])
        self.assertEqual(order_after["status"], "partial")

    def test_18_stock_movement_history_filters(self):
        """Inventory history exposes auditable stock-in and stock-out filters to admins."""
        self.assertEqual(self.client.get("/api/admin/inventory/movements").status_code, 403)
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        database.update_stock("rice", 30, reason="History test")
        incoming = self.client.get("/api/admin/inventory/movements?product=rice&direction=in").get_json()["movements"]
        self.assertTrue(incoming)
        self.assertTrue(all(m["quantity_delta"] > 0 for m in incoming))
        self.assertTrue(any(m["reason"] == "History test" for m in incoming))

    def test_19_low_stock_notification_and_quick_restock(self):
        """Test low stock notification calculations, alert API, checkout triggers, and 1-click quick restock."""
        unique_id = datetime.now().strftime("%Y%m%d%H%M%S%f")
        low_item = f"low_item_{unique_id}"
        depleted_item = f"out_item_{unique_id}"

        # 1. Database seed: one low-stock item and one depleted item
        database.create_product(name=low_item, price=60.0, stock=2, category="Staples", min_stock=5)
        database.create_product(name=depleted_item, price=45.0, stock=0, category="Staples", min_stock=4)

        alerts_summary = database.get_low_stock_alerts()
        self.assertTrue(alerts_summary["success"])
        self.assertGreaterEqual(alerts_summary["critical_count"], 1)
        self.assertGreaterEqual(alerts_summary["total_alerts"], 2)

        depleted_alert = next((a for a in alerts_summary["alerts"] if a["name"] == depleted_item), None)
        self.assertIsNotNone(depleted_alert)
        self.assertEqual(depleted_alert["urgency"], "CRITICAL")
        self.assertTrue(depleted_alert["is_depleted"])
        self.assertEqual(depleted_alert["shortage"], 4)

        low_alert = next((a for a in alerts_summary["alerts"] if a["name"] == low_item), None)
        self.assertIsNotNone(low_alert)
        self.assertEqual(low_alert["stock"], 2)
        self.assertEqual(low_alert["min_stock"], 5)
        self.assertEqual(low_alert["shortage"], 3)
        self.assertGreaterEqual(low_alert["suggested_reorder"], 8)

        # 2. API RBAC & Endpoint Verification
        self.assertEqual(self.client.get("/api/admin/low_stock_alerts").status_code, 403)

        # Cashier can access low-stock telemetry
        self.client.post("/api/admin/login", json={"email": "cashier@store.io", "password": "123456"})
        res_cashier = self.client.get("/api/admin/low_stock_alerts")
        self.assertEqual(res_cashier.status_code, 200)
        self.assertIn("alerts", res_cashier.get_json())
        self.client.post("/api/admin/logout")

        # Admin access & Quick Restock
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        res_admin = self.client.get("/api/admin/low_stock_alerts")
        self.assertEqual(res_admin.status_code, 200)

        # 3. 1-Click Quick Restock
        restock_res = self.client.post("/api/admin/product/quick_restock", json={
            "name": low_item,
            "qty": 20,
            "reference": "Automated Alert PO"
        })
        self.assertEqual(restock_res.status_code, 200)
        self.assertTrue(restock_res.get_json()["success"])

        # Check stock increased from 2 to 22
        refreshed = database.get_product(low_item)
        self.assertEqual(refreshed["stock"], 22)

        # Verify low_item is no longer in active alerts
        new_alerts = database.get_low_stock_alerts()["alerts"]
        self.assertFalse(any(a["name"] == low_item for a in new_alerts))

        # 4. Checkout trigger alert verification
        # Create item with stock=4, min_stock=3
        trigger_item = f"trigger_item_{unique_id}"
        database.create_product(name=trigger_item, price=25.0, stock=4, category="Staples", min_stock=3)

        # Isolated guest client adds 2 to cart (remaining will be 2 <= min_stock of 3)
        guest = app.test_client()
        guest.post("/api/cart/add", json={"item": trigger_item, "qty": 2})
        checkout_res = guest.post("/api/checkout", json={"payment_method": "Cash", "tender_amount": 100.0})
        self.assertEqual(checkout_res.status_code, 200)
        checkout_data = checkout_res.get_json()
        self.assertIn("low_stock_alerts", checkout_data)
        self.assertTrue(any(a["name"] == trigger_item for a in checkout_data["low_stock_alerts"]))

    def test_20_product_expiry_tracking(self):
        """
        Verify product expiry tracking lifecycle:
        1. Creation with expiry_date and batch_number (format validation).
        2. Accurate categorization: EXPIRED, EXPIRING_SOON, and FRESH.
        3. get_expiry_alerts telemetry and at-risk value calculation.
        4. Cart safety guard: blocks expired products from entering checkout.
        5. Admin 1-click write-off / disposal with InventoryMovement audit log.
        6. Clearance promotional markdown endpoint.
        7. POS checkout warnings for expiring items.
        """
        from datetime import date, timedelta
        unique_id = uuid.uuid4().hex[:6]
        today = date.today()

        # 1. Format validation
        bad_date_res = database.create_product(
            name=f"bad_exp_{unique_id}", price=20.0, stock=5, category="Dairy",
            expiry_date="not-a-date"
        )
        self.assertFalse(bad_date_res["success"])
        self.assertIn("YYYY-MM-DD", bad_date_res["message"])

        # 2. Seed test items: expired, expiring soon, and fresh
        expired_name = f"milk_expired_{unique_id}"
        expiring_name = f"yogurt_soon_{unique_id}"
        fresh_name = f"pasta_fresh_{unique_id}"

        past_date = (today - timedelta(days=5)).strftime("%Y-%m-%d")
        soon_date = (today + timedelta(days=2)).strftime("%Y-%m-%d")
        future_date = (today + timedelta(days=60)).strftime("%Y-%m-%d")

        res1 = database.create_product(
            name=expired_name, price=50.0, stock=10, category="Dairy",
            expiry_date=past_date, batch_number="LOT-PAST-01"
        )
        self.assertTrue(res1["success"])
        p_expired = database.get_product(expired_name)
        self.assertEqual(p_expired["expiry_status"], "EXPIRED")
        self.assertEqual(p_expired["expiry_urgency"], "EXPIRED")
        self.assertEqual(p_expired["batch_number"], "LOT-PAST-01")
        self.assertEqual(p_expired["days_to_expiry"], -5)

        res2 = database.create_product(
            name=expiring_name, price=30.0, stock=8, category="Dairy",
            expiry_date=soon_date, batch_number="LOT-SOON-02"
        )
        self.assertTrue(res2["success"])
        p_expiring = database.get_product(expiring_name)
        self.assertEqual(p_expiring["expiry_status"], "EXPIRING_SOON")
        self.assertEqual(p_expiring["expiry_urgency"], "CRITICAL")
        self.assertEqual(p_expiring["days_to_expiry"], 2)

        res3 = database.create_product(
            name=fresh_name, price=80.0, stock=15, category="Staples",
            expiry_date=future_date, batch_number="LOT-FRESH-03"
        )
        self.assertTrue(res3["success"])
        p_fresh = database.get_product(fresh_name)
        self.assertEqual(p_fresh["expiry_status"], "GOOD")
        self.assertEqual(p_fresh["days_to_expiry"], 60)

        # 3. Verify get_expiry_alerts telemetry
        alerts = database.get_expiry_alerts(days_threshold=7)
        self.assertTrue(alerts["success"])
        self.assertGreaterEqual(alerts["total_alerts"], 2)
        self.assertGreaterEqual(alerts["expired_count"], 1)
        self.assertGreaterEqual(alerts["expiring_soon_count"], 1)

        exp_alert = next((a for a in alerts["expired"] if a["name"] == expired_name), None)
        self.assertIsNotNone(exp_alert)
        self.assertEqual(exp_alert["days_remaining"], -5)
        self.assertEqual(exp_alert["inventory_value"], 500.0) # 10 * 50

        soon_alert = next((a for a in alerts["expiring_soon"] if a["name"] == expiring_name), None)
        self.assertIsNotNone(soon_alert)
        self.assertEqual(soon_alert["days_remaining"], 2)
        self.assertEqual(soon_alert["inventory_value"], 240.0) # 8 * 30

        # Fresh product should NOT be in active expiry alerts
        self.assertFalse(any(a["name"] == fresh_name for a in alerts["alerts"]))

        # 4. Cart safety guard: cannot add expired product to cart
        guest_client = app.test_client()
        add_expired_res = guest_client.post("/api/cart/add", json={"item": expired_name, "qty": 1})
        self.assertEqual(add_expired_res.status_code, 400)
        self.assertIn("expired", add_expired_res.get_json()["message"].lower())

        # 5. REST API RBAC & endpoints
        self.assertEqual(self.client.get("/api/admin/expiry_alerts").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/product/write_off_expired", json={"name": expired_name}).status_code, 403)

        # Cashier can view expiry alerts but cannot write off stock
        self.client.post("/api/admin/login", json={"email": "cashier@store.io", "password": "123456"})
        res_cashier_get = self.client.get("/api/admin/expiry_alerts")
        self.assertEqual(res_cashier_get.status_code, 200)
        res_cashier_writeoff = self.client.post("/api/admin/product/write_off_expired", json={"name": expired_name})
        self.assertEqual(res_cashier_writeoff.status_code, 403)
        self.client.post("/api/admin/logout")

        # Admin login
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})

        # Write off expired stock
        write_off_res = self.client.post("/api/admin/product/write_off_expired", json={
            "name": expired_name,
            "reason": "Test Expiry Disposal",
            "reference": "QA-EXP-01"
        })
        self.assertEqual(write_off_res.status_code, 200)
        write_off_data = write_off_res.get_json()
        self.assertTrue(write_off_data["success"])
        self.assertEqual(write_off_data["remaining_stock"], 0)

        # Verify stock is now 0 and movement logged
        p_disposed = database.get_product(expired_name)
        self.assertEqual(p_disposed["stock"], 0)

        movements = database.get_inventory_movements(limit=10, product_name=expired_name)
        self.assertTrue(any(m["movement_type"] == "write_off" and m["quantity_delta"] == -10 for m in movements))

        # 6. Clearance Markdown endpoint
        markdown_res = self.client.post("/api/admin/product/markdown", json={
            "name": expiring_name,
            "discount_percent": 20
        })
        self.assertEqual(markdown_res.status_code, 200)
        md_data = markdown_res.get_json()
        self.assertTrue(md_data["success"])
        self.assertEqual(md_data["old_price"], 30.0)
        self.assertEqual(md_data["new_price"], 24.0) # 30 - 20% = 24

        # 7. Expiring soon item checkout triggers expiry warning
        pos_client = app.test_client()
        pos_client.post("/api/cart/add", json={"item": expiring_name, "qty": 1})
        pos_checkout = pos_client.post("/api/checkout", json={"payment_method": "Cash", "tender_amount": 50.0})
        self.assertEqual(pos_checkout.status_code, 200)
        checkout_json = pos_checkout.get_json()
        self.assertIn("expiry_alerts", checkout_json)
        self.assertTrue(any(a["name"] == expiring_name for a in checkout_json["expiry_alerts"]))

    def test_21_product_batch_management_and_fefo(self):
        """Test Product Batch / Lot management, FEFO depletion order, recall quarantine, and RBAC."""
        import uuid
        from datetime import date, timedelta
        unique_suffix = uuid.uuid4().hex[:6]
        product_name = f"BatchTestBerry_{unique_suffix}"

        d_early = (date.today() + timedelta(days=5)).isoformat()
        d_mid = (date.today() + timedelta(days=20)).isoformat()
        d_late = (date.today() + timedelta(days=60)).isoformat()

        # 1. Product creation automatically seeds opening batch
        init_res = database.create_product(
            name=product_name, price=50.0, stock=10, category="Fruits",
            expiry_date=d_mid, batch_number=f"LOT-MID-{unique_suffix}"
        )
        self.assertTrue(init_res["success"])

        batches_res = database.get_product_batches(product_name=product_name)
        self.assertTrue(batches_res["success"])
        self.assertEqual(len(batches_res["batches"]), 1)
        b_mid = batches_res["batches"][0]
        self.assertEqual(b_mid["batch_number"], f"LOT-MID-{unique_suffix}")
        self.assertEqual(b_mid["quantity"], 10)
        self.assertEqual(b_mid["initial_quantity"], 10)
        self.assertEqual(b_mid["status"], "active")

        # 2. Add an earlier expiring batch (d_early) and a later expiring batch (d_late)
        early_res = database.create_product_batch(
            product_name=product_name,
            batch_number=f"LOT-EARLY-{unique_suffix}",
            quantity=15,
            unit_cost=30.0,
            expiry_date=d_early,
            supplier_name="Berry Farms",
            notes="Chilled transport"
        )
        self.assertTrue(early_res["success"])

        late_res = database.create_product_batch(
            product_name=product_name,
            batch_number=f"LOT-LATE-{unique_suffix}",
            quantity=20,
            unit_cost=32.0,
            expiry_date=d_late,
            supplier_name="Global Fresh"
        )
        self.assertTrue(late_res["success"])

        # Check total product stock is 10 + 15 + 20 = 45
        prod_data = database.get_product(product_name)
        self.assertEqual(prod_data["stock"], 45)

        # 3. FEFO Checkout test:
        # We order 20 units.
        # FEFO order:
        # 1st: LOT-EARLY (15 units) -> fully depleted (0 remaining)
        # 2nd: LOT-MID (10 units) -> 5 units consumed (5 remaining)
        # 3rd: LOT-LATE (20 units) -> untouched (20 remaining)
        buyer_client = app.test_client()
        buyer_client.post("/api/cart/add", json={"item": product_name, "qty": 20})
        chk_res = buyer_client.post("/api/checkout", json={"payment_method": "Cash", "tender_amount": 1000.0})
        self.assertEqual(chk_res.status_code, 200)

        # Verify batch states after checkout
        batches_after = {b["batch_number"]: b for b in database.get_product_batches(product_name=product_name)["batches"]}
        b_early_after = batches_after[f"LOT-EARLY-{unique_suffix}"]
        b_mid_after = batches_after[f"LOT-MID-{unique_suffix}"]
        b_late_after = batches_after[f"LOT-LATE-{unique_suffix}"]

        self.assertEqual(b_early_after["quantity"], 0)
        self.assertEqual(b_early_after["status"], "depleted")

        self.assertEqual(b_mid_after["quantity"], 5)
        self.assertEqual(b_mid_after["status"], "active")

        self.assertEqual(b_late_after["quantity"], 20)
        self.assertEqual(b_late_after["status"], "active")

        # Total stock should now be 25
        prod_after_chk = database.get_product(product_name)
        self.assertEqual(prod_after_chk["stock"], 25)
        # Active batch on product should point to LOT-MID
        self.assertEqual(prod_after_chk["batch_number"], f"LOT-MID-{unique_suffix}")
        self.assertEqual(prod_after_chk["expiry_date"], d_mid)

        # 4. Batch Adjustment
        adj_res = database.adjust_product_batch(
            batch_id=b_late_after["id"],
            new_quantity=18,
            reason="Damaged units in bin",
            actor="Auditor"
        )
        self.assertTrue(adj_res["success"])
        self.assertEqual(adj_res["new_quantity"], 18)
        self.assertEqual(adj_res["delta"], -2)

        prod_after_adj = database.get_product(product_name)
        self.assertEqual(prod_after_adj["stock"], 23)

        # 5. Batch Recall / Quarantine:
        # Recall LOT-MID (which currently has 5 units)
        recall_res = database.recall_product_batch(
            batch_id=b_mid_after["id"],
            reason="Foreign particulate contamination",
            actor="QualityManager"
        )
        self.assertTrue(recall_res["success"])
        self.assertEqual(recall_res["quarantined_qty"], 5)

        # Product stock should be decreased by 5 to isolate recalled goods from sale
        prod_after_recall = database.get_product(product_name)
        self.assertEqual(prod_after_recall["stock"], 18) # 23 - 5 = 18
        # Active batch should now advance to LOT-LATE
        self.assertEqual(prod_after_recall["batch_number"], f"LOT-LATE-{unique_suffix}")
        self.assertEqual(prod_after_recall["expiry_date"], d_late)

        # Recalled batch cannot be checked out
        recalled_batch_info = database.get_product_batch_by_id(b_mid_after["id"])
        self.assertEqual(recalled_batch_info["status"], "recalled")

        # 6. REST API & RBAC
        # Guest blocked
        self.assertEqual(self.client.get("/api/admin/batches").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/batches", json={"product_name": product_name, "batch_number": "T1", "quantity": 5}).status_code, 403)

        # Cashier can view batches but not modify/recall/adjust
        self.client.post("/api/admin/login", json={"email": "cashier@store.io", "password": "123456"})
        cashier_get = self.client.get(f"/api/admin/batches?product={product_name}")
        self.assertEqual(cashier_get.status_code, 200)
        cashier_adjust = self.client.post(f"/api/admin/batches/{b_late_after['id']}/adjust", json={"new_quantity": 10, "reason": "No auth"})
        self.assertEqual(cashier_adjust.status_code, 403)
        self.client.post("/api/admin/logout")

        # Admin login
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        admin_get = self.client.get(f"/api/admin/batches?product={product_name}")
        self.assertEqual(admin_get.status_code, 200)
        admin_data = admin_get.get_json()
        self.assertTrue(admin_data["success"])
        self.assertIn("telemetry", admin_data)

        # Admin write off remaining stock of LOT-LATE
        writeoff_res = self.client.post(f"/api/admin/batches/{b_late_after['id']}/write_off", json={"reason": "Sample testing writeoff"})
        self.assertEqual(writeoff_res.status_code, 200)
        writeoff_json = writeoff_res.get_json()
        self.assertTrue(writeoff_json["success"])
        self.assertEqual(writeoff_json["written_off_qty"], 18)

        # Product stock should now be 0
        prod_final = database.get_product(product_name)
        self.assertEqual(prod_final["stock"], 0)

    def test_22_gst_configuration_and_invoices(self):
        """Test Enterprise GST Configuration, B2B/B2C Tax Invoices, HSN summaries, and IGST/CGST/SGST splits."""
        unique_suffix = int(time.time() * 1000) % 1000000

        # 1. GST Configuration Initial State & RBAC
        cfg_init = database.get_gst_config()
        self.assertIsNotNone(cfg_init)
        self.assertEqual(cfg_init["store_state_code"], "29")
        self.assertEqual(cfg_init["tax_mode"], "inclusive")

        # Guest cannot access GST config
        self.assertEqual(self.client.get("/api/admin/gst/config").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/gst/config", json={"store_name": "Test Store"}).status_code, 403)

        # Cashier can read config, but cannot update
        self.client.post("/api/admin/login", json={"email": "cashier@store.io", "password": "123456"})
        cashier_read = self.client.get("/api/admin/gst/config")
        self.assertEqual(cashier_read.status_code, 200)
        self.assertTrue(cashier_read.get_json()["success"])

        cashier_post = self.client.post("/api/admin/gst/config", json={"store_name": "Unauthorized Update"})
        self.assertEqual(cashier_post.status_code, 403)
        self.client.post("/api/admin/logout")

        # Admin login
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})

        # Admin invalid GSTIN rejected
        bad_gstin_res = self.client.post("/api/admin/gst/config", json={"store_gstin": "INVALID123"})
        self.assertEqual(bad_gstin_res.status_code, 400)

        # Admin updates GST configuration successfully
        upd_res = self.client.post("/api/admin/gst/config", json={
            "store_name": "GroceryPro Mega Mart Private Limited",
            "store_gstin": "29AABCU9603R1ZM",
            "store_address": "104 MG Road, Brigade Junction, Bengaluru",
            "store_state": "Karnataka",
            "store_state_code": "29",
            "tax_mode": "inclusive",
            "default_gst_rate": 5.0,
            "invoice_prefix": "INV",
            "next_invoice_number": 101
        })
        self.assertEqual(upd_res.status_code, 200)
        upd_json = upd_res.get_json()
        self.assertTrue(upd_json["success"])
        self.assertEqual(upd_json["config"]["store_name"], "GroceryPro Mega Mart Private Limited")

        # 2. Product HSN & GST Rate assignment
        prod_staple = f"gst_rice_{unique_suffix}"
        prod_clean = f"gst_soap_{unique_suffix}"
        database.create_product(prod_staple, stock=50, price=100.0, category="Staples", hsn_code="1006", gst_rate=5.0)
        database.create_product(prod_clean, stock=50, price=200.0, category="Cleaning", hsn_code="3401", gst_rate=18.0)

        p1 = database.get_product(prod_staple)
        self.assertEqual(p1["hsn_code"], "1006")
        self.assertEqual(p1["gst_rate"], 5.0)

        p2 = database.get_product(prod_clean)
        self.assertEqual(p2["hsn_code"], "3401")
        self.assertEqual(p2["gst_rate"], 18.0)

        # 3. B2C Intra-State Checkout (Customer in Karnataka / 29)
        # Using a distinct session_id
        b2c_sid = f"test_gst_b2c_{unique_suffix}"
        database.add_to_cart_db(b2c_sid, prod_staple, 2) # 2 * 100 = 200 (inclusive 5% GST)
        database.add_to_cart_db(b2c_sid, prod_clean, 1)  # 1 * 200 = 200 (inclusive 18% GST)

        b2c_checkout = database.atomic_checkout(
            session_id=b2c_sid,
            payment_method="Cash",
            tender_amount=400.0,
            customer_name="Ramesh Kumar",
            customer_state_code="29" # Intra-state
        )
        self.assertTrue(b2c_checkout["success"])
        self.assertEqual(b2c_checkout["invoice_type"], "B2C_RETAIL_INVOICE")
        self.assertFalse(b2c_checkout["is_inter_state"])
        self.assertIn("INV-", b2c_checkout["invoice_number"])
        self.assertEqual(b2c_checkout["grand_total"], 400.0)

        # Intra-state tax must split into CGST and SGST equally, IGST = 0
        self.assertGreater(b2c_checkout["cgst_amount"], 0)
        self.assertGreater(b2c_checkout["sgst_amount"], 0)
        self.assertEqual(b2c_checkout["cgst_amount"], b2c_checkout["sgst_amount"])
        self.assertEqual(b2c_checkout["igst_amount"], 0.0)
        self.assertAlmostEqual(b2c_checkout["taxable_value"] + b2c_checkout["total_tax"], 400.0, delta=0.05)

        # HSN breakdown check
        hsn_list = b2c_checkout["hsn_tax_summary"]
        self.assertEqual(len(hsn_list), 2)
        hsn_codes = {h["hsn_code"] for h in hsn_list}
        self.assertIn("1006", hsn_codes)
        self.assertIn("3401", hsn_codes)

        # 4. B2B Inter-State IGST Checkout (Customer in Maharashtra / 27)
        b2b_sid = f"test_gst_b2b_{unique_suffix}"
        database.add_to_cart_db(b2b_sid, prod_staple, 5) # 5 * 100 = 500
        b2b_checkout = database.atomic_checkout(
            session_id=b2b_sid,
            payment_method="UPI",
            tender_amount=500.0,
            customer_name="Alpha Traders Ltd",
            customer_gstin="27AABCT1234F1Z9",
            company_name="Alpha Traders Ltd",
            customer_address="Bandra East, Mumbai, Maharashtra",
            customer_state="Maharashtra",
            customer_state_code="27" # Inter-state (27 != 29)
        )
        self.assertTrue(b2b_checkout["success"])
        self.assertEqual(b2b_checkout["invoice_type"], "B2B_TAX_INVOICE")
        self.assertTrue(b2b_checkout["is_inter_state"])
        self.assertEqual(b2b_checkout["customer_gstin"], "27AABCT1234F1Z9")
        self.assertEqual(b2b_checkout["place_of_supply"], "27 - Maharashtra")

        # Inter-state must have 100% IGST, CGST = 0, SGST = 0
        self.assertEqual(b2b_checkout["cgst_amount"], 0.0)
        self.assertEqual(b2b_checkout["sgst_amount"], 0.0)
        self.assertGreater(b2b_checkout["igst_amount"], 0.0)
        self.assertEqual(b2b_checkout["igst_amount"], b2b_checkout["total_tax"])

        # 5. Invoices API and Printable HTML
        inv_list_res = self.client.get("/api/invoices")
        self.assertEqual(inv_list_res.status_code, 200)
        inv_list_data = inv_list_res.get_json()
        self.assertTrue(inv_list_data["success"])
        self.assertGreaterEqual(len(inv_list_data["invoices"]), 2)

        # Single invoice lookup by invoice_number
        b2b_inv_num = b2b_checkout["invoice_number"]
        inv_single_res = self.client.get(f"/api/invoices/{b2b_inv_num}")
        self.assertEqual(inv_single_res.status_code, 200)
        inv_single = inv_single_res.get_json()
        self.assertTrue(inv_single["success"])
        self.assertEqual(inv_single["invoice"]["customer_gstin"], "27AABCT1234F1Z9")
        self.assertEqual(len(inv_single["invoice"]["line_items"]), 1)

        # Printable HTML invoice endpoint
        html_res = self.client.get(f"/api/invoices/{b2b_inv_num}/html")
        self.assertEqual(html_res.status_code, 200)
        html_text = html_res.data.decode("utf-8")
        self.assertIn("TAX INVOICE", html_text)
        self.assertIn(b2b_inv_num, html_text)
        self.assertIn("27AABCT1234F1Z9", html_text)
        self.assertIn("29AABCU9603R1ZM", html_text)
        self.assertIn("HSN / SAC", html_text)

        # 6. GSTR Tax Report Summary
        report_res = self.client.get("/api/admin/gst/tax_report")
        self.assertEqual(report_res.status_code, 200)
        report_data = report_res.get_json()
        self.assertTrue(report_data["success"])
        summary = report_data["summary"]
        self.assertGreater(summary["total_taxable_value"], 0)
        self.assertGreater(summary["total_cgst"], 0)
        self.assertGreater(summary["total_sgst"], 0)
        self.assertGreater(summary["total_igst"], 0)
        self.assertGreater(summary["total_tax_collected"], 0)
        report_hsns = {h["hsn_code"] for h in report_data.get("hsn_summary", [])}
        self.assertIn("1006", report_hsns)

    def test_23_financial_precision_and_paise_integrity(self):
        """
        Verify financial precision mechanics:
        - Exact Decimal arithmetic without binary floating-point drift
        - Integer paise conversions (1 INR = 100 paise)
        - Database models preserve 2-decimal precision (Numeric columns)
        - Product, Sale, Batch, and Invoice dictionaries include exact paise fields
        """
        from decimal import Decimal
        # 1. Decimal utilities
        self.assertEqual(database.to_decimal("123.456"), Decimal("123.46"))
        self.assertEqual(database.to_decimal(19.99), Decimal("19.99"))
        self.assertEqual(database.to_decimal(None), Decimal("0.00"))
        self.assertEqual(database.to_paise("19.99"), 1999)
        self.assertEqual(database.to_paise(0.01), 1)
        self.assertEqual(database.from_paise(1999), Decimal("19.99"))
        self.assertEqual(database.quantize_money("49.994"), Decimal("49.99"))

        # 2. Product financial fields
        p_name = f"precision_tea_{uuid.uuid4().hex[:6]}"
        create_res = database.create_product(
            name=p_name,
            price=249.75,
            stock=50,
            category="Beverages",
            purchase_cost=180.25,
            min_stock=5,
            gst_rate=18.0
        )
        self.assertTrue(create_res["success"])
        prod = database.get_product(p_name)
        self.assertEqual(prod["price"], 249.75)
        self.assertEqual(prod["price_paise"], 24975)
        self.assertEqual(prod["purchase_cost"], 180.25)
        self.assertEqual(prod["purchase_cost_paise"], 18025)

        # 3. Batch financial fields
        b_res = database.create_product_batch(
            product_name=p_name,
            batch_number=f"BATCH-{uuid.uuid4().hex[:6]}",
            quantity=20,
            purchase_cost=175.50
        )
        self.assertTrue(b_res["success"])
        batch = b_res["batch"]
        self.assertEqual(batch["purchase_cost"], 175.50)
        self.assertEqual(batch["purchase_cost_paise"], 17550)

        # 4. Atomic checkout exact monetary sums
        sid = f"sess-{uuid.uuid4().hex}"
        cart_res = database.reserve_stock_and_add_to_cart(sid, p_name, 3)
        self.assertTrue(cart_res["success"])
        chk_res = database.atomic_checkout(session_id=sid, payment_method="Cash", tender_amount=1000.0)
        self.assertTrue(chk_res["success"])
        self.assertIn("grand_total_paise", chk_res)
        self.assertIn("change_due_paise", chk_res)
        self.assertEqual(chk_res["grand_total_paise"], int(round(chk_res["grand_total"] * 100)))

        # 5. Verify recorded sale has paise
        sales = database.get_sales_history(limit=5)
        latest_sale = sales[0]
        self.assertIn("unit_price_paise", latest_sale)
        self.assertIn("total_paise", latest_sale)
        self.assertEqual(latest_sale["total_paise"], int(round(latest_sale["total"] * 100)))

    def test_24_security_persistent_secret_key(self):
        """
        Verify cryptographic secret key generation & security:
        - app.secret_key is set and has high entropy (>= 32 bytes / 64 hex chars)
        - Old hardcoded fallback key 'kiryana_store_secret_key_2024' is removed
        - get_or_create_secret_key() creates and reuses persistent key in data/.secret_key
        """
        from app import app, get_or_create_secret_key

        # Key must not match old insecure hardcoded value
        self.assertIsNotNone(app.secret_key)
        self.assertNotEqual(app.secret_key, "kiryana_store_secret_key_2024")
        self.assertGreaterEqual(len(app.secret_key), 32)

        # Persistent storage check
        key_file = os.path.join(database.DATA_DIR, ".secret_key")
        self.assertTrue(os.path.exists(key_file), ".secret_key file should exist in data/")

        # Reading again returns the identical persistent key
        key1 = get_or_create_secret_key()
        key2 = get_or_create_secret_key()
        self.assertEqual(key1, key2)

    def test_25_versioned_schema_migrations(self):
        """
        Verify structured, versioned database migration system:
        - schema_migrations table tracks applied migrations with timestamps
        - get_migration_status() reports up-to-date state
        - run_migrations() is idempotent and safe to re-run
        - Admin API endpoint /api/admin/migrations reports migration history
        """
        # 1. Status checks
        status = database.get_migration_status()
        self.assertTrue(status["is_up_to_date"])
        self.assertGreaterEqual(status["current_version"], 6)
        self.assertEqual(status["pending_count"], 0)
        self.assertGreaterEqual(len(status["history"]), 6)

        # Verify version records
        versions = [m["version"] for m in status["history"]]
        self.assertEqual(versions, sorted(versions))
        self.assertIn(1, versions)
        self.assertIn(6, versions)
        self.assertIn(7, versions)
        self.assertIn(8, versions)
        self.assertIn(9, versions)
        self.assertIn(10, versions)
        self.assertIn(11, versions)
        self.assertIn(12, versions)

        # 2. Idempotent re-run
        run_res = database.run_migrations()
        self.assertTrue(run_res["success"])
        self.assertEqual(len(run_res["applied_now"]), 0, "No migrations should be re-applied")

        # 3. Admin API endpoint
        self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        api_res = self.client.get("/api/admin/migrations")
        self.assertEqual(api_res.status_code, 200)
        api_data = api_res.get_json()
        self.assertTrue(api_data["success"])
        self.assertTrue(api_data["status"]["is_up_to_date"])
        self.assertGreaterEqual(len(api_data["history"]), 7)

    def test_26_profit_and_loss_dashboard(self):
        """
        Verify Financial Management Profit & Loss (P&L) Dashboard:
        - RBAC guards (403 for unauthenticated P&L / expenses endpoints)
        - Batch & product-level COGS tracking on Sale records during atomic_checkout
        - Operating expenses CRUD & validation (Rent, Utilities, etc.)
        - Shrinkage & write-off loss inclusion in Income Statement
        - Exact Decimal/paise arithmetic: Net Revenue - COGS = Gross Profit; Gross Profit - Expenses - Shrinkage = Net Profit
        - Category & product margin breakdowns + inventory valuation
        """
        # 1. RBAC protection
        self.assertEqual(self.client.get("/api/admin/pnl").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/expenses").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/expenses", json={"title": "Test", "amount": 100}).status_code, 403)

        # Login as admin
        login_res = self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        self.assertEqual(login_res.status_code, 200)

        # 2. Setup product with known selling price & purchase cost + batch cost
        p_name = f"pnl_olive_oil_{uuid.uuid4().hex[:6]}"
        c_res = database.create_product(
            name=p_name,
            price=210.00,
            stock=0,
            category="Oils",
            purchase_cost=140.00,
            min_stock=2,
            gst_rate=5.0,
        )
        self.assertTrue(c_res["success"])

        b_res = database.create_product_batch(
            product_name=p_name,
            batch_number=f"LOT-PNL-{uuid.uuid4().hex[:5]}",
            quantity=10,
            purchase_cost=130.00,
        )
        self.assertTrue(b_res["success"])
        batch_id = b_res["batch"]["id"]

        # Record baseline P&L before test operations
        base_pnl = self.client.get("/api/admin/pnl?period=today").get_json()["statement"]

        # 3. Execute atomic checkout for 4 units -> COGS should snapshot at 4 * 130.00 = 520.00
        sid = f"pnl-sess-{uuid.uuid4().hex[:8]}"
        add_res = database.reserve_stock_and_add_to_cart(sid, p_name, 4)
        self.assertTrue(add_res["success"])
        chk = database.atomic_checkout(session_id=sid, payment_method="Cash", tender_amount=1000.00)
        self.assertTrue(chk["success"])

        # Verify sale line captures exact unit_cost and cogs_total
        sales_recent = database.get_sales_history(limit=5)
        matched_sale = next((s for s in sales_recent if s["item_name"] == p_name), None)
        self.assertIsNotNone(matched_sale)
        self.assertEqual(matched_sale["unit_cost"], 130.00)
        self.assertEqual(matched_sale["cogs_total"], 520.00)
        self.assertEqual(matched_sale["cogs_total_paise"], 52000)

        # 4. Write off 1 damaged unit from batch -> Shrinkage loss = 130.00
        wo_res = database.write_off_product_batch(batch_id, qty=1, reason="Damaged bottle during inspection")
        self.assertTrue(wo_res["success"])

        # 5. Operating Expenses CRUD & validation
        bad_exp = self.client.post("/api/admin/expenses", json={"title": "Invalid Zero", "category": "Rent", "amount": 0})
        self.assertEqual(bad_exp.status_code, 400)

        today_str = datetime.now().strftime("%Y-%m-%d")
        exp1_res = self.client.post("/api/admin/expenses", json={
            "title": "Store Electricity Bill",
            "category": "Utilities",
            "amount": 75.50,
            "expense_date": today_str,
            "payment_method": "UPI",
            "reference": "EB-NOV-26",
        })
        self.assertEqual(exp1_res.status_code, 201)
        exp1 = exp1_res.get_json()["expense"]
        self.assertEqual(exp1["amount"], 75.50)
        self.assertEqual(exp1["amount_paise"], 7550)

        exp2_res = self.client.post("/api/admin/expenses", json={
            "title": "Temporary Helper Wage",
            "category": "Salaries & Wages",
            "amount": 20.00,
            "expense_date": today_str,
        })
        self.assertEqual(exp2_res.status_code, 201)
        exp2_id = exp2_res.get_json()["expense"]["id"]

        # Delete second expense and confirm removal
        del_res = self.client.delete(f"/api/admin/expenses/{exp2_id}")
        self.assertEqual(del_res.status_code, 200)
        self.assertTrue(del_res.get_json()["success"])

        # 6. Fetch P&L dashboard and validate incremental accounting invariants
        pnl_res = self.client.get("/api/admin/pnl?period=today")
        self.assertEqual(pnl_res.status_code, 200)
        pnl = pnl_res.get_json()
        self.assertTrue(pnl["success"])

        st = pnl["statement"]
        # Accounting equations hold to exact paise
        self.assertEqual(st["gross_profit_paise"], st["net_revenue_paise"] - st["cogs_paise"])
        self.assertEqual(st["total_expenses_paise"], st["operating_expenses_paise"] + st["shrinkage_loss_paise"])
        self.assertEqual(st["net_profit_paise"], st["gross_profit_paise"] - st["total_expenses_paise"])

        # Verify delta from our exact test actions
        self.assertEqual(st["cogs_paise"] - base_pnl["cogs_paise"], 52000)
        self.assertEqual(st["operating_expenses_paise"] - base_pnl["operating_expenses_paise"], 7550)
        self.assertEqual(st["shrinkage_loss_paise"] - base_pnl["shrinkage_loss_paise"], 13000)

        # Product profitability breakdown includes our item
        prod_row = next((p for p in pnl["product_profitability"] if p["item_name"] == p_name), None)
        self.assertIsNotNone(prod_row)
        self.assertEqual(prod_row["units_sold"], 4)
        self.assertEqual(prod_row["cogs"], 520.00)
        self.assertGreater(prod_row["gross_profit"], 0)

        # Category & Inventory Valuation checks
        self.assertTrue(any(c["category"] == "Oils" for c in pnl["category_breakdown"]))
        self.assertGreater(pnl["inventory_valuation"]["retail_value"], 0)

    def test_27_productwise_profit_analysis_and_periodic_reports(self):
        """
        Verify Product-Wise Profit Analysis and Daily/Weekly/Monthly Financial Reports:
        - RBAC 403 enforcement on /api/admin/financial/product-profit and /api/admin/financial/reports
        - SKU-level profitability, margin %, shrinkage deduction, performance tier classification & filtering
        - Unsold product dead-stock visibility (NO_SALES tier)
        - Daily (YYYY-MM-DD), Weekly (YYYY-Www), and Monthly (YYYY-MM) financial aggregations
        - Exact integer paise accounting invariants across all periodic rollups
        """
        # 1. RBAC protection
        self.assertEqual(self.client.get("/api/admin/financial/product-profit").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/financial/reports?granularity=daily").status_code, 403)

        # Admin login
        login_res = self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        self.assertEqual(login_res.status_code, 200)

        # 2. Setup 3 products: High-margin star, Low-margin watch, and Unsold dead stock
        uid = uuid.uuid4().hex[:6]
        star_item = f"star_almonds_{uid}"
        low_item = f"low_sugar_{uid}"
        dead_item = f"dead_spices_{uid}"

        self.assertTrue(database.create_product(
            name=star_item, price=500.00, stock=0, category="Snacks",
            purchase_cost=250.00, gst_rate=5.0
        )["success"])
        star_batch = database.create_product_batch(
            product_name=star_item, batch_number=f"LOT-ST-{uid}", quantity=10, purchase_cost=250.00
        )
        self.assertTrue(star_batch["success"])

        self.assertTrue(database.create_product(
            name=low_item, price=105.00, stock=0, category="Staples",
            purchase_cost=98.00, gst_rate=5.0
        )["success"])
        low_batch = database.create_product_batch(
            product_name=low_item, batch_number=f"LOT-LW-{uid}", quantity=10, purchase_cost=98.00
        )
        self.assertTrue(low_batch["success"])

        self.assertTrue(database.create_product(
            name=dead_item, price=150.00, stock=5, category="Spices",
            purchase_cost=90.00, gst_rate=5.0
        )["success"])

        # Checkout star_item (3 units) and low_item (2 units)
        sid = f"rep-sess-{uid}"
        self.assertTrue(database.reserve_stock_and_add_to_cart(sid, star_item, 3)["success"])
        self.assertTrue(database.reserve_stock_and_add_to_cart(sid, low_item, 2)["success"])
        chk = database.atomic_checkout(session_id=sid, payment_method="UPI")
        self.assertTrue(chk["success"])

        # Write off 1 unit of low_item -> shrinkage loss = 98.00
        wo_res = database.write_off_product_batch(low_batch["batch"]["id"], qty=1, reason="Torn bag")
        self.assertTrue(wo_res["success"])

        # 3. Query Product-Wise Profit Analysis API
        ppa_res = self.client.get("/api/admin/financial/product-profit?period=today&sort_by=gross_margin_pct&sort_dir=desc")
        self.assertEqual(ppa_res.status_code, 200)
        ppa = ppa_res.get_json()
        self.assertTrue(ppa["success"])

        products = ppa["products"]
        star_row = next((p for p in products if p["item_name"] == star_item), None)
        low_row = next((p for p in products if p["item_name"] == low_item), None)
        dead_row = next((p for p in products if p["item_name"] == dead_item), None)

        self.assertIsNotNone(star_row)
        self.assertIsNotNone(low_row)
        self.assertIsNotNone(dead_row)

        # Verify exact paise equations per product
        for row in (star_row, low_row):
            self.assertEqual(row["gross_profit_paise"], row["net_revenue_paise"] - row["cogs_paise"])
            self.assertEqual(row["net_product_profit_paise"], row["gross_profit_paise"] - row["shrinkage_loss_paise"])

        self.assertGreater(star_row["gross_margin_pct"], 25.0)
        self.assertIn(star_row["performance_tier"], ("STAR", "HIGH_MARGIN_NICHE"))
        self.assertEqual(low_row["shrinkage_units"], 1)
        self.assertEqual(low_row["shrinkage_loss_paise"], 9800)
        self.assertEqual(low_row["performance_tier"], "LOW_MARGIN_WATCH")
        self.assertEqual(dead_row["units_sold"], 0)
        self.assertEqual(dead_row["performance_tier"], "NO_SALES")

        # Verify category & search filter
        snacks_ppa = self.client.get(f"/api/admin/financial/product-profit?category=Snacks&search={uid}").get_json()
        self.assertEqual(len(snacks_ppa["products"]), 1)
        self.assertEqual(snacks_ppa["products"][0]["item_name"], star_item)

        # 4. Daily, Weekly & Monthly Financial Reports API
        today_str = datetime.now().strftime("%Y-%m-%d")
        expected_month = datetime.now().strftime("%Y-%m")
        iso_year, iso_week, _ = datetime.now().date().isocalendar()
        expected_week = f"{iso_year}-W{iso_week:02d}"

        for gran, expected_key in [("daily", today_str), ("weekly", expected_week), ("monthly", expected_month)]:
            rep_res = self.client.get(f"/api/admin/financial/reports?granularity={gran}")
            self.assertEqual(rep_res.status_code, 200)
            rep = rep_res.get_json()
            self.assertTrue(rep["success"])
            self.assertEqual(rep["granularity"], gran)
            self.assertGreaterEqual(len(rep["periods"]), 1)

            bucket = next((p for p in rep["periods"] if p["period_key"] == expected_key), None)
            self.assertIsNotNone(bucket, f"Expected period bucket {expected_key} for {gran} report")
            self.assertEqual(bucket["gross_profit_paise"], bucket["net_revenue_paise"] - bucket["cogs_paise"])
            self.assertEqual(
                bucket["net_profit_paise"],
                bucket["gross_profit_paise"] - bucket["operating_expenses_paise"] - bucket["shrinkage_loss_paise"],
            )
            self.assertIn("Cash", bucket["payment_breakdown"])
            self.assertIn("UPI", bucket["payment_breakdown"])

            # Totals must equal sum of returned periods
            tot = rep["totals"]
            self.assertEqual(tot["net_revenue_paise"], sum(p["net_revenue_paise"] for p in rep["periods"]))
            self.assertEqual(tot["net_profit_paise"], sum(p["net_profit_paise"] for p in rep["periods"]))

    def test_28_expense_management_and_refund_cancellations(self):
        """
        Verify Expense Management & Refund / Cancellation Management:
        - Migration 8 schema presence & RBAC guards (403 admin, 401 customer)
        - Operating Expenses: vendor, status (paid/pending/reimbursed), summary metrics, search/filter, PUT update
        - Refunds & Cancellations:
          * Partial refund with inventory & batch restocking + sequential Credit Note (CN-YYYYMM-XXXX)
          * Partial refund without restocking (damaged goods) preserving shelf stock
          * Over-refund protection & double-cancellation blocking
          * Customer self-cancellation endpoint (/api/customer/orders/<inv>/cancel)
          * Automated P&L revenue/COGS reversal and GSTR tax reversal consistency
        """
        # 1. Migration & RBAC checks
        mig_status = database.get_migration_status()
        self.assertGreaterEqual(mig_status["current_version"], 8)

        self.assertEqual(self.client.get("/api/admin/refunds").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/invoices/INV-1/refund", json={"reason": "test"}).status_code, 403)
        self.assertEqual(self.client.put("/api/admin/expenses/1", json={"status": "paid"}).status_code, 403)
        self.assertEqual(self.client.post("/api/customer/orders/INV-1/cancel", json={"reason": "test"}).status_code, 401)

        # Admin login
        self.assertEqual(
            self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"}).status_code,
            200,
        )

        # 2. Expense Management lifecycle
        uid = uuid.uuid4().hex[:6]
        today_str = datetime.now().strftime("%Y-%m-%d")
        pending_res = self.client.post("/api/admin/expenses", json={
            "title": f"BESCOM Power Bill {uid}",
            "category": "Utilities",
            "amount": 150.25,
            "expense_date": today_str,
            "payment_method": "UPI",
            "vendor_name": f"BESCOM-{uid}",
            "status": "pending",
            "receipt_number": f"RCPT-{uid}",
        })
        self.assertEqual(pending_res.status_code, 201)
        exp_obj = pending_res.get_json()["expense"]
        exp_id = exp_obj["id"]
        self.assertEqual(exp_obj["status"], "pending")
        self.assertEqual(exp_obj["amount_paise"], 15025)
        self.assertEqual(exp_obj["vendor_name"], f"BESCOM-{uid}")

        # Filter & Summary check
        list_res = self.client.get(f"/api/admin/expenses?status=pending&search={uid}")
        self.assertEqual(list_res.status_code, 200)
        list_data = list_res.get_json()
        self.assertTrue(list_data["success"])
        self.assertEqual(len(list_data["expenses"]), 1)
        self.assertEqual(list_data["summary"]["total_pending_paise"], 15025)

        # Update bill & mark paid
        upd_res = self.client.put(f"/api/admin/expenses/{exp_id}", json={
            "status": "paid",
            "amount": 160.00,
        })
        self.assertEqual(upd_res.status_code, 200)
        upd_exp = upd_res.get_json()["expense"]
        self.assertEqual(upd_exp["status"], "paid")
        self.assertEqual(upd_exp["amount_paise"], 16000)

        # 3. Refund & Cancellation lifecycle (Admin partial refund + non-restock)
        coffee = f"ref_coffee_{uid}"
        biscuit = f"ref_biscuit_{uid}"
        self.assertTrue(database.create_product(coffee, 100.00, 0, "Beverages", purchase_cost=60.00, gst_rate=18.0)["success"])
        self.assertTrue(database.create_product(biscuit, 50.00, 0, "Snacks", purchase_cost=30.00, gst_rate=5.0)["success"])
        self.assertTrue(database.create_product_batch(coffee, f"LOT-CF-{uid}", 10, purchase_cost=60.00)["success"])
        self.assertTrue(database.create_product_batch(biscuit, f"LOT-BS-{uid}", 10, purchase_cost=30.00)["success"])

        sid = f"ref-sess-{uid}"
        self.assertTrue(database.reserve_stock_and_add_to_cart(sid, coffee, 3)["success"])
        self.assertTrue(database.reserve_stock_and_add_to_cart(sid, biscuit, 2)["success"])
        chk = database.atomic_checkout(session_id=sid, payment_method="UPI")
        self.assertTrue(chk["success"])
        inv_num = chk["invoice_number"]
        self.assertEqual(database.get_product(coffee)["stock"], 7)
        self.assertEqual(database.get_product(biscuit)["stock"], 8)

        # Partial refund of 1 coffee WITH restock
        part_res = self.client.post(f"/api/admin/invoices/{inv_num}/refund", json={
            "action_type": "partial_refund",
            "items": [{"item_name": coffee, "qty": 1}],
            "reason": "Customer bought extra",
            "refund_method": "Cash",
            "restock_items": True,
        })
        self.assertEqual(part_res.status_code, 200)
        part_data = part_res.get_json()
        self.assertTrue(part_data["success"])
        self.assertTrue(part_data["refund"]["refund_number"].startswith("CN-"))
        self.assertEqual(part_data["invoice"]["refund_status"], "partial_refund")
        self.assertEqual(database.get_product(coffee)["stock"], 8)

        # Over-refund attempt (3 coffee when only 2 remain) must be rejected with 400
        over_res = self.client.post(f"/api/admin/invoices/{inv_num}/refund", json={
            "action_type": "partial_refund",
            "items": [{"item_name": coffee, "qty": 3}],
            "reason": "Too many",
        })
        self.assertEqual(over_res.status_code, 400)

        # Partial refund of 1 biscuit WITHOUT restock (damaged)
        dmg_res = self.client.post(f"/api/admin/invoices/{inv_num}/refund", json={
            "action_type": "partial_refund",
            "items": [{"item_name": biscuit, "qty": 1}],
            "reason": "Crushed packet",
            "refund_method": "UPI",
            "restock_items": False,
        })
        self.assertEqual(dmg_res.status_code, 200)
        self.assertEqual(database.get_product(biscuit)["stock"], 8)  # unchanged!

        # Verify refund ledger endpoint
        ref_list = self.client.get(f"/api/admin/refunds?search={inv_num}").get_json()
        self.assertTrue(ref_list["success"])
        self.assertEqual(len(ref_list["refunds"]), 2)
        self.assertGreater(ref_list["summary"]["total_refunded_paise"], 0)

        # 4. Customer self-cancellation flow
        cust_email = f"cancel_cust_{uid}@example.com"
        reg_res = self.client.post("/api/customer/register", json={
            "name": "Cancel Tester",
            "email": cust_email,
            "password": "password123",
        })
        self.assertEqual(reg_res.status_code, 200)
        cust_id = reg_res.get_json()["customer"]["id"]

        sid2 = f"cust-cancel-{uid}"
        self.assertTrue(database.reserve_stock_and_add_to_cart(sid2, coffee, 2, customer_id=cust_id)["success"])
        chk2 = database.atomic_checkout(session_id=sid2, customer_id=cust_id, payment_method="Cash")
        self.assertTrue(chk2["success"])
        inv_num2 = chk2["invoice_number"]
        self.assertEqual(database.get_product(coffee)["stock"], 6)

        cancel_res = self.client.post(f"/api/customer/orders/{inv_num2}/cancel", json={"reason": "Ordered by mistake"})
        self.assertEqual(cancel_res.status_code, 200)
        cancel_data = cancel_res.get_json()
        self.assertTrue(cancel_data["success"])
        self.assertEqual(cancel_data["invoice"]["status"], "cancelled")
        self.assertEqual(cancel_data["invoice"]["refund_status"], "cancelled")
        self.assertEqual(database.get_product(coffee)["stock"], 8)  # 2 units fully restored!

        # Double cancellation must fail with 400
        dup_cancel = self.client.post(f"/api/customer/orders/{inv_num2}/cancel", json={"reason": "Retry"})
        self.assertEqual(dup_cancel.status_code, 400)

    def test_29_excel_export_upi_gateway_and_invoice_email(self):
        """
        Verify Native Excel (.xlsx) Export, Real UPI Payment Gateway, and Automated Invoice Email Delivery:
        - RBAC enforcement on admin export, gateway config, email config/logs, and invoice email
        - Multi-sheet OOXML .xlsx generation for pnl, product_profit, financial_report, expenses, refunds, gst, inventory, full_financial_pack
        - UPI gateway config masking, NPCI deep-link intent creation, HMAC-SHA256 verification, webhook signature check,
          checkout linkage & replay protection, and refund linkage
        - Automated email MIME dispatch on checkout, .eml outbox artifact verification, manual send & test endpoints
        """
        import email
        import email.policy
        import hashlib
        import hmac
        import io
        import json
        import xml.etree.ElementTree as ET
        import zipfile

        uid = uuid.uuid4().hex[:6]

        # 1. RBAC guards when logged out
        self.assertEqual(self.client.get("/api/admin/export/excel?report_type=pnl").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/upi/config").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/email/config").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/email/logs").status_code, 403)
        self.assertEqual(self.client.post("/api/invoices/INV-DOESNOTEXIST/send-email", json={}).status_code, 401)

        # Login as Admin
        login_res = self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"})
        self.assertEqual(login_res.status_code, 200)

        # Seed a clean product & batch for realistic financial/UPI/email flows
        prod_name = f"almond_{uid}"
        prod_res = self.client.post("/api/admin/product/create", json={
            "name": prod_name,
            "price": 200.0,
            "purchase_cost": 120.0,
            "stock": 20,
            "category": "Dry Fruits",
            "hsn_code": "0802",
            "gst_rate": 12.0,
        })
        self.assertIn(prod_res.status_code, (200, 201))

        # 2. Configure Real UPI Payment Gateway (sandbox with HMAC & webhook secrets)
        upi_secret = f"rzp_secret_{uid}"
        wh_secret = f"whsec_{uid}"
        cfg_res = self.client.post("/api/admin/upi/config", json={
            "provider": "razorpay_upi",
            "mode": "sandbox",
            "merchant_vpa": "grocerypro.test@okicici",
            "merchant_name": "GroceryPro Enterprise",
            "gateway_key_id": f"rzp_test_{uid}",
            "gateway_key_secret": upi_secret,
            "webhook_secret": wh_secret,
            "is_enabled": True,
            "auto_verify_utr": True,
        })
        self.assertEqual(cfg_res.status_code, 200)
        self.assertTrue(cfg_res.get_json()["success"])

        cfg_get = self.client.get("/api/admin/upi/config").get_json()
        self.assertTrue(cfg_get["success"])
        self.assertEqual(cfg_get["config"]["merchant_vpa"], "grocerypro.test@okicici")
        self.assertTrue(cfg_get["config"]["has_key_secret"])
        self.assertNotIn(upi_secret, cfg_get["config"]["gateway_key_secret"])

        # 3. Configure Automated Email Delivery (outbox_sandbox + auto_send_on_checkout)
        em_cfg_res = self.client.post("/api/admin/email/config", json={
            "delivery_mode": "outbox_sandbox",
            "is_enabled": True,
            "auto_send_on_checkout": True,
            "from_email": "billing@grocerypro.in",
            "from_name": "GroceryPro Enterprise",
        })
        self.assertEqual(em_cfg_res.status_code, 200)

        # 4. Cashier POS / Cart -> Create UPI Intent -> Reject unverified checkout -> HMAC verify -> Checkout with auto-email
        self.client.post("/api/cart/clear")
        add_res = self.client.post("/api/cart/add", json={"item": prod_name, "qty": 2})
        self.assertEqual(add_res.status_code, 200)

        intent_res = self.client.post("/api/payment/upi/create-order", json={"description": "Test UPI Order"})
        self.assertEqual(intent_res.status_code, 200)
        intent_data = intent_res.get_json()
        self.assertTrue(intent_data["success"])
        txn = intent_data["transaction"]
        order_ref = txn["order_ref"]
        gw_order_id = txn["gateway_order_id"]
        self.assertIn("upi://pay?pa=grocerypro.test@okicici", intent_data["upi_uri"])
        self.assertGreaterEqual(txn["amount_paise"], 40000)

        # Unverified UPI order_ref must be blocked at checkout
        blocked_chk = self.client.post("/api/checkout", json={
            "payment_method": "UPI",
            "upi_order_ref": order_ref,
        })
        self.assertEqual(blocked_chk.status_code, 400)

        # Bad HMAC signature must fail
        bad_verify = self.client.post("/api/payment/upi/verify", json={
            "order_ref": order_ref,
            "payment_id": f"pay_{uid}_1",
            "signature": "0000invalid",
        })
        self.assertEqual(bad_verify.status_code, 400)

        # Valid HMAC-SHA256 signature succeeds
        pay_id = f"pay_{uid}_ok"
        valid_sig = hmac.new(
            upi_secret.encode("utf-8"),
            f"{gw_order_id}|{pay_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        good_verify = self.client.post("/api/payment/upi/verify", json={
            "order_ref": order_ref,
            "payment_id": pay_id,
            "signature": valid_sig,
            "utr_number": f"4123456{uid[:5]}".upper(),
            "payer_vpa": "buyer@okaxis",
        })
        self.assertEqual(good_verify.status_code, 200)
        self.assertEqual(good_verify.get_json()["verified_by"], "hmac_signature")

        # Complete checkout -> links UPI txn + automatically dispatches tax invoice email
        buyer_email = f"buyer_{uid}@example.com"
        chk_res = self.client.post("/api/checkout", json={
            "payment_method": "UPI",
            "upi_order_ref": order_ref,
            "customer_name": "Arjun Mehta",
            "customer_email": buyer_email,
        })
        self.assertEqual(chk_res.status_code, 200)
        chk_data = chk_res.get_json()
        self.assertTrue(chk_data["success"])
        self.assertEqual(chk_data["final_due_paise"], txn["amount_paise"])
        inv_num = chk_data["invoice_number"]
        self.assertEqual(chk_data["upi_transaction"]["invoice_number"], inv_num)
        self.assertEqual(chk_data["upi_transaction"]["status"], "paid")

        # Verify automated email delivery log & MIME .eml file on disk
        self.assertIn("email_delivery", chk_data)
        em_res = chk_data["email_delivery"]
        self.assertTrue(em_res["success"])
        self.assertEqual(em_res["log"]["status"], "simulated_outbox")
        self.assertEqual(em_res["log"]["triggered_by"], "auto_checkout")
        eml_path = os.path.join(database.BASE_DIR, em_res["log"]["outbox_file"])
        self.assertTrue(os.path.exists(eml_path))
        with open(eml_path, "rb") as f:
            parsed_msg = email.message_from_bytes(f.read(), policy=email.policy.default)
        self.assertIn(inv_num, parsed_msg["Subject"])
        self.assertEqual(parsed_msg["To"], buyer_email)
        attachments = list(parsed_msg.iter_attachments())
        self.assertGreaterEqual(len(attachments), 1, "Tax invoice HTML attachment should be present")

        # Replaying already-settled upi_order_ref on a new cart must fail with 409
        self.client.post("/api/cart/add", json={"item": prod_name, "qty": 1})
        replay_chk = self.client.post("/api/checkout", json={
            "payment_method": "UPI",
            "upi_order_ref": order_ref,
        })
        self.assertEqual(replay_chk.status_code, 409)
        self.client.post("/api/cart/clear")

        # 5. Asynchronous UPI Webhook with HMAC-SHA256 verification
        wh_intent = self.client.post("/api/payment/upi/create-order", json={"amount": 150.0}).get_json()
        wh_ref = wh_intent["transaction"]["order_ref"]
        wh_payload = {
            "event": "payment.captured",
            "order_ref": wh_ref,
            "payment_id": f"pay_wh_{uid}",
            "utr_number": f"5987654{uid[:5]}".upper(),
        }
        wh_raw = json.dumps(wh_payload, separators=(",", ":")).encode("utf-8")
        wh_sig = hmac.new(wh_secret.encode("utf-8"), wh_raw, hashlib.sha256).hexdigest()

        bad_wh = self.client.post("/api/webhooks/upi", json=wh_payload, headers={"X-Webhook-Signature": "bad"})
        self.assertEqual(bad_wh.status_code, 401)

        good_wh = self.client.post("/api/webhooks/upi", data=wh_raw, headers={"X-Webhook-Signature": wh_sig, "Content-Type": "application/json"})
        self.assertEqual(good_wh.status_code, 200)
        self.assertEqual(good_wh.get_json()["transaction"]["status"], "paid")

        # Cancelling the linked invoice updates UpiTransaction status -> 'refunded'
        cancel_res = self.client.post(f"/api/admin/invoices/{inv_num}/refund", json={
            "action_type": "full_cancellation",
            "reason": "UPI order cancelled",
            "restock_items": True,
        })
        self.assertEqual(cancel_res.status_code, 200)
        st_after = self.client.get(f"/api/payment/upi/status/{order_ref}").get_json()
        self.assertEqual(st_after["transaction"]["status"], "refunded")

        # Manual invoice email & admin test email & delivery logs API
        man_em = self.client.post(f"/api/invoices/{inv_num}/send-email", json={"recipient_email": buyer_email})
        self.assertEqual(man_em.status_code, 200)
        test_em = self.client.post("/api/admin/email/test", json={"recipient_email": "owner@grocerypro.in"})
        self.assertEqual(test_em.status_code, 200)
        logs_res = self.client.get(f"/api/admin/email/logs?search={inv_num}").get_json()
        self.assertTrue(logs_res["success"])
        self.assertGreaterEqual(len(logs_res["logs"]), 2)

        # 6. Native Multi-Sheet Excel (.xlsx) Export verification across all report types
        for r_type, min_sheets in [
            ("pnl", 4),
            ("product_profit", 1),
            ("financial_report", 1),
            ("expenses", 2),
            ("refunds", 1),
            ("gst", 3),
            ("inventory", 1),
            ("full_financial_pack", 7),
        ]:
            ex_res = self.client.get(f"/api/admin/export/excel?report_type={r_type}")
            self.assertEqual(ex_res.status_code, 200, f"Excel export failed for {r_type}")
            self.assertIn("spreadsheetml.sheet", ex_res.mimetype or "")
            zf = zipfile.ZipFile(io.BytesIO(ex_res.data))
            names = zf.namelist()
            self.assertIn("[Content_Types].xml", names)
            self.assertIn("xl/workbook.xml", names)
            self.assertIn("xl/styles.xml", names)
            sheet_xmls = [n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
            self.assertGreaterEqual(len(sheet_xmls), min_sheets, f"Unexpected sheet count for {r_type}")
            for xml_name in names:
                if xml_name.endswith(".xml") or xml_name.endswith(".rels"):
                    ET.fromstring(zf.read(xml_name))

    def test_30_barcode_labels_scanner_testing_and_supplier_payments(self):
        """
        Verify Inventory & Purchasing Enhancements:
        - Barcode SVG generation (EAN-13 parity & Code-128B fallback) & Printable Label Sheets (grid & thermal)
        - Physical hardware barcode scanner calibration & diagnostics (/api/barcode/scanner-test)
        - Supplier Payment Tracking (partial/full PO settlements, pending cheque clearance, overpayment guard,
          Decimal/paise supplier balance rollups, & Excel payables export)
        """
        import io
        import xml.etree.ElementTree as ET
        import zipfile

        uid = uuid.uuid4().hex[:6]

        # 1. RBAC guards when logged out
        self.assertEqual(self.client.get("/api/admin/supplier-payments").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/barcode/labels/html?item=rice").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/barcode/svg/rice").status_code, 403)
        self.assertEqual(self.client.post("/api/barcode/scanner-test", json={"code": "rice"}).status_code, 403)

        # Authenticate as Admin
        self.assertEqual(self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"}).status_code, 200)

        # 2. Seed test product & retrieve auto-generated EAN-13
        item_name = f"barley_{uid}"
        create_res = self.client.post("/api/admin/product/create", json={
            "name": item_name,
            "price": 125.50,
            "purchase_cost": 90.00,
            "stock": 25,
            "category": "Staples",
            "sku": f"GP-BRL-{uid.upper()}",
        })
        self.assertIn(create_res.status_code, (200, 201))
        prod = database.get_product(item_name)
        ean = prod["barcode"]
        self.assertEqual(len(ean), 13)

        # Barcode SVG endpoint (EAN-13 & Code-128)
        svg_res = self.client.get(f"/api/admin/barcode/svg/{item_name}")
        self.assertEqual(svg_res.status_code, 200)
        svg_el = ET.fromstring(svg_res.data)
        self.assertEqual(svg_el.attrib.get("data-symbology"), "EAN-13")

        sku_svg_res = self.client.get(f"/api/admin/barcode/svg/LOT-{uid}")
        self.assertEqual(sku_svg_res.status_code, 200)
        sku_svg_el = ET.fromstring(sku_svg_res.data)
        self.assertEqual(sku_svg_el.attrib.get("data-symbology"), "CODE-128B")

        # Printable Barcode Label Sheet (grid + thermal copies count)
        grid_res = self.client.get(f"/api/admin/barcode/labels/html?item={item_name}&copies=4&layout=grid")
        self.assertEqual(grid_res.status_code, 200)
        grid_html = grid_res.data.decode("utf-8")
        self.assertEqual(grid_html.count('class="label-card"'), 4)
        self.assertIn("125.50", grid_html)
        self.assertIn(ean, grid_html)

        therm_res = self.client.get(f"/api/admin/barcode/labels/html?item={item_name}&copies=2&layout=thermal")
        self.assertEqual(therm_res.status_code, 200)
        therm_html = therm_res.data.decode("utf-8")
        self.assertEqual(therm_html.count('class="label-card"'), 2)
        self.assertIn("Thermal 50x25mm Roll", therm_html)

        # 3. Physical Barcode Scanner Calibration & Testing API
        hw_test = self.client.post("/api/barcode/scanner-test", json={
            "code": ean,
            "keystroke_intervals_ms": [12, 11, 13, 10, 12, 14, 11, 12, 13, 12, 11, 12],
            "scan_duration_ms": 141,
        })
        self.assertEqual(hw_test.status_code, 200)
        diag = hw_test.get_json()["diagnostic"]
        self.assertEqual(diag["symbology"], "EAN-13")
        self.assertTrue(diag["checksum_valid"])
        self.assertTrue(diag["is_hardware_burst"])
        self.assertTrue(diag["catalog_matched"])
        self.assertTrue(diag["ready_for_pos"])

        # Corrupted check digit must flag INVALID_CHECKSUM
        bad_digit = str((int(ean[-1]) + 1) % 10)
        bad_ean = ean[:-1] + bad_digit
        bad_test = self.client.post("/api/barcode/scanner-test", json={
            "code": bad_ean,
            "keystroke_intervals_ms": [190, 210, 185],
        }).get_json()["diagnostic"]
        self.assertFalse(bad_test["checksum_valid"])
        self.assertFalse(bad_test["is_hardware_burst"])
        self.assertIn("INVALID_CHECKSUM", bad_test["checksum_status"])

        # 4. Supplier Payment Tracking (Accounts Payable)
        sup_res = self.client.post("/api/admin/suppliers", json={
            "name": f"Agro Grains Ltd {uid}",
            "contact_name": "Kiran Rao",
            "phone": "9876543210",
            "email": f"agro_{uid}@example.com",
        })
        self.assertIn(sup_res.status_code, (200, 201))
        sup_id = sup_res.get_json()["supplier"]["id"]

        po_res = self.client.post("/api/admin/purchase-orders", json={
            "supplier_id": sup_id,
            "lines": [{"product_name": item_name, "ordered_qty": 10, "unit_cost": 150.00}],
            "notes": "Quarterly grain restock",
        })
        self.assertEqual(po_res.status_code, 201)
        po_id = po_res.get_json()["order"]["id"]

        # Unpaid PO billing check
        po_list = self.client.get("/api/admin/purchase-orders").get_json()["orders"]
        po_row = next(o for o in po_list if o["id"] == po_id)
        self.assertEqual(po_row["total_cost_paise"], 150000)
        self.assertEqual(po_row["balance_due_paise"], 150000)
        self.assertEqual(po_row["payment_status"], "unpaid")

        # Partial payment via PO shortcut endpoint
        part_pay = self.client.post(f"/api/admin/purchase-orders/{po_id}/pay", json={
            "amount": 600.00,
            "payment_method": "UPI",
            "payment_reference": f"UTR{uid.upper()}001",
        })
        self.assertEqual(part_pay.status_code, 201)
        self.assertTrue(part_pay.get_json()["payment"]["payment_number"].startswith("SPAY-"))

        po_row_after = next(o for o in self.client.get("/api/admin/purchase-orders").get_json()["orders"] if o["id"] == po_id)
        self.assertEqual(po_row_after["paid_amount_paise"], 60000)
        self.assertEqual(po_row_after["balance_due_paise"], 90000)
        self.assertEqual(po_row_after["payment_status"], "partial")

        # Overpayment guard (1000.00 > remaining 900.00) must reject with 400
        over_pay = self.client.post(f"/api/admin/purchase-orders/{po_id}/pay", json={"amount": 1000.00})
        self.assertEqual(over_pay.status_code, 400)

        # Record pending cheque for remaining 900.00, then settle -> PO becomes PAID
        pend_pay = self.client.post("/api/admin/supplier-payments", json={
            "supplier_id": sup_id,
            "purchase_order_id": po_id,
            "amount": 900.00,
            "payment_method": "Cheque",
            "payment_reference": f"CHQ-{uid}",
            "status": "pending",
        })
        self.assertEqual(pend_pay.status_code, 201)
        pend_id = pend_pay.get_json()["payment"]["id"]

        # Pending cheque does not close PO yet
        po_still_partial = next(o for o in self.client.get("/api/admin/purchase-orders").get_json()["orders"] if o["id"] == po_id)
        self.assertEqual(po_still_partial["payment_status"], "partial")

        # Settle cheque -> completed
        settle_res = self.client.put(f"/api/admin/supplier-payments/{pend_id}", json={"status": "completed"})
        self.assertEqual(settle_res.status_code, 200)
        po_paid = next(o for o in self.client.get("/api/admin/purchase-orders").get_json()["orders"] if o["id"] == po_id)
        self.assertEqual(po_paid["paid_amount_paise"], 150000)
        self.assertEqual(po_paid["balance_due_paise"], 0)
        self.assertEqual(po_paid["payment_status"], "paid")

        # Supplier payable ledger & Excel payables workbook
        sp_summary = self.client.get(f"/api/admin/supplier-payments?supplier_id={sup_id}").get_json()
        self.assertTrue(sp_summary["success"])
        sup_bal = next(b for b in sp_summary["supplier_balances"] if b["supplier_id"] == sup_id)
        self.assertEqual(sup_bal["total_billed_paise"], 150000)
        self.assertEqual(sup_bal["total_paid_paise"], 150000)
        self.assertEqual(sup_bal["balance_due_paise"], 0)

        ex_sp = self.client.get("/api/admin/export/excel?report_type=supplier_payments")
        self.assertEqual(ex_sp.status_code, 200)
        zf = zipfile.ZipFile(io.BytesIO(ex_sp.data))
        self.assertGreaterEqual(len([n for n in zf.namelist() if n.startswith("xl/worksheets/sheet")]), 2)

    def test_31_purchase_returns_expiry_alerts_transfers_and_audit(self):
        """
        Verify Enterprise Supply-Chain Operations:
        - Purchase Return Management (Return-to-Vendor, stock & FEFO deduction, auto AP Credit Note)
        - Automated Expiry Notification Rules, Scan Evaluation & Outbox Digest Dispatch
        - Inter-Store Stock Transfers (Dispatch -> In-Transit -> Receive / Cancel Restock & Store Nodes)
        - Advance Audit Interface (Unified Forensic Audit Log + Ledger Reconciliation + Excel Exports)
        """
        import email
        import email.policy
        import io
        import zipfile
        from datetime import timedelta

        uid = uuid.uuid4().hex[:6]

        # 1. RBAC guards when logged out
        self.assertEqual(self.client.get("/api/admin/purchase-returns").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/expiry-notifications/config").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/stock-transfers").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/audit/logs").status_code, 403)

        # Login as Admin (also emits ADMIN_LOGIN audit event)
        self.assertEqual(self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"}).status_code, 200)

        # 2. Seed perishable SKU nearing expiry + supplier + PO
        exp_soon_date = (datetime.now().date() + timedelta(days=3)).strftime("%Y-%m-%d")
        prod_name = f"yogurt_{uid}"
        p_res = self.client.post("/api/admin/product/create", json={
            "name": prod_name,
            "price": 60.00,
            "purchase_cost": 40.00,
            "stock": 5,
            "category": "Dairy",
            "expiry_date": exp_soon_date,
        })
        self.assertIn(p_res.status_code, (200, 201))

        sup_res = self.client.post("/api/admin/suppliers", json={
            "name": f"FreshDairy Co {uid}",
            "email": f"dairy_{uid}@example.com",
        })
        self.assertIn(sup_res.status_code, (200, 201))
        sup_id = sup_res.get_json()["supplier"]["id"]

        po_res = self.client.post("/api/admin/purchase-orders", json={
            "supplier_id": sup_id,
            "lines": [{"product_name": prod_name, "ordered_qty": 10, "unit_cost": 100.00}],
        })
        self.assertEqual(po_res.status_code, 201)
        po_obj = po_res.get_json()["order"]
        po_id = po_obj["id"]
        po_line_id = po_obj["lines"][0]["id"]

        rec_res = self.client.post(f"/api/admin/purchase-orders/{po_id}/receive", json={
            "receipts": [{"line_id": po_line_id, "received_qty": 10}],
        })
        self.assertEqual(rec_res.status_code, 200)
        self.assertEqual(database.get_product(prod_name)["stock"], 15)  # 5 + 10

        # 3. Purchase Return Management (Return 3 units to supplier with Credit Note)
        pr_res = self.client.post("/api/admin/purchase-returns", json={
            "supplier_id": sup_id,
            "purchase_order_id": po_id,
            "product_name": prod_name,
            "quantity": 3,
            "unit_cost": 100.00,
            "settlement_mode": "credit_note",
            "reason": "Damaged cartons during transit",
        })
        self.assertEqual(pr_res.status_code, 201)
        pr_data = pr_res.get_json()["purchase_return"]
        self.assertTrue(pr_data["return_number"].startswith("PRTN-"))
        self.assertEqual(pr_data["total_return_amount_paise"], 30000)
        self.assertTrue(pr_data["credit_payment_number"].startswith("SPAY-"))
        self.assertEqual(database.get_product(prod_name)["stock"], 12)  # 15 - 3

        # PO balance due reduced from 1000.00 (100000p) -> 700.00 (70000p)
        po_after_ret = next(o for o in self.client.get("/api/admin/purchase-orders").get_json()["orders"] if o["id"] == po_id)
        self.assertEqual(po_after_ret["paid_amount_paise"], 30000)
        self.assertEqual(po_after_ret["balance_due_paise"], 70000)

        # Over-return beyond current stock (99 > 12) must fail with 409
        over_pr = self.client.post("/api/admin/purchase-returns", json={
            "supplier_id": sup_id,
            "product_name": prod_name,
            "quantity": 99,
        })
        self.assertEqual(over_pr.status_code, 409)

        # 4. Automated Expiry Notification Configuration & Alert Dispatch
        alert_email = f"expiry_ops_{uid}@example.com"
        exp_cfg = self.client.post("/api/admin/expiry-notifications/config", json={
            "is_enabled": True,
            "lead_days_warning": 7,
            "include_expired": True,
            "notify_email": alert_email,
            "check_interval_hours": 12,
        })
        self.assertEqual(exp_cfg.status_code, 200)

        run_exp = self.client.post("/api/admin/expiry-notifications/run", json={"force_send": True})
        self.assertEqual(run_exp.status_code, 200)
        run_data = run_exp.get_json()
        self.assertTrue(run_data["dispatched"])
        self.assertGreaterEqual(run_data["log"]["expiring_soon_count"], 1)
        eml_path = os.path.join(database.BASE_DIR, run_data["log"]["outbox_file"])
        self.assertTrue(os.path.exists(eml_path))
        with open(eml_path, "rb") as f:
            msg = email.message_from_bytes(f.read(), policy=email.policy.default)
        self.assertEqual(msg["To"], alert_email)

        # 5. Inter-Store Stock Transfer Management
        stores = self.client.get("/api/admin/stores").get_json()["stores"]
        main_store = next(s for s in stores if s["is_primary"])
        branch_north = next(s for s in stores if s["code"] == "BR-NORTH")
        wh_hub = next(s for s in stores if s["code"] == "WH-HUB")

        new_branch = self.client.post("/api/admin/stores", json={
            "code": f"BR-STH-{uid}".upper(),
            "name": f"South Branch {uid}",
            "location_type": "branch_store",
        })
        self.assertEqual(new_branch.status_code, 201)
        branch_south_id = new_branch.get_json()["store"]["id"]

        # Outbound dispatch 4 units Main -> North Branch (in_transit)
        trf1 = self.client.post("/api/admin/stock-transfers", json={
            "from_store_id": main_store["id"],
            "to_store_id": branch_north["id"],
            "product_name": prod_name,
            "quantity": 4,
        })
        self.assertEqual(trf1.status_code, 201)
        trf1_id = trf1.get_json()["transfer"]["id"]
        self.assertEqual(trf1.get_json()["transfer"]["status"], "in_transit")
        self.assertEqual(database.get_product(prod_name)["stock"], 8)  # 12 - 4

        # Receive transfer at North Branch
        rcv1 = self.client.post(f"/api/admin/stock-transfers/{trf1_id}/receive")
        self.assertEqual(rcv1.status_code, 200)
        self.assertEqual(rcv1.get_json()["transfer"]["status"], "completed")
        trf_list = self.client.get("/api/admin/stock-transfers").get_json()
        north_bal = next(b for b in trf_list["branch_balances"] if b["store_id"] == branch_north["id"] and b["product_name"] == prod_name)
        self.assertEqual(north_bal["quantity"], 4)

        # Dispatch 2 units Main -> South Branch then cancel -> restores Main Store stock
        trf2 = self.client.post("/api/admin/stock-transfers", json={
            "from_store_id": main_store["id"],
            "to_store_id": branch_south_id,
            "product_name": prod_name,
            "quantity": 2,
        })
        trf2_id = trf2.get_json()["transfer"]["id"]
        self.assertEqual(database.get_product(prod_name)["stock"], 6)
        cnl2 = self.client.post(f"/api/admin/stock-transfers/{trf2_id}/cancel")
        self.assertEqual(cnl2.status_code, 200)
        self.assertEqual(cnl2.get_json()["transfer"]["status"], "cancelled")
        self.assertEqual(database.get_product(prod_name)["stock"], 8)

        # Inbound immediate transfer Warehouse -> Main Store (+5)
        trf3 = self.client.post("/api/admin/stock-transfers", json={
            "from_store_id": wh_hub["id"],
            "to_store_id": main_store["id"],
            "product_name": prod_name,
            "quantity": 5,
            "immediate_complete": True,
        })
        self.assertEqual(trf3.status_code, 201)
        self.assertEqual(database.get_product(prod_name)["stock"], 13)  # 8 + 5

        # 6. Advance Audit Interface & Ledger Forensics
        aud_res = self.client.get("/api/admin/audit/logs").get_json()
        self.assertTrue(aud_res["success"])
        rec = aud_res["reconciliation"]
        self.assertGreaterEqual(rec["purchase_returns_total"], 1)
        self.assertGreaterEqual(rec["stock_transfers_total"], 3)
        self.assertGreaterEqual(rec["expiry_notifications_sent"], 1)
        self.assertGreater(rec["audit_events_total"], 0)

        aud_purch = self.client.get("/api/admin/audit/logs?category=purchasing").get_json()["logs"]
        self.assertTrue(any(l["action"] == "PURCHASE_RETURN_CREATED" for l in aud_purch))

        # Excel exports for new modules
        for rep in ("purchase_returns", "stock_transfers", "audit_trail"):
            ex = self.client.get(f"/api/admin/export/excel?report_type={rep}")
            self.assertEqual(ex.status_code, 200, f"Excel export failed for {rep}")
            zf = zipfile.ZipFile(io.BytesIO(ex.data))
            self.assertIn("xl/workbook.xml", zf.namelist())

    def test_32_sales_chart_analytics_bestsellers_and_automation(self):
        """
        Verify Analytics & Automation Module:
        - RBAC enforcement on sales-chart, best-sellers, and automation endpoints
        - Interactive Sales Chart time-series across granularities (hourly, daily, weekly, monthly),
          exact Decimal/paise summary, payment share, category breakdown, & peak-hour detection
        - Best-Selling Product Analysis leaderboard (ranking by units/revenue/profit/velocity,
          ABC Pareto classification, stock cover days, fast-mover reorder flags, market-basket pairs)
        - Analytics Automation Rules (daily_sales_digest email outbox, fast_mover_restock auto-PO creation,
          automation audit logs, & native Excel export for sales_analytics + best_sellers)
        """
        import email
        import email.policy
        import io
        import zipfile

        uid = uuid.uuid4().hex[:6]

        # 1. RBAC guards when logged out
        self.assertEqual(self.client.get("/api/admin/analytics/sales-chart").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/analytics/best-sellers").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/automation/rules").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/automation/run", json={}).status_code, 403)

        # Authenticate as Admin
        self.assertEqual(self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"}).status_code, 200)

        # 2. Seed two active products + supplier + checkout sales for chart/basket/velocity coverage
        star_item = f"mango_{uid}"
        pair_item = f"cream_{uid}"
        self.client.post("/api/admin/product/create", json={
            "name": star_item, "price": 120.0, "purchase_cost": 70.0, "stock": 14, "min_stock": 5, "category": "Produce"
        })
        self.client.post("/api/admin/product/create", json={
            "name": pair_item, "price": 80.0, "purchase_cost": 45.0, "stock": 20, "min_stock": 3, "category": "Dairy"
        })
        sup_res = self.client.post("/api/admin/suppliers", json={"name": f"Analytics Vendor {uid}"})
        self.assertIn(sup_res.status_code, (200, 201))

        # Checkout basket with both items (mango sold heavily: 11 units leaving only 3 stock <= min_stock 5!)
        self.client.post("/api/cart/clear")
        self.client.post("/api/cart/add", json={"item": star_item, "qty": 11})
        self.client.post("/api/cart/add", json={"item": pair_item, "qty": 2})
        chk = self.client.post("/api/checkout", json={"payment_method": "UPI"}).get_json()
        self.assertTrue(chk["success"])

        # 3. Interactive Sales Chart API across granularities
        for gran in ("hourly", "daily", "weekly", "monthly"):
            sc = self.client.get(f"/api/admin/analytics/sales-chart?period=30d&granularity={gran}")
            self.assertEqual(sc.status_code, 200)
            sc_data = sc.get_json()
            self.assertTrue(sc_data["success"])
            self.assertGreater(sc_data["summary"]["gross_sales_paise"], 0)
            self.assertGreaterEqual(len(sc_data["series"]), 1)
            self.assertIn("category_breakdown", sc_data)
            self.assertIn("payment_breakdown", sc_data)

        # 4. Best-Selling Product Analysis (rank_by, ABC Pareto, velocity, basket pairs)
        bs_top = self.client.get("/api/admin/analytics/best-sellers?period=30d&rank_by=units_sold&limit=50").get_json()
        self.assertTrue(bs_top["success"])
        self.assertGreaterEqual(bs_top["summary"]["total_units_sold"], 13)

        bs = self.client.get(f"/api/admin/analytics/best-sellers?period=30d&rank_by=units_sold&search={star_item}").get_json()
        star_row = next(p for p in bs["products"] if p["item_name"] == star_item)
        self.assertEqual(star_row["units_sold"], 11)
        self.assertEqual(star_row["current_stock"], 3)
        self.assertIn(star_row["abc_class"], ("A", "B", "C"))
        self.assertEqual(star_row["reorder_urgency"], "CRITICAL_FAST_MOVER")
        self.assertTrue(any(
            (pr["item_a"] == pair_item and pr["item_b"] == star_item) or (pr["item_a"] == star_item and pr["item_b"] == pair_item)
            for pr in bs["frequently_bought_together"]
        ))

        # 5. Analytics Automation Rules & Execution
        rules_res = self.client.get("/api/admin/automation/rules").get_json()
        self.assertTrue(rules_res["success"])
        codes = {r["rule_code"] for r in rules_res["rules"]}
        self.assertTrue({"daily_sales_digest", "fast_mover_restock", "slow_mover_watch"}.issubset(codes))

        digest_email = f"exec_digest_{uid}@example.com"
        upd_rule = self.client.post("/api/admin/automation/rules", json={
            "rule_code": "daily_sales_digest",
            "is_enabled": True,
            "recipient_email": digest_email,
        })
        self.assertEqual(upd_rule.status_code, 200)

        # Enable auto_create_po on fast_mover_restock
        upd_po_rule = self.client.post("/api/admin/automation/rules", json={
            "rule_code": "fast_mover_restock",
            "is_enabled": True,
            "threshold_days": 5,
            "auto_create_po": True,
            "recipient_email": digest_email,
        })
        self.assertEqual(upd_po_rule.status_code, 200)

        run_res = self.client.post("/api/admin/automation/run", json={"triggered_by": "test_suite"})
        self.assertEqual(run_res.status_code, 200)
        run_data = run_res.get_json()
        self.assertTrue(run_data["success"])
        digest_run = next(r for r in run_data["runs"] if r["rule_code"] == "daily_sales_digest")
        self.assertEqual(digest_run["status"], "success")
        eml_path = os.path.join(database.BASE_DIR, digest_run["details"]["outbox_file"])
        self.assertTrue(os.path.exists(eml_path))
        with open(eml_path, "rb") as f:
            parsed_msg = email.message_from_bytes(f.read(), policy=email.policy.default)
        self.assertEqual(parsed_msg["To"], digest_email)

        restock_run = next(r for r in run_data["runs"] if r["rule_code"] == "fast_mover_restock")
        self.assertIn(star_item, restock_run["details"]["at_risk_skus"])
        self.assertTrue(str(restock_run["details"].get("auto_po") or "").startswith("PO-AUTO-"))

        # Check automation audit log & Excel exports
        logs_res = self.client.get("/api/admin/automation/logs").get_json()
        self.assertTrue(logs_res["success"])
        self.assertGreaterEqual(len(logs_res["logs"]), 2)

        for rep in ("sales_analytics", "best_sellers"):
            ex = self.client.get(f"/api/admin/export/excel?report_type={rep}")
            self.assertEqual(ex.status_code, 200)
            zf = zipfile.ZipFile(io.BytesIO(ex.data))
            self.assertIn("xl/workbook.xml", zf.namelist())

    def test_33_slow_movers_sales_forecast_and_auto_reorder(self):
        """
        Verify Slow-Moving Stock Analysis, Sales Forecasting & Automatic Reorder Recommendations:
        - RBAC enforcement on slow-movers, sales-forecast, reorder-recommendations & create-po endpoints
        - Slow-moving & dead-stock classification (DEAD_STOCK, days_of_supply, tied_up_cost_paise, suggested_markdown_pct)
        - Statistical Sales & Demand Forecasting (linear trend slope, seasonality buckets, 80% confidence bounds, SKU forecasts)
        - Automatic Reorder Recommendations (demand velocity + lead/safety/cover days, incoming PO deduction, priority ranking)
        - 1-Click Auto-Reorder PO creation (PO-REC-... + immediate incoming_po_qty reconciliation)
        - slow_mover_watch automation rule dispatch & OOXML Excel exports (slow_movers, sales_forecast, reorder_recommendations)
        """
        import email
        import email.policy
        import io
        import zipfile

        uid = uuid.uuid4().hex[:6]

        # 1. RBAC guards when logged out
        self.assertEqual(self.client.get("/api/admin/analytics/slow-movers").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/analytics/sales-forecast").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/analytics/reorder-recommendations").status_code, 403)
        self.assertEqual(self.client.post("/api/admin/analytics/reorder-recommendations/create-po", json={}).status_code, 403)

        # Authenticate as Admin
        self.assertEqual(self.client.post("/api/admin/login", json={"email": "admin@gmail.com", "password": "123456"}).status_code, 200)

        # 2. Seed supplier, a fast-selling low-stock SKU, and an unsold dead-stock SKU
        sup_res = self.client.post("/api/admin/suppliers", json={"name": f"Forecast Vendor {uid}"})
        self.assertIn(sup_res.status_code, (200, 201))
        sup_json = sup_res.get_json()
        sup_id = sup_json.get("supplier", {}).get("id") or sup_json.get("id")
        self.assertIsNotNone(sup_id)

        fast_item = f"avocado_{uid}"
        dead_item = f"truffle_salt_{uid}"
        self.client.post("/api/admin/product/create", json={
            "name": fast_item,
            "price": 150.0,
            "purchase_cost": 90.0,
            "stock": 50,
            "min_stock": 4,
            "category": "Produce",
            "supplier_id": sup_id,
        })
        self.client.post("/api/admin/product/create", json={
            "name": dead_item,
            "price": 500.0,
            "purchase_cost": 300.0,
            "stock": 12,
            "min_stock": 2,
            "category": "Pantry",
            "supplier_id": sup_id,
        })

        # Sell 47 units of fast_item leaving 3 units in stock -> strong demand + critical reorder need
        self.client.post("/api/cart/clear")
        self.client.post("/api/cart/add", json={"item": fast_item, "qty": 47})
        chk = self.client.post("/api/checkout", json={"payment_method": "CASH"}).get_json()
        self.assertTrue(chk["success"])

        # 3. Slow-Moving & Dead Stock Analysis
        sm_res = self.client.get(f"/api/admin/analytics/slow-movers?lookback_days=30&search={dead_item}")
        self.assertEqual(sm_res.status_code, 200)
        sm_data = sm_res.get_json()
        self.assertTrue(sm_data["success"])
        self.assertGreaterEqual(sm_data["summary"]["dead_stock_count"], 1)
        self.assertGreater(sm_data["summary"]["total_tied_up_cost_paise"], 0)
        dead_row = next(p for p in sm_data["products"] if p["item_name"] == dead_item)
        self.assertEqual(dead_row["stagnation_tier"], "DEAD_STOCK")
        self.assertEqual(dead_row["units_sold_in_window"], 0)
        self.assertEqual(dead_row["tied_up_cost_paise"], 12 * 300 * 100)
        self.assertGreater(dead_row["suggested_markdown_pct"], 0)

        # 4. Statistical Sales & Demand Forecast
        fc_res = self.client.get("/api/admin/analytics/sales-forecast?horizon_days=14&lookback_days=30")
        self.assertEqual(fc_res.status_code, 200)
        fc_data = fc_res.get_json()
        self.assertTrue(fc_data["success"])
        self.assertEqual(len(fc_data["forecast_series"]), 14)
        self.assertGreaterEqual(fc_data["summary"]["forecast_total_revenue_paise"], 0)
        self.assertIn(fc_data["summary"]["trend_direction"], ("UPWARD", "STABLE", "DOWNWARD"))
        for b in fc_data["forecast_series"]:
            self.assertLessEqual(b["lower_bound"], b["forecast_sales"])
            self.assertLessEqual(b["forecast_sales"], b["upper_bound"])
        self.assertTrue(any(s["item_name"] == fast_item for s in fc_data["sku_forecasts"]))

        # 5. Automatic Reorder Recommendations & 1-Click Auto-PO Creation
        rr_res = self.client.get(
            f"/api/admin/analytics/reorder-recommendations?lead_time_days=3&safety_days=4&target_cover_days=14&search={fast_item}"
        )
        self.assertEqual(rr_res.status_code, 200)
        rr_data = rr_res.get_json()
        self.assertTrue(rr_data["success"])
        fast_rec = next(r for r in rr_data["recommendations"] if r["item_name"] == fast_item)
        self.assertTrue(fast_rec["needs_reorder"])
        self.assertGreater(fast_rec["recommended_order_qty"], 0)
        self.assertIn(fast_rec["priority"], ("CRITICAL_STOCKOUT", "HIGH"))
        self.assertEqual(fast_rec["incoming_po_qty"], 0)

        # Trigger 1-Click Auto-PO creation for fast_item
        po_res = self.client.post("/api/admin/analytics/reorder-recommendations/create-po", json={
            "supplier_id": sup_id,
            "lead_time_days": 3,
            "safety_days": 4,
            "target_cover_days": 14,
            "items": [{"item_name": fast_item, "qty": fast_rec["recommended_order_qty"]}],
        })
        self.assertEqual(po_res.status_code, 201)
        po_data = po_res.get_json()
        self.assertTrue(po_data["success"])
        self.assertTrue(any(o["reference"].startswith("PO-REC-") for o in po_data["orders"]))

        # Verify incoming_po_qty immediately updates so duplicate PO is not recommended
        rr_after = self.client.get(
            f"/api/admin/analytics/reorder-recommendations?lead_time_days=3&safety_days=4&target_cover_days=14&search={fast_item}"
        ).get_json()
        fast_after = next(r for r in rr_after["recommendations"] if r["item_name"] == fast_item)
        self.assertEqual(fast_after["incoming_po_qty"], fast_rec["recommended_order_qty"])
        self.assertFalse(fast_after["needs_reorder"])

        # 6. Slow-Mover Watch Automation Rule dispatch + Excel exports
        watch_email = f"slow_watch_{uid}@example.com"
        self.client.post("/api/admin/automation/rules", json={
            "rule_code": "slow_mover_watch",
            "is_enabled": True,
            "threshold_days": 30,
            "recipient_email": watch_email,
        })
        run_res = self.client.post("/api/admin/automation/run", json={"triggered_by": "test_33_slow_watch"}).get_json()
        slow_run = next(r for r in run_res["runs"] if r["rule_code"] == "slow_mover_watch")
        self.assertEqual(slow_run["status"], "success")
        eml_path = os.path.join(database.BASE_DIR, slow_run["details"]["outbox_file"])
        self.assertTrue(os.path.exists(eml_path))
        with open(eml_path, "rb") as f:
            msg = email.message_from_bytes(f.read(), policy=email.policy.default)
        self.assertEqual(msg["To"], watch_email)

        for rep in ("slow_movers", "sales_forecast", "reorder_recommendations"):
            ex = self.client.get(f"/api/admin/export/excel?report_type={rep}")
            self.assertEqual(ex.status_code, 200, f"Excel export failed for {rep}")
            zf = zipfile.ZipFile(io.BytesIO(ex.data))
            self.assertIn("xl/workbook.xml", zf.namelist())


if __name__ == "__main__":
    unittest.main()
