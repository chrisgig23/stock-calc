"""
two_factor.py
─────────────
Optional authenticator-app sign-in (TOTP, RFC 6238) plus one-time backup codes.

- The secret is stored encrypted (EncryptedText) and only while 2FA is on.
- A code is accepted for the current 30 s step and one step either side, and
  never twice: users.totp_last_step remembers the last accepted step.
- Backup codes are shown once; only their sha256 hashes are kept. Each works once.
"""
import hashlib
import io
import json
import secrets
import time
from datetime import datetime

import pyotp
import qrcode
import qrcode.image.svg

ISSUER = 'WealthTrack'
BACKUP_CODE_COUNT = 10
_BACKUP_ALPHABET = 'abcdefghjkmnpqrstuvwxyz23456789'   # no 0/o/1/l/i


def new_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, account_label: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=account_label, issuer_name=ISSUER)


def qr_svg(data: str) -> str:
    """Return an inline <svg> QR code (no image library needed)."""
    img = qrcode.make(data, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    svg = buf.getvalue().decode('utf-8')
    return svg[svg.find('<svg'):]   # drop the XML declaration


def format_secret(secret: str) -> str:
    """Group the manual-entry key in blocks of four for easier typing."""
    return ' '.join(secret[i:i + 4] for i in range(0, len(secret), 4))


def _clean(code: str) -> str:
    return ''.join(ch for ch in (code or '') if ch.isalnum()).lower()


def matching_step(secret: str, code: str, now: float | None = None):
    """Return the 30 s step a 6-digit code belongs to (±1 step), else None."""
    code = _clean(code)
    if not secret or len(code) != 6 or not code.isdigit():
        return None
    totp = pyotp.TOTP(secret)
    now = time.time() if now is None else now
    step = totp.timecode(datetime.fromtimestamp(now))
    for s in (step, step - 1, step + 1):
        if secrets.compare_digest(totp.generate_otp(s), code):
            return s
    return None


def verify_totp(user, code: str) -> bool:
    """Check an authenticator code for a user with 2FA on; blocks replay. Caller commits."""
    step = matching_step(user.totp_secret, code)
    if step is None:
        return False
    if user.totp_last_step is not None and step <= user.totp_last_step:
        return False
    user.totp_last_step = step
    return True


# ── Backup codes ───────────────────────────────────────────────────────────

def _hash_code(code: str) -> str:
    return hashlib.sha256(_clean(code).encode()).hexdigest()


def new_backup_codes(user) -> list[str]:
    """Create a fresh set (replacing any old ones). Returns the plain codes to show once."""
    codes = []
    for _ in range(BACKUP_CODE_COUNT):
        raw = ''.join(secrets.choice(_BACKUP_ALPHABET) for _ in range(10))
        codes.append(f'{raw[:5]}-{raw[5:]}')
    user.totp_backup_codes = json.dumps([_hash_code(c) for c in codes])
    return codes


def backup_codes_left(user) -> int:
    try:
        return len(json.loads(user.totp_backup_codes or '[]'))
    except ValueError:
        return 0


def use_backup_code(user, code: str) -> bool:
    """Consume a backup code if it matches. Caller commits."""
    if len(_clean(code)) != 10:
        return False
    try:
        hashes = json.loads(user.totp_backup_codes or '[]')
    except ValueError:
        return False
    h = _hash_code(code)
    for stored in hashes:
        if secrets.compare_digest(stored, h):
            hashes.remove(stored)
            user.totp_backup_codes = json.dumps(hashes)
            return True
    return False


def verify_any(user, code: str) -> str | None:
    """Accept an authenticator code or a backup code. Returns 'totp', 'backup' or None."""
    if verify_totp(user, code):
        return 'totp'
    if use_backup_code(user, code):
        return 'backup'
    return None


# ── Turning it on and off ──────────────────────────────────────────────────

def enable(user, secret: str, step: int) -> list[str]:
    user.totp_secret = secret
    user.totp_enabled = True
    user.totp_last_step = step
    user.totp_enabled_at = datetime.utcnow()
    return new_backup_codes(user)


def disable(user):
    user.totp_secret = None
    user.totp_enabled = False
    user.totp_last_step = None
    user.totp_backup_codes = None
    user.totp_enabled_at = None
