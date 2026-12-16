"""Printer QR Scanner: multi-shop print order system."""
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import time
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import quote, urlencode

import qrcode
from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    flash,
    g,
    has_request_context,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from PIL import Image, ImageDraw, ImageOps
from pypdf import PdfReader, PdfWriter
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from docx_utils import docx_to_pdf
from otp_utils import issue_otp, verify_otp
from payment_utils import (
    create_razorpay_order,
    normalize_utr,
    parse_upi_sms,
    razorpay_credentials,
    verify_razorpay_payment_signature,
    verify_razorpay_webhook_signature,
)
from print_utils import direct_print_file, list_os_printers

load_dotenv()

PORT = int(os.environ.get("PORT", "5000"))
DATA = os.environ.get("DATA_DIR") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA, exist_ok=True)
DB = os.path.join(DATA, "shop.db")
DOCS = {}  # file id -> bytes. Documents stay in RAM until the owner clicks Save.

RATES = [  # key, label
    ("a4_bw", "A4 B/W (one side)"),
    ("a4_bw_2", "A4 B/W (both sides, per sheet)"),
    ("a4_color", "A4 Colour (one side)"),
    ("a4_color_2", "A4 Colour (both sides, per sheet)"),
    ("legal_bw", "Legal B/W (one side)"),
    ("legal_bw_2", "Legal B/W (both sides)"),
    ("legal_color", "Legal Colour (one side)"),
    ("legal_color_2", "Legal Colour (both sides)"),
    ("a3_bw", "A3 B/W (one side)"),
    ("a3_bw_2", "A3 B/W (both sides)"),
    ("a3_color", "A3 Colour (one side)"),
    ("a3_color_2", "A3 Colour (both sides)"),
    ("photo_passport", "Passport photos (1 sheet)"),
    ("photo_4x6", "Photo 4x6"),
    ("photo_a4", "Photo A4"),
    ("binding", "Binding (per copy)"),
    ("lamination", "Lamination (per sheet)"),
]
LABEL = dict(RATES)
MAGIC = {".pdf": b"%PDF", ".png": b"\x89PNG", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS shops(id INTEGER PRIMARY KEY AUTOINCREMENT, owner TEXT, shop TEXT,
 address TEXT, email TEXT UNIQUE, mobile TEXT UNIQUE, password TEXT, token TEXT UNIQUE,
 upi TEXT DEFAULT '', rates TEXT DEFAULT '{}', accepting INTEGER DEFAULT 1,
 open_time TEXT DEFAULT '', close_time TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS printers(id INTEGER PRIMARY KEY, shop_id INTEGER, name TEXT, kind TEXT);
CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, shop_id INTEGER, sender TEXT, mobile TEXT,
 kind TEXT, options TEXT, pages INTEGER, amount INTEGER, pay TEXT, paid INTEGER DEFAULT 0,
 status TEXT, printer TEXT DEFAULT '', created TEXT);
CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY, order_id TEXT, name TEXT, pages INTEGER, path TEXT);
CREATE TABLE IF NOT EXISTS otps(id INTEGER PRIMARY KEY AUTOINCREMENT, purpose TEXT, target TEXT,
 shop_id INTEGER DEFAULT 0, code_hash TEXT, attempts INTEGER DEFAULT 0, expires_at INTEGER,
 used INTEGER DEFAULT 0, created_at INTEGER);
CREATE TABLE IF NOT EXISTS pcs(id INTEGER PRIMARY KEY AUTOINCREMENT, shop_id INTEGER, name TEXT,
 role TEXT DEFAULT '', access_key TEXT UNIQUE, created TEXT);
