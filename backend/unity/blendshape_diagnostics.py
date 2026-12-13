"""Pure-Python BlendShape diagnostics, and non-zero grouping."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

DEFAULT_NON_ZERO_INLINE_LIMIT = 60
STATIC_SCOPE_NOTICE = (
    "仅编辑模式下的静态 SkinnedMeshRenderer 权重，不包含 FX Animator、"
    "Modular Avatar Shape Changer 或 AAO 等构建/运行期驱动；排查驱动冲突需结合驱动扫描。"
)

def is_non_zero_weight(weight: Any) -> bool:
    """Return True when weight is finite and nonzero."""
    if isinstance(weight, bool) or weight is None:
        return False
    try:
        value = float(weight)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and value != 0


def _safe_weight(value: Any) -> float:
    try:
        weight = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return weight if math.isfinite(weight) else 0.0


def _avatar_renderers(export_payload: Mapping[str, Any] | None, avatar_path: str) -> list[Mapping[str, Any]]:
    if not isinstance(export_payload, Mapping):
        return []
    for avatar in export_payload.get("avatars") or ():
        if isinstance(avatar, Mapping) and avatar.get("avatarPath") == avatar_path:
            return [r for r in (avatar.get("renderers") or ()) if isinstance(r, Mapping)]
    return []


def _renderer_shapes_from_export(export_payload: Mapping[str, Any] | None, avatar_path: str) -> dict[str, list[tuple[str, float]]]:
    return {
        rpath: [
            (str(s.get("name") or s.get("blendshapeName") or ""), _safe_weight(s.get("currentWeight")))
            for s in (r.get("blendshapes") or ()) if isinstance(s, Mapping) and (s.get("name") or s.get("blendshapeName"))
        ]
        for r in _avatar_renderers(export_payload, avatar_path) if (rpath := str(r.get("rendererPath") or ""))
    }


def _collect_sibling_non_zero(
    shapes_by_renderer: Mapping[str, Sequence[tuple[str, float]]],
    queried_by_renderer: Mapping[str, set[str]],
    *,
    count_key: str,
) -> list[dict[str, Any]]:
    groups = []
    for path, selected in queried_by_renderer.items():
        active = [
            {"name": name, "currentWeight": weight}
            for name, weight in shapes_by_renderer.get(path, ())
            if name not in selected and is_non_zero_weight(weight)
        ]
        if active:
            groups.append({"rendererPath": path, count_key: len(active), "blendshapes": active})
    return groups


def build_filtered_scan_diagnostics(
    export_payload: Mapping[str, Any] | None, avatar_path: str, *,
    returned_rows: Sequence[Mapping[str, Any]],
    requested_renderer_paths: Sequence[str] | None = None,
    requested_blendshape_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Report actual non-zero siblings independently of their names."""
    selected: dict[str, set[str]] = {}
    for row in returned_rows:
        if path := str(row.get("rendererPath") or ""):
            if name := str(row.get("blendshapeName") or ""):
                selected.setdefault(path, set()).add(name)
            else:
                selected.setdefault(path, set())
    if requested_blendshape_names:
        renderers_by_path: dict[str, list[Mapping[str, Any]]] = {}
        for renderer in _avatar_renderers(export_payload, avatar_path):
            path = str(renderer.get("rendererPath") or "")
            renderers_by_path.setdefault(path, []).append(renderer)
        groups = []
        for path in dict.fromkeys(str(row.get("rendererPath") or "") for row in returned_rows):
            renderers = renderers_by_path.get(path, [])
            if not path or len(renderers) != 1:
                groups.append({"rendererPath": path, "status": "unknown"})
                continue
            active = []
            for position, shape in enumerate(renderers[0].get("blendshapes") or ()):
                if not isinstance(shape, Mapping):
                    continue
                name = shape.get("name") or shape.get("blendshapeName")
                weight = shape.get("currentWeight")
                if name and name not in selected[path] and is_non_zero_weight(weight):
                    index = shape.get("index")
                    active.append((float(weight), index if type(index) is int else position, name))
            active.sort(key=lambda item: (-item[0], item[1]))
            groups.append({"rendererPath": path, "otherNonZeroCount": len(active),
                           "blendshapes": [{"name": name, "currentWeight": weight} for weight, _, name in active[:8]],
                           "omittedCount": max(0, len(active) - 8)})
        return {"otherActiveBlendshapes": groups}
    for path in requested_renderer_paths or ():
        if path:
            selected.setdefault(path, set(requested_blendshape_names or ()))
    return {"otherActiveBlendshapes": _collect_sibling_non_zero(
        _renderer_shapes_from_export(export_payload, avatar_path), selected, count_key="otherNonZeroCount",
    )}


