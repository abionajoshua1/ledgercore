
import random
import uuid
from datetime import timedelta
from functools import partial
from typing import Any

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.outbox.models import OutboxEvent, DeadLetterJob


BATCH_SIZE = 100
PROCESSING_LEASE_DURATION = timedelta(minutes=5)

MAX_PROCESSING_ATTEMPTS = 5
BASE_RETRY_DELAY = 30
MAX_RETRY_DELAY = 3600



def dispatch_outbox_event(event_id):
    from apps.outbox.models import OutboxEvent
    from apps.outbox.tasks import process_outbox_event

    event = OutboxEvent.objects.only("event_type").get(pk=event_id)

    queue_by_event_type = {
        "payout_requested": "payouts",
        "transfer_posted": "notifications",
    }

    queue = queue_by_event_type.get(event.event_type)

    if queue is None:
        raise ValueError(
            f"Unsupported outbox event type: {event.event_type}"
        )

    process_outbox_event.apply_async(
        args=[event_id],
        queue=queue,
    )



def _dispatch_outbox_event(event_id):
    # Dispatch first. Only record the dispatch if the broker accepts it
    # and a worker has not already claimed the event.
    dispatch_outbox_event(event_id)

    OutboxEvent.objects.filter(
        pk=event_id,
        published_at__isnull=True,
        processing_started_at__isnull=True,
        processed_at__isnull=True,
        dead_lettered_at__isnull=True,
    ).update(published_at=timezone.now())


def create_outbox_event(*, event_type, payload):
    return OutboxEvent.objects.create(
        event_type=event_type,
        payload=payload,
    )


def claim_outbox_event(*, event_id):
    now = timezone.now()
    stale_cutoff = now - PROCESSING_LEASE_DURATION
    processing_token = uuid.uuid4()

    claimed = OutboxEvent.objects.filter(
        pk=event_id,
        processed_at__isnull=True,
        dead_lettered_at__isnull=True,
    ).filter(
        Q(next_attempt_at__isnull=True)
        | Q(next_attempt_at__lte=now)
    ).filter(
        Q(processing_started_at__isnull=True)
        | Q(processing_started_at__lt=stale_cutoff)
    ).update(
        published_at=None,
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


def dead_letter_outbox_event(
    *,
    event_id,
    processing_token,
    error,
):
    now = timezone.now()

    with transaction.atomic():
        event = OutboxEvent.objects.select_for_update().filter(
            pk=event_id,
            processing_token=processing_token,
            processed_at__isnull=True,
            dead_lettered_at__isnull=True,
        ).first()

        if event is None:
            return False

        first_failed_at = event.first_failed_at or now

        DeadLetterJob.objects.create(
            event=event,
            task_name="apps.outbox.tasks.process_outbox_event",
            error=str(error),
            attempts=event.attempts,
            first_failed_at=first_failed_at,
            last_failed_at=now,
        )

        event.first_failed_at = first_failed_at
        event.last_failed_at = now
        event.last_error = str(error)
        event.dead_lettered_at = now
        event.processing_started_at = None
        event.processing_token = None
        event.next_attempt_at = None

        event.save(update_fields=[
            "first_failed_at",
            "last_failed_at",
            "last_error",
            "dead_lettered_at",
            "processing_started_at",
            "processing_token",
            "next_attempt_at",
        ])

        return True


def schedule_outbox_retry(*, event_id, processing_token, error):
    now = timezone.now()

    with transaction.atomic():
        event = OutboxEvent.objects.select_for_update().filter(
            pk=event_id,
            processing_token=processing_token,
            processed_at__isnull=True,
            dead_lettered_at__isnull=True,
        ).first()

        if event is None:
            return False

        if event.first_failed_at is None:
            event.first_failed_at = now

        if event.attempts >= MAX_PROCESSING_ATTEMPTS:
            DeadLetterJob.objects.create(
                event=event,
                task_name="apps.outbox.tasks.process_outbox_event",
                error=str(error),
                attempts=event.attempts,
                first_failed_at=event.first_failed_at or now,
                last_failed_at=now,
            )

            event.dead_lettered_at = now
            event.last_error = str(error)
            event.last_failed_at = now
            event.processing_started_at = None
            event.processing_token = None
            event.next_attempt_at = None

            event.save(update_fields=[
                "dead_lettered_at",
                "last_error",
                "last_failed_at",
                "processing_started_at",
                "processing_token",
                "next_attempt_at",
                "first_failed_at",
            ])

            return True

        retry_number = event.attempts

        exponential_delay = min(
            BASE_RETRY_DELAY * (2 ** (retry_number - 1)),
            MAX_RETRY_DELAY,
        )

        jitter = random.uniform(0, exponential_delay * 0.2)
        retry_delay = exponential_delay + jitter

        event.last_error = str(error)
        event.last_failed_at = now
        event.next_attempt_at = now + timedelta(seconds=retry_delay)
        event.published_at = None
        event.processing_started_at = None
        event.processing_token = None

        event.save(update_fields=[
            "last_error",
            "last_failed_at",
            "next_attempt_at",
            "published_at",
            "processing_started_at",
            "processing_token",
            "first_failed_at",
        ])

        return True



def publish_pending_events():
    published_count = 0
    now = timezone.now()
    stale_cutoff = now - PROCESSING_LEASE_DURATION

    with transaction.atomic():
        events = list(
            OutboxEvent.objects
            .select_for_update(skip_locked=True)
            .filter(
                processed_at__isnull=True,
                dead_lettered_at__isnull=True,
            )
            .filter(
                Q(next_attempt_at__isnull=True)
                | Q(next_attempt_at__lte=now)
            )
            .filter(
                Q(
                    published_at__isnull=True,
                    processing_started_at__isnull=True,
                )
                | Q(
                    published_at__lte=stale_cutoff,
                    processing_started_at__isnull=True,
                )
                | Q(
                    processing_started_at__lt=stale_cutoff,
                )
            )
            .order_by("id")[:BATCH_SIZE]
        )

        for event in events:
            if (
                event.processing_started_at is not None
                and event.processing_started_at < stale_cutoff
            ):
                OutboxEvent.objects.filter(
                    pk=event.id,
                    processing_started_at__lt=stale_cutoff,
                ).update(
                    processing_started_at=None,
                    processing_token=None,
                    published_at=None,
                )

            transaction.on_commit(
                partial(_dispatch_outbox_event, event.id)
            )
            published_count += 1

    return published_count
