"""
SRK Warriors Odisha - backend for the 24 December "KING" celebration registration.

What it does
  * Serves the website (Final_SRK.html) so the page and /api/register share one origin.
  * POST /api/register  - the endpoint the registration form already calls.
        validates -> checks duplicate UTR -> stores in SQLite -> emails the team.
  * Admin API (Bearer token) to list registrations, verify payments and export CSV.

The request/response contract matches the front-end exactly:
  200/201 {ok:true, ref}                       -> "Registration received"
  400/409/413/415/429 {ok:false, message, errors?}  -> shown on the form, user can fix it
  anything else (5xx)                          -> front-end falls back to FormSubmit

Run:  python app.py           (development)
      gunicorn app:app        (production, see README)
"""
import csv
import hmac
import io
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from flask import Flask, Response, g, jsonify, request, send_file
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

BASE_DIR = Path(__file__).resolve().parent

# Must stay in sync with PACKS / SIZES in the front-end. Price is ALWAYS taken from here,
# never from the browser.
PACKS = {
    "basic": {"name": "Ticket + Celebration", "price": 350, "shirt": False},
    "premium": {"name": "Ticket + Celebration + T-shirt + Merchandise", "price": 550, "shirt": True},
}
SIZES = ("S", "M", "L", "XL", "XXL")
STATUSES = ("PENDING_VERIFICATION", "VERIFIED", "REJECTED")

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")        # same rule as the front-end
MOBILE_RE = re.compile(r"^[6-9]\d{9}$")
UTR_RE = re.compile(r"^\d{12}$")
REF_RE = re.compile(r"^SRK-[A-Z0-9]{6}$")
REF_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"                 # no 0/O/1/I to avoid misreading


