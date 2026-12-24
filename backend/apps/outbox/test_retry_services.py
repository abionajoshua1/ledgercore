
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.outbox.models import OutboxEvent, DeadLetterJob
from apps.outbox.services import (
    MAX_PROCESSING_ATTEMPTS,
    BASE_RETRY_DELAY,
    claim_outbox_event,
    schedule_outbox_retry,
    dead_letter_outbox_event,
)


class OutboxRetryServiceTests(TestCase):

    def setUp(self):
        self.event = OutboxEvent.objects.create(
            event_type="payout_requested",
            payload={"transaction_id": "test-transaction"},
            published_at=timezone.now(),
        )

        self.token = claim_outbox_event(event_id=self.event.id)

    @patch("apps.outbox.services.random.uniform", return_value=0)
    def test_schedules_retry_with_exponential_backoff(self, mock_jitter):
        before = timezone.now()

        result = schedule_outbox_retry(
            event_id=self.event.id,
            processing_token=self.token,
            error="Temporary failure",
        )

        self.assertTrue(result)

        self.event.refresh_from_db()

        self.assertEqual(self.event.last_error, "Temporary failure")
        self.assertIsNotNone(self.event.first_failed_at)
        self.assertIsNotNone(self.event.last_failed_at)
        self.assertIsNotNone(self.event.next_attempt_at)

        self.assertGreaterEqual(
            self.event.next_attempt_at,
            before + timedelta(seconds=BASE_RETRY_DELAY),
        )

        self.assertIsNone(self.event.processing_started_at)
        self.assertIsNone(self.event.processing_token)
        self.assertIsNone(self.event.published_at)
        self.assertIsNone(self.event.dead_lettered_at)

        self.assertEqual(DeadLetterJob.objects.count(), 0)

    def test_dead_letters_event_after_maximum_attempts(self):
        OutboxEvent.objects.filter(pk=self.event.id).update(
            attempts=MAX_PROCESSING_ATTEMPTS,
        )

        result = schedule_outbox_retry(
            event_id=self.event.id,
            processing_token=self.token,
            error="Retry limit reached",
        )

        self.assertTrue(result)

        self.event.refresh_from_db()

        self.assertIsNotNone(self.event.first_failed_at)
        self.assertIsNotNone(self.event.last_failed_at)
        self.assertIsNotNone(self.event.dead_lettered_at)
        self.assertIsNone(self.event.next_attempt_at)
        self.assertIsNone(self.event.processing_started_at)
        self.assertIsNone(self.event.processing_token)

        self.assertEqual(DeadLetterJob.objects.count(), 1)

        job = DeadLetterJob.objects.get(event=self.event)
        self.assertEqual(job.error, "Retry limit reached")
        self.assertEqual(job.attempts, MAX_PROCESSING_ATTEMPTS)
        self.assertEqual(
            job.task_name,
            "apps.outbox.tasks.process_outbox_event",
        )
        self.assertEqual(
            job.first_failed_at,
            self.event.first_failed_at,
        )

    def test_immediately_dead_letters_permanent_failure(self):
        result = dead_letter_outbox_event(
            event_id=self.event.id,
            processing_token=self.token,
            error="Unsupported event type",
        )

        self.assertTrue(result)

        self.event.refresh_from_db()

        self.assertIsNotNone(self.event.first_failed_at)
        self.assertIsNotNone(self.event.last_failed_at)
        self.assertIsNotNone(self.event.dead_lettered_at)
        self.assertEqual(
            self.event.last_error,
            "Unsupported event type",
        )
        self.assertIsNone(self.event.processing_started_at)
        self.assertIsNone(self.event.processing_token)
        self.assertIsNone(self.event.next_attempt_at)

        self.assertEqual(DeadLetterJob.objects.count(), 1)

    def test_stale_token_cannot_schedule_retry(self):
        result = schedule_outbox_retry(
            event_id=self.event.id,
            processing_token="00000000-0000-0000-0000-000000000001",
            error="Stale worker failure",
        )

        self.assertFalse(result)

        self.event.refresh_from_db()

        self.assertIsNone(self.event.first_failed_at)
        self.assertIsNone(self.event.next_attempt_at)
        self.assertIsNone(self.event.dead_lettered_at)
        self.assertEqual(DeadLetterJob.objects.count(), 0)

    def test_stale_token_cannot_dead_letter_event(self):
        result = dead_letter_outbox_event(
            event_id=self.event.id,
            processing_token="00000000-0000-0000-0000-000000000001",
            error="Stale worker failure",
        )

        self.assertFalse(result)

        self.event.refresh_from_db()

        self.assertIsNone(self.event.dead_lettered_at)
        self.assertEqual(DeadLetterJob.objects.count(), 0)
