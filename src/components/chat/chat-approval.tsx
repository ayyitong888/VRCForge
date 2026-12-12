import type { AgentApproval } from "../../lib/api";
import type { ApprovalActionState } from "../../lib/chat-types";
import { ScopedPendingApprovalCard } from "../approvals/scoped-pending-approval-card";

export type ApprovalDecisions = {
  approvalActions: Record<string, ApprovalActionState>;
  onApprove: (approvalId: string, allowFutureCategory?: boolean) => void;
  onReject: (approvalId: string) => void;
  onModifyApproval: (approval: AgentApproval, revisionReason?: string, denyReasonCode?: string) => void;
};

export function ChatApproval({
  approvalBlocks, approvalActions, hasLiveApproval, approvalReveal, approvalDisabled,
  onApprove, onReject, onModifyApproval,
}: ApprovalDecisions & {
  approvalBlocks: AgentApproval[];
  hasLiveApproval?: boolean;
  approvalReveal?: { approvalId: string } | null;
  approvalDisabled: boolean;
}) {
  return approvalBlocks.length ? <ScopedPendingApprovalCard approvals={approvalBlocks}
    actions={approvalActions} disabled={approvalDisabled} expandByDefault={hasLiveApproval}
    reveal={hasLiveApproval ? approvalReveal : null} onApprove={onApprove} onReject={onReject}
    onModifyApproval={onModifyApproval} /> : null;
}
