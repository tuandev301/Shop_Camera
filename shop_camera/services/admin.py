"""Nghiệp vụ Quản trị viên: Xác thực, Dashboard thống kê, CRUD Hãng/Danh mục/Sản phẩm/Serial."""

import json
import os
import uuid
from datetime import date, timedelta
from typing import Any

from flask import current_app
from PIL import Image
from werkzeug.datastructures import FileStorage
from werkzeug.security import check_password_hash

from shop_camera.db import execute_sql, fetch_all, fetch_one, get_conn
from shop_camera.services.catalog import slugify_vn


class AdminBusinessError(ValueError):
    """Lỗi vi phạm ràng buộc dữ liệu ở tầng quản trị."""


def verify_admin_credentials(username: str, password: str) -> dict[str, Any] | None:
    """Kiểm tra đăng nhập quản trị viên từ bảng users."""
    user = fetch_one(
        "SELECT id, username, email, password_hash, full_name, role FROM users WHERE username = %s",
        (username.strip(),),
    )
    if user and check_password_hash(user["password_hash"], password):
        return user
    return None


def get_dashboard_metrics() -> dict[str, Any]:
    """Truy vấn toàn bộ số liệu thống kê động cho Admin Dashboard."""
    stats = fetch_one(
        """
        SELECT
            (SELECT COUNT(*) FROM products WHERE is_active = TRUE) AS total_products,
            (SELECT COUNT(*) FROM orders WHERE status = 'Chờ xác nhận') AS pending_orders,
            (SELECT COALESCE(SUM(total_amount), 0)
             FROM orders
             WHERE status = 'Hoàn tất'
               AND date_trunc('month', created_at) = date_trunc('month', NOW())) AS monthly_revenue,
            (SELECT COUNT(*) FROM products WHERE is_active = TRUE AND stock <= 2) AS low_stock_count,
            (SELECT COUNT(*) FROM warranties WHERE status = 'active') AS active_warranties,
            (SELECT COUNT(*) FROM warranty_service_tickets WHERE status IN ('pending', 'inspecting', 'repairing')) AS open_tickets
        """
    )

    condition_split = fetch_all(
        """
        SELECT condition, COUNT(*) AS cnt, COALESCE(SUM(stock), 0) AS units
        FROM products
        WHERE is_active = TRUE
        GROUP BY condition
        """
    )

    low_stock_products = fetch_all(
        """
        SELECT p.id, p.sku, p.name, p.stock, p.condition, b.name AS brand_name
        FROM products p
        JOIN brands b ON b.id = p.brand_id
        WHERE p.is_active = TRUE AND p.stock <= 2
        ORDER BY p.stock ASC, p.id DESC
        LIMIT 8
        """
    )

    recent_orders = fetch_all(
        """
        SELECT id, order_code, customer_name, phone, total_amount, status, delivery_method, created_at
        FROM orders
        ORDER BY created_at DESC, id DESC
        LIMIT 5
        """
    )

    # Doanh thu 7 ngày gần nhất từ các đơn Hoàn tất
    today = date.today()
    days = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
    rev_rows = fetch_all(
        """
        SELECT DATE(created_at) AS d, COALESCE(SUM(total_amount), 0) AS rev
        FROM orders
        WHERE status = 'Hoàn tất' AND created_at >= NOW() - INTERVAL '7 days'
        GROUP BY DATE(created_at)
        """
    )
    rev_map = {r["d"]: int(r["rev"]) for r in rev_rows}
    daily_labels = [d.strftime("%d/%m") for d in days]
    daily_revenue = [rev_map.get(d, 0) for d in days]

    return {
        "stats": stats or {},
        "condition_split": condition_split,
        "low_stock_products": low_stock_products,
        "recent_orders": recent_orders,
        "daily_labels": daily_labels,
        "daily_revenue": daily_revenue,
    }


def save_uploaded_image(file_storage: FileStorage | None) -> str:
    """Lưu ảnh upload an toàn với tên UUID và xác thực file ảnh bằng Pillow."""
    if not file_storage or not file_storage.filename:
        return ""

    ext = os.path.splitext(file_storage.filename)[1].lower().lstrip(".")
    if ext not in current_app.config["ALLOWED_EXTENSIONS"]:
        raise AdminBusinessError("Định dạng ảnh không hợp lệ (chỉ nhận PNG, JPG, JPEG, WEBP).")

    # Xác thực nội dung thực sự là ảnh hợp lệ
    try:
        file_storage.stream.seek(0)
        img = Image.open(file_storage.stream)
        img.verify()
        file_storage.stream.seek(0)
    except Exception as exc:
        raise AdminBusinessError("Tệp tải lên không phải là ảnh hợp lệ.") from exc

    upload_dir = current_app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_dir, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.{ext}"
    file_storage.save(os.path.join(upload_dir, filename))
    return filename


