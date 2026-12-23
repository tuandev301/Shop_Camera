"""Kiểm thử tầng nghiệp vụ (Services) của Shop_Camera: Catalog, Cart, Orders, Admin, Warranty."""

import io
from contextlib import contextmanager
from datetime import date, timedelta

import pytest
from PIL import Image
from werkzeug.datastructures import FileStorage
from werkzeug.security import generate_password_hash

from shop_camera import create_app
from shop_camera.config import TestingConfig
from shop_camera.services import admin as admin_svc
from shop_camera.services import cart as cart_svc
from shop_camera.services import catalog as catalog_svc
from shop_camera.services import orders as order_svc
from shop_camera.services import sepay as sepay_svc
from shop_camera.services import warranty as warranty_svc


@pytest.fixture
def app():
    return create_app(TestingConfig, skip_db_init=True)


class _FakeCursor:
    def __init__(self, queue):
        self.queue = list(queue)
        self.executed = []
        self._current = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=()):
        self.executed.append((sql.strip(), params))
        self._current = self.queue.pop(0) if self.queue else None

    def fetchone(self):
        return self._current

    def fetchall(self):
        return self._current if isinstance(self._current, list) else []


class _FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    def commit(self):
        pass

    def rollback(self):
        pass


def test_slugify_vn():
    assert catalog_svc.slugify_vn("Sony Alpha A7 IV (Cũ 99%)") == "sony-alpha-a7-iv-cu-99"
    assert catalog_svc.slugify_vn("Đèn Flash Godox") == "den-flash-godox"
    assert catalog_svc.slugify_vn("!!!") == "san-pham"


def test_catalog_search_detail_compatible_and_compare(monkeypatch):
    sample_row = {
        "id": 1,
        "name": "Sony A7 IV",
        "stock": 2,
        "product_type": "body",
        "mount_type": "Sony E",
        "specs": '{"sensor": "33MP", "iso": "100-51200"}',
    }
    monkeypatch.setattr(catalog_svc, "fetch_one", lambda sql, params=(): {"total": 1} if "COUNT" in sql else sample_row)
    monkeypatch.setattr(catalog_svc, "fetch_all", lambda sql, params=(): [sample_row])

    res = catalog_svc.search_products(
        q="Sony",
        category_slug="body",
        brand_slug="sony",
        mount_type="Sony E",
        condition="new",
        min_price=1_000_000,
        max_price=60_000_000,
        stock_filter="in_stock",
        sort="price_asc",
    )
    assert res["total"] == 1
    assert res["items"][0]["specs"]["sensor"] == "33MP"

    detail = catalog_svc.get_product_detail(1)
    assert detail is not None
    assert detail["product"]["name"] == "Sony A7 IV"

    # Lens compatibility branch
    lens_comp = catalog_svc.get_compatible_products({"id": 3, "product_type": "lens", "mount_type": "Sony E"})
    assert len(lens_comp) == 1
    assert catalog_svc.get_compatible_products({"id": 10, "product_type": "accessory", "mount_type": "Universal"}) == []

    # Compare helper
    cmp_res = catalog_svc.get_compare_products([1, 1, 999, -2, 2, 3, 4])
    assert "sensor" in cmp_res["spec_keys"]
    assert catalog_svc.get_compare_products([]) == {"products": [], "spec_keys": []}

    # Brands / categories / mounts / reviews
    assert len(catalog_svc.list_brands()) == 1
    assert len(catalog_svc.list_categories()) == 1
    assert catalog_svc.list_mount_types() == ["Sony E"]
    assert len(catalog_svc.get_recent_reviews(limit=4)) == 1


def test_mount_compatibility_warnings():
    items_mismatch = [
        {"product": {"product_type": "body", "mount_type": "Sony E"}},
        {"product": {"product_type": "lens", "mount_type": "Canon RF"}},
    ]
    warnings = cart_svc.check_mount_compatibility(items_mismatch)
    assert len(warnings) == 1
    assert "Sony E" in warnings[0] and "Canon RF" in warnings[0]

    items_match = [
        {"product": {"product_type": "body", "mount_type": "Sony E"}},
        {"product": {"product_type": "lens", "mount_type": "Sony E"}},
        {"product": {"product_type": "accessory", "mount_type": "Universal"}},
    ]
    assert cart_svc.check_mount_compatibility(items_match) == []


def test_cart_details_pricing_and_stock_clamp(app, monkeypatch):
    sample_products = [
        {
            "id": 1,
            "sku": "SN-A7M3-USED",
            "name": "Sony A7 III Cũ",
            "brand_name": "Sony",
            "category_name": "Body",
            "product_type": "body",
            "condition": "used",
            "condition_percent": 98,
            "mount_type": "Sony E",
            "price": 25_000_000,
            "stock": 1,
            "warranty_months": 6,
        },
        {
            "id": 2,
            "sku": "PD-STRAP",
            "name": "Dây đeo Peak Design",
            "brand_name": "Peak Design",
            "category_name": "Accessory",
            "product_type": "accessory",
            "condition": "new",
            "condition_percent": 100,
            "mount_type": "Universal",
            "price": 1_500_000,
            "stock": 5,
            "warranty_months": 12,
        },
    ]
    monkeypatch.setattr(cart_svc, "fetch_all", lambda sql, params=(): sample_products)

    with app.app_context():
        res = cart_svc.get_cart_details({"1": 3, "2": 2, "bad": "x"})
        assert res["updated_session_cart"] == {"1": 1, "2": 2}
        assert res["subtotal"] == 28_000_000
        assert res["shipping_fee"] == 0
        assert res["deposit_amount"] == 0  # COD
        assert res["items"][0]["adjusted"] is True
        assert res["items"][0]["is_max"] is True

        empty = cart_svc.get_cart_details({})
        assert empty["total_qty"] == 0 and empty["grand_total"] == 0


