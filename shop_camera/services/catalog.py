"""Nghiệp vụ danh mục, sản phẩm, biến thể Kit/Ngàm, bộ lọc thông số, đánh giá và so sánh máy ảnh."""

import json
import re
import unicodedata
from typing import Any

from shop_camera.db import execute_sql, fetch_all, fetch_one


def slugify_vn(text: str) -> str:
    """Chuyển chuỗi tiếng Việt có dấu thành slug ASCII an toàn cho URL."""
    text = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text.lower()).strip("-")
    return slug or "san-pham"


def _parse_json_field(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default
    return raw


def _hydrate_product(item: dict[str, Any]) -> dict[str, Any]:
    if "sellable_stock" in item:
        item["stock"] = item.pop("sellable_stock")
    item["specs"] = _parse_json_field(item.get("specs"), {})
    item["gifts_json"] = _parse_json_field(item.get("gifts_json"), [])
    item["highlights_json"] = _parse_json_field(item.get("highlights_json"), [])
    item["avg_rating"] = float(item.get("avg_rating") or 0.0)
    item["review_count"] = int(item.get("review_count") or 0)
    return item


def list_brands() -> list[dict[str, Any]]:
    """Lấy danh sách hãng kèm số lượng sản phẩm đang bán."""
    return fetch_all(
        """
        SELECT b.id, b.name, b.slug, b.country, b.description,
               COUNT(p.id) AS product_count
        FROM brands b
        LEFT JOIN products p ON p.brand_id = b.id AND p.is_active = TRUE
        GROUP BY b.id
        ORDER BY product_count DESC, b.name ASC
        """
    )


def list_categories() -> list[dict[str, Any]]:
    """Lấy danh sách danh mục kèm số lượng sản phẩm đang bán."""
    return fetch_all(
        """
        SELECT c.id, c.name, c.slug, c.description,
               COUNT(p.id) AS product_count
        FROM categories c
        LEFT JOIN products p ON p.category_id = c.id AND p.is_active = TRUE
        GROUP BY c.id
        ORDER BY product_count DESC, c.id ASC
        """
    )


def list_mount_types() -> list[str]:
    """Lấy danh sách các chuẩn ngàm hiện có từ cả sản phẩm và biến thể đa ngàm."""
    rows = fetch_all(
        """
        SELECT DISTINCT mount_val AS mount_type
        FROM (
            SELECT mount_type AS mount_val FROM products WHERE is_active = TRUE AND mount_type <> ''
            UNION
            SELECT mount_code AS mount_val FROM product_variants WHERE is_active = TRUE AND mount_code <> ''
        ) m
        ORDER BY mount_val ASC
        """
    )
    return [r.get("mount_type") or r.get("mount_val", "") for r in rows if (r.get("mount_type") or r.get("mount_val"))]


def search_products(
    *,
    q: str = "",
    category_slug: str = "",
    brand_slug: str = "",
    mount_type: str = "",
    condition: str = "",
    origin_type: str = "",
    min_price: int | None = None,
    max_price: int | None = None,
    has_video: bool = False,
    sort: str = "newest",
    page: int = 1,
    per_page: int = 12,
    active_only: bool = True,
    stock_filter: str = "all",
) -> dict[str, Any]:
    """Truy vấn danh sách sản phẩm phân trang và lọc đa điều kiện (gồm biến thể đa ngàm)."""
    clauses: list[str] = []
    params: list[Any] = []

    if active_only:
        clauses.append("p.is_active = TRUE")

    if q:
        clauses.append("(p.name ILIKE %s OR p.sku ILIKE %s OR b.name ILIKE %s OR p.mount_type ILIKE %s)")
        like_q = f"%{q}%"
        params.extend([like_q, like_q, like_q, like_q])

    if category_slug:
        clauses.append("c.slug = %s")
        params.append(category_slug)

    if brand_slug:
        clauses.append("b.slug = %s")
        params.append(brand_slug)

    if mount_type:
        clauses.append(
            "(p.mount_type = %s OR EXISTS ("
            "SELECT 1 FROM product_variants pv "
            "WHERE pv.product_id = p.id AND pv.is_active = TRUE AND pv.mount_code = %s))"
        )
        params.extend([mount_type, mount_type])

    if condition in ("new", "used"):
        clauses.append("p.condition = %s")
        params.append(condition)

    if origin_type in ("official_new", "imported_new", "used"):
        clauses.append("p.origin_type = %s")
        params.append(origin_type)

    if min_price is not None:
        clauses.append("p.price >= %s")
        params.append(min_price)

    if max_price is not None:
        clauses.append("p.price <= %s")
        params.append(max_price)

    if has_video:
        clauses.append("p.video_url <> ''")

    if stock_filter == "in_stock":
        clauses.append("p.sellable_stock > 2")
    elif stock_filter == "low_stock":
        clauses.append("p.sellable_stock BETWEEN 1 AND 2")
    elif stock_filter == "out_of_stock":
        clauses.append("p.sellable_stock = 0")

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    sort_map = {
        "newest": "p.created_at DESC, p.id DESC",
        "price_asc": "p.is_contact_only ASC, p.price ASC, p.id DESC",
        "price_desc": "p.is_contact_only ASC, p.price DESC, p.id DESC",
        "name_asc": "p.name ASC",
    }
    order_sql = sort_map.get(sort, sort_map["newest"])

    count_row = fetch_one(
        f"""
        SELECT COUNT(*) AS total
        FROM products_available p
        JOIN brands b ON b.id = p.brand_id
        JOIN categories c ON c.id = p.category_id
        {where_sql}
        """,
        tuple(params),
    )
    total = int(count_row["total"]) if count_row else 0
    total_pages = max(1, (total + per_page - 1) // per_page)
    safe_page = max(1, min(page, total_pages))
    offset = (safe_page - 1) * per_page

    items = fetch_all(
        f"""
        SELECT p.*, b.name AS brand_name, b.slug AS brand_slug,
               c.name AS category_name, c.slug AS category_slug,
               COALESCE((SELECT ROUND(AVG(r.rating)::numeric, 1)::float FROM product_reviews r WHERE r.product_id = p.id), 0.0) AS avg_rating,
               COALESCE((SELECT COUNT(*)::int FROM product_reviews r WHERE r.product_id = p.id), 0) AS review_count
        FROM products_available p
        JOIN brands b ON b.id = p.brand_id
        JOIN categories c ON c.id = p.category_id
        {where_sql}
        ORDER BY {order_sql}
        LIMIT %s OFFSET %s
        """,
        tuple(params + [per_page, offset]),
    )

    for item in items:
        _hydrate_product(item)

    return {
        "items": items,
        "total": total,
        "page": safe_page,
        "per_page": per_page,
        "total_pages": total_pages,
        "has_prev": safe_page > 1,
        "has_next": safe_page < total_pages,
    }


def get_product_detail(product_id: int) -> dict[str, Any] | None:
    """Lấy đầy đủ thông tin sản phẩm, biến thể Kit/Ngàm, serial, đánh giá và sản phẩm khớp ngàm."""
    product = fetch_one(
        """
        SELECT p.*, b.name AS brand_name, b.slug AS brand_slug,
               c.name AS category_name, c.slug AS category_slug
        FROM products_available p
        JOIN brands b ON b.id = p.brand_id
        JOIN categories c ON c.id = p.category_id
        WHERE p.id = %s
        """,
        (product_id,),
    )
    if not product:
        return None

    _hydrate_product(product)

    variants = fetch_all(
        """
        SELECT id, product_id, sku, variant_label, mount_code, price, original_price, stock, is_default
        FROM product_variants
        WHERE product_id = %s AND is_active = TRUE
        ORDER BY is_default DESC, id ASC
        """,
        (product_id,),
    )

    for variant in variants:
        variant["stock"] = min(variant["stock"], product["stock"])
    units = fetch_all(
        """
        SELECT id, serial_number, shutter_count, cosmetic_note, status, created_at
        FROM product_units
        WHERE product_id = %s AND status = 'available'
        ORDER BY id ASC
        """,
        (product_id,),
    )

    images = fetch_all(
        """
        SELECT id, filename, is_primary, sort_order
        FROM product_images
        WHERE product_id = %s
        ORDER BY is_primary DESC, sort_order ASC, id ASC
        """,
        (product_id,),
    )

    reviews = fetch_all(
        """
        SELECT id, reviewer_name, rating, comment, order_id, created_at
        FROM product_reviews
        WHERE product_id = %s
        ORDER BY created_at DESC, id DESC
        """,
        (product_id,),
    )

    compatible = get_compatible_products(product)

    return {
        "product": product,
        "variants": variants,
        "units": units,
        "images": images,
        "reviews": reviews,
        "compatible": compatible,
    }


def get_recent_reviews(limit: int = 12) -> list[dict[str, Any]]:
    """Lấy danh sách đánh giá 5 sao mới nhất kèm thông tin sản phẩm để chạy dải đánh giá trang chủ."""
    return fetch_all(
        """
        SELECT pr.id, pr.product_id, pr.reviewer_name, pr.rating, pr.comment, pr.created_at,
               pr.order_id, p.name AS product_name, p.image_filename, p.price, p.is_contact_only,
               p.product_type, b.name AS brand_name, c.slug AS category_slug
        FROM product_reviews pr
        JOIN products p ON p.id = pr.product_id AND p.is_active = TRUE
        JOIN brands b ON b.id = p.brand_id
        JOIN categories c ON c.id = p.category_id
        WHERE pr.rating = 5
        ORDER BY pr.created_at DESC, pr.id DESC
        LIMIT %s
        """,
        (max(1, int(limit)),),
    )


def check_review_eligibility(
    product_id: int,
    *,
    customer_id: int | None = None,
    customer_phone: str = "",
    trusted_codes: list[str] | None = None,
    order_code: str = "",
    verify_phone: str = "",
) -> dict[str, Any]:
    """
    Kiểm tra điều kiện gửi đánh giá: khách bắt buộc phải có đơn hàng chứa sản phẩm ở trạng thái 'Hoàn tất'.
    Ngăn trùng lặp: mỗi đơn hàng 'Hoàn tất' chỉ được đánh giá 1 lần cho mỗi sản phẩm trong đơn.
    """
    clean_code = order_code.strip().upper()
    clean_vphone = re.sub(r"[^0-9]", "", verify_phone.strip())
    clean_cphone = re.sub(r"[^0-9]", "", customer_phone.strip())
    codes = [str(c).strip().upper() for c in (trusted_codes or []) if str(c).strip()]

    candidates: list[dict[str, Any]] = []
    base_sql = """
        SELECT o.id, o.order_code, o.customer_id, o.customer_name, o.phone,
               pr.id AS existing_review_id
        FROM orders o
        JOIN order_items oi ON oi.order_id = o.id
        LEFT JOIN product_reviews pr
               ON pr.order_id = o.id AND pr.product_id = oi.product_id
        WHERE oi.product_id = %s
          AND o.status = 'Hoàn tất'
    """

    if clean_code and clean_vphone:
        candidates = fetch_all(
            base_sql
            + """
              AND UPPER(o.order_code) = %s
              AND regexp_replace(o.phone, '[^0-9]', '', 'g') = %s
            ORDER BY (pr.id IS NULL) DESC, o.created_at DESC
            """,
            (product_id, clean_code, clean_vphone),
        )
        if not candidates:
            return {
                "allowed": False,
                "already_reviewed": False,
                "order_id": None,
                "order_code": "",
                "customer_id": customer_id,
                "customer_name": "",
                "reason": "Không tìm thấy đơn hàng 'Hoàn tất' nào khớp mã đơn và SĐT cho sản phẩm này.",
            }
    elif customer_id is not None or clean_cphone or codes:
        owner_clauses: list[str] = []
        params: list[Any] = [product_id]
        if customer_id is not None:
            owner_clauses.append("o.customer_id = %s")
            params.append(int(customer_id))
        if clean_cphone:
            owner_clauses.append("regexp_replace(o.phone, '[^0-9]', '', 'g') = %s")
            params.append(clean_cphone)
        if codes:
            owner_clauses.append("UPPER(o.order_code) = ANY(%s)")
            params.append(codes)

        candidates = fetch_all(
            base_sql
            + f" AND ({' OR '.join(owner_clauses)})"
            + " ORDER BY (pr.id IS NULL) DESC, o.created_at DESC",
            tuple(params),
        )

    if not candidates:
        return {
            "allowed": False,
            "already_reviewed": False,
            "order_id": None,
            "order_code": "",
            "customer_id": customer_id,
            "customer_name": "",
            "reason": "Chỉ khách hàng đã mua sản phẩm và có đơn hàng 'Hoàn tất' mới được gửi đánh giá.",
        }

    for row in candidates:
        if row.get("existing_review_id") is None:
            return {
                "allowed": True,
                "already_reviewed": False,
                "order_id": int(row["id"]),
                "order_code": row["order_code"],
                "customer_id": row.get("customer_id") or customer_id,
                "customer_name": row.get("customer_name") or "",
                "reason": "",
            }

    first_row = candidates[0]
    return {
        "allowed": False,
        "already_reviewed": True,
        "order_id": int(first_row["id"]),
        "order_code": first_row["order_code"],
        "customer_id": first_row.get("customer_id") or customer_id,
        "customer_name": first_row.get("customer_name") or "",
        "reason": f"Bạn đã gửi đánh giá cho sản phẩm này từ đơn hàng {first_row['order_code']}.",
    }


def add_product_review(
    product_id: int,
    reviewer_name: str,
    rating: int,
    comment: str,
    *,
    order_id: int | None = None,
    customer_id: int | None = None,
) -> int:
    """Lưu đánh giá sản phẩm (1–5 sao) gắn với đơn hàng hoàn tất."""
    safe_rating = max(1, min(5, int(rating)))
    row = execute_sql(
        """
        INSERT INTO product_reviews (product_id, order_id, customer_id, reviewer_name, rating, comment)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (product_id, order_id, customer_id, reviewer_name.strip(), safe_rating, comment.strip()),
    )
    return int(row["id"])


def get_compatible_products(product: dict[str, Any], limit: int = 4) -> list[dict[str, Any]]:
    """
    Tìm sản phẩm tương thích dựa trên loại và ngàm ống kính (mount_type):
    - Body/Combo -> Gợi ý Lens cùng mount_type + phụ kiện Universal
    - Lens -> Gợi ý Body/Combo cùng mount_type
    """
    p_type = product.get("product_type")
    mount = product.get("mount_type", "")
    pid = product["id"]

    if p_type in ("body", "combo") and mount and mount != "Universal":
        return fetch_all(
            """
            SELECT p.id, p.name, p.price, p.condition, p.mount_type, p.sellable_stock AS stock, p.image_filename,
                   p.product_type, p.is_contact_only, b.name AS brand_name, c.slug AS category_slug
            FROM products_available p
            JOIN brands b ON b.id = p.brand_id
            JOIN categories c ON c.id = p.category_id
            WHERE p.is_active = TRUE AND p.id <> %s
              AND ((p.product_type = 'lens' AND p.mount_type = %s) OR p.mount_type = 'Universal')
            ORDER BY (p.product_type = 'lens') DESC, p.sellable_stock DESC
            LIMIT %s
            """,
            (pid, mount, limit),
        )

    if p_type == "lens" and mount and mount != "Universal":
        return fetch_all(
            """
            SELECT p.id, p.name, p.price, p.condition, p.mount_type, p.sellable_stock AS stock, p.image_filename,
                   p.product_type, p.is_contact_only, b.name AS brand_name, c.slug AS category_slug
            FROM products_available p
            JOIN brands b ON b.id = p.brand_id
            JOIN categories c ON c.id = p.category_id
            WHERE p.is_active = TRUE AND p.id <> %s
              AND p.product_type IN ('body', 'combo') AND p.mount_type = %s
            ORDER BY p.sellable_stock DESC
            LIMIT %s
            """,
            (pid, mount, limit),
        )

    return []


def get_compare_products(product_ids: list[int]) -> dict[str, Any]:
    """Lấy tối đa 3 sản phẩm để so sánh thông số kỹ thuật song song."""
    clean_ids: list[int] = []
    for pid in product_ids:
        if isinstance(pid, int) and pid > 0 and pid not in clean_ids:
            clean_ids.append(pid)
        if len(clean_ids) >= 3:
            break

    if not clean_ids:
        return {"products": [], "spec_keys": []}

    rows = fetch_all(
        """
        SELECT p.*, b.name AS brand_name, c.name AS category_name, c.slug AS category_slug
        FROM products_available p
        JOIN brands b ON b.id = p.brand_id
        JOIN categories c ON c.id = p.category_id
        WHERE p.id = ANY(%s)
        """,
        (clean_ids,),
    )
    row_map = {r["id"]: r for r in rows}
    ordered = [row_map[i] for i in clean_ids if i in row_map]

    spec_keys: list[str] = []
    for item in ordered:
        _hydrate_product(item)
        for k in (item.get("specs") or {}).keys():
            if k not in spec_keys:
                spec_keys.append(k)

    return {"products": ordered, "spec_keys": spec_keys}