def _parse_gifts(raw_gifts: Any) -> list[dict[str, Any]]:
    if not raw_gifts:
        return []
    if isinstance(raw_gifts, list):
        return raw_gifts
    if isinstance(raw_gifts, str):
        txt = raw_gifts.strip()
        if not txt or txt == "[]":
            return []
        if txt.startswith("["):
            try:
                parsed = json.loads(txt)
                return parsed if isinstance(parsed, list) else []
            except json.JSONDecodeError as exc:
                raise AdminBusinessError("Quà tặng JSON không đúng định dạng.") from exc
        return [{"title": line.strip(), "value": 0} for line in txt.splitlines() if line.strip()]
    return []


def create_product(data: dict[str, Any]) -> int:
    """Thêm mới sản phẩm (kiểm tra trùng SKU, tự sinh slug, hỗ trợ gắn Serial & Variant mặc định)."""
    sku = data["sku"].strip().upper()
    existing = fetch_one("SELECT id FROM products WHERE UPPER(sku) = %s", (sku,))
    if existing:
        raise AdminBusinessError(f"Mã SKU '{sku}' đã tồn tại.")

    base_slug = slugify_vn(data["name"])
    slug = f"{base_slug}-{uuid.uuid4().hex[:5]}"

    specs_obj = data.get("specs") or {}
    if isinstance(specs_obj, str):
        try:
            specs_obj = json.loads(specs_obj) if specs_obj.strip() else {}
        except json.JSONDecodeError as exc:
            raise AdminBusinessError("Thông số kỹ thuật JSON không đúng định dạng.") from exc

    gifts_obj = _parse_gifts(data.get("gifts_json"))
    is_contact_only = bool(data.get("is_contact_only", False))
    origin_type = data.get("origin_type") or ("used" if data["condition"] == "used" else "official_new")
    test_days = int(data.get("test_days") or (30 if origin_type in ("used", "imported_new") else 15))
    price_val = 0 if is_contact_only else int(data["price"])
    orig_val = int(data["original_price"]) if data.get("original_price") else None
    if orig_val is not None and orig_val < price_val:
        orig_val = price_val

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO products (
                    sku, name, slug, brand_id, category_id, product_type,
                    condition, condition_percent, origin_type, test_days,
                    mount_type, price, original_price, stock, warranty_months,
                    is_contact_only, gifts_json, specs, description, video_url, image_filename, is_active
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s, TRUE
                ) RETURNING id
                """,
                (
                    sku,
                    data["name"].strip(),
                    slug,
                    int(data["brand_id"]),
                    int(data["category_id"]),
                    data["product_type"],
                    data["condition"],
                    int(data.get("condition_percent", 100)),
                    origin_type,
                    test_days,
                    data.get("mount_type", "Universal") or "Universal",
                    price_val,
                    orig_val,
                    int(data["stock"]),
                    int(data.get("warranty_months", 12)),
                    is_contact_only,
                    json.dumps(gifts_obj, ensure_ascii=False),
                    json.dumps(specs_obj, ensure_ascii=False),
                    data.get("description", "").strip(),
                    (data.get("video_url") or "").strip(),
                    data.get("image_filename", ""),
                ),
            )
            product_id = cur.fetchone()["id"]

            if data.get("serial_number"):
                cur.execute(
                    """
                    INSERT INTO product_units (product_id, serial_number, shutter_count, cosmetic_note, status)
                    VALUES (%s, %s, %s, %s, 'available')
                    """,
                    (
                        product_id,
                        data["serial_number"].strip().upper(),
                        int(data["shutter_count"]) if data.get("shutter_count") not in (None, "") else None,
                        data.get("cosmetic_note", "").strip(),
                    ),
                )
            return int(product_id)


def update_product(product_id: int, data: dict[str, Any]) -> None:
    """Cập nhật thông tin sản phẩm; giá sửa không làm thay đổi lịch sử đơn hàng cũ."""
    sku = data["sku"].strip().upper()
    dup = fetch_one(
        "SELECT id FROM products WHERE UPPER(sku) = %s AND id <> %s",
        (sku, product_id),
    )
    if dup:
        raise AdminBusinessError(f"Mã SKU '{sku}' đã bị trùng với sản phẩm khác.")

    specs_obj = data.get("specs") or {}
    if isinstance(specs_obj, str):
        try:
            specs_obj = json.loads(specs_obj) if specs_obj.strip() else {}
        except json.JSONDecodeError as exc:
            raise AdminBusinessError("Thông số kỹ thuật JSON không đúng định dạng.") from exc

    gifts_obj = _parse_gifts(data.get("gifts_json"))
    is_contact_only = bool(data.get("is_contact_only", False))
    origin_type = data.get("origin_type") or ("used" if data["condition"] == "used" else "official_new")
    test_days = int(data.get("test_days") or (30 if origin_type in ("used", "imported_new") else 15))
    price_val = 0 if is_contact_only else int(data["price"])
    orig_val = int(data["original_price"]) if data.get("original_price") else None
    if orig_val is not None and orig_val < price_val:
        orig_val = price_val

    image_clause = ""
    params: list[Any] = [
        sku,
        data["name"].strip(),
        int(data["brand_id"]),
        int(data["category_id"]),
        data["product_type"],
        data["condition"],
        int(data.get("condition_percent", 100)),
        origin_type,
        test_days,
        data.get("mount_type", "Universal") or "Universal",
        price_val,
        orig_val,
        int(data["stock"]),
        int(data.get("warranty_months", 12)),
        is_contact_only,
        json.dumps(gifts_obj, ensure_ascii=False),
        json.dumps(specs_obj, ensure_ascii=False),
        data.get("description", "").strip(),
        (data.get("video_url") or "").strip(),
    ]

    if data.get("image_filename"):
        image_clause = ", image_filename = %s"
        params.append(data["image_filename"])

    params.append(product_id)

    rowcount = execute_sql(
        f"""
        UPDATE products
        SET sku = %s, name = %s, brand_id = %s, category_id = %s, product_type = %s,
            condition = %s, condition_percent = %s, origin_type = %s, test_days = %s,
            mount_type = %s, price = %s, original_price = %s, stock = %s, warranty_months = %s,
            is_contact_only = %s, gifts_json = %s::jsonb, specs = %s::jsonb,
            description = %s, video_url = %s {image_clause}
        WHERE id = %s
        """,
        tuple(params),
    )
    if rowcount == 0:
        raise AdminBusinessError(f"Không tìm thấy sản phẩm #{product_id}.")


def add_product_variant(
    *,
    product_id: int,
    sku: str,
    variant_label: str,
    mount_code: str = "",
    price: int = 0,
    stock: int = 0,
) -> int:
    """Thêm biến thể Kit / Ngàm / Skin 3M cho sản phẩm (UC08)."""
    clean_sku = sku.strip().upper()
    if not clean_sku or not variant_label.strip():
        raise AdminBusinessError("SKU và tên biến thể không được để trống.")
    if fetch_one("SELECT id FROM product_variants WHERE UPPER(sku) = %s", (clean_sku,)):
        raise AdminBusinessError(f"SKU biến thể '{clean_sku}' đã tồn tại.")

    row = execute_sql(
        """
        WITH locked AS (
            SELECT id FROM products WHERE id=%s FOR UPDATE
        ), added AS (
            INSERT INTO product_variants (product_id, sku, variant_label, mount_code, price, stock)
            SELECT id, %s, %s, %s, %s, %s FROM locked
            RETURNING id, product_id, stock
        )
        UPDATE products p SET stock = CASE WHEN EXISTS (
            SELECT 1 FROM product_variants v WHERE v.product_id=p.id AND v.is_active
        ) THEN p.stock + added.stock ELSE added.stock END
        FROM added WHERE p.id=added.product_id RETURNING added.id
        """,
        (product_id, clean_sku, variant_label.strip(), mount_code.strip(), max(0, int(price)), max(0, int(stock))),
    )
    if not row:
        raise AdminBusinessError("Không tìm thấy sản phẩm.")
    return int(row["id"])


def delete_product(product_id: int) -> None:
    """Xóa sản phẩm; chặn nếu sản phẩm đã xuất hiện trong bất kỳ đơn hàng nào."""
    prod = fetch_one("SELECT id, name FROM products WHERE id = %s", (product_id,))
    if not prod:
        raise AdminBusinessError(f"Không tìm thấy sản phẩm #{product_id}.")

    used_row = fetch_one(
        "SELECT COUNT(*) AS cnt FROM order_items WHERE product_id = %s",
        (product_id,),
    )
    if used_row and int(used_row["cnt"]) > 0:
        raise AdminBusinessError(
            f"Không thể xóa '{prod['name']}': sản phẩm đã nằm trong {used_row['cnt']} dòng đơn hàng."
        )

    execute_sql("DELETE FROM products WHERE id = %s", (product_id,))


def add_product_unit(
    *,
    product_id: int,
    serial_number: str,
    shutter_count: int | None,
    cosmetic_note: str = "",
) -> int:
    """Thêm 1 số Serial mới cho sản phẩm và đồng bộ cộng +1 tồn kho."""
    sn = serial_number.strip().upper()
    if not sn:
        raise AdminBusinessError("Số Serial không được để trống.")

    dup = fetch_one("SELECT id FROM product_units WHERE UPPER(serial_number) = %s", (sn,))
    if dup:
        raise AdminBusinessError(f"Số Serial '{sn}' đã tồn tại.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO product_units (product_id, serial_number, shutter_count, cosmetic_note, status)
                VALUES (%s, %s, %s, %s, 'available')
                RETURNING id
                """,
                (product_id, sn, shutter_count, cosmetic_note.strip()),
            )
            uid = cur.fetchone()["id"]
            cur.execute("UPDATE products SET stock = stock + 1 WHERE id = %s", (product_id,))
            cur.execute("""
                UPDATE product_variants SET stock=stock+1 WHERE product_id=%s AND is_active
                AND (SELECT COUNT(*) FROM product_variants WHERE product_id=%s AND is_active)=1
            """, (product_id,product_id))
            return int(uid)


