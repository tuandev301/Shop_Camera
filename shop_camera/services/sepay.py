"""Cổng thanh toán SePay (HMAC-SHA256 Hosted Checkout, VietQR & Server-to-Server IPN)."""

import base64
import hashlib
import hmac
import re
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode

from flask import current_app

from shop_camera.db import get_conn

SEPAY_ENDPOINTS: dict[str, tuple[str, str]] = {
    "sandbox": ("https://pay-sandbox.sepay.vn/v1/checkout/init", "CAMTEST"),
    "production": ("https://pay.sepay.vn/v1/checkout/init", "CAMLIVE"),
}

SIGNED_FIELDS: tuple[str, ...] = (
    "order_amount",
    "merchant",
    "currency",
    "operation",
    "order_description",
    "order_invoice_number",
    "customer_id",
    "payment_method",
    "success_url",
    "error_url",
    "cancel_url",
)


class SepayError(ValueError):
    """Lỗi cấu hình hoặc đối soát IPN từ cổng thanh toán SePay."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def sign_sepay_fields(fields: dict[str, str], secret_key: str) -> str:
    """Ký HMAC-SHA256 Base64 theo đúng thứ tự trường của SePay Checkout."""
    signed = ",".join(
        f"{k}={fields[k]}"
        for k in SIGNED_FIELDS
        if k in fields and fields[k] not in (None, "", 0, "0", False)
    )
    digest = hmac.new(secret_key.encode("utf-8"), signed.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def payable_amount_for_order(order: dict[str, Any]) -> int:
    """Số tiền cần thanh toán online (cọc 10% hoặc toàn bộ đơn chuyển khoản)."""
    method = str(order.get("payment_method") or "cod")
    paid = int(order.get("paid_amount") or 0)
    total = int(order.get("total_amount") or 0)
    if method == "deposit_store":
        return max(0, int(order.get("deposit_amount") or total) - paid)
    if method == "bank_transfer":
        return max(0, total - paid)
    return 0


def build_sepay_payment_context(
    order: dict[str, Any], request_base_url: str = ""
) -> dict[str, Any]:
    """Chuẩn bị payload thanh toán SePay (form ký HMAC + VietQR nếu có cấu hình)."""
    cfg = current_app.config
    env = str(cfg.get("SEPAY_ENV") or "sandbox").lower()
    if env not in SEPAY_ENDPOINTS:
        env = "sandbox"
    action_url, prefix = SEPAY_ENDPOINTS[env]

    payable = payable_amount_for_order(order)
    order_id = int(order["id"])
    order_code = str(order["order_code"])
    invoice_number = f"{prefix}{order_id}"

    base_url = (cfg.get("APP_BASE_URL") or request_base_url or "").rstrip("/")
    merchant = str(cfg.get("SEPAY_MERCHANT_ID") or "").strip()
    secret_key = str(cfg.get("SEPAY_SECRET_KEY") or "").strip()

    bank_acc = str(cfg.get("SEPAY_BANK_ACCOUNT") or "").strip()
    bank_code = str(cfg.get("SEPAY_BANK_CODE") or "").strip()
    qr_url = ""
    if bank_acc and bank_code and payable > 0:
        qs = urlencode({"acc": bank_acc, "bank": bank_code, "amount": payable, "des": order_code})
        qr_url = f"https://qr.sepay.vn/img?{qs}"

    gateway_configured = bool(merchant and secret_key and payable > 0)
    fields: dict[str, str] = {}
    if gateway_configured:
        fields = {
            "order_amount": str(payable),
            "merchant": merchant,
            "currency": "VND",
            "operation": "PURCHASE",
            "order_description": f"Thanh toan don hang {order_code}",
            "order_invoice_number": invoice_number,
            "customer_id": str(order.get("customer_id") or order.get("phone") or "guest"),
            "payment_method": "BANK_TRANSFER",
            "success_url": f"{base_url}/payments/sepay/return?order={order_code}&status=success",
            "error_url": f"{base_url}/payments/sepay/return?order={order_code}&status=error",
            "cancel_url": f"{base_url}/payments/sepay/return?order={order_code}&status=cancel",
        }
        fields["signature"] = sign_sepay_fields(fields, secret_key)

    return {
        "environment": env,
        "payable_amount": payable,
        "invoice_number": invoice_number,
        "action": action_url,
        "fields": fields,
        "gateway_configured": gateway_configured,
        "qr_url": qr_url,
        "bank_code": bank_code,
        "bank_account": bank_acc,
    }


def _extract_ipn_secret(auth_header: str) -> str:
    raw = (auth_header or "").strip()
    for scheme in ("Bearer ", "Apikey ", "Token "):
        if raw.lower().startswith(scheme.lower()):
            return raw[len(scheme) :].strip()
    return raw


def _parse_decimal_vnd(raw_val: Any) -> Decimal | None:
    text = str(raw_val or "").strip()
    if not text or len(text) > 32 or not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", text):
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def process_sepay_ipn(auth_header: str, payload: dict[str, Any] | None) -> str:
    """Xác thực IPN server-to-server từ SePay và cập nhật trạng thái thanh toán đơn hàng."""
    expected_key = str(current_app.config.get("SEPAY_IPN_SECRET_KEY") or "").strip()
    if not expected_key:
        raise SepayError("SePay IPN chưa được cấu hình.", 503)

    provided_key = _extract_ipn_secret(auth_header)
    if not provided_key or not hmac.compare_digest(
        provided_key.encode("utf-8"), expected_key.encode("utf-8")
    ):
        raise SepayError("IPN secret key không hợp lệ.", 401)

    if not isinstance(payload, dict):
        raise SepayError("Payload IPN không hợp lệ.", 400)

    if payload.get("notification_type") != "ORDER_PAID":
        return "IGNORED"

    provider_order = payload.get("order")
    transaction = payload.get("transaction")
    if not isinstance(provider_order, dict) or not isinstance(transaction, dict):
        raise SepayError("Thiếu thông tin order/transaction trong IPN.", 400)

    if (
        provider_order.get("order_status") != "CAPTURED"
        or transaction.get("transaction_status") != "APPROVED"
        or transaction.get("transaction_type") != "PAYMENT"
    ):
        return "IGNORED"

    if provider_order.get("order_currency") != "VND":
        raise SepayError("Loại tiền tệ không hợp lệ.", 409)

    invoice = str(provider_order.get("order_invoice_number") or "")
    match = re.fullmatch(r"(CAMTEST|CAMLIVE)([1-9][0-9]{0,18})", invoice)
    if not match:
        raise SepayError("Mã hóa đơn IPN không thuộc hệ thống Shop_Camera.", 409)

    env = "sandbox" if match.group(1) == "CAMTEST" else "production"
    order_id = int(match.group(2))
    paid_dec = _parse_decimal_vnd(provider_order.get("order_amount"))
    if paid_dec is None:
        raise SepayError("Số tiền IPN không hợp lệ.", 400)

    tx_ref = str(transaction.get("transaction_id") or transaction.get("id") or invoice).strip()

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE id = %s FOR UPDATE", (order_id,))
            order = cur.fetchone()
            if not order:
                raise SepayError(f"Không tìm thấy đơn hàng #{order_id}.", 404)
            if order["status"] == "Đã huỷ":
                raise SepayError("Đơn hàng đã bị hủy, không thể ghi nhận thanh toán.", 409)
            if order.get("payment_status") == "paid":
                return "DUPLICATE"

            expected = payable_amount_for_order(order)
            remaining = order["total_amount"] - (order.get("paid_amount") or 0)
            if order.get("payment_ref") == tx_ref:
                return "DUPLICATE"
            if expected <= 0 or paid_dec not in (Decimal(expected), Decimal(remaining)):
                raise SepayError("Số tiền thanh toán không khớp với giá trị đơn hàng.", 409)
            if not _receive(cur, order, int(paid_dec), env, tx_ref, "sepay_ipn"):
                return "DUPLICATE"
    return "PAID"


def _receive(cur, order, amount, source, reference, actor):
    """Caller holds the order lock. Balance, receipt and history commit together."""
    paid = (order.get("paid_amount") or 0) + amount
    if amount <= 0 or paid > order["total_amount"] or order.get("payment_status") == "paid":
        raise SepayError("Số tiền phải dương và không vượt quá số dư cần thu.", 409)
    if not reference or len(reference) > 120:
        raise SepayError("Mã giao dịch phải có từ 1 đến 120 ký tự.", 400)
    cur.execute(
        """
        INSERT INTO payments (order_id, source, reference, amount)
        VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id
    """,
        (order["id"], source, reference, amount),
    )
    if not cur.fetchone():
        return None
    status = order["status"]
    complete = paid == order["total_amount"]
    if status == "Chờ xác nhận" and (
        complete
        or (order.get("payment_method") == "deposit_store" and paid >= order["deposit_amount"])
    ):
        status = "Đã giữ máy"
    cur.execute(
        """
        UPDATE orders SET payment_status=%s, payment_environment=%s, payment_ref=%s,
        paid_amount=%s, paid_at=NOW(), status=%s, updated_at=NOW(), hold_until=NULL
        WHERE id=%s RETURNING *
    """,
        ("paid" if complete else "partial", source, reference, paid, status, order["id"]),
    )
    updated = cur.fetchone()
    cur.execute(
        """
        INSERT INTO order_status_history (order_id, status, note, changed_by)
        VALUES (%s,%s,%s,%s)
    """,
        (order["id"], status, f"Đã thu {amount:,} đ ({reference}). Tổng đã thu {paid:,} đ", actor),
    )
    return dict(updated)


def confirm_order_payment_manual(
    order_id: int,
    *,
    paid_amount: int | None = None,
    payment_ref: str = "",
    changed_by: str = "admin",
) -> dict[str, Any]:
    """Admin xác nhận thủ công đã nhận tiền chuyển khoản / đặt cọc cho đơn hàng."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM orders WHERE id = %s FOR UPDATE", (order_id,))
            order = cur.fetchone()
            if not order:
                raise SepayError(f"Không tìm thấy đơn hàng #{order_id}.", 404)
            if order["status"] == "Đã huỷ":
                raise SepayError("Không thể xác nhận thanh toán cho đơn đã hủy.", 400)

            remaining = order["total_amount"] - (order.get("paid_amount") or 0)
            amount = (
                paid_amount
                if paid_amount is not None
                else (payable_amount_for_order(order) or remaining)
            )
            reference = payment_ref.strip() or f"ADMIN-{uuid.uuid4().hex}"
            updated = _receive(cur, order, amount, "manual", reference, changed_by)
            if not updated:
                raise SepayError("Mã giao dịch đã được ghi nhận.", 409)
            return updated
