import hashlib
import io
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import quote

from flask import (
    Flask, abort, flash, jsonify, redirect, render_template,
    request, send_file, session, url_for
)
from PIL import Image
from pypdf import PdfReader
import qrcode


BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "private_uploads"
TEST_OUTPUT_ROOT = BASE_DIR / "dry_run"
DB_PATH = BASE_DIR / "kiosk.db"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_REQUEST_FILES = 10
MAX_REQUEST_BYTES = MAX_UPLOAD_BYTES * MAX_REQUEST_FILES
CLEANUP_INTERVAL_SECONDS = 12 * 60 * 60
PAYMENT_LOCK_CHECK_SECONDS = 60
PAYMENT_LOCK_TIMEOUT_SECONDS = 5 * 60

UPLOAD_DIR.mkdir(exist_ok=True)
TEST_OUTPUT_ROOT.mkdir(exist_ok=True)
(TEST_OUTPUT_ROOT / "Printer 1").mkdir(exist_ok=True)
(TEST_OUTPUT_ROOT / "Printer 2").mkdir(exist_ok=True)

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def utcnow():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def init_db():
    with db() as conn:
        settings_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(settings)")
        } if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
        ).fetchone() else set()
        if settings_columns and "id" not in settings_columns:
            conn.execute("ALTER TABLE settings RENAME TO settings_old")
            settings_columns = set()

        jobs_columns = {
            row["name"] for row in conn.execute("PRAGMA table_info(jobs)")
        } if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone() else set()
        required_job_columns = {
            "id", "stored_name", "original_ext", "pages", "mode", "sides",
            "copies", "amount", "status", "print_attempted", "created_at",
            "expires_at",
        }
        if jobs_columns and not required_job_columns.issubset(jobs_columns):
            conn.execute("ALTER TABLE jobs RENAME TO jobs_old")
            jobs_columns = set()

        settings_table_exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
        ).fetchone()
        if settings_table_exists:
            settings_columns_now = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(settings)")
            }
            if "active_job_id" not in settings_columns_now:
                conn.execute(
                    "ALTER TABLE settings ADD COLUMN active_job_id TEXT NOT NULL DEFAULT ''"
                )
            if "active_job_locked_at" not in settings_columns_now:
                conn.execute(
                    "ALTER TABLE settings ADD COLUMN active_job_locked_at TEXT NOT NULL DEFAULT ''"
                )
            if "payment_qr_name" not in settings_columns_now:
                conn.execute(
                    "ALTER TABLE settings ADD COLUMN payment_qr_name TEXT NOT NULL DEFAULT ''"
                )
            if "temp_qr_payment_mode" not in settings_columns_now:
                conn.execute(
                    "ALTER TABLE settings ADD COLUMN temp_qr_payment_mode INTEGER NOT NULL DEFAULT 0"
                )
            if "kiosk_slug" not in settings_columns_now:
                conn.execute(
                    "ALTER TABLE settings ADD COLUMN kiosk_slug TEXT NOT NULL DEFAULT ''"
                )


        conn.executescript("""
        CREATE TABLE IF NOT EXISTS settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            upi_id TEXT NOT NULL DEFAULT '',
            payee_name TEXT NOT NULL DEFAULT '',
            bw_price REAL NOT NULL DEFAULT 0,
            colour_price REAL NOT NULL DEFAULT 0,
            printer1 TEXT NOT NULL DEFAULT '',
            printer2 TEXT NOT NULL DEFAULT '',
            public_address TEXT NOT NULL DEFAULT '',
            paused INTEGER NOT NULL DEFAULT 0,
            test_mode INTEGER NOT NULL DEFAULT 1,
            admin_password_hash TEXT NOT NULL DEFAULT '',
            sumatra_path TEXT NOT NULL DEFAULT '',
            payment_qr_name TEXT NOT NULL DEFAULT '',
            temp_qr_payment_mode INTEGER NOT NULL DEFAULT 0,
            kiosk_slug TEXT NOT NULL DEFAULT '',
            active_job_id TEXT NOT NULL DEFAULT '',
            active_job_locked_at TEXT NOT NULL DEFAULT ''
        );
        INSERT OR IGNORE INTO settings (id) VALUES (1);

        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            customer_name TEXT NOT NULL DEFAULT '',
            stored_name TEXT NOT NULL,
            original_ext TEXT NOT NULL,
            pages INTEGER NOT NULL,
            mode TEXT NOT NULL CHECK (mode IN ('bw', 'colour')),
            sides TEXT NOT NULL CHECK (sides IN ('one', 'two')),
            copies INTEGER NOT NULL CHECK (copies >= 1),
            amount TEXT NOT NULL,
            status TEXT NOT NULL,
            print_attempted INTEGER NOT NULL DEFAULT 0,
            print_started_at TEXT,
            paid_at TEXT,
            confirmed_at TEXT,
            payment_utr TEXT NOT NULL DEFAULT '',
            amount_paid TEXT NOT NULL DEFAULT '',
            payer_name TEXT NOT NULL DEFAULT '',
            payment_time TEXT NOT NULL DEFAULT '',
            payment_started_at TEXT,
            upi_opened_at TEXT,
            payment_returned_at TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
        CREATE INDEX IF NOT EXISTS idx_jobs_expires ON jobs(expires_at);
        CREATE TABLE IF NOT EXISTS job_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            stored_name TEXT NOT NULL,
            original_ext TEXT NOT NULL,
            pages INTEGER NOT NULL,
            FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
        );
        """)
        job_columns_now = {
            row["name"] for row in conn.execute("PRAGMA table_info(jobs)")
        }
        if "customer_name" not in job_columns_now:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN customer_name TEXT NOT NULL DEFAULT ''"
            )
        if "payment_utr" not in job_columns_now:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN payment_utr TEXT NOT NULL DEFAULT ''"
            )
        if "amount_paid" not in job_columns_now:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN amount_paid TEXT NOT NULL DEFAULT ''"
            )
        if "payer_name" not in job_columns_now:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN payer_name TEXT NOT NULL DEFAULT ''"
            )
        if "payment_time" not in job_columns_now:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN payment_time TEXT NOT NULL DEFAULT ''"
            )
        if "payment_started_at" not in job_columns_now:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN payment_started_at TEXT"
            )
        if "upi_opened_at" not in job_columns_now:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN upi_opened_at TEXT"
            )
        if "payment_returned_at" not in job_columns_now:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN payment_returned_at TEXT"
            )
        old_settings_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings_old'"
        ).fetchone()
        if old_settings_table:
            old_columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(settings_old)")
            }
            old = conn.execute("SELECT * FROM settings_old").fetchone()
            if old:
                for column in (
                    "upi_id", "payee_name", "bw_price", "colour_price",
                    "printer1", "printer2", "public_address", "paused",
                    "test_mode", "admin_password_hash", "sumatra_path",
                ):
                    if column in old_columns and column in old.keys():
                        conn.execute(
                            f"UPDATE settings SET {column}=? WHERE id=1",
                            (old[column],),
                        )
            conn.execute("DROP TABLE settings_old")
        row = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
        if not row["kiosk_slug"]:
            conn.execute(
                "UPDATE settings SET kiosk_slug=? WHERE id=1",
                (secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:10].lower(),),
            )
        if not row["admin_password_hash"]:
            password = os.environ.get("ADMIN_PASSWORD")
            if not password:
                password = "12345"
                print("[FIRST RUN] Default admin password: 12345")
            conn.execute(
                "UPDATE settings SET admin_password_hash=? WHERE id=1",
                (hash_password(password),),
            )


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.sha256((salt + password).encode()).hexdigest()
    return f"sha256${salt}${digest}"