def load_dotenv(path=BASE_DIR / ".env"):
    """Tiny .env reader (no extra dependency). Real environment variables win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def env_bool(name, default=False):
    v = os.environ.get(name)
    return default if v is None else v.strip().lower() in ("1", "true", "yes", "on")


def default_config():
    return {
        "DB_PATH": os.environ.get("DB_PATH", str(BASE_DIR / "data" / "registrations.db")),
        "SITE_FILE": os.environ.get("SITE_FILE", ""),
        "ADMIN_TOKEN": os.environ.get("ADMIN_TOKEN", ""),
        "TRUST_PROXY": env_bool("TRUST_PROXY", False),
        "RATE_LIMIT": int(os.environ.get("RATE_LIMIT", "10")),                 # POSTs ...
        "RATE_WINDOW_SECONDS": int(os.environ.get("RATE_WINDOW_SECONDS", "900")),  # ... per window per IP
        # e-mail (optional - registrations are saved even if mail is not configured)
        "FORM_EMAIL": os.environ.get("FORM_EMAIL", ""),
        "MAIL_FROM": os.environ.get("MAIL_FROM", ""),
        "SMTP_HOST": os.environ.get("SMTP_HOST", ""),
        "SMTP_PORT": int(os.environ.get("SMTP_PORT", "587")),
        "SMTP_USER": os.environ.get("SMTP_USER", ""),
        "SMTP_PASSWORD": os.environ.get("SMTP_PASSWORD", ""),
        "SMTP_SSL": env_bool("SMTP_SSL", False),            # True for port 465
        "SMTP_STARTTLS": env_bool("SMTP_STARTTLS", True),   # for port 587
        "SEND_USER_CONFIRMATION": env_bool("SEND_USER_CONFIRMATION", False),
        "MAIL_ASYNC": True,
        "MAX_CONTENT_LENGTH": 16 * 1024,
    }


# ----------------------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS registrations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ref             TEXT    NOT NULL UNIQUE,
    pack            TEXT    NOT NULL,
    pack_name       TEXT    NOT NULL,
    amount          INTEGER NOT NULL,
    tshirt_size     TEXT    NOT NULL DEFAULT '',
    name            TEXT    NOT NULL,
    city            TEXT    NOT NULL,
    mobile          TEXT    NOT NULL,
    email           TEXT    NOT NULL,
    utr             TEXT    NOT NULL UNIQUE,
    status          TEXT    NOT NULL DEFAULT 'PENDING_VERIFICATION',
    notes           TEXT    NOT NULL DEFAULT '',
    admin_notified  INTEGER NOT NULL DEFAULT 0,
    ip              TEXT,
    user_agent      TEXT,
    created_at      TEXT    NOT NULL,
    updated_at      TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reg_mobile ON registrations(mobile);
CREATE INDEX IF NOT EXISTS idx_reg_status ON registrations(status);
CREATE TABLE IF NOT EXISTS rate_events (ip TEXT NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_rate_ip_ts ON rate_events(ip, ts);
"""


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    return db


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ----------------------------------------------------------------------------- validation
def validate(payload):
    """Mirror of the front-end rules (same messages, same field keys). Returns (clean, errors)."""
    errors, clean = {}, {}

    def text(key):
        v = payload.get(key, "")
        return v if isinstance(v, str) else None

    name = text("name")
    name = " ".join(name.split()) if name is not None else None
    if name is None or len(name) < 2 or len(name) > 100 or not name.isprintable():
        errors["name"] = "Please enter your name."
    clean["name"] = name

    city = text("city")
    city = " ".join(city.split()) if city is not None else None
    if city is None or len(city) < 2 or len(city) > 80 or not city.isprintable():
        errors["city"] = "Please enter your city."
    clean["city"] = city

    mobile = text("mobile")
    mobile = mobile.strip() if mobile is not None else None
    if mobile is None or not MOBILE_RE.match(mobile):
        errors["mobile"] = "Enter a valid 10-digit Indian mobile number."
    clean["mobile"] = mobile

    email = text("email")
    email = email.strip().lower() if email is not None else None
    if email is None or len(email) > 254 or not EMAIL_RE.match(email):
        errors["email"] = "Enter a valid email address."
    clean["email"] = email

    pack = payload.get("pack")
    if pack not in PACKS:
        errors["pack"] = "Please choose a valid pack."
        clean["pack"] = None
    else:
        clean["pack"] = pack

    size = text("size")
    size = size.strip().upper() if size is not None else ""
    if clean["pack"] and PACKS[clean["pack"]]["shirt"]:
        if size not in SIZES:
            errors["size"] = "Please choose a T-shirt size."
        clean["size"] = size
    else:
        clean["size"] = ""          # basic pack has no shirt - ignore whatever was sent

    utr = text("utr")
    utr = utr.strip() if utr is not None else None
    if utr is None or not UTR_RE.match(utr):
        errors["utr"] = "Enter the 12-digit UPI transaction / UTR number from PhonePe."
    clean["utr"] = utr
    return clean, errors


# ----------------------------------------------------------------------------- e-mail
def clean_header(s):
    return re.sub(r"[\r\n]+", " ", s)


def registration_summary(r):
    lines = [
        f"Ref: {r['ref']}",
        f"Package: {r['pack_name']} - Rs {r['amount']}",
    ]
    if r["tshirt_size"]:
        lines.append(f"T-shirt size: {r['tshirt_size']}")
    lines += [
        f"Name: {r['name']}",
        f"City: {r['city']}",
        f"Mobile: +91 {r['mobile']}",
        f"Email: {r['email']}",
        f"PhonePe UTR: {r['utr']}",
        "Payment status: PENDING VERIFICATION",
    ]
    return "\n".join(lines)


def send_mail(cfg, msg):
    if cfg["SMTP_SSL"]:
        server = smtplib.SMTP_SSL(cfg["SMTP_HOST"], cfg["SMTP_PORT"], timeout=15,
                                  context=ssl.create_default_context())
    else:
        server = smtplib.SMTP(cfg["SMTP_HOST"], cfg["SMTP_PORT"], timeout=15)
    with server:
        if not cfg["SMTP_SSL"] and cfg["SMTP_STARTTLS"]:
            server.starttls(context=ssl.create_default_context())
        if cfg["SMTP_USER"]:
            server.login(cfg["SMTP_USER"], cfg["SMTP_PASSWORD"])
        server.send_message(msg)


