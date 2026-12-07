from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from database import (
    create_payout,
    get_payout,
    increment_attempt_count,
    update_payout_status,
)

from config import get_simulation_mode,SimulationMode
from simulator import (
    simulate_payout,
    SimulatedTimeout,
    SimulatedServerError,
)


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
        mode = get_simulation_mode()

        if mode == SimulationMode.SUCCESS_THEN_TIMEOUT:
            status = "SUCCESS"

            payout = create_payout(
                provider_reference=request.provider_reference,
                amount=request.amount,
                currency=request.currency,
                status=status,
            )

            raise SimulatedTimeout(
                "Payout succeeded, but the provider response was lost."
            )

        if mode == SimulationMode.SERVER_ERROR_THEN_SUCCESS:
            existing_payout = get_payout(request.provider_reference)

            if existing_payout is None:
                create_payout(
                    provider_reference=request.provider_reference,
                    amount=request.amount,
                    currency=request.currency,
                    status="PENDING",
                )

            payout = increment_attempt_count(request.provider_reference)

            if payout is None:
                raise HTTPException(
                    status_code=404,
                    detail="Payout record not found.",
                )

            status = simulate_payout(
                mode,
                attempt_count=payout[5],
            )

            payout = update_payout_status(
                request.provider_reference,
                status,
            )

        else:
            status = simulate_payout(mode)

            payout = create_payout(
                provider_reference=request.provider_reference,
                amount=request.amount,
                currency=request.currency,
                status=status,
            )

    except SimulatedTimeout as exc:
        raise HTTPException(status_code=504, detail=str(exc))

    except SimulatedServerError as exc:
        raise HTTPException(status_code=503, detail=str(exc))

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