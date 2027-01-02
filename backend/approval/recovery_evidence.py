"""Bind a recovery decision to later observations from its owning session."""
from backend.approval import restore_authorization
from backend.approval.recovery_targets import _ASSET_PATH_KEYS, _OBJECT_TARGET_KEYS
from backend.common.values import ensure_dict, ensure_list, parse_iso_datetime
from backend.unity.transaction_contract import NAME as TRANSACTION


def _path(value):
    return value.replace("\\", "/") if isinstance(value, str) else ""


def _targets(recovery):
    targets = set(recovery.get("affectedTargets") or ()) | set(recovery.get("unverifiedTargets") or ())
    if recovery.get("targetTool") == TRANSACTION:
        # Supervised groups can store only the tool name in affectedTargets.
        # Use the reviewed member writes, not the enclosing project or its checkpoint files.
        targets.discard(TRANSACTION)
        scope = ensure_dict(ensure_dict(recovery.get("transactionOperation")).get("scope"))
        for member in scope.get("diff") or ():
            targets.update(member.get("writes") or ())
            targets.update(member.get("directories") or ())
            targets.update(member.get("targets") or ())
    return {_path(target) for target in targets}


def _bindings(plan):
    keys = ("bindingPath", "componentType", "propertyName")
    rows = ensure_list(plan)
    if any(not isinstance(row, dict) or not all(key in row for key in keys) for row in rows):
        return []
    return [{key: row[key] for key in keys} for row in rows]


def _find_clip(rows, path, guid):
    return next((row for row in rows or () if isinstance(row, dict)
                 and _path(row.get("clipPath")) == path and row.get("assetGuid") == guid), {})


def _saved_curves(saved, plan, bindings):
    """Return the exact saved values in binding order, [] for a deletion, or None if unknown."""
    if not saved.get("fileDigest"):
        return None
    if "curves" in saved:
        curves = saved["curves"]
        if not isinstance(curves, list) or len(curves) != len(bindings):
            return None
        # Multi-clip previews omit plan. The persisted entries carry their own bindings.
        if any(isinstance(row, dict) and "curve" in row for row in curves):
            if _bindings(curves) != bindings:
                return None
            curves = [row.get("curve") for row in curves]
        elif not plan:
            return None
    elif plan and len(bindings) == 1:
        if ensure_dict(plan).get("action") == "delete_curve":
            return [] if saved.get("keyCount") == 0 and saved.get("curve") is None else None
        curves = [saved.get("curve")]
    else:
        return None
    for curve in curves:
        keys = ensure_dict(curve).get("keys")
        if not isinstance(keys, list) or not keys or any(
            type(ensure_dict(key).get("value")) not in (int, float) for key in keys
        ):
            return None
    return curves


def _curve_observation(operation, result, applied):
    """A preview's plan is the requested edit. Only previewCurves describes the observed value."""
    current = ensure_dict(operation.get("current"))
    persisted = ensure_dict(current.get("readback"))
    members = ensure_dict(operation.get("scope")).get("diff") or ()
    member = next((row for row in members if row.get("id") == current.get("id")), {})
    preview = ensure_dict(member.get("preview"))
    plan = preview.get("plan")
    bindings = _bindings(result.get("plan"))
    if not bindings or (plan is not None and _bindings(plan) != bindings):
        return None
    if applied and (current.get("persistedReadback") is not True or persisted.get("persisted") is not True):
        return None
    for before in preview.get("clipFiles") or ():
        path, guid = _path(before.get("clipPath")), before.get("assetGuid")
        if not path or not guid:
            continue
        clip = _find_clip(ensure_list(result.get("clipFiles")), path, guid)
        if "previewCurves" not in clip:
            continue
        observed = clip["previewCurves"]
        if applied:
            saved = _find_clip(persisted.get("clips", [persisted]), path, guid)
            expected = _saved_curves(saved, plan, bindings)
            if expected == [] and observed in (None, [None]):
                observed = []
        else:
            expected = before.get("previewCurves")
            if not plan or not expected:
                continue
        if expected is not None and observed == expected:
            return path, {"clipFiles": [clip], "binding": bindings[0] if len(bindings) == 1 else bindings}
    return None


def _observed_targets(read, applied):
    # Inspect returned state only. Request arguments and expected paths are not observations.
    paths = set()
    for row in ensure_list(read.get("targets", read)):
        if not isinstance(row, dict) or row.get("verified") is False:
            continue
        if row.get("applied", row.get("mutationApplied")) is not applied:
            return set()
        for key in (*_ASSET_PATH_KEYS, *_OBJECT_TARGET_KEYS, "jobId"):
            if path := _path(row.get(key)):
                paths.add(path)
    return paths


def verified_readback(recovery, params, read_observations):
    disposition = params.get("disposition", "dismissed_without_verification")
    ids = params.get("evidenceActionIds")
    if (disposition not in ("confirmed_applied", "confirmed_not_applied") or not isinstance(ids, list)
            or not ids or not all(isinstance(key, str) and key for key in ids)):
        return {}
    created = parse_iso_datetime(recovery.get("createdAt"))
    targets = _targets(recovery)
    if not created or not targets or not recovery.get("sessionId"):
        return {}
    approval = restore_authorization.current()
    session = ensure_dict(approval.get("taskContext")).get("sessionId") or approval.get("sessionId")
    project = recovery.get("projectRoot") or ""
    observations = read_observations(recovery["sessionId"], project, ids, session)
    evidence, covered = {}, set()
    applied = disposition == "confirmed_applied"
    for key in ids:
        timestamp, result = observations.get(key, (None, None))
        observed = parse_iso_datetime(timestamp)
        if not observed or observed <= created or not isinstance(result, dict) or result.get("ok") is False:
            return {}
        if result.get("clipFiles"):
            match = _curve_observation(ensure_dict(recovery.get("transactionOperation")), result, applied)
            if not match or match[0] not in targets:
                return {}
            covered.add(match[0])
            evidence[key] = match[1]
        elif "matches" in result:
            # A disk search corroborates a target, but a text hit cannot prove a write by itself.
            prefix = _path(project).rstrip("/") + "/"
            matches = [row for row in ensure_list(result["matches"]) if isinstance(row, dict)
                       and _path(row.get("path")).removeprefix(prefix) in targets]
            if not matches:
                return {}
            evidence[key] = {"matches": matches}
        else:
            read = ensure_dict(result.get("readback", result))
            matched = targets.intersection(_observed_targets(read, applied))
            if not matched:
                return {}
            evidence[key] = read
            covered.update(matched)
    return {"evidenceReadback": evidence} if targets <= covered else {}
