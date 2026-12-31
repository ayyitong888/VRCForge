from pathlib import Path
import json
import os
import runpy
import subprocess
import sys

import pytest

from skill_packages import SkillPackageService


def test_prepare_official_workflows_cli_help_without_pythonpath(tmp_path):
    root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.update({
        'LOCALAPPDATA': str(tmp_path / 'localappdata'),
        'APPDATA': str(tmp_path / 'appdata'),
        'VRCFORGE_DATA_DIR': str(tmp_path / 'data'),
        'TEMP': str(tmp_path / 'temp'),
        'TMP': str(tmp_path / 'temp'),
    })
    env.pop('PYTHONPATH', None)
    env.pop('VRCFORGE_SKILL_SIGNING_KEY_PATH', None)

    result = subprocess.run(
        [sys.executable, 'scripts/prepare_official_workflows.py', '--help'],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert 'usage:' in result.stdout.lower()


def test_official_release_preserves_each_source_version(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    root = Path(__file__).resolve().parents[1]
    namespace = runpy.run_path(str(root / 'scripts/prepare_official_workflows.py'))
    prepare = namespace['prepare']
    state = prepare.__globals__
    pair = SkillPackageService.generate_signing_keypair()
    private_path = state['PRIVATE_KEY_PATH']
    public_path = state['PUBLIC_KEY_PATH']
    SkillPackageService.save_signing_keypair(pair, private_path, public_path)
    monkeypatch.setitem(state, 'ARTIFACT_ROOT', tmp_path / 'build')
    result = prepare()
    expected = {package_id: json.loads((source / 'manifest.json').read_text(encoding='utf-8'))['version']
                for package_id, source, _ in state['PACKAGES']}
    assert len(result['packages']) == 10
    assert {row['id']: row['version'] for row in result['packages']} == expected
    assert all(row['execution'] == 'agentic' and row['signerFingerprint'] == pair.fingerprint
               for row in result['packages'])


def test_signer_requires_existing_official_key_and_never_generates_a_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path))
    root = Path(__file__).resolve().parents[1]
    namespace = runpy.run_path(str(root / 'scripts/prepare_official_workflows.py'))
    signer = namespace['signer']
    private_key = signer.__globals__['PRIVATE_KEY_PATH']
    public_key = signer.__globals__['PUBLIC_KEY_PATH']

    with pytest.raises(FileNotFoundError, match='No replacement key is generated'):
        signer()

    assert not private_key.exists()
    assert not public_key.exists()