def verify_password(password, stored):
    try:
        algorithm, salt, digest = stored.split("$", 2)
        if algorithm != "sha256":
            return False
        candidate = hashlib.sha256((salt + password).encode()).hexdigest()
        return secrets.compare_digest(candidate, digest)
    except ValueError:
        return False


def settings():
    with db() as conn:
        return conn.execute("SELECT * FROM settings WHERE id=1").fetchone()


def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_urlsafe(32)
        session["csrf_token"] = token
    return token


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def protect_post():
    if request.method == "POST":
        supplied = request.form.get("csrf_token", "")
        if not supplied or not secrets.compare_digest(supplied, session.get("csrf_token", "")):
            abort(400, "Invalid or missing CSRF token")


def admin_required(view):
    def wrapped(*args, **kwargs):
        if not session.get("admin"):
            return redirect(url_for("admin_login", next=request.path))
        return view(*args, **kwargs)
    wrapped.__name__ = view.__name__
    return wrapped


def real_pdf(data_or_path):
    if isinstance(data_or_path, bytes):
        if not data_or_path.startswith(b"%PDF-"):
            return False
        source = io.BytesIO(data_or_path)
    else:
        try:
            with open(data_or_path, "rb") as stream:
                if not stream.read(5).startswith(b"%PDF-"):
                    return False
            source = str(data_or_path)
        except Exception:
            return False
    try:
        if isinstance(source, str):
            reader = PdfReader(source, strict=False)
        else:
            reader = PdfReader(source, strict=False)
        return len(reader.pages) > 0
    except Exception:
        return False


def real_image(data_or_path):
    try:
        if isinstance(data_or_path, bytes):
            with Image.open(io.BytesIO(data_or_path)) as image:
                image.verify()
        else:
            with Image.open(str(data_or_path)) as image:
                image.verify()
        return True
    except Exception:
        return False


def count_pdf_pages(data_or_path):
    if isinstance(data_or_path, bytes):
        return len(PdfReader(io.BytesIO(data_or_path), strict=False).pages)
    return len(PdfReader(str(data_or_path), strict=False).pages)


def valid_upi_id(value):
    return bool(re.fullmatch(r"[A-Za-z0-9._-]{2,}@[A-Za-z0-9.-]{2,}", value.strip()))


def build_upi_payment_link(job_id, amount, upi_id, payee_name):
    return (
        f"upi://pay?pa={quote(upi_id.strip(), safe='')}"
        f"&pn={quote(payee_name.strip(), safe='')}"
        f"&am={quote(str(amount), safe='')}"
        f"&cu=INR"
        f"&tn={quote(f'Print order {job_id}', safe='')}"
        f"&tr={quote(job_id, safe='')}"
    )


def detect_upload(data):
    if isinstance(data, bytes):
        header = data[:8]
    else:
        with open(data, "rb") as stream:
            header = stream.read(8)
    if isinstance(data, bytes):
        body = data
    else:
        body = data
    if real_pdf(body):
        return "pdf", count_pdf_pages(body)
    if header.startswith(b"\xff\xd8\xff") and real_image(body):
        return "jpg", 1
    if header.startswith(b"\x89PNG\r\n\x1a\n") and real_image(body):
        return "png", 1
    return None, 0


def safe_delete(job):
    with db() as conn:
        documents = conn.execute(
            "SELECT stored_name FROM job_documents WHERE job_id=?",
            (job["id"],),
        ).fetchall()
    names = [row["stored_name"] for row in documents]
    if job["stored_name"] not in names:
        names.append(job["stored_name"])
    for name in names:
        try:
            (UPLOAD_DIR / name).unlink(missing_ok=True)
        except OSError:
            pass


