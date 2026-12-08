"""Bind a test worker to the same three execution operations as production."""
from sub_agent_collaboration_service import SubAgentExecutionPorts


def subagent_execution(gateway):
    return SubAgentExecutionPorts(
        gateway.runtime_skills.execute,
        gateway.continuations.run_sub_agent_llm,
        gateway.continuations.wait_runtime_session_idle,
    )
