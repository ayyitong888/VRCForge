"""Resolve small mechanism slices."""

import re

from backend.context.domain_pitfalls_data import MECHANISMS, REGION_ALIASES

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
