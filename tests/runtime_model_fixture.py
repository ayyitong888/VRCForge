"""Wire an isolated worker to the actual request, session and event owners used by a test."""
from backend.host import composition as host
from backend.agent.model import RuntimePlannerModel
from backend.providers.turn_model import ProviderWorkers


def make_runtime_model(turn, *, gateway=None, review_config=None):
    gateway = gateway if gateway is not None else host.AGENT_GATEWAY
    workers = ProviderWorkers(host.PROVIDER_TEXT_PROBE, host.PROVIDER_MODEL_CATALOG, review_config=review_config)
    return RuntimePlannerModel(
        turn, workers, sessions=gateway.runtime_sessions, runs=gateway.runtime_runs, events=host.RUNTIME_STATUS,
    )