def test_cart_shipping_under_threshold(app, monkeypatch):
    monkeypatch.setattr(
        cart_svc,
        "fetch_all",
        lambda sql, params=(): [
            {
                "id": 10,
                "sku": "ACC-1",
                "name": "Thẻ nhớ SD",
                "brand_name": "Sony",
                "category_name": "Accessory",
                "product_type": "accessory",
                "condition": "new",
                "condition_percent": 100,
                "mount_type": "Universal",
                "price": 1_000_000,
                "stock": 10,
                "warranty_months": 12,
            }
        ],
    )
    with app.app_context():
        res_ship = cart_svc.get_cart_details({"10": 1}, delivery_method="ship")
        assert res_ship["shipping_fee"] == 35_000
        assert res_ship["grand_total"] == 1_035_000

        res_pickup = cart_svc.get_cart_details({"10": 1}, delivery_method="pickup")
        assert res_pickup["shipping_fee"] == 0


def test_create_order_success_and_list_detail(app, monkeypatch):
    cur = _FakeCursor(
        [
            {
                "id": 2,
                "sku": "SN-A7M3-USED",
                "name": "Sony A7 III Cũ",
                "price": 26_500_000,
                "stock": 1,
                "condition": "used",
                "warranty_months": 6,
                "is_active": True,
            },
            None,
            [{"id": 99, "serial_number": "SN-A7M3-88421"}],
            None,
            {
                "id": 50,
                "order_code": "CAM-TEST-01",
                "customer_name": "Nguyễn An",
                "phone": "0912345678",
                "total_amount": 26_500_000,
                "status": "Chờ xác nhận",
            },
            None,
            None,
        ]
    )

    @contextmanager
    def fake_conn():
        yield _FakeConn(cur)

    monkeypatch.setattr(order_svc, "get_conn", fake_conn)

    with app.app_context():
        order = order_svc.create_order(
            cart_quantities={2: 1},
            customer_name="Nguyễn An",
            phone="0912345678",
            delivery_method="pickup",
            shipping_address="Tại cửa hàng",
            payment_method="deposit_store",
        )
        assert order["order_code"] == "CAM-TEST-01"

    # Test get_order_detail & list_orders
    monkeypatch.setattr(
        order_svc,
        "fetch_one",
        lambda sql, params=(): {"id": 50, "status": "Chờ xác nhận", "cnt": 1, "total_value": 26_500_000},
    )
    monkeypatch.setattr(
        order_svc,
        "fetch_all",
        lambda sql, params=(): [{"status": "Chờ xác nhận", "cnt": 1}],
    )
    detail = order_svc.get_order_detail(order_id=50)
    assert detail["allowed_next"] == ["Đã giữ máy", "Đang giao", "Đã huỷ"]

    listed = order_svc.list_orders(status_tab="Chờ xác nhận", q="An")
    assert listed["filtered_count"] == 1


def test_create_order_validation_and_stock_errors(app, monkeypatch):
    cur = _FakeCursor(
        [
            {
                "id": 2,
                "sku": "SN-A7M3-USED",
                "name": "Sony A7 III Cũ",
                "price": 26_500_000,
                "stock": 0,
                "condition": "used",
                "warranty_months": 6,
                "is_active": True,
            }
        ]
    )

    @contextmanager
    def fake_conn():
        yield _FakeConn(cur)

    monkeypatch.setattr(order_svc, "get_conn", fake_conn)

    with app.app_context():
        with pytest.raises(order_svc.OrderError):
            order_svc.create_order(cart_quantities={}, customer_name="A", phone="0912345678", shipping_address="X")
        with pytest.raises(order_svc.OrderError, match="chỉ còn 0"):
            order_svc.create_order(cart_quantities={2: 1}, customer_name="A", phone="0912345678", shipping_address="X")


def test_transition_order_cancel_and_complete(app, monkeypatch):
    cur_cancel = _FakeCursor(
        [
            {"id": 10, "status": "Chờ xác nhận", "customer_name": "An", "phone": "0912345678"},
            [{"id": 100, "product_id": 2, "unit_id": 99, "quantity": 1, "warranty_months": 6, "serial_snapshot": "SN-1"}],
            None,
            None,
            None,
            {"id": 10, "status": "Đã huỷ"},
            None,
        ]
    )

    @contextmanager
    def fake_conn_cancel():
        yield _FakeConn(cur_cancel)

    monkeypatch.setattr(order_svc, "get_conn", fake_conn_cancel)
    with app.app_context():
        updated = order_svc.transition_order_status(order_id=10, new_status="Đã huỷ")
        assert updated["status"] == "Đã huỷ"

    cur_complete = _FakeCursor(
        [
            {"id": 11, "status": "Đang giao", "payment_status":"paid", "customer_name": "Bình", "phone": "0988777666"},
            [{"id": 101, "product_id": 1, "unit_id": 55, "quantity": 1, "warranty_months": 24, "serial_snapshot": "SN-A7M4"}],
            None,
            None,
            None,
            {"id": 11, "status": "Hoàn tất"},
            None,
        ]
    )

    @contextmanager
    def fake_conn_complete():
        yield _FakeConn(cur_complete)

    monkeypatch.setattr(order_svc, "get_conn", fake_conn_complete)
    with app.app_context():
        updated = order_svc.transition_order_status(order_id=11, new_status="Hoàn tất")
        assert updated["status"] == "Hoàn tất"
        assert any("INSERT INTO warranties" in s for s, _ in cur_complete.executed)


