
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.outbox.models import OutboxEvent
from apps.outbox.services import publish_pending_events


class PublishPendingEventsTests(TestCase):

    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_publishes_unpublished_events_after_commit(self, mock_dispatch):
        event = OutboxEvent.objects.create(
            event_type="deposit_requested",
            payload={"transaction_id": "transaction-123"},
        )

        with self.captureOnCommitCallbacks(execute=True):
            published_count = publish_pending_events()

            mock_dispatch.assert_not_called()

        self.assertEqual(published_count, 1)
        mock_dispatch.assert_called_once_with(event.id)

        event.refresh_from_db()
        self.assertIsNotNone(event.published_at)

    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_does_not_publish_already_published_events(self, mock_dispatch):
        event = OutboxEvent.objects.create(
            event_type="deposit_requested",
            payload={"transaction_id": "transaction-123"},
            published_at=timezone.now() - timedelta(minutes=1),
        )

        with self.captureOnCommitCallbacks(execute=True):
            published_count = publish_pending_events()

        self.assertEqual(published_count, 0)
        mock_dispatch.assert_not_called()

    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_does_not_mark_event_published_when_broker_dispatch_fails(
        self,
        mock_dispatch,
    ):
        event = OutboxEvent.objects.create(
            event_type="deposit_requested",
            payload={"transaction_id": "transaction-123"},
        )

        mock_dispatch.side_effect = RuntimeError("Broker unavailable")

        with self.assertRaises(RuntimeError):
            with self.captureOnCommitCallbacks(execute=True):
                publish_pending_events()

        event.refresh_from_db()
        self.assertIsNone(event.published_at)
        
    
    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_republishes_event_with_expired_processing_lease(
        self,
        mock_dispatch,
    ):
        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={"transaction_id": "transaction-123"},
            published_at=timezone.now() - timedelta(minutes=10),
            processing_started_at=timezone.now() - timedelta(minutes=6),
        )

        with self.captureOnCommitCallbacks(execute=True):
            published_count = publish_pending_events()

        self.assertEqual(published_count, 1)
        mock_dispatch.assert_called_once_with(event.id)

    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_does_not_republish_event_with_active_processing_lease(
        self,
        mock_dispatch,
    ):
        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={"transaction_id": "transaction-123"},
            published_at=timezone.now() - timedelta(minutes=2),
            processing_started_at=timezone.now() - timedelta(minutes=1),
        )

        with self.captureOnCommitCallbacks(execute=True):
            published_count = publish_pending_events()

        self.assertEqual(published_count, 0)
        mock_dispatch.assert_not_called()

