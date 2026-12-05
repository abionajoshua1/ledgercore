from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError, close_old_connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase

from apps.accounting.models import (
    AccountType,
    Currency,
    EntryDirection,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OperationType,
)
from apps.accounting.services import create_journal_entry
from apps.audit.models import AuditEvent
from apps.idempotency.models import IdempotencyKey
from apps.idempotency.services import IdempotencyKeyReuseError
from apps.outbox.models import OutboxEvent
from apps.payments.deposit_services import (
    DepositError,
    DepositNotPendingError,
    InvalidDepositError,
    WalletInactiveError,
    WalletNotFoundError,
    confirm_deposit,
    fail_deposit,
    initiate_deposit,
)
from apps.payments.models import Transaction, TransactionStatus
from apps.payments.references import generate_transaction_reference
from apps.payments.services import create_transaction
from apps.payments.transfer_services import (
    InsufficientFundsError,
    InvalidTransferError,
    TransferLimitExceededError,
    TransferLimitNotConfiguredError,
    execute_transfer,
    lock_and_validate_wallets,
    validate_transfer_limits,
)
from apps.payments.withdrawal_services import (
    WithdrawalHoldError,
    complete_withdrawal,
    fail_withdrawal,
    initiate_withdrawal,
)
from apps.users.models import User
from apps.wallets.models import Hold
from apps.wallets.services import (
    configure_wallet_transfer_limits,
    create_wallet,
    get_wallet_available_balance,
    get_wallet_balance,
)


class TransactionReferenceTests(SimpleTestCase):

    def test_reference_has_expected_prefix(self):
        reference = generate_transaction_reference()

        self.assertTrue(reference.startswith("TXN-"))

    def test_reference_has_expected_length(self):
        reference = generate_transaction_reference()

        self.assertEqual(len(reference), 12)

    def test_reference_suffix_contains_only_uppercase_letters_and_digits(self):
        reference = generate_transaction_reference()
        suffix = reference.removeprefix("TXN-")

        self.assertTrue(suffix.isalnum())
        self.assertEqual(suffix, suffix.upper())

    def test_reference_generation_produces_different_candidates(self):
        references = {
            generate_transaction_reference()
            for _ in range(10)
        }

        self.assertEqual(len(references), 10)

class CreateTransactionTests(TestCase):

    @patch("apps.payments.services.Transaction.objects.create")
    @patch("apps.payments.services.generate_transaction_reference")
    def test_retries_when_reference_collides(
        self,
        mock_generate_reference,
        mock_create,
    ):
        mock_generate_reference.side_effect = [
            "TXN-FIRST123",
            "TXN-SECOND12",
        ]

        collision = IntegrityError("Duplicate reference")
        collision.__cause__ = Exception()
        collision.__cause__.diag = type(
            "Diagnostic",
            (),
            {"constraint_name": "payments_transaction_reference_key"},
        )()

        mock_create.side_effect = [
            collision,
            "created_transaction",
        ]

        result = create_transaction(amount=100)

        self.assertEqual(result, "created_transaction")
        self.assertEqual(mock_create.call_count, 2)
        self.assertEqual(mock_generate_reference.call_count, 2)

    @patch("apps.payments.services.Transaction.objects.create")
    @patch("apps.payments.services.generate_transaction_reference")
    def test_does_not_retry_unrelated_integrity_error(
        self,
        mock_generate_reference,
        mock_create,
    ):
        mock_generate_reference.return_value = "TXN-FIRST123"
        mock_create.side_effect = IntegrityError("Unrelated constraint")

        with self.assertRaises(IntegrityError):
            create_transaction(amount=100)

        self.assertEqual(mock_create.call_count, 1)
        self.assertEqual(mock_generate_reference.call_count, 1)

    def test_retries_after_real_database_reference_collision(self):
        currency = Currency.objects.create(
            currency_code="USD",
            currency_name="US Dollar",
            minor_unit_exponent=2,
        )

        with patch(
            "apps.payments.services.generate_transaction_reference",
            side_effect=[
                "TXN-DUPLICATE1",
                "TXN-DUPLICATE1",
                "TXN-UNIQUE001",
            ],
        ) as mock_generate:

            first_transaction = create_transaction(
                type=OperationType.DEPOSIT,
                amount=100,
                currency=currency,
            )

            second_transaction = create_transaction(
                type=OperationType.DEPOSIT,
                amount=200,
                currency=currency,
            )

        self.assertEqual(
            first_transaction.reference,
            "TXN-DUPLICATE1",
        )

        self.assertEqual(
            second_transaction.reference,
            "TXN-UNIQUE001",
        )

        self.assertEqual(mock_generate.call_count, 3)

        self.assertEqual(
            Transaction.objects.filter(
                reference="TXN-DUPLICATE1"
            ).count(),
            1,
        )