def test_transition_invalid_state_raises(app, monkeypatch):
    cur = _FakeCursor([{"id": 12, "status": "Hoàn tất"}])

    @contextmanager
    def fake_conn():
        yield _FakeConn(cur)

    monkeypatch.setattr(order_svc, "get_conn", fake_conn)
    with app.app_context():
        with pytest.raises(order_svc.OrderError, match="Không thể chuyển"):
            order_svc.transition_order_status(order_id=12, new_status="Đã huỷ")


def test_warranty_lookup_computes_days(monkeypatch):
    future_end = date.today() + timedelta(days=90)
    past_end = date.today() - timedelta(days=5)
    monkeypatch.setattr(
        warranty_svc,
        "fetch_all",
        lambda sql, params=(): [
            {"id": 1, "warranty_code": "BH-1", "end_date": future_end, "status": "active"},
            {"id": 2, "warranty_code": "BH-2", "end_date": past_end, "status": "active"},
        ],
    )
    rows = warranty_svc.lookup_warranties("0912345678")
    assert rows[0]["effective_status"] == "active" and rows[0]["remaining_days"] == 90
    assert rows[1]["effective_status"] == "expired" and rows[1]["remaining_days"] == 0
    assert warranty_svc.lookup_warranties("") == []


def test_admin_metrics_crud_and_image_upload(app, tmp_path, monkeypatch):
    app.config["UPLOAD_FOLDER"] = str(tmp_path)
    hashed = generate_password_hash("Admin@123")
    monkeypatch.setattr(
        admin_svc,
        "fetch_one",
        lambda sql, params=(): {"id": 1, "username": "admin", "password_hash": hashed, "full_name": "Ad", "role": "admin", "total_products": 10},
    )
    monkeypatch.setattr(admin_svc, "fetch_all", lambda sql, params=(): [{"d": date.today(), "rev": 5000000}])
    assert admin_svc.verify_admin_credentials("admin", "Admin@123") is not None
    assert admin_svc.verify_admin_credentials("admin", "wrong") is None

    metrics = admin_svc.get_dashboard_metrics()
    assert len(metrics["daily_labels"]) == 7

    buf = io.BytesIO()
    Image.new("RGB", (20, 20), color="blue").save(buf, format="PNG")
    buf.seek(0)
    fs = FileStorage(stream=buf, filename="camera.png", content_type="image/png")

    with app.app_context():
        saved = admin_svc.save_uploaded_image(fs)
        assert saved.endswith(".png") and (tmp_path / saved).exists()

        bad_fs = FileStorage(stream=io.BytesIO(b"not-an-image"), filename="hack.exe")
        with pytest.raises(admin_svc.AdminBusinessError):
            admin_svc.save_uploaded_image(bad_fs)

    # Create product + add unit
    monkeypatch.setattr(admin_svc, "fetch_one", lambda sql, params=(): None)
    cur_create = _FakeCursor([{"id": 77}, None])

    @contextmanager
    def fake_conn_create():
        yield _FakeConn(cur_create)

    monkeypatch.setattr(admin_svc, "get_conn", fake_conn_create)
    pid = admin_svc.create_product(
        {
            "sku": "NEW-SKU",
            "name": "Sony ZV-E10",
            "brand_id": 1,
            "category_id": 1,
            "product_type": "body",
            "condition": "used",
            "price": 13_500_000,
            "stock": 1,
            "serial_number": "SN-ZVE10-1",
            "shutter_count": 3000,
        }
    )
    assert pid == 77

    cur_unit = _FakeCursor([{"id": 88}, None])

    @contextmanager
    def fake_conn_unit():
        yield _FakeConn(cur_unit)

    monkeypatch.setattr(admin_svc, "get_conn", fake_conn_unit)
    assert admin_svc.add_product_unit(product_id=77, serial_number="SN-ZVE10-2", shutter_count=2000) == 88

    # Update product + create brand/category
    monkeypatch.setattr(admin_svc, "execute_sql", lambda sql, params=(): {"id": 5} if "RETURNING" in sql else 1)
    admin_svc.update_product(
        77,
        {
            "sku": "NEW-SKU",
            "name": "Sony ZV-E10 Updated",
            "brand_id": 1,
            "category_id": 1,
            "product_type": "body",
            "condition": "used",
            "price": 13_000_000,
            "stock": 2,
        },
    )
    assert admin_svc.create_brand("Leica", country="Đức") == 5
    assert admin_svc.create_category("Chân máy") == 5


def test_admin_delete_guards(monkeypatch):
    responses = [{"id": 1, "name": "Sony A7 IV"}, {"cnt": 3}]
    monkeypatch.setattr(admin_svc, "fetch_one", lambda sql, params=(): responses.pop(0))
    with pytest.raises(admin_svc.AdminBusinessError, match="đơn hàng"):
        admin_svc.delete_product(1)

    cat_resps = [{"id": 2, "name": "Body"}, {"cnt": 4}]
    monkeypatch.setattr(admin_svc, "fetch_one", lambda sql, params=(): cat_resps.pop(0))
    with pytest.raises(admin_svc.AdminBusinessError, match="sản phẩm"):
        admin_svc.delete_category(2)

    brand_resps = [{"id": 3, "name": "Sony"}, {"cnt": 2}]
    monkeypatch.setattr(admin_svc, "fetch_one", lambda sql, params=(): brand_resps.pop(0))
    with pytest.raises(admin_svc.AdminBusinessError, match="sản phẩm"):
        admin_svc.delete_brand(3)


