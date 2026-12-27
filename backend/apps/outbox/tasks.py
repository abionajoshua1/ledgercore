
import logging

from celery import shared_task

from apps.outbox.models import OutboxEvent
from apps.outbox.services import (
    claim_outbox_event,
    complete_outbox_event,
    schedule_outbox_retry,
)

logger = logging.getLogger(__name__)




@shared_task(
    acks_late=True,
    reject_on_worker_lost=True,
)
def process_outbox_event(event_id):
    processing_token = claim_outbox_event(event_id=event_id)

    if processing_token is None:
        logger.info(
            "Outbox event could not be claimed",
            extra={"event_id": event_id},
        )
        return

    event = OutboxEvent.objects.get(pk=event_id)

    logger.info(
        "Outbox event received",
        extra={
            "event_id": event.id,
            "event_type": event.event_type,
        },
    )
    
    try:
        if event.event_type == "payout_requested":
            from apps.payments.payout_services import process_payout

            process_payout(
                transaction_id=event.payload["transaction_id"],
            )
        else:
            raise ValueError(
                f"Unsupported outbox event type: {event.event_type}"
            )

        complete_outbox_event(
            event_id=event.id,
            processing_token=processing_token,
        )
    except Exception as exc:
        schedule_outbox_retry(
            event_id=event.id,
            processing_token=processing_token,
            error=exc,
        )
        logger.exception(
            "Outbox event processing failed",
            extra={"event_id": event.id},
        )
        raise
    
@shared_task
def publish_outbox_events():
    from apps.outbox.services import publish_pending_events

    return publish_pending_events()