def create_brand(name: str, country: str = "", description: str = "") -> int:
    """Thêm hãng sản xuất mới."""
    clean_name = name.strip()
    slug = slugify_vn(clean_name)
    dup = fetch_one(
        "SELECT id FROM brands WHERE LOWER(name) = LOWER(%s) OR slug = %s",
        (clean_name, slug),
    )
    if dup:
        raise AdminBusinessError(f"Hãng '{clean_name}' đã tồn tại.")

    row = execute_sql(
        """
        INSERT INTO brands (name, slug, country, description)
        VALUES (%s, %s, %s, %s)
        RETURNING id
        """,
        (clean_name, slug, country.strip(), description.strip()),
    )
    return int(row["id"])


def delete_brand(brand_id: int) -> None:
    """Xóa hãng sản xuất; chặn nếu còn sản phẩm thuộc hãng đó."""
    brand = fetch_one("SELECT id, name FROM brands WHERE id = %s", (brand_id,))
    if not brand:
        raise AdminBusinessError(f"Không tìm thấy hãng #{brand_id}.")

    cnt_row = fetch_one("SELECT COUNT(*) AS cnt FROM products WHERE brand_id = %s", (brand_id,))
    if cnt_row and int(cnt_row["cnt"]) > 0:
        raise AdminBusinessError(
            f"Không thể xoá hãng '{brand['name']}': đang có {cnt_row['cnt']} sản phẩm."
        )

    execute_sql("DELETE FROM brands WHERE id = %s", (brand_id,))


