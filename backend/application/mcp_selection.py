"""Issue and consume selection receipts against the current provider configuration."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from backend.providers.configuration_service import ProviderConfigurationService
from backend.tools import scoped_catalog
from mcp_trigger_selection import SelectionReceiptAuthority, plan_mcp_tool_selection
from provider_test_integration_service import ProviderTestIntegrationService
from vrchat_blendshape_agent import provider_requires_api_key


@dataclass
class McpSelection:
    configuration: ProviderConfigurationService
    probes: ProviderTestIntegrationService
    receipts: SelectionReceiptAuthority

    def issue(
        self,
        message: str,
        visible_tools: list[dict[str, Any]],
        exposure_layer: str = "planning",
    ) -> dict[str, Any]:
        """Call the configured provider once without entering the runtime execution loop."""

        config = self.configuration.current_api_config()
        if provider_requires_api_key(config.provider) and not config.api_key and not (
            config.provider == "custom" and config.gateway.mode == "none"
        ):
            raise RuntimeError("LLM API key is not configured for selection acceptance.")
        provider, model, config_digest, resolved_api_type = scoped_catalog.mcp_trigger_selection_config_binding(config)
        result = plan_mcp_tool_selection(
            message,
            visible_tools,
            provider=provider,
            model=model,
            request_text=lambda prompt: self.probes.probe_text(config, prompt, structured=True),
        )
        result["providerEvidence"] = self.receipts.issue(
            message,
            visible_tools,
            result,
            provider=provider,
            model=model,
            config_digest=config_digest,
            resolved_api_type=resolved_api_type,
            exposure_layer=exposure_layer,
        )
        return result

    def verify(
        self,
        message: str,
        visible_tools: list[dict[str, Any]],
        result: dict[str, Any],
        exposure_layer: str = "planning",
    ) -> bool:
        config = self.configuration.current_api_config()
        provider, model, config_digest, resolved_api_type = scoped_catalog.mcp_trigger_selection_config_binding(config)
        return self.receipts.verify_and_consume(
            message,
            visible_tools,
            result,
            provider=provider,
            model=model,
            config_digest=config_digest,
            resolved_api_type=resolved_api_type,
            exposure_layer=exposure_layer,
        )
