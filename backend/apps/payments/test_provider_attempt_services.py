from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase

from apps.accounting.models import Currency, OperationType
from apps.payments.models import (
    ProviderAttempt,
    ProviderAttemptStatus,
    Transaction,
    TransactionStatus,
)
from apps.payments.provider_attempt_services import (
    InvalidProviderAttemptError,
    complete_provider_attempt,
    create_provider_attempt,
    resolve_provider_attempt,
)
from apps.payments.services import create_transaction


class ProviderAttemptServiceTests(TestCase):
    def setUp(self):
        self.currency = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )

        self.withdrawal = create_transaction(
            type=OperationType.WITHDRAWAL,
            amount=5000,
            currency=self.currency,
            status=TransactionStatus.PENDING,
        )
        
    def test_creates_first_provider_attempt(self):
        attempt = create_provider_attempt(
            transaction_id=self.withdrawal.id,
        )

        self.assertEqual(attempt.transaction, self.withdrawal)
        self.assertEqual(attempt.attempt_number, 1)
        self.assertEqual(attempt.status, ProviderAttemptStatus.STARTED)

        self.assertEqual(
            ProviderAttempt.objects.filter(
                transaction=self.withdrawal,
            ).count(),
            1,
        )
        
    def test_assigns_sequential_attempt_numbers(self):
        first_attempt = create_provider_attempt(
            transaction_id=self.withdrawal.id,
        )

        second_attempt = create_provider_attempt(
            transaction_id=self.withdrawal.id,
        )

        self.assertEqual(first_attempt.attempt_number, 1)
        self.assertEqual(second_attempt.attempt_number, 2)

        self.assertEqual(
            ProviderAttempt.objects.filter(
                transaction=self.withdrawal,
            ).count(),
            2,
        )
        
    def test_rejects_deposit_transaction(self):
        deposit = create_transaction(
            type=OperationType.DEPOSIT,
            amount=5000,
            currency=self.currency,
            status=TransactionStatus.PENDING,
        )

        with self.assertRaises(InvalidProviderAttemptError):
            create_provider_attempt(
                transaction_id=deposit.id,
            )

        self.assertEqual(
            ProviderAttempt.objects.filter(
                transaction=deposit,
            ).count(),
            0,
        )
        
    def test_rejects_completed_withdrawal(self):
        self.withdrawal.status = TransactionStatus.COMPLETED
        self.withdrawal.save(update_fields=["status"])

        with self.assertRaises(InvalidProviderAttemptError):
            create_provider_attempt(
                transaction_id=self.withdrawal.id,
            )

        self.assertEqual(
            ProviderAttempt.objects.filter(
                transaction=self.withdrawal,
            ).count(),
            0,
        )
        
    def test_rejects_failed_withdrawal(self):
        self.withdrawal.status = TransactionStatus.FAILED
        self.withdrawal.save(update_fields=["status"])

        with self.assertRaises(InvalidProviderAttemptError):
            create_provider_attempt(
                transaction_id=self.withdrawal.id,
            )

        self.assertEqual(
            ProviderAttempt.objects.filter(
                transaction=self.withdrawal,
            ).count(),
            0,
        )
        
    def test_raises_when_transaction_does_not_exist(self):
        with self.assertRaises(Transaction.DoesNotExist):
            create_provider_attempt(
                transaction_id="00000000-0000-0000-0000-000000000000",
            )
            
class ProviderAttemptConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.currency = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )

        self.withdrawal = create_transaction(
            type=OperationType.WITHDRAWAL,
            amount=5000,
            currency=self.currency,
            status=TransactionStatus.PENDING,
        )

    def test_concurrent_workers_receive_unique_attempt_numbers(self):
        barrier = Barrier(2)

        def create_attempt():
            close_old_connections()

            try:
                barrier.wait()

                attempt = create_provider_attempt(
                    transaction_id=self.withdrawal.id,
                )

                return attempt.attempt_number

            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(create_attempt),
                executor.submit(create_attempt),
            ]

            attempt_numbers = [
                future.result() for future in futures
            ]

        self.assertCountEqual(attempt_numbers, [1, 2])

        self.assertEqual(
            ProviderAttempt.objects.filter(
                transaction=self.withdrawal,
            ).count(),
            2,
        )
        
class ProviderAttemptReconciliationTests(TestCase):
    def setUp(self):
        self.currency = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )

        self.withdrawal = create_transaction(
            type=OperationType.WITHDRAWAL,
            amount=5000,
            currency=self.currency,
            status=TransactionStatus.PROCESSING,
        )

        self.attempt = create_provider_attempt(
            transaction_id=self.withdrawal.id,
        )

        complete_provider_attempt(
            attempt_id=self.attempt.id,
            status=ProviderAttemptStatus.UNKNOWN,
            http_status_code=504,
            error_message="Provider gateway timed out.",
        )

        self.withdrawal.status = TransactionStatus.UNKNOWN
        self.withdrawal.save(update_fields=["status"])

    def test_resolves_unknown_attempt_as_succeeded(self):
        resolved = resolve_provider_attempt(
            attempt_id=self.attempt.id,
            status=ProviderAttemptStatus.SUCCEEDED,
            http_status_code=200,
        )

        self.assertEqual(
            resolved.status,
            ProviderAttemptStatus.SUCCEEDED,
        )
        self.assertEqual(resolved.http_status_code, 200)
        self.assertIsNotNone(resolved.completed_at)

        self.assertEqual(
            ProviderAttempt.objects.filter(
                transaction=self.withdrawal,
            ).count(),
            1,
        )

    def test_resolves_unknown_attempt_as_failed(self):
        resolved = resolve_provider_attempt(
            attempt_id=self.attempt.id,
            status=ProviderAttemptStatus.FAILED,
            http_status_code=200,
        )

        self.assertEqual(
            resolved.status,
            ProviderAttemptStatus.FAILED,
        )

        self.assertEqual(
            ProviderAttempt.objects.filter(
                transaction=self.withdrawal,
            ).count(),
            1,
        )

    def test_rejects_started_attempt(self):
        processing_withdrawal = create_transaction(
            type=OperationType.WITHDRAWAL,
            amount=3000,
            currency=self.currency,
            status=TransactionStatus.PROCESSING,
        )

        started_attempt = create_provider_attempt(
            transaction_id=processing_withdrawal.id,
        )

        with self.assertRaises(InvalidProviderAttemptError):
            resolve_provider_attempt(
                attempt_id=started_attempt.id,
                status=ProviderAttemptStatus.SUCCEEDED,
            )

    def test_rejects_invalid_resolution_status(self):
        with self.assertRaises(InvalidProviderAttemptError):
            resolve_provider_attempt(
                attempt_id=self.attempt.id,
                status=ProviderAttemptStatus.STARTED,
            )

    def test_rejects_resolving_attempt_twice(self):
        resolve_provider_attempt(
            attempt_id=self.attempt.id,
            status=ProviderAttemptStatus.SUCCEEDED,
        )

        with self.assertRaises(InvalidProviderAttemptError):
            resolve_provider_attempt(
                attempt_id=self.attempt.id,
                status=ProviderAttemptStatus.FAILED,
            )