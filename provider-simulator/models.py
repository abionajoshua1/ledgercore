from datetime import datetime, timezone

from pydantic import BaseModel


class PayoutRecord(BaseModel):
    id: int | None = None
    provider_reference: str
    amount: int
    currency: str
    status: str
    created_at: datetime = datetime.now(timezone.utc)
    updated_at: datetime = datetime.now(timezone.utc)
    