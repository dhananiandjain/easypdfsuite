from flask import Flask, request, jsonify
from flask_limiter import Limiter
from flask import render_template_string
from flask import make_response
from flask import g
import base64
import sqlite3
import csv
import datetime
import hashlib
import re
import secrets, string
import threading
import hmac, json
import os
import io

login_attempts = {}
LICENSE_DAYS = 365
TRIAL_DAYS = 183   # free for everybody: 6 months
TRIALS_PER_IP = int(os.environ.get("TRIALS_PER_IP", "50"))   # PCs of one office share one IP
# Price in paise (Rs 999 = 99900). Payments below this do not get a key automatically.
LICENSE_PRICE_PAISE = int(os.environ.get("LICENSE_PRICE_PAISE", "0"))
BLOCK_TIME = 600  # 10 minutes
MAX_ATTEMPTS = 5
import jwt

import smtplib
from email.mime.text import MIMEText


JWT_SECRET = os.environ.get("JWT_SECRET")

if not JWT_SECRET:
    raise Exception("JWT_SECRET not set")

JWT_EXPIRY = 300  # 5 minutes



def send_email(to_email, key):
    """Returns True when Gmail accepted the mail."""
    sender = "easypdfsuite.ai@gmail.com"

    password = os.environ.get("EMAIL_PASS")   # 🔥 ADD THIS

    if not password:
        print("Email password not set")
        return False

    subject = "Your EasyPDF Suite License Key"
    html_body = f"""
<html>
<body style="font-family: Arial, sans-serif; background:#f4f6f8; padding:20px;">

<div style="max-width:600px; margin:auto; background:white; border-radius:10px; overflow:hidden; box-shadow:0 2px 10px rgba(0,0,0,0.1);">

    <div style="background:#1f6aa5; color:white; padding:20px; text-align:center;">
        <h2 style="margin:0;">EasyPDF Suite</h2>
        <p style="margin:0;">License Activation</p>
    </div>

    <div style="padding:20px; color:#333;">
        <h3>🎉 Thank you for your purchase!</h3>

        <p>Your license key is ready:</p>

        <div style="background:#f1f5f9; padding:15px; text-align:center; font-size:18px; font-weight:bold; border-radius:8px;">
            {key}
        </div>

        <p style="margin-top:15px;">
            ✔ Valid for 1 Year<br>
            ✔ One device activation
        </p>

        <h4>How to activate:</h4>
        <ol>
            <li>Open EasyPDF Suite</li>
            <li>Click <b>Activate License</b></li>
            <li>Paste your key</li>
        </ol>

        <p>If you face any issue, contact support:</p>

        <div style="text-align:center; margin-top:10px;">
            <a href="https://wa.me/919687167883"
               style="
               background:#25D366;
               color:white;
               padding:12px 20px;
               text-decoration:none;
               border-radius:6px;
               font-weight:bold;
               display:inline-block;">
               💬 Contact Support on WhatsApp
           </a>
       </div>

        <p style="margin-top:20px;">Thank you,<br><b>EasyPDF Suite Team</b></p>
    </div>

</div>

</body>
</html>
"""

    msg = MIMEText(html_body, "html")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to_email

    try:
        server = smtplib.SMTP("smtp.gmail.com", 587, timeout=30)
        server.starttls()
        server.login(sender, password)
        server.send_message(msg)
        server.quit()
        print("Email sent successfully")
        return True
    except Exception as e:
        print("Email error:", e)
        return False



SIGN_SECRET = os.environ.get("SIGN_SECRET")

if not SIGN_SECRET:
    raise Exception("SIGN_SECRET not set")

SIGN_SECRET = SIGN_SECRET.encode()


app = Flask(__name__)


def client_ip():
    """Real visitor IP. On Render every request arrives through a proxy, so
    request.remote_addr is the proxy's address (the same for many customers)."""
    if os.environ.get("RENDER"):
        cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            return cf_ip
    return request.remote_addr or "unknown"


_DEVICE_RE = re.compile(r"[A-Za-z0-9_.:\-]{1,128}")


def clean_device(value):
    """Device ids are written into the admin page, so accept only plain ids."""
    return value if isinstance(value, str) and _DEVICE_RE.fullmatch(value) else None


def clean_text(value, limit=200):
    return str(value).replace("\x00", "")[:limit] if value else ""   # Postgres refuses NUL


def new_license_key():
    return ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(12))


def insert_license(c, key, email=""):
    # Not activated yet: the real expiry is set by /verify on the first PC
    expiry = str(datetime.date.today() + datetime.timedelta(days=LICENSE_DAYS))
    c.execute("INSERT INTO licenses (key, expiry, device, email, pc_name, activated_on) VALUES (?, ?, ?, ?, ?, ?)",
              (key, expiry, "", email, "", ""))
    return expiry


def csv_safe(rows):
    """Stop Excel from running customer-supplied text as a formula."""
    return [["'" + v if isinstance(v, str) and v[:1] in "=+-@" and v else v for v in row] for row in rows]

