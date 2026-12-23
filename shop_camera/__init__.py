"""Application Factory cho hệ thống Shop_Camera."""

import atexit
import re
from datetime import timedelta, timezone

from flask import Flask, flash, jsonify, redirect, render_template, request, session, url_for
from flask_wtf.csrf import CSRFError, CSRFProtect

from shop_camera.config import Config
from shop_camera.db import close_db_pool, fetch_one, init_db_pool, init_schema
from shop_camera.routes.admin import admin_bp
from shop_camera.routes.api import api_bp
from shop_camera.routes.shop import shop_bp
from shop_camera.seed import seed_database

csrf = CSRFProtect()


def create_app(config_class: type[Config] = Config, skip_db_init: bool = False) -> Flask:
    """Khởi tạo và cấu hình ứng dụng Flask Shop_Camera."""
    app = Flask(__name__)
    app.config.from_object(config_class)
    # Hiển thị JSON tiếng Việt có dấu thay vì mã escape \uXXXX (chuẩn Chương 3)
    app.json.ensure_ascii = False

    if skip_db_init:
        app.config["SKIP_DB_POOL"] = True

    csrf.init_app(app)
    init_db_pool(app)
    atexit.register(close_db_pool, app)

    @app.template_filter("vnd")
    def vnd_filter(value) -> str:
        try:
            return f"{int(value or 0):,}".replace(",", ".") + " đ"
        except (ValueError, TypeError):
            return "0 đ"

    _vn_tz = timezone(timedelta(hours=7))

    @app.template_filter("vn_datetime")
    def vn_datetime_filter(value, fmt: str = "%d/%m/%Y %H:%M") -> str:
        if not value:
            return ""
        try:
            if getattr(value, "tzinfo", None) is not None:
                return value.astimezone(_vn_tz).strftime(fmt)
            return value.strftime(fmt)
        except (AttributeError, ValueError, TypeError):
            return str(value)

    _CATEGORY_IMAGE_MAP = {
        "may-anh": "img/categories/may-anh.jpg",
        "body": "img/categories/may-anh.jpg",
        "combo": "img/categories/may-anh.jpg",
        "ong-kinh": "img/categories/ong-kinh.jpg",
        "lens": "img/categories/ong-kinh.jpg",
        "flycam": "img/categories/flycam.jpg",
        "drone": "img/categories/flycam.jpg",
        "action-cam": "img/categories/action-cam.jpg",
        "action_cam": "img/categories/action-cam.jpg",
        "gimbal": "img/categories/gimbal.jpg",
        "den-flash-led": "img/categories/den-flash-led.jpg",
        "micro": "img/categories/micro.jpg",
        "skin-3m": "img/categories/skin-3m.jpg",
        "skin": "img/categories/skin-3m.jpg",
        "tu-chong-am": "img/categories/tu-chong-am.jpg",
        "the-nho-pin": "img/categories/the-nho-pin.jpg",
        "chan-may-balo": "img/categories/chan-may-balo.jpg",
        "phu-kien": "img/categories/phu-kien.jpg",
        "accessory": "img/categories/phu-kien.jpg",
    }

    @app.template_filter("product_img_url")
    @app.template_global("product_img_url")
    def product_img_url(filename: str | None, fallback_key: str | None = None) -> str:
        clean = str(filename).strip() if filename else ""
        if clean:
            if clean.startswith(("http://", "https://")):
                return clean
            clean = clean.lstrip("/")
            if clean.startswith("img/"):
                return url_for("static", filename=clean)
            return url_for("static", filename=f"uploads/{clean}")
        if fallback_key:
            key = str(fallback_key).strip().lower()
            mapped = _CATEGORY_IMAGE_MAP.get(key)
            if mapped:
                return url_for("static", filename=mapped)
        return ""

    _yt_rx = re.compile(
        r"(?:youtube\.com/(?:embed/|watch\?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{6,15})",
        re.I,
    )

    @app.template_filter("youtube_embed_url")
    @app.template_global("youtube_embed_url")
    def youtube_embed_url(url: str | None) -> str:
        if not url:
            return ""
        m = _yt_rx.search(str(url))
        return f"https://www.youtube.com/embed/{m.group(1)}?rel=0" if m else ""

    @app.context_processor
    def inject_globals():
        cart = session.get("cart", {})
        cart_count = sum(int(q) for q in cart.values()) if isinstance(cart, dict) else 0
        compare_count = len(session.get("compare", []))

        pending_orders_count = 0
        pending_tickets_count = 0
        if not app.config.get("SKIP_DB_POOL") and request.path.startswith("/admin"):
            try:
                row = fetch_one(
                    "SELECT COUNT(*) AS cnt FROM orders WHERE status = 'Chờ xác nhận'"
                )
                pending_orders_count = int(row["cnt"]) if row else 0
                trow = fetch_one(
                    "SELECT COUNT(*) AS cnt FROM warranty_service_tickets "
                    "WHERE status IN ('pending', 'inspecting', 'repairing')"
                )
                pending_tickets_count = int(trow["cnt"]) if trow else 0
            except Exception:
                pending_orders_count = 0
                pending_tickets_count = 0

        return {
            "cart_count": cart_count,
            "compare_count": compare_count,
            "pending_orders_count": pending_orders_count,
            "pending_tickets_count": pending_tickets_count,
            "admin_user": session.get("admin_user"),
            "customer_user": session.get("customer_user"),
        }

    from time import monotonic

    from shop_camera.services.orders import expire_unpaid_orders

    @app.cli.command("expire-orders")
    def expire_orders_command():
        print(expire_unpaid_orders())

    next_sweep = 0.0

    @app.before_request
    def release_expired_orders():
        nonlocal next_sweep
        if app.testing or app.config.get("SKIP_DB_POOL") or request.endpoint == "static":
            return
        if monotonic() >= next_sweep:
            next_sweep = monotonic() + 60
            try:
                expire_unpaid_orders()
            except Exception:
                app.logger.exception("Không thể giải phóng đơn quá hạn")

    app.register_blueprint(shop_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(api_bp)
    # REST API dùng xác thực header X-API-Key nên miễn CSRF cookie form
    csrf.exempt(api_bp)

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        if request.path.startswith("/api/"):
            return jsonify({"error": error.description}), 400
        flash("Phiên biểu mẫu đã hết hạn hoặc thiếu CSRF token. Vui lòng thử lại.", "warning")
        return redirect(request.referrer or url_for("shop.product_list"))

    @app.errorhandler(400)
    def handle_400(error):
        msg = getattr(error, "description", "Dữ liệu yêu cầu không hợp lệ.")
        if request.path.startswith("/api/"):
            return jsonify({"error": msg}), 400
        return render_template("error.html", code=400, message=msg), 400

    @app.errorhandler(404)
    def handle_404(error):
        msg = getattr(error, "description", "Không tìm thấy tài nguyên yêu cầu.")
        if request.path.startswith("/api/"):
            return jsonify({"error": msg}), 404
        return render_template("error.html", code=404, message=msg), 404

    @app.errorhandler(405)
    def handle_405(error):
        msg = "Phương thức HTTP không được hỗ trợ cho đường dẫn này."
        if request.path.startswith("/api/"):
            return jsonify({"error": msg}), 405
        return render_template("error.html", code=405, message=msg), 405

    @app.errorhandler(500)
    def handle_500(error):
        if request.path.startswith("/api/"):
            return jsonify({"error": "Lỗi máy chủ nội bộ."}), 500
        return render_template(
            "error.html",
            code=500,
            message="Hệ thống gặp sự cố kết nối hoặc xử lý dữ liệu. Vui lòng thử lại sau.",
        ), 500

    @app.cli.command("init-db")
    def cli_init_db():
        """Khởi tạo bảng PostgreSQL và nạp dữ liệu mẫu."""
        init_schema()
        msg = seed_database()
        print(msg)

    return app
