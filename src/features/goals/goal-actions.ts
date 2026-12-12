import { updateAgentGoal, type AgentGoal } from "../../lib/api";

type GoalScope = Readonly<Pick<AgentGoal, "goalId" | "sessionId" | "chatId" | "projectRoot">>;
export type GoalStatus = "active" | "paused" | "cancelled";

export type ChangeGoalStatus = (target: GoalScope, status: GoalStatus) => Promise<void>;

export function createGoalStatusAction(endpoint: string, upsertGoal: (goal: AgentGoal) => void): ChangeGoalStatus {
  return async (target, status) => {
    const { goalId, sessionId, chatId, projectRoot } = target;
    const { goal } = await updateAgentGoal(endpoint, goalId, { status, sessionId, chatId, projectRoot });
    upsertGoal(goal);
  };
}
