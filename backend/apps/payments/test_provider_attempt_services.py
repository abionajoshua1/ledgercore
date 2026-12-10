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
    create_provider_attempt,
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