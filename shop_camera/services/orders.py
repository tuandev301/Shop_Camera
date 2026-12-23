"""Nghiệp vụ đơn hàng: đặt hàng nguyên tử (FOR UPDATE), máy trạng thái, hoàn kho và kích hoạt bảo hành."""

import calendar
import uuid
from datetime import date, datetime
from typing import Any

from flask import current_app

from shop_camera.db import fetch_all, fetch_one, get_conn
from shop_camera.services.cart import _calc_shipping_and_deposit, parse_cart_key


class OrderError(ValueError):
    """Lỗi nghiệp vụ khi tạo hoặc chuyển đổi trạng thái đơn hàng."""


VALID_TRANSITIONS: dict[str, list[str]] = {
    "Chờ xác nhận": ["Đã giữ máy", "Đang giao", "Đã huỷ"],
    "Đã giữ máy": ["Đang giao", "Hoàn tất", "Đã huỷ"],
    "Đang giao": ["Hoàn tất", "Đã huỷ"],
    "Hoàn tất": [],
    "Đã huỷ": [],
}


def allowed_transitions(order):
    choices = list(VALID_TRANSITIONS.get(order["status"], []))
    if order.get("payment_status") != "paid" or (order.get("paid_amount") or 0) < order.get(
        "total_amount", 0
    ):
        if order.get("payment_method") == "bank_transfer":
            return [s for s in choices if s == "Đã huỷ"]
        if order.get("payment_method") == "deposit_store" and (
            not order.get("deposit_amount")
            or (order.get("paid_amount") or 0) < order["deposit_amount"]
        ):
            return [s for s in choices if s == "Đã huỷ"]
        choices = [s for s in choices if s != "Hoàn tất"]
    return choices


def warranty_end(start: date, months: int) -> date:
    years, month = divmod(start.month - 1 + months, 12)
    year = start.year + years
    return date(year, month + 1, min(start.day, calendar.monthrange(year, month + 1)[1]))


def _generate_order_code() -> str:
    """Sinh mã đơn hàng duy nhất theo ngày."""
    stamp = datetime.now().strftime("%Y%m%d")
    suffix = uuid.uuid4().hex[:6].upper()
    return f"CAM-{stamp}-{suffix}"


def _generate_warranty_code(order_item_id: int) -> str:
    """Sinh mã phiếu bảo hành duy nhất."""
    year = datetime.now().year
    suffix = uuid.uuid4().hex[:4].upper()
    return f"BH-{year}-{order_item_id:04d}-{suffix}"