class TransferCurrencyValidationTests(TransactionTestCase):

    def setUp(self):
        User = get_user_model()

        self.sender = User.objects.create_user(
            username="transfer_sender",
            password="test-password",
        )

        self.recipient = User.objects.create_user(
            username="transfer_recipient",
            password="test-password",
        )

        self.ngn = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )

        self.usd = Currency.objects.create(
            currency_code="USD",
            currency_name="US Dollar",
            minor_unit_exponent=2,
        )

        self.source_wallet = create_wallet(
            user=self.sender,
            currency=self.ngn,
        )

        self.destination_wallet = create_wallet(
            user=self.recipient,
            currency=self.ngn,
        )

        configure_wallet_transfer_limits(
            wallet=self.source_wallet,
            max_transaction_amount=50000,
            daily_amount_limit=200000,
            daily_transaction_limit=10,
        )

    def test_accepts_matching_request_currency(self):
        with transaction.atomic():
            source, destination = lock_and_validate_wallets(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                currency_code="NGN",
            )

        self.assertEqual(source, self.source_wallet)
        self.assertEqual(destination, self.destination_wallet)

    def test_rejects_request_currency_that_does_not_match_wallets(self):
        with self.assertRaises(InvalidTransferError), transaction.atomic():
            lock_and_validate_wallets(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                currency_code="USD",
            )

    def test_rejects_invalid_currency_code(self):
        with self.assertRaises(InvalidTransferError):
            execute_transfer(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                amount=100,
                currency="NG",
                idempotency_key="invalid-currency-key",
                path="/v1/transfers",
            )

    def test_rejects_idempotency_key_reused_with_different_currency(self):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            status="COMPLETED",
            amount=15000,
            currency=self.ngn,
            destination_wallet=self.source_wallet,
        )

        create_journal_entry(
            reference=deposit.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test wallet funding",
            transaction_record=deposit,
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 15000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 15000,
                },
            ],
        )

        status, response, replayed = execute_transfer(
            user=self.sender,
            source_wallet_id=self.source_wallet.id,
            destination_wallet_id=self.destination_wallet.id,
            amount=5000,
            currency="ngn",
            idempotency_key="currency-reuse-key",
            path="/v1/transfers",
        )

        self.assertEqual(status, 201)
        self.assertFalse(replayed)
        self.assertEqual(response["currency"], "NGN")

        with self.assertRaises(IdempotencyKeyReuseError):
            execute_transfer(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                amount=5000,
                currency="USD",
                idempotency_key="currency-reuse-key",
                path="/v1/transfers",
            )

    def test_rejects_transfer_above_maximum_transaction_amount(self):
        with self.assertRaises(TransferLimitExceededError):
            validate_transfer_limits(
                source_wallet=self.source_wallet,
                amount=50001,
            )

    def test_rejects_transfer_exceeding_daily_amount_limit(self):
        create_transaction(
            type=OperationType.TRANSFER,
            status="COMPLETED",
            amount=180000,
            currency=self.ngn,
            source_wallet=self.source_wallet,
            destination_wallet=self.destination_wallet,
        )

        with self.assertRaises(TransferLimitExceededError):
            validate_transfer_limits(
                source_wallet=self.source_wallet,
                amount=25000,
            )

    def test_rejects_transfer_exceeding_daily_transaction_limit(self):
        for _ in range(10):
            create_transaction(
                type=OperationType.TRANSFER,
                status="COMPLETED",
                amount=1000,
                currency=self.ngn,
                source_wallet=self.source_wallet,
                destination_wallet=self.destination_wallet,
            )

        with self.assertRaises(TransferLimitExceededError):
            validate_transfer_limits(
                source_wallet=self.source_wallet,
                amount=1000,
            )

    def test_rejects_transfer_when_limits_are_not_configured(self):
        self.source_wallet.transfer_limits.delete()

        with self.assertRaises(TransferLimitNotConfiguredError):
            validate_transfer_limits(
                source_wallet=self.source_wallet,
                amount=1000,
            )

    def test_execute_transfer_rejects_amount_above_configured_limit(self):
        configure_wallet_transfer_limits(
            wallet=self.source_wallet,
            max_transaction_amount=4000,
            daily_amount_limit=200000,
            daily_transaction_limit=10,
        )

        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-TEST",
            account_name="Test Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            status="COMPLETED",
            amount=15000,
            currency=self.ngn,
            destination_wallet=self.source_wallet,
        )

        create_journal_entry(
            reference=deposit.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test wallet funding",
            transaction_record=deposit,
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 15000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 15000,
                },
            ],
        )

        with self.assertRaises(TransferLimitExceededError):
            execute_transfer(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                amount=5000,
                currency="NGN",
                idempotency_key="limit-exceeded-test",
                path="/v1/transfers",
            )

        self.assertEqual(
            Transaction.objects.filter(
                type=OperationType.TRANSFER,
            ).count(),
            0,
        )

    def test_concurrent_transfers_cannot_double_spend_wallet_balance(self):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-CONCURRENT",
            account_name="Concurrent Test Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            status="COMPLETED",
            amount=10000,
            currency=self.ngn,
            destination_wallet=self.source_wallet,
        )

        create_journal_entry(
            reference=deposit.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Concurrent transfer test funding",
            transaction_record=deposit,
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 10000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 10000,
                },
            ],
        )

        barrier = Barrier(2)

        sender_id = self.sender.pk
        source_wallet_id = self.source_wallet.pk
        destination_wallet_id = self.destination_wallet.pk

        def attempt_transfer(idempotency_key):
            close_old_connections()

            try:
                user = get_user_model().objects.get(pk=sender_id)

                barrier.wait(timeout=10)

                try:
                    status, _, replayed = execute_transfer(
                        user=user,
                        source_wallet_id=source_wallet_id,
                        destination_wallet_id=destination_wallet_id,
                        amount=7000,
                        currency="NGN",
                        idempotency_key=idempotency_key,
                        path="/v1/transfers",
                    )

                    if status == 201 and not replayed:
                        return "success"

                    return "unexpected"

                except InsufficientFundsError:
                    return "insufficient_funds"

            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(
                attempt_transfer,
                "concurrent-transfer-a",
            )
            second = executor.submit(
                attempt_transfer,
                "concurrent-transfer-b",
            )

            results = [
                first.result(timeout=30),
                second.result(timeout=30),
            ]

        self.assertCountEqual(
            results,
            ["success", "insufficient_funds"],
        )

        self.assertEqual(
            Transaction.objects.filter(
                type=OperationType.TRANSFER,
                status="COMPLETED",
            ).count(),
            1,
        )

        self.assertEqual(
            get_wallet_balance(wallet=self.source_wallet),
            3000,
        )

        self.assertEqual(
            get_wallet_balance(wallet=self.destination_wallet),
            7000,
        )

    def test_opposing_concurrent_transfers_complete_without_deadlock(self):
        configure_wallet_transfer_limits(
            wallet=self.destination_wallet,
            max_transaction_amount=50000,
            daily_amount_limit=200000,
            daily_transaction_limit=10,
        )

        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-OPPOSING",
            account_name="Opposing Transfer Settlement",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        for wallet, reference_suffix in [
            (self.source_wallet, "A"),
            (self.destination_wallet, "B"),
        ]:
            deposit = create_transaction(
                type=OperationType.DEPOSIT,
                status="COMPLETED",
                amount=10000,
                currency=self.ngn,
                destination_wallet=wallet,
            )

            create_journal_entry(
                reference=deposit.reference,
                operation_type=OperationType.DEPOSIT,
                currency=self.ngn,
                description=f"Opposing transfer funding {reference_suffix}",
                transaction_record=deposit,
                lines=[
                    {
                        "account": settlement_account,
                        "direction": EntryDirection.DEBIT,
                        "amount": 10000,
                    },
                    {
                        "account": wallet.ledger_account,
                        "direction": EntryDirection.CREDIT,
                        "amount": 10000,
                    },
                ],
            )

        barrier = Barrier(2)

        def attempt_transfer(
            user_id,
            source_wallet_id,
            destination_wallet_id,
            idempotency_key,
        ):
            close_old_connections()

            try:
                user = get_user_model().objects.get(pk=user_id)

                barrier.wait(timeout=10)

                status, _, replayed = execute_transfer(
                    user=user,
                    source_wallet_id=source_wallet_id,
                    destination_wallet_id=destination_wallet_id,
                    amount=5000,
                    currency="NGN",
                    idempotency_key=idempotency_key,
                    path="/v1/transfers",
                )

                return status, replayed

            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(
                attempt_transfer,
                self.sender.pk,
                self.source_wallet.pk,
                self.destination_wallet.pk,
                "opposing-transfer-a",
            )

            second = executor.submit(
                attempt_transfer,
                self.recipient.pk,
                self.destination_wallet.pk,
                self.source_wallet.pk,
                "opposing-transfer-b",
            )

            results = [
                first.result(timeout=30),
                second.result(timeout=30),
            ]

        self.assertEqual(results, [(201, False), (201, False)])

        self.source_wallet.refresh_from_db()
        self.destination_wallet.refresh_from_db()

        self.assertEqual(
            get_wallet_balance(wallet=self.source_wallet),
            10000,
        )

        self.assertEqual(
            get_wallet_balance(wallet=self.destination_wallet),
            10000,
        )

        self.assertEqual(
            Transaction.objects.filter(
                type=OperationType.TRANSFER,
                status="COMPLETED",
            ).count(),
            2,
        )

    @patch(
        "apps.payments.transfer_services.create_journal_entry",
        side_effect=RuntimeError("Simulated journal posting failure"),
    )
    def test_journal_posting_failure_rolls_back_transfer(self, mock_journal):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            status="COMPLETED",
            amount=15000,
            currency=self.ngn,
            destination_wallet=self.source_wallet,
        )

        create_journal_entry(
            reference=deposit.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test wallet funding",
            transaction_record=deposit,
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 15000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 15000,
                },
            ],
        )
        initial_source_balance = get_wallet_balance(wallet=self.source_wallet)
        initial_destination_balance = get_wallet_balance(wallet=self.destination_wallet)

        with self.assertRaises(RuntimeError):
            execute_transfer(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                amount=5000,
                currency="NGN",
                idempotency_key="atomicity-failure-key",
                path="/v1/transfers",
            )

        self.assertTrue(mock_journal.called)

        self.assertFalse(
            Transaction.objects.filter(type=OperationType.TRANSFER).exists()
        )
        self.assertFalse(
            JournalEntry.objects.filter(
                operation_type=OperationType.TRANSFER
            ).exists()
        )
        self.assertFalse(
            IdempotencyKey.objects.filter(
                user=self.sender,
                key="atomicity-failure-key",
            ).exists()
        )

        self.assertEqual(
            get_wallet_balance(wallet=self.source_wallet),
            initial_source_balance,
        )
        self.assertEqual(
            get_wallet_balance(wallet=self.destination_wallet),
            initial_destination_balance,
        )

    @patch(
        "apps.payments.transfer_services.IdempotencyKey.save",
        side_effect=RuntimeError("Simulated idempotency completion failure"),
    )
    def test_idempotency_completion_failure_rolls_back_transfer(
        self,
        mock_save,
    ):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            status="COMPLETED",
            amount=15000,
            currency=self.ngn,
            destination_wallet=self.source_wallet,
        )

        create_journal_entry(
            reference=deposit.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test wallet funding",
            transaction_record=deposit,
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 15000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 15000,
                },
            ],
        )

        initial_source_balance = get_wallet_balance(wallet=self.source_wallet)
        initial_destination_balance = get_wallet_balance(wallet=self.destination_wallet)

        with self.assertRaises(RuntimeError):
            execute_transfer(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                amount=5000,
                currency="NGN",
                idempotency_key="completion-failure-key",
                path="/v1/transfers",
            )

        self.assertTrue(mock_save.called)

        self.assertFalse(
            Transaction.objects.filter(type=OperationType.TRANSFER).exists()
        )
        self.assertFalse(
            JournalEntry.objects.filter(
                operation_type=OperationType.TRANSFER
            ).exists()
        )
        self.assertFalse(
            IdempotencyKey.objects.filter(
                user=self.sender,
                key="completion-failure-key",
            ).exists()
        )

        self.assertEqual(
            get_wallet_balance(wallet=self.source_wallet),
            initial_source_balance,
        )
        self.assertEqual(
            get_wallet_balance(wallet=self.destination_wallet),
            initial_destination_balance,
        )

    def test_successful_transfer_creates_one_outbox_event(self):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT001",
            account_name="Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        create_journal_entry(
            reference="DEP-OUTBOX-001",
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test funding",
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 10000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 10000,
                },
            ],
        )

        status_code, response_body, replayed = execute_transfer(
            user=self.sender,
            source_wallet_id=self.source_wallet.id,
            destination_wallet_id=self.destination_wallet.id,
            amount=5000,
            currency="NGN",
            idempotency_key="outbox-transfer-001",
            path="/v1/transfers",
            request_id="test-request-001",
        )

        self.assertEqual(status_code, 201)
        self.assertFalse(replayed)
        self.assertEqual(OutboxEvent.objects.count(), 1)

        event = OutboxEvent.objects.get()

        self.assertEqual(event.event_type, "transfer_posted")
        self.assertEqual(event.payload["request_id"], "test-request-001")
        self.assertEqual(event.payload["transaction_id"], response_body["id"])
        self.assertEqual(
            event.payload["transaction_reference"],
            response_body["reference"],
        )
        self.assertEqual(event.payload["amount"], 5000)
        self.assertEqual(event.payload["currency"], "NGN")
        self.assertEqual(
            event.payload["journal_entry_id"],
            response_body["journal_entry_id"],
        )

    def test_idempotent_replay_does_not_create_duplicate_outbox_event(self):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT002",
            account_name="Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        create_journal_entry(
            reference="DEP-OUTBOX-002",
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test funding",
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 10000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 10000,
                },
            ],
        )

        transfer_arguments = {
            "user": self.sender,
            "source_wallet_id": self.source_wallet.id,
            "destination_wallet_id": self.destination_wallet.id,
            "amount": 5000,
            "currency": "NGN",
            "idempotency_key": "outbox-replay-001",
            "path": "/v1/transfers",
            "request_id": "test-request-002",
        }

        first_result = execute_transfer(**transfer_arguments)
        second_result = execute_transfer(**transfer_arguments)

        self.assertEqual(first_result[0], 201)
        self.assertFalse(first_result[2])

        self.assertEqual(second_result[0], 201)
        self.assertTrue(second_result[2])

        self.assertEqual(OutboxEvent.objects.count(), 1)

    def test_outbox_creation_failure_rolls_back_transfer(self):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT003",
            account_name="Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        create_journal_entry(
            reference="DEP-OUTBOX-003",
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test funding",
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 10000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 10000,
                },
            ],
        )

        source_balance_before = get_wallet_balance(
            wallet=self.source_wallet
        )
        destination_balance_before = get_wallet_balance(
            wallet=self.destination_wallet
        )

        with patch(
            "apps.payments.transfer_services.create_outbox_event",
            side_effect=RuntimeError("Outbox failure"),
        ), self.assertRaises(RuntimeError):
            execute_transfer(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                amount=5000,
                currency="NGN",
                idempotency_key="outbox-failure-001",
                path="/v1/transfers",
                request_id="test-request-003",
            )

        self.assertFalse(
            Transaction.objects.filter(
                source_wallet=self.source_wallet,
                destination_wallet=self.destination_wallet,
            ).exists()
        )

        self.assertEqual(
            get_wallet_balance(wallet=self.source_wallet),
            source_balance_before,
        )
        self.assertEqual(
            get_wallet_balance(wallet=self.destination_wallet),
            destination_balance_before,
        )
        self.assertFalse(
            OutboxEvent.objects.filter(
                event_type="transfer_posted"
            ).exists()
        )
        self.assertFalse(
            IdempotencyKey.objects.filter(
                user=self.sender,
                key="outbox-failure-001",
            ).exists()
        )

    def test_successful_transfer_creates_one_audit_event(self):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            status=TransactionStatus.COMPLETED,
            amount=15000,
            currency=self.ngn,
            destination_wallet=self.source_wallet,
        )

        create_journal_entry(
            reference=deposit.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test wallet funding",
            transaction_record=deposit,
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 15000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 15000,
                },
            ],
        )

        status_code, response_body, replayed = execute_transfer(
            user=self.sender,
            source_wallet_id=self.source_wallet.id,
            destination_wallet_id=self.destination_wallet.id,
            amount=5000,
            currency="NGN",
            idempotency_key="audit-transfer-001",
            path="/v1/transfers",
        )

        audit_event = AuditEvent.objects.get(action="transfer_posted")

        self.assertEqual(status_code, 201)
        self.assertFalse(replayed)
        self.assertEqual(AuditEvent.objects.count(), 1)
        self.assertEqual(audit_event.actor, self.sender)
        self.assertEqual(audit_event.detail["resource_id"], response_body["id"])
        self.assertEqual(audit_event.detail["amount"], 5000)

    def test_idempotent_replay_does_not_create_duplicate_audit_event(self):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            status=TransactionStatus.COMPLETED,
            amount=15000,
            currency=self.ngn,
            destination_wallet=self.source_wallet,
        )

        create_journal_entry(
            reference=deposit.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test wallet funding",
            transaction_record=deposit,
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 15000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 15000,
                },
            ],
        )

        transfer_arguments = {
            "user": self.sender,
            "source_wallet_id": self.source_wallet.id,
            "destination_wallet_id": self.destination_wallet.id,
            "amount": 5000,
            "currency": "NGN",
            "idempotency_key": "audit-replay-001",
            "path": "/v1/transfers",
        }

        first_result = execute_transfer(**transfer_arguments)
        second_result = execute_transfer(**transfer_arguments)

        self.assertEqual(first_result[0], 201)
        self.assertEqual(second_result[0], 201)
        self.assertFalse(first_result[2])
        self.assertTrue(second_result[2])
        self.assertEqual(first_result[1], second_result[1])
        self.assertEqual(AuditEvent.objects.count(), 1)

    def test_audit_failure_rolls_back_transfer(self):
        settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
        )

        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            status=TransactionStatus.COMPLETED,
            amount=15000,
            currency=self.ngn,
            destination_wallet=self.source_wallet,
        )

        create_journal_entry(
            reference=deposit.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Test wallet funding",
            transaction_record=deposit,
            lines=[
                {
                    "account": settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 15000,
                },
                {
                    "account": self.source_wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 15000,
                },
            ],
        )

        source_balance_before = get_wallet_balance(
            wallet=self.source_wallet,
        )
        transaction_count_before = Transaction.objects.count()
        journal_entry_count_before = JournalEntry.objects.count()

        with patch(
            "apps.payments.transfer_services.create_audit_event",
            side_effect=RuntimeError("Audit storage unavailable"),
        ), self.assertRaises(RuntimeError):
            execute_transfer(
                user=self.sender,
                source_wallet_id=self.source_wallet.id,
                destination_wallet_id=self.destination_wallet.id,
                amount=5000,
                currency="NGN",
                idempotency_key="audit-failure-001",
                path="/v1/transfers",
            )

        self.assertEqual(
            Transaction.objects.count(),
            transaction_count_before,
        )
        self.assertEqual(
            JournalEntry.objects.count(),
            journal_entry_count_before,
        )
        self.assertEqual(
            get_wallet_balance(wallet=self.source_wallet),
            source_balance_before,
        )
        self.assertEqual(
            OutboxEvent.objects.count(),
            0,
        )
        self.assertEqual(
            AuditEvent.objects.count(),
            0,
        )
        self.assertFalse(
            IdempotencyKey.objects.filter(
                user=self.sender,
                key="audit-failure-001",
            ).exists()
        )

