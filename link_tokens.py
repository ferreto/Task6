"""Opaque shareable-link tokens for Task 6.

The token is a keyed HMAC-SHA256 of the internal company id:

    token = HMAC-SHA256(key = VIDEO_LINK_SECRET, message = str(company_id))

Only the hex digest is ever exposed in a URL, so the sequential database id
cannot be read out of the link or recomputed without the server-side secret.
"""

import hashlib
import hmac
import os

SECRET_ENV = "VIDEO_LINK_SECRET"
MISSING_SECRET_MESSAGE = (
    f"{SECRET_ENV} is not set; configure it in the environment or .env"
)


class MissingSecretError(RuntimeError):
    """Raised when VIDEO_LINK_SECRET is not configured."""


def get_link_secret(secret=None):
    """Return the HMAC key from the argument or the environment."""
    value = secret if secret is not None else os.environ.get(SECRET_ENV, "")
    if not value:
        raise MissingSecretError(MISSING_SECRET_MESSAGE)
    return value


def generate_link_token(company_id, secret=None):
    """Return the 64-char hex HMAC-SHA256 token for a company id."""
    key = get_link_secret(secret).encode("utf-8")
    message = str(int(company_id)).encode("utf-8")
    return hmac.new(key, message, hashlib.sha256).hexdigest()
