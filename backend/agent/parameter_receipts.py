"""Surface measured synchronized parameter overruns in the delivered answer."""
from collections.abc import Mapping

from backend.common.values import ensure_dict, summarize_text
from parameter_bit_packing import MAX_PARAMETER_COST


def over_budget_notice(steps):
    latest = {}
    for step in steps or ():
        if not isinstance(step, Mapping) or step.get("tool") != "vrcforge_scan_parameters":
            continue
        result = ensure_dict(step.get("result"))
        if not result or result.get("ok") is False:
            continue
        latest[str(result.get("avatarPath") or result.get("avatarName") or "")] = result

    warnings = []
    for avatar, result in latest.items():
        source = ensure_dict(result.get("sourceDescriptorUsage"))
        merged = ensure_dict(result.get("mergedParameterUsage"))
        before = len(warnings)
        for stage, usage in (("源参数", source), ("NDMF 构建前合并估算", merged)):
            if usage is merged and merged.get("available") is not True:
                continue
            bits = usage.get("totalBitUsage")
            if type(bits) is not int or bits <= MAX_PARAMETER_COST:
                continue
            warnings.append(f"{summarize_text(avatar, 120)} {stage}同步位宽 {bits} / {MAX_PARAMETER_COST} bit，"
                            f"超出 {bits - MAX_PARAMETER_COST} bit。")
        if len(warnings) == before:
            continue
        toggles = {row.get("name") for row in result.get("referenceValueDomains") or ()
                   if isinstance(row, dict) and isinstance(row.get("name"), str)
                   and any(isinstance(ref, dict) and ref.get("controlType") == "Toggle"
                           for ref in row.get("menuReferences") or ())}
        candidates = [summarize_text(p["name"], 80) for p in source.get("parameterNames") or ()
                      if isinstance(p, dict) and p.get("networkSynced") is True and p.get("valueType") == "Bool"
                      and isinstance(p.get("name"), str) and p["name"] in toggles]
        if candidates:
            warnings.append("可复核的同步开关（尚未确定可移除）包括 " + "、".join(candidates[:10]) + "。")
    if warnings:
        warnings.append("请确认要保留或调整哪些开关。未经确认不自动压缩或移除参数。")
    return "\n".join(warnings)
