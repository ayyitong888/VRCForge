"""Join readable FX pages for a registered driver scan without storing curve payloads."""


DRIVER_SCAN = "vrcforge_scan_blendshape_drivers"


def validate_driver_selector(tool, arguments, result):
    if tool != DRIVER_SCAN:
        return
    if arguments.get("fxClipOffset", 0) != 0 or {"fxClipOffset", "nextFxClipOffset", "fxClipDriversTruncated"} & result.keys():
        raise ValueError("Select the complete driver scan, not a page offset or truncation flag.")
    if "fxClipDrivers" not in result:
        return
    rows = result["fxClipDrivers"]
    if isinstance(rows, list) and all(isinstance(row, dict) and row for row in rows):
        if "fxClipDriverCount" in result and result["fxClipDriverCount"] != len(rows):
            raise ValueError("fxClipDriverCount must match the complete fxClipDrivers array.")
        return
    if isinstance(rows, dict) and rows.keys() == {"contains"} and isinstance(rows["contains"], dict) and rows["contains"]:
        return
    raise ValueError("fxClipDrivers requires an exact array of driver objects or {contains: <nonempty driver object>}.")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _names(values):
    return isinstance(values, list) and all(_text(value) for value in values)


def _under_avatar(path, avatar):
    return _text(path) and (path == avatar or path.startswith(avatar + "/"))


def _query(args, result):
    avatar = result.get("avatarPath")
    if not _text(avatar) or args.get("avatarPath", avatar) != avatar:
        return None
    query = {"avatarPath": avatar, "scenePath": result.get("scenePath"), "mode": result.get("observationMode"),
             "projectPath": args.get("projectPath")}
    for field in ("blendshapeNames", "clipPaths"):
        values = result.get(field)
        requested = args.get(field, [])
        if (not _names(values) or not _names(requested) or len(set(values)) != len(values)
                or len(set(requested)) != len(requested) or set(values) != set(requested)):
            return None
        query[field] = sorted(values)
    renderers = result.get("renderers")
    if not isinstance(renderers, list) or not all(
        isinstance(row, dict) and _under_avatar(row.get("rendererPath"), avatar)
        and type(row.get("totalBlendshapeCount")) is int and row["totalBlendshapeCount"] >= 0 for row in renderers
    ):
        return None
    paths = {row["rendererPath"] for row in renderers}
    requested = args.get("rendererPaths", [])
    if not _names(requested) or (requested and set(requested) != paths):
        return None
    query["rendererPaths"] = sorted(set(requested))
    query["renderers"] = sorted(renderers, key=lambda row: row["rendererPath"])
    for field in ("staticNonZero", "fxClipDrivers", "maShapeChangers", "maBlendshapeSyncs", "aaoMeshRemovers"):
        rows = result.get(field)
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not isinstance(row, dict):
                return None
            if field in ("staticNonZero", "fxClipDrivers"):
                if not _text(row.get("rendererPath")) or row["rendererPath"] not in paths:
                    return None
            elif not _under_avatar(row.get("componentPath"), avatar):
                return None
    return query


def record_driver_page(receipt, check, coverage, key, contains):
    args, result = receipt["arguments"], receipt["result"]
    if (receipt.get("kind", "read") not in {"read", "skill"} or not isinstance(result, dict) or result.get("ok") is not True
            or result.get("unreadableDriverSources") != []):
        return False
    offset = result.get("fxClipOffset")
    more = result.get("fxClipDriversTruncated")
    if (type(offset) is not int or offset < 0 or type(more) is not bool
            or type(args.get("fxClipOffset", 0)) is not int or args.get("fxClipOffset", 0) != offset
            or result.get("driverScanComplete") is not (offset == 0 and not more)):
        return False
    query = _query(args, result)
    if query is None or ((offset or more) and query["mode"] not in ("edit", "play")):
        return False
    count = len(result["fxClipDrivers"])
    end = offset + count
    next_offset = result.get("nextFxClipOffset")
    if (not count and (more or offset)) or "nextFxClipOffset" not in result:
        return False
    if more:
        if type(next_offset) is not int or next_offset != end:
            return False
    elif next_offset is not None:
        return False

    # A selector for completion describes the combined scan, never an individual continuation.
    if not offset and not contains(args, check["arguments"]):
        return False
    chains = coverage.get(key, [])
    current = next((row for row in chains if isinstance(row, dict) and row.get("query") == query), None)
    if offset and (not current or current["nextFxClipOffset"] != offset):
        return False
    if current and not offset and more and end <= current["fxClipDriverCount"]:
        return False
    expected = check.get("result", {})
    expected = expected if isinstance(expected, dict) else {}
    expected_drivers = expected.get("fxClipDrivers")
    found = False
    if isinstance(expected_drivers, list):
        if end > len(expected_drivers) or not contains(result["fxClipDrivers"], expected_drivers[offset:end]):
            return False
    elif "fxClipDrivers" in expected:
        member = expected_drivers.get("contains") if isinstance(expected_drivers, dict) else None
        if not isinstance(member, dict) or not member:
            return False
        found = bool(offset and current.get("memberMatched")) or any(
            contains(row, member) for row in result["fxClipDrivers"]
        )
        if not more and not found:
            return False
    page_fields = {field: value for field, value in expected.items()
                   if field not in {"fxClipDrivers", "driverScanComplete", "fxClipDriverCount"}}
    if page_fields and not contains(result, page_fields):
        return False
    step_id = receipt.get("stepId")
    if current and receipt["id"] in current["receiptIds"]:
        # An unqualified parent still represents one indivisible observation.
        seen = [ref["stepId"] for ref in current.get("receiptSteps", ()) if ref["receiptId"] == receipt["id"]]
        if not step_id or not seen or step_id in seen:
            return False
    refs = current["receiptIds"] if offset else []
    if not more:
        if isinstance(expected_drivers, list) and end != len(expected_drivers):
            return False
        if expected.get("driverScanComplete", True) is not True or not contains(end, expected.get("fxClipDriverCount", end)):
            return False
    chain = {"query": query, "receiptIds": [*refs, receipt["id"]], "nextFxClipOffset": next_offset,
             "fxClipDriverCount": end, "driverScanComplete": not more}
    if found:
        chain["memberMatched"] = True
    steps = current.get("receiptSteps", []) if offset else []
    if step_id:
        steps = [*steps, {"receiptId": receipt["id"], "stepId": step_id}]
    if steps:
        chain["receiptSteps"] = steps
    coverage[key] = [row for row in chains if row is not current] + [chain]
    return not more
