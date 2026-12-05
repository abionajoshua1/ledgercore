from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from database import create_payout, get_payout

from config import get_simulation_mode
from simulator import simulate_payout, SimulatedTimeout


app = FastAPI(
    title="LedgerCore Payment Provider Simulator",
    description="Simulates external payment provider operations.",
    version="1.0.0",
)


class PayoutRequest(BaseModel):
    provider_reference: str = Field(min_length=1, max_length=100)
    amount: int = Field(gt=0)
    currency: str = Field(min_length=3, max_length=3)


@app.get("/health")
def health_check():
    return {"status": "healthy"}


@app.post("/payouts")
def initiate_payout(request: PayoutRequest):
    try:
        status = simulate_payout(get_simulation_mode())

        payout = create_payout(
            provider_reference=request.provider_reference,
            amount=request.amount,
            currency=request.currency,
            status=status,
        )

    except SimulatedTimeout as exc:
        raise HTTPException(
            status_code=504,
            detail=str(exc),
        )

    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    return {
        "provider_reference": payout[1],
        "amount": payout[2],
        "currency": payout[3],
        "status": payout[4],
    }


@app.get("/payouts/{provider_reference}")
def get_payout_status(provider_reference: str):
    payout = get_payout(provider_reference)

    if payout is None:
        raise HTTPException(
            status_code=404,
            detail="Payout not found.",
        )

    return {
        "provider_reference": payout[1],
        "amount": payout[2],
        "currency": payout[3],
        "status": payout[4],
    }