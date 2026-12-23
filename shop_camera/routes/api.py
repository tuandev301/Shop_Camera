"""Blueprint REST API v1 (/api/v1/...) & Tài liệu Swagger OpenAPI (/api/docs)."""

import hmac
from functools import wraps

from flask import Blueprint, current_app, jsonify, render_template, request, url_for

from shop_camera.db import check_db_health
from shop_camera.services.admin import (
    AdminBusinessError,
    create_product,
    delete_product,
    update_product,
)
from shop_camera.services.catalog import (
    get_compare_products,
    get_product_detail,
    list_brands,
    list_categories,
    search_products,
)
from shop_camera.services.locations import list_provinces, list_wards
from shop_camera.services.orders import (
    OrderError,
    create_order,
    get_order_detail,
    mask_person_name,
    mask_phone,
    present_order_for_viewer,
    transition_order_status,
)
from shop_camera.services.sepay import SepayError, process_sepay_ipn
from shop_camera.services.warranty import (
    ServiceTicketError,
    create_service_ticket,
    lookup_service_tickets,
    lookup_warranties,
    update_service_ticket,
)

api_bp = Blueprint("api", __name__)


def api_key_required(view):
    """Xác thực API Key qua header X-API-Key cho các endpoint thay đổi dữ liệu quản trị."""

    @wraps(view)
    def wrapped(*args, **kwargs):
        provided = request.headers.get("X-API-Key", "")
        expected = current_app.config.get("ADMIN_API_KEY", "")
        if not provided or provided != expected:
            return jsonify({"error": "Unauthorized: Thiếu hoặc sai header X-API-Key."}), 401
        return view(*args, **kwargs)

    return wrapped


@api_bp.route("/healthz")
def healthz():
    """Liveness probe nhanh cho Render (không chạm DB để tránh restart dây chuyền)."""
    return jsonify({"status": "ok"}), 200


@api_bp.route("/api/v1/health")
def api_health():
    """Kiểm tra trạng thái dịch vụ và kết nối PostgreSQL."""
    try:
        db_ok = check_db_health()
    except Exception as exc:
        return jsonify({"status": "error", "database": "disconnected", "detail": str(exc)}), 503
    return jsonify({"status": "ok", "database": "connected" if db_ok else "unknown"})


@api_bp.route("/api/v1/brands")
def api_brands():
    """Lấy danh sách hãng sản xuất."""
    return jsonify({"items": list_brands()})


@api_bp.route("/api/v1/categories")
def api_categories():
    """Lấy danh sách danh mục."""
    return jsonify({"items": list_categories()})


@api_bp.route("/api/v1/locations/provinces")
def api_location_provinces():
    """Danh sách Tỉnh/Thành phố hành chính 2 cấp Việt Nam (provinces.open-api.vn/api/v2)."""
    return jsonify({"items": list_provinces()})


@api_bp.route("/api/v1/locations/provinces/<int:province_code>/wards")
def api_location_wards(province_code: int):
    """Danh sách Phường/Xã theo mã Tỉnh/Thành phố."""
    if province_code <= 0:
        return jsonify({"error": "Mã tỉnh/thành phố không hợp lệ."}), 400
    return jsonify({"province_code": province_code, "items": list_wards(province_code)})


@api_bp.route("/api/v1/products")
def api_products():
    """Lấy danh sách sản phẩm hỗ trợ lọc và phân trang."""
    page = request.args.get("page", 1, type=int)
    per_page = min(50, request.args.get("per_page", 12, type=int) or 12)
    result = search_products(
        q=request.args.get("q", "").strip(),
        category_slug=request.args.get("category", "").strip(),
        brand_slug=request.args.get("brand", "").strip(),
        mount_type=request.args.get("mount", "").strip(),
        condition=request.args.get("condition", "").strip(),
        min_price=request.args.get("min_price", type=int),
        max_price=request.args.get("max_price", type=int),
        sort=request.args.get("sort", "newest"),
        page=page,
        per_page=per_page,
    )
    return jsonify(result)


