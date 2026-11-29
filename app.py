"""
GWM wallet web app - backend (standard library only).

Run:  ADMIN_TOKEN=choose-a-long-secret python3 app.py
Then open http://localhost:8000   (admin review page: /admin)
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlparse, parse_qs

from wallet import Wallet, WalletError, PLATFORM_ID

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("GWM_DB", os.path.join(HERE, "gwm.db"))
KYC_DIR = os.environ.get("GWM_KYC_DIR", os.path.join(HERE, "kyc_files"))
ADMIN_TOKEN = os.environ.get("ADMIN_TOKEN") or secrets.token_urlsafe(24)
SUPPORT_CHAT_URL = os.environ.get("SUPPORT_CHAT_URL", "https://t.me/YOUR_SUPPORT_USERNAME")
DEV_MODE = os.environ.get("DEV_MODE", "1") == "1"      # DEV_MODE=0 in production (no OTP in response)
TASK_REWARD = int(os.environ.get("TASK_REWARD", "100"))  # minor units (100 = 1.00 Birr), paid from fee income
TZ_OFFSET = 3 * 3600                                    # Africa/Addis_Ababa

PAYMENT_METHODS = ["TeleBirr", "CBE", "BOA", "Awash", "Anbesa", "Birhan", "Hibret", "Tsedey",
                   "Tsehay", "Sinqe", "Gada", "Ramis", "Hijra", "Zamzam"]
MAX_UPLOAD = 4 * 1024 * 1024

os.makedirs(KYC_DIR, exist_ok=True)
W = Wallet(DB_PATH)
LOCK = threading.Lock()

W.db.executescript("""
CREATE TABLE IF NOT EXISTS auth(user_id INTEGER PRIMARY KEY REFERENCES users(id), salt TEXT, pw_hash TEXT);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER, expires REAL);
CREATE TABLE IF NOT EXISTS otps(phone TEXT PRIMARY KEY, code TEXT, expires REAL, attempts INTEGER DEFAULT 0, sent_at TEXT);
CREATE TABLE IF NOT EXISTS kyc(
  user_id INTEGER PRIMARY KEY, mother_name TEXT, id_path TEXT, sig_path TEXT,
  status TEXT NOT NULL, note TEXT, submitted_at REAL, reviewed_at REAL);
CREATE TABLE IF NOT EXISTS deposit_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, method TEXT, amount INTEGER,
  status TEXT NOT NULL, created_at REAL, decided_at REAL);
CREATE TABLE IF NOT EXISTS task_claims(
  user_id INTEGER, task TEXT, day INTEGER, amount INTEGER, PRIMARY KEY(user_id, task, day));
