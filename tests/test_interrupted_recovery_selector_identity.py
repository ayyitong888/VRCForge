"""Registered interrupted-recovery callers reject contradictory exact selectors."""
from dataclasses import replace
from unittest.mock import Mock
import pytest
from backend.tools.contracts import AgentGatewayError
from backend.host import composition as d
import backend.approval.recovery as domain
from backend.host.gateway import AgentGateway

TOOLS=['vrcforge_resolve_interrupted_apply_recovery','vrcforge_preview_interrupted_apply_recovery','vrcforge_export_interrupted_apply_incident_bundle']

@pytest.fixture
def ports(tmp_path,monkeypatch):
 gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
 svc = gateway.checkpoint_recovery
 monkeypatch.setattr(d, "AGENT_GATEWAY", gateway)
 d.register_agent_gateway_tools()
 records = [
     {"id": "A", "checkpointId": "CA", "status": "applying", "updatedAt": "2026-01-02"},
     {"id": "B", "checkpointId": "CB", "status": "applying", "updatedAt": "2026-01-01"},
 ]
 for record in records:
     svc._append_apply_recovery_entry(record)
 finish = Mock(wraps=svc._ports.approval.finish_apply_recovery)
 monkeypatch.setattr(svc, "_ports", replace(svc._ports, approval=replace(svc._ports.approval, finish_apply_recovery=finish)))
 write = Mock(wraps=domain.atomic_write_json)
 preview = Mock(return_value={"ok": True})
 monkeypatch.setattr(type(svc), "preview_restore_checkpoint", lambda self, params: preview(params))
 monkeypatch.setattr(domain, "atomic_write_json", write)
 return records, finish, write, preview

def call(name,args):
 if name==TOOLS[0]:return d.AGENT_GATEWAY._write_handlers[name].handler({'preview':False,**args})
 return d.AGENT_GATEWAY._tools[name].handler(args)

@pytest.mark.parametrize('name',TOOLS)
@pytest.mark.parametrize('args',[{'recoveryId':'A','checkpointId':'CB'},{'recoveryId':'A','recovery_id':'B'},{'recoveryId':'A','id':'B'},{'checkpointId':'CA','checkpoint_id':'CB'}])
def test_conflicts_rejected_before_finish_preview_or_export(ports,name,args):
 records,finish,write,preview=ports
 with pytest.raises(AgentGatewayError):call(name,args)
 finish.assert_not_called();write.assert_not_called();preview.assert_not_called()

@pytest.mark.parametrize('name',TOOLS)
@pytest.mark.parametrize('args',[{}, {'recoveryId':'A','recovery_id':'A','checkpointId':'CA','checkpoint_id':'CA'},{'checkpointId':'CA'}])
def test_latest_and_consistent_exact_selectors_preserved(ports,name,args):
 records,finish,write,preview=ports
 result=call(name,args)
 assert result['ok'] is True
 if name==TOOLS[0]:assert finish.call_args.args[0]['id']=='A'
 elif name==TOOLS[1]:assert result['recovery']['id']=='A'
 else:
  assert result['bundle']['recovery']['id']=='A' and write.call_count==1
  assert result['persistedReadback'] is True and result['commitState']=='complete'
  assert result['readback']['path']==result['path'] and result['readback']['recoveryId']=='A'


def test_checkpoint_first_match_semantics_not_expanded(ports):
 records,finish,write,preview=ports
 d.AGENT_GATEWAY.checkpoint_recovery._append_apply_recovery_entry({**records[1], 'checkpointId': 'CA'})
 assert call(TOOLS[0],{'checkpointId':'CA'})['recovery']['id']=='A'
