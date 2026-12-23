"""Property checkpoint owner binding and real archive boundary regression."""
from backend.approval.snapshot_store import SnapshotArchive
from backend.unity import checkpoint_footprint, checkpoint_io
from copy import deepcopy
from dataclasses import replace

import pytest
from backend.unity import editor as unity_editor
from backend.unity import scene as unity_scene
from backend.host import composition as server
from test_agent_checkpoint_recovery_service import _gateway


@pytest.fixture
def case(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    for folder in ('Assets', 'Packages', 'ProjectSettings'):
        (root / folder).mkdir(parents=True)
    for name in ('Assets/Main.unity', 'Assets/Main.unity.meta', 'Assets/Other.mat', 'Assets/Other.mat.meta'):
        (root / name).write_text(name)
    target = {'schema': 'vrcforge.execution_target.v1', 'scope': 'component',
              'project': {'root': str(root)}, 'editor': {'coreInstanceId': 'core'},
              'scene': {'assetPath': 'Assets/Main.unity', 'guid': 'scene', 'digest': 'a' * 64},
              'object': {'globalObjectId': 'object', 'exactHierarchyPath': 'Avatar/Rig/Neck'},
              'component': {'globalObjectId': 'component', 'type': 'UnityEngine.Transform'}}
    args = {'projectPath': str(root), 'executionTarget': target,
            'gameObjectPath': 'Avatar/Rig/Neck', 'componentType': 'UnityEngine.Transform',
            'propertyPath': 'localScale', 'value': {'x': .98, 'y': .98, 'z': .98}}
    scope = {'schema': 'vrcforge.component_property_checkpoint.v1', 'ownerKind': 'scene',
             'archiveScope': 'scene',
             'scenePath': 'Assets/Main.unity', 'sceneGuid': 'scene', 'sceneDigest': 'a' * 64,
             'objectGlobalObjectId': 'object', 'componentGlobalObjectId': 'component',
             'componentType': 'UnityEngine.Transform', 'componentIndex': 0, 'propertyPath': 'localScale',
             'archiveAssetPaths': ['Assets/Main.unity']}
    calls = []
    monkeypatch.setattr(unity_editor, 'read_component_property_sync', lambda request: {'ok': True, 'checkpointScope': deepcopy(scope)})
    monkeypatch.setattr(unity_scene, 'set_component_property_sync', lambda _: pytest.fail('checkpoint must never call a managed writer, even in preview mode'))
    def prepare(project, checkpoint_asset_paths=None, *, checkpoint_files=None):
        calls.append((project, checkpoint_files))
        return {'ok': True, 'mode': 'read_only'}
    monkeypatch.setattr(checkpoint_io, 'prepare_unity_checkpoint_sync', prepare)
    return root, target, args, scope, calls


def test_property_scene_owner_proof_uses_scene_precision_without_archive(case):
    root, target, args, scope, calls = case
    before = deepcopy(args)
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is True, result
    assert result['checkpointStrategy'] == 'scene_precision'
    assert result['archiveScopeReason'] == 'revalidated_component_property_scene_precision'
    assert result['objectGlobalObjectId'] == 'object'
    assert result['componentGlobalObjectId'] == 'component'
    assert result['componentType'] == 'UnityEngine.Transform'
    assert result['propertyPath'] == 'localScale'
    assert calls == []
    assert args == before


def test_serialized_leaf_checkpoint_matches_root_owner_and_exact_leaf(case):
    root, _, args, scope, calls = case
    serialized = 'settings.entries.Array.data[2].weight'
    args.pop('propertyPath')
    args['serializedPropertyPath'] = serialized
    scope['propertyPath'] = 'settings'
    scope['serializedPropertyPath'] = serialized
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is True, result
    assert result['checkpointStrategy'] == 'scene_precision'
    assert result['propertyPath'] == 'settings'
    assert result['serializedPropertyPath'] == serialized
    assert calls == []


@pytest.mark.parametrize('serialized', [False, True])
def test_behavior_component_property_uses_full_project_checkpoint(case, serialized):
    root, target, args, scope, calls = case
    target['component']['type'] = args['componentType'] = scope['componentType'] = (
        'nadena.dev.modular_avatar.core.ModularAvatarMaterialSetter')
    scope['archiveScope'] = 'project'
    if serialized:
        args.pop('propertyPath')
        args['serializedPropertyPath'] = 'm_objects.Array.size'
        args['value'] = 1
        scope['propertyPath'] = 'm_objects'
        scope['serializedPropertyPath'] = args['serializedPropertyPath']
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is True, result
    assert calls == [(root, None)]
    assert 'archiveAssetPaths' not in result


@pytest.mark.parametrize('archive_scope', [None, '', 'full_project', [], {}])
def test_invalid_core_archive_scope_never_reaches_prepare(case, archive_scope):
    root, _, args, scope, calls = case
    scope['archiveScope'] = archive_scope
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is False, result
    assert calls == []


def test_explicit_scene_archive_scope_keeps_exact_scene_checkpoint(case):
    root, _, args, scope, calls = case
    scope['archiveScope'] = 'scene'
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is True, result
    assert result['checkpointStrategy'] == 'scene_precision'
    assert calls == []


def test_project_archive_scope_still_requires_exact_owner(case):
    root, _, args, scope, calls = case
    scope['archiveScope'] = 'project'
    scope['componentGlobalObjectId'] = 'different'
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is False, result
    assert calls == []


def test_serialized_checkpoint_rejects_different_leaf_with_same_root(case):
    root, _, args, scope, calls = case
    args.pop('propertyPath')
    args['serializedPropertyPath'] = 'settings.value'
    scope['propertyPath'] = 'settings'
    scope['serializedPropertyPath'] = 'settings.other'
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is False
    assert calls == []


@pytest.mark.parametrize('other_path', ['missing', 'propertyPath'])
def test_serialized_checkpoint_rejects_missing_or_mixed_path(case, other_path):
    root, _, args, scope, calls = case
    args.pop('propertyPath')
    args['serializedPropertyPath'] = 'settings.value'
    scope['propertyPath'] = 'settings'
    scope['serializedPropertyPath'] = 'settings.value'
    if other_path == 'missing':
        args.pop('serializedPropertyPath')
    else:
        args[other_path] = 'enabled'
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is False
    assert calls == []


def test_internal_property_direct_target_runs_without_mutating_approved_arguments(case):
    root, target, args, _, calls = case
    args['executionTarget'] = deepcopy(target)
    before = deepcopy(args)
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is True, result
    assert result['checkpointStrategy'] == 'scene_precision'
    assert calls == []
    assert args == before


@pytest.mark.parametrize('field,value', [
    ('schema', 'forged'), ('ownerKind', 'prefab'), ('scenePath', 'Assets/Other.unity'),
    ('sceneGuid', 'other'), ('objectGlobalObjectId', 'other'),
    ('componentGlobalObjectId', 'other'), ('componentType', 'UnityEngine.Camera'),
    ('componentIndex', 1), ('propertyPath', 'position'),
    ('archiveAssetPaths', ['Assets/Other.mat']),
])
def test_owner_preview_mismatch_never_reaches_prepare(case, field, value):
    root, _, args, scope, calls = case
    scope[field] = value
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is False, result
    assert calls == []


def test_property_checkpoint_uses_one_current_owner_proof_without_scene_rediscovery(case, monkeypatch):
    root, target, args, scope, calls = case
    scope['sceneDigest'] = 'b' * 64  # Current Core snapshot may differ from the bound digest.
    owner_reads = []

    def inspect_owner(request):
        owner_reads.append(request)
        return {'ok': True, 'checkpointScope': deepcopy(scope)}

    monkeypatch.setattr(unity_editor, 'read_component_property_sync', inspect_owner)
    monkeypatch.setattr(unity_editor, 'list_execution_targets_sync',
                        lambda *_: pytest.fail('component checkpoint must not rediscover and hash the scene'))
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is True, result
    assert len(owner_reads) == 1
    assert owner_reads[0]['includeCheckpointScope'] is True
    assert owner_reads[0]['includeSceneDigest'] is False
    assert calls == []


def test_property_checkpoint_does_not_require_unused_scene_digests(case, monkeypatch):
    root, target, args, scope, calls = case
    target['scene'].pop('digest')
    scope.pop('sceneDigest')
    monkeypatch.setattr(unity_editor, 'read_component_property_sync',
                        lambda _: {'ok': True, 'checkpointScope': deepcopy(scope)})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is True, result
    assert result['checkpointStrategy'] == 'scene_precision'
    assert calls == []


def test_caller_cannot_supply_footprint_for_legacy_or_unknown_setter(case, monkeypatch):
    root, _, args, scope, calls = case
    monkeypatch.setattr(unity_editor, 'read_component_property_sync', lambda _: {'ok': True})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, {**args, 'checkpointScope': scope, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is False
    assert calls == []


def test_component_checkpoint_rejects_a_different_project_root(case):
    root, _, args, _, calls = case
    args['executionTarget']['project']['root'] = str(root / 'OtherProject')
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is False, result
    assert calls == []


def test_identity_drift_blocks_before_owner_preview(case, monkeypatch):
    root, _, args, _, calls = case
    args['executionTarget']['scope'] = 'avatar'
    monkeypatch.setattr(unity_editor, 'read_component_property_sync', lambda _: pytest.fail('invalid target scope must not reach preview'))
    assert checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})['ok'] is False
    assert calls == []