def create_order(
    *,
    cart_quantities: dict[int | str, int],
    customer_name: str,
    phone: str,
    email: str = "",
    delivery_method: str = "ship",
    shipping_address: str,
    shipping_province: str = "",
    shipping_ward: str = "",
    shipping_street: str = "",
    customer_id: int | None = None,
    payment_method: str = "cod",
    note: str = "",
) -> dict[str, Any]:
    """
    Tạo đơn hàng trong 1 PostgreSQL Transaction:
    - Khóa dòng sản phẩm bằng FOR UPDATE chống đặt vượt tồn kho đồng thời
    - Tự động gán product_units (Serial Number) đang 'available' sang 'reserved'
    - Đóng băng đơn giá tại thời điểm mua vào order_items
    """
    if not cart_quantities:
        raise OrderError("Giỏ hàng trống, không thể tạo đơn hàng.")

    if delivery_method not in ("ship", "pickup"):
        raise OrderError("Phương thức nhận hàng không hợp lệ.")

    if payment_method not in ("cod", "bank_transfer", "deposit_store"):
        raise OrderError("Phương thức thanh toán không hợp lệ.")

    order_code = _generate_order_code()

    with get_conn() as conn:
        with conn.cursor() as cur:
            subtotal = 0
            prepared_lines: list[dict[str, Any]] = []

            for raw_key in sorted(cart_quantities.keys(), key=str):
                pair = parse_cart_key(raw_key)
                if not pair:
                    raise OrderError("Mã sản phẩm trong giỏ hàng không hợp lệ.")
                pid, vid = pair
                qty = int(cart_quantities[raw_key])
                if qty <= 0:
                    raise OrderError("Số lượng đặt mua phải lớn hơn 0.")

                cur.execute(
                    """
                    SELECT id, sku, name, price, stock, condition, warranty_months, is_active,
                           is_contact_only, gifts_json,
                           (SELECT v.id FROM product_variants v WHERE v.product_id=products.id
                            AND v.is_active ORDER BY v.is_default DESC, v.id LIMIT 1) AS default_variant
                    FROM products
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (pid,),
                )
                product = cur.fetchone()
                if not product or not product["is_active"]:
                    raise OrderError(f"Sản phẩm #{pid} không tồn tại hoặc đã ngừng kinh doanh.")
                if product.get("is_contact_only"):
                    raise OrderError(
                        f"Sản phẩm '{product['name']}' là hàng Liên hệ đặt trước, không đặt mua trực tiếp."
                    )

                unit_price = int(product["price"])
                variant_label = ""
                if vid is None and product.get("default_variant"):
                    vid = product["default_variant"]
                if vid is not None:
                    cur.execute(
                        """
                        SELECT id, product_id, variant_label, price, stock, is_active
                        FROM product_variants
                        WHERE id = %s FOR UPDATE
                        """,
                        (vid,),
                    )
                    variant = cur.fetchone()
                    if not variant or variant["product_id"] != pid or not variant["is_active"]:
                        raise OrderError("Phiên bản sản phẩm không tồn tại.")
                    if int(variant["stock"]) < qty:
                        raise OrderError(
                            f"Phiên bản '{variant['variant_label']}' chỉ còn {variant['stock']} chiếc."
                        )
                    cur.execute(
                        "UPDATE product_variants SET stock = stock - %s WHERE id = %s", (qty, vid)
                    )
                    unit_price = int(variant["price"])
                    variant_label = variant["variant_label"]
                if unit_price <= 0:
                    raise OrderError("Sản phẩm chưa có giá bán.")
                if int(product["stock"]) < qty:
                    raise OrderError(
                        f"Sản phẩm '{product['name']}' chỉ còn {product['stock']} trong kho "
                        f"(yêu cầu {qty})."
                    )

                # Trừ tồn kho tổng (an toàn với cả trường hợp dùng variant)
                cur.execute(
                    "UPDATE products SET stock = stock - %s WHERE id = %s",
                    (qty, pid),
                )

                # Khóa các serial unit tương ứng nếu có quản lý theo unit
                cur.execute(
                    """
                    SELECT id, serial_number
                    FROM product_units
                    WHERE product_id = %s AND status = 'available'
                    ORDER BY id ASC
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (pid, qty),
                )
                available_units = list(cur.fetchall())

                if product["condition"] == "used" and len(available_units) < qty:
                    raise OrderError(
                        f"Máy cũ '{product['name']}' không đủ Serial khả dụng trong kho."
                    )

                # One physical device per line for independent serial assignment and warranty.
                for idx in range(qty):
                    unit = available_units[idx] if idx < len(available_units) else None
                    if unit is not None:
                        cur.execute(
                            "UPDATE product_units SET status = 'reserved' WHERE id = %s",
                            (unit["id"],),
                        )
                    prepared_lines.append(
                        {
                            "product_id": pid,
                            "variant_id": vid,
                            "variant_label": variant_label,
                            "unit_id": unit["id"] if unit else None,
                            "name": product["name"],
                            "serial": unit["serial_number"] if unit else "",
                            "unit_price": unit_price,
                            "quantity": 1,
                            "warranty_months": int(product["warranty_months"]),
                        }
                    )

                subtotal += unit_price * qty

            shipping_fee, deposit_amount = _calc_shipping_and_deposit(
                subtotal, delivery_method=delivery_method, payment_method=payment_method
            )
            total_amount = subtotal + shipping_fee

            cur.execute(
                """
                INSERT INTO orders (
                    order_code, customer_id, customer_name, phone, email, delivery_method,
                    shipping_address, shipping_province, shipping_ward, shipping_street,
                    payment_method, subtotal, shipping_fee,
                    deposit_amount, total_amount, note, status, hold_until
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'Chờ xác nhận', NOW() + %s * INTERVAL '1 minute')
                RETURNING *
                """,
                (
                    order_code,
                    customer_id,
                    customer_name.strip(),
                    phone.strip(),
                    email.strip(),
                    delivery_method,
                    shipping_address.strip(),
                    shipping_province.strip(),
                    shipping_ward.strip(),
                    shipping_street.strip(),
                    payment_method,
                    subtotal,
                    shipping_fee,
                    deposit_amount,
                    total_amount,
                    note.strip(),
                    current_app.config["ORDER_HOLD_MINUTES"] if payment_method != "cod" else None,
                ),
            )
            order = cur.fetchone()
            order_id = order["id"]

            for idx, line in enumerate(prepared_lines, start=1):
                serial_val = line["serial"] or f"SN-{line['product_id']}-{order_id}-{idx}"
                cur.execute(
                    """
                    INSERT INTO order_items (
                        order_id, product_id, variant_id, unit_id,
                        product_name_snapshot, variant_label_snapshot,
                        serial_snapshot, unit_price, quantity, warranty_months
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        order_id,
                        line["product_id"],
                        line.get("variant_id"),
                        line["unit_id"],
                        line["name"],
                        line.get("variant_label", ""),
                        serial_val,
                        line["unit_price"],
                        line["quantity"],
                        line["warranty_months"],
                    ),
                )

            cur.execute(
                """
                INSERT INTO order_status_history (order_id, status, note, changed_by)
                VALUES (%s, 'Chờ xác nhận', 'Khách hàng tạo đơn hàng mới', 'customer')
                """,
                (order_id,),
            )

            return dict(order)


def get_order_detail(
    order_id: int | None = None, order_code: str | None = None
) -> dict[str, Any] | None:
    """Lấy thông tin đơn hàng kèm danh sách sản phẩm và timeline lịch sử trạng thái."""
    if order_id is not None:
        order = fetch_one("SELECT * FROM orders WHERE id = %s", (order_id,))
    elif order_code:
        order = fetch_one("SELECT * FROM orders WHERE order_code = %s", (order_code,))
    else:
        return None

    if not order:
        return None

    items = fetch_all(
        """
        SELECT oi.*, p.slug AS product_slug, p.image_filename, p.mount_type, p.condition
        FROM order_items oi
        LEFT JOIN products p ON p.id = oi.product_id
        WHERE oi.order_id = %s
        ORDER BY oi.id ASC
        """,
        (order["id"],),
    )

    history = fetch_all(
        """
        SELECT * FROM order_status_history
        WHERE order_id = %s
        ORDER BY created_at ASC, id ASC
        """,
        (order["id"],),
    )

    warranties = fetch_all(
        """
        SELECT * FROM warranties
        WHERE order_id = %s
        ORDER BY id ASC
        """,
        (order["id"],),
    )

    return {
        "order": order,
        "items": items,
        "history": history,
        "warranties": warranties,
        "allowed_next": allowed_transitions(order),
    }


def lookup_orders(query: str) -> list[dict[str, Any]]:
    """Tra cứu đơn hàng theo Mã đơn hàng chính xác hoặc Số điện thoại đặt hàng."""
    clean = (query or "").strip()
    if not clean:
        return []
    rows = fetch_all(
        """
        SELECT o.*,
               COALESCE((SELECT SUM(oi.quantity) FROM order_items oi WHERE oi.order_id = o.id), 0) AS item_count,
               COALESCE((SELECT MIN(oi.product_name_snapshot) FROM order_items oi WHERE oi.order_id = o.id), '') AS first_item
        FROM orders o
        WHERE UPPER(o.order_code) = UPPER(%s) OR o.phone = %s
        ORDER BY o.created_at DESC, o.id DESC
        LIMIT 20
        """,
        (clean, clean),
    )
    return rows


def cancel_customer_order(
    *,
    order_code: str,
    phone: str = "",
    customer_id: int | None = None,
) -> dict[str, Any]:
    """Cho phép khách tự hủy đơn hàng đang ở trạng thái 'Chờ xác nhận' (hoàn kho & trả Serial)."""
    order = fetch_one("SELECT * FROM orders WHERE order_code = %s", (order_code.strip(),))
    if not order:
        raise OrderError(f"Không tìm thấy đơn hàng {order_code}.")
    if order["status"] != "Chờ xác nhận":
        raise OrderError(
            f"Đơn {order['order_code']} hiện ở trạng thái '{order['status']}', chỉ hủy được khi còn 'Chờ xác nhận'."
        )
    owner_ok = (customer_id is not None and order.get("customer_id") == customer_id) or (
        phone.strip() and phone.strip() == str(order.get("phone") or "").strip()
    )
    if not owner_ok:
        raise OrderError("Số điện thoại xác nhận không khớp với người đặt đơn.")

    return transition_order_status(
        order_id=order["id"],
        new_status="Đã huỷ",
        note="Khách hàng tự hủy đơn trực tuyến",
        changed_by="customer",
    )


def mask_person_name(name: str | None) -> str:
    """Che một phần họ tên khi hiển thị tra cứu công khai."""
    parts = [p for p in str(name or "").strip().split() if p]
    if not parts:
        return "***"
    if len(parts) == 1:
        w = parts[0]
        return (w[0] + "***") if len(w) > 1 else "***"
    if len(parts) == 2:
        return f"{parts[0]} {parts[1][0]}***"
    return f"{parts[0]} {'*** ' * (len(parts) - 2)}{parts[-1]}"


def mask_phone(phone: str | None) -> str:
    """Che phần giữa số điện thoại (ví dụ: 038****391)."""
    clean = str(phone or "").strip()
    if len(clean) >= 7:
        return f"{clean[:3]}****{clean[-3:]}"
    if len(clean) >= 4:
        return f"{clean[0]}***{clean[-2:]}"
    return "****"


def mask_shipping_address(order: dict[str, Any]) -> str:
    """Che số nhà/tên đường cụ thể khi chưa xác thực chủ đơn; giữ tên Phường/Tỉnh."""
    if order.get("delivery_method") == "pickup":
        return str(order.get("shipping_address") or "Nhận tại cửa hàng")
    ward = str(order.get("shipping_ward") or "").strip()
    prov = str(order.get("shipping_province") or "").strip()
    if ward and prov:
        return f"***, {ward}, {prov}"
    raw = str(order.get("shipping_address") or "").strip()
    if "," in raw:
        _, rest = raw.split(",", 1)
        return f"***, {rest.strip()}"
    return "*** (địa chỉ chi tiết được ẩn ở chế độ công khai)"


def is_order_owner_verified(
    order: dict[str, Any],
    *,
    customer_user: dict[str, Any] | None = None,
    recent_orders: list[str] | None = None,
    verify_phone: str = "",
) -> bool:
    """Kiểm tra người xem có quyền xem đầy đủ PII của đơn hàng hay không."""
    order_code = str(order.get("order_code") or "").strip()
    order_phone = str(order.get("phone") or "").strip()
    if customer_user:
        if order.get("customer_id") is not None and order.get("customer_id") == customer_user.get(
            "id"
        ):
            return True
        if order_phone and order_phone == str(customer_user.get("phone") or "").strip():
            return True
    if order_code and order_code in (recent_orders or []):
        return True
    vphone = (verify_phone or "").strip()
    if vphone and order_phone:
        if vphone == order_phone:
            return True
        if len(vphone) == 4 and order_phone.endswith(vphone):
            return True
    return False


def present_order_for_viewer(
    order: dict[str, Any],
    *,
    verified: bool,
) -> dict[str, Any]:
    """Chuẩn bị bản sao đơn hàng để render UI hoặc JSON an toàn theo mức xác thực."""
    view = dict(order)
    if verified:
        view["pii_masked"] = False
        return view
    view["customer_name"] = mask_person_name(order.get("customer_name"))
    view["phone"] = mask_phone(order.get("phone"))
    view["email"] = ""
    view["shipping_street"] = ""
    view["shipping_address"] = mask_shipping_address(order)
    view["pii_masked"] = True
    return view


def switch_unpaid_order_payment_method(
    *,
    order_code: str,
    new_payment_method: str,
    phone: str = "",
    customer_id: int | None = None,
    trusted_session: bool = False,
) -> dict[str, Any]:
    """Cho phép chuyển đổi COD <-> Chuyển khoản khi đơn còn Chờ xác nhận và chưa thanh toán."""
    clean_code = (order_code or "").strip().upper()
    target_method = (new_payment_method or "").strip()
    if target_method not in ("cod", "bank_transfer"):
        raise OrderError("Chỉ hỗ trợ chuyển đổi qua lại giữa COD và Chuyển khoản ngân hàng.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE order_code = %s FOR UPDATE", (clean_code,))
            order = cur.fetchone()
            if not order:
                raise OrderError(f"Không tìm thấy đơn hàng {order_code}.")
            if order["status"] != "Chờ xác nhận":
                raise OrderError(
                    "Chỉ đổi được phương thức thanh toán khi đơn còn ở trạng thái 'Chờ xác nhận'."
                )
            if (order.get("payment_status") or "unpaid") != "unpaid":
                raise OrderError("Đơn hàng đã phát sinh thanh toán, không thể đổi phương thức.")
            if order.get("hold_until") and order["hold_until"] <= datetime.now(
                order["hold_until"].tzinfo
            ):
                raise OrderError("Đơn đã hết hạn giữ hàng.")
            if order.get("payment_method") == "deposit_store":
                raise OrderError("Đơn đặt cọc giữ máy tại quầy không thể chuyển sang COD miễn cọc.")

            clean_phone = (phone or "").strip()
            owner_match = bool(
                trusted_session
                or (customer_id is not None and order.get("customer_id") == customer_id)
                or (clean_phone and clean_phone == str(order.get("phone") or "").strip())
            )
            if not owner_match:
                raise OrderError(
                    "Vui lòng nhập đúng số điện thoại đặt hàng để đổi phương thức thanh toán."
                )

            if order.get("payment_method") == target_method:
                return dict(order)

            cur.execute(
                """
                UPDATE orders
                SET payment_method = %s, deposit_amount = 0, updated_at = NOW(),
                    hold_until = NOW() + %s * INTERVAL '1 minute'
                WHERE id = %s
                RETURNING *
                """,
                (
                    target_method,
                    current_app.config["ORDER_HOLD_MINUTES"] if target_method != "cod" else None,
                    order["id"],
                ),
            )
            updated = cur.fetchone()
            label = (
                "Thanh toán khi nhận hàng (COD)"
                if target_method == "cod"
                else "Chuyển khoản ngân hàng / SePay"
            )
            cur.execute(
                """
                INSERT INTO order_status_history (order_id, status, note, changed_by)
                VALUES (%s, %s, %s, 'customer')
                """,
                (
                    order["id"],
                    order["status"],
                    f"Khách hàng đổi phương thức thanh toán sang: {label}",
                ),
            )
            return dict(updated)


def list_orders(
    *,
    status_tab: str = "all",
    q: str = "",
    page: int = 1,
    per_page: int = 10,
) -> dict[str, Any]:
    """Liệt kê đơn hàng có thống kê theo trạng thái, tìm kiếm và phân trang."""
    group_rows = fetch_all("SELECT status, COUNT(*) AS cnt FROM orders GROUP BY status")
    status_counts = {r["status"]: int(r["cnt"]) for r in group_rows}
    total_all = sum(status_counts.values())

    clauses: list[str] = []
    params: list[Any] = []
    if status_tab != "all":
        clauses.append("status = %s")
        params.append(status_tab)

    if q:
        clauses.append("(order_code ILIKE %s OR customer_name ILIKE %s OR phone ILIKE %s)")
        like_q = f"%{q}%"
        params.extend([like_q, like_q, like_q])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    agg = fetch_one(
        f"""
        SELECT COUNT(*) AS cnt, COALESCE(SUM(total_amount), 0) AS total_value
        FROM orders {where_sql}
        """,
        tuple(params),
    )
    filtered_count = int(agg["cnt"]) if agg else 0
    filtered_value = int(agg["total_value"]) if agg else 0

    total_pages = max(1, (filtered_count + per_page - 1) // per_page)
    safe_page = max(1, min(page, total_pages))
    offset = (safe_page - 1) * per_page

    items = fetch_all(
        f"""
        SELECT * FROM orders
        {where_sql}
        ORDER BY created_at DESC, id DESC
        LIMIT %s OFFSET %s
        """,
        tuple(params + [per_page, offset]),
    )

    return {
        "items": items,
        "status_counts": status_counts,
        "total_all": total_all,
        "filtered_count": filtered_count,
        "filtered_value": filtered_value,
        "page": safe_page,
        "total_pages": total_pages,
        "has_prev": safe_page > 1,
        "has_next": safe_page < total_pages,
    }


def transition_order_status(
    *,
    order_id: int,
    new_status: str,
    note: str = "",
    changed_by: str = "admin",
) -> dict[str, Any]:
    """
    Chuyển trạng thái đơn hàng theo State Machine hợp lệ:
    - Chuyển sang 'Đã huỷ': hoàn trả tồn kho products và mở khóa serial product_units
    - Chuyển sang 'Hoàn tất': đánh dấu serial là 'sold' và tự động phát hành phiếu bảo hành
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE id = %s FOR UPDATE", (order_id,))
            order = cur.fetchone()
            if not order:
                raise OrderError(f"Không tìm thấy đơn hàng #{order_id}.")

            return _transition(cur, order, new_status, note, changed_by)


def expire_unpaid_orders(limit=100):
    """Release overdue reservations in the same transaction as the status change."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM orders WHERE hold_until <= NOW() AND status = 'Chờ xác nhận'
                AND payment_status = 'unpaid' AND paid_amount = 0
                AND payment_method IN ('deposit_store', 'bank_transfer')
                ORDER BY hold_until LIMIT %s FOR UPDATE SKIP LOCKED
            """,
                (limit,),
            )
            expired = list(cur.fetchall())
            for order in expired:
                _transition(cur, order, "Đã huỷ", "Hết thời gian chờ thanh toán", "system")
            return len(expired)