"""


def secret_key():
    env_key = os.environ.get("SECRET_KEY", "").strip()
    if env_key:
        return env_key
    path = os.path.join(DATA, "secret.key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config.update(
    SECRET_KEY=secret_key(),
    MAX_CONTENT_LENGTH=50 * 1024 * 1024,
    SESSION_COOKIE_SAMESITE="Lax",
)


def q(sql, *args, one=False):
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    with con:
        rows = con.execute(sql, args).fetchall()
    con.close()
    return (rows[0] if rows else None) if one else rows


def _ensure_columns(con, table, columns):
    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    for col, col_type, default in columns:
        if col not in have:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type} DEFAULT {default}")


def init_db():
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    _ensure_columns(
        con,
        "shops",
        (
            ("require_code", "INTEGER", 1),
            ("advance", "INTEGER", 0),
            ("auto_delete", "INTEGER", 1),
            ("require_customer_otp", "INTEGER", 0),
            ("rzp_key_id", "TEXT", "''"),
            ("rzp_key_secret", "TEXT", "''"),
            ("webhook_secret", "TEXT", "''"),
        ),
    )
    _ensure_columns(
        con,
        "orders",
        (
            ("utr", "TEXT", "''"),
            ("rzp_order_id", "TEXT", "''"),
            ("rzp_payment_id", "TEXT", "''"),
            ("paid_via", "TEXT", "''"),
            ("print_msg", "TEXT", "''"),
            ("pc_name", "TEXT", "''"),
        ),
    )
    for s in con.execute("SELECT id, webhook_secret FROM shops").fetchall():
        if not s[1]:
            con.execute("UPDATE shops SET webhook_secret=? WHERE id=?", secrets.token_hex(16), s[0])
    con.commit()
    con.close()
    cleanup()
    # Unsaved documents are lost on restart, so close those unprinted orders
    q(
        """UPDATE orders SET status='expired' WHERE status IN ('pending','approved') AND id IN
           (SELECT order_id FROM files WHERE path='')"""
    )


def day_code(shop):
    """4-digit counter code, changes every day."""
    msg = f"{shop['token']}:{datetime.now():%Y-%m-%d}".encode()
    digest = hmac.new(app.config["SECRET_KEY"].encode(), msg, hashlib.sha256).hexdigest()
    return f"{int(digest, 16) % 10000:04d}"


def cleanup():
    """Delete files of finished orders older than 24 hours. Owner-saved documents stay."""
    old = (datetime.now() - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    for f in q(
        """SELECT files.id, files.path, orders.kind FROM files
           JOIN orders ON orders.id=files.order_id JOIN shops ON shops.id=orders.shop_id
           WHERE shops.auto_delete AND orders.created < ?
           AND (orders.status IN ('rejected','cancelled','expired')
                OR (orders.status='printed' AND orders.paid))""",
        old,
    ):
        DOCS.pop(f["id"], None)
        if f["kind"] == "photo" and f["path"] and os.path.exists(f["path"]):
            os.remove(f["path"])


def select_pages(data, text):
    """Return a new PDF holding only the pages in text, like 2-5,8."""
    reader = PdfReader(io.BytesIO(data))
    total, chosen = len(reader.pages), []
    for part in text.replace(" ", "").split(","):
        m = re.fullmatch(r"(\d{1,4})(?:-(\d{1,4}))?", part)
        a, b = (int(m[1]), int(m[2] or m[1])) if m else (0, 0)
        if not 1 <= a <= b <= total:
            raise ValueError(f"Page range thappu. File lo {total} pages unnayi (udaharana: 1-3,5)")
        chosen += [n for n in range(a - 1, b) if n not in chosen]
    writer = PdfWriter()
    for n in chosen:
        writer.add_page(reader.pages[n])
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), len(chosen)


def passport_sheet(data):
    """Put 8 passport photos (35x45 mm) on one 4x6 sheet at 300 dpi."""
    try:
        photo = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        photo = ImageOps.fit(photo, (413, 531))
    except Exception:
        raise ValueError("Photo open avvaledu")
    sheet = Image.new("RGB", (1800, 1200), "white")
    draw = ImageDraw.Draw(sheet)
    for row in range(2):
        for col in range(4):
            x, y = 44 + col * 433, 59 + row * 551
            sheet.paste(photo, (x, y))
            draw.rectangle((x, y, x + 412, y + 530), outline="gray")
    out = io.BytesIO()
    sheet.save(out, "JPEG", quality=95, dpi=(300, 300))
    return out.getvalue()


def base_url():
    if os.environ.get("PUBLIC_URL"):
        return os.environ["PUBLIC_URL"].rstrip("/")
    if has_request_context():
        host = request.host.split(":")[0].lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return request.url_root.rstrip("/")
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except OSError:
        ip = "127.0.0.1"
    finally:
        s.close()
    return f"http://{ip}:{PORT}"


def is_open(shop, now=None):
    if not shop["accepting"]:
        return False
    a, b = shop["open_time"], shop["close_time"]
    if not a or not b or a == b:
        return True
    now = now or datetime.now().strftime("%H:%M")
    return a <= now < b if a < b else (now >= a or now < b)  # handles overnight


def price(rates, key, pages, copies, double=False, binding=False, lamination=False):
    """Amount in paise, or None if the shop has no rate for this choice."""
    one = rates.get(key, 0)
    if double:
        both = rates.get(key + "_2", 0)
        if not both or (pages % 2 and not one):
            return None
        per_copy, sheets = (pages // 2) * both + (pages % 2) * one, (pages + 1) // 2
    else:
        if not one:
            return None
        per_copy, sheets = pages * one, pages
    for wanted, extra, n in ((binding, "binding", 1), (lamination, "lamination", sheets)):
        if wanted:
            if not rates.get(extra):
                return None
            per_copy += rates[extra] * n
    return per_copy * copies


@app.template_filter("rs")
def rupees(paise):
    return f"₹{(paise or 0) / 100:.2f}"


@app.context_processor
def helpers():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    return {"csrf": session["csrf"], "labels": LABEL}


@app.before_request
def check_csrf():
    if request.method == "POST" and not request.path.startswith(("/s/", "/api/", "/webhooks/")):
        sent = request.form.get("csrf", "")
        if not sent or sent != session.get("csrf"):
            abort(400, "Page refresh chesi malli try cheyandi")


@app.after_request
def headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "no-store"
    return resp


def owner(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        g.shop = q("SELECT * FROM shops WHERE id=?", session.get("shop_id"), one=True)
        if not g.shop:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped


@app.get("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200


def is_valid_upi(upi):
    return bool(re.fullmatch(r"[a-zA-Z0-9.\-_]{2,}@[a-zA-Z0-9.\-]{2,}", upi))


# ---------- register / login / forgot password ----------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        f = {
            k: request.form.get(k, "").strip()[:200]
            for k in ("owner", "shop", "address", "email", "mobile")
        }
        pw = request.form.get("password", "")
        upi = request.form.get("upi", "").strip()[:80]
        f["email"] = f["email"].lower()
        if not all(f.values()):
            flash("Anni details fill cheyandi")
        elif not re.fullmatch(r"\d{10}", f["mobile"]):
            flash("10 digit mobile number ivvandi")
        elif upi and not is_valid_upi(upi):
            flash("Valid UPI ID ivvandi (udaharana: name@bank)")
        elif len(pw) < 8:
            flash("Password kanisam 8 characters")
        else:
            try:
                q(
                    """INSERT INTO shops(owner,shop,address,email,mobile,password,token,upi,webhook_secret)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    *f.values(),
                    generate_password_hash(pw),
                    secrets.token_urlsafe(9),
                    upi,
                    secrets.token_hex(16),
                )
                flash("Register ayyindi. Ippudu login cheyandi")
                return redirect(url_for("login"))
            except sqlite3.IntegrityError:
                flash("Ee email leda number tho account undi")
    return render_template("auth.html", mode="register")