""")
W.db.commit()


# ---------------------------------------------------------------- helpers
class ApiError(Exception):
    def __init__(self, code, msg):
        self.code, self.msg = code, msg


def norm_phone(p):
    m = re.fullmatch(r"(?:\+?251|0)?([79]\d{8})", re.sub(r"[\s-]", "", str(p or "")))
    if not m:
        raise ApiError(400, "Enter a valid Ethiopian phone number (e.g. 09XXXXXXXX)")
    return "251" + m.group(1)


def hash_pw(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


def today():
    return int((time.time() + TZ_OFFSET) // 86400)


def day_start_ts(day):
    return day * 86400 - TZ_OFFSET


def birr(v):
    """Birr (number or string) -> integer cents, validated."""
    try:
        cents = round(float(v) * 100)
    except (TypeError, ValueError):
        raise ApiError(400, "Invalid amount")
    if cents <= 0 or cents > 100_000_000:
        raise ApiError(400, "Invalid amount")
    return cents


_fails = {}


def check_login_rate(phone):
    now = time.time()
    hits = [t for t in _fails.get(phone, []) if now - t < 900]
    _fails[phone] = hits
    if len(hits) >= 5:
        raise ApiError(429, "Too many failed attempts. Try again in 15 minutes.")


def save_image(data_url, uid, tag):
    m = re.fullmatch(r"data:image/(jpeg|png);base64,([A-Za-z0-9+/=]+)", data_url or "")
    if not m:
        raise ApiError(400, f"{tag}: upload a JPEG or PNG image")
    raw = base64.b64decode(m.group(2))
    if len(raw) > MAX_UPLOAD:
        raise ApiError(400, f"{tag}: image too large (max 4 MB)")
    ok = raw.startswith(b"\xff\xd8\xff") if m.group(1) == "jpeg" else raw.startswith(b"\x89PNG")
    if not ok:
        raise ApiError(400, f"{tag}: file is not a valid image")
    path = os.path.join(KYC_DIR, f"{uid}_{tag}_{secrets.token_hex(8)}.{'jpg' if m.group(1) == 'jpeg' else 'png'}")
    with open(path, "wb") as f:
        f.write(raw)
    return path


def kyc_status(uid):
    r = W.db.execute("SELECT status FROM kyc WHERE user_id=?", (uid,)).fetchone()
    return r["status"] if r else "none"


def require_kyc(uid):
    if kyc_status(uid) != "approved":
        raise ApiError(403, "Complete KYC verification first")


# ---------------------------------------------------------------- tasks
TASKS = {
    "invite": "Invite a friend (they register with your link today)",
    "deposit": "Make a deposit (approved today)",
    "transfer": "Send money to someone today",
}


def task_done(uid, task):
    start, end = day_start_ts(today()), day_start_ts(today() + 1)
    q = {
        "invite": "SELECT COUNT(*) c FROM users WHERE referred_by=? AND created_at>=? AND created_at<?",
        "deposit": "SELECT COUNT(*) c FROM deposit_requests WHERE user_id=? AND status='approved' AND decided_at>=? AND decided_at<?",
        "transfer": "SELECT COUNT(*) c FROM transactions WHERE sender_id=? AND created_at>=? AND created_at<?",
    }[task]
    return W.db.execute(q, (uid, start, end)).fetchone()["c"] > 0


def task_list(uid):
    out = []
    for key, label in TASKS.items():
        claimed = W.db.execute("SELECT 1 FROM task_claims WHERE user_id=? AND task=? AND day=?",
                               (uid, key, today())).fetchone() is not None
        out.append({"key": key, "label": label, "reward": TASK_REWARD,
                    "done": task_done(uid, key), "claimed": claimed})
    return out


def claim_task(uid, task):
    if task not in TASKS:
        raise ApiError(400, "Unknown task")
    require_kyc(uid)
    if not task_done(uid, task):
        raise ApiError(400, "Task not completed yet")
    try:
        with W.db:
            W.db.execute("INSERT INTO task_claims VALUES(?,?,?,?)", (uid, task, today(), TASK_REWARD))
            # Rewards are paid ONLY from fee income the platform has already earned.
            W._entry(PLATFORM_ID, "task_payout", -TASK_REWARD)
            W._entry(uid, "task_reward", TASK_REWARD)
    except sqlite3.IntegrityError as e:
        if "task_claims" in str(e) or "UNIQUE" in str(e):
            raise ApiError(400, "Already claimed today")
        raise ApiError(503, "Reward pool is empty right now. Try again later.")
    return {"ok": True}


# ---------------------------------------------------------------- handlers
def h_otp(ctx, b):
    phone = norm_phone(b.get("phone"))
    if W.db.execute("SELECT 1 FROM users WHERE phone=?", (phone,)).fetchone():
        raise ApiError(409, "This phone number is already registered")
    row = W.db.execute("SELECT sent_at FROM otps WHERE phone=?", (phone,)).fetchone()
    if row and time.time() - float(row["sent_at"]) < 60:
        raise ApiError(429, "Wait a minute before requesting another code")
    code = f"{secrets.randbelow(10**6):06d}"
    with W.db:
        W.db.execute("INSERT OR REPLACE INTO otps VALUES(?,?,?,0,?)",
                     (phone, code, time.time() + 300, str(time.time())))
    # TODO production: send `code` by SMS through your SMS provider here.
    print(f"[OTP] {phone}: {code}")
    return {"sent": True, **({"dev_code": code} if DEV_MODE else {})}


def h_register(ctx, b):
    phone = norm_phone(b.get("phone"))
    name = str(b.get("name") or "").strip()
    pw = str(b.get("password") or "")
    if len(name) < 2 or len(name) > 80:
        raise ApiError(400, "Enter your full name")
    if len(pw) < 8:
        raise ApiError(400, "Password must be at least 8 characters")
    otp = W.db.execute("SELECT * FROM otps WHERE phone=?", (phone,)).fetchone()
    if not otp or otp["expires"] < time.time() or otp["attempts"] >= 5:
        raise ApiError(400, "Code expired. Request a new one.")
    if not hmac.compare_digest(otp["code"], str(b.get("otp") or "")):
        W.db.execute("UPDATE otps SET attempts=attempts+1 WHERE phone=?", (phone,))
        W.db.commit()
        raise ApiError(400, "Wrong code")
    try:
        uid, code = W.register(name, phone, (b.get("ref") or "").strip() or None)
    except WalletError as e:
        raise ApiError(400 if "referral" in str(e) else 409, str(e))  # one profile per phone
    salt = secrets.token_hex(16)
    with W.db:
        W.db.execute("INSERT INTO auth VALUES(?,?,?)", (uid, salt, hash_pw(pw, salt)))
        W.db.execute("DELETE FROM otps WHERE phone=?", (phone,))
    return {"token": new_session(uid)}


def new_session(uid):
    token = secrets.token_urlsafe(32)
    with W.db:
        W.db.execute("INSERT INTO sessions VALUES(?,?,?)", (token, uid, time.time() + 30 * 86400))
    return token


def h_login(ctx, b):
    phone = norm_phone(b.get("phone"))
    check_login_rate(phone)
    r = W.db.execute("SELECT u.id, a.salt, a.pw_hash FROM users u JOIN auth a ON a.user_id=u.id WHERE u.phone=?",
                     (phone,)).fetchone()
    if not r or not hmac.compare_digest(hash_pw(str(b.get("password") or ""), r["salt"]), r["pw_hash"]):
        _fails.setdefault(phone, []).append(time.time())
        raise ApiError(401, "Wrong phone number or password")
    return {"token": new_session(r["id"])}


def h_me(ctx, b):
    uid = ctx["uid"]
    u = W.db.execute("SELECT id,name,phone,referral_code,balance FROM users WHERE id=?", (uid,)).fetchone()
    earned = W.db.execute("SELECT COALESCE(SUM(amount),0) s FROM ledger WHERE user_id=? AND kind='referral_bonus'",
                          (uid,)).fetchone()["s"]
    direct = W.db.execute("SELECT COUNT(*) c FROM users WHERE referred_by=?", (uid,)).fetchone()["c"]
    return {**dict(u), "kyc": kyc_status(uid), "team": W.downline_count(uid), "direct": direct,
            "referral_earnings": earned}


def h_history(ctx, b):
    rows = W.db.execute("SELECT kind,amount,level,created_at FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 100",
                        (ctx["uid"],)).fetchall()
    return {"items": [dict(r) for r in rows]}


def h_kyc(ctx, b):
    uid = ctx["uid"]
    cur = kyc_status(uid)
    if cur in ("pending", "approved"):
        raise ApiError(400, f"KYC is already {cur}")
    mother = str(b.get("mother_name") or "").strip()
    if len(mother) < 2 or len(mother) > 80:
        raise ApiError(400, "Enter your mother's name")
    id_path = save_image(b.get("id_image"), uid, "id")
    sig_path = save_image(b.get("signature"), uid, "sig")
    with W.db:
        W.db.execute("INSERT OR REPLACE INTO kyc VALUES(?,?,?,?,?,?,?,NULL)",
                     (uid, mother, id_path, sig_path, "pending", None, time.time()))
    return {"ok": True}


def h_methods(ctx, b):
    return {"methods": PAYMENT_METHODS}


def h_deposit_request(ctx, b):
    uid = ctx["uid"]
    require_kyc(uid)
    method = b.get("method")
    if method not in PAYMENT_METHODS:
        raise ApiError(400, "Choose a payment method")
    amount = birr(b.get("amount"))
    with W.db:
        rid = W.db.execute("INSERT INTO deposit_requests(user_id,method,amount,status,created_at) VALUES(?,?,?,?,?)",
                           (uid, method, amount, "pending", time.time())).lastrowid
    phone = W.db.execute("SELECT phone FROM users WHERE id=?", (uid,)).fetchone()["phone"]
    msg = (f"Hello, I would like to deposit {amount / 100:.2f} Birr via {method}. "
           f"Phone: +{phone}. Request ID: {rid}")
    sep = "&" if "?" in SUPPORT_CHAT_URL else "?"
    return {"request_id": rid, "message": msg, "chat_url": f"{SUPPORT_CHAT_URL}{sep}text={quote(msg)}"}


def h_deposits(ctx, b):
    rows = W.db.execute("SELECT id,method,amount,status,created_at FROM deposit_requests WHERE user_id=? ORDER BY id DESC LIMIT 30",
                        (ctx["uid"],)).fetchall()
    return {"items": [dict(r) for r in rows]}


def h_transfer(ctx, b):
    uid = ctx["uid"]
    require_kyc(uid)
    phone = norm_phone(b.get("phone"))
    to = W.db.execute("SELECT id FROM users WHERE phone=? AND id<>?", (phone, PLATFORM_ID)).fetchone()
    if not to:
        raise ApiError(404, "No customer with that phone number")
    W.transfer(uid, to["id"], birr(b.get("amount")))
    return {"ok": True}


def h_tasks(ctx, b):
    return {"tasks": task_list(ctx["uid"])}


def h_claim(ctx, b):
    return claim_task(ctx["uid"], b.get("task"))


# ---- admin
def h_admin_kyc(ctx, b):
    rows = W.db.execute("""SELECT k.user_id, u.name, u.phone, k.mother_name, k.status, k.submitted_at
                           FROM kyc k JOIN users u ON u.id=k.user_id WHERE k.status='pending' ORDER BY k.submitted_at""").fetchall()
    return {"items": [dict(r) for r in rows]}


def h_admin_kyc_decide(ctx, b):
    status = "approved" if b.get("approve") else "rejected"
    with W.db:
        n = W.db.execute("UPDATE kyc SET status=?, note=?, reviewed_at=? WHERE user_id=? AND status='pending'",
                         (status, str(b.get("note") or "")[:200], time.time(), int(b.get("user_id", 0)))).rowcount
    if not n:
        raise ApiError(404, "No pending KYC for that user")
    return {"ok": True}


def h_admin_deposits(ctx, b):
    rows = W.db.execute("""SELECT d.id, d.user_id, u.name, u.phone, d.method, d.amount, d.created_at
                           FROM deposit_requests d JOIN users u ON u.id=d.user_id WHERE d.status='pending' ORDER BY d.id""").fetchall()
    return {"items": [dict(r) for r in rows]}


def h_admin_deposit_decide(ctx, b):
    rid, ok = int(b.get("id", 0)), bool(b.get("approve"))
    with W.db:
        r = W.db.execute("SELECT user_id, amount FROM deposit_requests WHERE id=? AND status='pending'", (rid,)).fetchone()
        if not r:
            raise ApiError(404, "No pending request with that ID")
        W.db.execute("UPDATE deposit_requests SET status=?, decided_at=? WHERE id=?",
                     ("approved" if ok else "rejected", time.time(), rid))
        if ok:  # admin confirms the money actually arrived before approving
            W._entry(r["user_id"], "deposit", r["amount"])
    return {"ok": True}


ROUTES = {
    ("POST", "/api/otp"): (h_otp, None),
    ("POST", "/api/register"): (h_register, None),
    ("POST", "/api/login"): (h_login, None),
    ("GET", "/api/me"): (h_me, "user"),
    ("GET", "/api/history"): (h_history, "user"),
    ("POST", "/api/kyc"): (h_kyc, "user"),
    ("GET", "/api/methods"): (h_methods, "user"),
    ("POST", "/api/deposit-request"): (h_deposit_request, "user"),
    ("GET", "/api/deposits"): (h_deposits, "user"),
    ("POST", "/api/transfer"): (h_transfer, "user"),
    ("GET", "/api/tasks"): (h_tasks, "user"),
    ("POST", "/api/tasks/claim"): (h_claim, "user"),
    ("GET", "/api/admin/kyc"): (h_admin_kyc, "admin"),
    ("POST", "/api/admin/kyc/decide"): (h_admin_kyc_decide, "admin"),
    ("GET", "/api/admin/deposits"): (h_admin_deposits, "admin"),
    ("POST", "/api/admin/deposits/decide"): (h_admin_deposit_decide, "admin"),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _handle(self, method):
        path = urlparse(self.path).path
        try:
            if method == "GET" and path in ("/", "/admin"):
                f = "index.html" if path == "/" else "admin.html"
                with open(os.path.join(HERE, f), "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            m = re.fullmatch(r"/api/admin/kyc/(\d+)/(id|sig)", path)
            if method == "GET" and m:
                self._need_admin()
                with LOCK:
                    r = W.db.execute("SELECT id_path, sig_path FROM kyc WHERE user_id=?", (int(m.group(1)),)).fetchone()
                if not r:
                    raise ApiError(404, "Not found")
                p = r["id_path" if m.group(2) == "id" else "sig_path"]
                with open(p, "rb") as fh:
                    return self._send(200, fh.read(), "image/png" if p.endswith(".png") else "image/jpeg")
            route = ROUTES.get((method, path))
            if not route:
                raise ApiError(404, "Not found")
            fn, auth = route
            ctx = {}
            if auth == "admin":
                self._need_admin()
            body = {}
            if method == "POST":
                n = int(self.headers.get("Content-Length") or 0)
                if n > 12 * 1024 * 1024:
                    raise ApiError(413, "Request too large")
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except ValueError:
                    raise ApiError(400, "Invalid JSON")
            with LOCK:
                if auth == "user":
                    tok = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                    s = W.db.execute("SELECT user_id FROM sessions WHERE token=? AND expires>?", (tok, time.time())).fetchone()
                    if not s:
                        raise ApiError(401, "Please log in")
                    ctx["uid"] = s["user_id"]
                self._send(200, fn(ctx, body))
        except ApiError as e:
            self._send(e.code, {"error": e.msg})
        except WalletError as e:
            self._send(400, {"error": str(e)})
        except Exception as e:  # never leak internals
            print("ERROR", repr(e))
            self._send(500, {"error": "Server error"})

    def _need_admin(self):
        if not hmac.compare_digest(self.headers.get("X-Admin-Token", ""), ADMIN_TOKEN):
            raise ApiError(401, "Admin token required")

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    print(f"GWM running on http://localhost:{port}   admin page: /admin")
    if not os.environ.get("ADMIN_TOKEN"):
        print(f"ADMIN_TOKEN not set; temporary token for this run: {ADMIN_TOKEN}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
