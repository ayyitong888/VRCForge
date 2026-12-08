import ast
from pathlib import Path

import pytest


@pytest.mark.parametrize("action_kind", ["write", "shell", "skill"])
def test_gateway_emits_pairable_request_with_honest_stage(action_kind):
    tree = ast.parse(Path("backend/agent/loop.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for index, statement in enumerate(body):
            if not isinstance(statement, ast.Assign) or not any(
                isinstance(target, ast.Name) and target.id == "timeline_kind"
                for target in statement.targets
            ):
                continue
            for sibling in body[index + 1:]:
                call = sibling.value if isinstance(sibling, ast.Expr) else None
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id == "append_timeline_event" and call.args
                        and isinstance(call.args[0], ast.Name) and call.args[0].id == "timeline_kind"):
                    continue
                values = {"action_kind": action_kind, "occurrence_id": "call-1", "planned_action_id": "action-1"}
                exec(compile(ast.Module(body=[statement], type_ignores=[]), "<request kind>", "exec"), values)
                keywords = {item.arg: item.value for item in call.keywords}
                def evaluate(node):
                    return eval(compile(ast.Expression(node), "<production request field>", "eval"), values)
                assert evaluate(call.args[0]) == "tool_call"
                assert evaluate(keywords["status"]) == ("prepared" if action_kind in {"write", "shell"} else "started")
                assert evaluate(keywords["action_id"]) == "call-1"
                values["occurrence_id"] = ""
                assert evaluate(keywords["action_id"]) == "action-1"
                return
    pytest.fail("production request timeline emission not found")
