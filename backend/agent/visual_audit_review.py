"""Project multi-angle evidence without conflating a local answer and a group pass."""

from collections.abc import Mapping

from backend.common.values import ensure_dict


FIELDS = ("reviewMode", "groupStatus", "overallStatus", "coverageComplete", "visualVerified",
          "captureEvidenceVerified", "assessableAngles", "uncoveredAngles", "confirmedFindings",
          "targetAssessment", "targetStatus")


def temporary_hidden(value):
    return any(source.get(key) for source in (value, ensure_dict(value.get("capture")))
               for key in ("temporaryHiddenRenderers", "hideRendererPaths", "temporaryHidden"))


def project(views, bounded, checks):
    raw = next((view for view in views if "overallStatus" in view or "targetAssessment" in view
                or "visualVerified" in view), {})
    result = {**bounded, **{key: raw[key] for key in FIELDS if key in raw}}
    visual = raw.get("visualVerification")
    summary = str(visual.get("summary") or "")[:600] if isinstance(visual, Mapping) else ""
    if summary:
        result["summary"] = summary
    status = raw.get("overallStatus")
    if raw.get("reviewMode") == "targeted_question":
        target = raw.get("targetAssessment")
        target = target if isinstance(target, Mapping) else {}
        status = target.get("status") or "inconclusive"
        result["targetStatus"] = status
        assessable = target.get("targetAssessable") is True
        verified = raw.get("captureEvidenceVerified") is True
        checks = [
            {"kind": "targetAssessable", "state": "passed" if assessable else "unknown"},
            {"kind": "targetStatus", "state": status},
            {"kind": "captureEvidenceVerified", "state": "passed" if verified else "failed"},
        ]
        if verified and assessable and status in {"pass", "clipping"}:
            # The target can be clear even when another angle establishes a defect.
            passed = status == "pass" and not raw.get("confirmedFindings")
            return {**result, "what": "The local visual question was answered.",
                    "verification": {"state": "passed" if passed else "failed", "checks": checks}}
    elif status in (None, "pass") and all(check["state"] == "passed" for check in checks):
        return {**result, "verification": {"state": "passed", "checks": checks}}

    uncertain = status == "inconclusive" and not raw.get("confirmedFindings")
    what = "The visual evidence is inconclusive." if uncertain else "The multi-angle visual audit did not pass."
    instruction = ("Get an unobstructed view of the target or compare it with its baseline." if uncertain else
                   "Inspect the confirmed findings and uncovered angles, correct the cause, and verify again.")
    return {**result, "status": "failed", "what": what, "summary": summary or what, "why": summary or what,
            "next": {"action": "follow_instruction", "instruction": instruction},
            "error": {"type": "verification", "retryable": not uncertain, "nextActions": [instruction],
                      "code": "visual_evidence_inconclusive" if uncertain else "verification_failed"},
            "verification": {"state": "failed", "checks": checks}}
