
import json

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.accounting.models import (
    AccountType,
    Currency,
    EntryDirection,
    JournalEntry,
    LedgerAccount,
    OperationType,
)
from apps.audit.models import AuditEvent
from apps.payments.deposit_services import DepositNotPendingError, confirm_late_deposit
from apps.payments.models import (
    Transaction,
    TransactionStatus,
    WebhookEvent,
    WebhookEventStatus,
)
from apps.payments.services import create_transaction
from apps.payments.webhook_services import process_webhook_event
from apps.wallets.services import create_wallet


class WebhookProcessingTests(TestCase):

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="webhook_test_user",
            password="test-password",
        )

        self.currency = Currency.objects.create(
            currency_code="NGN",
            currency_name="Nigerian Naira",
            minor_unit_exponent=2,
        )
        
        self.settlement_account = LedgerAccount.objects.create(
            account_code="SETTLEMENT_NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.currency,
            is_system=True,
            is_active=True,
        )

        self.wallet = create_wallet(
            user=self.user,
            currency=self.currency,
        )

        self.deposit = create_transaction(
            type=OperationType.DEPOSIT,
            amount=15000,
            currency=self.currency,
            destination_wallet=self.wallet,
        )

        self.deposit.provider_reference = "SIM-DEP-WEBHOOK-001"
        self.deposit.save(update_fields=["provider_reference"])

    def create_webhook_event(
        self,
        *,
        event_id="provider-event-001",
        provider_reference="SIM-DEP-WEBHOOK-001",
        status="SUCCESS",
        amount=15000,
        currency="NGN",
    ):
        return WebhookEvent.objects.create(
            provider_event_id=event_id,
            provider_reference=provider_reference,
            raw_payload=json.dumps({
                "provider_reference": provider_reference,
                "status": status,
                "amount": amount,
                "currency": currency,
            }).encode(),
        )

    def test_quarantines_unknown_provider_reference(self):
        event = self.create_webhook_event(
            provider_reference="UNKNOWN-REFERENCE",
        )

        processed_event = process_webhook_event(
            event_id=event.id,
        )

        self.assertEqual(
            processed_event.status,
            WebhookEventStatus.QUARANTINED,
        )
        self.assertIsNone(processed_event.transaction)
        self.assertIsNotNone(processed_event.processed_at)

    def test_quarantines_mismatched_amount(self):
        event = self.create_webhook_event(amount=20000)

        processed_event = process_webhook_event(
            event_id=event.id,
        )

        self.assertEqual(
            processed_event.status,
            WebhookEventStatus.QUARANTINED,
        )
        self.assertEqual(
            processed_event.transaction,
            self.deposit,
        )

    def test_quarantines_mismatched_currency(self):
        event = self.create_webhook_event(currency="USD")

        processed_event = process_webhook_event(
            event_id=event.id,
        )

        self.assertEqual(
            processed_event.status,
            WebhookEventStatus.QUARANTINED,
        )
        self.assertEqual(
            processed_event.transaction,
            self.deposit,
        )
        
    def test_successful_webhook_settles_pending_deposit(self):
        event = self.create_webhook_event()

        processed_event = process_webhook_event(
            event_id=event.id,
        )

        self.deposit.refresh_from_db()

        self.assertEqual(
            self.deposit.status,
            TransactionStatus.COMPLETED,
        )
        self.assertEqual(
            processed_event.status,
            WebhookEventStatus.PROCESSED,
        )
        self.assertEqual(
            processed_event.transaction,
            self.deposit,
        )
        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=self.deposit,
            ).count(),
            1,
        )
        
    def test_failed_webhook_fails_pending_deposit(self):
        event = self.create_webhook_event(
            event_id="provider-event-failed",
            status="FAILED",
        )

        processed_event = process_webhook_event(
            event_id=event.id,
        )

        self.deposit.refresh_from_db()

        self.assertEqual(
            self.deposit.status,
            TransactionStatus.FAILED,
        )
        self.assertEqual(
            processed_event.status,
            WebhookEventStatus.PROCESSED,
        )
        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=self.deposit,
            ).count(),
            0,
        )
        
    def test_duplicate_success_notifications_do_not_duplicate_settlement(self):
        first_event = self.create_webhook_event(
            event_id="provider-event-success-001",
        )
        second_event = self.create_webhook_event(
            event_id="provider-event-success-002",
        )

        first_processed = process_webhook_event(
            event_id=first_event.id,
        )
        second_processed = process_webhook_event(
            event_id=second_event.id,
        )

        self.deposit.refresh_from_db()

        self.assertEqual(
            self.deposit.status,
            TransactionStatus.COMPLETED,
        )
        self.assertEqual(
            first_processed.status,
            WebhookEventStatus.PROCESSED,
        )
        self.assertEqual(
            second_processed.status,
            WebhookEventStatus.PROCESSED,
        )
        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=self.deposit,
            ).count(),
            1,
        )

class LateDepositSettlementTests(TestCase):

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="late_deposit_user",
            password="test-password",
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
            account_code="SETTLEMENT_NGN",
            account_name="NGN Settlement Account",
            account_type=AccountType.ASSET,
            currency=self.currency,
            is_system=True,
            is_active=True,
        )

        self.deposit = create_transaction(
            type=OperationType.DEPOSIT,
            amount=15000,
            currency=self.currency,
            destination_wallet=self.wallet,
        )

        self.deposit.status = TransactionStatus.EXPIRED
        self.deposit.save(update_fields=["status"])

    def test_late_deposit_is_credited_and_audited(self):
        deposit, journal_entry = confirm_late_deposit(
            transaction_id=self.deposit.id,
        )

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

        self.assertEqual(journal_entry.lines.count(), 2)

        self.assertTrue(
            AuditEvent.objects.filter(
                actor=None,
                action="late_deposit_confirmed",
                detail__resource_id=str(deposit.id),
            ).exists()
        )

    def test_late_deposit_cannot_be_settled_twice(self):
        confirm_late_deposit(transaction_id=self.deposit.id)

        with self.assertRaises(DepositNotPendingError):
            confirm_late_deposit(transaction_id=self.deposit.id)

        self.assertEqual(
            JournalEntry.objects.filter(
                transaction=self.deposit,
            ).count(),
            1,
        )
