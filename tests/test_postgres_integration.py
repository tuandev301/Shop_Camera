"""Kiểm thử tích hợp trực tiếp trên PostgreSQL thật (chạy trong CI hoặc khi có TEST_DATABASE_URL)."""

import os

import pytest

from shop_camera import create_app
from shop_camera.config import TestingConfig
from shop_camera.db import close_db_pool, execute_sql, fetch_all, fetch_one, init_schema
from shop_camera.seed import seed_database
from shop_camera.services.orders import (
    OrderError,
    create_order,
    expire_unpaid_orders,
    transition_order_status,
)
from shop_camera.services.sepay import SepayError, confirm_order_payment_manual
from shop_camera.services.warranty import lookup_warranties

TEST_DSN = os.environ.get("TEST_DATABASE_URL")


@pytest.mark.skipif(
    not TEST_DSN, reason="Bỏ qua kiểm thử Postgres live vì chưa đặt TEST_DATABASE_URL."
)
def test_end_to_end_postgres_flow():
    class _LiveConfig(TestingConfig):
        DATABASE_URL = TEST_DSN

    app = create_app(_LiveConfig)
    with app.app_context():
        init_schema()
        seed_database()

        # 1. Lấy 1 máy cũ đang có serial (SN-A7M3-USED-01, stock=1)
        used_cam = fetch_one("SELECT id, stock FROM products WHERE sku = 'SN-A7M3-USED-01'")
        assert used_cam is not None
        assert used_cam["stock"] == 1

        # 2. Đặt mua qua transaction thật
        order = create_order(
            cart_quantities={used_cam["id"]: 1},
            customer_name="Khách Test CI",
            phone="0909111222",
            delivery_method="pickup",
            shipping_address="Test tại shop",
            payment_method="deposit_store",
        )
        assert order["status"] == "Chờ xác nhận"

        cam_after_order = fetch_one("SELECT stock FROM products WHERE id = %s", (used_cam["id"],))
        assert cam_after_order["stock"] == 0

        # 3. Hoàn tất đơn -> tự sinh bảo hành -> tra cứu thành công
        with pytest.raises(OrderError):
            transition_order_status(order_id=order["id"], new_status="Đã giữ máy")
        deposit = confirm_order_payment_manual(order["id"], payment_ref="cash-001")
        assert deposit["paid_amount"] == order["deposit_amount"]
        assert deposit["status"] == "Đã giữ máy"
        with pytest.raises(OrderError):
            transition_order_status(order_id=order["id"], new_status="Hoàn tất")
        with pytest.raises(SepayError):
            confirm_order_payment_manual(order["id"], payment_ref="cash-001")
        balance = order["total_amount"] - deposit["paid_amount"]
        paid = confirm_order_payment_manual(
            order["id"], paid_amount=balance, payment_ref="cash-002"
        )
        assert paid["payment_status"] == "paid" and paid["paid_amount"] == order["total_amount"]
        transition_order_status(order_id=order["id"], new_status="Hoàn tất")
        warranties = lookup_warranties("0909111222")
        assert len(warranties) >= 1
        assert warranties[0]["effective_status"] == "active"

        assert expire_unpaid_orders() == 0

    # 4. Kiểm tra HTTP REST API kết nối DB thật
    client = app.test_client()
    assert client.get("/api/v1/health").status_code == 200
    assert client.get("/api/v1/products?mount=Sony+E").status_code == 200


@pytest.fixture
def live_shop():
    if not TEST_DSN:
        pytest.skip("TEST_DATABASE_URL required")

    class Local(TestingConfig):
        DATABASE_URL = TEST_DSN

    app = create_app(Local)
    with app.app_context():
        init_schema()
        if not fetch_one("SELECT id FROM products LIMIT 1"):
            seed_database()
        try:
            yield app
        finally:
            close_db_pool(app)


def sample_product():
    from uuid import uuid4

    from shop_camera.services.admin import add_product_variant

    sku = "TEST-" + uuid4().hex
    product = execute_sql(
        """
        INSERT INTO products (sku,name,slug,brand_id,category_id,product_type,condition,price,stock)
        SELECT %s,'Test',%s,brand_id,category_id,'body','new',390000,5 FROM products LIMIT 1
        RETURNING id, stock
    """,
        (sku, sku),
    )
    vid = add_product_variant(
        product_id=product["id"], sku=sku + "-V", variant_label="Test", price=390000, stock=5
    )
    return {**product, "vid": vid, "vstock": 5}


def purchase(p, method="cod", n=1):
    return create_order(
        cart_quantities={f"{p['id']}:{p['vid']}": n},
        customer_name="Test",
        phone="0909000001",
        delivery_method="pickup",
        shipping_address="Shop",
        payment_method=method,
    )


def test_expiry_releases_only_unpaid_online(live_shop):
    p = sample_product()
    online = purchase(p, "bank_transfer")
    cod = purchase(p)
    assert online["hold_until"] and not cod["hold_until"]
    assert online["deposit_amount"] == cod["deposit_amount"] == 0
    execute_sql(
        "UPDATE orders SET hold_until=NOW()-interval '1 minute' WHERE id=%s", (online["id"],)
    )
    assert expire_unpaid_orders() == 1
    assert expire_unpaid_orders() == 0
    assert (
        fetch_one("SELECT stock FROM products WHERE id=%s", (p["id"],))["stock"] == p["stock"] - 1
    )
    transition_order_status(order_id=cod["id"], new_status="Đã huỷ")
    assert (
        fetch_one("SELECT stock FROM product_variants WHERE id=%s", (p["vid"],))["stock"]
        == p["vstock"]
    )


