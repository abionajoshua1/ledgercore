from dataclasses import dataclass
from enum import StrEnum


class ProviderStatus(StrEnum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"


@dataclass(frozen=True)
class ProviderResult:
    status: ProviderStatus
    provider_reference: str
    
_simulated_payouts = {}

def initiate_payout(*, provider_reference, amount, currency):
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

    existing_payout = _simulated_payouts.get(provider_reference)

    if existing_payout is not None:
        existing_amount, existing_currency, existing_result = existing_payout

        if existing_amount != amount or existing_currency != currency:
            raise ValueError(
                "Provider reference has already been used "
                "with different payout details."
            )

        return existing_result

    result = ProviderResult(
        status=ProviderStatus.SUCCESS,
        provider_reference=provider_reference,
    )

    _simulated_payouts[provider_reference] = (
        amount,
        currency,
        result,
    )

    return result