def test_variant_cart_key_and_pricing(app, monkeypatch):
    assert cart_svc.parse_cart_key("12") == (12, None)
    assert cart_svc.parse_cart_key("12:34") == (12, 34)
    assert cart_svc.parse_cart_key("abc") is None
    assert cart_svc.make_cart_key(12, 34) == "12:34"
    assert cart_svc.make_cart_key(12, None) == "12"

    base_rows = [
        {
            "id": 5,
            "sku": "CN-R50V",
            "name": "Canon EOS R50 V",
            "brand_name": "Canon",
            "category_name": "Body Máy Ảnh",
            "product_type": "body",
            "mount_type": "Canon RF-S",
            "condition": "new",
            "condition_percent": 100,
            "price": 19_900_000,
            "stock": 2,
            "warranty_months": 24,
            "is_contact_only": False,
        }
    ]
    variant_rows = [
        {
            "id": 99,
            "product_id": 5,
            "sku": "CN-R50V-KIT",
            "variant_label": "Bộ Kit 18-45mm",
            "mount_code": "RF-S",
            "price": 23_490_000,
            "stock": 4,
        }
    ]
    calls = iter([base_rows, variant_rows])
    monkeypatch.setattr(cart_svc, "fetch_all", lambda sql, params=(): next(calls))

    with app.app_context():
        details = cart_svc.get_cart_details({"5:99": 2}, delivery_method="pickup", payment_method="cod")
    assert details["total_qty"] == 2
    assert details["subtotal"] == 46_980_000
    assert details["items"][0]["variant_label"] == "Bộ Kit 18-45mm"
    assert details["items"][0]["mount_code"] == "RF-S"


def test_create_order_rejects_contact_only(app, monkeypatch):
    cur = _FakeCursor(
        [
            {
                "id": 88,
                "sku": "RICOH-GR4-MONO",
                "name": "Ricoh GR IV Monochrome",
                "price": 0,
                "stock": 1,
                "condition": "new",
                "warranty_months": 24,
                "is_active": True,
                "is_contact_only": True,
            }
        ]
    )

    @contextmanager
    def fake_conn():
        yield _FakeConn(cur)

    monkeypatch.setattr(order_svc, "get_conn", fake_conn)
    with app.app_context():
        with pytest.raises(order_svc.OrderError, match="Liên hệ"):
            order_svc.create_order(
                cart_quantities={88: 1},
                customer_name="Khách A",
                phone="0909111222",
                shipping_address="Huế",
            )


def test_assign_order_item_serial_and_rma_service(monkeypatch):
    with pytest.raises(order_svc.OrderError):
        order_svc.assign_order_item_serial(order_id=1, item_id=1, serial_number="   ")

    cur = _FakeCursor([{"id": 5}, None, None])

    @contextmanager
    def fake_conn():
        yield _FakeConn(cur)

    monkeypatch.setattr(order_svc, "get_conn", fake_conn)
    sn = order_svc.assign_order_item_serial(order_id=10, item_id=5, serial_number="sn-a7m4-99")
    assert sn == "SN-A7M4-99"
    assert len(cur.executed) == 5

    # Service tickets (RMA)
    with pytest.raises(warranty_svc.ServiceTicketError):
        warranty_svc.create_service_ticket(
            customer_name="",
            customer_phone="0909",
            device_name="Sony A7",
            issue_description="Bụi sensor",
        )

    created_row = {
        "id": 12,
        "ticket_code": "RMA-2026-AB12CD",
        "customer_name": "Minh",
        "status": "pending",
        "estimated_cost": 0,
    }
    monkeypatch.setattr(warranty_svc, "execute_sql", lambda sql, params=(), returning=True: created_row)
    ticket = warranty_svc.create_service_ticket(
        customer_name="Minh",
        customer_phone="0909123456",
        device_name="Sony A7M4",
        serial_number="SN-101",
        service_type="cleaning_calibration",
        issue_description="Vệ sinh sensor",
    )
    assert ticket["ticket_code"] == "RMA-2026-AB12CD"

    monkeypatch.setattr(
        warranty_svc,
        "fetch_all",
        lambda sql, params=(): [{"status": "pending", "cnt": 2}] if "GROUP BY" in sql else [{"id": 12, "ticket_code": "RMA-1", "status": "pending"}],
    )
    listed = warranty_svc.list_service_tickets(status_tab="pending", q="RMA")
    assert listed["total_all"] == 2
    assert len(listed["items"]) == 1
    assert len(warranty_svc.lookup_service_tickets("RMA-1")) == 1
    assert warranty_svc.lookup_service_tickets("  ") == []

    with pytest.raises(warranty_svc.ServiceTicketError):
        warranty_svc.update_service_ticket(12, status="invalid_state")

    monkeypatch.setattr(warranty_svc, "fetch_one", lambda sql, params=(): {"id": 12})
    monkeypatch.setattr(
        warranty_svc,
        "execute_sql",
        lambda sql, params=(), returning=True: {"id": 12, "ticket_code": "RMA-2026-AB12CD", "status": "repairing"},
    )
    updated = warranty_svc.update_service_ticket(
        12, status="repairing", estimated_cost=350000, shutter_count=4500, admin_note="Đang căn chỉnh"
    )
    assert updated["status"] == "repairing"