@api_bp.route("/api/v1/products/instant")
def api_instant_search():
    """Tìm kiếm tức thì cho thanh Search Command trên Header (tối đa 6 kết quả)."""
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"items": []})
    result = search_products(q=q, page=1, per_page=6)
    items = []
    for p in result["items"]:
        img = str(p.get("image_filename") or "").strip()
        if img.startswith(("http://", "https://")):
            image_url = img
        elif img.lstrip("/").startswith("img/"):
            image_url = url_for("static", filename=img.lstrip("/"))
        elif img:
            image_url = url_for("static", filename=f"uploads/{img.lstrip('/')}")
        else:
            image_url = ""
        items.append(
            {
                "id": p["id"],
                "name": p["name"],
                "sku": p["sku"],
                "price": p["price"],
                "is_contact_only": bool(p.get("is_contact_only")),
                "mount_type": p["mount_type"],
                "brand_name": p["brand_name"],
                "condition": p["condition"],
                "video_url": p.get("video_url", ""),
                "image_url": image_url,
            }
        )
    return jsonify({"items": items})


@api_bp.route("/api/v1/products/<int:product_id>")
def api_product_detail(product_id: int):
    """Lấy chi tiết sản phẩm, serial khả dụng và ống kính tương thích ngàm."""
    detail = get_product_detail(product_id)
    if not detail:
        return jsonify({"error": f"Không tìm thấy sản phẩm #{product_id}."}), 404
    return jsonify(detail)


@api_bp.route("/api/v1/products", methods=["POST"])
@api_key_required
def api_create_product():
    """Tạo sản phẩm mới qua REST API (yêu cầu X-API-Key)."""
    payload = request.get_json(silent=True) or {}
    required = ["sku", "name", "brand_id", "category_id", "product_type", "condition", "price", "stock"]
    missing = [f for f in required if f not in payload]
    if missing:
        return jsonify({"error": f"Thiếu trường bắt buộc: {', '.join(missing)}"}), 400

    try:
        pid = create_product(payload)
    except AdminBusinessError as exc:
        return jsonify({"error": str(exc)}), 400
    return (
        jsonify({"id": pid, "message": "Tạo sản phẩm thành công"}),
        201,
        {"Location": url_for("api.api_product_detail", product_id=pid)},
    )


@api_bp.route("/api/v1/products/<int:product_id>", methods=["PUT"])
@api_key_required
def api_update_product(product_id: int):
    """Cập nhật sản phẩm qua REST API (yêu cầu X-API-Key)."""
    payload = request.get_json(silent=True) or {}
    try:
        update_product(product_id, payload)
    except AdminBusinessError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"message": "Cập nhật sản phẩm thành công"})


@api_bp.route("/api/v1/products/<int:product_id>", methods=["DELETE"])
@api_key_required
def api_delete_product(product_id: int):
    """Xóa sản phẩm qua REST API (chặn nếu đã có trong đơn hàng)."""
    try:
        delete_product(product_id)
    except AdminBusinessError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"message": "Đã xóa sản phẩm"})


@api_bp.route("/api/v1/compare")
def api_compare():
    """So sánh tối đa 3 sản phẩm theo tham số ?ids=1,2."""
    raw_ids = request.args.get("ids", "")
    parsed = [int(x) for x in raw_ids.split(",") if x.strip().isdigit()]
    return jsonify(get_compare_products(parsed))


@api_bp.route("/api/v1/orders", methods=["POST"])
def api_create_order():
    """Tạo đơn hàng mới qua JSON API (atomic transaction)."""
    payload = request.get_json(silent=True) or {}
    items = payload.get("items") or []
    quantities: dict[int | str, int] = {}
    for it in items:
        try:
            pid = int(it["product_id"])
            key = f"{pid}:{int(it['variant_id'])}" if it.get("variant_id") is not None else pid
            qty = int(it["quantity"])
            if qty <= 0:
                raise ValueError
            quantities[key] = quantities.get(key, 0) + qty
        except (KeyError, TypeError, ValueError):
            return jsonify({"error": "Định dạng danh sách items không hợp lệ."}), 400

    if not payload.get("customer_name") or not payload.get("phone") or not payload.get("shipping_address"):
        return jsonify({"error": "Thiếu thông tin khách hàng bắt buộc."}), 400

    try:
        order = create_order(
            cart_quantities=quantities,
            customer_name=payload["customer_name"],
            phone=payload["phone"],
            email=payload.get("email", ""),
            delivery_method=payload.get("delivery_method", "ship"),
            shipping_address=payload["shipping_address"],
            payment_method=payload.get("payment_method", "cod"),
            note=payload.get("note", ""),
        )
    except OrderError as exc:
        return jsonify({"error": str(exc)}), 400

    return (
        jsonify({"order": order}),
        201,
        {"Location": url_for("api.api_order_detail", order_code=order["order_code"])},
    )


