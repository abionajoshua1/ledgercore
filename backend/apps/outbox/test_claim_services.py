
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.outbox.models import OutboxEvent
from apps.outbox.services import (
    claim_outbox_event,
    complete_outbox_event,
    release_outbox_event,
)


class ClaimOutboxEventTests(TestCase):

    def setUp(self):
        self.event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={"transaction_id": "test-transaction"},
        )

    def test_claims_unclaimed_event(self):
        token = claim_outbox_event(event_id=self.event.id)

        self.assertIsNotNone(token)

        self.event.refresh_from_db()

        self.assertEqual(self.event.processing_token, token)
        self.assertIsNotNone(self.event.processing_started_at)
        self.assertEqual(self.event.attempts, 1)

    def test_cannot_claim_event_with_active_lease(self):
        first_token = claim_outbox_event(event_id=self.event.id)

        second_token = claim_outbox_event(event_id=self.event.id)

        self.assertIsNotNone(first_token)
        self.assertIsNone(second_token)

        self.event.refresh_from_db()
        self.assertEqual(self.event.processing_token, first_token)
        self.assertEqual(self.event.attempts, 1)

    def test_reclaims_event_with_expired_lease(self):
        old_time = timezone.now() - timedelta(minutes=10)

        OutboxEvent.objects.filter(pk=self.event.id).update(
            processing_started_at=old_time,
            processing_token="00000000-0000-0000-0000-000000000001",
        )

        new_token = claim_outbox_event(event_id=self.event.id)

        self.assertIsNotNone(new_token)

        self.event.refresh_from_db()

        self.assertEqual(self.event.processing_token, new_token)
        self.assertNotEqual(
            str(self.event.processing_token),
            "00000000-0000-0000-0000-000000000001",
        )
        self.assertEqual(self.event.attempts, 1)

    def test_does_not_claim_processed_event(self):
        self.event.processed_at = timezone.now()
        self.event.save(update_fields=["processed_at"])

        token = claim_outbox_event(event_id=self.event.id)

        self.assertIsNone(token)

    def test_does_not_claim_dead_lettered_event(self):
        self.event.dead_lettered_at = timezone.now()
        self.event.save(update_fields=["dead_lettered_at"])

        token = claim_outbox_event(event_id=self.event.id)

        self.assertIsNone(token)

    def test_returns_none_for_nonexistent_event(self):
        token = claim_outbox_event(
            event_id=999999
        )

        self.assertIsNone(token)
        
    
    def test_completes_event_with_current_token(self):
        token = claim_outbox_event(event_id=self.event.id)

        result = complete_outbox_event(
            event_id=self.event.id,
            processing_token=token,
        )

        self.assertTrue(result)

        self.event.refresh_from_db()
        self.assertIsNotNone(self.event.processed_at)
        self.assertIsNone(self.event.processing_started_at)
        self.assertIsNone(self.event.processing_token)
        self.assertEqual(self.event.last_error, "")

    def test_stale_worker_cannot_complete_reclaimed_event(self):
        old_token = claim_outbox_event(event_id=self.event.id)

        old_time = timezone.now() - timedelta(minutes=10)

        OutboxEvent.objects.filter(pk=self.event.id).update(
            processing_started_at=old_time,
        )

        new_token = claim_outbox_event(event_id=self.event.id)

        result = complete_outbox_event(
            event_id=self.event.id,
            processing_token=old_token,
        )

        self.assertFalse(result)

        self.event.refresh_from_db()
        self.assertEqual(self.event.processing_token, new_token)
        self.assertIsNone(self.event.processed_at)

    def test_releases_event_with_current_token(self):
        token = claim_outbox_event(event_id=self.event.id)

        result = release_outbox_event(
            event_id=self.event.id,
            processing_token=token,
            error="Temporary processing failure",
        )

        self.assertTrue(result)

        self.event.refresh_from_db()
        self.assertIsNone(self.event.processing_started_at)
        self.assertIsNone(self.event.processing_token)
        self.assertEqual(
            self.event.last_error,
            "Temporary processing failure",
        )
        self.assertEqual(self.event.attempts, 1)

    def test_stale_worker_cannot_release_reclaimed_event(self):
        old_token = claim_outbox_event(event_id=self.event.id)

        old_time = timezone.now() - timedelta(minutes=10)

        OutboxEvent.objects.filter(pk=self.event.id).update(
            processing_started_at=old_time,
        )

        new_token = claim_outbox_event(event_id=self.event.id)

        result = release_outbox_event(
            event_id=self.event.id,
            processing_token=old_token,
            error="Stale worker failure",
        )

        self.assertFalse(result)

        self.event.refresh_from_db()
        self.assertEqual(self.event.processing_token, new_token)
        self.assertEqual(self.event.attempts, 2)
        self.assertEqual(self.event.last_error, "")
