
import logging

logger = logging.getLogger(__name__)


def dispatch_transfer_notification(*, event_id, payload):
    required_fields = (
        "transaction_id",
        "transaction_reference",
        "source_wallet_id",
        "destination_wallet_id",
        "amount",
        "currency",
    )

    missing_fields = [
        field for field in required_fields
        if field not in payload
    ]

    if missing_fields:
        raise ValueError(
            f"Invalid transfer notification payload. "
            f"Missing fields: {', '.join(missing_fields)}"
        )

    logger.info(
        "Transfer notification dispatched",
        extra={
            "event_id": event_id,
            "transaction_id": payload["transaction_id"],
            "transaction_reference": payload["transaction_reference"],
            "amount": payload["amount"],
            "currency": payload["currency"],
        },
    )
