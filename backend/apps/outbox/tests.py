from unittest.mock import patch

from django.test import TestCase

from apps.outbox.models import OutboxEvent
from apps.outbox.services import publish_pending_events


class PublishPendingEventsTests(TestCase):
    @patch("apps.outbox.services.process_outbox_event.delay")
    def test_publishes_unpublished_events(self, mock_delay):
        event = OutboxEvent.objects.create(
            event_type="deposit_requested",
            payload={"transaction_id": "transaction-123"},
        )

        published_count = publish_pending_events()

        self.assertEqual(published_count, 1)
        mock_delay.assert_called_once_with(event.id)

        event.refresh_from_db()
        self.assertIsNotNone(event.published_at)

    @patch("apps.outbox.services.process_outbox_event.delay")
    def test_does_not_publish_already_published_events(self, mock_delay):
        event = OutboxEvent.objects.create(
            event_type="deposit_requested",
            payload={"transaction_id": "transaction-123"},
            published_at="2026-11-20T10:00:00Z",
        )

        published_count = publish_pending_events()

        self.assertEqual(published_count, 0)
        mock_delay.assert_not_called()

    @patch("apps.outbox.services.process_outbox_event.delay")
    def test_does_not_mark_event_published_when_broker_dispatch_fails(
        self, mock_delay
    ):
        event = OutboxEvent.objects.create(
            event_type="deposit_requested",
            payload={"transaction_id": "transaction-123"},
        )
        mock_delay.side_effect = RuntimeError("Broker unavailable")

        with self.assertRaises(RuntimeError):
            publish_pending_events()

        event.refresh_from_db()
        self.assertIsNone(event.published_at)