def notify(cfg, row, log):
    """Best effort: mail the team (and optionally the registrant). Never raises."""
    if not (cfg["SMTP_HOST"] and cfg["FORM_EMAIL"]):
        return
    sender = cfg["MAIL_FROM"] or cfg["SMTP_USER"] or cfg["FORM_EMAIL"]
    ok = False
    try:
        m = EmailMessage()
        m["From"], m["To"] = sender, cfg["FORM_EMAIL"]
        m["Reply-To"] = row["email"]
        m["Subject"] = clean_header(f"24 Dec registration {row['ref']} - {row['pack_name']} - {row['name']}")
        m.set_content(registration_summary(row) + "\n\nVerify the UTR in PhonePe, then mark it VERIFIED "
                      "through the admin API.")
        send_mail(cfg, m)
        ok = True
    except Exception:                                   # noqa: BLE001 - mail must never break signup
        log.exception("Admin e-mail failed for %s", row["ref"])
    if cfg["SEND_USER_CONFIRMATION"]:
        try:
            u = EmailMessage()
            u["From"], u["To"] = sender, row["email"]
            u["Subject"] = f"We received your registration {row['ref']} - SRK Warriors Odisha"
            u.set_content(
                f"Hi {row['name']},\n\nThanks for registering for the KING first day first show celebration "
                f"on 24 December 2026.\n\n{registration_summary(row)}\n\nOur team will verify your payment and "
                "confirm your booking on your mobile number.\n\n- SRK Warriors Odisha")
            send_mail(cfg, u)
        except Exception:                               # noqa: BLE001
            log.exception("User e-mail failed for %s", row["ref"])
    if ok:
        try:
            db = connect(cfg["DB_PATH"])
            with db:
                db.execute("UPDATE registrations SET admin_notified=1 WHERE ref=?", (row["ref"],))
            db.close()
        except Exception:                               # noqa: BLE001
            log.exception("Could not flag notification for %s", row["ref"])


