
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import quote

import httpx
from django.conf import settings


def _create_provider_client(*, transport=None):
    return httpx.Client(
        base_url=settings.PROVIDER_API_BASE_URL.rstrip("/"),
        timeout=10.0,
        transport=transport,
    )


class ProviderStatus(StrEnum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"


@dataclass(frozen=True)
class ProviderResult:
    status: ProviderStatus
    provider_reference: str


class ProviderError(Exception):
    """Base exception for provider communication errors."""


class ProviderTimeoutError(ProviderError):
    """The provider request timed out; its outcome may be unknown."""


class ProviderOutcomeUnknownError(ProviderError):
    """Communication failed and the payout outcome is uncertain."""


class ProviderUnavailableError(ProviderError):
    """The provider could not be reached or returned a server error."""
    
class ProviderRetryableError(ProviderError):
    """The provider returned a known transient error that is safe to retry."""


class ProviderRejectedError(ProviderError):
    """The provider rejected the request."""


class InvalidProviderResponseError(ProviderError):
    """The provider returned an unexpected response."""


class ProviderPayoutNotFoundError(ProviderError):
    """The provider has no payout record for this reference."""


class ProviderGatewayTimeoutError(ProviderError):
    """The provider gateway timed out; payout outcome may be unknown."""


def _parse_provider_response(data, expected_reference):
    if not isinstance(data, dict):
        raise InvalidProviderResponseError(
            "Provider response must be a JSON object."
        )

    if data.get("provider_reference") != expected_reference:
        raise InvalidProviderResponseError(
            "Provider returned an unexpected reference."
        )

    try:
        status = ProviderStatus(data["status"])
    except (KeyError, ValueError, TypeError) as exc:
        raise InvalidProviderResponseError(
            "Provider returned an invalid payout status."
        ) from exc

    return ProviderResult(
        status=status,
        provider_reference=expected_reference,
    )


def initiate_payout(
    *,
    provider_reference,
    amount,
    currency,
    transport=None,
):
    if not provider_reference:
        raise ValueError("Provider reference is required.")

    if type(amount) is not int or amount <= 0:
        raise ValueError("Payout amount must be a positive integer.")

    if (
        not isinstance(currency, str)
        or len(currency) != 3
        or not currency.isalpha()
    ):
        raise ValueError("Currency must be a valid three-letter code.")

    currency = currency.upper()

    try:
        with _create_provider_client(transport=transport) as client:
            response = client.post(
                "/payouts",
                json={
                    "provider_reference": provider_reference,
                    "amount": amount,
                    "currency": currency,
                },
            )
            response.raise_for_status()

    except httpx.ConnectError as exc:
        raise ProviderUnavailableError(
            "Could not establish a connection to the provider."
        ) from exc

    except httpx.TimeoutException as exc:
        raise ProviderTimeoutError(
            "Provider request timed out; payout outcome is uncertain."
        ) from exc

    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 504:
            raise ProviderGatewayTimeoutError(
                "Provider gateway timed out; payout outcome is uncertain."
            ) from exc

        if exc.response.status_code == 503:
            raise ProviderRetryableError(
                "Provider is temporarily unavailable; retry is safe."
            ) from exc

        if exc.response.status_code >= 500:
            raise ProviderOutcomeUnknownError(
                "Provider returned a server error; payout outcome is uncertain."
            ) from exc

        raise ProviderRejectedError(
            f"Provider rejected the payout request "
            f"(HTTP {exc.response.status_code})."
        ) from exc

    except httpx.RequestError as exc:
        raise ProviderOutcomeUnknownError(
            "Provider communication failed; payout outcome is uncertain."
        ) from exc

    try:
        data = response.json()
    except ValueError as exc:
        raise InvalidProviderResponseError(
            "Provider returned invalid JSON."
        ) from exc

    return _parse_provider_response(data, provider_reference)


def get_payout_status(*, provider_reference, transport=None):
    if not provider_reference:
        raise ValueError("Provider reference is required.")

    encoded_reference = quote(provider_reference, safe="")

    try:
        with _create_provider_client(transport=transport) as client:
            response = client.get(
                f"/payouts/{encoded_reference}"
            )
            response.raise_for_status()

    except httpx.TimeoutException as exc:
        raise ProviderTimeoutError(
            "Provider status request timed out; "
            "payout outcome remains uncertain."
        ) from exc

    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise ProviderPayoutNotFoundError(
                "Provider has no payout record for this reference."
            ) from exc

        if exc.response.status_code >= 500:
            raise ProviderUnavailableError(
                "Provider returned a server error while "
                "retrieving payout status."
            ) from exc

        raise ProviderRejectedError(
            f"Provider rejected the status request "
            f"(HTTP {exc.response.status_code})."
        ) from exc

    except httpx.RequestError as exc:
        raise ProviderUnavailableError(
            "Could not communicate with the provider."
        ) from exc

    try:
        data = response.json()
    except ValueError as exc:
        raise InvalidProviderResponseError(
            "Provider returned invalid JSON."
        ) from exc

    return _parse_provider_response(data, provider_reference)
