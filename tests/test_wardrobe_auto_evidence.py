import pytest

from backend.agent.todo_gate_hooks import check_pre_write_pointer_gate
from backend.tasks.todo_gates import mark_pointer_stale_on_compaction, project_lean_active_todo
from tests.test_todo_dual_gates_and_epoch import AVATAR, RENDERER, SCOPE, attempt, check, progress


@pytest.mark.parametrize("term", ["胸", "バスト", "おっぱい"])
def test_chest_terms_in_user_feedback_do_not_request_a_reference(term):
    from tests.test_engram_graph_and_suspicion_loop import _knowledge

    assert _knowledge(term + "不对劲") == {"sources": []}


@pytest.mark.parametrize("status", ["pending", "in_progress", "blocked"])
@pytest.mark.parametrize("verified", [False, True])
def test_reloaded_retired_checks_are_dropped_without_evidence(progress, status, verified):
    domain, owner, _ = progress
    kinds = ["wardrobe_chest_review", "wardrobe_limb_geometry", "chest_author_default_then_closeup",
             "region_closeup_capture", "sibling_and_driver_check"]
    rows = [{**check(kind), "region": "chest", **({"status": "verified", "evidenceRef": "old-photo"} if verified else {})}
            for kind in kinds]
    domain.journal.append(domain.log_path, "vrcforge.agent_progress.v1", {
        **SCOPE, "event": "progress_updated", "progressId": "a", "status": status, "harnessChecks": rows})
    item = domain.find("a", SCOPE)
    assert item["harnessChecks"] == []
    [projected] = project_lean_active_todo([{**item, "harnessChecks": rows}])
    assert projected.get("harnessChecks", []) == [] and projected.get("openChecksCount", 0) == 0
    [restored] = mark_pointer_stale_on_compaction(None, [{**item, "harnessChecks": rows}], 2)
    assert restored["harnessChecks"] == []
    assert check_pre_write_pointer_gate(domain, None, SCOPE["sessionId"], SCOPE["projectRoot"], "write", None,
        tool="vrcforge_capture_screenshot", arguments={"avatarPath": AVATAR, "focusRegion": "chest"}) is None
    done = attempt(domain, owner, [], replace=verified)
    assert done["status"] == "completed" and project_lean_active_todo([done])[0]["evidence"] == []


def test_old_pending_checks_can_be_omitted_in_batch_replacement(progress):
    domain, owner, _ = progress
    domain.journal.append(domain.log_path, "vrcforge.agent_progress.v1", {
        **SCOPE, "event": "progress_updated", "progressId": "a", "status": "pending",
        "harnessChecks": [check("wardrobe_limb_geometry")]})
    [item] = owner.replace({**SCOPE, "items": [{"id": "other", "title": "Other"}]})["items"]
    assert item["progressId"] == "other"


def test_legacy_readback_keeps_verified_evidence_without_requiring_new_scans(progress):
    domain, owner, _ = progress
    legacy = [{**check("post_write_readback"), "region": region, "checkId": f"post_write_readback:[{region}]@{RENDERER}",
               **({"status": "verified", "evidenceRef": "prior"} if region == "chest" else {})}
              for region in ("chest", "forearm_left")]
    domain.journal.append(domain.log_path, "vrcforge.agent_progress.v1", {
        **SCOPE, "event": "progress_updated", "progressId": "a", "harnessChecks": [*legacy, check("region_closeup_capture")]})
    [bound] = domain.find("a", SCOPE)["harnessChecks"]
    assert bound["status"] == "verified" and bound["evidenceRef"] == "prior"
    completed = attempt(domain, owner, [])
    assert project_lean_active_todo([completed])[0]["evidence"] == ["prior"]


def test_archived_wardrobe_remembers_its_avatar_after_the_check_is_removed(progress):
    domain, _, _ = progress
    domain.journal.append(domain.log_path, "vrcforge.agent_progress.v1", {
        **SCOPE, "event": "progress_updated", "progressId": "a", "pointerId": "wardrobe:scan",
        "harnessChecks": [check("wardrobe_roundtrip_readback")]})
    assert not domain.find("a", SCOPE)["harnessChecks"]
    mismatch = check_pre_write_pointer_gate(domain, None, *SCOPE.values(), "write", None,
        tool="vrcforge_apply_blendshapes", arguments={"avatarPath": "Other"})
    assert mismatch["result"]["todoAvatarPath"] == AVATAR