def _individual_items(cur, items):
    """Split legacy multi-device lines only when fulfilling the order."""
    for item in items:
        yield item
        if item["quantity"] <= 1 or not item["warranty_months"]:
            continue
        cur.execute("UPDATE order_items SET quantity=1 WHERE id=%s", (item["id"],))
        cur.execute(
            """
            INSERT INTO order_items (order_id,product_id,variant_id,product_name_snapshot,
                variant_label_snapshot,gifts_snapshot,serial_snapshot,unit_price,quantity,warranty_months)
            SELECT order_id,product_id,variant_id,product_name_snapshot,variant_label_snapshot,
                gifts_snapshot,concat('LEGACY-',id,'-',n),unit_price,1,warranty_months
            FROM order_items CROSS JOIN generate_series(2,%s) n WHERE id=%s RETURNING *
        """,
            (item["quantity"], item["id"]),
        )
        yield from cur.fetchall()


def _transition(cur, order, new_status, note, changed_by):
    order_id = order["id"]
    current_status = order["status"]
    if changed_by == "customer" and (current_status != "Chờ xác nhận" or order.get("paid_amount")):
        raise OrderError("Đơn đã xử lý hoặc đã nhận tiền, vui lòng liên hệ cửa hàng.")
    allowed = allowed_transitions(order)
    if new_status in VALID_TRANSITIONS.get(current_status, []) and new_status not in allowed:
        raise OrderError("Chưa thu đủ tiền cho bước xử lý này.")
    if new_status not in allowed:
        raise OrderError(f"Không thể chuyển từ '{current_status}' sang '{new_status}'.")

    cur.execute(
        "SELECT * FROM order_items WHERE order_id = %s ORDER BY id ASC",
        (order_id,),
    )
    items = list(cur.fetchall())

    if new_status == "Đã huỷ":
        for item in sorted(items, key=lambda row: str(row["product_id"])):
            cur.execute(
                "UPDATE products SET stock = stock + %s WHERE id = %s",
                (item["quantity"], item["product_id"]),
            )
            if item.get("variant_id"):
                cur.execute(
                    "UPDATE product_variants SET stock = stock + %s WHERE id = %s",
                    (item["quantity"], item["variant_id"]),
                )
            if item["unit_id"]:
                cur.execute(
                    "UPDATE product_units SET status = 'available' WHERE id = %s",
                    (item["unit_id"],),
                )
        cur.execute(
            "UPDATE warranties SET status = 'void' WHERE order_id = %s",
            (order_id,),
        )

    elif new_status == "Hoàn tất":
        today = date.today()
        for item in _individual_items(cur, items):
            if item["unit_id"]:
                cur.execute(
                    "UPDATE product_units SET status = 'sold' WHERE id = %s",
                    (item["unit_id"],),
                )

            # Tự động kích hoạt phiếu bảo hành nếu sản phẩm có hạn bảo hành > 0
            if int(item["warranty_months"]) > 0:
                cur.execute(
                    "SELECT id FROM warranties WHERE order_item_id = %s",
                    (item["id"],),
                )
                if cur.fetchone() is None:
                    end_date = warranty_end(today, int(item["warranty_months"]))
                    cur.execute(
                        """
                        INSERT INTO warranties (
                            warranty_code, order_id, order_item_id, product_id,
                            serial_number, customer_name, customer_phone,
                            start_date, end_date, status, note
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s)
                        """,
                        (
                            _generate_warranty_code(item["id"]),
                            order_id,
                            item["id"],
                            item["product_id"],
                            item["serial_snapshot"] or f"SN-{item['product_id']}-{order_id}",
                            order["customer_name"],
                            order["phone"],
                            today,
                            end_date,
                            f"Bảo hành {item['warranty_months']} tháng",
                        ),
                    )

    cur.execute(
        """
        UPDATE orders
        SET status = %s, updated_at = NOW(), hold_until = NULL
        WHERE id = %s
        RETURNING *
        """,
        (new_status, order_id),
    )
    updated = cur.fetchone()

    cur.execute(
        """
        INSERT INTO order_status_history (order_id, status, note, changed_by)
        VALUES (%s, %s, %s, %s)
        """,
        (
            order_id,
            new_status,
            note.strip() or f"Chuyển trạng thái sang '{new_status}'",
            changed_by,
        ),
    )

    return dict(updated)