FAILS = {}


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = request.form.get("user", "").strip().lower()
        count, since = FAILS.get(request.remote_addr, (0, time.time()))
        if time.time() - since > 300:
            count, since = 0, time.time()
        if count >= 5:
            flash("Chala saarlu thappu. 5 nimishalu aagandi")
        else:
            shop = q("SELECT * FROM shops WHERE email=? OR mobile=?", user, user, one=True)
            if shop and check_password_hash(shop["password"], request.form.get("password", "")):
                session.clear()
                session["shop_id"] = shop["id"]
                return redirect(url_for("dashboard"))
            FAILS[request.remote_addr] = (count + 1, since)
            flash("Email/number leda password thappu")
    return render_template("auth.html", mode="login")


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    target = request.values.get("user", "").strip().lower()
    otp_sent = False
    if request.method == "POST":
        step = request.form.get("step", "send")
        if step == "send":
            shop = q("SELECT * FROM shops WHERE email=? OR mobile=?", target, target, one=True)
            if not shop:
                flash("Ee email leda mobile tho account dorakaledu")
            else:
                try:
                    code, delivered, channel = issue_otp(
                        q, app.config["SECRET_KEY"], "owner_reset", target, shop_id=shop["id"]
                    )
                    otp_sent = True
                    if delivered:
                        flash(f"6-digit OTP mee {channel} ki pampam")
                    else:
                        flash(f"OTP generated (Dev mode OTP: {code})")
                except ValueError as e:
                    flash(str(e))
        elif step == "verify":
            otp_sent = True
            otp_code = request.form.get("otp", "").strip()
            pw = request.form.get("password", "")
            shop = q("SELECT * FROM shops WHERE email=? OR mobile=?", target, target, one=True)
            if not shop:
                flash("Account dorakaledu")
            elif len(pw) < 8:
                flash("Password kanisam 8 characters")
            elif not verify_otp(q, app.config["SECRET_KEY"], "owner_reset", target, otp_code, shop_id=shop["id"]):
                flash("OTP thappu leda expire ayyindi")
            else:
                q("UPDATE shops SET password=? WHERE id=?", generate_password_hash(pw), shop["id"])
                flash("Password reset ayyindi. Ippudu login cheyandi")
                return redirect(url_for("login"))
    return render_template("auth.html", mode="forgot", user=target, otp_sent=otp_sent)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- owner & shop PCs ----------
def _render_shop_dashboard(shop, pc=None, pc_filter="", show_all=False):
    cleanup()
    today = datetime.now().strftime("%Y-%m-%d")
    stats = q(
        """SELECT COUNT(*) total,
           COALESCE(SUM(status='pending'),0) pending,
           COALESCE(SUM(status='printed'),0) printed,
           COALESCE(SUM(CASE WHEN status='printed' THEN pages END),0) pages,
           COALESCE(SUM(CASE WHEN paid AND pay='cash' THEN amount END),0) cash,
           COALESCE(SUM(CASE WHEN paid AND pay='upi' THEN amount END),0) upi,
           (SELECT COALESCE(SUM(amount),0) FROM orders WHERE shop_id=? AND status='printed' AND NOT paid) due
           FROM orders WHERE shop_id=? AND created LIKE ?""",
        shop["id"],
        shop["id"],
        today + "%",
        one=True,
    )
    orders = []
    for o in q(
        """SELECT * FROM orders WHERE shop_id=? AND (created LIKE ? OR status IN ('pending','approved')
           OR (status='printed' AND NOT paid)) ORDER BY created DESC""",
        shop["id"],
        today + "%",
    ):
        assigned = o["pc_name"] or ""
        if pc and not show_all and assigned and assigned != pc["name"]:
            continue
        if not pc and pc_filter and assigned != pc_filter:
            continue
        orders.append(
            dict(
                o,
                options=json.loads(o["options"]),
                files=q("SELECT * FROM files WHERE order_id=?", o["id"]),
            )
        )
    pcs = q("SELECT * FROM pcs WHERE shop_id=? ORDER BY id", shop["id"])
    return render_template(
        "dash.html",
        shop=shop,
        stats=stats,
        orders=orders,
        open=is_open(shop),
        code=day_code(shop),
        url=f"{base_url()}/s/{shop['token']}",
        base=base_url(),
        printers=q("SELECT * FROM printers WHERE shop_id=?", shop["id"]),
        pcs=pcs,
        pc=pc,
        pc_filter=pc_filter,
        show_all=show_all,
    )


@app.get("/")
@owner
def dashboard():
    return _render_shop_dashboard(g.shop, pc_filter=request.args.get("pc", "").strip()[:60])


@app.get("/qr.png")
@owner
def qr_png():
    buf = io.BytesIO()
    qrcode.make(f"{base_url()}/s/{g.shop['token']}").save(buf, "PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png")


@app.post("/toggle")
@owner
def toggle():
    q("UPDATE shops SET accepting=1-accepting WHERE id=?", g.shop["id"])
    return redirect(url_for("dashboard"))


def shop_order(shop, order_id):
    o = q("SELECT * FROM orders WHERE id=? AND shop_id=?", order_id, shop["id"], one=True)
    return o or abort(404)


def my_order(order_id):
    return shop_order(g.shop, order_id)


