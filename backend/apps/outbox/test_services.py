
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase

from apps.outbox.models import OutboxEvent
from apps.outbox.services import publish_pending_events


class PublishPendingEventsTests(TestCase):

    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_publishes_pending_events_after_commit(self, mock_dispatch):
        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={"transaction_id": "test-transaction"},
        )

        with self.captureOnCommitCallbacks(execute=True):
            published_count = publish_pending_events()

            # Callback has not executed yet.
            mock_dispatch.assert_not_called()

        self.assertEqual(published_count, 1)

        mock_dispatch.assert_called_once_with(event.id)

        event.refresh_from_db()
        self.assertIsNotNone(event.published_at)

    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_does_not_dispatch_when_transaction_rolls_back(
        self,
        mock_dispatch,
    ):
        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={"transaction_id": "test-transaction"},
        )

        with self.captureOnCommitCallbacks(execute=False):
            with self.assertRaises(RuntimeError):
                with transaction.atomic():
                    publish_pending_events()
                    raise RuntimeError("Simulated rollback")

        mock_dispatch.assert_not_called()

        event.refresh_from_db()
        self.assertIsNone(event.published_at)

    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_does_not_republish_already_published_events(
        self,
        mock_dispatch,
    ):
        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={"transaction_id": "test-transaction"},
            published_at=None,
        )

        with self.captureOnCommitCallbacks(execute=True):
            first_count = publish_pending_events()

        self.assertEqual(first_count, 1)
        mock_dispatch.assert_called_once_with(event.id)

        mock_dispatch.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            second_count = publish_pending_events()

        self.assertEqual(second_count, 0)
        mock_dispatch.assert_not_called()