def test_scope_failure_preserves_core_reason(case, monkeypatch):
    root, _, args, _, calls = case
    monkeypatch.setattr(unity_editor, 'read_component_property_sync', lambda _: {
        'ok': False, 'code': 'owner_unsupported', 'error': 'Custom setter side effects have no proven scope.'})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is False and result['code'] == 'owner_unsupported'
    assert result['error'] == 'Custom setter side effects have no proven scope.'
    assert calls == []


def test_scene_owner_strategy_never_builds_a_project_archive(case, monkeypatch):
    root, _, args, _, calls = case
    handler = server.AGENT_GATEWAY._write_handlers['vrcforge_set_property']
    monkeypatch.setattr(checkpoint_io, 'prepare_unity_checkpoint_sync',
                        lambda *_args, **_kwargs: pytest.fail('scene Undo must not prepare a checkpoint'))
    result = handler.checkpoint_prepare_handler(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['ok'] is True, result
    assert result['checkpointStrategy'] == 'scene_precision'
    assert result['scenePath'] == 'Assets/Main.unity'
    assert calls == []


def test_atomic_field_changes_share_one_authoritative_component_scope(case, monkeypatch):
    root, target, args, scope, calls = case
    scope['componentType'] = target['component']['type'] = args['componentType'] = 'Example'
    scope['propertyPath'] = 'weight'
    args.pop('value')
    args.pop('propertyPath')
    args['changes'] = [{'propertyPath': 'weight', 'value': 0.2}, {'propertyPath': 'entries', 'value': []}]
    reads = []
    monkeypatch.setattr(unity_editor, 'read_component_property_sync',
                        lambda req: reads.append(req) or {'ok': True, 'checkpointScope': scope})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**args, '_checkpointTargetTool': 'vrcforge_set_property'})
    assert result['checkpointStrategy'] == 'scene_precision'
    assert result['propertyPaths'] == ['weight', 'entries']
    assert len(reads) == 1 and reads[0]['propertyPath'] == 'weight' and 'changes' not in reads[0]
    assert calls == []


def test_behavior_component_checkpoint_zip_covers_project_assets(case, tmp_path, monkeypatch):
    root, _, args, scope, calls = case
    scope['archiveScope'] = 'project'
    (root / 'Packages/manifest.json').write_text('{}')
    (root / 'ProjectSettings/ProjectVersion.txt').write_text('fixture')
    gateway = _gateway(tmp_path / 'app')
    service = gateway.approval_transactions
    handler = server.AGENT_GATEWAY._write_handlers['vrcforge_set_property']
    service.register_write_handler('vrcforge_set_property', 'component', 'medium', lambda _: None,
                                   checkpoint_prepare_handler=handler.checkpoint_prepare_handler)
    result = service._create_pre_write_checkpoint(
        {'id': 'approval', 'targetTool': 'vrcforge_set_property'},
        {**args, 'archiveFiles': ['Assets/Main.unity']})
    assert result['ok'] is True, result
    assert calls == [(root, None)]
    with SnapshotArchive(result['archivePath']) as archive:
        assert set(archive.namelist()) == {
            'Assets/Main.unity', 'Assets/Main.unity.meta',
            'Assets/Other.mat', 'Assets/Other.mat.meta',
            'Packages/manifest.json', 'ProjectSettings/ProjectVersion.txt'}