def _order_copies_and_double(order_row):
    opts = json.loads(order_row["options"] or "[]")
    double = "Both sides" in opts
    copies = 1
    for item in opts:
        m = re.fullmatch(r"(\d+)\s+copies?", str(item))
        if m:
            copies = int(m.group(1))
            break
    return copies, double


def _load_file_bytes(file_row):
    if file_row["id"] in DOCS:
        return DOCS[file_row["id"]]
    if file_row["path"] and os.path.exists(file_row["path"]):
        with open(file_row["path"], "rb") as fh:
            return fh.read()
    return None


def _run_order_action(shop, order_id, action, form, pc_name=""):
    o = shop_order(shop, order_id)
    status = o["status"]
    needs_advance = shop["advance"] and o["amount"] >= shop["advance"] and not o["paid"]
    if action == "assign-pc":
        target_pc = form.get("pc_name", "").strip()[:60]
        q("UPDATE orders SET pc_name=? WHERE id=?", target_pc, order_id)
        return
    if action == "approve" and status == "pending" and needs_advance:
        flash("Mundu advance payment teesukondi")
    elif action in ("approve", "reject") and status == "pending":
        if action == "reject" and o["paid"]:
            flash(f"Payment {rupees(o['amount'])} venakki ivvandi")
        chosen_pc = form.get("pc_name", o["pc_name"] or pc_name).strip()[:60]
        q(
            "UPDATE orders SET status=?, pc_name=? WHERE id=?",
            "approved" if action == "approve" else "rejected",
            chosen_pc if action == "approve" else o["pc_name"],
            order_id,
        )
    elif action == "printed" and status == "approved":
        q(
            "UPDATE orders SET status='printed', printer=?, pc_name=COALESCE(NULLIF(?,''), pc_name) WHERE id=?",
            form.get("printer", "")[:60],
            pc_name,
            order_id,
        )
    elif action == "print" and status == "approved":
        printer = form.get("printer", "").strip()[:60]
        copies, double = _order_copies_and_double(o)
        order_files = q("SELECT * FROM files WHERE order_id=?", order_id)
        if not order_files:
            flash("Print cheyadaniki files levu")
            return
        messages = []
        all_ok = True
        for f in order_files:
            data = _load_file_bytes(f)
            if not data:
                all_ok = False
                messages.append(f"{f['name']}: file missing")
                break
            ok, msg = direct_print_file(data, f["name"], printer_name=printer, copies=copies, double=double)
            messages.append(msg)
            if not ok:
                all_ok = False
                break
        summary = "; ".join(messages)[:200]
        if all_ok:
            q(
                "UPDATE orders SET status='printed', printer=?, print_msg=?, pc_name=COALESCE(NULLIF(?,''), pc_name) WHERE id=?",
                printer,
                summary,
                pc_name,
                order_id,
            )
            flash(f"Direct print sent: {summary}")
        else:
            q("UPDATE orders SET print_msg=? WHERE id=?", summary, order_id)
            flash(f"Direct print fail: {summary}")
    elif action == "paid" and status in ("pending", "approved", "printed") and not o["paid"]:
        method = form.get("method")
        q(
            "UPDATE orders SET paid=1, pay=?, paid_via='manual' WHERE id=?",
            method if method in ("cash", "upi") else o["pay"],
            order_id,
        )
    elif action == "save" and status in ("approved", "printed"):
        folder = os.path.join(DATA, "saved", str(shop["id"]), "documents")
        os.makedirs(folder, exist_ok=True)
        for f in q("SELECT * FROM files WHERE order_id=?", order_id):
            if f["id"] in DOCS:
                path = os.path.join(folder, f"{f['id']}_{f['name']}")
                with open(path, "wb") as out:
                    out.write(DOCS[f["id"]])
                q("UPDATE files SET path=? WHERE id=?", path, f["id"])
        flash(f"Saved: {folder}")
    else:
        abort(409)
    if action == "reject":
        drop_files(order_id)
    latest = shop_order(shop, order_id)
    if latest["paid"] and latest["status"] == "printed":
        for f in q("SELECT id FROM files WHERE order_id=?", order_id):
            DOCS.pop(f["id"], None)


@app.post("/order/<order_id>/<action>")
@owner
def order_action(order_id, action):
    _run_order_action(g.shop, order_id, action, request.form)
    return redirect(url_for("dashboard"))


def drop_files(order_id):
    for f in q("SELECT * FROM files WHERE order_id=?", order_id):
        DOCS.pop(f["id"], None)
        if f["path"] and os.path.exists(f["path"]):
            os.remove(f["path"])


def _send_shop_file(shop_id, file_id):
    f = (
        q(
            """SELECT files.* FROM files JOIN orders ON orders.id=files.order_id
               WHERE files.id=? AND orders.shop_id=?""",
            file_id,
            shop_id,
            one=True,
        )
        or abort(404)
    )
    if file_id in DOCS:
        return send_file(io.BytesIO(DOCS[file_id]), download_name=f["name"])
    if f["path"] and os.path.exists(f["path"]):
        return send_file(f["path"])
    abort(404)


@app.get("/file/<file_id>")
@owner
def view_file(file_id):
    return _send_shop_file(g.shop["id"], file_id)


