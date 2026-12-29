"""Exercise registry checkpoint creation, owned copy, witness and exact restore."""
from backend.approval.snapshot_store import SnapshotArchive
from copy import deepcopy
from pathlib import Path
import tarfile

from backend.host.gateway import AgentGateway
from execution_target import canonical_namespace
from tests.execution_target_fixtures import project_identity
from prepared_loose_outfit_import import execute_loose_outfit_import
from prepared_unity_execution import prepared_evidence
from test_import_asset_checkpoint_scope import _loose_fixture
from unity_import_checkpoint import prepare_import_asset_checkpoint
import pytest


@pytest.mark.parametrize("observed", ["matching", "different_bytes", "different_job", "no_callback", "different_owner", "prior_import", "foreign_terminal", "wrong_index"])
def test_completed_unloadable_package_rollback_checks_source_and_job(tmp_path, observed):
    from approved_unity_execution import build_approved_unity_execution_plan
    from backend.approval.checkpoints import import_progress_writer
    from outfit_import_planner import build_outfit_import_plan
    from prepared_unity_execution import build_prepared_execution_plan
    from test_prepared_outfit_import_writes import _embedded_package_fixture, _prepare, _project

    project = _project(tmp_path)
    bad_path = "Packages/com.example.expressions/Unresolved.asset"
    package, _, _ = _embedded_package_fixture(tmp_path, bad_path)
    plan = build_outfit_import_plan(package, project_path=project, dependency_mode="selected_only")
    sealed, _ = _prepare(tmp_path, plan, {"projectPath": str(project), "packagePath": str(package)})
    calls = build_prepared_execution_plan(sealed)
    prepared = prepare_import_asset_checkpoint(project, sealed, verify_project=lambda x: Path(x["projectPath"]))
    scope = prepared["assetFootprint"]
    record = {"id": "unloadable", "operationId": "owner", "approvalId": "owner", "createdAt": "2026-01-01T00:00:00Z", "targetTool": "vrcforge_import_outfit_package",
              "projectRoot": str(project), "assetFootprint": scope,
              **{key: scope[key] for key in ("archiveFiles", "archiveAbsentFiles", "archiveAbsentDirectories")}}
    recovery = AgentGateway(tmp_path/"app/config.json", tmp_path/"app/audit").checkpoint_recovery
    checkpoint = recovery._create_archive_checkpoint(project, record)
    assert checkpoint["ok"]
    with tarfile.open(package) as archive:
        for path in [m for m in archive.getmembers() if m.name.endswith("/pathname")]:
            name = archive.extractfile(path).read().decode()
            for leaf, suffix in (("asset", ""), ("asset.meta", ".meta")):
                member_name = path.name.removesuffix("pathname") + leaf
                if member_name in archive.getnames():
                    dest = project / (name + suffix)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(archive.extractfile(member_name).read())
    job = "a" * 32
    if observed == "different_bytes":
        (project / bad_path).write_bytes(b"different writer")
    from unity_import_recovery import make_import_operation_journal
    operation = {"id": "recovery", "projectRoot": str(project), "approvalId": "owner", "operationId": "owner"}
    journal = make_import_operation_journal(operation, {
        "id": "owner", "targetTool": record["targetTool"], "approvedUnityExecutionPlan": build_approved_unity_execution_plan(calls),
    }, sealed)
    journal.update(activeImportIndex=0, importDispatched=True, jobReceipt={**calls[0][1], "jobId": job})
    if observed == "different_owner":
        checkpoint["approvalId"] = "other"
    if observed == "foreign_terminal":
        journal["jobTerminal"] = {"jobId": "b" * 32}
    if observed == "wrong_index":
        journal["activeImportIndex"] = False
    state = {"jobId": "b" * 32 if observed == "different_job" else job, "startedForThisJob": True,
             "importCompletedObserved": observed != "no_callback", "readbackFailurePath": bad_path,
             "importCompletionEvidence": "matched_import_package_completed_event"}
    writer = import_progress_writer(tmp_path / "import.json", journal, checkpoint, {}, recovery._append_checkpoint)
    writer({"handlerResult": {"unityImports": [{"jobId": "b" * 32}] if observed == "prior_import" else [],
                             "error": "unitypackage_completed_readback_failed", "failureLayer": "unity_core_job_polling",
                             "mutationStarted": True, "commitState": "unknown", "jobId": job, "unityJobState": state}})
    persisted = recovery._load_checkpoint(checkpoint["id"])
    assert persisted["partialImportOwnership"]["verified"] is (observed == "matching")
    if observed == "matching":
        original = (project / bad_path).read_bytes()
        (project / bad_path).write_bytes(b"later edit")
        assert not recovery._restore_archive_checkpoint(persisted)["ok"]
        (project / bad_path).write_bytes(original)
        assert recovery._restore_archive_checkpoint(persisted)["ok"]
        assert not (project / bad_path).exists()
    else:
        assert "createdAssetPostState" not in persisted
        assert not recovery._restore_archive_checkpoint(persisted)["ok"]
        assert (project / bad_path).exists()


