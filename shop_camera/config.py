"""Cấu hình ứng dụng Shop_Camera nạp từ biến môi trường / tệp .env."""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


class Config:
    """Cấu hình mặc định cho môi trường phát triển và production."""

    SECRET_KEY = os.environ.get("SECRET_KEY", "shop-camera-dev-secret-key-2026")
    DATABASE_URL = os.environ.get(
        "DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/shop_camera",
    )

    ADMIN_USERNAME = os.environ.get("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "Admin@123")
    ADMIN_API_KEY = os.environ.get("ADMIN_API_KEY", "shop-camera-dev-api-key")

    UPLOAD_FOLDER = str(Path(__file__).resolve().parent / "static" / "uploads")
    MAX_CONTENT_LENGTH = 2 * 1024 * 1024  # 2MB
    ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}

    # Nghiệp vụ vận chuyển & đặt cọc máy ảnh giá trị cao
    FREE_SHIP_THRESHOLD = 5_000_000
    INSURED_SHIPPING_FEE = 35_000
    ORDER_HOLD_MINUTES = max(1, int(os.getenv("ORDER_HOLD_MINUTES", "30")))
    DEPOSIT_RATE = 0.10

    # Cấu hình Cổng thanh toán SePay (Sandbox mặc định)
    SEPAY_ENV = os.environ.get("SEPAY_ENV", "sandbox").strip().lower()
    SEPAY_MERCHANT_ID = os.environ.get("SEPAY_MERCHANT_ID", "").strip()
    SEPAY_SECRET_KEY = os.environ.get("SEPAY_SECRET_KEY", "").strip()
    SEPAY_IPN_SECRET_KEY = os.environ.get("SEPAY_IPN_SECRET_KEY", "").strip()
    SEPAY_BANK_ACCOUNT = os.environ.get("SEPAY_BANK_ACCOUNT", "").strip()
    SEPAY_BANK_CODE = os.environ.get("SEPAY_BANK_CODE", "").strip()
    APP_BASE_URL = os.environ.get("APP_BASE_URL", "").strip().rstrip("/")


class TestingConfig(Config):
    """Cấu hình cho môi trường kiểm thử tự động."""

    TESTING = True
    WTF_CSRF_ENABLED = False
    DATABASE_URL = os.environ.get(
        "TEST_DATABASE_URL",
        os.environ.get("DATABASE_URL", "postgresql://postgres:postgres@localhost:5432/shop_camera_test"),
    )
    ADMIN_API_KEY = "test-api-key"
