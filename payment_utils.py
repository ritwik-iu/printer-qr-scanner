"""Payment auto-verification helpers (Razorpay + UPI UTR/SMS webhook)."""
import base64
import hashlib
import hmac
import json
import os
import re
import urllib.request


def razorpay_credentials(shop=None) -> tuple[str, str]:
    """Return (key_id, key_secret) from shop row if set, else global env vars."""
    key_id = ""
    key_secret = ""
    if shop:
        try:
            key_id = (shop["rzp_key_id"] or "").strip()
            key_secret = (shop["rzp_key_secret"] or "").strip()
        except (KeyError, IndexError, TypeError):
            pass
    if not key_id or not key_secret:
        key_id = os.environ.get("RAZORPAY_KEY_ID", "").strip()
        key_secret = os.environ.get("RAZORPAY_KEY_SECRET", "").strip()
    return key_id, key_secret


def create_razorpay_order(key_id: str, key_secret: str, amount_paise: int, receipt: str) -> dict:
    """Create a Razorpay order via REST API."""
    payload = json.dumps(
        {
            "amount": int(amount_paise),
            "currency": "INR",
            "receipt": receipt[:40],
            "payment_capture": 1,
        }
    ).encode()
    creds = base64.b64encode(f"{key_id}:{key_secret}".encode()).decode()
    req = urllib.request.Request(
        "https://api.razorpay.com/v1/orders",
        data=payload,
        headers={
            "Authorization": f"Basic {creds}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=12) as resp:
        return json.loads(resp.read().decode())


def verify_razorpay_payment_signature(
    key_secret: str, rzp_order_id: str, rzp_payment_id: str, rzp_signature: str
) -> bool:
    """Verify Razorpay Checkout payment signature."""
    if not (key_secret and rzp_order_id and rzp_payment_id and rzp_signature):
        return False
    msg = f"{rzp_order_id}|{rzp_payment_id}".encode()
    expected = hmac.new(key_secret.encode(), msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, rzp_signature.strip())


def verify_razorpay_webhook_signature(webhook_secret: str, raw_body: bytes, signature: str) -> bool:
    """Verify Razorpay webhook X-Razorpay-Signature header."""
    if not (webhook_secret and signature):
        return False
    expected = hmac.new(webhook_secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip())


def parse_upi_sms(text: str) -> tuple[int | None, str]:
    """
    Extract (amount_paise, utr) from a bank/UPI credit SMS or notification.
    Example: 'Credited Rs. 45.00 to A/c ... UPI Ref No 412345678901'
    """
    if not text:
        return None, ""
    amount_paise = None
    m_amt = re.search(
        r"(?:rs\.?|inr|₹)\s*([0-9][0-9,]*(?:\.\d{1,2})?)",
        text,
        flags=re.IGNORECASE,
    )
    if m_amt:
        try:
            amount_paise = round(float(m_amt.group(1).replace(",", "")) * 100)
        except ValueError:
            amount_paise = None

    utr = ""
    m_utr = re.search(
        r"(?:utr|ref(?:\s*no)?|rrn|txn(?:\s*id)?|upi)[:\s#-]*([A-Za-z0-9]{10,22})",
        text,
        flags=re.IGNORECASE,
    )
    if m_utr:
        utr = m_utr.group(1)
    else:
        m_digits = re.search(r"\b(\d{12})\b", text)
        if m_digits:
            utr = m_digits.group(1)
    return amount_paise, utr


def normalize_utr(utr: str) -> str:
    """Normalize a user-submitted UTR/transaction reference."""
    cleaned = re.sub(r"[^A-Za-z0-9]", "", (utr or "").strip())
    return cleaned[:32]
