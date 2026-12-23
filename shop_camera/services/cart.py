"""Nghiệp vụ giỏ hàng theo Session: lấy giá & tồn kho live từ PostgreSQL (hỗ trợ biến thể Kit/Ngàm)."""

from typing import Any

from flask import current_app

from shop_camera.db import fetch_all


def parse_cart_key(raw_key: Any) -> tuple[int, int | None] | None:
    """Tách key giỏ hàng dạng 'pid' hoặc 'pid:variant_id' thành bộ số nguyên hợp lệ."""
    try:
        s = str(raw_key).strip()
        if ":" in s:
            pid_s, vid_s = s.split(":", 1)
            pid, vid = int(pid_s), int(vid_s)
            return (pid, vid) if pid > 0 and vid > 0 else None
        pid = int(s)
        return (pid, None) if pid > 0 else None
    except (TypeError, ValueError):
        return None


def make_cart_key(product_id: int, variant_id: int | None = None) -> str:
    return f"{product_id}:{variant_id}" if variant_id else str(product_id)


def _calc_shipping_and_deposit(
    subtotal: int,
    delivery_method: str = "ship",
    payment_method: str = "cod",
) -> tuple[int, int]:
    """Tính phí vận chuyển bảo hiểm và số tiền cọc giữ máy theo chính sách cửa hàng."""
    if subtotal == 0 or delivery_method == "pickup":
        shipping_fee = 0
    elif subtotal >= current_app.config["FREE_SHIP_THRESHOLD"]:
        shipping_fee = 0
    else:
        shipping_fee = current_app.config["INSURED_SHIPPING_FEE"]

    grand = subtotal + shipping_fee
    deposit_amount = 0
    if grand > 0 and payment_method == "deposit_store":
        deposit_amount = int(grand * current_app.config["DEPOSIT_RATE"] + 0.5)

    return shipping_fee, deposit_amount


def check_mount_compatibility(items: list[dict[str, Any]]) -> list[str]:
    """Kiểm tra tương thích ngàm ống kính giữa Body và Lens đang nằm trong giỏ hàng."""
    body_mounts = {
        it.get("mount_code") or it["product"]["mount_type"]
        for it in items
        if it["product"]["product_type"] in ("body", "combo")
        and (it.get("mount_code") or it["product"]["mount_type"]) not in ("", "Universal")
    }
    lens_mounts = {
        it.get("mount_code") or it["product"]["mount_type"]
        for it in items
        if it["product"]["product_type"] == "lens"
        and (it.get("mount_code") or it["product"]["mount_type"]) not in ("", "Universal")
    }

    warnings: list[str] = []
    if body_mounts and lens_mounts:
        mismatched = lens_mounts - body_mounts
        if mismatched:
            warnings.append(
                f"Cảnh báo ngàm: Giỏ hàng đang có thân máy ngàm {', '.join(sorted(body_mounts))} "
                f"nhưng ống kính lại thuộc ngàm {', '.join(sorted(mismatched))}. "
                "Vui lòng kiểm tra kỹ hoặc trang bị thêm ngàm chuyển (Adapter)!"
            )
    return warnings


def get_cart_details(
    raw_cart: dict[str, int],
    delivery_method: str = "ship",
    payment_method: str = "cod",
) -> dict[str, Any]:
    """
    Truy vấn giá & tồn kho thực tế từ PostgreSQL cho giỏ hàng Session.
    Hỗ trợ cả khóa truyền thống 'product_id' lẫn 'product_id:variant_id'.
    """
    parsed: list[tuple[str, int, int | None, int]] = []
    product_ids: list[int] = []
    variant_ids: list[int] = []

    for k, v in (raw_cart or {}).items():
        pair = parse_cart_key(k)
        if not pair:
            continue
        try:
            qty = int(v)
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        pid, vid = pair
        norm_key = make_cart_key(pid, vid)
        parsed.append((norm_key, pid, vid, qty))
        if pid not in product_ids:
            product_ids.append(pid)
        if vid and vid not in variant_ids:
            variant_ids.append(vid)

    if not parsed:
        return {
            "items": [],
            "updated_session_cart": {},
            "subtotal": 0,
            "shipping_fee": 0,
            "deposit_amount": 0,
            "grand_total": 0,
            "total_qty": 0,
            "mount_warnings": [],
        }

    rows = fetch_all(
        """
        SELECT p.*, b.name AS brand_name, c.name AS category_name
        FROM products_available p
        JOIN brands b ON b.id = p.brand_id
        JOIN categories c ON c.id = p.category_id
        WHERE p.id = ANY(%s) AND p.is_active = TRUE
        """,
        (product_ids,),
    )
    row_map = {r["id"]: r for r in rows}

    variant_map: dict[int, dict[str, Any]] = {}
    if variant_ids:
        vrows = fetch_all(
            """
            SELECT id, product_id, sku, variant_label, mount_code, price, stock
            FROM product_variants
            WHERE id = ANY(%s) AND is_active = TRUE
            """,
            (variant_ids,),
        )
        variant_map = {v["id"]: v for v in vrows}

    items: list[dict[str, Any]] = []
    updated_session_cart: dict[str, int] = {}
    subtotal = 0
    total_qty = 0

    remaining = {}
    for norm_key, pid, vid, req_qty in parsed:
        product = row_map.get(pid)
        if not product or product.get("is_contact_only"):
            continue

        variant = variant_map.get(vid) if vid else None
        if vid and (not variant or variant["product_id"] != pid):
            continue

        avail_stock = int(variant["stock"] if variant else product["stock"])
        avail_stock = min(avail_stock, remaining.setdefault(pid, int(product.get("sellable_stock", product["stock"]))))
        if avail_stock <= 0:
            continue

        actual_qty = min(req_qty, avail_stock)
        unit_price = int(variant["price"] if variant else product["price"])
        if unit_price <= 0:
            continue

        remaining[pid] -= actual_qty
        line_total = unit_price * actual_qty
        subtotal += line_total
        total_qty += actual_qty
        updated_session_cart[norm_key] = actual_qty

        items.append(
            {
                "key": norm_key,
                "product": product,
                "variant": variant,
                "variant_id": variant["id"] if variant else None,
                "variant_label": variant["variant_label"] if variant else "",
                "mount_code": (variant.get("mount_code") if variant else "") or product["mount_type"],
                "quantity": actual_qty,
                "unit_price": unit_price,
                "line_total": line_total,
                "is_max": actual_qty >= avail_stock,
                "adjusted": actual_qty < req_qty,
            }
        )

    shipping_fee, deposit_amount = _calc_shipping_and_deposit(
        subtotal, delivery_method=delivery_method, payment_method=payment_method
    )
    grand_total = subtotal + shipping_fee
    mount_warnings = check_mount_compatibility(items)

    return {
        "items": items,
        "updated_session_cart": updated_session_cart,
        "subtotal": subtotal,
        "shipping_fee": shipping_fee,
        "deposit_amount": deposit_amount,
        "grand_total": grand_total,
        "total_qty": total_qty,
        "mount_warnings": mount_warnings,
    }