limiter = Limiter(
    key_func=client_ip,
    app=app,
    default_limits=["20 per minute"]
)

SECRET_API_KEY = os.environ.get("SECRET_API_KEY")	
# -------- DATABASE --------
# DATABASE_URL set  -> Postgres (use this on Render)
# DATABASE_URL empty -> SQLite file (testing on your own PC)
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
DB = os.environ.get("DB_PATH", "licenses.db")

if DATABASE_URL:
    import psycopg
    print("Database: Postgres")
else:
    if os.environ.get("RENDER") and not os.environ.get("DB_PATH"):
        # Render erases local files on every restart: stop here instead of losing licenses.
        # (When a new deploy fails to start, Render keeps the previous version running.)
        raise Exception("DATABASE_URL not set")
    print("Database: SQLite", DB)


class PgCursor:
    """Lets the same SQL (with ? placeholders) run on Postgres."""
    def __init__(self, cur):
        self.cur = cur

    def execute(self, sql, params=()):
        self.cur.execute(sql.replace("?", "%s"), params)
        return self

    def __getattr__(self, name):
        return getattr(self.cur, name)


class PgConnection:
    def __init__(self):
        # prepare_threshold=None: also works through connection poolers (Neon, Supabase)
        self.conn = psycopg.connect(DATABASE_URL, connect_timeout=15, prepare_threshold=None)

    def cursor(self):
        return PgCursor(self.conn.cursor())

    def __getattr__(self, name):
        return getattr(self.conn, name)


def connect_db():
    return PgConnection() if DATABASE_URL else sqlite3.connect(DB)


def get_db():
    """Connection for this request; always closed at the end, also after an error."""
    conn = connect_db()
    g.setdefault("db_connections", []).append(conn)
    return conn


@app.teardown_appcontext
def close_db(exc):
    for conn in g.pop("db_connections", []):
        conn.close()   # anything not committed is rolled back

# -------- CREATE DATABASE --------
def init_db():
    conn = connect_db()
    c = conn.cursor()
    if DATABASE_URL:
        # Several gunicorn workers start together: create the tables one at a time
        c.execute("SELECT pg_advisory_xact_lock(726354)")

    c.execute("""
    CREATE TABLE IF NOT EXISTS licenses (
        key TEXT PRIMARY KEY,
        expiry TEXT,
        device TEXT,
        email TEXT,
        pc_name TEXT,
        reset_count INTEGER DEFAULT 0,
        activated_on TEXT
    )
    """)

    # Old SQLite files: add columns that did not exist yet
    if not DATABASE_URL:
        for column in ("email", "pc_name", "activated_on"):
            try:
                c.execute(f"ALTER TABLE licenses ADD COLUMN {column} TEXT")
            except sqlite3.OperationalError:
                pass   # already there

# ✅ ADD THIS BELOW (DO NOT REMOVE ABOVE)
    c.execute("""
    CREATE TABLE IF NOT EXISTS trials (
        device TEXT PRIMARY KEY,
        start_date TEXT,
        ip TEXT,
        pc_name TEXT
    )
    """)

    if not DATABASE_URL:
        try:
            c.execute("ALTER TABLE trials ADD COLUMN pc_name TEXT")
        except sqlite3.OperationalError:
            pass   # already there

    # One row per Razorpay payment, so a repeated webhook never creates a second key
    c.execute("""
    CREATE TABLE IF NOT EXISTS payments (
        payment_id TEXT PRIMARY KEY,
        license_key TEXT,
        created_at TEXT,
        email TEXT,
        amount INTEGER,
        note TEXT
    )
    """)

    # Devices that ever had a license: they do not get a fresh trial after expiry
    c.execute("CREATE TABLE IF NOT EXISTS licensed_devices (device TEXT PRIMARY KEY)")
    c.execute("INSERT INTO licensed_devices SELECT DISTINCT device FROM licenses WHERE device IS NOT NULL AND device != '' ON CONFLICT DO NOTHING")

    # Licenses that were bound before activated_on existed: their year is already running
    c.execute("UPDATE licenses SET activated_on='before' WHERE (activated_on IS NULL OR activated_on='') "
              "AND device IS NOT NULL AND device != ''")

    conn.commit()
    conn.close()

init_db()

def sign_data(data_dict):
    data_str = json.dumps(data_dict, sort_keys=True)
    signature = hmac.new(SIGN_SECRET, data_str.encode(), hashlib.sha256).hexdigest()
    return signature


# The app (version 1.1+) only trusts answers signed with this private key; it contains just the
# public half, so a fake license server cannot unlock it.
LICENSE_SIGN_KEY = os.environ.get("LICENSE_SIGN_KEY", "").strip()
if LICENSE_SIGN_KEY:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    SIGNER = Ed25519PrivateKey.from_private_bytes(base64.b64decode(LICENSE_SIGN_KEY))
elif os.environ.get("RENDER"):
    raise Exception("LICENSE_SIGN_KEY not set")
else:
    SIGNER = None


