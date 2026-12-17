"""Small Fernet helper for AppConfig's secret fields (passwords, tokens, API keys).

Derives its key from Django's SECRET_KEY so no extra setting/key file is needed — adequate for
protecting these values at rest in the database; it does not protect against someone who already
has the Django SECRET_KEY (same trust boundary as the session/CSRF signing already relies on).
"""
import base64
import hashlib
import json

from cryptography.fernet import Fernet
from django.conf import settings


def _key():
    digest = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
    return base64.urlsafe_b64encode(digest)


def encrypt_secrets(values: dict) -> str:
    if not values:
        return ''
    return Fernet(_key()).encrypt(json.dumps(values).encode()).decode()


def decrypt_secrets(blob: str) -> dict:
    if not blob:
        return {}
    try:
        return json.loads(Fernet(_key()).decrypt(blob.encode()).decode())
    except Exception:  # noqa: BLE001 — corrupt/foreign blob: treat as empty rather than crash the page
        return {}
