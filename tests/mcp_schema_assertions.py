from collections.abc import Mapping
from typing import Any


def assert_preview_matches_write_inputs(
    preview: Mapping[str, Any], write: Mapping[str, Any],
) -> None:
    """Both surfaces share domain inputs; the write alone accepts checkpoint authorization."""
    write_properties = dict(write["properties"])
    checkpoint = write_properties.pop("checkpointChoice", None)
    assert checkpoint is not None
    assert set(checkpoint["required"]) == {"mode", "quote"}
    assert "checkpointChoice" not in preview["properties"]
    assert preview == {**write, "properties": write_properties}