class DepositInitiationTests(TestCase):

    def setUp(self):
        User = get_user_model()

        self.user = User.objects.create_user(
            username="deposit_user",
            password="test-password",
        )

        self.ngn = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )

        self.wallet = create_wallet(
            user=self.user,
            currency=self.ngn,
        )

    def test_initiates_deposit_without_posting_journal_entry(self):
        status, response, replayed = initiate_deposit(
            user=self.user,
            wallet_id=self.wallet.id,
            amount=15000,
            currency="NGN",
            idempotency_key="deposit-initiation-001",
            path="/v1/deposits",
        )

        deposit = Transaction.objects.get(
            id=response["id"],
        )

        self.assertEqual(status, 202)
        self.assertFalse(replayed)
        self.assertEqual(deposit.type, OperationType.DEPOSIT)
        self.assertEqual(deposit.status, TransactionStatus.PENDING)
        self.assertEqual(deposit.amount, 15000)
        self.assertEqual(deposit.destination_wallet, self.wallet)
        self.assertTrue(
            deposit.provider_reference.startswith("SIM-DEP-")
        )
        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=deposit,
            ).count(),
            0,
        )

    def test_replays_same_request_without_creating_another_deposit(self):
        first_status, first_response, first_replayed = initiate_deposit(
            user=self.user,
            wallet_id=self.wallet.id,
            amount=15000,
            currency="NGN",
            idempotency_key="deposit-replay-001",
            path="/v1/deposits",
        )

        second_status, second_response, second_replayed = initiate_deposit(
            user=self.user,
            wallet_id=self.wallet.id,
            amount=15000,
            currency="NGN",
            idempotency_key="deposit-replay-001",
            path="/v1/deposits",
        )

        self.assertEqual(first_status, 202)
        self.assertEqual(second_status, 202)
        self.assertFalse(first_replayed)
        self.assertTrue(second_replayed)
        self.assertEqual(first_response, second_response)
        self.assertEqual(
            Transaction.objects.filter(
                destination_wallet=self.wallet,
                type=OperationType.DEPOSIT,
            ).count(),
            1,
        )

    def test_rejects_reuse_of_idempotency_key_with_different_amount(self):
        initiate_deposit(
            user=self.user,
            wallet_id=self.wallet.id,
            amount=15000,
            currency="NGN",
            idempotency_key="deposit-reuse-001",
            path="/v1/deposits",
        )

        with self.assertRaises(IdempotencyKeyReuseError):
            initiate_deposit(
                user=self.user,
                wallet_id=self.wallet.id,
                amount=20000,
                currency="NGN",
                idempotency_key="deposit-reuse-001",
                path="/v1/deposits",
            )

    def test_rejects_zero_amount(self):
        with self.assertRaises(InvalidDepositError):
            initiate_deposit(
                user=self.user,
                wallet_id=self.wallet.id,
                amount=0,
                currency="NGN",
                idempotency_key="deposit-zero-001",
                path="/v1/deposits",
            )

    def test_rejects_wallet_owned_by_another_user(self):
        another_user = get_user_model().objects.create_user(
            username="another_deposit_user",
            password="test-password",
        )

        with self.assertRaises(WalletNotFoundError):
            initiate_deposit(
                user=another_user,
                wallet_id=self.wallet.id,
                amount=15000,
                currency="NGN",
                idempotency_key="deposit-owner-001",
                path="/v1/deposits",
            )

    def test_rejects_inactive_wallet(self):
        self.wallet.status = self.wallet.Status.INACTIVE
        self.wallet.save(update_fields=["status"])

        with self.assertRaises(WalletInactiveError):
            initiate_deposit(
                user=self.user,
                wallet_id=self.wallet.id,
                amount=15000,
                currency="NGN",
                idempotency_key="deposit-inactive-001",
                path="/v1/deposits",
            )