def build_non_zero_blendshape_report(
    export_payload: Mapping[str, Any] | None, avatar_path: str, *,
    rows: Sequence[Mapping[str, Any]], requested_renderer_paths: Sequence[str] | None = None,
    max_inline_entries: int = DEFAULT_NON_ZERO_INLINE_LIMIT,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Group non-zero static blendshapes by renderer and collapse large unfiltered responses."""
    non_zero_rows = [dict(row) for row in rows if is_non_zero_weight(row.get("currentWeight"))]
    renderers = _avatar_renderers(export_payload, avatar_path)
    total_by_renderer = {str(r.get("rendererPath") or ""): len(r.get("blendshapes") or ()) for r in renderers if r.get("rendererPath")}
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in non_zero_rows:
        if rpath := str(row.get("rendererPath") or ""):
            grouped.setdefault(rpath, []).append(row)
    ordered_paths = (
        list(dict.fromkeys(requested_renderer_paths))
        if requested_renderer_paths is not None
        else list(dict.fromkeys([*[str(r.get("rendererPath") or "") for r in renderers if str(r.get("rendererPath") or "") in grouped], *grouped]))
    )
    collapsed = requested_renderer_paths is None and len(non_zero_rows) > max_inline_entries
    groups: list[dict[str, Any]] = []
    for rpath in ordered_paths:
        items = grouped.get(rpath, [])
        entry: dict[str, Any] = {"rendererPath": rpath, "nonZeroCount": len(items), "totalBlendshapeCount": total_by_renderer.get(rpath, len(items))}
        if not collapsed:
            entry["nonZeroBlendshapes"] = [{"name": str(i.get("blendshapeName") or ""), "currentWeight": _safe_weight(i.get("currentWeight"))} for i in items]
        groups.append(entry)
    report: dict[str, Any] = {
        "nonZeroOnly": True, "nonZeroTotalCount": len(non_zero_rows), "nonZeroRendererCount": sum(1 for g in groups if g["nonZeroCount"] > 0),
        "collapsedToCountsOnly": collapsed, "inlineLimit": max_inline_entries, "nonZeroByRenderer": groups, "staticScopeNotice": STATIC_SCOPE_NOTICE,
    }
    if not collapsed:
        return report, non_zero_rows
    top = [g["rendererPath"] for g in sorted(groups, key=lambda i: (-i["nonZeroCount"], i["rendererPath"]))[:3] if g["nonZeroCount"] > 0]
    report["expandHint"] = f"Found {len(non_zero_rows)} non-zero static blendshapes (exceeds inline limit {max_inline_entries}); pass nonZeroOnly=true with specific rendererPaths=[...] to expand details."
    if top:
        report["nextRequest"] = {"tool": "vrcforge_scan_blendshapes", "arguments": {"avatarPath": avatar_path, "scope": "all", "nonZeroOnly": True, "rendererPaths": top}}
    return report, []


def _build_co_active_from_renderer_map(renderer_shapes: Mapping[str, Sequence[tuple[str, float]]], adjustments: Sequence[Any]) -> dict[str, Any]:
    touched_by_renderer: dict[str, set[str]] = {}
    for item in adjustments:
        getter = item.get if isinstance(item, Mapping) else lambda k: getattr(item, k, None)
        rpath = str(getter("rendererPath") or getter("renderer_path") or "").strip()
        bname = str(getter("blendshapeName") or getter("blendshape_name") or "").strip()
        if rpath and bname:
            touched_by_renderer.setdefault(rpath, set()).add(bname)
    return {"coActiveNonZeroOnTouchedRenderers": _collect_sibling_non_zero(
        renderer_shapes, touched_by_renderer, count_key="coActiveNonZeroCount",
    )}


def build_co_active_diagnostics(export_payload: Mapping[str, Any] | None, avatar_path: str, adjustments: Sequence[Any]) -> dict[str, Any]:
    """Identify non-zero sibling shapes on touched renderers from an export payload."""
    return _build_co_active_from_renderer_map(_renderer_shapes_from_export(export_payload, avatar_path), adjustments)


def build_co_active_diagnostics_from_targets(allowed_targets: Mapping[tuple[str, str], Mapping[str, Any]], adjustments: Sequence[Any]) -> dict[str, Any]:
    """Identify non-zero sibling shapes on touched renderers from allowed_targets index."""
    by_renderer: dict[str, list[tuple[str, float]]] = {}
    for (rpath, bname), info in allowed_targets.items():
        if rpath and bname and isinstance(info, Mapping):
            by_renderer.setdefault(rpath, []).append((bname, _safe_weight(info.get("currentWeight"))))
    return _build_co_active_from_renderer_map(by_renderer, adjustments)