def signed_response(data):
    """signature: for app version 1.0. signed + sig: for 1.1 and later."""
    data["signature"] = sign_data(data.copy())
    if SIGNER:
        req = request.get_json(silent=True) or {}
        proof = {k: v for k, v in data.items() if k != "signature"}
        proof.update(type=request.path.strip("/"), device=clean_device(req.get("device")) or "",
                     key=clean_text(req.get("key")).strip(), nonce=clean_text(req.get("nonce"), 64),
                     time=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"))
        data["signed"] = json.dumps(proof, sort_keys=True)
        data["sig"] = base64.b64encode(SIGNER.sign(data["signed"].encode())).decode()
    return jsonify(data)

# -------- VERIFY LICENSE --------
@app.route("/verify", methods=["POST"])
@limiter.limit("10 per minute")
def verify():
    data = request.get_json(silent=True) or {}
    key = clean_text(data.get("key")).strip()
    device = clean_device(data.get("device"))
    email = clean_text(data.get("email"))
    pc_name = clean_text(data.get("pc_name"))

    if not key or not device:
        return signed_response({"valid": False, "msg": "Invalid request"})

    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT expiry, device, activated_on FROM licenses WHERE key=?", (key,))
        row = c.fetchone()

        if not row:
            return signed_response({"valid": False, "msg": "Invalid key"})

        expiry, saved_device, activated_on = row

        # ✅ Terms: 1 year from activation. The date is set once, on the very first PC, so
        # moving the license to another PC does not extend it.
        if not activated_on and not saved_device and expiry != "lifetime":
            expiry = str(datetime.date.today() + datetime.timedelta(days=LICENSE_DAYS))

        # ✅ Expiry check
        if expiry != "lifetime":
            if datetime.date.today() > datetime.datetime.strptime(expiry, "%Y-%m-%d").date():
                return signed_response({"valid": False, "msg": "Expired"})

        # ✅ Device check
        if saved_device and saved_device != device:
            return signed_response({"valid": False, "msg": "Used on another device"})

        # ✅ First time bind device (the WHERE stops two PCs binding at the same moment)
        if not saved_device:
            c.execute(
                "UPDATE licenses SET device=?, pc_name=?, expiry=?, "
                "activated_on=CASE WHEN activated_on IS NULL OR activated_on='' THEN ? ELSE activated_on END, "
                "email=CASE WHEN ?!='' THEN ? ELSE email END "
                "WHERE key=? AND (device IS NULL OR device='')",
                (device, pc_name, expiry, str(datetime.date.today()), email, email, key)
            )
            if c.rowcount != 1:
                return signed_response({"valid": False, "msg": "Used on another device"})

        c.execute("INSERT INTO licensed_devices (device) VALUES (?) ON CONFLICT DO NOTHING", (device,))
        c.execute("DELETE FROM trials WHERE device=?", (device,))
        conn.commit()
    finally:
        conn.close()

    # 🔐 SECURE RESPONSE HERE
    return signed_response({
        "valid": True,
        "expiry": expiry,
        "device": device
    })

# -------- GENERATE LICENSE --------
@app.route("/generate", methods=["POST"])
@limiter.limit("3 per minute")
def generate():
    # 🔐 Admin login check
    if not verify_token(request):
        return jsonify({"error": "Unauthorized"}), 401
       
    
    key = new_license_key()

    conn = get_db()
    expiry = insert_license(conn.cursor(), key)
    conn.commit()

    return jsonify({"key": key, "expiry": expiry})


# -------CREATE TOKEN -------

def create_token(username, ip):
    payload = {
        "user": username,
        "ip": ip,
        "exp": datetime.datetime.utcnow() + datetime.timedelta(seconds=JWT_EXPIRY)
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


# ✅ -------- NEW TRIAL SYSTEM (ADD THIS) --------
@app.route("/check-trial", methods=["POST"])
@limiter.limit("5 per minute")
def check_trial():
    data = request.get_json(silent=True) or {}
    device = clean_device(data.get("device"))
    ip = client_ip()
    pc_name = clean_text(data.get("pc_name"))

    if not device:
        return signed_response({"trial": False, "days_left": 0})

    conn = get_db()
    c = conn.cursor()

    # 🚫 A device that already had a license does not get a new free trial
    c.execute("SELECT 1 FROM licensed_devices WHERE device=? UNION SELECT 1 FROM licenses WHERE device=?", (device, device))
    if c.fetchone():
        conn.close()
        return signed_response({"trial": False, "days_left": 0})

    # ✅ Check device
    c.execute("SELECT start_date FROM trials WHERE device=?", (device,))
    row = c.fetchone()

    today = datetime.date.today()

    # 🚫 STEP 2: Limit trials from the same IP
    c.execute("SELECT COUNT(*) FROM trials WHERE ip=?", (ip,))
    ip_count = c.fetchone()[0]

    if not row and ip_count >= TRIALS_PER_IP:
        conn.close()
        return signed_response({"trial": False, "days_left": 0})

    # 🥇 First time → create trial
    if not row:
        c.execute(
            "INSERT INTO trials (device, start_date, ip, pc_name) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (device, str(today), ip, pc_name)
        )
        conn.commit()
        conn.close()
        return signed_response({"trial": True, "days_left": TRIAL_DAYS})

    # 🥈 Existing user
    start_date = datetime.datetime.strptime(row[0], "%Y-%m-%d").date()
    days_used = (today - start_date).days
    days_left = max(0, TRIAL_DAYS - days_used)

    conn.close()

    return signed_response({
        "trial": days_left > 0,
        "days_left": days_left
    })

# -------- RESET DEVICE --------
@app.route("/reset", methods=["POST"])
@limiter.limit("3 per minute")
def reset_device():
    # Only the admin: otherwise anyone holding a key could move it from PC to PC
    if not verify_token(request):
        return jsonify({"status": "unauthorized"}), 401

    data = request.get_json(silent=True) or {}
    key = clean_text(data.get("key")).strip()

    conn = get_db()
    c = conn.cursor()

    c.execute("SELECT reset_count FROM licenses WHERE key=?", (key,))
    row = c.fetchone()

    if not row:
        conn.close()
        return jsonify({"status": "invalid key"})

    reset_count = row[0] or 0

    if reset_count >= 2:
        conn.close()
        return jsonify({"status": "limit reached"})

    # reset device
    c.execute("UPDATE licenses SET device='', reset_count=? WHERE key=?", (reset_count+1, key))
    conn.commit()
    conn.close()

    return jsonify({"status": "reset successful"})

ADMIN_USER = "admin"
import bcrypt

ADMIN_PASS_HASH = os.environ.get("ADMIN_PASS_HASH", "").encode() or b"$2b$12$kauhyIBW4ODkUtWMcLixHO1DPhs.I6Jp1XOuQJS3/Z4R.EUu4BQBu"

# check


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login():
    ip = client_ip()
    now = datetime.datetime.now()

    # 🔒 Check if blocked
    if ip in login_attempts:
        attempts, last_attempt = login_attempts[ip]

        if attempts >= MAX_ATTEMPTS:
            diff = int((now - last_attempt).total_seconds())
            if diff >= BLOCK_TIME:
                login_attempts.pop(ip, None)  # block is over: start counting again
            else:
                return f"🚫 Too many attempts. Try again in {BLOCK_TIME - diff} seconds"

    if request.method == "POST":
        user = request.form.get("user", "")
        pwd = request.form.get("pass", "")

        if user == ADMIN_USER and bcrypt.checkpw(pwd.encode(), ADMIN_PASS_HASH):
            login_attempts.pop(ip, None)  # reset on success

            token = create_token(user, ip)   # 🔥 NEW

            resp = make_response("<script>window.location='/admin'</script>")
            resp.set_cookie(
                "token",
                token,
                max_age=300,
                httponly=True,
                secure=True,
                samesite="Strict",
                path="/"
            )
            return resp
        else:
            # ❌ wrong login
            if ip in login_attempts:
                login_attempts[ip] = (login_attempts[ip][0] + 1, now)
            else:
                login_attempts[ip] = (1, now)

            return "❌ Invalid Login"

    return """
    <h2>🔐 Admin Login</h2>
    <form method="POST">
        Username: <input name="user"><br><br>
        Password: <input name="pass" type="password"><br><br>
        <button type="submit">Login</button>
    </form>
    """

# 🔐 LOGOUT ROUTE (ADD HERE 👇)
@app.route("/logout")
def logout():
    resp = make_response("<script>window.location='/login'</script>")
    resp.set_cookie(
        "token",
        "",
        expires=0,
        httponly=True,
        secure=True,
        samesite="Strict",
        path="/"
    )
    return resp


# ------- VERIFY TOKEN -------
def verify_token(request):
    token = request.cookies.get("token")
    if not token:
        return False

    try:
        data = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])

        if data["ip"] != client_ip():
            return False

        return True
    except:
        return False

