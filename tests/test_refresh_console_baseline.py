from backend.unity import import_jobs
import pytest
from backend.host import composition as server
from agent_completion_verifier import UnityConsoleCompletionVerifier
from test_console_baseline_provenance import snapshot, WARNING


@pytest.mark.parametrize('mode', ['clean', 'new_warning', 'error', 'fallback', 'pending'])
def test_registered_refresh_attaches_errors_without_failing_on_warnings(mode, monkeypatch):
    registered = server.AGENT_GATEWAY._write_handlers['vrcforge_refresh_asset_database']
    assert registered.verification_prepare_handler is None
    after = snapshot(
        'console_log' if mode == 'fallback' else 'compilation_pipeline',
        warnings=[WARNING] if mode in {'new_warning', 'fallback'} else [],
        errors=[{'message': 'error CS0000'}] if mode == 'error' else [],
    )
    verifier = UnityConsoleCompletionVerifier(lambda _: after, timeout_seconds=2, sleep=lambda _: None)
    monkeypatch.setattr(server.UNITY_CONSOLE_COMPLETION_VERIFIER, 'finalize', verifier.finalize)
    args = {'projectPath': 'D:/Project'}
    raw = {
        'ok': mode != 'pending',
        'status': 'pending' if mode == 'pending' else 'done',
        'completionKnown': mode != 'pending',
        'commitState': 'unknown',
        'committed': None,
    }
    result = registered.verification_finalize_handler(args, {}, raw)
    assert result['consoleVerification']['status'] == 'passed'
    assert result['commitState'] == 'unknown' and result['committed'] is None
    if mode == 'error':
        assert len(result['consoleErrors']) == 1
    else:
        assert result['consoleErrors'] == []


def test_registered_refresh_shared_recovery_closes_without_fabricating_commit(tmp_path, monkeypatch):
    from test_external_mcp_apply_recovery import _gateway, _project
    gateway = _gateway(tmp_path)
    project = _project(tmp_path)
    name = 'vrcforge_refresh_asset_database'
    gateway._write_handlers[name] = server.AGENT_GATEWAY._write_handlers[name]
    service = gateway.approval_transactions
    verifier = UnityConsoleCompletionVerifier(
        lambda _: snapshot(warnings=[WARNING]), timeout_seconds=2, sleep=lambda _: None,
    )
    monkeypatch.setattr(server.UNITY_CONSOLE_COMPLETION_VERIFIER, 'finalize', verifier.finalize)
    prepared = service.prepare_external_mcp_write(name, {'projectPath': str(project), 'resolvePackages': True})
    monkeypatch.setattr(
        type(service),
        '_create_pre_write_checkpoint',
        lambda *_: {'ok': True, 'id': 'refresh-checkpoint', 'projectRoot': str(project)},
    )
    monkeypatch.setattr(
        type(service),
        '_call_external_mcp_write_handler',
        lambda *_, recovery=None: import_jobs.normalize_refresh_asset_database_outcome({
            'ok': True,
            'status': 'done',
            'after': {'packageResolve': {'requested': True, 'completed': True}, 'compile': {
                'captureComplete': True,
                'isCompiling': False,
                'errorCount': 0,
                'warnings': [WARNING],
                'warningCount': 1,
            }},
        }),
    )
    result = service.execute_prepared_external_mcp_write(prepared)
    assert result['status'] == 'done', result
    assert result['outcome']['committed'] is None
    assert result['result']['after']['packageResolve']['completed'] is True
    assert result['consoleVerification']['status'] == 'passed'
    assert result['recovery']['status'] == 'done'
    assert result['recovery']['resolution'] == 'write_completed'
    assert service._ports.checkpoint.active_apply_recoveries() == []