class DepositConfirmationTests(TestCase):

    def setUp(self):
        User = get_user_model()

        self.user = User.objects.create_user(
            username="deposit_confirmation_user",
            password="test-password",
        )

        self.ngn = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )

        self.wallet = create_wallet(
            user=self.user,
            currency=self.ngn,
        )

        self.settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-CONFIRM-NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
            is_active=True,
        )

    def create_pending_deposit(self):
        _, response, _ = initiate_deposit(
            user=self.user,
            wallet_id=self.wallet.id,
            amount=15000,
            currency="NGN",
            idempotency_key="deposit-confirmation-001",
            path="/v1/deposits",
        )

        return Transaction.objects.get(id=response["id"])

    def test_confirms_deposit_and_creates_journal_entry(self):
        deposit = self.create_pending_deposit()

        confirmed_deposit, journal_entry = confirm_deposit(
            transaction_id=deposit.id,
        )

        confirmed_deposit.refresh_from_db()

        self.assertEqual(
            confirmed_deposit.status,
            TransactionStatus.COMPLETED,
        )

        self.assertEqual(
            journal_entry.transaction,
            deposit,
        )

        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=deposit,
            ).count(),
            1,
        )

    def test_posts_correct_debit_and_credit_lines(self):
        deposit = self.create_pending_deposit()

        _, journal_entry = confirm_deposit(
            transaction_id=deposit.id,
        )

        lines = JournalLine.objects.filter(
            entry=journal_entry,
        )

        self.assertEqual(lines.count(), 2)

        debit_line = lines.get(
            account=self.settlement_account,
        )

        credit_line = lines.get(
            account=self.wallet.ledger_account,
        )

        self.assertEqual(
            debit_line.direction,
            EntryDirection.DEBIT,
        )

        self.assertEqual(
            credit_line.direction,
            EntryDirection.CREDIT,
        )

        self.assertEqual(debit_line.amount, 15000)
        self.assertEqual(credit_line.amount, 15000)

    def test_rejects_duplicate_confirmation(self):
        deposit = self.create_pending_deposit()

        confirm_deposit(transaction_id=deposit.id)

        with self.assertRaises(DepositNotPendingError):
            confirm_deposit(transaction_id=deposit.id)

        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=deposit,
            ).count(),
            1,
        )

    def test_rejects_non_deposit_transaction(self):
        withdrawal = create_transaction(
            type=OperationType.WITHDRAWAL,
            amount=15000,
            currency=self.ngn,
            source_wallet=self.wallet,
        )

        with self.assertRaises(InvalidDepositError):
            confirm_deposit(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()

        self.assertEqual(
            withdrawal.status,
            TransactionStatus.PENDING,
        )

    @patch(
        "apps.payments.deposit_services.create_journal_entry",
        side_effect=RuntimeError("Simulated posting failure"),
    )
    def test_posting_failure_leaves_deposit_pending(self, mocked_create):
        deposit = self.create_pending_deposit()

        with self.assertRaises(RuntimeError):
            confirm_deposit(transaction_id=deposit.id)

        deposit.refresh_from_db()

        self.assertEqual(
            deposit.status,
            TransactionStatus.PENDING,
        )

        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=deposit,
            ).count(),
            0,
        )

        mocked_create.assert_called_once()


class DepositFailureTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="deposit_failure_user",
            password="testpassword123",
        )

        self.currency = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )

        self.wallet = create_wallet(
            user=self.user,
            currency=self.currency,
        )

        self.settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-FAIL-NGN",
            account_name="Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.currency,
            is_system=True,
            is_active=True,
        )

    def create_pending_deposit(self):
        _, response, _ = initiate_deposit(
            user=self.user,
            wallet_id=self.wallet.id,
            amount=50000,
            currency="NGN",
            idempotency_key="deposit-failure-key",
            path="/v1/deposits",
        )

        return Transaction.objects.get(id=response["id"])

    def test_definitive_failure_marks_deposit_failed(self):
        deposit = self.create_pending_deposit()

        failed_deposit = fail_deposit(
            transaction_id=deposit.id,
        )

        self.assertEqual(
            failed_deposit.status,
            TransactionStatus.FAILED,
        )

    def test_failed_deposit_creates_no_journal_entry(self):
        deposit = self.create_pending_deposit()

        fail_deposit(
            transaction_id=deposit.id,
        )

        self.assertFalse(
            JournalEntry.objects.filter(
                transaction=deposit,
            ).exists()
        )

    def test_non_deposit_transaction_is_rejected(self):
        transaction_record = Transaction.objects.create(
            reference="TXN-FAIL-TEST",
            type=OperationType.WITHDRAWAL,
            status=TransactionStatus.PENDING,
            amount=50000,
            currency=self.currency,
            source_wallet=self.wallet,
        )

        with self.assertRaises(DepositError):
            fail_deposit(
                transaction_id=transaction_record.id,
            )

        transaction_record.refresh_from_db()

        self.assertEqual(
            transaction_record.status,
            TransactionStatus.PENDING,
        )

    def test_completed_deposit_cannot_be_failed(self):
        deposit = self.create_pending_deposit()

        confirm_deposit(
            transaction_id=deposit.id,
        )

        with self.assertRaises(DepositNotPendingError):
            fail_deposit(
                transaction_id=deposit.id,
            )

        deposit.refresh_from_db()

        self.assertEqual(
            deposit.status,
            TransactionStatus.COMPLETED,
        )

        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=deposit,
            ).count(),
            1,
        )

    def test_already_failed_deposit_cannot_be_failed_again(self):
        deposit = self.create_pending_deposit()

        fail_deposit(
            transaction_id=deposit.id,
        )

        with self.assertRaises(DepositNotPendingError):
            fail_deposit(
                transaction_id=deposit.id,
            )

        deposit.refresh_from_db()

        self.assertEqual(
            deposit.status,
            TransactionStatus.FAILED,
        )

        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=deposit,
            ).count(),
            0,
        )