# Keep the admin logged in while working (the 5 minute token is renewed on each request)
@app.after_request
def renew_admin_token(resp):
    if request.endpoint not in ("login", "logout") and request.cookies.get("token") and verify_token(request):
        resp.set_cookie("token", create_token(ADMIN_USER, client_ip()), max_age=JWT_EXPIRY,
                        httponly=True, secure=True, samesite="Strict", path="/")
    return resp


# -------- ADMIN PANEL --------
@app.route("/admin")
def admin():
    if not verify_token(request):
        return "<script>window.location='/login'</script>"
        
    conn = get_db()
    c = conn.cursor()

    c.execute("SELECT COUNT(*) FROM licenses")
    total_keys = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM licenses WHERE device != ''")
    active_users = c.fetchone()[0]

    c.execute("SELECT key, expiry, device, email, pc_name, activated_on FROM licenses ORDER BY expiry DESC, key")
    licenses = c.fetchall()

    c.execute("SELECT COUNT(*) FROM licenses WHERE device != ''")
    paid_users = c.fetchone()[0]

    c.execute("SELECT COUNT(*) FROM trials")
    trial_users = c.fetchone()[0]

    c.execute("SELECT payment_id, created_at, email, amount, note FROM payments "
              "WHERE license_key='' AND note != '' ORDER BY created_at DESC")
    held = c.fetchall()

    conversion = 0
    if (paid_users + trial_users) > 0:
        conversion = int((paid_users / (paid_users + trial_users)) * 100)

    conn.close()

    html = """
    <html>
    <head>
    <title>Admin Dashboard</title>
    <style>
        body {background:#0f172a; color:white; font-family:Arial; margin:0;}
        header {background:#020617; padding:15px; font-size:20px;}
        .container {padding:20px;}
        .cards {display:flex; gap:20px;}
        .card {
            background:#1e293b;
            padding:20px;
            border-radius:10px;
            width:200px;
            text-align:center;
        }
        table {
            width:100%;
            margin-top:20px;
            border-collapse: collapse;
        }
        th, td {
            padding:10px;
            border:1px solid #333;
        }
        th {background:#1e293b;}
        tr:hover {background:#334155;}
        input {
            padding:8px;
            width:200px;
            margin-top:10px;
        }
        .btn {
            padding:5px 10px;
            border:none;
            cursor:pointer;
            border-radius:5px;
        }
        .delete {background:#ef4444;}
        .reset {background:#f59e0b;}
        .copy {background:#22c55e;}
    </style>
    </head>

    <body>

   <header>
🚀 EasyPDF Suite - ADMIN DASHBOARD
<button onclick="window.location='/logout'" style="float:right; padding:5px 10px;">Logout</button>
</header>

    <div class="container">

    <br><br>
    <button onclick="generateKey()" 
    style="padding:10px; background:#22c55e; border:none; border-radius:5px;">
    ➕ Generate License
    </button>

    <button onclick="window.location='/export-licenses'"
    style="
    padding:10px;
    background:#3b82f6;
    border:none;
    border-radius:5px;
    margin-left:10px;
    cursor:pointer;
    ">
    📥 Export Licenses
    </button>

    <button onclick="window.location='/export-trials'"
    style="
    padding:10px;
    background:#8b5cf6;
    border:none;
    border-radius:5px;
    margin-left:10px;
    cursor:pointer;
    ">
    📥 Export Trials
    </button>

    <form action="/import" method="POST" enctype="multipart/form-data" style="margin-top:15px;">
        📤 Import exported CSV:
        <input type="file" name="files" accept=".csv" multiple required style="width:auto;">
        <button type="submit" style="padding:10px; background:#64748b; border:none; border-radius:5px; cursor:pointer;">Import</button>
    </form>

    <h3 id="newKey"></h3>

    <div class="cards">

    <br>

        <div class="card">
            <h3>Total Keys</h3>
            <h2>{{total_keys}}</h2>
        </div>

        <div class="card">
            <h3>Active Users</h3>
            <h2>{{active_users}}</h2>
        </div>

        <div class="card">
            <h3>Conversion</h3>
            <h2>{{conversion}}%</h2>
        </div>

    </div>

    {% if held %}
    <h3>⚠️ Payments on hold (no key sent)</h3>
    <table>
        <tr><th>Payment</th><th>Date</th><th>Email</th><th>Amount</th><th>Reason</th><th>Action</th></tr>
        {% for p in held %}
        <tr>
            <td>{{p[0]}}</td><td>{{p[1]}}</td><td>{{p[2]}}</td><td>₹{{(p[3] or 0) / 100}}</td><td>{{p[4]}}</td>
            <td>
                <button class="copy" onclick='held({{p[0]|tojson}}, "approve")'>Give key</button>
                <button class="delete" onclick='held({{p[0]|tojson}}, "dismiss")'>Dismiss</button>
            </td>
        </tr>
        {% endfor %}
    </table>
    {% endif %}

    <input type="text" id="search" placeholder="🔍 Search Key..." onkeyup="searchTable()">

    <table id="table">
        <tr>
            <th>Key</th>
            <th>Expiry</th>
            <th>Device</th>
            <th>Email</th>
            <th>PC Name</th>
            <th>Actions</th>
        </tr>

        {% for row in licenses %}
        <tr>
            <td>{{row[0]}}</td>
            <td>{{row[1] if row[5] or row[1] == 'lifetime' else 'Not activated'}}</td>
            <td>{{row[2]}}</td>
            <td>{{row[3]}}</td>
            <td>{{row[4]}}</td>
            <td>
                <button class="copy" onclick='copyText({{row[0]|tojson}})'>Copy</button>
                {% if row[3] %}<button class="copy" onclick='emailKey({{row[0]|tojson}})'>Email</button>{% endif %}
                <button class="reset" onclick='resetDevice({{row[0]|tojson}})'>Reset</button>
                <button class="delete" onclick='del({{row[0]|tojson}})'>Delete</button>
            </td>
        </tr>
        {% endfor %}
    </table>

    </div>

    <br>

    <button onclick="window.location='/trial-users'" 
    style="padding:10px 15px; margin:20px; background:#22c55e; border:none; border-radius:5px; cursor:pointer;">
    📊 View Trial Users
    </button>

    <script>
    function copyText(text){
        navigator.clipboard.writeText(text);
        alert("Copied: " + text);
    }

    async function generateKey() {
    const res = await fetch("/generate", {
    method: "POST",   
});

    const data = await res.json();

    if (data.key) {
        document.getElementById("newKey").innerText =
            "New Key: " + data.key + " (1 year from activation)";
    } else {
        alert("Unauthorized");
    }
}

    async function emailKey(key){
        if(confirm("Send this key to the customer again?")){
            const res = await fetch("/email-key/" + encodeURIComponent(key), {method: "POST"});
            alert(await res.text());
        }
    }

    async function held(id, action){
        if(confirm(action == "approve" ? "Create a key and email it?" : "Remove from this list?")){
            const res = await fetch("/held/" + encodeURIComponent(id) + "/" + action, {method: "POST"});
            alert(await res.text());
            window.location.reload();
        }
    }

    async function del(key){

        if(confirm("Delete license?")){

            const res = await fetch(
                "/delete/" + encodeURIComponent(key),
                {
                    method: "POST"
                }
            );

            window.location.reload();
        }
    }

    async function resetDevice(key){

        if(confirm("Reset device?")){

            const res = await fetch(
                "/reset-device/" + encodeURIComponent(key),
                {
                    method: "POST"
                }
            );

            window.location.reload();
        }
    }



    function searchTable(){
        let input = document.getElementById("search").value.toLowerCase();
        let rows = document.getElementById("table").rows;

        for(let i=1;i<rows.length;i++){
            let key = rows[i].cells[0].innerText.toLowerCase();
            rows[i].style.display = key.includes(input) ? "" : "none";
        }
    }

let logoutTimer;

function resetTimer() {
    clearTimeout(logoutTimer);

    logoutTimer = setTimeout(() => {
        alert("Session expired due to inactivity");
        window.location = "/logout";
    }, 5 * 60 * 1000); // 5 minutes
}

// Reset timer on user activity
window.onload = resetTimer;
document.onmousemove = resetTimer;
document.onkeypress = resetTimer;
document.onclick = resetTimer;
document.onscroll = resetTimer;
</script>



    
    </body>
    </html>
    """

    return render_template_string(
    html,
    licenses=licenses,
    held=held,
    total_keys=total_keys,
    active_users=active_users,
    conversion=conversion
)
@app.route("/email-key/<key>", methods=["POST"])
def email_key(key):
    if not verify_token(request):
        return "Unauthorized", 401
    c = get_db().cursor()
    c.execute("SELECT email FROM licenses WHERE key=?", (key,))
    row = c.fetchone()
    if not row or not row[0]:
        return "No email saved for this key", 404
    return "Email sent" if send_email(row[0], key) else "Email could NOT be sent. Check EMAIL_PASS and the server log."


