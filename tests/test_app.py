"""End-to-end tests for Printer QR Scanner."""
import hashlib
import hmac
import importlib
import io
import json
import os
import re
import sys
from pathlib import Path

import pytest
from docx import Document
from PIL import Image
from pypdf import PdfWriter


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("PRINT_MODE", "mock")
    monkeypatch.setenv("OTP_DEV_MODE", "1")
    monkeypatch.setenv("RAZORPAY_KEY_ID", "rzp_test_123")
    monkeypatch.setenv("RAZORPAY_KEY_SECRET", "rzp_secret_xyz")
    monkeypatch.setenv("RAZORPAY_WEBHOOK_SECRET", "wh_secret_123")
    monkeypatch.setenv("PAYMENT_WEBHOOK_SECRET", "global_wh_secret")

    root = str(Path(__file__).resolve().parent.parent)
    if root not in sys.path:
        sys.path.insert(0, root)
    if "app" in sys.modules:
        app_mod = importlib.reload(sys.modules["app"])
    else:
        app_mod = importlib.import_module("app")

    app_mod.app.config["TESTING"] = True
    app_mod.FAILS.clear()
    app_mod.DOCS.clear()
    with app_mod.app.test_client() as c:
        yield c, app_mod


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf"\s+value="([^"]+)"', html)
    assert m, "CSRF token not found in HTML"
    return m.group(1)


def _make_docx_bytes(paragraphs: list[str]) -> bytes:
    doc = Document()
    doc.add_heading("Test Document", level=1)
    for text in paragraphs:
        doc.add_paragraph(text)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_pdf_bytes(num_pages: int = 3) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_png_bytes() -> bytes:
    img = Image.new("RGB", (200, 200), "blue")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _register_and_login(client, app_mod, email="owner@shop.test", mobile="9876543210"):
    r = client.get("/register")
    csrf = _extract_csrf(r.get_data(as_text=True))
    res = client.post(
        "/register",
        data={
            "csrf": csrf,
            "owner": "Ravi",
            "shop": "Ravi Xerox",
            "address": "Main Road",
            "email": email,
            "mobile": mobile,
            "password": "password123",
        },
        follow_redirects=True,
    )
    assert res.status_code == 200
    csrf = _extract_csrf(res.get_data(as_text=True))
    res = client.post(
        "/login",
        data={"csrf": csrf, "user": mobile, "password": "password123"},
        follow_redirects=True,
    )
    assert res.status_code == 200
    shop = app_mod.q("SELECT * FROM shops WHERE mobile=?", mobile, one=True)
    return shop, _extract_csrf(res.get_data(as_text=True))


def test_healthz(client):
    c, _ = client
    r = c.get("/healthz")
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok"}


def test_docx_order_and_direct_print(client):
    c, app_mod = client
    shop, csrf = _register_and_login(c, app_mod)

    # Set rates & add a printer
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post(
        "/settings",
        data={"csrf": csrf, "a4_bw": "2.00", "upi": "ravi@upi", "require_code": "on", "auto_delete": "on"},
        follow_redirects=True,
    )
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post("/printers", data={"csrf": csrf, "name": "HP LaserJet", "kind": "B/W laser"}, follow_redirects=True)

    shop = app_mod.q("SELECT * FROM shops WHERE id=?", shop["id"], one=True)
    code = app_mod.day_code(shop)

    # Upload a multi-page DOCX (long text forces >1 page or at least 1 page)
    docx_bytes = _make_docx_bytes(["Paragraph line " * 12 for _ in range(45)])
    res = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "document",
            "sender": "Sita",
            "mobile": "9123456780",
            "code": code,
            "size": "a4",
            "colour": "bw",
            "page_range": "1",
            "copies": "2",
            "pay": "upi",
            "files": (io.BytesIO(docx_bytes), "notes.docx"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert res.status_code == 302
    order_id = res.headers["Location"].rstrip("/").split("/")[-1]
    order = app_mod.q("SELECT * FROM orders WHERE id=?", order_id, one=True)
    assert order["pages"] == 2  # 1 selected page * 2 copies
    assert order["amount"] == 400  # Rs 2.00 * 2

    # File stored as PDF in DOCS
    f_row = app_mod.q("SELECT * FROM files WHERE order_id=?", order_id, one=True)
    assert f_row["name"].endswith(".pdf")
    assert app_mod.DOCS[f_row["id"]].startswith(b"%PDF")

    # Approve and direct print in mock mode
    dash = c.get("/")
    csrf = _extract_csrf(dash.get_data(as_text=True))
    c.post(f"/order/{order_id}/approve", data={"csrf": csrf}, follow_redirects=True)

    dash = c.get("/")
    csrf = _extract_csrf(dash.get_data(as_text=True))
    res = c.post(
        f"/order/{order_id}/print",
        data={"csrf": csrf, "printer": "HP LaserJet"},
        follow_redirects=True,
    )
    assert res.status_code == 200
    updated = app_mod.q("SELECT * FROM orders WHERE id=?", order_id, one=True)
    assert updated["status"] == "printed"
    assert updated["printer"] == "HP LaserJet"
    assert "Simulated print queued" in updated["print_msg"]


def test_owner_forgot_password_otp(client):
    c, app_mod = client
    _register_and_login(c, app_mod, email="reset@shop.test", mobile="9998887776")

    r = c.get("/forgot-password")
    csrf = _extract_csrf(r.get_data(as_text=True))
    res = c.post(
        "/forgot-password",
        data={"csrf": csrf, "step": "send", "user": "9998887776"},
        follow_redirects=True,
    )
    html = res.get_data(as_text=True)
    m = re.search(r"Dev mode OTP:\s*(\d{6})", html)
    assert m, f"Expected dev OTP in response, got: {html}"
    otp = m.group(1)

    csrf = _extract_csrf(html)
    res = c.post(
        "/forgot-password",
        data={
            "csrf": csrf,
            "step": "verify",
            "user": "9998887776",
            "otp": otp,
            "password": "newpassword123",
        },
        follow_redirects=True,
    )
    assert "Password reset ayyindi" in res.get_data(as_text=True)

    # Verify new password works
    csrf = _extract_csrf(res.get_data(as_text=True))
    login_res = c.post(
        "/login",
        data={"csrf": csrf, "user": "9998887776", "password": "newpassword123"},
        follow_redirects=False,
    )
    assert login_res.status_code == 302
    assert login_res.headers["Location"].endswith("/")


def test_customer_mobile_otp_required(client):
    c, app_mod = client
    shop, csrf = _register_and_login(c, app_mod)
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post(
        "/settings",
        data={
            "csrf": csrf,
            "a4_bw": "1.00",
            "require_customer_otp": "on",
            "auto_delete": "on",
        },
        follow_redirects=True,
    )

    pdf_bytes = _make_pdf_bytes(2)
    # Missing OTP should fail
    bad = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "document",
            "sender": "Anil",
            "mobile": "9000011111",
            "otp": "000000",
            "size": "a4",
            "colour": "bw",
            "copies": "1",
            "pay": "cash",
            "files": (io.BytesIO(pdf_bytes), "doc.pdf"),
        },
        content_type="multipart/form-data",
    )
    assert "Mobile OTP correct ga ivvandi" in bad.get_data(as_text=True)

    # Request OTP via endpoint
    otp_res = c.post(f"/s/{shop['token']}/send-otp", json={"mobile": "9000011111"})
    otp_json = otp_res.get_json()
    assert otp_json["ok"] is True
    otp = otp_json["dev_otp"]

    ok_res = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "document",
            "sender": "Anil",
            "mobile": "9000011111",
            "otp": otp,
            "size": "a4",
            "colour": "bw",
            "copies": "1",
            "pay": "cash",
            "files": (io.BytesIO(pdf_bytes), "doc.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert ok_res.status_code == 302


def test_payment_auto_verify_utr_webhook_and_razorpay(client):
    c, app_mod = client
    shop, csrf = _register_and_login(c, app_mod)
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post(
        "/settings",
        data={"csrf": csrf, "a4_bw": "5.00", "upi": "shop@upi", "auto_delete": "on"},
        follow_redirects=True,
    )
    shop = app_mod.q("SELECT * FROM shops WHERE id=?", shop["id"], one=True)

    # Order 1: verified via UTR + SMS webhook
    res1 = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "document",
            "sender": "Kiran",
            "mobile": "9111122222",
            "size": "a4",
            "colour": "bw",
            "copies": "1",
            "pay": "upi",
            "files": (io.BytesIO(_make_pdf_bytes(3)), "a.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    order1_id = res1.headers["Location"].rstrip("/").split("/")[-1]
    c.post(f"/s/{shop['token']}/order/{order1_id}/utr", data={"utr": "412345678901"})

    wh_res = c.post(
        "/api/payment-webhook",
        headers={"X-Webhook-Secret": shop["webhook_secret"]},
        json={"message": "Credited Rs.15.00 via UPI Ref 412345678901"},
    )
    assert wh_res.status_code == 200
    assert wh_res.get_json()["matched"] is True
    o1 = app_mod.q("SELECT * FROM orders WHERE id=?", order1_id, one=True)
    assert o1["paid"] == 1
    assert o1["paid_via"] == "utr_webhook"
    assert o1["utr"] == "412345678901"

    # Order 2: verified via Razorpay signature & webhook
    res2 = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "photo",
            "sender": "Meena",
            "mobile": "9111122223",
            "photo_size": "photo_passport",
            "copies": "1",
            "pay": "upi",
            "files": (io.BytesIO(_make_png_bytes()), "face.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    # photo_passport rate wasn't set above, so set it and retry
    assert res2.status_code == 200  # flash error
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post(
        "/settings",
        data={"csrf": csrf, "a4_bw": "5.00", "photo_passport": "30.00", "upi": "shop@upi"},
        follow_redirects=True,
    )
    res2 = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "photo",
            "sender": "Meena",
            "mobile": "9111122223",
            "photo_size": "photo_passport",
            "copies": "1",
            "pay": "upi",
            "files": (io.BytesIO(_make_png_bytes()), "face.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert res2.status_code == 302
    order2_id = res2.headers["Location"].rstrip("/").split("/")[-1]
    app_mod.q("UPDATE orders SET rzp_order_id=? WHERE id=?", "order_RzpTest1", order2_id)

    rzp_sig = hmac.new(b"rzp_secret_xyz", b"order_RzpTest1|pay_RzpPay1", hashlib.sha256).hexdigest()
    vr = c.post(
        f"/s/{shop['token']}/order/{order2_id}/razorpay-verify",
        json={
            "razorpay_order_id": "order_RzpTest1",
            "razorpay_payment_id": "pay_RzpPay1",
            "razorpay_signature": rzp_sig,
        },
    )
    assert vr.status_code == 200
    assert vr.get_json()["ok"] is True
    o2 = app_mod.q("SELECT * FROM orders WHERE id=?", order2_id, one=True)
    assert o2["paid"] == 1
    assert o2["paid_via"] == "razorpay"
    assert o2["rzp_payment_id"] == "pay_RzpPay1"


def test_docx_table_and_invalid_docx_and_photo_rejects_docx(client):
    c, app_mod = client
    from docx_utils import docx_to_pdf, is_valid_docx

    assert is_valid_docx(b"not a docx") is False
    with pytest.raises(ValueError):
        docx_to_pdf(b"not a docx")

    doc = Document()
    tbl = doc.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Item"
    tbl.cell(0, 1).text = "Price"
    tbl.cell(1, 0).text = "Print"
    tbl.cell(1, 1).text = "Rs 2"
    buf = io.BytesIO()
    doc.save(buf)
    pdf_bytes = docx_to_pdf(buf.getvalue())
    assert pdf_bytes.startswith(b"%PDF")

    shop, _ = _register_and_login(c, app_mod, email="photo@shop.test", mobile="9555544444")
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post("/settings", data={"csrf": csrf, "photo_4x6": "10.00"}, follow_redirects=True)
    res = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "photo",
            "sender": "Ram",
            "mobile": "9555511111",
            "photo_size": "photo_4x6",
            "copies": "1",
            "pay": "cash",
            "files": (io.BytesIO(buf.getvalue()), "doc.docx"),
        },
        content_type="multipart/form-data",
    )
    assert "Photos ki JPG/PNG matrame" in res.get_data(as_text=True)


def test_amount_matching_and_razorpay_webhook_and_printer_discover(client):
    c, app_mod = client
    from payment_utils import parse_upi_sms

    amt, utr = parse_upi_sms("A/c X1234 credited by Rs. 25.50. UPI Ref No: 501234567890")
    assert amt == 2550
    assert utr == "501234567890"

    shop, _ = _register_and_login(c, app_mod, email="wh@shop.test", mobile="9444433333")
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post("/settings", data={"csrf": csrf, "a4_bw": "7.00", "upi": "wh@upi"}, follow_redirects=True)
    shop = app_mod.q("SELECT * FROM shops WHERE id=?", shop["id"], one=True)

    # Printer discover should return 200 without crashing
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    disc = c.post("/printers/discover", data={"csrf": csrf}, follow_redirects=True)
    assert disc.status_code == 200

    # Amount-only SMS webhook match (no UTR submitted by customer)
    res = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "document",
            "sender": "Lakshmi",
            "mobile": "9333322222",
            "size": "a4",
            "colour": "bw",
            "copies": "1",
            "pay": "upi",
            "files": (io.BytesIO(_make_pdf_bytes(1)), "bill.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    order_id = res.headers["Location"].rstrip("/").split("/")[-1]
    wh = c.post(
        "/api/payment-webhook",
        headers={"X-Webhook-Secret": shop["webhook_secret"]},
        json={"amount": 7.0, "utr": "598765432109"},
    )
    assert wh.status_code == 200
    assert wh.get_json()["matched"] is True
    assert app_mod.q("SELECT paid, utr FROM orders WHERE id=?", order_id, one=True)["paid"] == 1

    # Razorpay server-to-server webhook
    app_mod.q("UPDATE orders SET paid=0, rzp_order_id='order_Wh1' WHERE id=?", order_id)
    body = json.dumps(
        {
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"id": "pay_Wh1", "order_id": "order_Wh1"}}},
        }
    ).encode()
    sig = hmac.new(b"wh_secret_123", body, hashlib.sha256).hexdigest()
    rzp_wh = c.post("/webhooks/razorpay", data=body, headers={"X-Razorpay-Signature": sig})
    assert rzp_wh.status_code == 200
    o = app_mod.q("SELECT paid, rzp_payment_id FROM orders WHERE id=?", order_id, one=True)
    assert o["paid"] == 1
    assert o["rzp_payment_id"] == "pay_Wh1"


def test_upi_option_register_order_and_switch(client):
    c, app_mod = client
    r = c.get("/register")
    csrf = _extract_csrf(r.get_data(as_text=True))
    # Invalid UPI rejected
    bad = c.post(
        "/register",
        data={
            "csrf": csrf,
            "owner": "Usha",
            "shop": "Usha Print",
            "address": "MG Road",
            "email": "usha@shop.test",
            "mobile": "9777766666",
            "upi": "invalid-upi",
            "password": "password123",
        },
        follow_redirects=True,
    )
    assert "Valid UPI ID ivvandi" in bad.get_data(as_text=True)

    # Valid UPI accepted during registration
    csrf = _extract_csrf(bad.get_data(as_text=True))
    ok = c.post(
        "/register",
        data={
            "csrf": csrf,
            "owner": "Usha",
            "shop": "Usha Print",
            "address": "MG Road",
            "email": "usha@shop.test",
            "mobile": "9777766666",
            "upi": "usha@ybl",
            "password": "password123",
        },
        follow_redirects=True,
    )
    assert ok.status_code == 200
    csrf = _extract_csrf(ok.get_data(as_text=True))
    c.post("/login", data={"csrf": csrf, "user": "9777766666", "password": "password123"}, follow_redirects=True)
    shop = app_mod.q("SELECT * FROM shops WHERE mobile='9777766666'", one=True)
    assert shop["upi"] == "usha@ybl"

    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post("/settings", data={"csrf": csrf, "a4_bw": "2.00", "upi": "usha@ybl"}, follow_redirects=True)

    # Customer page shows UPI option
    cust = c.get(f"/s/{shop['token']}").get_data(as_text=True)
    assert "UPI (GPay / PhonePe / Paytm)" in cust

    # Order with pay=upi shows UPI QR immediately even while pending
    res = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "document",
            "sender": "Devi",
            "mobile": "9666655555",
            "size": "a4",
            "colour": "bw",
            "copies": "1",
            "pay": "upi",
            "files": (io.BytesIO(_make_pdf_bytes(1)), "p.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    html = res.get_data(as_text=True)
    assert "upi.png" in html
    assert "usha@ybl" in html

    # Order with pay=cash can switch to UPI via pay-upi
    res2 = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "document",
            "sender": "Devi",
            "mobile": "9666655555",
            "size": "a4",
            "colour": "bw",
            "copies": "1",
            "pay": "cash",
            "files": (io.BytesIO(_make_pdf_bytes(1)), "p2.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    o2_id = res2.headers["Location"].rstrip("/").split("/")[-1]
    sw = c.post(f"/s/{shop['token']}/order/{o2_id}/pay-upi", follow_redirects=True)
    assert "upi.png" in sw.get_data(as_text=True)
    assert app_mod.q("SELECT pay FROM orders WHERE id=?", o2_id, one=True)["pay"] == "upi"


def test_shop_pcs_station_routing_and_actions(client):
    c, app_mod = client
    shop, csrf = _register_and_login(c, app_mod, email="mpc@shop.test", mobile="9222211111")
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post("/settings", data={"csrf": csrf, "a4_bw": "2.00"}, follow_redirects=True)

    # Add two PCs in the shop
    r = c.get("/")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post("/pcs", data={"csrf": csrf, "name": "Counter PC 2", "role": "Documents", "next": "dash"}, follow_redirects=True)
    r = c.get("/settings")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post("/pcs", data={"csrf": csrf, "name": "Photo PC", "role": "Photos"}, follow_redirects=True)

    pcs = app_mod.q("SELECT * FROM pcs WHERE shop_id=? ORDER BY id", shop["id"])
    assert len(pcs) == 2
    pc2 = pcs[0]
    photo_pc = pcs[1]

    # Create a customer order
    res = c.post(
        f"/s/{shop['token']}",
        data={
            "kind": "document",
            "sender": "Suresh",
            "mobile": "9111199999",
            "size": "a4",
            "colour": "bw",
            "copies": "1",
            "pay": "cash",
            "files": (io.BytesIO(_make_pdf_bytes(2)), "job.pdf"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    order_id = res.headers["Location"].rstrip("/").split("/")[-1]
    f_row = app_mod.q("SELECT * FROM files WHERE order_id=?", order_id, one=True)

    # Assign order to Counter PC 2
    r = c.get("/")
    csrf = _extract_csrf(r.get_data(as_text=True))
    c.post(f"/order/{order_id}/assign-pc", data={"csrf": csrf, "pc_name": "Counter PC 2"}, follow_redirects=True)

    # Photo PC should NOT see Counter PC 2's assigned order by default, Counter PC 2 SHOULD
    photo_html = c.get(f"/pc/{photo_pc['access_key']}").get_data(as_text=True)
    assert "Suresh" not in photo_html
    pc2_page = c.get(f"/pc/{pc2['access_key']}")
    pc2_html = pc2_page.get_data(as_text=True)
    assert "Suresh" in pc2_html

    # Counter PC 2 can view the file and approve + direct print the order
    assert c.get(f"/pc/{pc2['access_key']}/file/{f_row['id']}").status_code == 200
    pc_csrf = _extract_csrf(pc2_html)
    c.post(f"/pc/{pc2['access_key']}/order/{order_id}/approve", data={"csrf": pc_csrf}, follow_redirects=True)
    pc2_page = c.get(f"/pc/{pc2['access_key']}")
    pc_csrf = _extract_csrf(pc2_page.get_data(as_text=True))
    c.post(f"/pc/{pc2['access_key']}/order/{order_id}/print", data={"csrf": pc_csrf}, follow_redirects=True)
    updated = app_mod.q("SELECT status, pc_name FROM orders WHERE id=?", order_id, one=True)
    assert updated["status"] == "printed"
    assert updated["pc_name"] == "Counter PC 2"