class WithdrawalSettlementTests(TransactionTestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="withdrawal_settlement_user",
            password="test-password",
        )

        self.ngn = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )

        self.wallet = create_wallet(
            user=self.user,
            currency=self.ngn,
        )

        self.settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT-WITHDRAWAL-NGN",
            account_name="NGN Withdrawal Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.ngn,
            is_system=True,
            is_active=True,
        )

        # Fund the wallet through a balanced journal entry.
        funding_transaction = create_transaction(
            type=OperationType.DEPOSIT,
            status=TransactionStatus.COMPLETED,
            amount=100000,
            currency=self.ngn,
            destination_wallet=self.wallet,
        )

        create_journal_entry(
            reference=funding_transaction.reference,
            operation_type=OperationType.DEPOSIT,
            currency=self.ngn,
            description="Withdrawal settlement test funding",
            transaction_record=funding_transaction,
            lines=[
                {
                    "account": self.settlement_account,
                    "direction": EntryDirection.DEBIT,
                    "amount": 100000,
                },
                {
                    "account": self.wallet.ledger_account,
                    "direction": EntryDirection.CREDIT,
                    "amount": 100000,
                },
            ],
        )
            
        self.assertEqual(
            get_wallet_balance(wallet=self.wallet),
            100000,
        )

        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            100000,
        )

    def create_pending_withdrawal(self):
        response_body, replayed = initiate_withdrawal(
            user=self.user,
            wallet_id=self.wallet.id,
            amount=30000,
            currency="NGN",
            idempotency_key="withdrawal-settlement-001",
            path="/v1/withdrawals",
        )

        self.assertFalse(replayed)

        return Transaction.objects.get(id=response_body["id"])

    def test_completes_withdrawal_and_captures_hold(self):
        withdrawal = self.create_pending_withdrawal()

        completed_withdrawal, journal_entry = complete_withdrawal(
            transaction_id=withdrawal.id,
        )

        completed_withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        self.assertEqual(
            completed_withdrawal.status,
            TransactionStatus.COMPLETED,
        )
        self.assertEqual(hold.status, Hold.Status.CAPTURED)
        self.assertEqual(journal_entry.transaction, withdrawal)
        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            1,
        )

    def test_posts_correct_debit_and_credit_lines(self):
        withdrawal = self.create_pending_withdrawal()

        _, journal_entry = complete_withdrawal(
            transaction_id=withdrawal.id,
        )

        lines = JournalLine.objects.filter(entry=journal_entry)

        self.assertEqual(lines.count(), 2)

        debit_line = lines.get(account=self.wallet.ledger_account)
        credit_line = lines.get(account=self.settlement_account)

        self.assertEqual(debit_line.direction, EntryDirection.DEBIT)
        self.assertEqual(credit_line.direction, EntryDirection.CREDIT)
        self.assertEqual(debit_line.amount, 30000)
        self.assertEqual(credit_line.amount, 30000)

    def test_failed_withdrawal_releases_hold_without_journal_entry(self):
        withdrawal = self.create_pending_withdrawal()

        failed_withdrawal = fail_withdrawal(
            transaction_id=withdrawal.id,
        )

        failed_withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        self.assertEqual(
            failed_withdrawal.status,
            TransactionStatus.FAILED,
        )
        self.assertEqual(hold.status, Hold.Status.RELEASED)
        self.assertFalse(
            JournalEntry.objects.filter(transaction=withdrawal).exists()
        )

    def test_rejects_completing_already_completed_withdrawal(self):
        withdrawal = self.create_pending_withdrawal()
        complete_withdrawal(transaction_id=withdrawal.id)

        with self.assertRaises(WithdrawalHoldError):
            complete_withdrawal(transaction_id=withdrawal.id)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            1,
        )

    def test_rejects_failing_already_failed_withdrawal(self):
        withdrawal = self.create_pending_withdrawal()
        fail_withdrawal(transaction_id=withdrawal.id)

        with self.assertRaises(WithdrawalHoldError):
            fail_withdrawal(transaction_id=withdrawal.id)

        self.assertFalse(
            JournalEntry.objects.filter(transaction=withdrawal).exists()
        )

    def test_failed_withdrawal_restores_available_balance(self):
        withdrawal = self.create_pending_withdrawal()

        available_before_failure = get_wallet_available_balance(
            wallet=self.wallet,
        )
        self.assertEqual(available_before_failure, 70000)

        fail_withdrawal(transaction_id=withdrawal.id)

        available_after_failure = get_wallet_available_balance(
            wallet=self.wallet,
        )
        self.assertEqual(available_after_failure, 100000)
        
    @patch("apps.payments.withdrawal_services.create_journal_entry")
    def test_journal_posting_failure_rolls_back_withdrawal_completion(
        self,
        mock_create_journal_entry,
    ):
        withdrawal = self.create_pending_withdrawal()

        mock_create_journal_entry.side_effect = RuntimeError(
            "Simulated journal posting failure"
        )

        with self.assertRaises(RuntimeError):
            complete_withdrawal(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        self.assertEqual(
            withdrawal.status,
            TransactionStatus.PENDING,
        )
        self.assertEqual(hold.status, Hold.Status.ACTIVE)

        self.assertFalse(
            JournalEntry.objects.filter(transaction=withdrawal).exists()
        )

        self.assertEqual(
            get_wallet_balance(wallet=self.wallet),
            100000,
        )
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            70000,
        )
        
    def test_unknown_withdrawal_keeps_hold_active_without_journal_entry(self):
        withdrawal = self.create_pending_withdrawal()

        withdrawal.status = TransactionStatus.UNKNOWN
        withdrawal.save(update_fields=["status"])

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        self.assertEqual(
            withdrawal.status,
            TransactionStatus.UNKNOWN,
        )
        self.assertEqual(hold.status, Hold.Status.ACTIVE)

        self.assertFalse(
            JournalEntry.objects.filter(transaction=withdrawal).exists()
        )

        self.assertEqual(
            get_wallet_balance(wallet=self.wallet),
            100000,
        )
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            70000,
        )