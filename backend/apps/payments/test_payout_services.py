from unittest.mock import patch

from django.test import TransactionTestCase

from apps.accounting.models import (
    AccountType,
    Currency,
    EntryDirection,
    JournalEntry,
    LedgerAccount,
    OperationType,
)
from apps.accounting.services import create_journal_entry
from apps.payments.models import (
    ProviderAttempt,
    ProviderAttemptStatus,
    Transaction,
    TransactionStatus,
)
from apps.payments.payout_services import process_payout
from apps.payments.provider_attempt_services import (
    complete_provider_attempt,
    create_provider_attempt,
)
from apps.payments.services import create_transaction
from apps.payments.transaction_services import transition_transaction
from apps.payments.withdrawal_services import (
    initiate_withdrawal,
)
from apps.users.models import User
from apps.wallets.models import Hold
from apps.wallets.services import (
    create_wallet,
    get_wallet_available_balance,
    get_wallet_balance,
)


class PayoutOrchestrationTests(TransactionTestCase):

    def setUp(self):
        self.user = User.objects.create_user(
            username="payout_test_user",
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
            account_code="SETTLEMENT-PAYOUT-NGN",
            account_name="NGN Payout Settlement Account",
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
            description="Payout orchestration test funding",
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

    def create_pending_withdrawal(self):
        response_body, replayed = initiate_withdrawal(
            user=self.user,
            wallet_id=self.wallet.id,
            amount=30000,
            currency="NGN",
            idempotency_key="payout-orchestration-001",
            path="/v1/withdrawals",
        )

        self.assertFalse(replayed)

        return Transaction.objects.get(id=response_body["id"])
    
    def create_recoverable_withdrawal(self, *, unknown=False):
        withdrawal = self.create_pending_withdrawal()

        withdrawal = transition_transaction(
            transaction_id=withdrawal.id,
            expected_status=TransactionStatus.PENDING,
            new_status=TransactionStatus.PROCESSING,
        )

        attempt = create_provider_attempt(
            transaction_id=withdrawal.id,
        )

        if unknown:
            complete_provider_attempt(
                attempt_id=attempt.id,
                status=ProviderAttemptStatus.UNKNOWN,
                error_message="Original payout outcome was unknown.",
            )

            withdrawal = transition_transaction(
                transaction_id=withdrawal.id,
                expected_status=TransactionStatus.PROCESSING,
                new_status=TransactionStatus.UNKNOWN,
            )

        return withdrawal, attempt
    
    @patch("apps.payments.payout_services.initiate_payout")
    def test_successful_payout_completes_withdrawal(self, mock_initiate_payout):
        from apps.payments.payout_services import process_payout
        from apps.payments.providers import ProviderResult, ProviderStatus

        withdrawal = self.create_pending_withdrawal()

        mock_initiate_payout.return_value = ProviderResult(
            status=ProviderStatus.SUCCESS,
            provider_reference=withdrawal.provider_reference,
        )

        process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)
        attempt = ProviderAttempt.objects.get(transaction=withdrawal)

        self.assertEqual(
            withdrawal.status,
            TransactionStatus.COMPLETED,
        )
        self.assertEqual(
            attempt.status,
            ProviderAttemptStatus.SUCCEEDED,
        )
        self.assertEqual(hold.status, Hold.Status.CAPTURED)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            1,
        )
        self.assertEqual(
            get_wallet_balance(wallet=self.wallet),
            70000,
        )
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            70000,
        )

        mock_initiate_payout.assert_called_once()
        
    @patch("apps.payments.payout_services.initiate_payout")
    def test_rejected_payout_fails_withdrawal_and_releases_hold(
        self,
        mock_initiate_payout,
    ):
        from apps.payments.payout_services import process_payout
        from apps.payments.providers import ProviderRejectedError

        withdrawal = self.create_pending_withdrawal()

        mock_initiate_payout.side_effect = ProviderRejectedError(
            "Provider rejected the payout."
        )

        process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)
        attempt = ProviderAttempt.objects.get(transaction=withdrawal)

        self.assertEqual(withdrawal.status, TransactionStatus.FAILED)
        self.assertEqual(attempt.status, ProviderAttemptStatus.FAILED)
        self.assertEqual(hold.status, Hold.Status.RELEASED)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            0,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 100000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            100000,
        )

        mock_initiate_payout.assert_called_once()
        
    @patch("apps.payments.payout_services.initiate_payout")
    def test_gateway_timeout_marks_payout_unknown(
        self,
        mock_initiate_payout,
    ):
        from apps.payments.payout_services import process_payout
        from apps.payments.providers import ProviderGatewayTimeoutError

        withdrawal = self.create_pending_withdrawal()

        mock_initiate_payout.side_effect = ProviderGatewayTimeoutError(
            "Provider gateway timed out."
        )

        process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)
        attempt = ProviderAttempt.objects.get(transaction=withdrawal)

        self.assertEqual(
            withdrawal.status,
            TransactionStatus.UNKNOWN,
        )
        self.assertEqual(
            attempt.status,
            ProviderAttemptStatus.UNKNOWN,
        )
        self.assertEqual(hold.status, Hold.Status.ACTIVE)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            0,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 100000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            70000,
        )

        mock_initiate_payout.assert_called_once()
        
    @patch("apps.payments.payout_services.initiate_payout")
    def test_retryable_provider_error_retries_payout(
        self,
        mock_initiate_payout,
    ):
        from apps.payments.providers import (
            ProviderResult,
            ProviderRetryableError,
            ProviderStatus,
        )

        mock_initiate_payout.side_effect = [
            ProviderRetryableError("Provider temporarily unavailable."),
            ProviderResult(
                status=ProviderStatus.SUCCESS,
                provider_reference="SIM-WD-test",
            ),
        ]

        withdrawal = self.create_pending_withdrawal()

        result = process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()

        attempts = ProviderAttempt.objects.filter(
            transaction=withdrawal,
        ).order_by("attempt_number")

        completed_withdrawal, journal_entry = result

        self.assertEqual(
            completed_withdrawal.status,
            TransactionStatus.COMPLETED,
        )
        self.assertIsNotNone(journal_entry)
        self.assertEqual(withdrawal.status, TransactionStatus.COMPLETED)
        self.assertEqual(attempts.count(), 2)

        first_attempt, second_attempt = attempts

        self.assertEqual(
            first_attempt.status,
            ProviderAttemptStatus.FAILED,
        )
        self.assertEqual(
            second_attempt.status,
            ProviderAttemptStatus.SUCCEEDED,
        )

        self.assertEqual(
            mock_initiate_payout.call_count,
            2,
        )

        self.assertEqual(
            mock_initiate_payout.call_args_list[0].kwargs["provider_reference"],
            mock_initiate_payout.call_args_list[1].kwargs["provider_reference"],
        )
        
    @patch("apps.payments.payout_services.initiate_payout")
    def test_retry_timeout_marks_payout_unknown(
        self,
        mock_initiate_payout,
    ):
        from apps.payments.payout_services import process_payout
        from apps.payments.providers import (
            ProviderRetryableError,
            ProviderTimeoutError,
        )

        withdrawal = self.create_pending_withdrawal()

        mock_initiate_payout.side_effect = [
            ProviderRetryableError("Provider temporarily unavailable."),
            ProviderTimeoutError("Retry request timed out."),
        ]

        process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        attempts = ProviderAttempt.objects.filter(
            transaction=withdrawal,
        ).order_by("attempt_number")

        self.assertEqual(
            withdrawal.status,
            TransactionStatus.UNKNOWN,
        )
        self.assertEqual(
            attempts.count(),
            2,
        )
        self.assertEqual(
            attempts[0].status,
            ProviderAttemptStatus.FAILED,
        )
        self.assertEqual(
            attempts[1].status,
            ProviderAttemptStatus.UNKNOWN,
        )
        self.assertEqual(hold.status, Hold.Status.ACTIVE)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            0,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 100000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            70000,
        )

        self.assertEqual(mock_initiate_payout.call_count, 2)
        
    @patch("apps.payments.payout_services.initiate_payout")
    def test_second_retryable_error_marks_payout_unknown(
        self,
        mock_initiate_payout,
    ):
        from apps.payments.payout_services import process_payout
        from apps.payments.providers import ProviderRetryableError

        withdrawal = self.create_pending_withdrawal()

        mock_initiate_payout.side_effect = [
            ProviderRetryableError("First request returned 503."),
            ProviderRetryableError("Retry request also returned 503."),
        ]

        process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        attempts = ProviderAttempt.objects.filter(
            transaction=withdrawal,
        ).order_by("attempt_number")

        self.assertEqual(withdrawal.status, TransactionStatus.UNKNOWN)
        self.assertEqual(attempts.count(), 2)

        self.assertEqual(
            attempts[0].status,
            ProviderAttemptStatus.FAILED,
        )
        self.assertEqual(
            attempts[1].status,
            ProviderAttemptStatus.UNKNOWN,
        )

        self.assertEqual(hold.status, Hold.Status.ACTIVE)
        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            0,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 100000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            70000,
        )

        self.assertEqual(mock_initiate_payout.call_count, 2)
        
    @patch("apps.payments.payout_services.initiate_payout")
    def test_provider_failed_response_fails_withdrawal(
        self,
        mock_initiate_payout,
    ):
        from apps.payments.payout_services import process_payout
        from apps.payments.providers import ProviderResult, ProviderStatus

        withdrawal = self.create_pending_withdrawal()

        mock_initiate_payout.return_value = ProviderResult(
            status=ProviderStatus.FAILED,
            provider_reference=withdrawal.provider_reference,
        )

        result = process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)
        attempt = ProviderAttempt.objects.get(transaction=withdrawal)

        self.assertEqual(result.status, TransactionStatus.FAILED)
        self.assertEqual(withdrawal.status, TransactionStatus.FAILED)
        self.assertEqual(attempt.status, ProviderAttemptStatus.FAILED)
        self.assertEqual(hold.status, Hold.Status.RELEASED)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            0,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 100000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            100000,
        )

        mock_initiate_payout.assert_called_once()
        
    @patch("apps.payments.payout_services.initiate_payout")
    def test_retry_provider_failed_response_fails_withdrawal(
        self,
        mock_initiate_payout,
    ):
        from apps.payments.payout_services import process_payout
        from apps.payments.providers import (
            ProviderResult,
            ProviderRetryableError,
            ProviderStatus,
        )

        withdrawal = self.create_pending_withdrawal()

        mock_initiate_payout.side_effect = [
            ProviderRetryableError("First request returned 503."),
            ProviderResult(
                status=ProviderStatus.FAILED,
                provider_reference=withdrawal.provider_reference,
            ),
        ]

        result = process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        attempts = ProviderAttempt.objects.filter(
            transaction=withdrawal,
        ).order_by("attempt_number")

        self.assertEqual(result.status, TransactionStatus.FAILED)
        self.assertEqual(withdrawal.status, TransactionStatus.FAILED)

        self.assertEqual(attempts.count(), 2)
        self.assertEqual(
            attempts[0].status,
            ProviderAttemptStatus.FAILED,
        )
        self.assertEqual(
            attempts[1].status,
            ProviderAttemptStatus.FAILED,
        )

        self.assertEqual(hold.status, Hold.Status.RELEASED)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            0,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 100000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            100000,
        )

        self.assertEqual(mock_initiate_payout.call_count, 2)
        
    @patch("apps.payments.payout_services.initiate_payout")
    @patch("apps.payments.payout_services.get_payout_status")
    def test_reconciles_processing_withdrawal_after_provider_success(
        self,
        mock_get_status,
        mock_initiate,
    ):
        from apps.payments.providers import ProviderResult, ProviderStatus

        withdrawal, attempt = self.create_recoverable_withdrawal()

        mock_get_status.return_value = ProviderResult(
            status=ProviderStatus.SUCCESS,
            provider_reference=withdrawal.provider_reference,
        )

        result = process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        attempt.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        self.assertEqual(withdrawal.status, TransactionStatus.COMPLETED)
        self.assertEqual(attempt.status, ProviderAttemptStatus.SUCCEEDED)
        self.assertEqual(hold.status, Hold.Status.CAPTURED)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            1,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 70000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            70000,
        )

        mock_get_status.assert_called_once_with(
            provider_reference=withdrawal.provider_reference,
        )
        mock_initiate.assert_not_called()
        
        
    @patch("apps.payments.payout_services.initiate_payout")
    @patch("apps.payments.payout_services.get_payout_status")
    def test_reconciles_unknown_withdrawal_after_provider_success(
        self,
        mock_get_status,
        mock_initiate,
    ):
        from apps.payments.providers import ProviderResult, ProviderStatus

        withdrawal, attempt = self.create_recoverable_withdrawal(
            unknown=True,
        )

        mock_get_status.return_value = ProviderResult(
            status=ProviderStatus.SUCCESS,
            provider_reference=withdrawal.provider_reference,
        )

        process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        attempt.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        self.assertEqual(withdrawal.status, TransactionStatus.COMPLETED)
        self.assertEqual(attempt.status, ProviderAttemptStatus.SUCCEEDED)
        self.assertEqual(hold.status, Hold.Status.CAPTURED)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            1,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 70000)

        mock_get_status.assert_called_once()
        mock_initiate.assert_not_called()
        
        
    @patch("apps.payments.payout_services.initiate_payout")
    @patch("apps.payments.payout_services.get_payout_status")
    def test_reconciles_unknown_withdrawal_after_provider_failure(
        self,
        mock_get_status,
        mock_initiate,
    ):
        from apps.payments.providers import ProviderResult, ProviderStatus

        withdrawal, attempt = self.create_recoverable_withdrawal(
            unknown=True,
        )

        mock_get_status.return_value = ProviderResult(
            status=ProviderStatus.FAILED,
            provider_reference=withdrawal.provider_reference,
        )

        process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        attempt.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        self.assertEqual(withdrawal.status, TransactionStatus.FAILED)
        self.assertEqual(attempt.status, ProviderAttemptStatus.FAILED)
        self.assertEqual(hold.status, Hold.Status.RELEASED)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            0,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 100000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            100000,
        )

        mock_get_status.assert_called_once()
        mock_initiate.assert_not_called()
        
    @patch("apps.payments.payout_services.initiate_payout")
    @patch("apps.payments.payout_services.get_payout_status")
    def test_reconciliation_failure_keeps_withdrawal_unknown(
        self,
        mock_get_status,
        mock_initiate,
    ):
        from apps.payments.providers import ProviderUnavailableError

        withdrawal, attempt = self.create_recoverable_withdrawal()

        mock_get_status.side_effect = ProviderUnavailableError(
            "Provider is unavailable."
        )

        with self.assertRaises(ProviderUnavailableError):
            process_payout(transaction_id=withdrawal.id)

        withdrawal.refresh_from_db()
        attempt.refresh_from_db()
        hold = Hold.objects.get(transaction=withdrawal)

        self.assertEqual(withdrawal.status, TransactionStatus.UNKNOWN)
        self.assertEqual(attempt.status, ProviderAttemptStatus.UNKNOWN)
        self.assertEqual(hold.status, Hold.Status.ACTIVE)

        self.assertEqual(
            JournalEntry.objects.filter(transaction=withdrawal).count(),
            0,
        )
        self.assertEqual(get_wallet_balance(wallet=self.wallet), 100000)
        self.assertEqual(
            get_wallet_available_balance(wallet=self.wallet),
            70000,
        )

        mock_get_status.assert_called_once()
        mock_initiate.assert_not_called()