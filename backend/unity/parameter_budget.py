"""Read synced parameter costs from Avatar scans without changing the Avatar."""
import re
import unicodedata
from collections.abc import Mapping

from backend.common.values import ensure_dict, ensure_list, summarize_text


MAX_PARAMETER_COST = 256


def parameter_scan(step):
    if step.get("tool") == "vrcforge_scan_parameters" and isinstance(step.get("result"), Mapping):
        return step["result"]
    return {}


def _bits(usage):
    total = usage.get("totalBitUsage")
    return total if type(total) is int and total >= 0 else None


def merged_bits(scan):
    usage = scan.get("mergedParameterUsage")
    if isinstance(usage, Mapping) and usage.get("available") is True:
        return _bits(usage)
    return None


def _synced_switches(scan, source):
    toggles = {
        row["name"] for row in ensure_list(scan.get("referenceValueDomains"))
        if isinstance(row, dict) and isinstance(row.get("name"), str)
        and any(ensure_dict(ref).get("controlType") == "Toggle" for ref in ensure_list(row.get("menuReferences")))
    }
    names = dict.fromkeys(
        row["name"] for row in ensure_list(source.get("parameterNames"))
        if isinstance(row, dict) and row.get("networkSynced") is True and row.get("valueType") == "Bool"
        and isinstance(row.get("name"), str) and row["name"] in toggles
    )
    return "、".join(summarize_text(s, 80) for s in list(names)[:10])


def _reports_by_avatar(reply, avatars):
    if len(avatars) < 2:
        return dict.fromkeys(avatars, reply)
    # Bound each measurement to the preceding target. A path may be a prefix of another path.
    names = sorted(avatars, key=len, reverse=True)
    parts = re.split("(" + "|".join(map(re.escape, names)) + ")", reply)
    reports = {}
    for avatar, passage in zip(parts[1::2], parts[2::2]):
        reports.setdefault(avatar, []).append(passage)
    return {avatar: "\n".join(rows) for avatar, rows in reports.items()}


def _reported(reply, total):
    # Compare quantities, not prose. An isolated number or assurance isn't a budget report.
    for line in reply.splitlines():
        text = unicodedata.normalize("NFKC", line).replace("*", "").replace("`", "")
        if re.search(rf"(?<![\d.]){total}\s*(?:bits?\s*)?/\s*{MAX_PARAMETER_COST}(?!\d)", text, re.I):
            return True
        bits = set(re.findall(r"(?<![\d.])(\d+)\s*(?:bits?(?![a-z])|位)", text, re.I))
        if str(total) in bits and (str(MAX_PARAMETER_COST) in bits or str(total - MAX_PARAMETER_COST) in bits):
            return True
    return False


def over_budget_notice(steps, reply):
    """One notice for the latest measured costs in this completed turn."""
    latest = {}
    for step in steps or ():
        scan = parameter_scan(ensure_dict(step))
        if scan.get("ok") is not True or step.get("historical"):
            continue
        outcome = ensure_dict(step.get("outcome"))
        if step.get("status", "executed") != "executed" or outcome.get("status", "ok") != "ok":
            continue
        source = ensure_dict(scan.get("sourceDescriptorUsage"))
        initial, merged = _bits(source), merged_bits(scan)
        if initial is None and merged is None:
            continue
        avatar = scan.get("avatarPath") or scan.get("avatarName")
        if isinstance(avatar, str) and avatar:
            latest[avatar] = scan, source, initial, merged

    if not latest:
        return ""
    reports = _reports_by_avatar(reply, latest)
    warnings = []
    for avatar, (scan, source, initial, merged) in latest.items():
        costs = {}
        for stage, total in (("源参数", initial), ("NDMF 构建前合并估算", merged)):
            if total is not None and total > MAX_PARAMETER_COST:
                costs.setdefault(total, []).append(stage)
        missing = [
            f"{'、'.join(stages)} {total} / {MAX_PARAMETER_COST} bit，超出 {total - MAX_PARAMETER_COST} bit"
            for total, stages in costs.items() if not _reported(reports.get(avatar, ""), total)
        ]
        if not missing:
            continue
        warnings.append(f"{summarize_text(avatar, 120)} 的同步参数扫描结果超限。{'。'.join(missing)}。")
        if switches := _synced_switches(scan, source):
            warnings.append(f"可复查的同步开关包括 {switches}，尚未判断能否移除。")
    if warnings:
        warnings.append("调整或压缩参数前需确认要保留的开关。")
    return "\n".join(warnings)
