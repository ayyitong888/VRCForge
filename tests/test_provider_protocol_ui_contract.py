from __future__ import annotations

import json
from pathlib import Path


def test_every_locale_explains_protocol_only_negotiation() -> None:
    for path in (Path(__file__).parents[1] / "src" / "locales").glob("*.json"):
        provider = json.loads(path.read_text(encoding="utf-8"))["provider"]
        for key in ("protocolAutoNegotiation", "protocolAutoNegotiationHint", "apiTypeHint"):
            assert provider[key].strip(), (path.name, key)
        assert "deepseekAutoRoute" not in provider
        for label in provider.values():
            if isinstance(label, str):
                assert "Pro Responses" not in label and "Pro Anthropic" not in label, path.name
