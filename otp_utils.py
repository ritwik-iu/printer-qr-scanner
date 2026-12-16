"""OTP generation, delivery, and verification helpers."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import smtplib
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage

OTP_TTL_SECONDS = 600  # 10 minutes
OTP_MAX_ATTEMPTS = 5


def _otp_hash(secret_key: str, purpose: str, shop_id: int, target: str, code: str) -> str:
    msg = f"{purpose}:{shop_id}:{target.strip().lower()}:{code.strip()}".encode()
    return hmac.new(secret_key.encode(), msg, hashlib.sha256).hexdigest()


def _send_email_otp(email: str, code: str, purpose: str) -> bool:
    host = os.environ.get("SMTP_HOST", "").strip()
    if not host:
        return False
    port = int(os.environ.get("SMTP_PORT", "587"))
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "").strip()
    sender = os.environ.get("SMTP_FROM", user or "noreply@printerqr.local").strip()

    msg = EmailMessage()
    msg["Subject"] = f"Printer QR Scanner OTP: {code}"
    msg["From"] = sender
    msg["To"] = email
    msg.set_content(
        f"Your OTP for {purpose} is {code}.\n"
        f"This code is valid for 10 minutes. Do not share it with anyone."
    )

    with smtplib.SMTP(host, port, timeout=10) as smtp:
        if os.environ.get("SMTP_TLS", "1") != "0":
            smtp.starttls()
        if user and password:
            smtp.login(user, password)
        smtp.send_message(msg)
    return True


def _send_sms_otp(mobile: str, code: str, purpose: str) -> bool:
    webhook_url = os.environ.get("OTP_WEBHOOK_URL", "").strip()
    if webhook_url:
        payload = json.dumps({"mobile": mobile, "code": code, "purpose": purpose}).encode()
        headers = {"Content-Type": "application/json"}
        token = os.environ.get("OTP_WEBHOOK_SECRET", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(webhook_url, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300

    sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    auth = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    from_num = os.environ.get("TWILIO_FROM", "").strip()
    if sid and auth and from_num:
        to_num = mobile if mobile.startswith("+") else f"+91{mobile}"
        data = urllib.parse.urlencode(
            {
                "To": to_num,
                "From": from_num,
                "Body": f"Printer QR Scanner OTP ({purpose}): {code}. Valid for 10 min.",
            }
        ).encode()
        creds = base64.b64encode(f"{sid}:{auth}".encode()).decode()
        req = urllib.request.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
            data=data,
            headers={"Authorization": f"Basic {creds}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    return False


def issue_otp(q_fn, secret_key: str, purpose: str, target: str, shop_id: int = 0) -> tuple[str, bool, str]:
    """
    Create and dispatch a 6-digit OTP.
    Returns (code, delivered_externally, channel).
    """
    target_norm = target.strip().lower()
    if not target_norm:
        raise ValueError("Mobile leda email ivvandi")

    now = int(time.time())
    recent = q_fn(
        "SELECT COUNT(*) n FROM otps WHERE purpose=? AND target=? AND shop_id=? AND created_at > ?",
        purpose,
        target_norm,
        shop_id,
        now - OTP_TTL_SECONDS,
        one=True,
    )["n"]
    if recent >= 5:
        raise ValueError("Chala OTPs pampam. 10 nimishalu tarvatha try cheyandi")

    code = f"{secrets.randbelow(1_000_000):06d}"
    code_hash = _otp_hash(secret_key, purpose, shop_id, target_norm, code)
    q_fn(
        "INSERT INTO otps(purpose,target,shop_id,code_hash,attempts,expires_at,used,created_at) VALUES(?,?,?,?,0,?,0,?)",
        purpose,
        target_norm,
        shop_id,
        code_hash,
        now + OTP_TTL_SECONDS,
        now,
    )

    is_email = "@" in target_norm
    delivered = False
    channel = "email" if is_email else "sms"
    try:
        delivered = _send_email_otp(target_norm, code, purpose) if is_email else _send_sms_otp(target_norm, code, purpose)
    except Exception:
        delivered = False

    dev_mode = os.environ.get("OTP_DEV_MODE", "1") != "0"
    if not delivered and not dev_mode:
        raise ValueError("OTP pampadam fail ayyindi. SMTP/SMS config check cheyandi")
    return code, delivered, channel


def verify_otp(q_fn, secret_key: str, purpose: str, target: str, code: str, shop_id: int = 0) -> bool:
    """Verify the latest active OTP for (purpose, target, shop_id)."""
    target_norm = target.strip().lower()
    code_clean = (code or "").strip()
    if not target_norm or not code_clean:
        return False

    now = int(time.time())
    row = q_fn(
        """SELECT * FROM otps
           WHERE purpose=? AND target=? AND shop_id=? AND used=0 AND expires_at >= ?
           ORDER BY id DESC LIMIT 1""",
        purpose,
        target_norm,
        shop_id,
        now,
        one=True,
    )
    if not row or row["attempts"] >= OTP_MAX_ATTEMPTS:
        return False

    expected = _otp_hash(secret_key, purpose, shop_id, target_norm, code_clean)
    if hmac.compare_digest(row["code_hash"], expected):
        q_fn("UPDATE otps SET used=1 WHERE id=?", row["id"])
        return True

    q_fn("UPDATE otps SET attempts=attempts+1 WHERE id=?", row["id"])
    return False