def active_payment_job_id():
    s = settings()
    job_id = s["active_job_id"] or ""
    locked_at = s["active_job_locked_at"] or ""
    if not job_id:
        return ""
    if locked_at:
        try:
            locked = datetime.strptime(locked_at, "%Y-%m-%d %H:%M:%S")
            if datetime.now(timezone.utc).replace(tzinfo=None) - locked > timedelta(seconds=PAYMENT_LOCK_TIMEOUT_SECONDS):
                release_payment_lock(job_id)
                return ""
        except ValueError:
            release_payment_lock(job_id)
            return ""
    return job_id


def try_acquire_payment_lock(job_id):
    with db() as conn:
        result = conn.execute(
            "UPDATE settings SET active_job_id=?,active_job_locked_at=? "
            "WHERE id=1 AND (active_job_id='' OR active_job_id=?)",
            (job_id, utcnow(), job_id),
        )
        return result.rowcount == 1


def release_payment_lock(job_id):
    with db() as conn:
        conn.execute(
            "UPDATE settings SET active_job_id='',active_job_locked_at='' "
            "WHERE id=1 AND active_job_id=?",
            (job_id,),
        )


@app.route("/")
def index():
    s = settings()
    if s["paused"]:
        return render_template("paused.html")
    active_job = s["active_job_id"]
    if active_job and active_job != session.get("job_id"):
        return render_template("busy.html")
    csrf_token()
    return render_template("index.html")


@app.route("/k/<slug>")
def kiosk_link(slug):
    s = settings()
    if slug != s["kiosk_slug"]:
        abort(404)
    session["kiosk_slug"] = slug
    return index()


