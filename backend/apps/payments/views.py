
import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.payments.models import WebhookEvent
from apps.payments.tasks import process_webhook_event_task
from apps.payments.webhook_security import (
    is_timestamp_valid,
    verify_webhook_signature,
)

logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def provider_webhook(request):
    timestamp = request.headers.get("X-Provider-Timestamp")
    signature = request.headers.get("X-Provider-Signature")
    event_id = request.headers.get("X-Provider-Event-ID")

    if not timestamp or not signature or not event_id:
        return JsonResponse(
            {"error": "Missing required webhook headers."},
            status=400,
        )

    if len(event_id) > 100:
        return JsonResponse(
            {"error": "Invalid provider event ID."},
            status=400,
        )

    if not is_timestamp_valid(timestamp):
        return JsonResponse(
            {"error": "Webhook timestamp is invalid or expired."},
            status=400,
        )

    payload = request.body

    if not verify_webhook_signature(
        payload=payload,
        timestamp=timestamp,
        signature=signature,
    ):
        return JsonResponse(
            {"error": "Invalid webhook signature."},
            status=401,
        )

    try:
        data = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {"error": "Invalid JSON payload."},
            status=400,
        )

    if not isinstance(data, dict):
        return JsonResponse(
            {"error": "Webhook payload must be a JSON object."},
            status=400,
        )

    provider_reference = data.get("provider_reference")
    status = data.get("status")
    amount = data.get("amount")
    currency = data.get("currency")

    if (
        not isinstance(provider_reference, str)
        or not provider_reference
        or len(provider_reference) > 100
        or not isinstance(status, str)
        or status not in {"SUCCESS", "FAILED"}
        or isinstance(amount, bool)
        or not isinstance(amount, int)
        or amount <= 0
        or not isinstance(currency, str)
        or len(currency) != 3
        or not currency.isalpha()
    ):
        return JsonResponse(
            {"error": "Invalid webhook payload fields."},
            status=400,
        )

    try:
        with transaction.atomic():
            event = WebhookEvent.objects.create(
                provider_event_id=event_id,
                provider_reference=provider_reference,
                raw_payload=payload,
            )

            transaction.on_commit(
                lambda: process_webhook_event_task.delay(str(event.id))
            )

    except IntegrityError:
        if WebhookEvent.objects.filter(
            provider_event_id=event_id
        ).exists():
            return JsonResponse(
                {"message": "Webhook event already received."},
                status=200,
            )

        raise
        
    return JsonResponse(
    {"message": "Webhook event received."},
    status=200,
)