def test_reviews_variants_and_gifts_helpers(monkeypatch):
    monkeypatch.setattr(catalog_svc, "execute_sql", lambda sql, params=(), returning=True: {"id": 44})
    assert catalog_svc.add_product_review(1, "Tuấn", 5, "Máy đẹp, giao nhanh", order_id=10, customer_id=5) == 44

    # Test recent reviews query filters 5-star and includes category_slug
    captured_sql = []

    def fake_fetch_reviews(sql, params=()):
        captured_sql.append(sql)
        return []

    monkeypatch.setattr(catalog_svc, "fetch_all", fake_fetch_reviews)
    catalog_svc.get_recent_reviews(limit=12)
    assert "WHERE pr.rating = 5" in captured_sql[0]
    assert "c.slug AS category_slug" in captured_sql[0]

    # Test check_review_eligibility gates: no buyer -> blocked
    monkeypatch.setattr(catalog_svc, "fetch_all", lambda sql, params=(): [])
    r_none = catalog_svc.check_review_eligibility(1)
    assert r_none["allowed"] is False

    # Wrong code + phone -> blocked
    r_bad_code = catalog_svc.check_review_eligibility(1, order_code="SC-NOPE", verify_phone="0909000111")
    assert r_bad_code["allowed"] is False
    assert "Không tìm thấy" in r_bad_code["reason"]

    # Completed order not yet reviewed -> allowed
    monkeypatch.setattr(
        catalog_svc,
        "fetch_all",
        lambda sql, params=(): [
            {
                "id": 91,
                "order_code": "SC-OK-91",
                "customer_id": 12,
                "customer_name": "Lê Bảo",
                "phone": "0912345678",
                "existing_review_id": None,
            }
        ],
    )
    r_ok = catalog_svc.check_review_eligibility(1, customer_id=12, customer_phone="0912345678")
    assert r_ok["allowed"] is True
    assert r_ok["order_id"] == 91
    assert r_ok["order_code"] == "SC-OK-91"

    # Already reviewed completed order -> blocked with already_reviewed
    monkeypatch.setattr(
        catalog_svc,
        "fetch_all",
        lambda sql, params=(): [
            {
                "id": 91,
                "order_code": "SC-OK-91",
                "customer_id": 12,
                "customer_name": "Lê Bảo",
                "phone": "0912345678",
                "existing_review_id": 500,
            }
        ],
    )
    r_dup = catalog_svc.check_review_eligibility(1, customer_id=12, customer_phone="0912345678")
    assert r_dup["allowed"] is False
    assert r_dup["already_reviewed"] is True

    assert admin_svc._parse_gifts('["Túi máy ảnh", "Thẻ SD 64GB"]') == ["Túi máy ảnh", "Thẻ SD 64GB"]
    assert admin_svc._parse_gifts("Thẻ SD 64GB\nKhăn lau") == [
        {"title": "Thẻ SD 64GB", "value": 0},
        {"title": "Khăn lau", "value": 0},
    ]

    monkeypatch.setattr(admin_svc, "fetch_one", lambda sql, params=(): None)
    monkeypatch.setattr(admin_svc, "execute_sql", lambda sql, params=(), returning=True: {"id": 55})
    vid = admin_svc.add_product_variant(
        product_id=1,
        sku="LAOWA-55-E",
        variant_label="Ngàm Sony E",
        mount_code="Sony E",
        price=14_500_000,
        stock=2,
    )
    assert vid == 55


def test_locations_and_customer_order_tracking_services(monkeypatch):
    import shop_camera.services.locations as loc_svc

    loc_svc._PROVINCE_CACHE = None
    loc_svc._WARD_CACHE.clear()
    monkeypatch.setattr(
        loc_svc,
        "_fetch_json",
        lambda url: [{"code": 46, "name": "Thành phố Huế"}]
        if url.endswith("/p/")
        else {"code": 46, "wards": [{"code": 4601, "name": "Phường Thuận Hóa"}]},
    )
    provs = loc_svc.list_provinces()
    assert provs == [{"code": 46, "name": "Thành phố Huế"}]
    assert loc_svc.list_provinces() == provs  # cache hit
    assert loc_svc.list_wards(46) == [{"code": 4601, "name": "Phường Thuận Hóa"}]
    assert loc_svc.list_wards(46) == [{"code": 4601, "name": "Phường Thuận Hóa"}]

    # Fallback when external API unreachable
    loc_svc._PROVINCE_CACHE = None
    loc_svc._WARD_CACHE.clear()
    monkeypatch.setattr(loc_svc, "_fetch_json", lambda url: (_ for _ in ()).throw(TimeoutError("offline")))
    assert len(loc_svc.list_provinces()) >= 30
    assert len(loc_svc.list_wards(46)) >= 4

    # Customer order lookup & cancel checks
    assert order_svc.lookup_orders("   ") == []
    monkeypatch.setattr(order_svc, "fetch_all", lambda sql, params=(): [{"id": 10, "order_code": "CAM-1"}])
    assert len(order_svc.lookup_orders("0912345678")) == 1

    monkeypatch.setattr(
        order_svc,
        "fetch_one",
        lambda sql, params=(): {"id": 10, "order_code": "CAM-1", "status": "Đang giao", "phone": "0912345678"},
    )
    with pytest.raises(order_svc.OrderError):
        order_svc.cancel_customer_order(order_code="CAM-1", phone="0912345678")

    monkeypatch.setattr(
        order_svc,
        "fetch_one",
        lambda sql, params=(): {"id": 10, "order_code": "CAM-1", "status": "Chờ xác nhận", "phone": "0912345678"},
    )
    with pytest.raises(order_svc.OrderError):
        order_svc.cancel_customer_order(order_code="CAM-1", phone="0900000000")

    monkeypatch.setattr(
        order_svc,
        "transition_order_status",
        lambda **kw: {"id": 10, "order_code": "CAM-1", "status": "Đã huỷ"},
    )
    res = order_svc.cancel_customer_order(order_code="CAM-1", phone="0912345678")
    assert res["status"] == "Đã huỷ"


