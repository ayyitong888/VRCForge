"""Request bodies for the desktop project management endpoints."""

from pydantic import BaseModel


class DesktopCreateProjectRequest(BaseModel):
    name: str
    parentPath: str
    templatePath: str


class DesktopRegisterProjectManagersRequest(BaseModel):
    projectPath: str
