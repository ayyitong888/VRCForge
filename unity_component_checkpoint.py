"""Bind property checkpoint files to a fresh read-only Core owner proof."""
from pathlib import Path
from typing import Any, Callable
from execution_target import is_untitled_scene_identity, same_lexical_path


def prepare_component_property_checkpoint(
    project_root: Path,
    arguments: dict[str, Any],
    *,
    build_plan: Callable,
    inspect_owner: Callable,
    prepare: Callable,
) -> dict[str, Any]:
    def rejected(message: str) -> dict[str, Any]:
        return {'ok': False, 'blocking': True, 'code': 'checkpoint_scope_unresolved',
                'error': message, 'mutationStarted': False, 'saved': False}

    target = arguments.get('executionTarget')
    if target is not None and not isinstance(target, dict):
        return rejected('The approved property write requires a valid component target or direct selector.')
    try:
        calls = build_plan('vrcforge_set_property', arguments)
    except (TypeError, ValueError) as exc:
        return rejected(str(exc))
    request = calls[0][1] if len(calls) == 1 and calls[0][0] == 'vrc_set_property' else {}
    direct_path = request.get('propertyPath')
    serialized_path = request.get('serializedPropertyPath')
    if bool(direct_path) == bool(serialized_path):
        return rejected('The approved property write must identify one direct property or serialized property path.')

    has_target = isinstance(target, dict)
    if has_target:
        if target.get('scope') != 'component':
            return rejected('The approved property write requires its exact component identity.')
        project = target.get('project') or {}
        scene = target.get('scene') or {}
        obj = target.get('object') or {}
        component = target.get('component') or {}
        is_untitled = is_untitled_scene_identity(scene)
        scene_path = '' if is_untitled else scene.get('assetPath')
        valid_scene = is_untitled or (
            isinstance(scene_path, str) and scene_path.startswith('Assets/')
            and scene_path.lower().endswith('.unity') and '\\' not in scene_path
            and all(part not in {'', '.', '..'} for part in scene_path.split('/'))
        )
        if (not same_lexical_path(project.get('root'), project_root)
                or not obj.get('globalObjectId') or not component.get('globalObjectId')
                or request.get('gameObjectPath') != obj.get('exactHierarchyPath')
                or not valid_scene
                or not scene.get('guid')):
            return rejected('The approved property write does not identify a loaded scene component.')
    elif not (request.get('gameObjectPath') or request.get('globalObjectId')) or not request.get('componentType'):
        return rejected('The approved property write requires an exact component selector.')

    # Only actual read-only Core owner discovery is authoritative. Caller-supplied footprint
    # fields are deliberately ignored, including when the Core is older.
    result = inspect_owner({**arguments, 'includeCheckpointScope': True, 'includeSceneDigest': False})
    if result.get('ok') is False or result.get('success') is False:
        return {**result, 'ok': False, 'blocking': True, 'mutationStarted': False, 'saved': False}
    scope = result.get('checkpointScope')
    if result.get('ok') is not True or not isinstance(scope, dict):
        return rejected('The loaded Core did not prove the property persistence owner; load the current Core.')
    if has_target:
        expected_archive_paths = [] if is_untitled else [scene_path]
        expected = {
            'schema': 'vrcforge.component_property_checkpoint.v1', 'ownerKind': 'scene',
            'scenePath': scene_path, 'sceneGuid': scene['guid'],
            'objectGlobalObjectId': obj['globalObjectId'],
            'componentGlobalObjectId': component['globalObjectId'],
            'componentType': component['type'], 'componentIndex': request['componentIndex'],
            'propertyPath': direct_path if direct_path else serialized_path.split('.', 1)[0],
            'archiveAssetPaths': expected_archive_paths,
        }
        if serialized_path:
            expected['serializedPropertyPath'] = serialized_path
        elif scope.get('serializedPropertyPath') not in (None, ''):
            return rejected('The Core checkpoint scope included an unexpected serialized property path.')
        if any(scope.get(key) != value for key, value in expected.items()):
            return rejected('The Core property persistence owner differs from the approved target.')
    else:
        scene_path = str(scope.get('scenePath') or '')
        scene_guid = str(scope.get('sceneGuid') or '')
        is_untitled = not scene_path
        valid_scene = is_untitled or (
            scene_path.startswith('Assets/')
            and scene_path.lower().endswith('.unity') and '\\' not in scene_path
            and all(part not in {'', '.', '..'} for part in scene_path.split('/'))
        )
        if (scope.get('schema') != 'vrcforge.component_property_checkpoint.v1'
                or scope.get('ownerKind') != 'scene'
                or not valid_scene
                or not scene_guid
                or scope.get('archiveAssetPaths') != ([] if is_untitled else [scene_path])):
            return rejected('The Core property persistence owner did not prove a valid scene checkpoint scope.')
    archive_scope = scope.get('archiveScope', 'scene')
    if archive_scope not in ('scene', 'project'):
        return rejected('The Core property checkpoint archive scope is invalid.')
    from unity_mcp_core_client import get_cached_session_token

    core_instance_id = str(((target.get('editor') or {}) if isinstance(target, dict) and isinstance(target.get('editor'), dict) else {}).get('coreInstanceId') or '')
    scene_guid = str((scene.get('guid') if has_target else scope.get('sceneGuid')) or '')
    if is_untitled:
        prepared = prepare(project_root)
        if prepared.get('ok') is not True:
            return prepared
        session_token = str(prepared.get('sessionToken') or get_cached_session_token(project_root) or prepared.get('coreInstanceId') or core_instance_id)
        return {**prepared,
                'checkpointStrategy': 'scene_precision',
                'scenePath': '',
                'sceneGuid': scene_guid,
                'sessionToken': session_token,
                'coreInstanceId': session_token,
                'archiveAssetPaths': [],
                'archiveScopeReason': 'revalidated_untitled_scene_in_memory'}
    if archive_scope == 'project':
        prepared = prepare(project_root)
        if prepared.get('ok') is not True:
            return prepared
        return {**prepared,
                'archiveScopeReason': 'revalidated_component_property_project_callbacks'}
    prepared = prepare(project_root, checkpoint_files=[scene_path])
    if prepared.get('ok') is not True:
        return prepared
    session_token = str(prepared.get('sessionToken') or get_cached_session_token(project_root) or prepared.get('coreInstanceId') or core_instance_id)
    return {**prepared,
            'checkpointStrategy': 'scene_precision',
            'scenePath': scene_path,
            'sceneGuid': scene_guid,
            'sessionToken': session_token,
            'coreInstanceId': session_token,
            'archiveAssetPaths': [scene_path],
            'archiveScopeReason': 'revalidated_component_property_scene_owner'}
