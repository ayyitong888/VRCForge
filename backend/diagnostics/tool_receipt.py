"""Keep diagnostic evidence separate from the tool's interpretation."""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def runtime_diagnostic_directory(name: str) -> Path:
    import vrcforge_runtime_paths as paths

    for root in (paths.DATA_DIR, paths.default_user_data_root()):
        directory = (root / "diagnostics" / name).resolve()
        if not any(p.name.casefold() in {"assets", "packages"} and (p.parent / "ProjectSettings").is_dir()
                   for p in (directory, *directory.parents)):
            return directory
    raise ValueError("The configured and default runtime diagnostic directories resolve inside Unity assets.")


def diagnostic_receipt(facts: dict, decision: dict) -> dict:
    receipt = {"facts": facts, "decision": decision}
    raw = json.dumps(receipt, ensure_ascii=False, indent=2)
    if len(raw) <= 8192:
        return receipt

    try:
        artifact_dir = runtime_diagnostic_directory("tool-receipts")
        Path(artifact_dir).mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=artifact_dir,
                                prefix="receipt-", suffix=".json", delete=False) as output:
            output.write(raw)
    except (OSError, ValueError) as exc:
        return {**receipt, "archiveError": str(exc)}

    def preview(value):
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if len(text) <= 1536:
            return value
        return {"head": text[:768], "tail": text[-768:], "characters": len(text)}

    # Exceptional entries may occur anywhere in a long successful inventory.
    # Callers identify them independently of the order of the raw evidence.
    visible = {key: preview(value) for key, value in facts.items()}
    if isinstance(facts.get("exceptionItems"), list):
        visible["exceptionItems"] = [preview(item) for item in facts["exceptionItems"]]
    return {"facts": visible, "decision": {key: preview(value) for key, value in decision.items()},
            "fullOutputPath": str(Path(output.name).resolve())}