@app.route("/settings", methods=["GET", "POST"])
@owner
def settings():
    if request.method == "POST":
        rates = {}
        for key, _ in RATES:
            try:
                value = float(request.form.get(key) or 0)
            except ValueError:
                value = 0
            if 0 < value <= 100000:
                rates[key] = round(value * 100)
        times = [
            t if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t) else ""
            for t in (request.form.get("open_time", ""), request.form.get("close_time", ""))
        ]
        upi = request.form.get("upi", "").strip()[:80]
        if upi and not is_valid_upi(upi):
            flash("Valid UPI ID ivvandi (udaharana: name@bank)")
            upi = g.shop["upi"]
        q(
            "UPDATE shops SET rates=?, upi=?, open_time=?, close_time=? WHERE id=?",
            json.dumps(rates),
            upi,
            *times,
            g.shop["id"],
        )
        try:
            advance = max(0, min(float(request.form.get("advance") or 0), 100000))
        except ValueError:
            advance = 0
        q(
            """UPDATE shops SET require_code=?, auto_delete=?, advance=?,
               require_customer_otp=?, rzp_key_id=?, rzp_key_secret=? WHERE id=?""",
            int("require_code" in request.form),
            int("auto_delete" in request.form),
            round(advance * 100) if advance == advance else 0,
            int("require_customer_otp" in request.form),
            request.form.get("rzp_key_id", "").strip()[:80],
            request.form.get("rzp_key_secret", "").strip()[:80],
            g.shop["id"],
        )
        photo = request.files.get("background")
        if photo and photo.filename:
            data = photo.read()
            if data.startswith((MAGIC[".png"], MAGIC[".jpg"])):
                with open(os.path.join(DATA, f"bg_{g.shop['id']}"), "wb") as out:
                    out.write(data)
            else:
                flash("Background JPG/PNG matrame")
        flash("Settings save ayyayi")
        return redirect(url_for("settings"))
    return render_template(
        "settings.html",
        shop=g.shop,
        rates=json.loads(g.shop["rates"]),
        all_rates=RATES,
        printers=q("SELECT * FROM printers WHERE shop_id=?", g.shop["id"]),
        pcs=q("SELECT * FROM pcs WHERE shop_id=? ORDER BY id", g.shop["id"]),
        base=base_url(),
        webhook_url=f"{base_url()}/api/payment-webhook",
    )


@app.post("/printers")
@owner
def add_printer():
    name = request.form.get("name", "").strip()[:60]
    if name:
        q(
            "INSERT INTO printers(shop_id,name,kind) VALUES(?,?,?)",
            g.shop["id"],
            name,
            request.form.get("kind", "")[:30],
        )
    return redirect(url_for("settings"))


@app.post("/printers/discover")
@owner
def discover_printers():
    found = list_os_printers()
    existing = {
        r["name"].lower() for r in q("SELECT name FROM printers WHERE shop_id=?", g.shop["id"])
    }
    added = 0
    for p in found:
        if p["name"].lower() not in existing:
            q("INSERT INTO printers(shop_id,name,kind) VALUES(?,?,?)", g.shop["id"], p["name"], p["kind"])
            existing.add(p["name"].lower())
            added += 1
    if not found:
        flash("Ee PC lo OS printers dorakaledu (manual ga add cheyandi)")
    else:
        flash(f"{len(found)} printers dorikayi, {added} kothavi add ayyayi")
    return redirect(url_for("settings"))


@app.post("/printers/<int:pid>/delete")
@owner
def delete_printer(pid):
    q("DELETE FROM printers WHERE id=? AND shop_id=?", pid, g.shop["id"])
    return redirect(url_for("settings"))


@app.post("/pcs")
@owner
def add_pc():
    name = request.form.get("name", "").strip()[:60]
    role = request.form.get("role", "All").strip()[:40]
    if name:
        q(
            "INSERT INTO pcs(shop_id,name,role,access_key,created) VALUES(?,?,?,?,?)",
            g.shop["id"],
            name,
            role,
            secrets.token_urlsafe(16),
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )
        flash(f"PC '{name}' add ayyindi")
    next_url = request.form.get("next", "")
    return redirect(url_for("dashboard") if next_url == "dash" else url_for("settings"))


@app.post("/pcs/<int:pc_id>/delete")
@owner
def delete_pc(pc_id):
    q("DELETE FROM pcs WHERE id=? AND shop_id=?", pc_id, g.shop["id"])
    return redirect(url_for("settings"))


def _pc_and_shop(access_key):
    pc = q("SELECT * FROM pcs WHERE access_key=?", access_key, one=True) or abort(404)
    shop = q("SELECT * FROM shops WHERE id=?", pc["shop_id"], one=True) or abort(404)
    return pc, shop


@app.get("/pc/<access_key>")
def pc_dashboard(access_key):
    pc, shop = _pc_and_shop(access_key)
    show_all = request.args.get("all") == "1"
    return _render_shop_dashboard(shop, pc=pc, show_all=show_all)


@app.post("/pc/<access_key>/order/<order_id>/<action>")
def pc_order_action(access_key, order_id, action):
    pc, shop = _pc_and_shop(access_key)
    _run_order_action(shop, order_id, action, request.form, pc_name=pc["name"])
    return redirect(url_for("pc_dashboard", access_key=access_key))


@app.get("/pc/<access_key>/file/<file_id>")
def pc_view_file(access_key, file_id):
    _, shop = _pc_and_shop(access_key)
    return _send_shop_file(shop["id"], file_id)


@app.post("/delete-account")
@owner
def delete_account():
    if not check_password_hash(g.shop["password"], request.form.get("password", "")):
        flash("Password thappu")
        return redirect(url_for("settings"))
    sid = g.shop["id"]
    for o in q("SELECT id FROM orders WHERE shop_id=?", sid):
        drop_files(o["id"])
        q("DELETE FROM files WHERE order_id=?", o["id"])
    for table in ("orders", "printers", "otps", "pcs"):
        q(f"DELETE FROM {table} WHERE shop_id=?", sid)
    q("DELETE FROM shops WHERE id=?", sid)
    shutil.rmtree(os.path.join(DATA, "saved", str(sid)), ignore_errors=True)
    bg = os.path.join(DATA, f"bg_{sid}")
    if os.path.exists(bg):
        os.remove(bg)
    session.clear()
    return redirect(url_for("register"))