@app.route("/held/<payment_id>/<action>", methods=["POST"])
def held_payment(payment_id, action):
    if not verify_token(request):
        return "Unauthorized", 401
    if action not in ("approve", "dismiss"):
        return "Unknown action", 400
    conn = get_db()
    c = conn.cursor()
    key = new_license_key() if action == "approve" else ""
    # The WHERE makes a double click harmless
    c.execute("UPDATE payments SET license_key=?, note='' WHERE payment_id=? AND license_key='' AND note != ''", (key, payment_id))
    if c.rowcount != 1:
        return "Already done", 409
    if not key:
        conn.commit()
        return "Removed"
    c.execute("SELECT email FROM payments WHERE payment_id=?", (payment_id,))
    email = c.fetchone()[0] or ""
    insert_license(c, key, email)
    conn.commit()
    sent = bool(email) and send_email(email, key)
    return f"Key {key} created. " + ("Email sent." if sent else "Email NOT sent, please send the key yourself.")


# 🧩 DELETE LICENSE (PASTE HERE 👇)
@app.route("/delete/<key>", methods=["POST"])
def delete_license(key):
    if not verify_token(request):
        return "Unauthorized"

    conn = get_db()
    c = conn.cursor()
    c.execute("DELETE FROM licenses WHERE key=?", (key,))
    conn.commit()
    conn.close()

    return "<script>window.location='/admin'</script>"

