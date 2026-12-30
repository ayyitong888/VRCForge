from unittest.mock import patch

import pytest
from pydantic import ValidationError

from agent_task_loop import apply_declared_verification
from backend.agent.runtime_review import observation_evidence
from backend.unity import vision_audit
from dashboard_api_models import ManagedVisionAuditMultiRequest


ROOT = "a" * 32
IDENTITY = {"avatarPath": "Avatar", "coreIdentity": "editor", "avatarInstanceId": 17,
            "animatorInstanceId": 53, "managerPath": "Manager", "scenePath": "Scene"}


def observation_run(*, protruding=(), missing_region=(), read_tasks=(0, 1), bad_uri_task=()):
    jobs = (ROOT, "b" * 32)
    receipts = [dict(jobId=job, taskIndex=index, status="completed", stateIndices=[0], viewIndices=[index])
                for index, job in enumerate(jobs)]
    start = {"tool": "vrcforge_start_runtime_observation", "harnessObservedAt": "2026-12-30T12:00:00Z",
             "result": {"schema": "vrcforge.runtime_observation.v1", "jobId": ROOT, **IDENTITY}}
    steps = [start]
    for task_index in read_tasks:
        job = jobs[task_index]
        frames = []
        for sample_index, region in ((0, "diagnostic"), (1, "upper" if task_index == 0 else "lower")):
            views = []
            for view_index in range(2):
                file_index = sample_index * 2 + view_index
                path_index = file_index if task_index not in bad_uri_task else file_index + 7
                views.append({"viewRegion": region, "sourceViewIndex": view_index, "projectionVerified": True,
                              "includesFeet": True, "mimeType": "image/png",
                              "resourceUri": f"vrcforge://runtime-observation/{job}/frames/{path_index}?context=runtime%3Aparent"})
            mesh = {"complete": region not in missing_region, "unmeasuredPairs": ["missing"] if region in missing_region else [],
                    "pairs": [{"innerPath": "Avatar/Body", "outerPath": "Avatar/Cloth",
                               "confirmedProtrudingCount": 3 if region in protruding else 0}]}
            frames.append({**views[0], "additionalViews": [views[1]], "sampleIndex": sample_index,
                           "stateIndex": 0, "stability": "no_transition_observed_stability_unconfirmed",
                           "parameters": [{"parameterName": "Wardrobe", "expected": 7, "actual": 7, "matches": True}],
                           "regions": [{"region": region, "measurement": {"meshCoverage": mesh}}]})
        result = {"schema": "vrcforge.runtime_observation.v1", "jobId": job, "observationRunId": ROOT,
                  **IDENTITY, "status": "completed", "runStatus": "completed", "verified": True,
                  "coverageComplete": True, "taskIndex": task_index, "taskCount": 2,
                  "taskReceipts": receipts, "frames": frames,
                  "restoration": [{"parameterName": "Wardrobe", "initialValue": 0, "actualValue": 0, "restored": True}],
                  "settledSampleIndices": [1]}
        steps.append({"tool": "vrcforge_get_runtime_observation", "actionId": f"read-{task_index}",
                      "result": result, "modelSeenCaptureIds": [f"{job}:{index}" for index in range(4)]})
    return steps


@pytest.mark.parametrize(("case", "confirmed", "unread", "uncovered", "complete"), [
    ("all-clear", False, [], [], True),
    ("all-clipping", True, [], [], True),
    ("second-task-unread", False, [1], [], False),
    ("second-region-unmeasured", True, [], ["lower", "task:1:state:0:views"], False),
])
def test_runtime_observation_two_task_aggregation_matrix(case, confirmed, unread, uncovered, complete):
    options = {"all-clear": {}, "all-clipping": {"protruding": ("upper", "lower")},
               "second-task-unread": {"read_tasks": (0,)},
               "second-region-unmeasured": {"protruding": ("upper",), "missing_region": ("lower",),
                                            "bad_uri_task": (1,)}}[case]
    groups = observation_evidence(observation_run(**options))
    assert len(groups) == 1
    group = groups[0]
    assert bool(group["confirmedFindings"]) is confirmed
    assert group["unreadTaskIndices"] == unread
    assert group["uncoveredRegions"] == uncovered
    assert group["coverageComplete"] is complete
    assert f"{ROOT}:0" in group["diagnosticCaptureIds"]
    if case == "second-region-unmeasured":
        assert group["confirmedFindings"][0]["taskIndices"] == [0]
        assert group["captureIds"] == [f"{ROOT}:{index}" for index in range(4)]


