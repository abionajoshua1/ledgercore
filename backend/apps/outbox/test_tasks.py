from unittest.mock import patch

from django.test import TestCase

from apps.outbox.models import OutboxEvent
from apps.outbox.tasks import process_outbox_event


class ProcessOutboxEventTests(TestCase):
    @patch("apps.payments.payout_services.process_payout")
    def test_processes_payout_requested_event(self, mock_process_payout):
        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={
                "transaction_id": "550e8400-e29b-41d4-a716-446655440000"
            },
        )

        process_outbox_event(event.id)

        mock_process_payout.assert_called_once_with(
            transaction_id="550e8400-e29b-41d4-a716-446655440000"
        )
