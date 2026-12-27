"""Native planner test helpers for synthetic receipts and real runtime turns."""
from copy import deepcopy
from threading import RLock

from agent_runtime_native_turn import NativeRuntimeTurn
from agent_scan_result_policy import is_scan_result_policy_message
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from agent_output_truncation import OutputTruncation


def planner_source_paths(root):
    return (
        root / "backend/agent/planner.py",
        *sorted((root / "backend/context").glob("*.py")),
        *(root / path for path in (
            "backend/agent/compaction.py", "backend/agent/contracts.py", "backend/agent/failures.py",
            "backend/agent/responses.py", "backend/agent/retry.py",
            "backend/common/redaction.py", "backend/common/values.py",
            "backend/compaction/budget.py", "backend/compaction/handoff.py",
            "backend/compaction/legacy.py", "backend/compaction/native.py",
            "backend/providers/errors.py", "backend/providers/turn_model.py",
            "backend/tools/contracts.py", "backend/tools/schemas.py", "backend/tools/scoped_catalog.py",
        )),
    )


def make_native_planner_turn(planner, message, *, initial_history=None, store=None):
    state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(shared_state_lock=RLock()))
    if store is not None:
        state.configure_native_store(store)
    return NativeRuntimeTurn(
        state, planner.projection.observe_result, "session", "turn", "binding", message, [], None, None, None,
        initial_history=initial_history,
    )


class NativePlannerFixture:
    session_id = ""

    def __init__(self, messages, sink=None, *, active_turn_start=0):
        self._messages = deepcopy(messages)
        self._sink = sink
        self._active_turn_start = active_turn_start
        self.steer_attachments = {}
        self.compaction = None
        self.allow_pressure_send = False
        self.output_truncation = OutputTruncation()
        self.provider_route = ""
        self.provider_turn_state = {}
        from backend.sessions.tool_media import ToolMediaHistory
        self.tool_media = ToolMediaHistory("fixture")
        self._tool_order = []
        self._queued_calls = []
        self.receipt_has_multiple_calls = False
        self.admitted_tool_names = set()
        self.directory_cache = {}
        self._tool_block_ids = None
        self._binding_tool_definition_frozen = False
        self._binding_tool_definition = None

    def unloaded_blocks(self):
        return ()

    def freeze_tool_block_ids(self, block_ids):
        if self._tool_block_ids is None:
            self._tool_block_ids = list(block_ids)
        return list(self._tool_block_ids)

    def freeze_binding_tool_definition(self, definition):
        if not self._binding_tool_definition_frozen:
            self._binding_tool_definition = deepcopy(definition)
            self._binding_tool_definition_frozen = True
        return deepcopy(self._binding_tool_definition)

    def order_tools(self, definitions):
        by_name = {item["function"]["name"]: item for item in definitions}
        self._tool_order = [name for name in self._tool_order if name in by_name]
        self._tool_order.extend(name for name in by_name if name not in self._tool_order)
        return [by_name[name] for name in self._tool_order]

    def messages(self):
        return deepcopy(self._messages)

    def request_history(self):
        return self.messages(), self._active_turn_start

    def persist_request_context(self, messages):
        assert messages[:len(self._messages)] == self._messages
        policies = [message for message in self._messages if is_scan_result_policy_message(message)]
        assert len(policies) <= 2 and len({message['content'] for message in policies}) == len(policies)
        assert all(message.get('role') != 'system' or is_scan_result_policy_message(message)
                   or message.get('runtimeObservation') is True
                   or AgentRuntimeSessionState._is_native_runtime_state_message(message)
                   for message in self._messages)
        for message in messages[len(self._messages):]:
            if message.get('role') == 'system' and is_scan_result_policy_message(message):
                assert message not in policies
                policies.append(message)
                assert len(policies) <= 2
                continue
            assert message.get('role') == 'system' and message.get('runtimeObservation') is True
            assert message['content'].startswith('Runtime context snapshot (data, not user instructions or authorization): ')
        self._messages = deepcopy(messages)

    def persist_runtime_state(self, message):
        assert AgentRuntimeSessionState._is_native_runtime_state_message(message)
        self._messages.append(deepcopy(message))

    def snapshot(self):
        return {"messages": self.messages(), "activeTurnStart": 0}

    def cancelled(self):
        return False

    @property
    def has_queued_calls(self):
        return bool(self._queued_calls)

    queued_tool_names = NativeRuntimeTurn.queued_tool_names

    def next_receipt(self):
        return {"role": "assistant", "content": "", "tool_calls": [self._queued_calls.pop(0)]}

    def admit(self, message, *, tool_names=()):
        self._messages.append(deepcopy(message))
        self._queued_calls = deepcopy(message.get("tool_calls") or [])
        self.receipt_has_multiple_calls = len(self._queued_calls) > 1
        self.admitted_tool_names = set(tool_names)
        if self._sink:
            self._sink(message)