def test_customers_auth_addresses_and_admin_crm(monkeypatch):
    import shop_camera.services.customers as cust_svc

    with pytest.raises(cust_svc.CustomerError):
        cust_svc.register_customer(full_name="", phone="0912345678", email="a@b.com", password="123")

    monkeypatch.setattr(cust_svc, "fetch_one", lambda sql, params=(): {"id": 1} if "phone" in sql else None)
    with pytest.raises(cust_svc.CustomerError):
        cust_svc.register_customer(full_name="An", phone="0912345678", email="an@example.com", password="password1")

    monkeypatch.setattr(cust_svc, "fetch_one", lambda sql, params=(): None)
    monkeypatch.setattr(
        cust_svc,
        "execute_sql",
        lambda sql, params=(), returning=True: {
            "id": 9,
            "full_name": "Nguyễn An",
            "phone": "0912345678",
            "email": "an@example.com",
            "is_active": True,
        },
    )
    created = cust_svc.register_customer(
        full_name="Nguyễn An",
        phone="0912345678",
        email="An@Example.com",
        password="password123",
    )
    assert created["id"] == 9
    assert created["email"] == "an@example.com"

    pw_hash = generate_password_hash("password123")
    monkeypatch.setattr(
        cust_svc,
        "fetch_one",
        lambda sql, params=(): {
            "id": 9,
            "full_name": "Nguyễn An",
            "phone": "0912345678",
            "email": "an@example.com",
            "password_hash": pw_hash,
            "is_active": True,
        },
    )
    authed = cust_svc.authenticate_customer("0912345678", "password123")
    assert authed["id"] == 9

    with pytest.raises(cust_svc.CustomerError):
        cust_svc.authenticate_customer("0912345678", "wrong")

    monkeypatch.setattr(
        cust_svc,
        "fetch_one",
        lambda sql, params=(): {
            "id": 9,
            "full_name": "An",
            "phone": "0912345678",
            "email": "an@example.com",
            "password_hash": pw_hash,
            "is_active": False,
        },
    )
    with pytest.raises(cust_svc.CustomerError):
        cust_svc.authenticate_customer("an@example.com", "password123")

    # Address book mutations via fake conn
    executed = []

    class _FakeCur:
        def execute(self, sql, params=()):
            executed.append((sql.strip(), params))
            self._sql = sql

        def fetchone(self):
            if "SELECT COUNT" in self._sql:
                return {"cnt": 0}
            if "RETURNING *" in self._sql:
                return {
                    "id": 3,
                    "customer_id": 9,
                    "recipient_name": "An",
                    "phone": "0912345678",
                    "province_name": "Thành phố Huế",
                    "ward_name": "Phường Thuận Hóa",
                    "street_address": "77 Nguyễn Huệ",
                    "is_default": True,
                }
            if "SELECT id, is_default" in self._sql:
                return {"id": 3, "is_default": True}
            return {"id": 4}

    class _FakeConn:
        def cursor(self):
            return self

        def __enter__(self):
            return _FakeCur()

        def __exit__(self, *args):
            return False

    @contextmanager
    def _fake_get_conn():
        yield _FakeConn()

    monkeypatch.setattr(cust_svc, "get_conn", _fake_get_conn)
    addr = cust_svc.add_customer_address(
        9,
        recipient_name="An",
        phone="0912345678",
        province_name="Thành phố Huế",
        ward_name="Phường Thuận Hóa",
        street_address="77 Nguyễn Huệ",
    )
    assert addr["is_default"] is True
    cust_svc.set_default_customer_address(9, 3)
    cust_svc.delete_customer_address(9, 3)

    monkeypatch.setattr(cust_svc, "fetch_one", lambda sql, params=(): {"cnt": 1})
    monkeypatch.setattr(
        cust_svc,
        "fetch_all",
        lambda sql, params=(): [{"id": 9, "full_name": "An", "order_count": 2, "total_spent": 1000000}],
    )
    crm = cust_svc.admin_list_customers(q="An")
    assert crm["total"] == 1

    monkeypatch.setattr(
        cust_svc,
        "execute_sql",
        lambda sql, params=(), returning=True: {"id": 9, "full_name": "An", "phone": "0912345678", "email": "a@b.c", "is_active": False},
    )
    toggled = cust_svc.toggle_customer_active(9)
    assert toggled["is_active"] is False


