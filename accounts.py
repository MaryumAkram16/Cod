"""Seller accounts: password hashing, sessions and login throttling."""
import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta, timezone

SESSION_DAYS = 14
MIN_PASSWORD = 10
MAX_FAILURES = 5
FAILURE_WINDOW = timedelta(minutes=15)
FMT = "%Y-%m-%d %H:%M:%S"
_N, _R, _P = 2 ** 14, 8, 1
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _utc(delta=timedelta()):
    return (datetime.now(timezone.utc) + delta).strftime(FMT)


def normalize_email(email):
    return str(email or "").strip().lower()


def hash_password(password):
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"scrypt${_N}${_R}${_P}${b64(salt)}${b64(digest)}"


def verify_password(password, stored):
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(base64.b64decode(digest)))
        return hmac.compare_digest(got, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


# A real hash to compare against when the email is unknown, so timing doesn't reveal which emails exist.
_DUMMY = hash_password(secrets.token_urlsafe(16))


def check_new_password(password):
    if len(password) < MIN_PASSWORD:
        raise ValueError(f"Use a password of at least {MIN_PASSWORD} characters.")


def create_seller(db, email, password):
    email = normalize_email(email)
    if not EMAIL.match(email):
        raise ValueError("Enter a valid email address.")
    check_new_password(password)
    if db.execute("SELECT 1 FROM sellers WHERE email = ?", (email,)).fetchone():
        raise ValueError(f"A seller with email {email} already exists.")
    return db.insert("INSERT INTO sellers (email, password_hash, created_at) VALUES (?, ?, ?)",
                     (email, hash_password(password), _utc()))


def set_password(db, email, password):
    check_new_password(password)
    cur = db.execute("UPDATE sellers SET password_hash = ? WHERE email = ?", (hash_password(password), normalize_email(email)))
    if not cur.rowcount:
        raise ValueError("No seller with that email.")
    seller = db.execute("SELECT id FROM sellers WHERE email = ?", (normalize_email(email),)).fetchone()
    db.execute("DELETE FROM sessions WHERE seller_id = ?", (seller["id"],))  # sign out everywhere


class TooManyAttempts(Exception):
    pass


SIGNUPS_PER_HOUR = 5


def register(db, email, password, client_ip):
    """Self-service sign-up. Returns the new seller id; raises ValueError or TooManyAttempts."""
    ip_hash = hashlib.sha256(f"cod-resolve-signup:{client_ip}".encode()).hexdigest()
    since = _utc(-timedelta(hours=1))
    db.execute("DELETE FROM signups WHERE at < ?", (since,))
    recent = db.execute("SELECT COUNT(*) AS n FROM signups WHERE ip_hash = ? AND at >= ?", (ip_hash, since)).fetchone()["n"]
    if recent >= SIGNUPS_PER_HOUR:
        raise TooManyAttempts()
    seller_id = create_seller(db, email, password)
    db.execute("INSERT INTO signups (ip_hash, at) VALUES (?, ?)", (ip_hash, _utc()))
    return seller_id


def authenticate(db, email, password):
    """Returns the seller id, or None. Raises TooManyAttempts after repeated failures."""
    email = normalize_email(email)
    since = _utc(-FAILURE_WINDOW)
    db.execute("DELETE FROM login_failures WHERE at < ?", (since,))
    fails = db.execute("SELECT COUNT(*) AS n FROM login_failures WHERE email = ? AND at >= ?", (email, since)).fetchone()["n"]
    if fails >= MAX_FAILURES:
        raise TooManyAttempts()
    row = db.execute("SELECT id, password_hash FROM sellers WHERE email = ?", (email,)).fetchone()
    if row and verify_password(password, row["password_hash"]):
        db.execute("DELETE FROM login_failures WHERE email = ?", (email,))
        return row["id"]
    if not row:
        verify_password(password, _DUMMY)
    db.execute("INSERT INTO login_failures (email, at) VALUES (?, ?)", (email, _utc()))
    return None


def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def start_session(db, seller_id):
    token = secrets.token_urlsafe(32)
    db.execute("DELETE FROM sessions WHERE expires_at < ?", (_utc(),))
    db.execute("INSERT INTO sessions (token_hash, seller_id, expires_at) VALUES (?, ?, ?)",
               (_token_hash(token), seller_id, _utc(timedelta(days=SESSION_DAYS))))
    return token


def session_seller(db, token):
    """Returns {'id', 'email'} for a valid session token, else None."""
    if not token:
        return None
    row = db.execute("""SELECT sellers.id, sellers.email FROM sessions JOIN sellers ON sellers.id = sessions.seller_id
                        WHERE token_hash = ? AND expires_at > ?""", (_token_hash(token), _utc())).fetchone()
    return {"id": row["id"], "email": row["email"]} if row else None


def end_session(db, token):
    if token:
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