def assign_order_item_serial(
    *,
    order_id: int,
    item_id: int,
    serial_number: str,
) -> str:
    """Gán hoặc cập nhật mã Serial Number thực tế cho 1 dòng sản phẩm trong đơn hàng (UC09)."""
    sn = (serial_number or "").strip().upper()
    if not sn:
        raise OrderError("Vui lòng nhập số Serial hợp lệ.")

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT oi.id, oi.unit_id, oi.serial_snapshot FROM order_items oi
                   JOIN orders o ON o.id=oi.order_id
                   WHERE oi.id = %s AND oi.order_id = %s AND o.status <> 'Đã huỷ'
                   FOR UPDATE OF o, oi""",
                (item_id, order_id),
            )
            item = cur.fetchone()
            if not item:
                raise OrderError("Không tìm thấy sản phẩm trong đơn hàng.")
            if item.get("unit_id") and item["serial_snapshot"].upper() != sn:
                raise OrderError("Serial đã liên kết với thiết bị trong kho, không thể ghi đè.")
            if not item.get("unit_id"):
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (sn,))
                cur.execute(
                    """
                    SELECT 1 FROM order_items i JOIN orders o ON o.id=i.order_id
                    WHERE i.id<>%s AND upper(i.serial_snapshot)=%s AND o.status<>'Đã huỷ'
                    UNION ALL SELECT 1 FROM product_units WHERE upper(serial_number)=%s LIMIT 1
                """,
                    (item_id, sn, sn),
                )
                if cur.fetchone():
                    raise OrderError("Serial đã được dùng cho thiết bị khác.")
            if len(sn) > 80:
                raise OrderError("Serial tối đa 80 ký tự.")

            cur.execute(
                "UPDATE order_items SET serial_snapshot = %s WHERE id = %s",
                (sn, item_id),
            )
            cur.execute(
                "UPDATE warranties SET serial_number = %s WHERE order_item_id = %s",
                (sn, item_id),
            )
            return sn
