from config import SimulationMode
import time

class SimulatedTimeout(Exception):
    pass

def simulate_payout(mode: SimulationMode) -> str:
    if mode == SimulationMode.ALWAYS_SUCCESS:
        return "SUCCESS"

    if mode == SimulationMode.DEFINITIVE_DECLINE:
        return "FAILED"
    
    if mode == SimulationMode.DELAYED_SUCCESS:
        time.sleep(5)
        return "SUCCESS"
    
    if mode == SimulationMode.SUCCESS_THEN_TIMEOUT:
        raise SimulatedTimeout(
            "Payout succeeded, but the provider response was lost."
        )

    raise NotImplementedError(
        f"Simulation mode '{mode.value}' has not been implemented yet."
    )