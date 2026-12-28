from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.outbox.models import OutboxEvent
from apps.outbox.services import (
    claim_outbox_event,
    publish_pending_events,
)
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
        
    
    @patch("apps.payments.payout_services.process_payout")
    @patch("apps.outbox.tasks.claim_outbox_event")
    def test_claims_event_before_processing(
        self,
        mock_claim,
        mock_process_payout,
    ):
        from uuid import uuid4

        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={
                "transaction_id": "550e8400-e29b-41d4-a716-446655440000"
            },
        )
        processing_token = uuid4()
        mock_claim.return_value = processing_token

        process_outbox_event(event.id)

        mock_claim.assert_called_once_with(event_id=event.id)
        mock_process_payout.assert_called_once()
        
    
    @patch("apps.payments.payout_services.process_payout")
    @patch("apps.outbox.tasks.complete_outbox_event")
    @patch("apps.outbox.tasks.claim_outbox_event")
    def test_completes_event_after_successful_processing(
        self,
        mock_claim,
        mock_complete,
        mock_process_payout,
    ):
        from uuid import uuid4

        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={
                "transaction_id": "550e8400-e29b-41d4-a716-446655440000"
            },
        )
        processing_token = uuid4()
        mock_claim.return_value = processing_token

        process_outbox_event(event.id)

        mock_complete.assert_called_once_with(
            event_id=event.id,
            processing_token=processing_token,
        )
        
    
    @patch("apps.payments.payout_services.process_payout")
    @patch("apps.outbox.tasks.complete_outbox_event")
    @patch("apps.outbox.tasks.claim_outbox_event")
    def test_does_not_process_event_when_claim_fails(
        self,
        mock_claim,
        mock_complete,
        mock_process_payout,
    ):
        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={
                "transaction_id": "550e8400-e29b-41d4-a716-446655440000"
            },
        )
        mock_claim.return_value = None

        process_outbox_event(event.id)

        mock_process_payout.assert_not_called()
        mock_complete.assert_not_called()

    @patch("apps.outbox.tasks.schedule_outbox_retry")
    @patch("apps.outbox.tasks.complete_outbox_event")
    @patch("apps.outbox.tasks.claim_outbox_event")
    @patch("apps.payments.payout_services.process_payout")
    def test_schedules_retry_when_processing_fails(
        self,
        mock_process_payout,
        mock_claim,
        mock_complete,
        mock_schedule_retry,
    ):
        from uuid import uuid4

        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={
                "transaction_id": "550e8400-e29b-41d4-a716-446655440000"
            },
        )
        processing_token = uuid4()
        mock_claim.return_value = processing_token

        mock_process_payout.side_effect = RuntimeError(
            "Simulated processing failure"
        )

        with self.assertRaises(RuntimeError):
            process_outbox_event(event.id)

        mock_schedule_retry.assert_called_once()

        call_kwargs = mock_schedule_retry.call_args.kwargs

        self.assertEqual(call_kwargs["event_id"], event.id)
        self.assertEqual(
            call_kwargs["processing_token"],
            processing_token,
        )
        self.assertIsInstance(call_kwargs["error"], RuntimeError)
        self.assertEqual(
            str(call_kwargs["error"]),
            "Simulated processing failure",
        )
        mock_complete.assert_not_called()

    @patch("apps.outbox.tasks.schedule_outbox_retry")
    @patch("apps.outbox.tasks.complete_outbox_event")
    @patch("apps.outbox.tasks.claim_outbox_event")
    def test_schedules_retry_for_unsupported_event_type(
        self,
        mock_claim,
        mock_complete,
        mock_schedule_retry,
    ):
        from uuid import uuid4

        event = OutboxEvent.objects.create(
            event_type="unsupported_event",
            payload={},
        )
        processing_token = uuid4()
        mock_claim.return_value = processing_token

        with self.assertRaises(ValueError):
            process_outbox_event(event.id)

        mock_complete.assert_not_called()
        mock_schedule_retry.assert_called_once()

        call_kwargs = mock_schedule_retry.call_args.kwargs

        self.assertEqual(call_kwargs["event_id"], event.id)
        self.assertEqual(
            call_kwargs["processing_token"],
            processing_token,
        )
        self.assertIsInstance(call_kwargs["error"], ValueError)
        
    
    @patch("apps.payments.payout_services.process_payout")
    @patch("apps.outbox.services.dispatch_outbox_event")
    def test_recovers_event_after_worker_lease_expires(
        self,
        mock_dispatch,
        mock_process_payout,
    ):
        event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={
                "transaction_id": "550e8400-e29b-41d4-a716-446655440000"
            },
        )

        # First worker claims the event.
        processing_token = claim_outbox_event(event_id=event.id)

        self.assertIsNotNone(processing_token)

        # Simulate the worker crashing after claiming the event.
        OutboxEvent.objects.filter(pk=event.id).update(
            processing_started_at=timezone.now() - timedelta(minutes=6)
        )

        # The publisher should recover and redispatch the abandoned event.
        with self.captureOnCommitCallbacks(execute=True):
            published_count = publish_pending_events()

        self.assertEqual(published_count, 1)
        mock_dispatch.assert_called_once_with(event.id)

        # A subsequent worker processes the recovered event.
        process_outbox_event(event.id)

        mock_process_payout.assert_called_once_with(
            transaction_id="550e8400-e29b-41d4-a716-446655440000"
        )

        event.refresh_from_db()

        self.assertIsNotNone(event.processed_at)
        self.assertIsNone(event.processing_started_at)
        self.assertIsNone(event.processing_token)
        self.assertEqual(event.attempts, 2)