def test_embedded_package_rollback_only_removes_this_imports_verified_additions(tmp_path):
    from backend.approval.checkpoints import capture_created_asset_post_state
    from backend.unity.footprint import validate_asset_footprint
    from outfit_import_planner import build_outfit_import_plan
    from test_prepared_outfit_import_writes import _embedded_package_fixture, _prepare, _project

    project = _project(tmp_path)
    package, root, payloads = _embedded_package_fixture(tmp_path)
    sibling = project / "Packages/manifest.json"
    sibling.write_bytes(b"initial dependencies")
    plan = build_outfit_import_plan(package, project_path=project, dependency_mode="selected_only")
    arguments = {"packagePath": str(package), "projectPath": str(project)}
    sealed, _ = _prepare(tmp_path, plan, arguments)
    prepared = prepare_import_asset_checkpoint(project, sealed, verify_project=lambda x: Path(x["projectPath"]))
    scope = prepared["assetFootprint"]
    record = {"projectRoot": str(project), "id": "embedded", "targetTool": "vrcforge_import_outfit_package",
              "assetFootprint": scope, **{key: scope[key] for key in ("archiveFiles", "archiveAbsentFiles", "archiveAbsentDirectories")}}
    for forbidden in ("Packages/manifest.json", "Packages/packages-lock.json", root + "/../other.txt"):
        corrupt = deepcopy(record)
        corrupt["archiveAbsentFiles"].append(forbidden)
        with pytest.raises(ValueError):
            validate_asset_footprint(project, corrupt, preparing=True)
    overwrite = deepcopy(record)
    overwrite["archiveFiles"].append(root + "/existing.txt")
    with pytest.raises(ValueError, match="pre-existing files"):
        validate_asset_footprint(project, overwrite)

    gateway = AgentGateway(tmp_path/"app/config.json", tmp_path/"app/audit")
    recovery = gateway.checkpoint_recovery
    checkpoint = recovery._create_archive_checkpoint(project, record)
    assert checkpoint["ok"] and checkpoint["pathspecs"] == ["Packages"]
    for name in scope["archiveAbsentFiles"]:
        target = project / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payloads.get(name) or b"generated metadata")
    checkpoint = capture_created_asset_post_state(project, checkpoint)
    sibling.write_bytes(b"updated dependencies")
    later = project / root / "user.txt"
    later.write_bytes(b"user addition")
    script = project / root / "Editor/Bindings.cs"
    original = script.read_bytes()
    script.write_bytes(b"user edit")
    assert not recovery._restore_archive_checkpoint(checkpoint)["ok"]
    assert script.read_bytes() == b"user edit"
    script.write_bytes(original)
    assert not build_outfit_import_plan(package, project_path=project)["plan"]["readyToApply"]
    result = recovery._restore_archive_checkpoint(checkpoint)
    assert result["ok"], result
    assert sorted(result["deletedFiles"]) == sorted(scope["archiveAbsentFiles"])
    assert not (project / root / "Editor").exists()
    assert later.read_bytes() == b"user addition"
    assert sibling.read_bytes() == b"updated dependencies"


