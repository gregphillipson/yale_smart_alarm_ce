"""Per-person Home Assistant PINs for arming and disarming.

Yale's cloud API takes no code, so this check lives in Home Assistant only.
Each person gets their own PIN, so the panel can record who armed or
disarmed. PINs are stored as salted PBKDF2 hashes in the config entry's
options, never in plain text, and too many wrong entries lock the panel.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

from homeassistant.exceptions import ServiceValidationError

from .const import DOMAIN

CONF_PIN_USERS = "pin_users"  # list of {"name": str, "hash": "salt$hash"}
CONF_CODE_ARM_REQUIRED = "code_arm_required"

_ITERATIONS = 200_000
_MAX_FAILURES = 5
_FAILURE_WINDOW = 300  # seconds
_LOCKOUT = 300  # seconds

# Wrong-code timestamps per config entry, shared by all its areas.
_failures: dict[str, list[float]] = {}


def valid_pin(pin: str) -> bool:
    """Return if a PIN is 4 to 8 digits."""
    return pin.isdigit() and 4 <= len(pin) <= 8


def hash_code(code: str) -> str:
    """Return a salted hash of a PIN, as 'salt$hash' in hex."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", code.encode(), salt, _ITERATIONS)
    return f"{salt.hex()}${digest.hex()}"


def matches(code: str, stored: str) -> bool:
    """Return if a PIN matches a stored hash."""
    try:
        salt_hex, digest_hex = stored.split("$", 1)
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", code.encode(), salt, _ITERATIONS)
    return hmac.compare_digest(digest.hex(), digest_hex)


def pin_in_use(users: list[dict[str, Any]], code: str, skip: str | None = None) -> bool:
    """Return if another person already has this PIN (runs in an executor)."""
    return any(u["name"] != skip and matches(code, u["hash"]) for u in users)


def check_code(entry_id: str, users: list[dict[str, Any]], code: str | None) -> str:
    """Return the name of the person whose PIN this is, or raise.

    Raises if the PIN is missing or wrong, or the panel is locked out.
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
    for user in users:
        if matches(code, user["hash"]):
            _failures.pop(entry_id, None)
            return str(user["name"])
    recent.append(now)
    raise ServiceValidationError(
        translation_domain=DOMAIN, translation_key="invalid_panel_code",
    )
