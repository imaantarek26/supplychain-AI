"""Password hashing, signed login tokens and webhook signatures (standard library only)."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time

SECRET = (os.getenv("SECRET_KEY") or secrets.token_hex(32)).encode()
ROLES = {"viewer": 1, "approver": 2, "admin": 3}
TOKEN_HOURS = 8


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return f"{salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    salt, digest = stored.split("$")
    got = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 200_000)
    return hmac.compare_digest(got.hex(), digest)


def _sign(data: bytes) -> str:
    return hmac.new(SECRET, data, hashlib.sha256).hexdigest()


def make_token(username: str) -> str:
    data = base64.urlsafe_b64encode(json.dumps(
        {"u": username, "exp": time.time() + TOKEN_HOURS * 3600}).encode())
    return f"{data.decode()}.{_sign(data)}"


def read_token(token: str) -> str | None:
    try:
        data, sig = token.split(".")
        if not hmac.compare_digest(sig.encode(), _sign(data.encode()).encode()):
            return None
        claims = json.loads(base64.urlsafe_b64decode(data))
        return claims["u"] if claims["exp"] > time.time() else None
    except (ValueError, KeyError):
        return None


def valid_webhook(secret: str, body: bytes, timestamp: str, signature: str) -> bool:
    """Signature = HMAC-SHA256(secret, timestamp + "." + body). Five minute window."""
    try:
        if abs(time.time() - float(timestamp)) > 300:
            return False
    except ValueError:
        return False
    good = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(good.encode(), signature.encode())
