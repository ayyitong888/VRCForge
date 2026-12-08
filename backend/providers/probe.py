from __future__ import annotations

import urllib.error
import urllib.request

from backend.providers.configuration_service import ProviderApiConfig
from vrchat_blendshape_agent import normalize_provider_name


def probe_background_goal_provider(provider: str, base_url: str) -> bool:
    """Perform a bounded loopback reachability check without sending a prompt."""

    target = str(base_url or "").rstrip("/")
    _ = provider
    request = urllib.request.Request(target, method="GET", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=3) as response:  # noqa: S310 - caller admits loopback URLs only.
            status = int(getattr(response, "status", 200) or 200)
            return 100 <= status <= 599
    except urllib.error.HTTPError as exc:
        # Any bounded client response proves the local listener is reachable.
        return 100 <= int(exc.code or 0) <= 599
    except (OSError, TimeoutError, urllib.error.URLError, ValueError):
        return False


def background_goal_provider_endpoint(requested: str | None, configured: ProviderApiConfig) -> tuple[str, str]:
    requested_provider = normalize_provider_name(requested or configured.provider)
    if requested_provider != normalize_provider_name(configured.provider):
        return requested_provider, ""
    return requested_provider, str(configured.base_url or "")
