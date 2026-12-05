import os
from enum import Enum

from dotenv import load_dotenv


load_dotenv()


class SimulationMode(str, Enum):
    ALWAYS_SUCCESS = "always-success"
    DELAYED_SUCCESS = "delayed-success"
    SUCCESS_THEN_TIMEOUT = "success-then-timeout"
    SERVER_ERROR_THEN_SUCCESS = "5xx-then-success"
    DEFINITIVE_DECLINE = "definitive-decline"
    DUPLICATE_WEBHOOKS = "duplicate-webhooks"
    OUT_OF_ORDER_WEBHOOKS = "out-of-order-webhooks"
    NEVER_RESPONDS = "never-responds"


def get_simulation_mode():
    configured_mode = os.getenv(
        "SIMULATION_MODE",
        SimulationMode.ALWAYS_SUCCESS.value,
    )

    return SimulationMode(configured_mode)