@api_bp.route("/api/v1/orders/<order_code>")
def api_order_detail(order_code: str):
    """Tra cứu chi tiết đơn hàng theo mã đơn (che PII nếu không có X-API-Key)."""
    detail = get_order_detail(order_code=order_code)
    if not detail:
        return jsonify({"error": f"Không tìm thấy đơn hàng {order_code}."}), 404
    provided = request.headers.get("X-API-Key", "")
    expected = current_app.config.get("ADMIN_API_KEY", "")
    is_admin_api = bool(provided and expected and hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")))
    if not is_admin_api:
        safe_detail = dict(detail)
        safe_detail["order"] = present_order_for_viewer(detail["order"], verified=False)
        safe_detail["warranties"] = [
            {
                **w,
                "customer_name": mask_person_name(w.get("customer_name")),
                "customer_phone": mask_phone(w.get("customer_phone")),
            }
            for w in (detail.get("warranties") or [])
        ]
        return jsonify(safe_detail)
    return jsonify(detail)


@api_bp.route("/api/v1/orders/<int:order_id>/status", methods=["PATCH"])
@api_key_required
def api_update_order_status(order_id: int):
    """Chuyển trạng thái đơn hàng qua API (yêu cầu X-API-Key)."""
    payload = request.get_json(silent=True) or {}
    new_status = payload.get("status", "").strip()
    if not new_status:
        return jsonify({"error": "Thiếu trường status."}), 400

    try:
        updated = transition_order_status(
            order_id=order_id,
            new_status=new_status,
            note=payload.get("note", ""),
            changed_by="api",
        )
    except OrderError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"order": updated})


@api_bp.route("/api/v1/warranties/lookup")
def api_warranty_lookup():
    """Tra cứu bảo hành & tiến độ phiếu sửa chữa RMA qua Serial, Mã phiếu hoặc SĐT."""
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"error": "Vui lòng truyền tham số ?q=..."}), 400
    return jsonify({"items": lookup_warranties(q), "tickets": lookup_service_tickets(q)})


@api_bp.route("/api/v1/service-tickets", methods=["POST"])
def api_create_service_ticket():
    """Đặt lịch sửa chữa / vệ sinh máy ảnh RMA qua JSON API."""
    payload = request.get_json(silent=True) or {}
    try:
        ticket = create_service_ticket(
            customer_name=payload.get("customer_name", ""),
            customer_phone=payload.get("customer_phone", ""),
            device_name=payload.get("device_name", ""),
            serial_number=payload.get("serial_number", ""),
            service_type=payload.get("service_type", "cleaning_calibration"),
            shutter_count=payload.get("shutter_count"),
            received_accessories=payload.get("received_accessories", ""),
            issue_description=payload.get("issue_description", ""),
        )
    except ServiceTicketError as exc:
        return jsonify({"error": str(exc)}), 400
    return (
        jsonify({"ticket": ticket}),
        201,
        {"Location": url_for("api.api_warranty_lookup", q=ticket["ticket_code"])},
    )


@api_bp.route("/api/v1/service-tickets/<int:ticket_id>", methods=["PATCH"])
@api_key_required
def api_update_service_ticket(ticket_id: int):
    """Cập nhật tiến độ phiếu sửa chữa RMA (Admin API Key)."""
    payload = request.get_json(silent=True) or {}
    try:
        ticket = update_service_ticket(
            ticket_id,
            status=payload.get("status", "pending"),
            estimated_cost=payload.get("estimated_cost", 0),
            shutter_count=payload.get("shutter_count"),
            received_accessories=payload.get("received_accessories", ""),
            admin_note=payload.get("admin_note", ""),
        )
    except ServiceTicketError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ticket": ticket})


