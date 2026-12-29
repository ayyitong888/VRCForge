"""Vertex-only user credentials. Neither ADC nor provider key maps are modified."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

import vrcforge_runtime_paths as runtime_paths
from backend.common.atomic_io import atomic_write_bytes
from chatgpt_integration.storage import _dpapi_protect, _dpapi_unprotect


def _path():
    return runtime_paths.CONFIG_DIR / "vertex-account.dpapi"


def _read() -> bytes | None:
    try:
        return _path().read_bytes()
    except FileNotFoundError:
        return None


def _credentials(info: dict):
    from google.oauth2.service_account import Credentials

    return Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/cloud-platform"],
    )


def _parse(raw: str) -> dict:
    try:
        data = json.loads(raw)
        if (data["type"] != "service_account"
                or data["token_uri"] != "https://oauth2.googleapis.com/token"
                or data.get("universe_domain", "googleapis.com") != "googleapis.com"
                or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", data["project_id"])
                or not re.fullmatch(r"[a-zA-Z0-9._+-]+@(?:[a-zA-Z0-9-]+\.)*gserviceaccount\.com", data["client_email"])):
            raise ValueError
        # Never pass through external credential sources, endpoints or delegated subjects.
        info = {key: data[key] for key in ("project_id", "client_email", "token_uri", "private_key")}
        if data.get("private_key_id"):
            if not re.fullmatch("[A-Za-z0-9_-]+", data["private_key_id"]):
                raise ValueError
            info["private_key_id"] = data["private_key_id"]
        _credentials(info)
        return info
    except Exception:
        raise ValueError("Invalid Google Cloud service account JSON.") from None


def vertex_fingerprint() -> str:
    value = _read()
    return hashlib.sha256(value).hexdigest() if value is not None else ""


def vertex_account_status() -> dict[str, Any]:
    value = _read()
    project = ""
    if value is not None:
        try:
            project = json.loads(_dpapi_unprotect(value))["project_id"]
        except Exception:
            # Keep settings accessible for replacement or removal. Client creation fails closed.
            pass
    return {"configured": value is not None, "projectId": project,
            "credentialFingerprint": hashlib.sha256(value).hexdigest() if value is not None else ""}


def update_vertex_account(request: dict) -> dict[str, Any]:
    if request == {"action": "clear"}:
        _path().unlink(missing_ok=True)
    elif (request.get("action") == "import" and set(request) == {"action", "serviceAccountJson"}
          and isinstance(request["serviceAccountJson"], str)):
        info = _parse(request["serviceAccountJson"])
        atomic_write_bytes(_path(), _dpapi_protect(json.dumps(info).encode()))
    else:
        raise ValueError("Invalid Vertex account request.")
    return vertex_account_status()


def vertex_client(project: str, location: str, *, http_options=None):
    from google import genai
    from backend.providers.gateway import google_sync_options

    options = {}
    value = _read()
    if value is not None:
        from google.genai import types

        if not re.fullmatch(r"[a-z0-9-]+", location):
            raise ValueError("Invalid Vertex AI location.")
        try:
            options["credentials"] = _credentials(json.loads(_dpapi_unprotect(value)))
        except Exception:
            raise RuntimeError("Cannot read Vertex credentials. Replace or clear the service account.") from None
        # Override SDK environment endpoint overrides only for the imported account.
        prefix = "" if location == "global" else location + "-"
        http_options = http_options or types.HttpOptions()
        http_options.base_url = f"https://{prefix}aiplatform.googleapis.com"
    options["http_options"] = google_sync_options(http_options)
    return genai.Client(vertexai=True, project=project, location=location, **options)
