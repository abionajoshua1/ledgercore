
import uuid
from datetime import timedelta
from functools import partial

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.outbox.models import OutboxEvent

BATCH_SIZE = 100
PROCESSING_LEASE_DURATION = timedelta(minutes=5)


def dispatch_outbox_event(event_id):
    from apps.outbox.tasks import process_outbox_event

    process_outbox_event.delay(event_id)


def _dispatch_and_mark_published(event_id):
    # Dispatch first. If the broker raises an exception,
    # published_at remains NULL and the event can be retried.
    dispatch_outbox_event(event_id)

    OutboxEvent.objects.filter(
        pk=event_id,
        published_at__isnull=True,
    ).update(published_at=timezone.now())


def create_outbox_event(*, event_type, payload):
    return OutboxEvent.objects.create(
        event_type=event_type,
        payload=payload,
    )


def publish_pending_events():
    published_count = 0

    with transaction.atomic():
        events = list(
            OutboxEvent.objects
            .select_for_update(skip_locked=True)
            .filter(published_at__isnull=True)
            .order_by("id")[:BATCH_SIZE]
        )

        for event in events:
            transaction.on_commit(
                partial(_dispatch_and_mark_published, event.id)
            )

            published_count += 1

    return published_count


def claim_outbox_event(*, event_id):
    now = timezone.now()
    stale_cutoff = now - PROCESSING_LEASE_DURATION
    processing_token = uuid.uuid4()

    claimed = OutboxEvent.objects.filter(
        pk=event_id,
        processed_at__isnull=True,
        dead_lettered_at__isnull=True,
    ).filter(
        Q(processing_started_at__isnull=True)
        | Q(processing_started_at__lt=stale_cutoff)
    ).update(
        processing_started_at=now,
        processing_token=processing_token,
        attempts=F("attempts") + 1,
    )

    if claimed != 1:
        return None

    return processing_token


def complete_outbox_event(*, event_id, processing_token):
    updated = OutboxEvent.objects.filter(
        pk=event_id,
        processing_token=processing_token,
        processed_at__isnull=True,
        dead_lettered_at__isnull=True,
    ).update(
        processed_at=timezone.now(),
        processing_started_at=None,
        processing_token=None,
        last_error="",
    )

    return updated == 1


def release_outbox_event(*, event_id, processing_token, error):
    updated = OutboxEvent.objects.filter(
        pk=event_id,
        processing_token=processing_token,
        processed_at__isnull=True,
        dead_lettered_at__isnull=True,
    ).update(
        processing_started_at=None,
        processing_token=None,
        last_error=str(error),
    )

    return updated == 1

