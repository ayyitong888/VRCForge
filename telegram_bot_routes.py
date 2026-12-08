"""App-authenticated configuration request for the optional Telegram owner."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt


class TelegramConfigurationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: SecretStr = SecretStr("")
    ownerId: StrictInt = Field(gt=0, lt=2**53)
    projects: list[str] = Field(default_factory=list, max_length=32)
    proxyMode: str = Field(default="environment")
    proxyUrl: str = Field(default="")
