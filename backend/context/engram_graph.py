"""Resolve small mechanism slices and derive scoped verification checks."""

import re

from backend.common.values import ensure_dict, ensure_list
from backend.context.domain_pitfalls_data import MECHANISMS, REGION_ALIASES, VERIFY_CHECK_TEMPLATES

IMPACT_TOOL = "vrcforge_inspect_blendshape_impact"
_POLICY = "惯例提示，以现场实测与组件扫描为准"
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _normalized(text):
    return " ".join(re.sub(r"[^\w]+|_", " ", _CAMEL.sub(" ", text).casefold()).split())


def _alias_pattern(term):
    term = re.escape(_normalized(term))
    return rf"(?<![a-z0-9]){term}(?![a-z0-9])" if term.isascii() else term


_ALIASES = {key: re.compile("|".join(map(_alias_pattern, terms))) for key, (terms, _, _) in MECHANISMS.items()}
_REGIONS = re.compile("|".join(f"(?P<{key}>" + "|".join(map(_alias_pattern, terms)) + ")"
                              for key, terms in REGION_ALIASES.items()))
_DEFECTS = re.compile(
    "|".join(map(_alias_pattern, ("missing", "gone", "still wrong", "looks wrong", "clipping", "collapsed",
                                  "没了", "不见", "缺失", "仍有问题", "不对劲", "不对", "穿模", "露底", "塌陷",
                                  "見えない", "消えた", "めり込み")))
)


def regions_in(*texts):
    return tuple(dict.fromkeys(match.lastgroup for text in texts if isinstance(text, str)
                               for match in _REGIONS.finditer(_normalized(text))))


def objection_regions(text):
    return regions_in(text) if isinstance(text, str) and _DEFECTS.search(_normalized(text)) else ()


def resolve_warning_slice(observed_entities=(), *, tool_name="", tool_error="", user_objection=""):
    """Rank live aliases before neighboring mechanisms, stopping after two hops."""
    observed = tuple(dict.fromkeys(_normalized(value) for entity in observed_entities
                                   if isinstance(value := entity.get("value") if isinstance(entity, dict) else entity, str)))
    symptom = _normalized(user_objection) if objection_regions(user_objection) else ""
    tool = _normalized(tool_name)
    error = _normalized(tool_error)
    direct = []
    for key, pattern in _ALIASES.items():
        hits = sum(bool(pattern.search(value)) for value in observed)
        score = (bool(symptom and pattern.search(symptom)), bool(hits), bool(pattern.search(tool)),
                 bool(pattern.search(error)), hits)
        if any(score):
            direct.append((score, key))
    ordered = [key for _, key in sorted(direct, key=lambda pair: pair[0], reverse=True)]
    frontier = ordered.copy()
    for _ in range(2):
        frontier = list(dict.fromkeys(neighbor for key in frontier for neighbor in MECHANISMS[key][1]
                                      if neighbor not in ordered))
        ordered.extend(frontier)
        if len(ordered) >= 3:
            break
    return [{"mechanismId": key, "warning": f"{_POLICY}。{MECHANISMS[key][2]}"} for key in ordered[:3]]


def measured_regions_for_write(steps, avatar_path, touched_renderers):
    """Use the latest measured regions for each exact shape that the write touched."""
    pending = {(path, name) for path, labels in touched_renderers.items() for name in labels[1:] if name}
    measured = {}
    for step in reversed(steps):
        if not pending:
            break
        if step.get("tool") != IMPACT_TOOL or step.get("status") not in {"executed", "done"}:
            continue
        result = ensure_dict(step.get("result"))
        if result.get("ok") is not True or result.get("avatarPath") != avatar_path:
            continue
        for analysis in map(ensure_dict, ensure_list(result.get("analyses"))):
            path, name = analysis.get("rendererPath"), analysis.get("shapeName")
            if (path, name) not in pending:
                continue
            pending.remove((path, name))
            for row in map(ensure_dict, ensure_list(analysis.get("affectedRegions"))):
                region = row.get("region")
                if isinstance(region, str) and region not in {"", "unclassified"} and row.get("vertexCount", 0) > 0:
                    measured.setdefault(path, {})[region] = None
    return measured


def derive_suspicion_checks(touched_renderers, touched_regions, has_multi_wardrobe, observed_drivers,
                            user_objection_regions, *, avatar_path="", target_path="", requires_readback=False,
                            measured_regions=None):
    """Build per-renderer checks. Keep unknown anatomy tied to the actual mesh."""
    fallback = tuple(dict.fromkeys((*touched_regions, *user_objection_regions))) or regions_in(*observed_drivers)
    targets = {path: tuple((measured_regions or {}).get(path, ())) or regions_in(*labels) or fallback
               for path, labels in touched_renderers.items()}
    if not targets and (fallback or target_path):
        targets[""] = fallback

    def check(kind, region="", renderer=""):
        location = f":[{region or '受影响网格'}]" if kind != "wardrobe_roundtrip_readback" else ""
        object_path = target_path if not renderer and kind == "region_closeup_capture" else ""
        target = renderer or object_path or avatar_path
        return {"checkId": f"{kind}{location}" + (f"@{target}" if target else ""),
                "origin": "harness", "category": "visual_review", "status": "open",
                "requiredEvidenceKind": kind, "summaryOneLine": VERIFY_CHECK_TEMPLATES[kind].format(region=region or renderer or target_path or "受影响网格"),
                **({"region": region} if region else {}), **({"rendererPath": renderer} if renderer else {}),
                **({"targetPath": object_path} if object_path else {}),
                **({"avatarPath": avatar_path} if avatar_path else {})}

    kinds = ("sibling_and_driver_check", "region_closeup_capture")
    checks = [check(kind, region, path) for path, regions in targets.items() for region in regions or ("",) for kind in kinds]
    if requires_readback:
        checks.extend(check("post_write_readback", next(iter(regions), ""), path) for path, regions in targets.items())
    if has_multi_wardrobe and avatar_path:
        checks.append(check("wardrobe_roundtrip_readback"))
    return checks