def create_category(name: str, description: str = "") -> int:
    """Thêm danh mục sản phẩm mới."""
    clean_name = name.strip()
    slug = slugify_vn(clean_name)
    dup = fetch_one(
        "SELECT id FROM categories WHERE LOWER(name) = LOWER(%s) OR slug = %s",
        (clean_name, slug),
    )
    if dup:
        raise AdminBusinessError(f"Danh mục '{clean_name}' đã tồn tại.")

    row = execute_sql(
        "INSERT INTO categories (name, slug, description) VALUES (%s, %s, %s) RETURNING id",
        (clean_name, slug, description.strip()),
    )
    return int(row["id"])


def delete_category(category_id: int) -> None:
    """Xóa danh mục; chặn nếu đang có sản phẩm thuộc danh mục đó."""
    cat = fetch_one("SELECT id, name FROM categories WHERE id = %s", (category_id,))
    if not cat:
        raise AdminBusinessError(f"Không tìm thấy danh mục #{category_id}.")

    cnt_row = fetch_one(
        "SELECT COUNT(*) AS cnt FROM products WHERE category_id = %s",
        (category_id,),
    )
    if cnt_row and int(cnt_row["cnt"]) > 0:
        raise AdminBusinessError(
            f"Không thể xoá danh mục '{cat['name']}': đang còn {cnt_row['cnt']} sản phẩm."
        )

    execute_sql("DELETE FROM categories WHERE id = %s", (category_id,))