def test_runtime_observation_findings_are_not_borrowed_across_parameter_states():
    steps = observation_run(protruding=("upper",))
    other = steps[-1]["result"]
    for frame in other["frames"]:
        frame["parameters"][0].update(parameterName="Other", expected=2, actual=2)
    other["restoration"].append({"parameterName": "Other", "initialValue": 0, "actualValue": 0, "restored": True})
    groups = observation_evidence(steps)
    assert len(groups) == 2
    wardrobe, other_state = (next(group for group in groups if group["parameters"][0]["parameterName"] == name)
                             for name in ("Wardrobe", "Other"))
    assert wardrobe["confirmedFindings"][0]["taskIndices"] == [0]
    assert "task:1:state:0" in wardrobe["uncoveredRegions"]
    assert not other_state["confirmedFindings"]
    assert "task:0:state:0" in other_state["uncoveredRegions"]


def test_later_task_temporary_hidden_capture_is_explicit_and_does_not_hide_measurement():
    steps = observation_run(protruding=("lower",))
    later = steps[-1]["result"]["frames"][-1]
    later["additionalViews"][0]["temporaryHidden"] = True
    group, = observation_evidence(steps)
    assert f"{steps[-1]['result']['jobId']}:3" in group["diagnosticCaptureIds"]
    assert group["temporaryHiddenCaptureIds"] == [f"{steps[-1]['result']['jobId']}:3"]
    assert group["confirmedFindings"][0]["taskIndices"] == [1]


@pytest.mark.parametrize(("source", "field"), [
    ("result", "temporaryHiddenRenderers"), ("frame", "temporaryHiddenRenderers"),
    ("result", "knownIssues"), ("frame", "knownIssues"), ("restoration", "restored"),
])
def test_incomplete_review_keeps_the_measured_protrusion(source, field):
    steps = observation_run(protruding=("lower",))
    result = steps[-1]["result"]
    if source == "restoration":
        result["restoration"][0].update(restored=False, actualValue=7)
    else:
        subject = result if source == "result" else result["frames"][-1]
        subject[field] = ["Avatar/Cloth"]
    group, = observation_evidence(steps)
    assert group["coverageComplete"] is False
    finding, = group["confirmedFindings"]
    assert finding["region"] == "lower" and finding["confirmedProtrudingCount"] == 3
    assert finding["taskIndices"] == [1] and finding["sampleIndices"] == [1]


@pytest.mark.parametrize("invalid", ["identity", "task", "state", "unverified", "transient", "parameter"])
def test_invalid_measurements_cannot_contribute_confirmed_findings(invalid):
    steps = observation_run(protruding=("lower",))
    result = steps[-1]["result"]
    if invalid == "identity":
        result["coreIdentity"] = "different-core"
    elif invalid == "task":
        result["taskReceipts"][1]["jobId"] = ROOT
    elif invalid == "state":
        result["taskReceipts"][1]["stateIndices"] = [1]
    elif invalid == "unverified":
        result["verified"] = False
    elif invalid == "transient":
        result["settledSampleIndices"] = []
    else:
        result["frames"][-1]["parameters"][0]["actual"] = 8
    assert not any(group["confirmedFindings"] for group in observation_evidence(steps))


def test_read_time_animator_instance_change_does_not_erase_bound_sample_evidence():
    steps = observation_run(protruding=("lower",))
    result = steps[-1]["result"]
    result["animatorInstanceId"] = 0
    group, = observation_evidence(steps)
    assert group["identityVerified"] is True
    assert group["confirmedFindings"][0]["region"] == "lower"


def test_undersampling_and_empty_mesh_region_reduce_coverage_but_keep_confirmed_fact():
    steps = observation_run(protruding=("upper",))
    steps[1]["result"]["undersampled"] = True
    steps[-1]["result"]["frames"][-1]["regions"] = []
    group, = observation_evidence(steps)
    assert group["confirmedFindings"][0]["taskIndices"] == [0]
    assert "task:0:state:0:views" in group["uncoveredRegions"]
    assert "state:0" in group["uncoveredRegions"]
    assert group["coverageComplete"] is False


