"""Bind a recovery decision to later observations from its owning session."""
from backend.approval import restore_authorization
from backend.approval.recovery_targets import _ASSET_PATH_KEYS, _OBJECT_TARGET_KEYS
from backend.common.values import ensure_dict, ensure_list, parse_iso_datetime
from backend.unity.transaction_contract import NAME as TRANSACTION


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
    return targets


def _curve_observation(operation, result, applied):
    """A preview's plan is the requested edit. Only previewCurves describes the observed value."""
    current = ensure_dict(operation.get("current"))
    persisted = ensure_dict(current.get("readback"))
    members = ensure_dict(operation.get("scope")).get("diff") or ()
    member = next((row for row in members if row.get("id") == current.get("id")), {})
    preview = ensure_dict(member.get("preview"))
    binding = ensure_dict(preview.get("plan"))
    plan = result.get("plan")
    if isinstance(plan, list) and len(plan) == 1:
        plan = plan[0]
    keys = ("bindingPath", "componentType", "propertyName")
    if not isinstance(plan, dict) or any(key not in binding or binding[key] != plan.get(key) for key in keys):
        return None
    for before in preview.get("clipFiles") or ():
        path, guid = before.get("clipPath"), before.get("assetGuid")
        if not path or not guid:
            continue
        if applied:
            if (current.get("persistedReadback") is not True or persisted.get("persisted") is not True
                    or persisted.get("clipPath") != path or persisted.get("assetGuid") != guid
                    or not persisted.get("fileDigest") or "curve" not in persisted
                    or not (isinstance(persisted["curve"], dict)
                            or binding.get("action") == "delete_curve" and persisted.get("keyCount") == 0)):
                continue
            expected = [persisted["curve"]]
        else:
            expected = before.get("previewCurves")
        for clip in ensure_list(result.get("clipFiles")):
            if (isinstance(clip, dict) and clip.get("clipPath") == path and clip.get("assetGuid") == guid
                    and expected and clip.get("previewCurves") == expected):
                return path, {"clipFiles": [clip], "binding": {key: binding[key] for key in keys}}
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
            path = row.get(key)
            if isinstance(path, str):
                paths.add(path.replace("\\", "/"))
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
            prefix = project.replace("\\", "/").rstrip("/") + "/"
            matches = [row for row in ensure_list(result["matches"]) if isinstance(row, dict)
                       and str(row.get("path") or "").replace("\\", "/").removeprefix(prefix) in targets]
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
