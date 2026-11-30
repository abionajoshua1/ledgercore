import hashlib
import secrets
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.users.models import EmailVerificationToken


EMAIL_VERIFICATION_EXPIRY_MINUTES = 30


class InvalidEmailVerificationToken(Exception):
    pass


def hash_verification_token(raw_token):
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


@transaction.atomic
def create_email_verification_token(user):
    now = timezone.now()

    EmailVerificationToken.objects.filter(
        user=user,
        used_at__isnull=True,
        revoked_at__isnull=True,
    ).update(revoked_at=now)

    raw_token = secrets.token_urlsafe(32)

    verification_token = EmailVerificationToken.objects.create(
        user=user,
        token_hash=hash_verification_token(raw_token),
        expires_at=now + timedelta(
            minutes=EMAIL_VERIFICATION_EXPIRY_MINUTES
        ),
    )

    return raw_token, verification_token


@transaction.atomic
def verify_email_token(raw_token):
    if not raw_token:
        raise InvalidEmailVerificationToken

    token_hash = hash_verification_token(raw_token)

    try:
        verification_token = (
            EmailVerificationToken.objects
            .select_for_update()
            .select_related("user")
            .get(token_hash=token_hash)
        )
    except EmailVerificationToken.DoesNotExist:
        raise InvalidEmailVerificationToken

    now = timezone.now()

    if (
        verification_token.used_at is not None
        or verification_token.revoked_at is not None
        or verification_token.expires_at <= now
    ):
        raise InvalidEmailVerificationToken

    user = verification_token.user

    verification_token.used_at = now
    verification_token.save(update_fields=["used_at"])

    user.is_active = True
    user.save(update_fields=["is_active"])

    EmailVerificationToken.objects.filter(
        user=user,
        used_at__isnull=True,
        revoked_at__isnull=True,
    ).exclude(pk=verification_token.pk).update(revoked_at=now)

    return user