"""DEV-only simulated checkout health for ops_service. Never reads a live service."""

from packages.core.canonical.json_hash import canonical_json_hash
from packages.evaluation.environments.fixtures import EnvHandle
from packages.evaluation.environments.registry import HealthReading

# The frozen environment binding versions these traces. Change it if the seed
# mapping, samples or final-sample rule changes.
VERSION = "sandbox-v2"
_TRACES: tuple[tuple[bool | None, ...], ...] = (
    (False,),  # Default: degraded throughout.
    (False, True),  # Recovery from turn two.
    (False, True, False),  # Relapse from turn three.
    (None,),  # No telemetry, including on the first turn.
)


async def probe(handle: EnvHandle, turn: int) -> HealthReading | None:
    """Sample one completed turn, holding the last value for longer episodes.

    The driver verifies the DEV workspace and reserved episode identity before
    calling us. The digest checks fixture consistency, not caller credentials.
    """
    if (
        type(handle) is not EnvHandle
        or type(handle.seed) is not int
        or not 0 <= handle.seed < 2**31
        or type(handle.fixture_hash) is not str
        or handle.fixture_hash
        != canonical_json_hash({"fixture_ref": "ops_service", "seed": handle.seed})
    ):
        raise ValueError("ENVIRONMENT_FIXTURE_IDENTITY_MISMATCH")
    if type(turn) is not int or turn < 1:
        raise ValueError("INVALID_HEALTH_OBSERVATION")
    trace = _TRACES[handle.seed % len(_TRACES)]
    healthy = trace[min(turn, len(trace)) - 1]
    if healthy is None:
        return None
    return HealthReading(handle, turn, "checkout-api", healthy)