# ---------- customer (no login) ----------
def shop_by_token(token):
    return q("SELECT * FROM shops WHERE token=?", token, one=True) or abort(404)


@app.get("/s/<token>/bg")
def background(token):
    path = os.path.join(DATA, f"bg_{shop_by_token(token)['id']}")
    if not os.path.exists(path):
        abort(404)
    with open(path, "rb") as f:
        mime = "image/png" if f.read(4) == MAGIC[".png"] else "image/jpeg"
    return send_file(path, mimetype=mime)


def count_pages(name, data):
    ext = os.path.splitext(name)[1].lower()
    if ext not in MAGIC or not data.startswith(MAGIC[ext]):
        raise ValueError(f"{name}: PDF, DOCX, JPG, PNG matrame")
    if ext != ".pdf":
        return 1
    try:
        return len(PdfReader(io.BytesIO(data)).pages)
    except Exception:
        raise ValueError(f"{name}: PDF open avvaledu (password undemo chudandi)")


@app.post("/s/<token>/send-otp")
def send_customer_otp(token):
    shop = shop_by_token(token)
    payload = request.get_json(silent=True) or request.form
    mobile = str(payload.get("mobile", "")).strip()
    if not re.fullmatch(r"\d{10}", mobile):
        return jsonify({"ok": False, "error": "10 digit mobile number ivvandi"}), 400
    try:
        code, delivered, _ = issue_otp(
            q, app.config["SECRET_KEY"], "customer_order", mobile, shop_id=shop["id"]
        )
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    res = {"ok": True, "delivered": delivered}
    if not delivered:
        res["dev_otp"] = code
    return jsonify(res)


