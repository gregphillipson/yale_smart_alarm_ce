"""Optional Home Assistant PIN for arming and disarming.

Yale's cloud API takes no code, so this check lives in Home Assistant only:
the PIN is stored as a salted PBKDF2 hash in the config entry's options,
never in plain text, and too many wrong entries lock the panel briefly.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time

from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN

CONF_CODE_HASH = "panel_code_hash"
CONF_CODE_ARM_REQUIRED = "code_arm_required"
CONF_NEW_CODE = "new_code"
CONF_REMOVE_CODE = "remove_code"

_ITERATIONS = 200_000
_MAX_FAILURES = 5
_FAILURE_WINDOW = 300  # seconds
_LOCKOUT = 300  # seconds

# Wrong-code timestamps per config entry, shared by all its areas.
_failures: dict[str, list[float]] = {}


def hash_code(code: str) -> str:
    """Return a salted hash of a PIN, as 'salt$hash' in hex."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", code.encode(), salt, _ITERATIONS)
    return f"{salt.hex()}${digest.hex()}"


def _matches(code: str, stored: str) -> bool:
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", code.encode(), salt, _ITERATIONS)
    return hmac.compare_digest(digest.hex(), digest_hex)


def check_code(entry_id: str, stored: str, code: str | None) -> None:
    """Raise if the PIN is missing, wrong, or the panel is locked out.

    Runs in an executor: the hash is deliberately slow.
    """
    now = time.monotonic()
    recent = [t for t in _failures.get(entry_id, []) if now - t < _FAILURE_WINDOW]
    _failures[entry_id] = recent
    if len(recent) >= _MAX_FAILURES and now - recent[-1] < _LOCKOUT:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="code_locked_out",
        )
    if not code:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="code_required",
        )
    if not _matches(code, stored):
        recent.append(now)
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="invalid_panel_code",
        )
    _failures.pop(entry_id, None)
