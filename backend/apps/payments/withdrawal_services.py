from django.db import transaction

from apps.audit.services import create_audit_event
from apps.idempotency.models import IdempotencyKey
from apps.idempotency.services import (
    claim_idempotency_key,
    generate_request_hash,
)
from apps.outbox.services import create_outbox_event
from apps.accounting.models import OperationType
from apps.payments.services import create_transaction
from apps.wallets.models import Hold, Wallet
from apps.wallets.services import get_wallet_available_balance

class WithdrawalError(Exception):
    pass


class InvalidWithdrawalError(WithdrawalError):
    pass


class WalletNotFoundError(WithdrawalError):
    pass


class WalletInactiveError(WithdrawalError):
    pass


class InsufficientFundsError(WithdrawalError):
    pass


def validate_withdrawal_request(*, amount, currency, idempotency_key):
    if type(amount) is not int or amount <= 0:
        raise InvalidWithdrawalError(
            "Withdrawal amount must be a positive integer."
        )

    if (
        not isinstance(currency, str)
        or len(currency) != 3
        or not currency.isalpha()
    ):
        raise InvalidWithdrawalError(
            "Currency must be a valid three-letter code."
        )

    if (
        not isinstance(idempotency_key, str)
        or not idempotency_key.strip()
    ):
        raise InvalidWithdrawalError(
            "Idempotency key is required."
        )

    return currency.upper()

def lock_and_validate_withdrawal_wallet(*, user, wallet_id, currency):
    wallet = (
        Wallet.objects
        .select_for_update()
        .select_related("currency")
        .filter(id=wallet_id, user=user)
        .first()
    )

    if wallet is None:
        raise WalletNotFoundError("Wallet not found.")

    if wallet.status != Wallet.Status.ACTIVE:
        raise WalletInactiveError("Wallet is inactive.")

    if wallet.currency.currency_code != currency:
        raise InvalidWithdrawalError(
            "Wallet currency does not match the requested currency."
        )

    return wallet

def validate_withdrawal_funds(*, wallet, amount):
    available_balance = get_wallet_available_balance(wallet=wallet)

    if available_balance < amount:
        raise InsufficientFundsError(
            "Insufficient available balance."
        )

    return available_balance

def generate_withdrawal_provider_reference(*, transaction_id):
    return f"SIM-WD-{transaction_id}"

@transaction.atomic
def initiate_withdrawal(
    *,
    user,
    wallet_id,
    amount,
    currency,
    idempotency_key,
    path,
    request_id=None,
):
    currency_code = validate_withdrawal_request(
        amount=amount,
        currency=currency,
        idempotency_key=idempotency_key,
    )

    request_body = {
        "wallet_id": str(wallet_id),
        "amount": amount,
        "currency": currency_code,
    }

    request_hash = generate_request_hash(
        method="POST",
        path=path,
        body=request_body,
    )

    idempotency_record, is_new_request = claim_idempotency_key(
        user=user,
        key=idempotency_key,
        request_hash=request_hash,
    )

    if not is_new_request:
        return idempotency_record.response_body, True
    
    wallet = lock_and_validate_withdrawal_wallet(
    user=user,
    wallet_id=wallet_id,
    currency=currency_code,
    )

    validate_withdrawal_funds(
        wallet=wallet,
        amount=amount,
    )
    
    withdrawal = create_transaction(
        type=OperationType.WITHDRAWAL,
        amount=amount,
        currency=wallet.currency,
        source_wallet=wallet,
    )

    provider_reference = generate_withdrawal_provider_reference(
        transaction_id=withdrawal.id,
    )

    withdrawal.provider_reference = provider_reference
    withdrawal.save(update_fields=["provider_reference"])
    
    Hold.objects.create(
        wallet=wallet,
        transaction=withdrawal,
        amount=amount,
        status=Hold.Status.ACTIVE,
    )
    
    create_outbox_event(
        event_type="payout_requested",
        payload={
            "request_id": str(request_id) if request_id else None,
            "transaction_id": str(withdrawal.id),
            "transaction_reference": withdrawal.reference,
            "provider_reference": withdrawal.provider_reference,
            "wallet_id": str(wallet.id),
            "amount": amount,
            "currency": currency_code,
        },
    )
    
    create_audit_event(
        actor=user,
        action="withdrawal_requested",
        detail={
            "resource_type": "transaction",
            "resource_id": str(withdrawal.id),
            "resource_reference": withdrawal.reference,
            "provider_reference": withdrawal.provider_reference,
            "outcome": "pending",
            "wallet_id": str(wallet.id),
            "amount": amount,
            "currency": currency_code,
            "request_id": str(request_id) if request_id else None,
        },
    )
    
    response_body = {
        "id": str(withdrawal.id),
        "reference": withdrawal.reference,
        "provider_reference": withdrawal.provider_reference,
        "type": withdrawal.type,
        "status": withdrawal.status,
        "amount": withdrawal.amount,
        "currency": currency_code,
        "source_wallet_id": str(wallet.id),
        "created_at": withdrawal.created_at.isoformat(),
    }

    idempotency_record.status = IdempotencyKey.Status.COMPLETED
    idempotency_record.response_status = 202
    idempotency_record.response_body = response_body
    idempotency_record.transaction = withdrawal

    idempotency_record.save(
        update_fields=[
            "status",
            "response_status",
            "response_body",
            "transaction",
        ]
    )

    return response_body, False