def test_three_devices_independent_warranties(live_shop):
    p = sample_product()
    order = purchase(p, n=3)
    oid = order["id"]
    transition_order_status(order_id=oid, new_status="Đang giao")
    with pytest.raises(OrderError):
        transition_order_status(order_id=oid, new_status="Hoàn tất")
    with pytest.raises(SepayError):
        confirm_order_payment_manual(oid, paid_amount=order["total_amount"] + 1)
    confirm_order_payment_manual(oid)
    transition_order_status(order_id=oid, new_status="Hoàn tất")
    rows = fetch_all("SELECT serial_number FROM warranties WHERE order_id=%s", (oid,))
    assert len(rows) == len({r["serial_number"] for r in rows}) == 3


def test_last_unit_concurrent_reservation(live_shop):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    p = sample_product()
    execute_sql("UPDATE products SET stock=1 WHERE id=%s", (p["id"],))
    barrier = Barrier(2)

    def reserve():
        with live_shop.app_context():
            barrier.wait(timeout=10)
            try:
                return purchase(p)
            except OrderError:
                return None

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            orders = [f.result(timeout=15) for f in [pool.submit(reserve), pool.submit(reserve)]]
        assert sum(bool(o) for o in orders) == 1
        for order in orders:
            if order:
                transition_order_status(order_id=order["id"], new_status="Đã huỷ")
    finally:
        execute_sql("UPDATE products SET stock=%s WHERE id=%s", (p["stock"], p["id"]))


def test_used_without_unit_rolls_back(live_shop):
    p = sample_product()
    execute_sql("UPDATE products SET condition='used' WHERE id=%s", (p["id"],))
    try:
        with pytest.raises(OrderError, match="Serial"):
            purchase(p)
        assert (
            fetch_one("SELECT stock FROM product_variants WHERE id=%s", (p["vid"],))["stock"]
            == p["vstock"]
        )
    finally:
        execute_sql("UPDATE products SET condition='new' WHERE id=%s", (p["id"],))


def test_legacy_fulfillment(live_shop):
    from datetime import date

    from shop_camera.services.orders import warranty_end

    assert warranty_end(date(2024, 2, 29), 12) == date(2025, 2, 28)
    p = sample_product()
    order = purchase(p, n=2)
    oid = order["id"]
    execute_sql(
        "DELETE FROM order_items WHERE id=(SELECT max(id) FROM order_items WHERE order_id=%s)",
        (oid,),
    )
    execute_sql("UPDATE order_items SET quantity=2 WHERE order_id=%s", (oid,))
    confirm_order_payment_manual(oid)
    transition_order_status(order_id=oid, new_status="Hoàn tất")
    assert len(fetch_all("SELECT * FROM warranties WHERE order_id=%s", (oid,))) == 2


def test_deposit_ipn_duplicate_and_expiry(live_shop):
    from shop_camera.services.admin import add_product_unit
    from shop_camera.services.orders import assign_order_item_serial
    from shop_camera.services.sepay import payable_amount_for_order, process_sepay_ipn

    p = sample_product()
    execute_sql("UPDATE products SET condition='used' WHERE id=%s", (p["id"],))
    unit = add_product_unit(
        product_id=p["id"], shutter_count=1200, serial_number=f"TEST-SERIAL-{p['id']}"
    )
    order = purchase(p, "deposit_store")
    oid = order["id"]
    item = fetch_one("SELECT * FROM order_items WHERE order_id=%s", (oid,))
    assert item["unit_id"] == unit
    with pytest.raises(OrderError):
        assign_order_item_serial(order_id=oid, item_id=item["id"], serial_number="OTHER")
    live_shop.config.update(SEPAY_IPN_SECRET_KEY="test-only", SEPAY_ENV="sandbox")
    payload = {
        "notification_type": "ORDER_PAID",
        "order": {
            "order_status": "CAPTURED",
            "order_currency": "VND",
            "order_invoice_number": f"CAMTEST{oid}",
            "order_amount": str(order["deposit_amount"]),
        },
        "transaction": {
            "transaction_status": "APPROVED",
            "transaction_type": "PAYMENT",
            "transaction_id": f"test-{oid}",
        },
    }
    assert process_sepay_ipn("Bearer test-only", payload) == "PAID"
    assert process_sepay_ipn("Bearer test-only", payload) == "DUPLICATE"
    partial = fetch_one("SELECT * FROM orders WHERE id=%s", (oid,))
    assert partial["payment_status"] == "partial" and payable_amount_for_order(partial) == 0
    assert partial["hold_until"] is None
    assert expire_unpaid_orders() == 0
    confirm_order_payment_manual(oid)
    receipts = fetch_all("SELECT amount FROM payments WHERE order_id=%s", (oid,))
    assert len(receipts) == 2 and sum(r["amount"] for r in receipts) == order["total_amount"]


def test_used_expiry_returns_serial(live_shop):
    from shop_camera.services.admin import add_product_unit

    p = sample_product()
    execute_sql("UPDATE products SET condition='used' WHERE id=%s", (p["id"],))
    uid = add_product_unit(
        product_id=p["id"], shutter_count=1200, serial_number=f"TEST-EXPIRE-{p['id']}"
    )
    order = purchase(p, "deposit_store")
    execute_sql(
        "UPDATE orders SET hold_until=NOW()-interval '1 minute' WHERE id=%s", (order["id"],)
    )
    assert expire_unpaid_orders() == 1
    assert (
        fetch_one("SELECT status FROM product_units WHERE id=%s", (uid,))["status"] == "available"
    )
    assert (
        fetch_one("SELECT sellable_stock FROM products_available WHERE id=%s", (p["id"],))[
            "sellable_stock"
        ]
        == 1
    )