def create_order(shop, form, uploads):
    sender, mobile = form.get("sender", "").strip()[:40], form.get("mobile", "").strip()
    if not sender or not re.fullmatch(r"\d{10}", mobile):
        raise ValueError("Peru, 10 digit mobile number ivvandi")
    if q(
        "SELECT COUNT(*) n FROM orders WHERE shop_id=? AND mobile=? AND status IN ('pending','approved')",
        shop["id"],
        mobile,
        one=True,
    )["n"] >= 3:
        raise ValueError("Mee 3 orders inka pending lo unnayi. Avi ayyaka pampandi")
    if q("SELECT COUNT(*) n FROM orders WHERE shop_id=? AND status='pending'", shop["id"], one=True)["n"] >= 50:
        raise ValueError("Shop lo chala orders unnayi. Konchem sepu aagandi")
    if shop["require_code"]:
        key = ("code", request.remote_addr, shop["id"])
        count, since = FAILS.get(key, (0, time.time()))
        if time.time() - since > 300:
            count, since = 0, time.time()
        if count >= 5:
            raise ValueError("Chala saarlu thappu code. 5 nimishalu aagandi")
        if form.get("code", "").strip() != day_code(shop):
            FAILS[key] = (count + 1, since)
            raise ValueError("Counter lo unna 4-digit code correct ga ivvandi")
    if shop["require_customer_otp"]:
        if not verify_otp(
            q,
            app.config["SECRET_KEY"],
            "customer_order",
            mobile,
            form.get("otp", "").strip(),
            shop_id=shop["id"],
        ):
            raise ValueError("Mobile OTP correct ga ivvandi")
    kind = "photo" if form.get("kind") == "photo" else "document"
    try:
        copies = int(form.get("copies", 1))
    except ValueError:
        copies = 0
    if not 1 <= copies <= 500:
        raise ValueError("Copies 1 nundi 500 madhya undali")
    files = []
    for u in uploads:
        if u.filename:
            data = u.read()
            ext = os.path.splitext(u.filename)[1].lower()
            stem = os.path.splitext(secure_filename(u.filename))[0][:50] or "file"
            if kind == "photo" and ext in (".pdf", ".docx"):
                raise ValueError("Photos ki JPG/PNG matrame")
            if ext == ".docx":
                data = docx_to_pdf(data)
                ext = ".pdf"
                pages = count_pages(stem + ".pdf", data)
            else:
                pages = count_pages(u.filename, data)
            wanted = form.get("page_range", "").strip()
            if kind == "document" and wanted:
                if ext != ".pdf" or sum(1 for x in uploads if x.filename) != 1:
                    raise ValueError("Page range okka PDF/DOCX file ki matrame")
                data, pages = select_pages(data, wanted)
            if kind == "photo" and form.get("photo_size") == "photo_passport":
                data, stem, ext = passport_sheet(data), stem + "_passport", ".jpg"
            files.append((secrets.token_hex(8), stem + ext, pages, data))
    if not files or len(files) > 20:
        raise ValueError("1 nundi 20 files select cheyandi")
    rates = json.loads(shop["rates"])
    if kind == "photo":
        key = form.get("photo_size", "")
        if key not in ("photo_passport", "photo_4x6", "photo_a4"):
            raise ValueError("Photo size select cheyandi")
        amounts = [price(rates, key, 1, copies) for _ in files]
        options = [LABEL[key], f"{copies} copies"]
    else:
        size, colour = form.get("size"), form.get("colour")
        if size not in ("a4", "legal", "a3") or colour not in ("bw", "color"):
            raise ValueError("Paper size, colour select cheyandi")
        double, bind, lam = (form.get(k) == "1" for k in ("double", "binding", "lamination"))
        amounts = [price(rates, f"{size}_{colour}", f[2], copies, double, bind, lam) for f in files]
        options = [
            size.upper(),
            "Colour" if colour == "color" else "B/W",
            "Both sides" if double else "One side",
            f"{copies} copies",
        ]
        options += ["Binding"] * bind + ["Lamination"] * lam
    if None in amounts:
        raise ValueError("Ee option ki shop rate pettaledu. Vere option select cheyandi")
    order_id = secrets.token_urlsafe(12)
    pay = "upi" if form.get("pay") == "upi" and shop["upi"] else "cash"
    for fid, name, pages, data in files:
        path = ""
        if kind == "photo":  # photos go straight to the PC, in their own folder
            folder = os.path.join(DATA, "saved", str(shop["id"]), "photos")
            os.makedirs(folder, exist_ok=True)
            path = os.path.join(folder, f"{fid}_{name}")
            with open(path, "wb") as out:
                out.write(data)
        else:
            DOCS[fid] = data
        q("INSERT INTO files VALUES(?,?,?,?,?)", fid, order_id, name, pages, path)
    q(
        """INSERT INTO orders(id,shop_id,sender,mobile,kind,options,pages,amount,pay,status,created)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        order_id,
        shop["id"],
        sender,
        mobile,
        kind,
        json.dumps(options),
        sum(f[2] for f in files) * copies,
        sum(amounts),
        pay,
        "pending",
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    return order_id


@app.route("/s/<token>", methods=["GET", "POST"])
def customer(token):
    shop = shop_by_token(token)
    rates = json.loads(shop["rates"])
    if request.method == "POST" and is_open(shop):
        try:
            order_id = create_order(shop, request.form, request.files.getlist("files"))
            return redirect(url_for("order_page", token=token, order_id=order_id))
        except ValueError as e:
            flash(str(e))
    return render_template(
        "customer.html",
        shop=shop,
        rates=rates,
        open=is_open(shop),
        all_rates=RATES,
        has_bg=os.path.exists(os.path.join(DATA, f"bg_{shop['id']}")),
    )


def get_order(shop, order_id):
    return q("SELECT * FROM orders WHERE id=? AND shop_id=?", order_id, shop["id"], one=True) or abort(404)


def upi_link(shop, order):
    return "upi://pay?" + urlencode(
        {
            "pa": shop["upi"],
            "pn": shop["shop"],
            "cu": "INR",
            "am": f"{order['amount'] / 100:.2f}",
            "tn": f"Order {order['id'][:8]}",
        },
        quote_via=quote,
        safe="@",
    )


@app.get("/s/<token>/order/<order_id>")
def order_page(token, order_id):
    shop = shop_by_token(token)
    order = get_order(shop, order_id)
    key_id, key_secret = razorpay_credentials(shop)
    return render_template(
        "order.html",
        shop=shop,
        order=order,
        upi=upi_link(shop, order) if shop["upi"] else "",
        rzp_key_id=key_id if (key_id and key_secret) else "",
    )


@app.post("/s/<token>/order/<order_id>/cancel")
def cancel_order(token, order_id):
    order = get_order(shop_by_token(token), order_id)
    if order["status"] == "pending" and not order["paid"]:
        q("UPDATE orders SET status='cancelled' WHERE id=? AND status='pending'", order_id)
        drop_files(order_id)
    return redirect(url_for("order_page", token=token, order_id=order_id))


@app.get("/s/<token>/order/<order_id>/upi.png")
def upi_png(token, order_id):
    shop = shop_by_token(token)
    order = get_order(shop, order_id)
    if not shop["upi"]:
        abort(404)
    buf = io.BytesIO()
    qrcode.make(upi_link(shop, order)).save(buf, "PNG")
    buf.seek(0)
    return send_file(buf, mimetype="image/png")


@app.post("/s/<token>/order/<order_id>/pay-upi")
def switch_to_upi(token, order_id):
    shop = shop_by_token(token)
    order = get_order(shop, order_id)
    if shop["upi"] and not order["paid"] and order["status"] not in ("rejected", "cancelled", "expired"):
        q("UPDATE orders SET pay='upi' WHERE id=?", order_id)
    return redirect(url_for("order_page", token=token, order_id=order_id))


@app.post("/s/<token>/order/<order_id>/utr")
def submit_utr(token, order_id):
    shop = shop_by_token(token)
    order = get_order(shop, order_id)
    utr = normalize_utr(request.form.get("utr", ""))
    if len(utr) < 10:
        flash("Correct 12-digit UPI UTR / Ref number ivvandi")
    elif not order["paid"] and order["status"] not in ("rejected", "cancelled", "expired"):
        q("UPDATE orders SET utr=? WHERE id=?", utr, order_id)
        flash("UTR save ayyindi. Auto-verify kosam wait cheyandi leda counter lo chupinchandi")
    return redirect(url_for("order_page", token=token, order_id=order_id))


@app.post("/s/<token>/order/<order_id>/razorpay-order")
def rzp_create(token, order_id):
    shop = shop_by_token(token)
    order = get_order(shop, order_id)
    if order["paid"]:
        return jsonify({"ok": False, "error": "Already paid"}), 400
    key_id, key_secret = razorpay_credentials(shop)
    if not key_id or not key_secret:
        return jsonify({"ok": False, "error": "Razorpay not configured"}), 400
    try:
        rzp_order = create_razorpay_order(key_id, key_secret, order["amount"], order["id"])
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 502
    q("UPDATE orders SET rzp_order_id=? WHERE id=?", rzp_order["id"], order_id)
    return jsonify(
        {
            "ok": True,
            "key_id": key_id,
            "rzp_order_id": rzp_order["id"],
            "amount": order["amount"],
            "shop_name": shop["shop"],
            "sender": order["sender"],
            "mobile": order["mobile"],
        }
    )


@app.post("/s/<token>/order/<order_id>/razorpay-verify")
def rzp_verify(token, order_id):
    shop = shop_by_token(token)
    order = get_order(shop, order_id)
    payload = request.get_json(silent=True) or request.form
    rzp_order_id = str(payload.get("razorpay_order_id", "")).strip()
    rzp_payment_id = str(payload.get("razorpay_payment_id", "")).strip()
    rzp_signature = str(payload.get("razorpay_signature", "")).strip()
    _, key_secret = razorpay_credentials(shop)
    if not rzp_order_id or rzp_order_id != order["rzp_order_id"]:
        return jsonify({"ok": False, "error": "Order mismatch"}), 400
    if not verify_razorpay_payment_signature(key_secret, rzp_order_id, rzp_payment_id, rzp_signature):
        return jsonify({"ok": False, "error": "Invalid signature"}), 400
    q(
        "UPDATE orders SET paid=1, pay='upi', paid_via='razorpay', rzp_payment_id=? WHERE id=?",
        rzp_payment_id,
        order_id,
    )
    if order["status"] == "printed":
        for f in q("SELECT id FROM files WHERE order_id=?", order_id):
            DOCS.pop(f["id"], None)
    return jsonify({"ok": True})


@app.post("/webhooks/razorpay")
def razorpay_webhook():
    raw_body = request.get_data()
    sig = request.headers.get("X-Razorpay-Signature", "")
    secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "").strip()
    if not verify_razorpay_webhook_signature(secret, raw_body, sig):
        abort(403)
    data = request.get_json(force=True, silent=True) or {}
    if data.get("event") in ("payment.captured", "order.paid"):
        entity = data.get("payload", {}).get("payment", {}).get("entity", {})
        rzp_order_id = entity.get("order_id", "")
        rzp_payment_id = entity.get("id", "")
        if rzp_order_id:
            q(
                "UPDATE orders SET paid=1, pay='upi', paid_via='razorpay', rzp_payment_id=? WHERE rzp_order_id=? AND NOT paid",
                rzp_payment_id,
                rzp_order_id,
            )
    return jsonify({"ok": True})


@app.post("/api/payment-webhook")
def payment_webhook():
    """Auto-verify UPI payments from SMS-forwarder apps or payment webhooks."""
    data = request.get_json(silent=True) or request.form.to_dict()
    provided_secret = (
        request.headers.get("X-Webhook-Secret", "").strip()
        or request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    )
    global_secret = os.environ.get("PAYMENT_WEBHOOK_SECRET", "").strip()

    shop = None
    shop_token = str(data.get("shop_token", "")).strip()
    if shop_token:
        shop = q("SELECT * FROM shops WHERE token=?", shop_token, one=True)

    authorized = False
    if global_secret and hmac.compare_digest(provided_secret, global_secret):
        authorized = True
    elif provided_secret:
        if shop and shop["webhook_secret"] and hmac.compare_digest(provided_secret, shop["webhook_secret"]):
            authorized = True
        else:
            matched_shop = q("SELECT * FROM shops WHERE webhook_secret=?", provided_secret, one=True)
            if matched_shop:
                shop = matched_shop
                authorized = True

    if not authorized:
        abort(403)

    utr = normalize_utr(str(data.get("utr", "")))
    amount_paise = None
    if data.get("amount_paise") is not None:
        try:
            amount_paise = int(data["amount_paise"])
        except (ValueError, TypeError):
            amount_paise = None
    elif data.get("amount") is not None:
        try:
            amount_paise = round(float(data["amount"]) * 100)
        except (ValueError, TypeError):
            amount_paise = None

    sms_text = str(data.get("message", "") or data.get("upi_text", ""))
    if sms_text:
        parsed_amt, parsed_utr = parse_upi_sms(sms_text)
        if amount_paise is None:
            amount_paise = parsed_amt
        if not utr:
            utr = parsed_utr

    matched = None
    scope_sql = "AND shop_id=?" if shop else ""
    scope_args = (shop["id"],) if shop else ()

    if utr:
        rows = q(
            f"""SELECT * FROM orders WHERE utr=? AND NOT paid
                AND status IN ('pending','approved','printed') {scope_sql}""",
            utr,
            *scope_args,
        )
        if len(rows) == 1:
            matched = rows[0]

    if not matched and amount_paise:
        rows = q(
            f"""SELECT * FROM orders WHERE amount=? AND NOT paid
                AND status IN ('pending','approved','printed') {scope_sql}
                ORDER BY created DESC""",
            amount_paise,
            *scope_args,
        )
        if len(rows) == 1:
            matched = rows[0]

    if not matched:
        return jsonify({"ok": True, "matched": False, "reason": "No unique unpaid order matched"})

    q(
        "UPDATE orders SET paid=1, pay='upi', paid_via='utr_webhook', utr=COALESCE(NULLIF(?,''), utr) WHERE id=?",
        utr,
        matched["id"],
    )
    if matched["status"] == "printed":
        for f in q("SELECT id FROM files WHERE order_id=?", matched["id"]):
            DOCS.pop(f["id"], None)
    return jsonify({"ok": True, "matched": True, "order_id": matched["id"]})


init_db()

if __name__ == "__main__":
    print(f"Owner login: http://127.0.0.1:{PORT}   (other PCs: {base_url()})")
    app.run(host="0.0.0.0", port=PORT, debug=os.environ.get("FLASK_DEBUG") == "1")
