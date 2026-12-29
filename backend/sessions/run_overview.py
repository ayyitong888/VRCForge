"""Bounded public lifecycle fields for the runtime activity list."""

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class RuntimeRunOverview:
    """Typed lifecycle projection used by the bounded activity list."""

    id: str | None = None
    schema: str | None = None
    event: str | None = None
    lastEvent: str | None = None
    status: str | None = None
    transactionStatus: str | None = None
    completionStatus: str | None = None
    sessionId: str | None = None
    turnId: str | None = None
    clientTurnId: str | None = None
    parentClientTurnId: str | None = None
    parentTurnId: str | None = None
    continuationSource: str | None = None
    agent: str | None = None
    messageSummary: str | None = None
    notificationPreview: str | None = None
    notificationQuestionId: str | None = None
    completionReason: str | None = None
    projectSelectionRequested: bool | None = None
    provider: str | None = None
    providerLabel: str | None = None
    model: str | None = None
    projectRoot: str | None = None
    planSummary: str | None = None
    planner: str | None = None
    nextStep: str | None = None
    reason: str | None = None
    cancellationReason: str | None = None
    stepCount: int | None = None
    eventCount: int | None = None
    attachmentCount: int | None = None
    approvalId: str | None = None
    approvalIds: list[str] | None = None
    checkpointId: str | None = None
    checkpointIds: list[str] | None = None
    targetTool: str | None = None
    shellStatus: str | None = None
    skillStatus: str | None = None
    skillTool: str | None = None
    writeStatus: str | None = None
    writeTool: str | None = None
    dispatchStopped: bool | None = None
    unityWriteMayHaveExecuted: bool | None = None
    waitingForStep: bool | None = None
    error: str | None = None
    startedAt: str | None = None
    completedAt: str | None = None
    createdAt: str | None = None
    updatedAt: str | None = None

    @classmethod
    def from_run(cls, run: dict[str, Any]) -> "RuntimeRunOverview":
        return cls(
            id=run.get("id"), schema=run.get("schema"), event=run.get("event"), lastEvent=run.get("lastEvent"),
            status=run.get("status"), transactionStatus=run.get("transactionStatus"), completionStatus=run.get("completionStatus"),
            sessionId=run.get("sessionId"), turnId=run.get("turnId"), clientTurnId=run.get("clientTurnId"),
            parentClientTurnId=run.get("parentClientTurnId"), parentTurnId=run.get("parentTurnId"),
            continuationSource=run.get("continuationSource"), agent=run.get("agent"), messageSummary=run.get("messageSummary"),
            notificationPreview=run.get("notificationPreview"), notificationQuestionId=run.get("notificationQuestionId"),
            completionReason=run.get("completionReason"), projectSelectionRequested=run.get("projectSelectionRequested"),
            provider=run.get("provider"), providerLabel=run.get("providerLabel"), model=run.get("model"), projectRoot=run.get("projectRoot"),
            planSummary=run.get("planSummary"), planner=run.get("planner"), nextStep=run.get("nextStep"), reason=run.get("reason"),
            cancellationReason=run.get("cancellationReason"), stepCount=run.get("stepCount"), eventCount=run.get("eventCount"),
            attachmentCount=run.get("attachmentCount"), approvalId=run.get("approvalId"),
            approvalIds=list(run["approvalIds"]) if isinstance(run.get("approvalIds"), list) else None,
            checkpointId=run.get("checkpointId"),
            checkpointIds=list(run["checkpointIds"]) if isinstance(run.get("checkpointIds"), list) else None,
            targetTool=run.get("targetTool"), shellStatus=run.get("shellStatus"), skillStatus=run.get("skillStatus"),
            skillTool=run.get("skillTool"), writeStatus=run.get("writeStatus"), writeTool=run.get("writeTool"),
            dispatchStopped=run.get("dispatchStopped"), unityWriteMayHaveExecuted=run.get("unityWriteMayHaveExecuted"),
            waitingForStep=run.get("waitingForStep") if run.get("status") == "cancel_requested" else None,
            error=run.get("error"), startedAt=run.get("startedAt"), completedAt=run.get("completedAt"),
            createdAt=run.get("createdAt"), updatedAt=run.get("updatedAt"),
        )

    def to_public(self) -> dict[str, Any]:
        return {key: value for key, value in asdict(self).items() if value is not None}
