from apps.accounting.models import OperationType
from django.db import transaction
from django.db.models import Max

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
        TransactionStatus.UNKNOWN,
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