@pytest.mark.parametrize("single", [False, True])
def test_approved_import_persists_created_file_witness_and_restores_exact_scope(tmp_path, single):
    project, source, sealed = _loose_fixture(tmp_path)
    if single:
        from prepared_loose_outfit_import import prepare_loose_outfit_import
        from prepared_unity_execution import install_prepared_calls
        from test_import_asset_checkpoint_scope import _refresh

        image = source / "Textures/body.png"
        meta = image.with_suffix(".png.meta")
        meta.write_bytes(b"guid: original")
        evidence = prepared_evidence(sealed)
        evidence["loosePlan"] = prepare_loose_outfit_import(
            source_root=image, single_file=True, project_root=project, target_folder="Assets/Imports/New",
        )
        sealed = install_prepared_calls({}, [_refresh(project)], evidence)
    unrelated = project / 'Assets/User.txt'
    unrelated.write_bytes(b'preserve user file')
    (project / 'Assets/Main.unity').write_bytes(b'saved scene')
    target = {
        'schema': 'vrcforge.execution_target.v1', 'scope': 'avatar',
        'project': {'root': str(project), 'projectId': project_identity(str(project))},
        'editor': {'unityPid': 10, 'processStartTime': '1', 'coreInstanceId': 'core'},
        'scene': {'assetPath': 'Assets/Main.unity', 'absolutePath': str(project/'Assets/Main.unity'),
                  'guid': 'a'*32, 'revision': '1', 'digest': 'b'*64},
        'avatar': {'globalObjectId': 'avatar-id', 'exactHierarchyPath': 'Avatar', 'name': 'Avatar'},
        'ambiguous': False, 'resolutionCandidateCount': 1,
    }
    target['namespace'] = canonical_namespace(target)
    gateway = AgentGateway(tmp_path/'app/config.json', tmp_path/'app/audit')
    service = gateway.approval_transactions
    inspected = []

    def prepare(root, args):
        return prepare_import_asset_checkpoint(
            root, args, verify_project=lambda x: Path(x['projectPath']),
            prepare=lambda root, **kw: inspected.append(kw['checkpoint_files']) or {'ok': True},
        )

    def write(args):
        result = execute_loose_outfit_import(prepared_evidence(args)['loosePlan'])
        # Model the AssetDatabase's generated metadata in the approved domain.
        for file in result['copiedFiles']:
            (project/(file+'.meta')).write_text('generated meta')
        for folder in ('Assets/Imports', 'Assets/Imports/New', 'Assets/Imports/New/Textures'):
            if (project / folder).is_dir():
                (project/(folder+'.meta')).write_text('folder meta')
        return {'schema': 'vrcforge.test_import_receipt.v1', **result,
                'verified': True, 'readback': {'files': result['copiedFiles']}}

    service.register_write_handler(
        'vrcforge_import_outfit_package', 'test owned import', 'medium', write,
        request_preparer=lambda args, preview: ({**deepcopy(sealed), **args}, preview),
        checkpoint_prepare_handler=prepare,
    )
    created = service.create_apply_request({
        'target_tool': 'vrcforge_import_outfit_package', 'requires_explicit_approval': True,
        'arguments': {'projectPath': str(project), 'executionTarget': target,
                      'archiveFiles': ['Assets/User.txt']},
    })
    approval = created['approval']['id']
    assert not (project / "Assets/Imports").exists()
    service.approve(approval)
    result = service.apply_approved({'approval_id': approval})
    assert result["status"] == "done", result
    checkpoint = result['checkpoint']
    assert checkpoint['checkpointScope']['kind'] == 'unity_project_asset_footprint'
    assert checkpoint['archiveFiles'] == []
    assert inspected and 'Assets/User.txt' not in inspected[0]
    assert checkpoint['createdAssetPostState']
    assert all(checkpoint['createdAssetPostState'].values())
    with SnapshotArchive(checkpoint['archivePath']) as archive:
        assert archive.namelist() == []
    persisted = gateway.checkpoint_recovery._load_checkpoint(checkpoint['id'])
    assert persisted['createdAssetPostState'] == checkpoint['createdAssetPostState']
    restored = gateway.checkpoint_recovery._restore_archive_checkpoint(persisted)
    assert restored['ok'] is True, restored
    assert not (project/'Assets/Imports').exists()
    assert unrelated.read_bytes() == b'preserve user file'
    if single:
        assert image.read_bytes() == b'png'
        assert meta.read_bytes() == b'guid: original'