# 🧩 RESET LICENSE (PASTE HERE 👇)
@app.route("/reset-device/<key>", methods=["POST"])
def reset_device_admin(key):
    if not verify_token(request):
        return "Unauthorized"

    conn = get_db()
    c = conn.cursor()
    c.execute("UPDATE licenses SET device='', reset_count=0 WHERE key=?", (key,))
    conn.commit()
    conn.close()

    return "<script>window.location='/admin'</script>"

@app.route("/trial-users")
def trial_users():
    if not verify_token(request):
        return "<script>window.location='/login'</script>"

    conn = get_db()
    c = conn.cursor()

    c.execute(
        "SELECT device, start_date, ip, pc_name FROM trials ORDER BY start_date DESC, device"
    )
    rows = c.fetchall()

    today = datetime.date.today()

    data = []
    for device, start_date, ip, pc_name in rows:
        start = datetime.datetime.strptime(start_date, "%Y-%m-%d").date()
        days_used = (today - start).days
        days_left = max(0, TRIAL_DAYS - days_used)

        data.append(
            (device, ip, start_date, days_left, pc_name)
        )

    conn.close()

    html = """
    <html>
    <head>
    <title>Trial Users</title>
    <style>
        body {background:#0f172a; color:white; font-family:Arial;}
        table {width:100%; border-collapse: collapse; margin-top:20px;}
        th, td {padding:10px; border:1px solid #333;}
        th {background:#1e293b;}
        tr:hover {background:#334155;}
        button {padding:10px; margin:20px; background:#22c55e; border:none; border-radius:5px;}
    </style>
    </head>

    <body>

    <h2 style="padding:20px;">📊 Trial Users</h2>

    <table>
        <tr>
            <th>Device</th>
            <th>IP</th>
            <th>Start Date</th>
            <th>Days Left</th>
            <th>PC Name</th>
            <th>Action</th>            
        </tr>

        {% for row in data %}
        <tr>
    <td>{{row[0]}}</td>
    <td>{{row[1]}}</td>
    <td>{{row[2]}}</td>
    <td>{{row[3]}}</td>
    <td>{{row[4]}}</td>
    <td>
        <button onclick='deleteTrial({{row[0]|tojson}})' 
        style="background:#ef4444; border:none; padding:5px; border-radius:5px;">
        Delete
        </button>
    </td>
</tr>
        {% endfor %}
    </table>

    <button onclick="window.location='/admin'">⬅ Back</button>

    <script>

    async function deleteTrial(device){

        if(confirm("Delete user?")){

            await fetch(
                "/delete-trial/" + encodeURIComponent(device),
                {
                    method: "POST"
                }
            );

            window.location.reload();
        }
    }

    </script>

    </body>
    </html>
    """

    return render_template_string(html, data=data)

