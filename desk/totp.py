"""Time-based one-time codes (RFC 6238), the kind authenticator apps show."""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode()


def code_at(secret, step):
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 15
    return f"{(struct.unpack('>I', digest[offset:offset + 4])[0] & 0x7FFFFFFF) % 1_000_000:06d}"


def check(user, code):
    """True once per code; allows the phone's clock to be 30 seconds off."""
    now = int(time.time()) // 30
    for step in (now - 1, now, now + 1):
        if step > user.totp_last_step and hmac.compare_digest(code_at(user.totp_secret, step), code.strip().replace(" ", "")):
            # The filter makes two simultaneous sign-ins with one code impossible.
            rows = type(user).objects.filter(pk=user.pk, totp_last_step__lt=step).update(totp_last_step=step)
            return bool(rows)
    return False


def uri(user):
    return f"otpauth://totp/GL%20Desk:{quote(user.username)}?secret={user.totp_secret}&issuer=GL%20Desk"