def test_sepay_signing_context_ipn_and_manual_confirm(app, monkeypatch):
    sig = sepay_svc.sign_sepay_fields(
        {
            "order_amount": "500000",
            "merchant": "SP-MERCHANT",
            "currency": "VND",
            "operation": "PURCHASE",
            "order_description": "Test",
            "order_invoice_number": "CAMTEST12",
        },
        "secret-key",
    )
    assert isinstance(sig, str) and len(sig) > 20

    assert sepay_svc.payable_amount_for_order({"payment_method": "cod", "total_amount": 1000}) == 0
    assert sepay_svc.payable_amount_for_order({"payment_method": "bank_transfer", "total_amount": 5_000_000}) == 5_000_000
    assert (
        sepay_svc.payable_amount_for_order(
            {"payment_method": "deposit_store", "deposit_amount": 500_000, "total_amount": 5_000_000}
        )
        == 500_000
    )

    app.config["SEPAY_ENV"] = "sandbox"
    app.config["SEPAY_MERCHANT_ID"] = "MERCHANT-1"
    app.config["SEPAY_SECRET_KEY"] = "SECRET-1"
    app.config["SEPAY_IPN_SECRET_KEY"] = "IPN-SECRET-1"
    app.config["SEPAY_BANK_ACCOUNT"] = "0123456789"
    app.config["SEPAY_BANK_CODE"] = "MBBank"

    with app.app_context():
        ctx = sepay_svc.build_sepay_payment_context(
            {
                "id": 12,
                "order_code": "CAM-2026-0012",
                "payment_method": "deposit_store",
                "deposit_amount": 500_000,
                "total_amount": 5_000_000,
                "phone": "0912345678",
            },
            request_base_url="http://127.0.0.1:5000",
        )
        assert ctx["gateway_configured"] is True
        assert ctx["payable_amount"] == 500_000
        assert ctx["fields"]["order_invoice_number"] == "CAMTEST12"
        assert "signature" in ctx["fields"]
        assert "qr.sepay.vn/img" in ctx["qr_url"]

        # Wrong secret -> 401
        with pytest.raises(sepay_svc.SepayError) as exc_401:
            sepay_svc.process_sepay_ipn("Bearer WRONG", {"notification_type": "ORDER_PAID"})
        assert exc_401.value.status == 401

        # Ignored notification type
        assert sepay_svc.process_sepay_ipn("Bearer IPN-SECRET-1", {"notification_type": "OTHER"}) == "IGNORED"

        # Amount mismatch -> 409
        cur_mismatch = _FakeCursor(
            [
                {
                    "id": 12,
                    "order_code": "CAM-2026-0012",
                    "status": "Chờ xác nhận",
                    "payment_method": "deposit_store",
                    "deposit_amount": 500_000,
                    "total_amount": 5_000_000,
                    "payment_status": "unpaid",
                }
            ]
        )

        @contextmanager
        def conn_mismatch():
            yield _FakeConn(cur_mismatch)

        monkeypatch.setattr(sepay_svc, "get_conn", conn_mismatch)
        with pytest.raises(sepay_svc.SepayError) as exc_amt:
            sepay_svc.process_sepay_ipn(
                "Apikey IPN-SECRET-1",
                {
                    "notification_type": "ORDER_PAID",
                    "order": {
                        "order_status": "CAPTURED",
                        "order_currency": "VND",
                        "order_invoice_number": "CAMTEST12",
                        "order_amount": "123456",
                    },
                    "transaction": {
                        "transaction_status": "APPROVED",
                        "transaction_type": "PAYMENT",
                        "transaction_id": "TX-1",
                    },
                },
            )
        assert exc_amt.value.status == 409

        # Valid deposit IPN -> PAID (partial)
        cur_paid = _FakeCursor(
            [
                {
                    "id": 12,
                    "order_code": "CAM-2026-0012",
                    "status": "Chờ xác nhận",
                    "payment_method": "deposit_store",
                    "deposit_amount": 500_000,
                    "total_amount": 5_000_000,
                    "payment_status": "unpaid",
                },
                {"id":1},
                {"id":12, "payment_status":"partial"},
                None,
            ]
        )

        @contextmanager
        def conn_paid():
            yield _FakeConn(cur_paid)

        monkeypatch.setattr(sepay_svc, "get_conn", conn_paid)
        res_ipn = sepay_svc.process_sepay_ipn(
            "Bearer IPN-SECRET-1",
            {
                "notification_type": "ORDER_PAID",
                "order": {
                    "order_status": "CAPTURED",
                    "order_currency": "VND",
                    "order_invoice_number": "CAMTEST12",
                    "order_amount": "500000.00",
                },
                "transaction": {
                    "transaction_status": "APPROVED",
                    "transaction_type": "PAYMENT",
                    "transaction_id": "TX-OK-12",
                },
            },
        )
        assert res_ipn == "PAID"

        # Duplicate IPN when already paid -> DUPLICATE
        cur_dup = _FakeCursor(
            [
                {
                    "id": 12,
                    "order_code": "CAM-2026-0012",
                    "status": "Đã giữ máy",
                    "payment_method": "bank_transfer",
                    "total_amount": 5_000_000,
                    "payment_status": "paid",
                }
            ]
        )

        @contextmanager
        def conn_dup():
            yield _FakeConn(cur_dup)

        monkeypatch.setattr(sepay_svc, "get_conn", conn_dup)
        assert (
            sepay_svc.process_sepay_ipn(
                "Bearer IPN-SECRET-1",
                {
                    "notification_type": "ORDER_PAID",
                    "order": {
                        "order_status": "CAPTURED",
                        "order_currency": "VND",
                        "order_invoice_number": "CAMTEST12",
                        "order_amount": "5000000",
                    },
                    "transaction": {
                        "transaction_status": "APPROVED",
                        "transaction_type": "PAYMENT",
                        "transaction_id": "TX-DUP",
                    },
                },
            )
            == "DUPLICATE"
        )

        # Manual Admin confirm payment
        cur_manual = _FakeCursor(
            [
                {
                    "id": 12,
                    "order_code": "CAM-2026-0012",
                    "status": "Chờ xác nhận",
                    "payment_method": "bank_transfer",
                    "total_amount": 5_000_000,
                    "payment_status": "unpaid",
                },
                {"id":2},
                {"id": 12, "payment_status": "paid", "paid_amount": 5_000_000},
                None,
            ]
        )

        @contextmanager
        def conn_manual():
            yield _FakeConn(cur_manual)

        monkeypatch.setattr(sepay_svc, "get_conn", conn_manual)
        manual_res = sepay_svc.confirm_order_payment_manual(12, changed_by="admin")
        assert manual_res["payment_status"] == "paid"


