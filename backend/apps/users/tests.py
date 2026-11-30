from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.users.models import User, EmailVerificationToken
from apps.users.services import (
    InvalidEmailVerificationToken,
    create_email_verification_token,
    verify_email_token,
)


class EmailVerificationServiceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="testcustomer",
            email="customer@example.com",
            password="test-password-123",
            is_active=False,
        )

    def test_creates_token_and_stores_only_hash(self):
        raw_token, verification_token = (
            create_email_verification_token(self.user)
        )

        self.assertTrue(raw_token)
        self.assertNotEqual(
            verification_token.token_hash,
            raw_token,
        )
        self.assertEqual(len(verification_token.token_hash), 64)
        self.assertFalse(self.user.is_active)

        expected_expiry = (
            verification_token.created_at
            + timedelta(minutes=30)
        )

        self.assertAlmostEqual(
            verification_token.expires_at.timestamp(),
            expected_expiry.timestamp(),
            delta=2,
        )

    def test_successfully_verifies_email_and_activates_user(self):
        raw_token, verification_token = (
            create_email_verification_token(self.user)
        )

        verified_user = verify_email_token(raw_token)

        self.user.refresh_from_db()
        verification_token.refresh_from_db()

        self.assertEqual(verified_user.pk, self.user.pk)
        self.assertTrue(self.user.is_active)
        self.assertIsNotNone(verification_token.used_at)

    def test_rejects_reused_token(self):
        raw_token, _ = create_email_verification_token(self.user)

        verify_email_token(raw_token)

        with self.assertRaises(InvalidEmailVerificationToken):
            verify_email_token(raw_token)

    def test_rejects_expired_token(self):
        raw_token, verification_token = (
            create_email_verification_token(self.user)
        )

        EmailVerificationToken.objects.filter(
            pk=verification_token.pk
        ).update(expires_at=timezone.now() - timedelta(minutes=1))

        with self.assertRaises(InvalidEmailVerificationToken):
            verify_email_token(raw_token)

        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_rejects_revoked_token(self):
        raw_token, verification_token = (
            create_email_verification_token(self.user)
        )

        EmailVerificationToken.objects.filter(
            pk=verification_token.pk
        ).update(revoked_at=timezone.now())

        with self.assertRaises(InvalidEmailVerificationToken):
            verify_email_token(raw_token)

        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)

    def test_new_token_revokes_previous_unused_token(self):
        first_raw_token, first_token = (
            create_email_verification_token(self.user)
        )

        second_raw_token, second_token = (
            create_email_verification_token(self.user)
        )

        first_token.refresh_from_db()

        self.assertIsNotNone(first_token.revoked_at)
        self.assertIsNone(second_token.revoked_at)

        with self.assertRaises(InvalidEmailVerificationToken):
            verify_email_token(first_raw_token)

        verified_user = verify_email_token(second_raw_token)

        self.assertEqual(verified_user.pk, self.user.pk)

    def test_rejects_empty_token(self):
        with self.assertRaises(InvalidEmailVerificationToken):
            verify_email_token("")