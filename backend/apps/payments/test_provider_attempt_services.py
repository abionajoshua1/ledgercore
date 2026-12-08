from django.test import TestCase

from apps.accounting.models import Currency, OperationType
from apps.payments.models import (
    ProviderAttempt,
    ProviderAttemptStatus,
    Transaction,
    TransactionStatus,
)
from apps.payments.services import create_transaction
from apps.payments.provider_attempt_services import (
    create_provider_attempt,
    InvalidProviderAttemptError,
)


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