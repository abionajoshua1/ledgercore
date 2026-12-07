import hashlib
import hmac
import time

from django.conf import settings


def verify_webhook_signature(
    *,
    payload: bytes,
    timestamp: str,
    signature: str,
) -> bool:
    signed_payload = timestamp.encode("utf-8") + b"." + payload

    expected_signature = hmac.new(
        key=settings.PROVIDER_WEBHOOK_SECRET.encode("utf-8"),
        msg=signed_payload,
        digestmod=hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(expected_signature, signature)

def is_timestamp_valid(timestamp: str, tolerance_seconds: int = 300) -> bool:
    try:
        request_time = int(timestamp)
    except (TypeError, ValueError):
        return False

    current_time = int(time.time())

    return abs(current_time - request_time) <= tolerance_seconds