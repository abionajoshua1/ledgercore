
from django.db import transaction

from apps.accounting.models import OperationType
from apps.payments.models import (
    ProviderAttemptStatus,
    Transaction,
    TransactionStatus,
)
from apps.payments.provider_attempt_services import (
    complete_provider_attempt,
    create_provider_attempt,
)
from apps.payments.providers import (
    ProviderGatewayTimeoutError,
    ProviderRejectedError,
    ProviderRetryableError,
    ProviderStatus,
    initiate_payout,
)
from apps.payments.transaction_services import (
    transition_transaction,
)
from apps.payments.withdrawal_services import (
    complete_withdrawal,
    fail_withdrawal,
)


def _prepare_payout(*, transaction_id):
    with transaction.atomic():
        withdrawal = (
            Transaction.objects
            .select_for_update()
            .get(pk=transaction_id)
        )

        if withdrawal.type != OperationType.WITHDRAWAL:
            raise ValueError(
                "Only withdrawal transactions can be processed as payouts."
            )

        if withdrawal.status != TransactionStatus.PENDING:
            raise ValueError(
                f"Cannot initiate payout from status {withdrawal.status}."
            )

        withdrawal = transition_transaction(
            transaction_id=withdrawal.id,
            expected_status=TransactionStatus.PENDING,
            new_status=TransactionStatus.PROCESSING,
        )

        attempt = create_provider_attempt(
            transaction_id=withdrawal.id,
        )

        return withdrawal, attempt


def process_payout(*, transaction_id):
    withdrawal, attempt = _prepare_payout(
        transaction_id=transaction_id,
    )

    active_attempt = attempt

    try:
        provider_result = initiate_payout(
            provider_reference=withdrawal.provider_reference,
            amount=withdrawal.amount,
            currency=withdrawal.currency.currency_code,
        )

    except ProviderRejectedError as exc:
        with transaction.atomic():
            complete_provider_attempt(
                attempt_id=active_attempt.id,
                status=ProviderAttemptStatus.FAILED,
                error_message=str(exc),
            )

            return fail_withdrawal(
                transaction_id=withdrawal.id,
            )

    except ProviderRetryableError as exc:
        with transaction.atomic():
            complete_provider_attempt(
                attempt_id=active_attempt.id,
                status=ProviderAttemptStatus.FAILED,
                error_message=str(exc),
            )

            active_attempt = create_provider_attempt(
                transaction_id=withdrawal.id,
            )

        try:
            provider_result = initiate_payout(
                provider_reference=withdrawal.provider_reference,
                amount=withdrawal.amount,
                currency=withdrawal.currency.currency_code,
            )

        except ProviderGatewayTimeoutError as retry_exc:
            with transaction.atomic():
                complete_provider_attempt(
                    attempt_id=active_attempt.id,
                    status=ProviderAttemptStatus.UNKNOWN,
                    error_message=str(retry_exc),
                )

                return transition_transaction(
                    transaction_id=withdrawal.id,
                    expected_status=TransactionStatus.PROCESSING,
                    new_status=TransactionStatus.UNKNOWN,
                )

        except ProviderRejectedError as retry_exc:
            with transaction.atomic():
                complete_provider_attempt(
                    attempt_id=active_attempt.id,
                    status=ProviderAttemptStatus.FAILED,
                    error_message=str(retry_exc),
                )

                return fail_withdrawal(
                    transaction_id=withdrawal.id,
                )

    except ProviderGatewayTimeoutError as exc:
        with transaction.atomic():
            complete_provider_attempt(
                attempt_id=active_attempt.id,
                status=ProviderAttemptStatus.UNKNOWN,
                error_message=str(exc),
            )

            return transition_transaction(
                transaction_id=withdrawal.id,
                expected_status=TransactionStatus.PROCESSING,
                new_status=TransactionStatus.UNKNOWN,
            )

    if provider_result.status == ProviderStatus.SUCCESS:
        with transaction.atomic():
            complete_provider_attempt(
                attempt_id=active_attempt.id,
                status=ProviderAttemptStatus.SUCCEEDED,
            )

            return complete_withdrawal(
                transaction_id=withdrawal.id,
            )

    raise NotImplementedError(
        "Non-successful provider outcomes are not implemented yet."
    )