def test_claim_guest_orders_links_unowned_orders(monkeypatch):
    import shop_camera.services.customers as cust_svc

    captured = []

    def fake_exec(sql, params=()):
        captured.append((sql, params))
        return 2

    monkeypatch.setattr(cust_svc, "execute_sql", fake_exec)
    claimed = cust_svc.claim_guest_orders_for_customer(15, "0388520391", "23t1080089@husc.edu.vn")
    assert claimed == 2
    assert captured and captured[0][1][0] == 15
    assert "customer_id IS NULL" in captured[0][0]


def test_pii_masking_and_switch_payment_method_guards(app, monkeypatch):
    assert order_svc.mask_person_name("Nguyễn Văn Tuấn") == "Nguyễn *** Tuấn"
    assert order_svc.mask_phone("0388520391") == "038****391"
    masked = order_svc.present_order_for_viewer(
        {
            "order_code": "CAM-1",
            "customer_name": "Nguyễn Văn Tuấn",
            "phone": "0388520391",
            "email": "a@b.vn",
            "delivery_method": "ship",
            "shipping_province": "Thành phố Huế",
            "shipping_ward": "Phường Thuận Hóa",
            "shipping_street": "149 Phan Bội Châu",
            "shipping_address": "149 Phan Bội Châu, Phường Thuận Hóa, Thành phố Huế",
        },
        verified=False,
    )
    assert masked["pii_masked"] is True
    assert "149 Phan Bội Châu" not in masked["shipping_address"]
    assert "Phường Thuận Hóa" in masked["shipping_address"]
    assert masked["email"] == ""

    assert order_svc.is_order_owner_verified(
        {"order_code": "CAM-1", "phone": "0388520391", "customer_id": 5},
        verify_phone="0391",
    )
    assert not order_svc.is_order_owner_verified(
        {"order_code": "CAM-1", "phone": "0388520391", "customer_id": 5},
        verify_phone="9999",
    )

    # Reject deposit_store -> cod
    cur_dep = _FakeCursor(
        [
            {
                "id": 21,
                "order_code": "CAM-DEP",
                "status": "Chờ xác nhận",
                "payment_status": "unpaid",
                "payment_method": "deposit_store",
                "phone": "0912345678",
            }
        ]
    )

    @contextmanager
    def conn_dep():
        yield _FakeConn(cur_dep)

    monkeypatch.setattr(order_svc, "get_conn", conn_dep)
    with app.app_context():
        with pytest.raises(order_svc.OrderError, match="đặt cọc"):
            order_svc.switch_unpaid_order_payment_method(
                order_code="CAM-DEP",
                new_payment_method="cod",
                trusted_session=True,
            )

        # Allow bank_transfer -> cod
        cur_ok = _FakeCursor(
            [
                {
                    "id": 22,
                    "order_code": "CAM-BT",
                    "status": "Chờ xác nhận",
                    "payment_status": "unpaid",
                    "payment_method": "bank_transfer",
                    "phone": "0912345678",
                },
                {"id": 22, "order_code": "CAM-BT", "payment_method": "cod", "deposit_amount": 0},
                None,
            ]
        )

        @contextmanager
        def conn_ok():
            yield _FakeConn(cur_ok)

        monkeypatch.setattr(order_svc, "get_conn", conn_ok)
        switched = order_svc.switch_unpaid_order_payment_method(
            order_code="CAM-BT",
            new_payment_method="cod",
            phone="0912345678",
        )
        assert switched["payment_method"] == "cod"


def test_app_ensure_initialized_runs_migration_when_review_order_id_missing(monkeypatch):
    import sys

    monkeypatch.setenv("AUTO_INIT_DB", "0")
    if "app" in sys.modules:
        app_mod = sys.modules["app"]
    else:
        import importlib

        app_mod = importlib.import_module("app")

    calls = {"init": 0, "seed": 0}
    monkeypatch.setattr(app_mod, "init_schema", lambda: calls.__setitem__("init", calls["init"] + 1))
    monkeypatch.setattr(app_mod, "seed_database", lambda: calls.__setitem__("seed", calls["seed"] + 1))

    # Case 1: only 2/3 schema columns exist -> must migrate and seed
    responses = [
        {"tbl": "warranty_service_tickets"},
        {"ok": 2},
    ]
    monkeypatch.setattr(app_mod, "fetch_one", lambda sql: responses.pop(0))
    app_mod.ensure_initialized()
    assert calls == {"init": 1, "seed": 1}

    # Existing data must never be seeded again based on product or review counts.
    responses_ok = [
        {"tbl": "warranty_service_tickets"},
        {"ok": 3},
        {"ready": True},
    ]
    monkeypatch.setattr(app_mod, "fetch_one", lambda sql: responses_ok.pop(0))
    app_mod.ensure_initialized()
    assert calls == {"init": 1, "seed": 1}


def test_phase1_upgrade_does_not_reseed(monkeypatch):
    monkeypatch.setenv("AUTO_INIT_DB","0")
    import app as main
    rows=iter([{"tbl":"warranty_service_tickets"},{"ok":3},{"ready":False},
               {"tbl":"warranty_service_tickets"},{"ok":3},{"ready":True}])
    actions=[]
    monkeypatch.setattr(main,"fetch_one",lambda sql:next(rows))
    monkeypatch.setattr(main,"init_schema",lambda:actions.append("schema"))
    monkeypatch.setattr(main,"seed_database",lambda:actions.append("seed"))
    main.ensure_initialized()
    main.ensure_initialized()
    assert actions==["schema"]
