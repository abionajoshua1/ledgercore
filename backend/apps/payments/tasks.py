
import random

from celery import shared_task
from django.db import InterfaceError, OperationalError, transaction
from django.utils import timezone


@transaction.atomic
def record_webhook_failure(*, event_id, task_name, error, attempts, exhausted):
    from apps.payments.models import (
        WebhookDeadLetter,
        WebhookEvent,
        WebhookEventStatus,
    )

    event = WebhookEvent.objects.select_for_update().get(
        pk=event_id
    )

    now = timezone.now()

    if event.first_failed_at is None:
        event.first_failed_at = now

    event.processing_attempts = attempts
    event.last_failed_at = now
    event.last_error = f"{type(error).__name__}: {error}"

    update_fields = [
        "processing_attempts",
        "first_failed_at",
        "last_failed_at",
        "last_error",
    ]

    if exhausted:
        event.status = WebhookEventStatus.FAILED
        update_fields.append("status")

    event.save(update_fields=update_fields)

    if exhausted:
        WebhookDeadLetter.objects.get_or_create(
            event=event,
            defaults={
                "task_name": task_name,
                "error": event.last_error,
                "attempts": attempts,
                "first_failed_at": event.first_failed_at,
                "last_failed_at": event.last_failed_at,
            },
        )


@shared_task(
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=5,
)
def process_webhook_event_task(self, event_id):
    from apps.payments.webhook_services import process_webhook_event

    try:
        process_webhook_event(event_id=event_id)

    except (OperationalError, InterfaceError) as exc:
        attempts = self.request.retries + 1
        exhausted = self.request.retries >= self.max_retries

        try:
            record_webhook_failure(
                event_id=event_id,
                task_name=self.name,
                error=exc,
                attempts=attempts,
                exhausted=exhausted,
            )
        except (OperationalError, InterfaceError):
            if exhausted:
                raise

        if exhausted:
            return

        max_delay = min(600, 2 ** attempts)
        countdown = random.uniform(0, max_delay)

        raise self.retry(
            exc=exc,
            countdown=countdown,
        )
