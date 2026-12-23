import uuid

from django.db import models
from django.db.models import Q


class OutboxEvent(models.Model):
    event_type = models.TextField()
    payload = models.JSONField()

    # Dispatch tracking
    published_at = models.DateTimeField(null=True, blank=True)

    # Processing tracking
    attempts = models.PositiveIntegerField(default=0)
    first_failed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    last_failed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    next_attempt_at = models.DateTimeField(
        null=True,
        blank=True,
    )
    processing_started_at = models.DateTimeField(null=True, blank=True)
    processing_token = models.UUIDField(null=True, blank=True, editable=False)
    processed_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    dead_lettered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["id"],
                name="outbox_unpublished_idx",
                condition=Q(published_at__isnull=True),
            ),
        ]


class DeadLetterJob(models.Model):
    event = models.OneToOneField(
        OutboxEvent,
        on_delete=models.PROTECT,
        related_name="dead_letter_job",
    )
    task_name = models.CharField(max_length=255)
    error = models.TextField()
    attempts = models.PositiveIntegerField()
    first_failed_at = models.DateTimeField()
    last_failed_at = models.DateTimeField()
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "dead_letter_jobs"
