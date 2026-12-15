from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from apps.accounting.models import OperationType
from apps.payments.models import (
    ProviderAttempt,
    ProviderAttemptStatus,
    Transaction,
    TransactionStatus,
)


class ProviderAttemptError(Exception):
    pass


class InvalidProviderAttemptError(ProviderAttemptError):
    pass


@transaction.atomic
def create_provider_attempt(*, transaction_id):
    withdrawal = (
        Transaction.objects
        .select_for_update()
        .get(pk=transaction_id)
    )

    if withdrawal.type != OperationType.WITHDRAWAL:
        raise InvalidProviderAttemptError(
            "Provider attempts are only valid for withdrawals."
        )

    if withdrawal.status not in {
        TransactionStatus.PENDING,
        TransactionStatus.PROCESSING,
    }:
        raise InvalidProviderAttemptError(
            f"Cannot create a provider attempt for "
            f"withdrawal status {withdrawal.status}."
        )

    last_attempt_number = (
        ProviderAttempt.objects
        .filter(transaction=withdrawal)
        .aggregate(max_number=Max("attempt_number"))
        ["max_number"]
    )

    next_attempt_number = (last_attempt_number or 0) + 1

    return ProviderAttempt.objects.create(
        transaction=withdrawal,
        attempt_number=next_attempt_number,
        status=ProviderAttemptStatus.STARTED,
    )

@transaction.atomic
def complete_provider_attempt(
    *,
    attempt_id,
    status,
    http_status_code=None,
    error_message="",
):
    attempt = (
        ProviderAttempt.objects
        .select_for_update()
        .get(pk=attempt_id)
    )

    if attempt.status != ProviderAttemptStatus.STARTED:
        raise InvalidProviderAttemptError(
            "Only started provider attempts can be completed."
        )

    if status not in {
        ProviderAttemptStatus.SUCCEEDED,
        ProviderAttemptStatus.FAILED,
        ProviderAttemptStatus.UNKNOWN,
    }:
        raise InvalidProviderAttemptError(
            "Invalid provider attempt outcome."
        )

    attempt.status = status
    attempt.http_status_code = http_status_code
    attempt.error_message = error_message
    attempt.completed_at = timezone.now()

    attempt.save(
        update_fields=[
            "status",
            "http_status_code",
            "error_message",
            "completed_at",
        ]
    )

    return attempt

@transaction.atomic
def resolve_provider_attempt(
    *,
    attempt_id,
    status,
    http_status_code=None,
):
    attempt = (
        ProviderAttempt.objects
        .select_for_update()
        .get(pk=attempt_id)
    )

    if attempt.status != ProviderAttemptStatus.UNKNOWN:
        raise InvalidProviderAttemptError(
            "Only unknown provider attempts can be resolved."
        )

    if status not in {
        ProviderAttemptStatus.SUCCEEDED,
        ProviderAttemptStatus.FAILED,
    }:
        raise InvalidProviderAttemptError(
            "A provider attempt can only be resolved as succeeded or failed."
        )

    attempt.status = status
    attempt.http_status_code = http_status_code
    attempt.error_message = ""
    attempt.completed_at = timezone.now()

    attempt.save(
        update_fields=[
            "status",
            "http_status_code",
            "error_message",
            "completed_at",
        ]
    )

    return attempt