@app.route("/delete-trial/<path:device>", methods=["POST"])
def delete_trial(device):
    if not verify_token(request):
        return "Unauthorized"

    conn = get_db()
    c = conn.cursor()
    c.execute("DELETE FROM trials WHERE device=?", (device,))
    conn.commit()
    conn.close()

    return "<script>window.location='/trial-users'</script>"

# EXPORT LICENSE
@app.route("/export-licenses")
def export_licenses():
    if not verify_token(request):
        return "Unauthorized"

    conn = get_db()
    c = conn.cursor()

    c.execute(
        "SELECT key, expiry, device, email, pc_name, activated_on, reset_count FROM licenses ORDER BY expiry DESC, key"
    )
    rows = c.fetchall()
    conn.close()

    # 🔥 FIX: Use StringIO to safely build the CSV text
    si = io.StringIO()
    writer = csv.writer(si)
    
    writer.writerow([
        "Key",
        "Expiry",
        "Device",
        "Email",
        "PC Name",
        "Activated On",
        "Reset Count"
    ])
    writer.writerows(csv_safe(rows))

    # Output the CSV data from the buffer to the response
    response = make_response(si.getvalue())
    response.headers["Content-Disposition"] = "attachment; filename=licenses.csv"
    response.headers["Content-type"] = "text/csv"

    return response

# EXPORT TRIAL
@app.route("/export-trials")
def export_trials():
    if not verify_token(request):
        return "Unauthorized"

    conn = get_db()
    c = conn.cursor()

    c.execute(
        "SELECT device, start_date, ip, pc_name FROM trials ORDER BY start_date DESC, device"
    )
    rows = c.fetchall()
    conn.close()

    # 🔥 FIX: Use StringIO to safely build the CSV text
    si = io.StringIO()
    writer = csv.writer(si)

    writer.writerow([
        "Device",
        "Start Date",
        "IP",
        "PC Name"
    ])
    writer.writerows(csv_safe(rows))

    # Output the CSV data from the buffer to the response
    response = make_response(si.getvalue())
    response.headers["Content-Disposition"] = "attachment; filename=trials.csv"
    response.headers["Content-type"] = "text/csv"

    return response


# IMPORT (licenses.csv / trials.csv made by the two export buttons)
IMPORT_TABLES = {
    # made by the old server
    ("Key", "Expiry", "Device", "Email", "PC Name"): ("licenses", ("key", "expiry", "device", "email", "pc_name"), 1),
    ("Key", "Expiry", "Device", "Email", "PC Name", "Activated On", "Reset Count"):
        ("licenses", ("key", "expiry", "device", "email", "pc_name", "activated_on", "reset_count"), 1),
    ("Device", "Start Date", "IP", "PC Name"): ("trials", ("device", "start_date", "ip", "pc_name"), 1),
}