@api_bp.route("/api/v1/payments/sepay/ipn", methods=["POST"])
def api_sepay_ipn():
    """Webhook IPN nhận thông báo kết quả thanh toán từ SePay (miễn CSRF)."""
    payload = request.get_json(silent=True)
    if payload is None and request.form:
        payload = request.form.to_dict()
    auth_header = request.headers.get("Authorization") or request.headers.get("X-Secret-Key") or ""
    try:
        result = process_sepay_ipn(auth_header, payload)
        return jsonify({"success": True, "result": result}), 200
    except SepayError as exc:
        return jsonify({"success": False, "error": str(exc)}), exc.status


@api_bp.route("/api/v1/openapi.json")
def openapi_spec():
    """Đặc tả OpenAPI 3.0 cho toàn bộ REST API của Shop_Camera."""
    spec = {
        "openapi": "3.0.3",
        "info": {
            "title": "Shop_Camera REST API",
            "version": "1.0.0",
            "description": "REST API quản lý Cửa hàng Máy ảnh (PostgreSQL thuần + Flask).",
        },
        "components": {
            "securitySchemes": {
                "ApiKeyAuth": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-API-Key",
                }
            }
        },
        "paths": {
            "/api/v1/health": {
                "get": {"summary": "Kiểm tra sức khỏe hệ thống & PostgreSQL", "responses": {"200": {"description": "OK"}}}
            },
            "/api/v1/products": {
                "get": {
                    "summary": "Danh sách sản phẩm có lọc đa chiều",
                    "parameters": [
                        {"name": "q", "in": "query", "schema": {"type": "string"}},
                        {"name": "brand", "in": "query", "schema": {"type": "string"}},
                        {"name": "category", "in": "query", "schema": {"type": "string"}},
                        {"name": "mount", "in": "query", "schema": {"type": "string"}},
                        {"name": "condition", "in": "query", "schema": {"type": "string", "enum": ["new", "used"]}},
                    ],
                    "responses": {"200": {"description": "Danh sách sản phẩm"}},
                },
                "post": {
                    "summary": "Tạo sản phẩm mới (Admin)",
                    "security": [{"ApiKeyAuth": []}],
                    "responses": {"201": {"description": "Created"}, "401": {"description": "Unauthorized"}},
                },
            },
            "/api/v1/products/{product_id}": {
                "get": {
                    "summary": "Chi tiết sản phẩm, serial khả dụng và ống kính tương thích ngàm",
                    "parameters": [{"name": "product_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"description": "OK"}, "404": {"description": "Not Found"}},
                },
                "delete": {
                    "summary": "Xóa sản phẩm (Admin)",
                    "security": [{"ApiKeyAuth": []}],
                    "parameters": [{"name": "product_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"description": "Deleted"}},
                },
            },
            "/api/v1/compare": {
                "get": {
                    "summary": "So sánh tối đa 3 thiết bị (?ids=1,2)",
                    "parameters": [{"name": "ids", "in": "query", "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/orders": {
                "post": {
                    "summary": "Đặt hàng mới (Atomic PostgreSQL Transaction)",
                    "responses": {"201": {"description": "Created"}},
                }
            },
            "/api/v1/orders/{order_code}": {
                "get": {
                    "summary": "Xem chi tiết đơn hàng theo mã đơn",
                    "parameters": [{"name": "order_code", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/orders/{order_id}/status": {
                "patch": {
                    "summary": "Chuyển trạng thái đơn hàng theo State Machine (Admin)",
                    "security": [{"ApiKeyAuth": []}],
                    "parameters": [{"name": "order_id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "responses": {"200": {"description": "Updated"}},
                }
            },
            "/api/v1/warranties/lookup": {
                "get": {
                    "summary": "Tra cứu phiếu bảo hành & tiến độ RMA theo Serial hoặc SĐT",
                    "parameters": [{"name": "q", "in": "query", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/products/instant": {
                "get": {
                    "summary": "Tìm kiếm tức thì cho thanh Search Command",
                    "parameters": [{"name": "q", "in": "query", "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/api/v1/service-tickets": {
                "post": {
                    "summary": "Đặt lịch sửa chữa / vệ sinh cảm biến RMA",
                    "responses": {"201": {"description": "Created"}},
                }
            },
        },
    }
    return jsonify(spec)


@api_bp.route("/api/docs")
def swagger_ui():
    """Giao diện Swagger UI tương tác trực tiếp tài liệu REST API."""
    return render_template("api_docs.html")
