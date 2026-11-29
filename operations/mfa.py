"""RFC 6238 TOTP, implemented on the standard library.

No third-party dependency: TOTP is a HMAC-SHA1 of a time counter, which `hmac`
and `struct` cover completely. Keeping it in-repo means the one security-
sensitive primitive here has no supply-chain surface of its own and can be read
end to end.

Verification allows one step of clock drift either way (±30s), which is the
usual accommodation for a phone whose clock is slightly off. A matched step is
returned so callers can refuse reuse of the same counter.
"""

import base64
import hmac
import secrets
import struct
import time
from hashlib import sha1, sha256
from urllib.parse import quote

TOTP_STEP_SECONDS = 30
TOTP_DIGITS = 6
TOTP_DRIFT_STEPS = 1
SECRET_BYTES = 20  # 160-bit, the RFC 6238 recommendation for SHA-1
RECOVERY_CODE_COUNT = 10


def generate_secret():
    """A base32 secret, the format authenticator apps expect."""
    return base64.b32encode(secrets.token_bytes(SECRET_BYTES)).decode("ascii").rstrip("=")


def _hotp(secret_b32, counter):
    padding = "=" * ((8 - len(secret_b32) % 8) % 8)
    key = base64.b32decode(secret_b32.upper() + padding)
    digest = hmac.new(key, struct.pack(">Q", counter), sha1).digest()
    offset = digest[-1] & 0x0F
    truncated = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{truncated % (10 ** TOTP_DIGITS):0{TOTP_DIGITS}d}"


def verify(secret, token, *, at=None, drift=TOTP_DRIFT_STEPS, min_counter=None):
    """Return the matched counter on success, or ``None``.

    ``min_counter`` rejects reuse of a code already accepted (including other
    steps in the drift window that are not strictly newer).
    """
    if not secret or not token:
        return None
    token = token.strip().replace(" ", "")
    if not token.isdigit() or len(token) != TOTP_DIGITS:
        return None
    counter = int((time.time() if at is None else at) // TOTP_STEP_SECONDS)
    for step in range(-drift, drift + 1):
        candidate = counter + step
        if min_counter is not None and candidate <= min_counter:
            continue
        if hmac.compare_digest(_hotp(secret, candidate), token):
            return candidate
    return None


def provisioning_uri(secret, username, issuer="PulseRoom"):
    """The otpauth:// URI an authenticator app imports (usually via QR)."""
    label = quote(f"{issuer}:{username}", safe="")
    return (
        f"otpauth://totp/{label}?secret={secret}"
        f"&issuer={quote(issuer, safe='')}&digits={TOTP_DIGITS}&period={TOTP_STEP_SECONDS}"
    )


# --- recovery codes -----------------------------------------------------------


def generate_recovery_codes(count=RECOVERY_CODE_COUNT):
    """Human-transcribable single-use codes, returned in plaintext once."""
    return [f"{secrets.token_hex(2)}-{secrets.token_hex(2)}-{secrets.token_hex(2)}" for _ in range(count)]


def hash_recovery_code(code):
    # Normalised so "AB-CD-EF" and "abcdef" hash alike.
    normalized = code.strip().lower().replace("-", "").replace(" ", "")
    return sha256(normalized.encode("ascii")).hexdigest()
