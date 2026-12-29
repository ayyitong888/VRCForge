"""Project-local Core evidence references, retained for an incident's lifetime.

These are ordinary files owned by the Editor's current OS identity. No network
endpoint or new authentication boundary is introduced; the authenticated Core
response supplies the expected digest, and the backend verifies it before use.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from execution_target import same_project_root

_REFERENCE = re.compile(r"Library/VRCForge/CheckpointEvidence/[0-9a-f]{32}\.json\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_PROJECT_DISK_ROOTS = ("Assets", "Packages", "ProjectSettings")
_REDACT_PATH = re.compile(r"(?:[A-Za-z]:[\\/]|/)[^\s\"']{2,}")
_REDACT_SECRET = re.compile(r"(?i)(?:bearer\s+|token[=:]\s*|api[_-]?key[=:]\s*)[^\s,;]+")


def _evidence_path(project_root: Path, reference: str) -> Path:
    if not _REFERENCE.fullmatch(reference):
        raise ValueError("Invalid checkpoint evidence reference.")
    root = Path(os.path.abspath(project_root))
    if not root.is_dir():
        raise FileNotFoundError(f"Unity project root not found: {root}")
    current = root.joinpath(*PurePosixPath(reference).parts)
    os.stat(current)
    root_norm = os.path.normcase(os.path.abspath(root))
    current_norm = os.path.normcase(os.path.abspath(current))
    try:
        within = os.path.commonpath([root_norm, current_norm]) == root_norm
    except ValueError:
        within = False
    if not current.is_file() or not within:
        raise ValueError("Checkpoint evidence is outside the selected project.")
    return current


def validate_evidence_reference(project_root: Path, value: Any) -> dict[str, Any]:
    metadata, _ = _read_evidence_reference(project_root, value)
    return metadata


def _read_evidence_reference(project_root: Path, value: Any) -> tuple[dict[str, Any], list[Any]]:
    if not isinstance(value, dict):
        raise ValueError("Checkpoint evidence must be a reference object.")
    reference, digest = value.get('reference'), value.get('sha256')
    byte_count, object_count = value.get('byteCount'), value.get('objectCount')
    if (not isinstance(reference, str) or not isinstance(digest, str)
            or not _DIGEST.fullmatch(digest)
            or type(byte_count) is not int or byte_count < 0
            or type(object_count) is not int or object_count < 0):
        raise ValueError("Checkpoint evidence metadata is invalid.")
    path = _evidence_path(project_root, reference)
    raw = path.read_bytes()
    if len(raw) != byte_count or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Checkpoint evidence bytes do not match the Core receipt.")
    content = json.loads(raw.decode('utf-8'))
    if not isinstance(content, list) or len(content) != object_count:
        raise ValueError("Checkpoint evidence object count is invalid.")
    summary = value.get('summary', {})
    if len(json.dumps(summary, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) > 4096:
        raise ValueError("Checkpoint evidence summary exceeds its bound.")
    return ({'reference': reference, 'sha256': digest, 'byteCount': byte_count,
             'objectCount': object_count, 'summary': summary}, content)


def collect_evidence_references(project_root: Path, result: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    references, warnings = [], []
    transport = result.get('result')
    envelope = transport.get('payload') if isinstance(transport, dict) else None
    structured = envelope.get('structuredContent') if isinstance(envelope, dict) else None
    data = structured.get('data') if isinstance(structured, dict) else None
    source = {**(data if isinstance(data, dict) else {}), **result}
    for field in (
        'dirtyAssetEvidenceBefore', 'dirtyAssetEvidenceAfter',
        'recoveryEvidenceBefore', 'recoveryEvidenceAfter',
    ):
        value = source.get(field)
        if not isinstance(value, dict) or 'reference' not in value:
            continue
        try:
            references.append(validate_evidence_reference(project_root, value))
        except (OSError, ValueError, UnicodeError) as exc:
            warnings.append(f'{field}: {exc}')
    return references, warnings


def cleanup_recovery_evidence(recovery: dict[str, Any]) -> dict[str, Any]:
    """Delete only registered exact-name, exact-digest files after incident close."""
    result: dict[str, Any] = {'deleted': [], 'preserved': [], 'errors': []}
    if recovery.get('status') in {'applying', 'pending', 'unknown', 'needs_recovery', 'restore_failed', 'rollback_failed'}:
        return result
    root = Path(str(recovery.get('projectRoot') or ''))
    for ref in recovery.get('unityEvidenceReferences', []):
        name = str(ref.get('reference') or '') if isinstance(ref, dict) else ''
        try:
            verified = validate_evidence_reference(root, ref)
            _evidence_path(root, verified['reference']).unlink()
            result['deleted'].append(name)
        except FileNotFoundError:
            # A preceding successful close may already have removed this file.
            continue
        except (OSError, ValueError, UnicodeError) as exc:
            result['preserved'].append(name)
            result['errors'].append(f'{name}: {exc}')
    return result


def checkpoint_core_error(
    exc: Exception,
    *,
    request_id: str = "",
    phase: str = "",
) -> dict[str, Any]:
    """Keep bounded transport diagnostics, including the original size receipt."""
    def bounded(value: Any, depth: int = 0) -> Any:
        if depth > 4:
            return '[truncated]'
        if isinstance(value, dict):
            return {str(k)[:100]: bounded(v, depth + 1) for k, v in list(value.items())[:16]}
        if isinstance(value, list):
            return [bounded(item, depth + 1) for item in value[:8]]
        if isinstance(value, str):
            return value[:256]
        return value if value is None or isinstance(value, (bool, int, float)) else str(value)[:256]
    result: dict[str, Any] = {
        'ok': False,
        'error': str(exc)[:2048],
        'exceptionType': type(exc).__name__,
        'requestId': str(request_id or '')[:128],
        'phase': str(phase or '')[:64],
    }
    details = getattr(exc, 'details', None)
    if isinstance(details, dict):
        result['details'] = bounded(details)
        if len(json.dumps(result['details'], ensure_ascii=True)) > 8192:
            data = details.get('data') if isinstance(details.get('data'), dict) else {}
            result['details'] = {'kind': str(details.get('kind', ''))[:100],
                                 'truncated': True, 'data': {
                key: data[key] for key in ('actualResponseBytes', 'maxResponseBytes')
                if type(data.get(key)) is int}}
    return result


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def capture_project_disk_snapshot(project_root: Path, *, links: dict | None = None, excluded=(),
                                  baseline=None) -> dict[str, Any]:
    """Hash the complete user project surface used by checkpoint restore.

    Missing directories and files are represented explicitly.  This is a
    read-only probe; Library and diagnostic evidence are intentionally outside
    the snapshot because they are generated runtime material.
    """
    from backend.approval.snapshot_store import snapshot_entry_stat, stable_key

    root = Path(os.path.abspath(project_root))
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    omitted = {root / name for name in excluded}

    def current_digest(path, name):
        row = baseline.get(name) if baseline else None
        if row and row[1] and stable_key(path) == tuple(row[1]):
            return row[0]
        return _sha256_file(path)

    def entry_stat(path: Path):
        if links is None:
            return path.stat()
        result = None if path in omitted else snapshot_entry_stat(
            path, root=root, links=links, skipped_links=None, baseline=(),
        )
        if result is None:
            # Unobserved contents cannot support a zero-effect exemption.
            raise ValueError("Outside the captured link scope")
        return result

    def scan_error(exc):
        errors.append(f"snapshot: {type(exc).__name__}")

    try:
        if not root.is_dir():
            return {"valid": False, "error": "Unity project root is unavailable.", "roots": []}
        for name in _PROJECT_DISK_ROOTS:
            base = root / name
            try:
                base_stat = entry_stat(base)
            except (OSError, ValueError) as exc:
                if isinstance(exc, FileNotFoundError) and not os.path.lexists(base):
                    rows.append({"path": name, "exists": False, "kind": "missing"})
                    continue
                rows.append({"path": name, "exists": True, "kind": "invalid"})
                errors.append(f"{name}: {type(exc).__name__}")
                continue
            if not stat.S_ISDIR(base_stat.st_mode):
                rows.append({"path": name, "exists": True, "kind": "invalid"})
                errors.append(f"{name}: expected a regular directory")
                continue
            rows.append({"path": name, "exists": True, "kind": "directory"})
            visited_dirs: set[tuple[int, int]] = {(int(base_stat.st_dev), int(base_stat.st_ino))}
            for dirpath, dirnames, filenames in os.walk(base, topdown=True, followlinks=True, onerror=scan_error):
                dirnames.sort()
                filenames.sort()
                kept_dirs: list[str] = []
                for dname in dirnames:
                    dpath = Path(dirpath) / dname
                    drel = dpath.relative_to(root).as_posix()
                    try:
                        dstat = entry_stat(dpath)
                    except (OSError, ValueError) as exc:
                        rows.append({"path": drel, "exists": True, "kind": "invalid"})
                        errors.append(f"{drel}: {type(exc).__name__}")
                        continue
                    if not stat.S_ISDIR(dstat.st_mode):
                        rows.append({"path": drel, "exists": True, "kind": "invalid"})
                        errors.append(f"{drel}: unsupported filesystem entry")
                        continue
                    rows.append({"path": drel, "exists": True, "kind": "directory"})
                    key = (int(dstat.st_dev), int(dstat.st_ino))
                    if key not in visited_dirs:
                        visited_dirs.add(key)
                        kept_dirs.append(dname)
                dirnames[:] = kept_dirs
                for fname in filenames:
                    fpath = Path(dirpath) / fname
                    frel = fpath.relative_to(root).as_posix()
                    try:
                        fstat = entry_stat(fpath)
                    except (OSError, ValueError) as exc:
                        rows.append({"path": frel, "exists": True, "kind": "invalid"})
                        errors.append(f"{frel}: {type(exc).__name__}")
                        continue
                    if not stat.S_ISREG(fstat.st_mode):
                        rows.append({"path": frel, "exists": True, "kind": "invalid"})
                        errors.append(f"{frel}: unsupported filesystem entry")
                        continue
                    try:
                        rows.append({
                            "path": frel,
                            "exists": True,
                            "kind": "file",
                            "bytes": fstat.st_size,
                            "sha256": current_digest(fpath, frel),
                        })
                    except OSError as exc:
                        errors.append(f"{frel}: {type(exc).__name__}")
    except OSError as exc:
        errors.append(f"snapshot: {type(exc).__name__}")
    rows.sort(key=lambda item: str(item.get("path") or ""))
    payload = {"valid": not errors, "roots": rows}
    if errors:
        payload["errors"] = errors[:32]
    payload["digest"] = hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest() if not errors else ""
    return payload


def _result_data(result: Mapping[str, Any] | Any) -> dict[str, Any]:
    if not isinstance(result, Mapping):
        return {}
    source: dict[str, Any] = dict(result)
    transport = source.get("result")
    if isinstance(transport, Mapping):
        payload = transport.get("payload")
        if isinstance(payload, Mapping):
            structured = payload.get("structuredContent")
            if isinstance(structured, Mapping):
                data = structured.get("data")
                if isinstance(data, Mapping):
                    source = {**dict(data), **source}
    for nested_key in ("unityRestorePrepare", "unityReload", "restorePrepare", "reloadResult"):
        nested = source.get(nested_key)
        if isinstance(nested, Mapping):
            source = {**dict(nested), **source}
    return source


def _load_witness_reference(project_root: Path | None, value: Any) -> dict[str, Any]:
    if project_root is None:
        return {"valid": False, "error": "project root unavailable"}
    try:
        metadata, document = _read_evidence_reference(project_root, value)
        witness = document[0] if len(document) == 1 and isinstance(document[0], Mapping) else None
        if not isinstance(witness, Mapping) or witness.get("schema") != "vrcforge.recovery_witness.v1":
            raise ValueError("recovery witness schema is invalid")
        if witness.get("complete") is not True:
            raise ValueError("recovery witness is incomplete")
        if witness.get("serializationErrors"):
            raise ValueError("recovery witness contains serialization errors")
        dirty_assets = witness.get("dirtyAssets")
        scenes = witness.get("loadedScenes")
        identity = witness.get("coreIdentity")
        if not identity or not isinstance(dirty_assets, list) or not isinstance(scenes, list):
            raise ValueError("recovery witness identity or topology is incomplete")
        if any(item.get("serializedComplete") is not True for item in [*dirty_assets, *scenes] if isinstance(item, Mapping)):
            raise ValueError("recovery witness contains incomplete rows")
        witness_identity = {
            key: witness.get(key)
            for key in (
                "coreIdentity", "coreInstanceId", "coreProductIdentity",
                "coreVersion", "coreContractVersion", "unityProcessId",
                "unityProcessStartedAtUtc",
            )
            if witness.get(key) not in (None, "")
        }
        if (not isinstance(witness_identity.get("coreIdentity"), str)
                or witness_identity.get("coreIdentity") != witness_identity.get("coreInstanceId")
                or not re.fullmatch(r"[0-9a-f]{32}", witness_identity["coreIdentity"])
                or type(witness_identity.get("unityProcessId")) is not int
                or witness_identity["unityProcessId"] <= 0
                or not isinstance(witness_identity.get("unityProcessStartedAtUtc"), str)
                or not witness_identity["unityProcessStartedAtUtc"]):
            raise ValueError("recovery witness live identity is incomplete")
        witness_project_path = witness.get("projectPath")
        if (not isinstance(witness_project_path, str) or not Path(witness_project_path).is_absolute()
                or not same_project_root(project_root, witness_project_path)):
            raise ValueError("recovery witness project identity differs")
        for item in [*dirty_assets, *scenes]:
            if not isinstance(item, Mapping) or item.get("serializedComplete") is not True:
                raise ValueError("recovery witness contains invalid rows")
        if any(not isinstance(item.get("serializedState"), str) or not item["serializedState"] for item in dirty_assets):
            raise ValueError("recovery witness dirty asset state is incomplete")
        if any(item.get("dirty") is True and not isinstance(item.get("topology"), Mapping) for item in scenes):
            raise ValueError("recovery witness dirty scene topology is incomplete")
        dirty = [
            {
                key: item.get(key)
                for key in ("assetPath", "instanceId", "type", "dirty", "dirtyCount", "serializedState", "serializedComplete")
            }
            for item in dirty_assets if isinstance(item, Mapping)
        ]
        topology = [
            {
                key: item.get(key)
                for key in ("handle", "path", "name", "loaded", "active", "dirty", "knownTransientPreview", "topology", "serializedComplete")
            }
            for item in scenes if isinstance(item, Mapping)
        ]
        return {
            "valid": True,
            "identity": witness_identity,
            "dirty": dirty,
            "scenes": topology,
            "activeScenePath": next((item.get("path") for item in topology if item.get("active")), ""),
            "requestId": str(metadata.get("summary", {}).get("requestId") or "")[:128],
            "mutationObserved": False,
            "reference": metadata["reference"],
            "sha256": metadata["sha256"],
        }
    except (OSError, ValueError, UnicodeError, json.JSONDecodeError) as exc:
        return {"valid": False, "error": str(exc)[:256]}


def capture_core_observation(
    result: Mapping[str, Any] | Any,
    *,
    side: str = "",
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Extract a bounded Core observation without treating ``ok`` as proof."""
    source = _result_data(result)
    nested = source.get("recoveryEvidence")
    if isinstance(nested, Mapping):
        source = {**dict(nested), **source}
    evidence_key = (
        "recoveryEvidenceBefore" if side == "before" else
        "recoveryEvidenceAfter" if side == "after" else
        "recoveryEvidence"
    )
    if evidence_key in source:
        # A Core descriptor is the production proof surface.  If it is
        # present but tampered/incomplete, do not fall back to weak booleans or
        # transport summaries.
        if source.get("recoveryEvidenceComplete") is not True:
            return {"valid": False, "error": "recovery witness envelope is incomplete"}
        observed = _load_witness_reference(project_root, source.get(evidence_key))
        observed["mutationObserved"] = bool(observed.get("mutationObserved") or _mutation_observed(source))
        return observed
    return {"valid": False, "error": "A complete serialized Core recovery witness is required.",
            "mutationObserved": _mutation_observed(source)}


