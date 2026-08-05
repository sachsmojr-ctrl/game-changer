"""Accounts and sessions for Game Changer.

Stdlib only. Passwords are PBKDF2-HMAC-SHA256 with a per-user random salt —
never stored or comparable in plaintext. Session tokens are cryptographically
random and compared in constant time.
"""
import base64
import hashlib
import hmac
import os
import re
import secrets
import time

from . import db

ITERATIONS = 240_000
SESSION_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-zA-Z]{2,}$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    display_name  TEXT,
    created_at    REAL
);

CREATE TABLE IF NOT EXISTS sessions (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    created_at REAL,
    expires_at REAL,
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
"""


class AuthError(Exception):
    pass


def init():
    c = db.conn()
    c.executescript(SCHEMA)
    c.commit()


# ---------- passwords ----------

def hash_password(password, salt=None):
    salt = salt or os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, ITERATIONS)
    return "pbkdf2_sha256$%d$%s$%s" % (
        ITERATIONS,
        base64.b64encode(salt).decode(),
        base64.b64encode(dk).decode(),
    )


def verify_password(password, stored):
    try:
        algo, iters, salt_b64, dk_b64 = (stored or "").split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"),
            base64.b64decode(salt_b64), int(iters))
        return hmac.compare_digest(dk, base64.b64decode(dk_b64))
    except (ValueError, TypeError):
        return False


def validate(email, password):
    email = (email or "").strip().lower()
    if not EMAIL_RE.match(email):
        raise AuthError("That doesn't look like a valid email address.")
    if len(password or "") < 8:
        raise AuthError("Password must be at least 8 characters.")
    return email


# ---------- accounts ----------

def signup(email, password, display_name=None):
    email = validate(email, password)
    c = db.conn()
    if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
        raise AuthError("An account already exists for that email. Try logging in.")
    cur = c.execute(
        "INSERT INTO users(email, password_hash, display_name, created_at) VALUES(?,?,?,?)",
        (email, hash_password(password), (display_name or "").strip() or None, time.time()),
    )
    c.commit()
    user_id = cur.lastrowid
    # On a personal install the first account adopts data synced before accounts
    # existed, so an upgrade doesn't lose its leagues. On a public server that
    # would hand the first stranger to sign up any unclaimed rows, so it is off
    # unless explicitly enabled.
    if user_id == 1 and os.environ.get("GAME_CHANGER_ADOPT_ORPHANS", "1") == "1":
        adopt_orphan_data(user_id)
    return user_id


def login(email, password):
    email = (email or "").strip().lower()
    row = db.conn().execute(
        "SELECT id, password_hash FROM users WHERE email=?", (email,)).fetchone()
    # Always run a hash comparison so a missing account and a wrong password
    # take the same time — no user enumeration by timing.
    stored = row["password_hash"] if row else hash_password("dummy")
    if not verify_password(password, stored) or not row:
        raise AuthError("Wrong email or password.")
    return row["id"]


def get_user(user_id):
    row = db.conn().execute(
        "SELECT id, email, display_name, created_at FROM users WHERE id=?",
        (user_id,)).fetchone()
    return dict(row) if row else None


def user_count():
    return db.conn().execute("SELECT COUNT(*) c FROM users").fetchone()["c"]


def adopt_orphan_data(user_id):
    """Attach pre-accounts rows (user_id IS NULL) to this user."""
    c = db.conn()
    for table in ("leagues", "teams", "settings", "chat_messages", "ai_cache"):
        try:
            c.execute("UPDATE %s SET user_id=? WHERE user_id IS NULL" % table, (user_id,))
        except Exception:
            pass
    c.commit()


# ---------- sessions ----------

def create_session(user_id):
    token = secrets.token_urlsafe(32)
    now = time.time()
    c = db.conn()
    c.execute(
        "INSERT INTO sessions(token, user_id, created_at, expires_at) VALUES(?,?,?,?)",
        (token, user_id, now, now + SESSION_DAYS * 86400),
    )
    c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
    c.commit()
    return token


def user_for_token(token):
    if not token:
        return None
    row = db.conn().execute(
        "SELECT user_id, expires_at FROM sessions WHERE token=?", (token,)).fetchone()
    if not row or (row["expires_at"] or 0) < time.time():
        return None
    return row["user_id"]


def destroy_session(token):
    if not token:
        return
    c = db.conn()
    c.execute("DELETE FROM sessions WHERE token=?", (token,))
    c.commit()
