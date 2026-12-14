"""Execute the production registration block against real task-loop identities."""
import ast
import inspect
import textwrap

import pytest

from backend.agent.loop import run_turn_body
from agent_task_loop import AgentTaskLoop, canonical_action_id


@pytest.mark.parametrize("entrypoint,explicit", [(False, False), (True, False), (False, True)])
def test_skill_registration_retains_planned_identity(entrypoint, explicit):
    tree = ast.parse(textwrap.dedent(inspect.getsource(run_turn_body)))
    tool = "vrcforge_get_compile_errors"
    planned = {}
    executed = {"projectPath": "C:/bound/project"}
    loop = AgentTaskLoop("compile", session_id="identity-test")
    planned_id = canonical_action_id("skill", tool, planned)
    task_record_tool = "entrypoint" if entrypoint else tool
    completion_if = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.If) and ast.unparse(node.test) == "completion_requirement"
    )
    record = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "task_action" for target in node.targets)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "record_action"
    )
    code = compile(ast.fix_missing_locations(ast.Module(
        body=[completion_if, record], type_ignores=[]
    )), "gateway_registration", "exec")
    scope = {
        "action_kind": "skill",
        "completion_requirement": {"tool": tool, "arguments": {}} if explicit else {},
        "planned_tool": tool,
        "planned_arguments": planned,
        "task_record_tool": task_record_tool,
        "action_arguments": executed,
        "step_tool": tool,
        "step_payload": {"status": "executed", "result": {"ok": True}, "outcome": {"status": "ok"}},
        "action_outcome": {"status": "ok", "success": True},
        "task_loop": loop,
        "planned_action_id": planned_id,
        "occurrence_id": "",
        "ordinary_native_read": False,
        "plan": {},
        "ensure_dict": lambda value: value if isinstance(value, dict) else {},
        "str": str,
        "isinstance": isinstance,
        "dict": dict,
    }
    exec(code, scope)
    task_action = scope["task_action"]
    requirements = loop.snapshot()["requirements"]
    if explicit:
        assert [r["actionId"] for r in requirements] == [task_action["actionId"]]
    else:
        assert not requirements
    if entrypoint:
        assert task_action["actionId"] == canonical_action_id("skill", task_record_tool, executed)
    else:
        assert task_action["actionId"] == planned_id