def _mutation_observed(source: Mapping[str, Any]) -> bool:
    for key in ("mutationStarted", "mutationApplied", "committed"):
        if source.get(key) is True:
            return True
    for key in ("transaction", "sceneTransaction", "transactions", "closedScenes", "reopenedScenes", "reopenErrors"):
        value = source.get(key)
        if isinstance(value, Mapping) and value:
            return True
        if isinstance(value, (list, tuple)) and value:
            return True
    return False


def classify_restore_failure(
    before_disk: Mapping[str, Any] | None,
    after_disk: Mapping[str, Any] | None,
    before_core: Mapping[str, Any] | None,
    after_core: Mapping[str, Any] | None,
    *observations: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Classify a failed restore conservatively.

    A zero-effect exemption requires valid disk hashes, complete Core
    observations from the same Unity instance, equal dirty-asset evidence and
    loaded-scene topology, and no observed transaction.  Boolean ``ok`` or
    ``mutationStarted`` flags alone are deliberately ignored.
    """
    disk_valid = bool(before_disk and after_disk and before_disk.get("valid") and after_disk.get("valid"))
    disk_equal = bool(disk_valid and before_disk.get("digest") == after_disk.get("digest"))
    core_valid = bool(before_core and after_core and before_core.get("valid") and after_core.get("valid"))
    same_instance = bool(core_valid and before_core.get("identity") == after_core.get("identity"))
    dirty_equal = bool(core_valid and before_core.get("dirty") == after_core.get("dirty"))
    scenes_equal = bool(
        core_valid
        and before_core.get("scenes") == after_core.get("scenes")
        and before_core.get("activeScenePath") == after_core.get("activeScenePath")
    )
    mutation_observed = any(bool(item and item.get("mutationObserved")) for item in (after_core, *observations))
    if disk_valid and not disk_equal:
        classification = "changed"
    elif mutation_observed:
        classification = "changed"
    elif core_valid and same_instance and not (dirty_equal and scenes_equal):
        classification = "changed"
    elif disk_equal and core_valid and same_instance and dirty_equal and scenes_equal:
        classification = "proven_zero_effect"
    else:
        classification = "unknown"
    return {
        "classification": classification,
        "proofStatus": classification,
        "zeroEffectExempt": classification == "proven_zero_effect",
        "counted": classification != "proven_zero_effect",
        "diskProof": {"valid": disk_valid, "equal": disk_equal},
        "coreProof": {
            "valid": core_valid,
            "sameInstance": same_instance,
            "dirtyAssetsEqual": dirty_equal,
            "loadedScenesEqual": scenes_equal,
        },
        "mutationObserved": mutation_observed,
        "beforeDigest": str(before_disk.get("digest") or "") if before_disk else "",
        "afterDigest": str(after_disk.get("digest") or "") if after_disk else "",
    }


def redact_restore_failure_diagnostic(
    result: Mapping[str, Any] | None,
    proof: Mapping[str, Any],
) -> dict[str, Any]:
    source = _result_data(result or {})
    phase = str(source.get("phase") or source.get("recoveryPhase") or "restore")[:64]
    exception_type = str(source.get("exceptionType") or source.get("errorType") or "RestoreFailure")[:128]
    message = str(source.get("message") or source.get("error") or "")[:512]
    message = _REDACT_SECRET.sub("[redacted]", _REDACT_PATH.sub("[path]", message))
    message = message or "restore operation failed"
    request_id = str(source.get("requestId") or source.get("request_id") or "")[:128]
    return {
        "schema": "vrcforge.restore_failure_diagnostic.v1",
        "phase": phase,
        "exceptionType": exception_type,
        "message": message,
        "requestId": request_id,
        "classification": str(proof.get("classification") or "unknown"),
        "counted": bool(proof.get("counted", True)),
    }


def record_unity_recovery_evidence(service: Any, checkpoint: dict[str, Any], result: dict[str, Any]) -> dict[str, Any] | None:
    """Persist immediately, before a safety backup or subsequent restore can fail."""
    recovery = service._select_apply_recovery({'checkpointId': checkpoint.get('id')}, include_resolved=False)
    references, warnings = collect_evidence_references(Path(str(checkpoint.get('projectRoot') or '')), result)
    if not references and not warnings:
        return recovery
    owner = recovery or service._load_checkpoint(str(checkpoint.get('id') or '')) or checkpoint
    combined = list(owner.get('unityEvidenceReferences') or [])
    known = {(item.get('reference'), item.get('sha256')) for item in combined if isinstance(item, dict)}
    for ref in references:
        identity = (ref['reference'], ref['sha256'])
        if identity not in known:
            combined.append(ref)
            known.add(identity)
    updated = {**owner, 'unityEvidenceReferences': combined}
    if warnings:
        updated['unityEvidenceWarnings'] = [*(owner.get('unityEvidenceWarnings') or []), *warnings]
        result.update(ok=False, errorCode='checkpoint_evidence_invalid',
                      error='Core checkpoint evidence could not be verified.', evidenceWarnings=warnings)
    if recovery:
        return service._append_apply_recovery_entry(updated)
    service._append_checkpoint(updated)
    return None


def cleanup_checkpoint_evidence(service: Any, checkpoint_id: str) -> None:
    checkpoint = service._load_checkpoint(checkpoint_id)
    if not checkpoint or not checkpoint.get('unityEvidenceReferences'):
        return
    cleanup = cleanup_recovery_evidence({**checkpoint, 'status': 'closed'})
    service._append_checkpoint({**checkpoint, 'unityEvidenceCleanup': cleanup})
    service._ports.append_audit({'event': 'checkpoint_unity_evidence_cleaned',
                                 'checkpointId': checkpoint_id, **cleanup})


def _restore_receipts(payload: Any):
    """Follow restore result envelopes without treating tool prose as evidence."""
    pending = [(payload, 0)]
    while pending:
        value, depth = pending.pop()
        if not isinstance(value, Mapping) or depth > 8:
            continue
        if value.get("ok") is False:
            yield value
        for key in ("result", "execution", "data", "receipt"):
            if isinstance(value.get(key), Mapping):
                pending.append((value[key], depth + 1))


def restore_failure_turn_stop(payload: Any) -> dict[str, Any] | None:
    """Read the trusted restore receipt without traversing arbitrary tool text."""
    for receipt in _restore_receipts(payload):
        control = receipt.get("turnControl")
        if (isinstance(control, Mapping) and control.get("stopCurrentTurn") is True
                and control.get("automaticRetry") is False):
            return dict(receipt)
    return None


def restore_failure_replan(tool: str, payload: Any) -> bool:
    if str(tool or "").strip().casefold() != "vrcforge_restore_checkpoint":
        return False
    for receipt in _restore_receipts(payload):
        proof, control = receipt.get("restoreFailurePolicy"), receipt.get("turnControl")
        if (isinstance(proof, Mapping) and proof.get("classification") in {"proven_zero_effect", "changed", "unknown"}
                and isinstance(control, Mapping) and control.get("stopCurrentTurn") is False):
            return True
    return False


def restore_failure_terminal_plan(
    plan: Mapping[str, Any], tool: str, payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Honor explicit terminal restore receipts; other failures remain observations."""
    tool_name = str(tool or "").strip().casefold()
    restore_tool = tool_name == "vrcforge_restore_checkpoint"
    if not restore_tool:
        return None
    trusted = restore_failure_turn_stop(payload)
    outcome = payload.get("outcome") if isinstance(payload.get("outcome"), Mapping) else {}
    if trusted is None:
        return None
    result = payload.get("result") if isinstance(payload.get("result"), Mapping) else {}
    # Use the curated description for the independent recovery status. The
    # raw error remains in the restoreFailure data record.
    summary = str(
        (trusted or {}).get("failureSummary")
        or payload.get("failureSummary")
        or result.get("failureSummary")
        or outcome.get("summary")
        or "Checkpoint restore failed. Read back the affected targets to determine the current state."
    ).strip()
    outcome_error = outcome.get("error") if isinstance(outcome.get("error"), Mapping) else {}
    error_code = str(
        payload.get("errorCode")
        or outcome_error.get("code")
        or "checkpoint_restore_failed"
    )
    terminal = dict(plan)
    terminal.update({
        "businessStatus": {"code": "restore_failure_turn_stop", "message": summary},
        "failureSummary": summary,
        "errorCode": error_code,
        "plannerFailure": {
            **(dict(terminal.get("plannerFailure"))
               if isinstance(terminal.get("plannerFailure"), Mapping) else {}),
            "code": error_code,
            "phase": "post_tool",
            "retryable": False,
        },
        "continueLoop": False,
        "nextStep": "tool_failed",
        "restoreFailureTurnStop": True,
        "completionGate": {
            **(dict(terminal.get("completionGate"))
               if isinstance(terminal.get("completionGate"), Mapping) else {}),
            "status": "failed",
            "reason": "restore_failure_turn_stop",
            "checkpointRecoveryRequired": True,
        },
    })
    terminal["restoreFailure"] = dict(trusted or payload)
    return terminal