def read_import(name, data):
    """Returns (table, columns, rows). Raises ValueError when anything looks wrong."""
    try:
        rows = [r for r in csv.reader(io.StringIO(data.decode("utf-8-sig"), newline="")) if any(r)]
    except (UnicodeDecodeError, csv.Error):
        raise ValueError(f"{name}: not a CSV file made by the export buttons")
    spec = IMPORT_TABLES.get(tuple(rows[0])) if rows else None
    if not spec:
        raise ValueError(f"{name}: not a CSV file made by the export buttons")
    table, columns, date_col = spec
    out = []
    for n, row in enumerate(rows[1:], start=2):
        if len(row) != len(columns) or not row[0].strip():
            raise ValueError(f"{name}, row {n}: columns are missing")
        # undo csv_safe()
        row = [v[1:] if v[:1] == "'" and v[1:2] and v[1] in "=+-@" else v for v in (clean_text(v) for v in row)]
        date = row[date_col]
        if not (table == "licenses" and date == "lifetime"):
            try:
                ok = datetime.datetime.strptime(date, "%Y-%m-%d").strftime("%Y-%m-%d") == date
            except ValueError:
                ok = False
            if not ok:
                raise ValueError(f"{name}, row {n}: wrong date '{date}'. Was the file saved again in Excel? "
                                 "Use the original exported file.")
        if table == "licenses":
            if len(row) == 5:
                # Bound, or already expired: the year is over or running, do not start a new one
                started = row[2] or (date != "lifetime" and date < str(datetime.date.today()))
                row += ["before" if started else "", 0]
            else:
                row[6] = int(row[6]) if row[6].isdigit() else 0
        out.append(row)
    if table == "licenses":
        columns = ("key", "expiry", "device", "email", "pc_name", "activated_on", "reset_count")
    return table, columns, out


@app.route("/import", methods=["POST"])
def import_csv():
    if not verify_token(request):
        return "Unauthorized", 401

    try:
        parsed = [read_import(f.filename, f.read()) for f in request.files.getlist("files") if f.filename]
        if not parsed:
            raise ValueError("No file selected")
    except ValueError as e:
        return render_template_string("<h3>❌ Nothing imported</h3><p>{{msg}}</p><a href='/admin'>⬅ Back</a>", msg=str(e)), 400

    conn = get_db()
    c = conn.cursor()
    result = []
    for table, columns, rows in parsed:
        added = 0
        for row in rows:
            # Rows that already exist are left as they are, so importing twice is safe
            c.execute(f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))}) "
                      "ON CONFLICT DO NOTHING", row)
            added += c.rowcount
        result.append(f"{table}: {added} added, {len(rows) - added} already there")
    c.execute("INSERT INTO licensed_devices SELECT DISTINCT device FROM licenses WHERE device IS NOT NULL AND device != '' ON CONFLICT DO NOTHING")
    conn.commit()
    return render_template_string("<h3>✅ Import finished</h3>{% for x in result %}<p>{{x}}</p>{% endfor %}<a href='/admin'>⬅ Back</a>", result=result)


# WEBHOOK
@app.route("/webhook", methods=["POST"])
@limiter.limit("20 per minute")
def razorpay_webhook():
    print("🔥 Webhook triggered")
    webhook_secret = os.environ.get("RAZORPAY_WEBHOOK_SECRET")

    if not webhook_secret:
        print("Webhook secret not set")
        return "Error", 500

    body = request.data
    received_signature = request.headers.get("X-Razorpay-Signature")

    # 🔐 Verify webhook signature
    generated_signature = hmac.new(
        webhook_secret.encode(),
        body,
        hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(generated_signature, received_signature or ""):
        return "Invalid signature", 400

    data = request.json

    # ✅ Only process successful payments
    if data.get("event") == "payment.captured":
        payment = data["payload"]["payment"]["entity"]

        email = clean_text(payment.get("email"))
        payment_id = payment.get("id")

        # 💰 Right product? Same account may also receive other payments.
        amount = payment.get("amount")
        note = ""
        if payment.get("currency", "INR") != "INR":
            note = f"Currency {clean_text(payment.get('currency'), 10)}"
        elif not LICENSE_PRICE_PAISE:
            print("WARNING: LICENSE_PRICE_PAISE not set, every payment creates a license")
        elif not isinstance(amount, int) or amount < LICENSE_PRICE_PAISE:
            note = "Amount is less than the license price"

        key = "" if note else new_license_key()

        conn = get_db()
        c = conn.cursor()

        # Razorpay sends the same event again if a reply is slow: one payment = one key
        if payment_id:
            c.execute("INSERT INTO payments (payment_id, license_key, created_at, email, amount, note) "
                      "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                      (payment_id, key, datetime.datetime.now().isoformat(timespec="seconds"), email,
                       amount if isinstance(amount, int) else None, note))
            if c.rowcount == 0:
                return "OK", 200

        if note:
            # Never drop it silently: the admin sees it and can still give a key
            conn.commit()
            print(f"Payment {payment_id} on hold: {note}")
            return "OK", 200

        insert_license(c, key, email)
        conn.commit()

        if email:
            # In the background, so Razorpay gets its reply immediately
            threading.Thread(target=send_email, args=(email, key)).start()
        else:
            print("No email on payment", payment_id, "- see the key in the admin panel")

        print(f"License created for payment {payment_id}")

    return "OK", 200

# -------- RUN SERVER --------
if __name__ == "__main__":
    app.run(port=5000)