def test_projected_receipt_preserves_pair_finding_when_global_coverage_is_incomplete():
    from runtime_state_resources import project_receipt

    state = {"controllerIndex": 0, "layerIndex": 0, "layerName": "Base", "stateHash": "same",
             "inTransition": False, "currentClips": ["Avatar/Body"]}
    jobs = (ROOT, "d" * 32)
    task_receipts = [{"jobId": job, "taskIndex": index, "status": "completed", "stateIndices": [0], "viewIndices": [0]}
                     for index, job in enumerate(jobs)]
    steps = [{"tool": "vrcforge_start_runtime_observation", "harnessObservedAt": "now",
              "result": {"schema": "vrcforge.runtime_observation.v1", "jobId": ROOT, **IDENTITY, "scenePath": "Scene"}}]
    for task_index, job in enumerate(jobs):
        frames = []
        for sample, elapsed in ((-1, 0.0), (0, 0.2), (1, 1.5)):
            uri_index = sample + 1 + (7 if task_index else 0)
            frames.append({"sampleIndex": sample, "actualElapsedSeconds": elapsed, "triggerElapsedSeconds": 0.0,
                "unityFrame": sample + 2, "stateIndex": 0, "parameterValue": 7,
                "parameters": [{"parameterName": "Wardrobe", "expected": 7, "actual": 7, "matches": True}],
                "stability": "no_transition_observed_stability_unconfirmed", "states": [state],
                "viewRegion": "full", "sourceViewIndex": 0, "projectionVerified": True, "includesFeet": True,
                "mimeType": "image/png", "resourceUri": f"vrcforge://runtime-observation/{job}/frames/{uri_index}?context=runtime%3Aparent",
                "regions": [{"region": "upper" if task_index == 0 else "lower", "measurement": {"meshCoverage": {
                    "complete": task_index == 0, "unmeasuredPairs": [] if task_index == 0 else ["other boundary"],
                    "pairs": [{"innerPath": "Avatar/Body", "outerPath": "Avatar/Cloth",
                               "confirmedProtrudingCount": 2 if task_index == 0 else 0}]}}}] if sample == 1 else []})
        receipt = {"schema": "vrcforge.runtime_observation.v1", "jobId": job, "observationRunId": ROOT,
            **IDENTITY, "scenePath": "Scene", "status": "completed", "runStatus": "completed", "verified": True,
            "coverageComplete": False, "taskIndex": task_index, "taskCount": 2,
            "taskReceipts": task_receipts, "stateBatch": {"stateIndices": [0], "viewIndices": [0]}, "frames": frames,
            "restoration": [{"parameterName": "Wardrobe", "initialValue": 0, "actualValue": 0, "restored": True}]}
        projected = project_receipt(None, receipt, {}, state_detail="inline")
        assert projected["settledSampleIndices"] == [1]
        steps.append({"tool": "vrcforge_get_runtime_observation", "result": projected,
                      "modelSeenCaptureIds": [f"{job}:{index}" for index in range(3)]})
    group, = observation_evidence(steps)
    assert group["confirmedFindings"][0]["confirmedProtrudingCount"] == 2
    assert group["confirmedFindings"][0]["taskIndices"] == [0]
    assert "lower" in group["uncoveredRegions"] and group["coverageComplete"] is False


@pytest.mark.parametrize(("statuses", "group_status", "coverage", "local_status"), [
    (("pass", "pass"), "pass", True, "pass"),
    (("pass", "inconclusive"), "inconclusive", False, "pass"),
    (("clipping", "inconclusive"), "clipping", False, "clipping"),
    (("clipping", "pass"), "clipping", True, "clipping"),
])
def test_visual_audit_group_and_local_question_matrix(monkeypatch, statuses, group_status, coverage, local_status):
    monkeypatch.setattr(vision_audit, "emit_log", lambda *_args, **_kwargs: None, raising=False)
    monkeypatch.setattr(vision_audit, "_retain_review_images", lambda *_args, **_kwargs: {})
    images = [{"angle": angle, "imagePath": f"{angle}.png", "imageBytes": angle.encode(),
               "mimeType": "image/png"} for angle in ("front", "back")]

    def provider(image_bytes, **kwargs):
        status = statuses[0] if image_bytes == b"front" else statuses[1]
        return vision_audit.normalize_vision_audit_payload({
            "status": status, "targetAssessable": status != "inconclusive",
            "summary": status, "issues": ["visible clipping"] if status == "clipping" else [], "annotations": []},
            targeted=bool(kwargs.get("verification_question")))

    with patch.object(vision_audit, "run_provider_vision_audit_bytes", side_effect=provider):
        whole = vision_audit._audit_verified_avatar_images(images, ("front", "back"), include_paths=False,
            verification_question="Does the cuff clip?", review_mode="whole_group")
    assert whole["reviewMode"] == "whole_group"
    assert whole["groupStatus"] == group_status
    assert whole["coverageComplete"] is coverage
    assert whole["visualVerified"] is (coverage and group_status == "pass")
    if statuses == ("clipping", "inconclusive"):
        assert whole["overallStatus"] == "clipping"
        assert len(whole["confirmedFindings"]) == 1
        assert [row["status"] for row in whole["results"]] == ["clipping", "inconclusive"]
    projected_whole = apply_declared_verification("vrcforge_vision_audit_multi",
        {**whole, "captureEvidenceVerified": True}, {"status": "done"}, verification_profile="multi_angle_visual")
    assert projected_whole["assessableAngles"] == (["front", "back"] if coverage else ["front"])
    assert projected_whole["uncoveredAngles"] == ([] if coverage else ["back"])
    assert len(projected_whole["confirmedFindings"]) == (1 if statuses[0] == "clipping" else 0)
    assert projected_whole["verification"]["state"] == ("passed" if group_status == "pass" else "failed")
    if group_status != "pass":
        assert projected_whole["status"] == "failed"
        assert projected_whole["error"]["code"] == (
            "visual_evidence_inconclusive" if group_status == "inconclusive" else "verification_failed")
    if group_status == "clipping":
        assert "clipping" in projected_whole["summary"].lower()

    with patch.object(vision_audit, "run_provider_vision_audit_bytes", side_effect=provider):
        local = vision_audit._audit_verified_avatar_images(images, ("front", "back"), include_paths=False,
            verification_question="Is the front cuff clipping?", review_mode="targeted_question")
    assert local["reviewMode"] == "targeted_question"
    assert local["targetAssessment"]["status"] == local_status
    assert local["coverageComplete"] is coverage
    assert local["visualVerified"] is False
    checked = apply_declared_verification("vrcforge_vision_audit_multi", {**local, "captureEvidenceVerified": True},
        {"status": "done"}, verification_profile="multi_angle_visual")
    assert checked["status"] == "done"
    assert checked["verification"]["state"] == ("passed" if local_status == "pass" else "failed")
    assert checked["reviewMode"] == "targeted_question"
    assert checked["assessableAngles"] and checked["uncoveredAngles"] == local["targetAssessment"]["uncoveredAngles"]
    assert bool(checked["confirmedFindings"]) is (statuses[0] == "clipping")


