
import uuid

from django.db import models
from django.db.models import F, Q

from apps.accounting.models import Currency, OperationType
from apps.wallets.models import Wallet


class TransactionStatus(models.TextChoices):
    PENDING = "PENDING", "Pending"
    PROCESSING = "PROCESSING", "Processing"
    COMPLETED = "COMPLETED", "Completed"
    FAILED = "FAILED", "Failed"
    UNKNOWN = "UNKNOWN", "Unknown"
    EXPIRED = "EXPIRED", "Expired"
    REVERSED = "REVERSED", "Reversed"


class Transaction(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    reference = models.CharField(
        max_length=50,
        unique=True,
    )
    type = models.CharField(
        max_length=20,
        choices=OperationType.choices,
    )
    status = models.CharField(
        max_length=12,
        choices=TransactionStatus.choices,
        default=TransactionStatus.PENDING,
    )
    amount = models.PositiveBigIntegerField()
    currency = models.ForeignKey(
        Currency,
        on_delete=models.PROTECT,
        related_name="transactions",
    )
    source_wallet = models.ForeignKey(
        Wallet,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="outgoing_transactions",
    )
    destination_wallet = models.ForeignKey(
        Wallet,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="incoming_transactions",
    )
    provider_reference = models.CharField(
        max_length=100,
        unique=True,
        null=True,
        blank=True,
    )
    
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.reference

    class Meta:
        constraints = [  # noqa: RUF012
            models.CheckConstraint(
                condition=Q(amount__gt=0),
                name="transaction_amount_greater_than_zero",
            ),
            models.CheckConstraint(
                condition=Q(status__in=TransactionStatus.values),
                name="transaction_valid_status",
            ),
            models.CheckConstraint(
                condition=(
                    ~Q(type=OperationType.TRANSFER)
                    | (
                        Q(source_wallet__isnull=False)
                        & Q(destination_wallet__isnull=False)
                        & ~Q(source_wallet=F("destination_wallet"))
                    )
                ),
                name="transaction_transfer_wallets_valid",
            ),
            models.CheckConstraint(
                condition=Q(type__in=OperationType.values),
                name="transaction_valid_type",
            ),
        ]


class WebhookEventStatus(models.TextChoices):
    RECEIVED = "RECEIVED", "Received"
    PROCESSING = "PROCESSING", "Processing"
    PROCESSED = "PROCESSED", "Processed"
    QUARANTINED = "QUARANTINED", "Quarantined"
    FAILED = "FAILED", "Failed"


class WebhookEvent(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    provider_event_id = models.CharField(
        max_length=100,
        unique=True,
    )
    provider_reference = models.CharField(
        max_length=100,
        db_index=True,
    )
    raw_payload = models.BinaryField()
    status = models.CharField(
        max_length=12,
        choices=WebhookEventStatus.choices,
        default=WebhookEventStatus.RECEIVED,
    )
    transaction = models.ForeignKey(
        Transaction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="webhook_events",
    )
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(
        null=True,
        blank=True,
    )
    processing_attempts = models.PositiveIntegerField(default=0)
    first_failed_at = models.DateTimeField(null=True, blank=True)
    last_failed_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")

    def __str__(self):
        return self.provider_event_id

    class Meta:
        indexes = [  # noqa: RUF012
            models.Index(
                fields=["status", "received_at"],
                name="webhook_status_received_idx",
            ),
        ]
        constraints = [  # noqa: RUF012
            models.CheckConstraint(
                condition=models.Q(status__in=WebhookEventStatus.values),
                name="webhook_event_valid_status",
            ),
        ]

class WebhookDeadLetter(models.Model):
    event = models.OneToOneField(
        WebhookEvent,
        on_delete=models.PROTECT,
        related_name="dead_letter",
    )
    task_name = models.CharField(max_length=255)
    error = models.TextField()
    attempts = models.PositiveIntegerField()
    first_failed_at = models.DateTimeField()
    last_failed_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "webhook_dead_letter_jobs"

class ProviderAttemptStatus(models.TextChoices):
    STARTED = "STARTED", "Started"
    SUCCEEDED = "SUCCEEDED", "Succeeded"
    FAILED = "FAILED", "Failed"
    UNKNOWN = "UNKNOWN", "Unknown"


class ProviderAttempt(models.Model):
    id = models.UUIDField(
        primary_key=True,
        default=uuid.uuid4,
        editable=False,
    )
    transaction = models.ForeignKey(
        Transaction,
        on_delete=models.PROTECT,
        related_name="provider_attempts",
    )
    attempt_number = models.PositiveIntegerField()
    status = models.CharField(
        max_length=10,
        choices=ProviderAttemptStatus.choices,
        default=ProviderAttemptStatus.STARTED,
    )
    http_status_code = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
    )
    error_message = models.TextField(
        blank=True,
        default="",
    )
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
    )

    def __str__(self):
        return (
            f"{self.transaction.reference} "
            f"- Attempt {self.attempt_number}"
        )

    class Meta:
        constraints = [  # noqa: RUF012
            models.UniqueConstraint(
                fields=["transaction", "attempt_number"],
                name="unique_transaction_provider_attempt",
            ),
            models.CheckConstraint(
                condition=models.Q(attempt_number__gt=0),
                name="provider_attempt_number_positive",
            ),
            models.CheckConstraint(
                condition=models.Q(
                    status__in=ProviderAttemptStatus.values
                ),
                name="provider_attempt_valid_status",
            ),
        ]
        indexes = [  # noqa: RUF012
            models.Index(
                fields=["transaction", "status"],
                name="provider_attempt_status_idx",
            ),
        ]