@app.route("/upload", methods=["POST"])
def upload():
    s = settings()
    if s["paused"]:
        abort(403, "The kiosk is paused")
    active_job = s["active_job_id"]
    if active_job and active_job != session.get("job_id"):
        return render_template("busy.html"), 409
    customer_name = request.form.get("customer_name", "").strip()
    if not customer_name or len(customer_name) > 100:
        flash("Enter your name.")
        return redirect(url_for("index"))
    upload_files = [
        item for item in request.files.getlist("documents")
        if item and item.filename
    ]
    if not upload_files:
        flash("Choose one or more PDF, JPG or PNG files.")
        return redirect(url_for("index"))
    if len(upload_files) > MAX_REQUEST_FILES:
        flash("You can upload up to 10 files at once.")
        return redirect(url_for("index"))

    accepted = []
    for upload_file in upload_files:
        stored_name = secrets.token_hex(16)
        path = UPLOAD_DIR / stored_name
        temp = path.with_suffix(".tmp")
        size = 0
        with temp.open("wb") as output:
            while True:
                chunk = upload_file.stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    break
                output.write(chunk)
        if size > MAX_UPLOAD_BYTES:
            temp.unlink(missing_ok=True)
            for stored_name, _ext, _pages in accepted:
                (UPLOAD_DIR / stored_name).unlink(missing_ok=True)
            flash("A file is too large. Maximum size is 20 MB per file.")
            return redirect(url_for("index"))
        os.replace(temp, path)
        ext, pages = detect_upload(path)
        if not ext:
            path.unlink(missing_ok=True)
            for stored_name, _ext, _pages in accepted:
                (UPLOAD_DIR / stored_name).unlink(missing_ok=True)
            flash("Upload rejected. Only real PDF, JPG or PNG files are accepted.")
            return redirect(url_for("index"))
        accepted.append((stored_name, ext, pages))

    first_name, first_ext, _first_pages = accepted[0]
    total_pages = sum(pages for _stored_name, _ext, pages in accepted)
    job_id = secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:8].upper()
    now = utcnow()
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        conn.execute(
            """INSERT INTO jobs
               (id,customer_name,stored_name,original_ext,pages,mode,sides,copies,amount,status,
                created_at,expires_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                job_id, customer_name, first_name, first_ext, total_pages, "bw", "one", 1,
                "0.00", "pending_payment", now, expires,
            ),
        )
        conn.executemany(
            "INSERT INTO job_documents (job_id,stored_name,original_ext,pages) "
            "VALUES (?,?,?,?)",
            [
                (job_id, stored_name, ext, pages)
                for stored_name, ext, pages in accepted
            ],
        )
    session["job_id"] = job_id
    return redirect(url_for("options", job_id=job_id))


@app.route("/job/<job_id>/options", methods=["GET", "POST"])
def options(job_id):
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job or job["status"] not in ("pending_payment",):
        abort(404)
    active_job = active_payment_job_id()
    if active_job and active_job != job_id:
        return render_template("busy.html"), 409
    s = settings()
    if request.method == "POST":
        mode = request.form.get("mode")
        sides = request.form.get("sides")
        try:
            copies = int(request.form.get("copies", "1"))
        except ValueError:
            copies = 0
        if mode not in ("bw", "colour") or sides not in ("one", "two") or copies < 1 or copies > 999:
            flash("Choose valid print options.")
            return redirect(url_for("options", job_id=job_id))
        price = Decimal(str(s["bw_price"] if mode == "bw" else s["colour_price"]))
        amount = (Decimal(job["pages"]) * Decimal(copies) * price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        with db() as conn:
            conn.execute(
                "UPDATE jobs SET mode=?,sides=?,copies=?,amount=? WHERE id=?",
                (mode, sides, copies, str(amount), job_id),
            )
        if not try_acquire_payment_lock(job_id):
            return render_template("busy.html"), 409
        session["job_id"] = job_id
        return redirect(url_for("payment", job_id=job_id))
    return render_template("options.html", job=job)


@app.route("/payment-qr")
def payment_qr():
    s = settings()
    name = s["payment_qr_name"] if "payment_qr_name" in s.keys() else ""
    if not name:
        abort(404)
    path = UPLOAD_DIR / name
    if not path.exists():
        abort(404)
    return send_file(path)


def custom_payment_qr_available():
    s = settings()
    name = s["payment_qr_name"] if "payment_qr_name" in s.keys() else ""
    return bool(name and (UPLOAD_DIR / name).is_file())


def valid_kiosk_slug(value):
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{3,64}", value.strip()))


def generate_kiosk_slug():
    return secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:12].lower()


def public_kiosk_address(request_url_root=None):
    s = settings()
    base = s["public_address"].rstrip("/") if s["public_address"] else (
        request_url_root.rstrip("/") if request_url_root else ""
    )
    slug = s["kiosk_slug"].strip()
    if not base:
        return ""
    return f"{base}/k/{quote(slug, safe='')}" if slug else base


@app.route("/job/<job_id>/payment")
def payment(job_id):
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job or job["status"] not in ("pending_payment", "paid_pending_confirmation"):
        abort(404)
    if active_payment_job_id() != job_id:
        return render_template("busy.html"), 409
    with db() as conn:
        conn.execute(
            "UPDATE jobs SET payment_started_at=COALESCE(payment_started_at,?) "
            "WHERE id=?",
            (utcnow(), job_id),
        )
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    s = settings()
    upi = build_upi_payment_link(
        job_id,
        job["amount"],
        s["upi_id"],
        s["payee_name"],
    )
    has_custom_qr = custom_payment_qr_available()
    return render_template(
        "payment.html",
        job=job,
        upi=upi,
        has_custom_qr=has_custom_qr,
        upi_id=s["upi_id"],
        payee_name=s["payee_name"],
        temp_qr_payment_mode=bool(s["temp_qr_payment_mode"]),
    )


@app.route("/job/<job_id>/payment-event", methods=["POST"])
def record_payment_event(job_id):
    if active_payment_job_id() != job_id:
        return jsonify(active=False), 409
    event = request.form.get("event", "").strip()
    column = {
        "opened": "upi_opened_at",
        "returned": "payment_returned_at",
    }.get(event)
    if not column:
        return jsonify(ok=False), 400
    with db() as conn:
        conn.execute(
            f"UPDATE jobs SET {column}=COALESCE({column},?) WHERE id=?",
            (utcnow(), job_id),
        )
    return jsonify(ok=True)


@app.route("/job/<job_id>/heartbeat")
def payment_heartbeat(job_id):
    if active_payment_job_id() != job_id:
        return jsonify(active=False), 409
    with db() as conn:
        conn.execute(
            "UPDATE settings SET active_job_locked_at=? "
            "WHERE id=1 AND active_job_id=?",
            (utcnow(), job_id),
        )
    return jsonify(active=True)


@app.route("/upi-qr/<job_id>")
def upi_qr(job_id):
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job:
        abort(404)
    if active_payment_job_id() != job_id:
        abort(409)
    s = settings()
    upi = build_upi_payment_link(
        job_id,
        job["amount"],
        s["upi_id"],
        s["payee_name"],
    )
    image = qrcode.make(upi)
    output = io.BytesIO()
    image.save(output, "PNG")
    output.seek(0)
    return send_file(output, mimetype="image/png")


@app.route("/job/<job_id>/paid", methods=["POST"])
def mark_paid(job_id):
    if active_payment_job_id() != job_id:
        return render_template("busy.html"), 409
    with db() as conn:
        row = conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row and row["status"] == "pending_payment":
            conn.execute(
                "UPDATE jobs SET status='paid_pending_confirmation',paid_at=? "
                "WHERE id=?",
                (utcnow(), job_id),
            )
    release_payment_lock(job_id)
    return redirect(url_for("status", job_id=job_id))


@app.route("/job/<job_id>")
def status(job_id):
    with db() as conn:
        job = conn.execute(
            "SELECT id,customer_name,pages,mode,sides,copies,amount,amount_paid,payment_utr,status,created_at "
            "FROM jobs WHERE id=?",
            (job_id,),
        ).fetchone()
    if not job:
        abort(404)
    return render_template("status.html", job=job)


@app.route("/poster")
def poster():
    address = public_kiosk_address(request.url_root)
    image = qrcode.make(address)
    output = io.BytesIO()
    image.save(output, "PNG")
    output.seek(0)
    session["poster_address"] = address
    return send_file(output, mimetype="image/png")


@app.route("/print")
def printable_poster():
    address = public_kiosk_address(request.url_root)
    return render_template("poster.html", address=address)


@app.route("/poster/qr")
def poster_qr():
    address = public_kiosk_address(request.url_root)
    image = qrcode.make(address)
    output = io.BytesIO()
    image.save(output, "PNG")
    output.seek(0)
    return send_file(output, mimetype="image/png")


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        password = request.form.get("password", "")
        s = settings()
        if verify_password(password, s["admin_password_hash"]):
            session["admin"] = True
            next_url = request.args.get("next")
            return redirect(next_url or url_for("admin"))
        flash("Invalid password.")
    return render_template("admin_login.html")


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("admin", None)
    return redirect(url_for("admin_login"))


@app.route("/admin")
@admin_required
def admin():
    s = settings()
    active_job = s["active_job_id"]
    active_job_details = None
    if active_job:
        with db() as conn:
            active_job_details = conn.execute(
                "SELECT id,customer_name,status,amount "
                "FROM jobs WHERE id=?",
                (active_job,),
            ).fetchone()
    with db() as conn:
        jobs = conn.execute(
            "SELECT id,customer_name,pages,mode,sides,copies,amount,amount_paid,payer_name,payment_time,payment_utr,status,print_attempted,"
            "created_at,paid_at,confirmed_at,payment_started_at,upi_opened_at,payment_returned_at "
            "FROM jobs ORDER BY created_at DESC LIMIT 200"
        ).fetchall()
        job_counts = dict(conn.execute(
            "SELECT status,COUNT(*) FROM jobs GROUP BY status"
        ).fetchall())
    return render_template(
        "admin.html",
        s=s,
        jobs=jobs,
        active_job=active_job,
        active_job_details=active_job_details,
        lock_timeout_minutes=PAYMENT_LOCK_TIMEOUT_SECONDS // 60,
        job_counts=job_counts,
        has_custom_qr=custom_payment_qr_available(),
        kiosk_address=public_kiosk_address(request.url_root),
    )


@app.route("/admin/live")
@admin_required
def admin_live():
    s = settings()
    active_job = s["active_job_id"]
    active_job_details = None
    if active_job:
        with db() as conn:
            active_job_details = conn.execute(
                "SELECT id,customer_name,status,amount FROM jobs WHERE id=?",
                (active_job,),
            ).fetchone()
    with db() as conn:
        jobs = conn.execute(
            "SELECT id,customer_name,pages,mode,sides,copies,amount,amount_paid,"
            "payer_name,payment_time,payment_utr,status,paid_at,payment_started_at,"
            "upi_opened_at,payment_returned_at FROM jobs ORDER BY created_at DESC LIMIT 200"
        ).fetchall()
        job_counts = dict(conn.execute(
            "SELECT status,COUNT(*) FROM jobs GROUP BY status"
        ).fetchall())

    counters = (
        f'<div><strong>{job_counts.get("paid_pending_confirmation", 0)}</strong><br>'
        'Awaiting confirmation</div>'
        f'<div><strong>{job_counts.get("queued", 0) + job_counts.get("printing", 0)}</strong><br>'
        'Printing</div>'
        f'<div><strong>{job_counts.get("completed", 0)}</strong><br>Completed</div>'
        f'<div><strong>{job_counts.get("failed", 0)}</strong><br>Needs attention</div>'
    )
    return jsonify(
        counters=counters,
        paperWarning="",
        paymentLock=render_template(
            "admin_live_status.html",
            active_job=active_job,
            active_job_details=active_job_details,
        ),
        jobs=render_template("admin_live_jobs.html", jobs=jobs),
    )


@app.route("/admin/kiosk-link/regenerate", methods=["POST"])
@admin_required
def regenerate_kiosk_link():
    new_slug = generate_kiosk_slug()
    with db() as conn:
        conn.execute(
            "UPDATE settings SET kiosk_slug=? WHERE id=1",
            (new_slug,),
        )
    flash("A new random customer link was generated.")
    return redirect(url_for("admin"))


@app.route("/admin/settings", methods=["POST"])
@admin_required
def admin_settings():
    s = settings()
    new_password = request.form.get("new_password", "").strip()
    payment_qr_name = s["payment_qr_name"] if "payment_qr_name" in s.keys() else ""
    if payment_qr_name and not (UPLOAD_DIR / payment_qr_name).is_file():
        payment_qr_name = ""
    payment_qr_file = request.files.get("payment_qr")
    if payment_qr_file and payment_qr_file.filename:
        qr_data = payment_qr_file.read(MAX_UPLOAD_BYTES + 1)
        if len(qr_data) > MAX_UPLOAD_BYTES or not real_image(qr_data):
            flash("Payment QR must be a real JPG or PNG file up to 20 MB.")
            return redirect(url_for("admin"))
        ext = "jpg" if qr_data.startswith(b"\xff\xd8\xff") else "png"
        if ext == "png" and not qr_data.startswith(b"\x89PNG\r\n\x1a\n"):
            flash("Payment QR must be a real JPG or PNG file.")
            return redirect(url_for("admin"))
        new_qr_name = secrets.token_hex(16) + "." + ext
        (UPLOAD_DIR / new_qr_name).write_bytes(qr_data)
        if payment_qr_name:
            (UPLOAD_DIR / payment_qr_name).unlink(missing_ok=True)
        payment_qr_name = new_qr_name
    fields = {
        "upi_id": request.form.get("upi_id", "").strip(),
        "payee_name": request.form.get("payee_name", "").strip(),
        "bw_price": request.form.get("bw_price", "0").strip(),
        "colour_price": request.form.get("colour_price", "0").strip(),
        "printer1": request.form.get("printer1", "").strip(),
        "printer2": request.form.get("printer2", "").strip(),
        "public_address": request.form.get("public_address", "").strip(),
        "kiosk_slug": request.form.get("kiosk_slug", s["kiosk_slug"]).strip().lower(),
        "sumatra_path": request.form.get("sumatra_path", "").strip(),
        "paused": 1 if request.form.get("paused") == "1" else 0,
        "test_mode": 1 if request.form.get("test_mode") == "1" else 0,
        "temp_qr_payment_mode": 1 if request.form.get("temp_qr_payment_mode") == "1" else 0,
    }
    if not payment_qr_name and not valid_upi_id(fields["upi_id"]):
        flash("Enter a valid UPI ID, such as name@bank.")
        return redirect(url_for("admin"))
    if not fields["payee_name"]:
        flash("Enter the payee name shown in your UPI account.")
        return redirect(url_for("admin"))
    if not valid_kiosk_slug(fields["kiosk_slug"]):
        flash("Customer link slug must be 3-64 letters, numbers, hyphens or underscores.")
        return redirect(url_for("admin"))
    try:
        bw = Decimal(fields["bw_price"])
        colour = Decimal(fields["colour_price"])
        if bw < 0 or colour < 0:
            raise ValueError
        fields["bw_price"] = float(bw.quantize(Decimal("0.01")))
        fields["colour_price"] = float(colour.quantize(Decimal("0.01")))
    except Exception:
        flash("Prices must be valid non-negative amounts.")
        return redirect(url_for("admin"))

    if fields["test_mode"] == 0:
        detected_printers = set(physical_printers())
        if fields["printer1"] and fields["printer1"] not in detected_printers:
            flash("Printer 1 is not connected to this laptop.")
            return redirect(url_for("admin"))
        if fields["printer2"] and fields["printer2"] not in detected_printers:
            flash("Printer 2 is not connected to this laptop.")
            return redirect(url_for("admin"))
        if not fields["printer1"] or not fields["printer2"]:
            flash("Select one printer for Printer 1 and one printer for Printer 2.")
            return redirect(url_for("admin"))

    with db() as conn:
        password_hash = s["admin_password_hash"]
        if new_password:
            password_hash = hash_password(new_password)
        conn.execute(
            """UPDATE settings SET upi_id=?,payee_name=?,bw_price=?,colour_price=?,
               printer1=?,printer2=?,public_address=?,paused=?,test_mode=?,
               sumatra_path=?,payment_qr_name=?,temp_qr_payment_mode=?,
               kiosk_slug=?,admin_password_hash=? WHERE id=1""",
            (
                fields["upi_id"], fields["payee_name"], fields["bw_price"],
                fields["colour_price"], fields["printer1"], fields["printer2"],
                fields["public_address"], fields["paused"], fields["test_mode"],
                fields["sumatra_path"], payment_qr_name,
                fields["temp_qr_payment_mode"], fields["kiosk_slug"], password_hash,
            ),
        )
    flash("Settings saved.")
    return redirect(url_for("admin"))


@app.route("/admin/job/<job_id>/delete", methods=["POST"])
@admin_required
def delete_job_data(job_id):
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job:
            abort(404)
        document_rows = conn.execute(
            "SELECT stored_name FROM job_documents WHERE job_id=?",
            (job_id,),
        ).fetchall()
        conn.execute("DELETE FROM job_documents WHERE job_id=?", (job_id,))
        conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    names = [row["stored_name"] for row in document_rows]
    if job["stored_name"] not in names:
        names.append(job["stored_name"])
    for name in names:
        try:
            (UPLOAD_DIR / name).unlink(missing_ok=True)
        except OSError:
            pass

    for folder_name in ("Printer 1", "Printer 2"):
        folder = TEST_OUTPUT_ROOT / folder_name
        if folder.exists():
            for output in folder.glob(f"{job_id}-*"):
                try:
                    output.unlink(missing_ok=True)
                except OSError:
                    pass
            for output in folder.glob(f"{job_id}.*"):
                try:
                    output.unlink(missing_ok=True)
                except OSError:
                    pass
    release_payment_lock(job_id)
    return redirect(url_for("admin"))


@app.route("/admin/data/delete-all", methods=["POST"])
@admin_required
def delete_all_data():
    with db() as conn:
        s = conn.execute(
            "SELECT payment_qr_name FROM settings WHERE id=1"
        ).fetchone()
        conn.execute("DELETE FROM job_documents")
        conn.execute("DELETE FROM jobs")
        conn.execute(
            "UPDATE settings SET active_job_id='',active_job_locked_at=? WHERE id=1",
            ("",),
        )

    payment_qr_name = s["payment_qr_name"] if s else ""
    if UPLOAD_DIR.exists():
        for stored_file in UPLOAD_DIR.iterdir():
            if stored_file.is_file() and stored_file.name != payment_qr_name:
                try:
                    stored_file.unlink(missing_ok=True)
                except OSError:
                    pass

    for folder_name in ("Printer 1", "Printer 2"):
        folder = TEST_OUTPUT_ROOT / folder_name
        if folder.exists():
            for output in folder.iterdir():
                if output.is_file():
                    try:
                        output.unlink(missing_ok=True)
                    except OSError:
                        pass

    flash("All customer jobs, history, uploads, and soft copies were deleted.")
    return redirect(url_for("admin"))


@app.route("/admin/payment-lock/release", methods=["POST"])
@admin_required
def release_active_payment_lock():
    s = settings()
    active_job = s["active_job_id"]
    if active_job:
        release_payment_lock(active_job)
        with db() as conn:
            conn.execute(
                "UPDATE jobs SET status='expired' "
                "WHERE id=? AND status='pending_payment'",
                (active_job,),
            )
        flash("Payment lock released. The abandoned job was expired.")
    else:
        flash("There is no active payment lock.")
    return redirect(url_for("admin"))


def reprint_job(job_id):
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        s = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
        if not job or job["status"] not in ("rejected", "expired"):
            return
        conn.execute(
            "UPDATE jobs SET print_attempted=print_attempted+1 WHERE id=?",
            (job_id,),
        )
        documents = conn.execute(
            "SELECT stored_name,original_ext FROM job_documents "
            "WHERE job_id=? ORDER BY id",
            (job_id,),
        ).fetchall()

    if not documents:
        documents = [{"stored_name": job["stored_name"], "original_ext": job["original_ext"]}]

    try:
        printer = s["printer1"] if job["mode"] == "bw" else s["printer2"]
        if not s["test_mode"] and not printer:
            raise RuntimeError("No printer is configured")

        if not s["test_mode"]:
            real_printers = physical_printers()
            if printer not in real_printers:
                raise RuntimeError("Configured printer is not connected")

        import shutil
        for index, document in enumerate(documents, start=1):
            source = UPLOAD_DIR / document["stored_name"]
            if not source.exists():
                raise RuntimeError("Uploaded document is missing")
            if s["test_mode"]:
                folder_name = "Printer 1" if job["mode"] == "bw" else "Printer 2"
                reprint_number = job["print_attempted"] + 1
                destination = TEST_OUTPUT_ROOT / folder_name / f"{job_id}-reprint-{reprint_number}-{index}.{document['original_ext']}"
                shutil.copy2(source, destination)
            elif sys.platform == "win32":
                sumatra = s["sumatra_path"] or r"C:\Program Files\SumatraPDF\SumatraPDF.exe"
                if not Path(sumatra).exists():
                    raise RuntimeError("SumatraPDF executable was not found")
                print_settings = "duplex" if job["sides"] == "two" else "simplex"
                subprocess.run([
                    sumatra, "-print-to", printer, "-print-settings",
                    f"{print_settings},{job['copies']}x",
                    str(source),
                ], check=True, timeout=120)
            else:
                command = ["lp", "-d", printer]
                if job["sides"] == "two":
                    command += ["-o", "sides=two-sided-long-edge"]
                command += ["-n", str(job["copies"]), str(source)]
                subprocess.run(command, check=True, timeout=120)
        app.logger.info("Reprinted job %s for status %s", job_id, job["status"])
    except Exception as exc:
        try:
            save_softcopies(job, documents)
            app.logger.warning("Reprint unavailable for %s; saved soft copy: %s", job_id, exc)
        except Exception as fallback_exc:
            app.logger.error("Reprint failed for %s: %s", job_id, fallback_exc)


@app.route("/admin/job/<job_id>/reprint", methods=["POST"])
@admin_required
def reprint_job_data(job_id):
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not job or job["status"] not in ("rejected", "expired"):
        flash("Only rejected or expired jobs can be reprinted.")
        return redirect(url_for("admin"))
    threading.Thread(target=reprint_job, args=(job_id,), daemon=True).start()
    flash("Reprint started. It can be started again while this job remains rejected or expired.")
    return redirect(url_for("admin"))


@app.route("/admin/job/<job_id>/<action>", methods=["POST"])
@admin_required
def admin_job_action(job_id, action):
    if action not in ("confirm", "reject", "retry"):
        abort(404)
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job:
            abort(404)
        if action == "confirm" and job["status"] == "paid_pending_confirmation":
            required_amount = Decimal(job["amount"]).quantize(Decimal("0.01"))
            verified_time = job["paid_at"] or utcnow()
            conn.execute(
                "UPDATE jobs SET status='queued',confirmed_at=?,amount_paid=?,"
                "payer_name=?,payment_time=?,payment_utr=? WHERE id=?",
                (
                    utcnow(),
                    str(required_amount),
                    "Admin verified payment",
                    verified_time[:16].replace(" ", "T") if len(verified_time) >= 16 else verified_time,
                    "",
                    job_id,
                ),
            )
            conn.execute(
                "UPDATE settings SET active_job_id='',active_job_locked_at='' "
                "WHERE id=1 AND active_job_id=?",
                (job_id,),
            )
        elif action == "reject":
            conn.execute(
                "UPDATE jobs SET status='rejected' WHERE id=?",
                (job_id,),
            )
            conn.execute(
                "UPDATE settings SET active_job_id='',active_job_locked_at='' "
                "WHERE id=1 AND active_job_id=?",
                (job_id,),
            )
        elif action == "retry" and job["status"] in ("failed", "refund_required"):
            conn.execute(
                "UPDATE jobs SET status='queued',print_attempted=0 WHERE id=?",
                (job_id,),
            )
    if action == "confirm" or action == "retry":
        threading.Thread(target=process_job, args=(job_id,), daemon=True).start()
    return redirect(url_for("admin"))


def physical_printers():
    if sys.platform != "win32":
        try:
            output = subprocess.check_output(["lpstat", "-a"], text=True)
            return sorted(line.split()[0] for line in output.splitlines() if line.strip())
        except Exception:
            return []
    try:
        output = subprocess.check_output(
            [
                "powershell", "-NoProfile", "-NonInteractive", "-Command",
                "Get-Printer | Select-Object -ExpandProperty Name",
            ],
            text=True,
            timeout=10,
        )
        virtual_printer_names = {
            "Microsoft Print to PDF",
            "Microsoft XPS Document Writer",
            "Send to OneNote",
            "OneNote (Desktop)",
            "OneNote (Desktop) - Protected",
        }
        return [
            line.strip()
            for line in output.splitlines()
            if line.strip() and line.strip() not in virtual_printer_names
        ]
    except Exception:
        return []


@app.route("/admin/printers")
@admin_required
def admin_printers():
    return jsonify(printers=physical_printers())


def save_softcopies(job, documents):
    import shutil
    folder_name = "Printer 1" if job["mode"] == "bw" else "Printer 2"
    output_folder = TEST_OUTPUT_ROOT / folder_name
    output_folder.mkdir(parents=True, exist_ok=True)
    for index, document in enumerate(documents, start=1):
        source = UPLOAD_DIR / document["stored_name"]
        if not source.exists():
            raise RuntimeError("Uploaded document is missing")
        destination = output_folder / f"{job['id']}-{index}.{document['original_ext']}"
        shutil.copy2(source, destination)


def process_job(job_id):
    with db() as conn:
        job = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        s = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
        if not job or job["status"] not in ("queued",):
            return
        updated = conn.execute(
            "UPDATE jobs SET status='printing',print_attempted=print_attempted+1,"
            "print_started_at=? WHERE id=? AND status='queued'",
            (utcnow(), job_id),
        )
        if updated.rowcount != 1:
            return

    printer = s["printer1"] if job["mode"] == "bw" else s["printer2"]
    try:
        with db() as conn:
            documents = conn.execute(
                "SELECT stored_name,original_ext FROM job_documents "
                "WHERE job_id=? ORDER BY id",
                (job_id,),
            ).fetchall()
        if not documents:
            documents = [{"stored_name": job["stored_name"], "original_ext": job["original_ext"]}]

        printer_available = True
        if not s["test_mode"]:
            real_printers = physical_printers()
            printer_available = printer in real_printers and printer not in (
                "Microsoft Print to PDF",
                "OneNote (Desktop)",
                "OneNote (Desktop) - Protected",
            )
        if not s["test_mode"] and not printer_available:
            raise RuntimeError("Configured printer is not available")

        import shutil
        for index, document in enumerate(documents, start=1):
            source = UPLOAD_DIR / document["stored_name"]
            if not source.exists():
                raise RuntimeError("Uploaded document is missing")
            if s["test_mode"]:
                folder_name = "Printer 1" if job["mode"] == "bw" else "Printer 2"
                destination = TEST_OUTPUT_ROOT / folder_name / f"{job_id}-{index}.{document['original_ext']}"
                shutil.copy2(source, destination)
            else:
                if sys.platform == "win32":
                    sumatra = s["sumatra_path"] or r"C:\Program Files\SumatraPDF\SumatraPDF.exe"
                    if not Path(sumatra).exists():
                        raise RuntimeError("SumatraPDF executable was not found")
                    print_settings = "duplex" if job["sides"] == "two" else "simplex"
                    command = [
                        sumatra, "-print-to", printer, "-print-settings",
                        f"{print_settings},{job['copies']}x",
                        str(source),
                    ]
                    subprocess.run(command, check=True, timeout=120)
                else:
                    command = ["lp", "-d", printer]
                    if job["sides"] == "two":
                        command += ["-o", "sides=two-sided-long-edge"]
                    command += ["-n", str(job["copies"]), str(source)]
                    subprocess.run(command, check=True, timeout=120)
        with db() as conn:
            conn.execute(
                "UPDATE jobs SET status='completed' WHERE id=?",
                (job_id,),
            )
        safe_delete(job)
    except Exception as exc:
        try:
            save_softcopies(job, documents)
            with db() as conn:
                conn.execute(
                    "UPDATE jobs SET status='completed' WHERE id=?",
                    (job_id,),
                )
            safe_delete(job)
            app.logger.warning(
                "Printer unavailable for %s; saved soft copy instead: %s",
                job_id,
                exc,
            )
        except Exception as fallback_exc:
            with db() as conn:
                conn.execute("UPDATE jobs SET status='failed' WHERE id=?", (job_id,))
            app.logger.error(
                "Print and soft-copy fallback failed for %s: %s",
                job_id,
                fallback_exc,
            )


def cleanup():
    last_full_cleanup = time.monotonic() - CLEANUP_INTERVAL_SECONDS
    while True:
        try:
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            now_text = now.strftime("%Y-%m-%d %H:%M:%S")
            with db() as conn:
                stale_cutoff = (
                    now - timedelta(seconds=PAYMENT_LOCK_TIMEOUT_SECONDS)
                ).strftime("%Y-%m-%d %H:%M:%S")
                active = conn.execute(
                    "SELECT active_job_id,active_job_locked_at "
                    "FROM settings WHERE id=1"
                ).fetchone()
                if (
                    active
                    and active["active_job_id"]
                    and active["active_job_locked_at"]
                    and active["active_job_locked_at"] < stale_cutoff
                ):
                    stale_job = conn.execute(
                        "SELECT * FROM jobs WHERE id=? "
                        "AND status='pending_payment'",
                        (active["active_job_id"],),
                    ).fetchone()
                    if stale_job:
                        conn.execute(
                            "UPDATE jobs SET status='expired' WHERE id=?",
                            (stale_job["id"],),
                        )
                    conn.execute(
                        "UPDATE settings SET active_job_id='',active_job_locked_at='' "
                        "WHERE id=1",
                    )

                unpaid = conn.execute(
                    "SELECT * FROM jobs WHERE status='pending_payment' AND expires_at < ?",
                    (now_text,),
                ).fetchall()
                for job in unpaid:
                    conn.execute("UPDATE jobs SET status='expired' WHERE id=?", (job["id"],))
                    conn.execute(
                        "UPDATE settings SET active_job_id='',active_job_locked_at='' "
                        "WHERE id=1 AND active_job_id=?",
                        (job["id"],),
                    )

                cutoff = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
                old_paid = conn.execute(
                    "SELECT * FROM jobs WHERE status='paid_pending_confirmation' AND paid_at < ?",
                    (cutoff,),
                ).fetchall()
                for job in old_paid:
                    safe_delete(job)
                    conn.execute(
                        "UPDATE jobs SET status='refund_required' WHERE id=?",
                        (job["id"],),
                    )
                    conn.execute(
                        "UPDATE settings SET active_job_id='',active_job_locked_at='' "
                        "WHERE id=1 AND active_job_id=?",
                        (job["id"],),
                    )

                if time.monotonic() - last_full_cleanup >= CLEANUP_INTERVAL_SECONDS:
                    completed = conn.execute(
                        "SELECT * FROM jobs WHERE status='completed'"
                    ).fetchall()
                    for job in completed:
                        safe_delete(job)
                    last_full_cleanup = time.monotonic()
        except Exception as exc:
            app.logger.error("Cleanup failed: %s", exc)
        time.sleep(PAYMENT_LOCK_CHECK_SECONDS)


init_db()
threading.Thread(target=cleanup, daemon=True).start()


if __name__ == "__main__":
    port = int(os.environ.get("KIOSK_PORT", "8000"))
    app.run(host="0.0.0.0", port=port)
