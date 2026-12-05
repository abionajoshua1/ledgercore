from config import SimulationMode
from simulator import simulate_payout


result = simulate_payout(SimulationMode.ALWAYS_SUCCESS)

print(result)