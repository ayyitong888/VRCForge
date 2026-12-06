"""Checkpoint saves may change mtime while preserving approved scene bytes."""
import copy

import pytest

from execution_target import (
    EXECUTION_TARGET_SCHEMA, ExecutionTargetError, canonical_namespace,
    scene_identity_matches, validate_execution_target,
)
from tests.execution_target_fixtures import project_identity


def identities(tmp_path):
    target = {
        'schema': EXECUTION_TARGET_SCHEMA, 'scope': 'scene',
        'project': {'root': str(tmp_path), 'projectId': project_identity(str(tmp_path))},
        'editor': {'unityPid': 1234, 'processStartTime': 'start-a', 'coreInstanceId': 'core-a'},
        'scene': {'absolutePath': str(tmp_path / 'Assets/Main.unity'), 'guid': 'scene-a',
                  'revision': '100', 'digest': 'a' * 64},
    }
    target['namespace'] = canonical_namespace(target)
    core = {'processId': 1234, 'processStartTime': 'start-a', 'instanceId': 'core-a',
            'sceneGuid': 'scene-a', 'sceneRevision': '101', 'sceneDigest': 'a' * 64}
    return target, core


def test_scene_state_change_does_not_change_stable_target_identity(tmp_path):
    target, _core = identities(tmp_path)
    frozen = copy.deepcopy(target)
    updated_scene = {**target["scene"], "revision": "101", "digest": "b" * 64, "dirty": True}
    assert scene_identity_matches(target["scene"], updated_scene) is True
    validated = validate_execution_target(target, project_root=str(tmp_path), required_scope='scene')
    assert target == frozen
    assert validated['scene']['revision'] == '100'
    assert validated['namespace'] == frozen['namespace']


@pytest.mark.parametrize('observed', ['b' * 64, '', 'short-digest', None])
def test_scene_revision_and_content_are_not_identity_proof(tmp_path, observed):
    target, _core = identities(tmp_path)
    updated_scene = {**target["scene"], "digest": observed, "revision": "101"}
    assert scene_identity_matches(target["scene"], updated_scene) is True
    validated = validate_execution_target(target, project_root=str(tmp_path), required_scope='scene')
    assert validated['namespace'] == target['namespace']


def test_scene_content_placeholder_does_not_affect_stable_identity(tmp_path):
    target, _core = identities(tmp_path)
    target['scene']['digest'] = 'placeholder'
    updated_scene = {**target["scene"], "digest": "other-placeholder"}
    assert scene_identity_matches(target["scene"], updated_scene) is True
    validated = validate_execution_target(target, project_root=str(tmp_path), required_scope='scene')
    assert validated['namespace'] == target['namespace']


@pytest.mark.parametrize('field,value', [('guid', 'scene-b'), ('absolutePath', 'C:/Other/Other.unity'), ('assetPath', 'Assets/Other.unity')])
def test_equal_scene_bytes_do_not_allow_replaced_identity(tmp_path, field, value):
    target, _core = identities(tmp_path)
    replacement_scene = {**target["scene"], field: value}
    assert scene_identity_matches(target["scene"], replacement_scene) is False


def test_recreated_object_identity_changes_canonical_namespace(tmp_path):
    target, _core = identities(tmp_path)
    target['scope'] = 'object'
    target['object'] = {'globalObjectId': 'object-current', 'exactHierarchyPath': 'Root/Object'}
    original_namespace = canonical_namespace(target)
    recreated = copy.deepcopy(target)
    recreated['object']['globalObjectId'] = 'object-recreated'
    assert canonical_namespace(recreated) != original_namespace
