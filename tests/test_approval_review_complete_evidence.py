import json
from backend.approval.review import review_auto_approval, review_auto_shell


def test_reviewer_sees_complete_safe_mutation_content_and_identifiers():
    captured = []
    record = {"id": "approval-" + "a" * 200, "targetTool": "tool-" + "b" * 200,
        "riskLevel": "r" * 90, "arguments": {"script": "print('review-this-operation')",
        "nested": {"body": "safe body"}, "apiKey": "hidden-credential"},
        "preview": {"patch": "old line -> new line"},
        "taskContext": {"objective": "Review exactly this change."}}
    assert review_auto_approval(record, lambda prompt: captured.append(prompt) or
                                '{"decision":"manual","reason":"Outside scope."}').decision == "manual"
    evidence = json.loads(captured[0].split("\n")[-1])
    assert evidence["approvalId"] == record["id"]
    assert evidence["tool"] == record["targetTool"]
    assert evidence["risk"] == record["riskLevel"]
    assert evidence["arguments"]["script"] == record["arguments"]["script"]
    assert evidence["arguments"]["nested"]["body"] == "safe body"
    assert evidence["preview"]["patch"] == record["preview"]["patch"]
    assert "hidden-credential" not in captured[0]


def test_oversized_content_is_not_approved_using_only_a_byte_count():
    calls = []
    record = {"targetTool": "write_file", "arguments": {"content": "x" * 20000}}
    assert review_auto_approval(record, lambda prompt: calls.append(prompt) or '{"decision":"allow_auto"}').decision == "allow_auto"
    assert len(calls) == 1
    assert json.loads(calls[0].split("\n")[-1])["arguments"] == record["arguments"]


def test_large_shell_command_and_objective_reach_reviewer_intact():
    calls = []
    evidence = {"command": "Write-Output " + "x" * 9000, "userObjective": "read " * 2000 + "tail"}
    result = review_auto_shell(evidence, lambda prompt: calls.append(prompt) or '{"decision":"allow","reason":""}')
    assert result.decision == "allow"
    assert len(calls) == 1
    assert json.loads(calls[0].split("\n")[-1]) == evidence


def test_mutation_text_keeps_tail_but_not_embedded_credentials():
    captured = []
    record = {"targetTool": "write_file", "arguments": {"content":
        "safe prefix\n-----BEGIN PRIVATE KEY-----\nprivate-material\n-----END PRIVATE KEY-----\nsafe tail"}}
    review_auto_approval(record, lambda prompt: captured.append(prompt) or '{"decision":"manual","reason":"Unclear."}')
    assert "private-material" not in captured[0]
    assert "safe prefix" in captured[0] and "safe tail" in captured[0]


def test_import_review_identifies_the_selected_archive_entry_and_dependencies_only():
    calls = []
    source = {"path": "outfits.zip", "selectedUnityPackage": "Body/A.unitypackage",
              "importQueue": [{"path": "Shader.unitypackage", "containerPath": "deps.zip", "role": "dependency",
                               "expectedAssetPaths": ["Assets/HiddenInventory"]},
                              {"path": "Body/A.unitypackage", "containerPath": "outfits.zip", "role": "target"}]}
    preview = {"plan": {"source": source}, "importSummary": {
        "targetFolders": ["Assets/Outfit"], "fileCount": 12, "overwriteFiles": [], "codePayloadPaths": []}}
    record = {"targetTool": "vrcforge_import_outfit_package", "preview": preview,
              "arguments": {"packagePath": "Untrusted.unitypackage"}}
    result = review_auto_approval(record, lambda prompt: calls.append(prompt) or '{"decision":"allow_auto"}')
    assert result.decision == "allow_auto"
    evidence = json.loads(calls[0].splitlines()[-1])
    assert evidence["source"]["path"] == "outfits.zip"
    assert evidence["source"]["selectedUnityPackage"] == "Body/A.unitypackage"
    assert evidence["source"]["importQueue"][0] == {
        "path": "Shader.unitypackage", "containerPath": "deps.zip", "role": "dependency"}
    assert "Untrusted" not in calls[0] and "HiddenInventory" not in calls[0]


def test_incomplete_import_facts_stay_manual_without_sending_raw_plan():
    for preview in ({"plan": {"expectedAssetPaths": ["Assets/Unprepared"]}},
                    {"importSummary": {"missing": "existingTargets"}},
                    {"importSummary": {"targetFolders": ["Assets"], "fileCount": 1,
                                       "overwriteFiles": [], "codePayloadPaths": []}}):
        calls = []
        record = {"targetTool": "vrcforge_import_outfit_package", "preview": preview}
        result = review_auto_approval(record, lambda prompt: calls.append(prompt))
        assert result.decision == "manual" and result.reason
        assert not calls
