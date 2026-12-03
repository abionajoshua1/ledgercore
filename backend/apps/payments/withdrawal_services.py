from django.db import transaction

from apps.accounting.models import EntryDirection, OperationType
from apps.accounting.services import create_journal_entry
from apps.audit.services import create_audit_event
from apps.idempotency.models import IdempotencyKey
from apps.idempotency.services import (
    claim_idempotency_key,
    generate_request_hash,
)
from apps.outbox.services import create_outbox_event
from apps.payments.deposit_services import get_settlement_account
from apps.payments.models import Transaction, TransactionStatus
from apps.payments.services import create_transaction
from apps.payments.transaction_services import transition_transaction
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

class WithdrawalNotSettleableError(WithdrawalError):
    pass


class WithdrawalHoldError(WithdrawalError):
    pass


SETTLEABLE_STATUSES = {
    TransactionStatus.PENDING,
    TransactionStatus.PROCESSING,
    TransactionStatus.UNKNOWN,
}


def lock_withdrawal_and_hold(*, transaction_id):
    # First retrieve the wallet ID so we can acquire locks
    # in wallet -> transaction -> hold order.
    initial = (
        Transaction.objects
        .filter(pk=transaction_id)
        .values("type", "source_wallet_id")
        .first()
    )

    if initial is None:
        raise Transaction.DoesNotExist(
            "Withdrawal transaction not found."
        )

    if initial["type"] != OperationType.WITHDRAWAL:
        raise WithdrawalError(
            "Transaction is not a withdrawal."
        )

    wallet_id = initial["source_wallet_id"]

    if wallet_id is None:
        raise WithdrawalHoldError(
            "Withdrawal has no source wallet."
        )

    wallet = (
        Wallet.objects
        .select_for_update()
        .select_related("ledger_account", "currency")
        .get(pk=wallet_id)
    )

    withdrawal = (
        Transaction.objects
        .select_for_update(of=("self",))
        .select_related("currency")
        .get(pk=transaction_id)
    )

    # Revalidate after acquiring the transaction lock.
    if withdrawal.type != OperationType.WITHDRAWAL:
        raise WithdrawalError(
            "Transaction is not a withdrawal."
        )

    if withdrawal.source_wallet_id != wallet.pk:
        raise WithdrawalError(
            "Withdrawal source wallet changed."
        )

    hold = (
        Hold.objects
        .select_for_update()
        .filter(transaction=withdrawal)
        .first()
    )

    if hold is None:
        raise WithdrawalHoldError(
            "Withdrawal has no associated hold."
        )

    if hold.wallet_id != wallet.pk:
        raise WithdrawalHoldError(
            "Withdrawal hold belongs to another wallet."
        )

    if hold.amount != withdrawal.amount:
        raise WithdrawalHoldError(
            "Withdrawal hold amount does not match transaction amount."
        )

    if hold.status != Hold.Status.ACTIVE:
        raise WithdrawalHoldError(
            "Withdrawal hold is no longer active."
        )

    if withdrawal.status not in SETTLEABLE_STATUSES:
        raise WithdrawalNotSettleableError(
            f"Withdrawal cannot be settled from status "
            f"{withdrawal.status}."
        )

    return withdrawal, wallet, hold

@transaction.atomic
def complete_withdrawal(*, transaction_id):
    withdrawal, wallet, hold = lock_withdrawal_and_hold(
        transaction_id=transaction_id,
    )

    previous_status = withdrawal.status

    settlement_account = get_settlement_account(
        currency=withdrawal.currency,
    )

    journal_entry = create_journal_entry(
        reference=withdrawal.reference,
        operation_type=OperationType.WITHDRAWAL,
        currency=withdrawal.currency,
        description=f"Withdrawal settlement {withdrawal.reference}",
        transaction_record=withdrawal,
        lines=[
            {
                "account": wallet.ledger_account,
                "direction": EntryDirection.DEBIT,
                "amount": withdrawal.amount,
            },
            {
                "account": settlement_account,
                "direction": EntryDirection.CREDIT,
                "amount": withdrawal.amount,
            },
        ],
    )

    withdrawal = transition_transaction(
        transaction_id=withdrawal.id,
        expected_status=previous_status,
        new_status=TransactionStatus.COMPLETED,
    )

    hold.status = Hold.Status.CAPTURED
    hold.save(update_fields=["status"])

    create_audit_event(
        actor=None,
        action="withdrawal_completed",
        detail={
            "resource_type": "transaction",
            "resource_id": str(withdrawal.id),
            "resource_reference": withdrawal.reference,
            "provider_reference": withdrawal.provider_reference,
            "previous_status": previous_status,
            "resulting_status": withdrawal.status,
            "outcome": "completed",
            "wallet_id": str(wallet.id),
            "amount": withdrawal.amount,
            "currency": withdrawal.currency.currency_code,
            "journal_entry_id": str(journal_entry.id),
        },
    )

    return withdrawal, journal_entry

@transaction.atomic
def fail_withdrawal(*, transaction_id):
    withdrawal, wallet, hold = lock_withdrawal_and_hold(
        transaction_id=transaction_id,
    )

    previous_status = withdrawal.status

    withdrawal = transition_transaction(
        transaction_id=withdrawal.id,
        expected_status=previous_status,
        new_status=TransactionStatus.FAILED,
    )

    hold.status = Hold.Status.RELEASED
    hold.save(update_fields=["status"])

    create_audit_event(
        actor=None,
        action="withdrawal_failed",
        detail={
            "resource_type": "transaction",
            "resource_id": str(withdrawal.id),
            "resource_reference": withdrawal.reference,
            "provider_reference": withdrawal.provider_reference,
            "previous_status": previous_status,
            "resulting_status": withdrawal.status,
            "outcome": "failed",
            "wallet_id": str(wallet.id),
            "amount": withdrawal.amount,
            "currency": withdrawal.currency.currency_code,
        },
    )

    return withdrawal