@pytest.mark.parametrize("back_status", ["inconclusive", "pass"])
def test_unassessable_target_does_not_erase_a_reported_defect_elsewhere(monkeypatch, back_status):
    monkeypatch.setattr(vision_audit, "emit_log", lambda *_args, **_kwargs: None, raising=False)
    monkeypatch.setattr(vision_audit, "_retain_review_images", lambda *_args, **_kwargs: {})
    images = [{"imagePath": f"{angle}.png", "imageBytes": angle.encode()} for angle in ("front", "back")]

    def provider(image_bytes, **kwargs):
        status = "clipping" if image_bytes == b"front" else back_status
        return vision_audit.normalize_vision_audit_payload({
            "status": status, "targetAssessable": status == "pass", "summary": status,
            "issues": ["cuff"] if status == "clipping" else [], "annotations": []})

    with patch.object(vision_audit, "run_provider_vision_audit_bytes", side_effect=provider):
        result = vision_audit._audit_verified_avatar_images(images, ("front", "back"), include_paths=False,
            verification_question="Are the boots clear?", review_mode="targeted_question")
    assert result["overallStatus"] == "clipping"
    assert result["uncoveredAngles"] == (["front"] if back_status == "pass" else ["front", "back"])
    assert result["confirmedFindings"][0]["issues"] == ["cuff"]
    assert result["targetAssessment"]["status"] == back_status
    assert not result["visualVerified"] and not result["coverageComplete"]
    checked = apply_declared_verification("vrcforge_vision_audit_multi",
        {**result, "captureEvidenceVerified": True}, {"status": "done"}, verification_profile="multi_angle_visual")
    assert checked["status"] == ("done" if back_status == "pass" else "failed")
    assert checked["targetStatus"] == back_status and checked["confirmedFindings"] == result["confirmedFindings"]
    assert checked["verification"]["state"] == "failed"


def test_visual_audit_scope_is_explicit_and_targeted_requires_a_question():
    request = ManagedVisionAuditMultiRequest(captureReceipt="receipt")
    assert request.review_mode == "whole_group"
    assert ManagedVisionAuditMultiRequest(captureReceipt="receipt", reviewMode="whole_group",
                                          verificationQuestion="Check each angle").review_mode == "whole_group"
    with pytest.raises(ValidationError, match="reviewMode requires verificationQuestion"):
        ManagedVisionAuditMultiRequest(captureReceipt="receipt", reviewMode="targeted_question")
    schema = ManagedVisionAuditMultiRequest.model_json_schema()
    assert schema["properties"]["reviewMode"]["enum"] == ["whole_group", "targeted_question"]



def test_run_coverage_gap_alone_cannot_certify_a_state_or_suppress_its_findings():
    steps = observation_run(protruding=("upper",))
    steps[1]["result"].update(coverageComplete=False, omittedRegions=1, coverageStatus="regions_omitted")
    group, = observation_evidence(steps)
    assert group["coverageComplete"] is False
    assert group["confirmedFindings"][0]["confirmedProtrudingCount"] == 3
