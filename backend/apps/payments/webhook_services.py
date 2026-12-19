
import json

from django.db import transaction
from django.utils import timezone

from apps.accounting.models import OperationType
from apps.payments.deposit_services import (
    confirm_deposit,
    confirm_late_deposit,
    fail_deposit,
)
from apps.payments.models import (
    Transaction,
    TransactionStatus,
    WebhookEvent,
    WebhookEventStatus,
)


def quarantine_webhook_event(*, event, transaction_record=None):
    event.status = WebhookEventStatus.QUARANTINED
    event.transaction = transaction_record
    event.processed_at = timezone.now()
    event.save(
        update_fields=[
            "status",
            "transaction",
            "processed_at",
        ]
    )
    return event


@transaction.atomic
def process_webhook_event(*, event_id):
    event = (
        WebhookEvent.objects
        .select_for_update()
        .get(pk=event_id)
    )

    if event.status in {
        WebhookEventStatus.PROCESSED,
        WebhookEventStatus.QUARANTINED,
    }:
        return event

    try:
        payload = json.loads(event.raw_payload)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return quarantine_webhook_event(event=event)

    if not isinstance(payload, dict):
        return quarantine_webhook_event(event=event)

    if payload.get("provider_reference") != event.provider_reference:
        return quarantine_webhook_event(event=event)

    event.status = WebhookEventStatus.PROCESSING
    event.save(update_fields=["status"])

    transaction_record = (
        Transaction.objects
        .select_for_update()
        .select_related("currency")
        .filter(provider_reference=event.provider_reference)
        .first()
    )

    if transaction_record is None:
        return quarantine_webhook_event(event=event)

    if (
        type(payload.get("amount")) is not int
        or payload["amount"] != transaction_record.amount
        or payload.get("currency")
        != transaction_record.currency.currency_code
    ):
        return quarantine_webhook_event(
            event=event,
            transaction_record=transaction_record,
        )

    outcome = payload.get("status")

    if outcome not in {"SUCCESS", "FAILED"}:
        return quarantine_webhook_event(
            event=event,
            transaction_record=transaction_record,
        )

    if transaction_record.type == OperationType.DEPOSIT:
        current_status = transaction_record.status

        if current_status == TransactionStatus.PENDING:
            if outcome == "SUCCESS":
                confirm_deposit(
                    transaction_id=transaction_record.id,
                )
            else:
                fail_deposit(
                    transaction_id=transaction_record.id,
                )

        elif (
            current_status == TransactionStatus.EXPIRED
            and outcome == "SUCCESS"
        ):
            confirm_late_deposit(
                transaction_id=transaction_record.id,
            )

        elif (
            current_status == TransactionStatus.COMPLETED
            and outcome == "SUCCESS"
        ):
            pass

        elif (
            current_status == TransactionStatus.FAILED
            and outcome == "FAILED"
        ):
            pass

        else:
            return quarantine_webhook_event(
                event=event,
                transaction_record=transaction_record,
            )

    else:
        return quarantine_webhook_event(
            event=event,
            transaction_record=transaction_record,
        )

    event.status = WebhookEventStatus.PROCESSED
    event.transaction = transaction_record
    event.processed_at = timezone.now()
    event.save(
        update_fields=[
            "status",
            "transaction",
            "processed_at",
        ]
    )

    return event
