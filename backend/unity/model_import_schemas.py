"""Input schema for Unity model importer operations."""
from __future__ import annotations

from typing import Any


MODEL_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["projectPath", "modelAssetPath"],
    "properties": {
        "projectPath": {
            "type": "string",
            "description": "Exact existing Unity project root bound to this model importer operation.",
        },
        "modelAssetPath": {
            "type": "string",
            "pattern": "^Assets/[^/]+(?:/[^/]+)*$",
            "description": "Exact model asset path under Assets/; Core accepts it only when Unity reports a ModelImporter.",
        },
        "isReadable": {
            "type": "boolean",
            "description": "Optional readability setting for imported model meshes; omit to preserve the existing value.",
        },
        "generateSecondaryUV": {
            "type": "boolean",
            "description": "Optional secondary UV generation for lightmapping; omit to preserve the current value.",
        },
    },
}
