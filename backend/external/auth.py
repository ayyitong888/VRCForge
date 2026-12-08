from __future__ import annotations

import hmac

from backend.external.config import AgentGatewayConfig, ExternalConfigStore
from backend.tools.contracts import AgentGatewayError


def authenticate(
    store: ExternalConfigStore,
    headers: dict[str, str],
    query_params: dict[str, str],
    client_host: str | None,
    allow_disabled: bool = False,
) -> AgentGatewayConfig:
    config = store.ensure_config()
    if client_host and client_host not in {"127.0.0.1", "::1", "localhost", "testclient"}:
        raise AgentGatewayError("Agent Gateway only accepts loopback clients.", status_code=403)

    if config.require_token:
        supplied = _extract_token(headers, query_params)
        if not supplied or not hmac.compare_digest(supplied, config.token):
            raise AgentGatewayError("Agent Gateway token is missing or invalid.", status_code=401)

    if not config.enabled and not allow_disabled:
        raise AgentGatewayError("Agent Gateway is disabled in config/agent_gateway.json.", status_code=403)

    return config


def _extract_token(headers: dict[str, str], query_params: dict[str, str]) -> str:
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return str(query_params.get("token") or "")
