import type { AgentQuestion } from "./api/types";

function isPending(question: AgentQuestion): boolean {
  return String(question.status || "pending").toLowerCase() === "pending";
}

export function mergeAgentQuestionUpdate(current: AgentQuestion | undefined, incoming: AgentQuestion): AgentQuestion {
  if (!current || current.questionId !== incoming.questionId) return incoming;
  const currentRevision = current.questionFeedbackRevision ?? 0;
  const incomingRevision = incoming.questionFeedbackRevision ?? 0;
  if (currentRevision !== incomingRevision) return incomingRevision > currentRevision ? incoming : current;

  const currentPending = isPending(current);
  const incomingPending = isPending(incoming);
  if (currentPending !== incomingPending) return currentPending ? incoming : current;
  return incoming;
}