# ----------------------------------------------------------------------------- app factory
def create_app(overrides=None):
    load_dotenv()
    cfg = default_config()
    if overrides:
        cfg.update(overrides)

    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = cfg["MAX_CONTENT_LENGTH"]
    app.config["SRK"] = cfg
    if cfg["TRUST_PROXY"]:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    log = app.logger

    Path(cfg["DB_PATH"]).parent.mkdir(parents=True, exist_ok=True)
    boot = connect(cfg["DB_PATH"])
    boot.executescript(SCHEMA)
    boot.close()

    def get_db():
        if "db" not in g:
            g.db = connect(cfg["DB_PATH"])
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    def fail(status, message, errors=None):
        body = {"ok": False, "message": message}
        if errors:
            body["errors"] = errors
        return jsonify(body), status

    # ------------------------------------------------------------------ headers / errors
    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(HTTPException)
    def http_error(e):
        if not request.path.startswith("/api/"):
            return e
        messages = {404: "Not found.", 405: "Method not allowed.", 413: "That request is too large.",
                    415: "Please send JSON (Content-Type: application/json)."}
        return fail(e.code or 500, messages.get(e.code, e.description or "Request failed."))

    @app.errorhandler(Exception)
    def unhandled(e):
        log.exception("Unhandled error")
        if request.path.startswith("/api/"):
            return fail(500, "Something went wrong on our side. Please try again.")
        return Response("Internal server error", status=500, mimetype="text/plain")

    # ------------------------------------------------------------------ site
    def site_path():
        candidates = [cfg["SITE_FILE"]] if cfg["SITE_FILE"] else []
        candidates += [BASE_DIR / "public" / "index.html", BASE_DIR / "Final_SRK.html"]
        for c in candidates:
            if c and Path(c).is_file():
                return Path(c)
        return None

    @app.get("/")
    @app.get("/index.html")
    def index():
        p = site_path()
        if not p:
            return Response("Site file not found. Put Final_SRK.html at public/index.html "
                            "(or set SITE_FILE).", status=404, mimetype="text/plain")
        return send_file(p, mimetype="text/html", conditional=True, max_age=300)

    @app.get("/api/health")
    def health():
        get_db().execute("SELECT 1")
        return jsonify(ok=True)

    # ------------------------------------------------------------------ rate limiting (shared via SQLite)
    def rate_limited(ip):
        db = get_db()
        now = time.time()
        window = cfg["RATE_WINDOW_SECONDS"]
        with db:
            db.execute("DELETE FROM rate_events WHERE ts < ?", (now - window,))
            n = db.execute("SELECT COUNT(*) FROM rate_events WHERE ip=? AND ts>=?", (ip, now - window)).fetchone()[0]
            if n >= cfg["RATE_LIMIT"]:
                return True
            db.execute("INSERT INTO rate_events(ip, ts) VALUES (?,?)", (ip, now))
        return False

    def new_ref():
        return "SRK-" + "".join(secrets.choice(REF_ALPHABET) for _ in range(6))

    def duplicate_utr(existing, clean):
        """Same person retrying (timeout / double tap) -> idempotent success. Otherwise conflict."""
        if existing["mobile"] == clean["mobile"] and existing["pack"] == clean["pack"]:
            return jsonify(ok=True, ref=existing["ref"], duplicate=True), 200
        return fail(409, "This transaction number (UTR) is already linked to another registration. "
                         "If you think this is a mistake, please contact the team on WhatsApp.",
                    {"utr": "This UTR has already been used."})

    # ------------------------------------------------------------------ POST /api/register
    @app.post("/api/register")
    def register():
        ip = request.remote_addr or "unknown"
        if rate_limited(ip):
            return fail(429, "Too many attempts from your network. Please wait a few minutes and try again.")
        if not request.is_json:
            return fail(415, "Please send JSON (Content-Type: application/json).")
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return fail(400, "Invalid request body.")
        clean, errors = validate(payload)
        if errors:
            return fail(400, "Please correct the highlighted fields.", errors)

        db = get_db()
        existing = db.execute("SELECT * FROM registrations WHERE utr=?", (clean["utr"],)).fetchone()
        if existing:
            return duplicate_utr(existing, clean)

        pack = PACKS[clean["pack"]]
        ts = now_iso()
        row = None
        for _ in range(6):
            ref = new_ref()
            try:
                with db:
                    db.execute(
                        """INSERT INTO registrations
                           (ref, pack, pack_name, amount, tshirt_size, name, city, mobile, email, utr,
                            ip, user_agent, created_at, updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (ref, clean["pack"], pack["name"], pack["price"], clean["size"], clean["name"],
                         clean["city"], clean["mobile"], clean["email"], clean["utr"], ip,
                         (request.headers.get("User-Agent") or "")[:300], ts, ts))
                row = db.execute("SELECT * FROM registrations WHERE ref=?", (ref,)).fetchone()
                break
            except sqlite3.IntegrityError as e:
                if "registrations.utr" in str(e):          # lost a race with an identical submit
                    existing = db.execute("SELECT * FROM registrations WHERE utr=?", (clean["utr"],)).fetchone()
                    return duplicate_utr(existing, clean)
                if "registrations.ref" not in str(e):
                    raise
        if row is None:
            return fail(500, "Could not create a booking reference. Please try again.")

        log.info("New registration %s (%s)", row["ref"], row["pack"])
        snapshot = dict(row)
        if cfg["MAIL_ASYNC"]:
            threading.Thread(target=notify, args=(cfg, snapshot, log), daemon=True).start()
        else:
            notify(cfg, snapshot, log)
        return jsonify(ok=True, ref=row["ref"]), 201

    # ------------------------------------------------------------------ admin API
    def admin_required():
        token = cfg["ADMIN_TOKEN"]
        if not token:
            return fail(503, "Admin API is disabled (ADMIN_TOKEN is not set).")
        auth = request.headers.get("Authorization", "")
        supplied = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not hmac.compare_digest(supplied.encode(), token.encode()):
            resp, code = fail(401, "Unauthorized.")
            resp.headers["WWW-Authenticate"] = "Bearer"
            return resp, code
        return None

    def public_row(r):
        keys = ("ref", "pack", "pack_name", "amount", "tshirt_size", "name", "city", "mobile", "email",
                "utr", "status", "notes", "admin_notified", "created_at", "updated_at")
        return {k: r[k] for k in keys}

    def filtered(args):
        where, params = [], []
        status = args.get("status")
        if status:
            if status not in STATUSES:
                return None, None, fail(400, f"status must be one of {', '.join(STATUSES)}.")
            where.append("status=?")
            params.append(status)
        q = (args.get("q") or "").strip()
        if q:
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in
                                            ("ref", "name", "city", "mobile", "email", "utr")) + ")")
            params += [like] * 6
        return (" WHERE " + " AND ".join(where)) if where else "", params, None

    @app.get("/api/admin/registrations")
    def admin_list():
        denied = admin_required()
        if denied:
            return denied
        db = get_db()
        clause, params, err = filtered(request.args)
        if err:
            return err
        try:
            limit = max(1, min(int(request.args.get("limit", 100)), 500))
            offset = max(0, int(request.args.get("offset", 0)))
        except ValueError:
            return fail(400, "limit and offset must be numbers.")
        total = db.execute("SELECT COUNT(*) FROM registrations" + clause, params).fetchone()[0]
        rows = db.execute("SELECT * FROM registrations" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?",
                          params + [limit, offset]).fetchall()
        summary = {r["status"]: {"count": r["n"], "amount": r["amt"]} for r in db.execute(
            "SELECT status, COUNT(*) n, COALESCE(SUM(amount),0) amt FROM registrations GROUP BY status")}
        return jsonify(ok=True, total=total, count=len(rows), summary=summary, items=[public_row(r) for r in rows])

    @app.get("/api/admin/registrations.csv")
    def admin_csv():
        denied = admin_required()
        if denied:
            return denied
        db = get_db()
        clause, params, err = filtered(request.args)
        if err:
            return err
        rows = db.execute("SELECT * FROM registrations" + clause + " ORDER BY id", params).fetchall()
        cols = ("ref", "created_at", "status", "pack_name", "amount", "tshirt_size", "name", "city",
                "mobile", "email", "utr", "notes")

        def safe(v):                                    # stop spreadsheet formula injection
            s = "" if v is None else str(v)
            return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s

        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        for r in rows:
            w.writerow([safe(r[c]) for c in cols])
        return Response(buf.getvalue(), mimetype="text/csv; charset=utf-8",
                        headers={"Content-Disposition": "attachment; filename=registrations.csv"})

    @app.patch("/api/admin/registrations/<ref>")
    def admin_update(ref):
        denied = admin_required()
        if denied:
            return denied
        if not REF_RE.match(ref):
            return fail(404, "Not found.")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return fail(400, "Send JSON like {\"status\": \"VERIFIED\"}.")
        sets, params = [], []
        if "status" in body:
            if body["status"] not in STATUSES:
                return fail(400, f"status must be one of {', '.join(STATUSES)}.")
            sets.append("status=?")
            params.append(body["status"])
        if "notes" in body:
            if not isinstance(body["notes"], str) or len(body["notes"]) > 500:
                return fail(400, "notes must be text up to 500 characters.")
            sets.append("notes=?")
            params.append(body["notes"].strip())
        if not sets:
            return fail(400, "Nothing to update: send status and/or notes.")
        db = get_db()
        with db:
            cur = db.execute("UPDATE registrations SET " + ", ".join(sets) + ", updated_at=? WHERE ref=?",
                             params + [now_iso(), ref])
        if cur.rowcount == 0:
            return fail(404, "Registration not found.")
        row = db.execute("SELECT * FROM registrations WHERE ref=?", (ref,)).fetchone()
        return jsonify(ok=True, item=public_row(row))

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "8000")), debug=False)
