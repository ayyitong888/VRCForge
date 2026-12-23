"""Texture folder import is independent from later material-slot assignment."""
import zipfile
from pathlib import Path

import pytest

from outfit_import_planner import build_outfit_import_plan
from test_outfit_import_planner import make_project


def test_texture_folder_is_importable_without_a_prefab_or_material_assignment(tmp_path):
    project=tmp_path/'Project'
    make_project(project)
    source=tmp_path/'Textures'
    source.mkdir()
    (source/'Body.png').write_bytes(b'body source')
    (source/'Face.png').write_bytes(b'face source')
    result=build_outfit_import_plan(source,project_path=project,target_folder='Assets/Textures')
    plan=result['plan']
    assert result['ok'] and plan['readyToApply']
    assert plan['kind']=='loose_prefab_copy'
    assert plan['selectedPrefab']==''
    assert sorted(plan['expectedAssetPaths'])==['Assets/Textures/Body.png','Assets/Textures/Face.png']
    assert plan['requiresApproval'] and plan['requiresCheckpoint']
    assert not (project/'Assets/Textures').exists()


def test_texture_zip_needs_folder_and_external_single_image_explains_missing_read_grant(tmp_path):
    project=tmp_path/'Project'
    make_project(project)
    source=tmp_path/'Textures.zip'
    with zipfile.ZipFile(source,'w') as archive:
        archive.writestr('Body.png',b'body source')
    image=tmp_path/'Body.png'
    image.write_bytes(b'body source')
    zip_plan=build_outfit_import_plan(source,project_path=project)['plan']
    assert not zip_plan['readyToApply']
    with pytest.raises(PermissionError,match='External MCP has no single-file source grant'):
        build_outfit_import_plan(image,project_path=project)

    authorized_plan=build_outfit_import_plan(
        image,project_path=project,target_folder='Assets/Textures',
        read_roots=(str(tmp_path),),bound_project=str(project)
    )['plan']
    assert authorized_plan['readyToApply']
    assert authorized_plan['expectedAssetPaths']==['Assets/Textures/Body.png']
    assert authorized_plan['requiresApproval'] and authorized_plan['requiresCheckpoint']
    assert list((project/'Assets').iterdir())==[]


def test_truncated_texture_inspection_cannot_offer_a_complete_copy_plan(tmp_path):
    project=tmp_path/'Project'
    make_project(project)
    source=tmp_path/'Textures'
    source.mkdir()
    for index in range(201):
        (source/f'body{index}.png').write_bytes(b'source')
    complete=build_outfit_import_plan(source,project_path=project)['plan']
    assert complete['readyToApply'] and complete['expectedAssetPathsComplete']
    assert len(complete['expectedAssetPaths'])==201

    truncated=build_outfit_import_plan(source,project_path=project,max_entries=200)['plan']
    assert not truncated['readyToApply']
    assert not truncated['expectedAssetPathsComplete']
    assert truncated['writeTarget']==''
