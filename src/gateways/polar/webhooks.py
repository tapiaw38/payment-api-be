import base64
import hashlib
import hmac
import time


def verify_signature(secret: str, event_id: str, timestamp: str, signature: str, body: bytes, now=None) -> bool:
    if not secret or not event_id or not timestamp or not signature:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    if abs((now or time.time()) - sent_at) > 300:
        return False
    # New Polar secrets use Standard Webhooks: decode the base64 material after
    # `whsec_`. Endpoints created before 2026-09-08 use Polar's legacy key, the
    # UTF-8 bytes of the entire `whsec_...` secret. Accept both documented forms.
    keys = [secret.encode()]
    if secret.startswith("whsec_"):
        try:
            keys.insert(0, base64.b64decode(secret[6:], validate=True))
        except ValueError:
            return False
    signed = f"{event_id}.{timestamp}.".encode() + body
    versions = [part.strip()[3:] for part in signature.split() if part.strip().startswith("v1,")]
    return any(
        hmac.compare_digest(base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode(), value)
        for key in keys for value in versions
    )
