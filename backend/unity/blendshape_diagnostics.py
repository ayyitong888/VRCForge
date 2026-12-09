"""Pure-Python BlendShape diagnostics, non-zero grouping, and session fact cache."""

from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import json
import math
import os
import re
from threading import Lock
from typing import Any, Iterable, Mapping, Sequence

DEFAULT_NON_ZERO_INLINE_LIMIT = 60
STATIC_SCOPE_NOTICE = (
    "仅编辑模式下的静态 SkinnedMeshRenderer 权重，不包含 FX Animator、"
    "Modular Avatar Shape Changer 或 AAO 等构建/运行期驱动；排查驱动冲突需结合驱动扫描。"
)

_TOKEN_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[0-9]+|[\u4e00-\u9fff]+|[\u3040-\u30ff]+|[\uac00-\ud7af]+")
_GENERIC_MODIFIER_TOKENS = frozenset(
    "on off set option opt wear with without no none all default normal base big small large medium mini "
    "max min up down left right top bottom inner outer in out open close narrow wide long short high low "
    "flat full half plus minus more less size shape morph blend key mode type var alt fix adjust toggle "
    "enable disable true false vrc".split()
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


def tokenize_blendshape_name(name: str) -> frozenset[str]:
    """Split a blendshape name into normalized domain tokens without generic modifiers."""
    tokens: set[str] = set()
    for raw in _TOKEN_SPLIT_RE.findall(str(name or "")):
        if raw.isdigit():
            continue
        is_ascii = raw.isascii()
        token = raw.lower() if is_ascii else raw
        if is_ascii:
            if len(token) <= 1:
                continue
            if len(token) > 3 and token.endswith("s") and not token.endswith(("ss", "us", "is")):
                token = token[:-1]
        if token not in _GENERIC_MODIFIER_TOKENS:
            tokens.add(token)
    return frozenset(tokens)


def shared_domain_tokens(name_a: str, name_b: str) -> list[str]:
    """Return sorted shared non-modifier tokens between two blendshape names."""
    return sorted(tokenize_blendshape_name(name_a) & tokenize_blendshape_name(name_b))


def compute_blendshape_name_list_fingerprint(names: Sequence[str]) -> str:
    """Compute a stable SHA-256 fingerprint over an ordered list of blendshape names."""
    payload = json.dumps([str(name) for name in names], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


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
    queries_by_renderer: Sequence[tuple[str, set[str], Sequence[str]]],
    *, count_key: str, target_key: str, active_key: str, weight_key: str, write_mode: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    groups: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for rpath, excluded, probe_names in queries_by_renderer:
        entries = shapes_by_renderer.get(rpath)
        if not entries:
            continue
        others = [(n, w) for n, w in entries if n not in excluded and is_non_zero_weight(w)]
        if not others:
            continue
        groups.append({"rendererPath": rpath, count_key: len(others), "blendshapes": [
            {"name": name, "currentWeight": weight} for name, weight in others
        ]})
        for q_name in probe_names:
            for other_name, other_weight in others:
                if shared := shared_domain_tokens(q_name, other_name):
                    msg = (
                        f"Target renderer '{rpath}' already has active non-zero shape '{other_name}' ({other_weight}) sharing domain token(s) {shared} with '{q_name}'. Not modified automatically; verify whether stacking is intended."
                        if write_mode else
                        f"Renderer '{rpath}' has co-active non-zero shape '{other_name}' ({other_weight}) sharing domain token(s) {shared} with '{q_name}'."
                    )
                    warning: dict[str, Any] = {"rendererPath": rpath, target_key: q_name, active_key: other_name, weight_key: other_weight, "sharedTokens": shared, "message": msg}
                    if write_mode:
                        warning["autoModified"] = False
                    warnings.append(warning)
    return groups, warnings


def build_filtered_scan_diagnostics(
    export_payload: Mapping[str, Any] | None, avatar_path: str, *,
    returned_rows: Sequence[Mapping[str, Any]],
    requested_renderer_paths: Sequence[str] | None = None,
    requested_blendshape_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Surface non-zero sibling shapes and domain-token overlap warnings on filtered scans."""
    returned_names: dict[str, set[str]] = {}
    inspected_list: list[str] = []
    for row in returned_rows:
        rpath, bname = str(row.get("rendererPath") or ""), str(row.get("blendshapeName") or "")
        if rpath:
            inspected_list.append(rpath)
            if bname:
                returned_names.setdefault(rpath, set()).add(bname)
    inspected = list(dict.fromkeys([*inspected_list, *(r for r in (requested_renderer_paths or ()) if r)]))
    shapes_by_renderer = _renderer_shapes_from_export(export_payload, avatar_path)
    req_names = [str(n) for n in (requested_blendshape_names or ()) if str(n)]
    queries = [(rp, returned_names.get(rp, set()), sorted(returned_names[rp]) if rp in returned_names else req_names) for rp in inspected]
    groups, warnings = _collect_sibling_non_zero(
        shapes_by_renderer, queries, count_key="otherNonZeroCount", target_key="queriedBlendshape",
        active_key="otherActiveBlendshape", weight_key="otherCurrentWeight", write_mode=False,
    )
    return {"otherActiveBlendshapes": groups, "siblingActiveWarnings": warnings}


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
    touched_by_renderer: dict[str, list[str]] = {}
    for item in adjustments:
        getter = item.get if isinstance(item, Mapping) else lambda k: getattr(item, k, None)
        rpath = str(getter("rendererPath") or getter("renderer_path") or "").strip()
        bname = str(getter("blendshapeName") or getter("blendshape_name") or "").strip()
        if rpath and bname and bname not in touched_by_renderer.setdefault(rpath, []):
            touched_by_renderer[rpath].append(bname)
    queries = [(rp, set(names), names) for rp, names in touched_by_renderer.items()]
    groups, warnings = _collect_sibling_non_zero(
        renderer_shapes, queries, count_key="coActiveNonZeroCount", target_key="targetBlendshape",
        active_key="coActiveBlendshape", weight_key="coActiveCurrentWeight", write_mode=True,
    )
    return {"coActiveNonZeroOnTouchedRenderers": groups, "coActiveOverlapWarnings": warnings}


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


@dataclass(frozen=True, slots=True)
class RendererBlendshapeFact:
    session_id: str
    project_root: str
    avatar_path: str
    renderer_path: str
    name_list_fingerprint: str
    total_blendshape_count: int
    non_zero_weights: tuple[tuple[str, float], ...]

    def non_zero_dict(self) -> dict[str, float]:
        return dict(self.non_zero_weights)


def _norm_project_root(project_root: str) -> str:
    raw = str(project_root or "").strip()
    return (os.path.normpath(raw).casefold() if os.name == "nt" else os.path.normpath(raw)) if raw else ""


class BlendshapeFactCache:
    """Session-scoped blendshape fact cache with diff updates and name-list fingerprints."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: dict[tuple[str, str, str, str], RendererBlendshapeFact] = {}

    def observe_export(self, export_payload: Mapping[str, Any], *, session_id: str, project_root: str, avatar_path: str) -> None:
        """Replace the session's facts with the latest full avatar export."""
        norm_root, sess = _norm_project_root(project_root), str(session_id or "")
        if not norm_root or not sess:
            return
        renderers = _avatar_renderers(export_payload, avatar_path)
        with self._lock:
            scope = (sess, norm_root, avatar_path)
            for key in tuple(self._entries):
                if key[:3] == scope:
                    del self._entries[key]
            for renderer in renderers:
                rpath = str(renderer.get("rendererPath") or "")
                if not rpath:
                    continue
                shapes = [s for s in (renderer.get("blendshapes") or ()) if isinstance(s, Mapping)]
                names = [str(s.get("name") or s.get("blendshapeName") or "") for s in shapes]
                fingerprint = compute_blendshape_name_list_fingerprint(names)
                non_zero = tuple((n, _safe_weight(s.get("currentWeight"))) for n, s in zip(names, shapes) if n and is_non_zero_weight(s.get("currentWeight")))
                self._entries[(*scope, rpath)] = RendererBlendshapeFact(
                    session_id=sess, project_root=norm_root, avatar_path=avatar_path, renderer_path=rpath,
                    name_list_fingerprint=fingerprint, total_blendshape_count=len(shapes), non_zero_weights=non_zero,
                )

    def get_verified(self, *, session_id: str, project_root: str, avatar_path: str, renderer_path: str, current_blendshape_names: Sequence[str]) -> RendererBlendshapeFact | None:
        """Return cached renderer facts; evict and return None if name-list fingerprint drifted."""
        key = (str(session_id or ""), _norm_project_root(project_root), avatar_path, renderer_path)
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if compute_blendshape_name_list_fingerprint(current_blendshape_names) != entry.name_list_fingerprint:
                self._entries.pop(key, None)
                return None
            return entry

    def apply_write_diff(self, adjustments: Sequence[Mapping[str, Any]], *, project_root: str, avatar_path: str) -> None:
        """Update cached weights on touched renderers from post-write diff or evict unverified ones."""
        norm_root = _norm_project_root(project_root)
        by_renderer: dict[str, list[Mapping[str, Any]]] = {}
        for item in adjustments:
            if isinstance(item, Mapping) and (rp := str(item.get("rendererPath") or item.get("renderer_path") or "").strip()):
                by_renderer.setdefault(rp, []).append(item)
        with self._lock:
            for rpath, items in by_renderer.items():
                unverified = any(
                    item.get("verified") is not True or item.get("actualWeight") is None for item in items
                )
                for key in [k for k in self._entries if k[1:] == (norm_root, avatar_path, rpath)]:
                    if unverified:
                        del self._entries[key]
                        continue
                    prev = self._entries[key]
                    weights = prev.non_zero_dict()
                    for item in items:
                        if not (bname := str(item.get("blendshapeName") or item.get("blendshape_name") or "").strip()):
                            continue
                        raw_w = item["actualWeight"]
                        if is_non_zero_weight(raw_w):
                            weights[bname] = float(raw_w)
                        else:
                            weights.pop(bname, None)
                    self._entries[key] = replace(prev, non_zero_weights=tuple(weights.items()))

    def invalidate_for_write(self, *, project_root: str, avatar_path: str = "", renderer_paths: Iterable[str] | None = None) -> None:
        """Invalidate matching cached entries after a non-diff write mutation."""
        norm_root = _norm_project_root(project_root)
        renderer_set = set(renderer_paths) if renderer_paths is not None else None
        with self._lock:
            for key in tuple(self._entries):
                if ((not norm_root or key[1] == norm_root) and (not avatar_path or key[2] == avatar_path)
                        and (renderer_set is None or key[3] in renderer_set)):
                    del self._entries[key]

    def handle_write_invalidation(self, project_root: str, _reason: str, outcome: Any = None) -> None:
        """Route completed write outcomes to diff refresh for blendshape edits or invalidation otherwise."""
        if (isinstance(outcome, Mapping) and outcome.get("schema") == "vrcforge.blendshape.write.receipt.v1"
                and outcome.get("ok") is True and outcome.get("verified") is True):
            selected = outcome.get("selectedAvatar")
            avatar_path = str(selected.get("avatarPath") or "") if isinstance(selected, Mapping) else ""
            changes = outcome.get("verifiedChanges")
            if project_root and avatar_path and isinstance(changes, list) and changes:
                self.apply_write_diff(changes, project_root=project_root, avatar_path=avatar_path)
                return
        self.invalidate_for_write(project_root=project_root)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def size(self) -> int:
        with self._lock:
            return len(self._entries)
