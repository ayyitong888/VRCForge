"""Request bodies for project management and chat resource endpoints."""

from typing import Literal

from pydantic import BaseModel, Field


class DesktopCreateProjectRequest(BaseModel):
    name: str
    parentPath: str
    templatePath: str
    requestId: str | None = Field(default=None, max_length=120, pattern=r"^[A-Za-z0-9._-]+$")


class DesktopRegisterProjectManagersRequest(BaseModel):
    projectPath: str


class ProjectRecycleRequest(BaseModel):
    path: str
    confirmation: Literal["DeLeTe"]
    unregisterOnly: bool = False


class ChatResourceImageRequest(BaseModel):
    uri: str = Field(..., min_length=1, max_length=2048)
    chat_id: str = Field(..., alias="chatId", min_length=1, max_length=256)
    project_path: str = Field(..., alias="projectPath", min_length=1, max_length=4096)
    session_id: str = Field(..., alias="sessionId", min_length=1, max_length=256)
    client_turn_id: str = Field(..., alias="clientTurnId", min_length=1, max_length=256)

    model_config = {"populate_by_name": True, "extra": "forbid"}


class ChatResourceFileRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=4096)
    chat_id: str = Field(..., alias="chatId", min_length=1, max_length=256)
    project_path: str = Field(..., alias="projectPath", min_length=1, max_length=4096)
    session_id: str = Field(..., alias="sessionId", min_length=1, max_length=256)
    client_turn_id: str = Field(..., alias="clientTurnId", min_length=1, max_length=256)

    model_config = {"populate_by_name": True, "extra": "forbid"}


class DataRootUpdateRequest(BaseModel):
    path: str = Field(default="", max_length=4096)
    adopt_existing: bool = Field(default=False, alias="adoptExisting")

    model_config = {"populate_by_name": True}
