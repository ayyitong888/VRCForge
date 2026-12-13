import type { ComponentProps, FormEvent, ReactNode } from "react";
import type { AgentApproval, AgentQuestion } from "../../lib/api";
import { useChatInputPrediction, type PredictionOptions } from "../../hooks/use-chat-input-prediction";
import { useComposerDraftSubscription, type ComposerDraftStore } from "../../hooks/use-composer-draft";
import { Composer } from "./composer";
import { ChatApproval, type ApprovalDecisions } from "./chat-approval";
import type { DockView } from "./chat-presentation";
import { questionContinuationCancelTarget } from "../../hooks/use-runtime-turn-continuation";
import type { ChatThread } from "../../lib/chat-types";
import type { useComposerDraft } from "../../hooks/use-composer-draft";
import type { useComposerAttachments } from "../../hooks/use-composer-attachments";

export function draftInput(
  { store, scope, setInput, removeUnityCapture }: Pick<ReturnType<typeof useComposerDraft>, "store" | "scope" | "setInput" | "removeUnityCapture">,
  { addComposerFiles, removeAttachment }: Pick<ReturnType<typeof useComposerAttachments>, "addComposerFiles" | "removeAttachment">,
  options: ComposerPrediction["options"], pendingReplyQuestionId: string,
) {
  return {
    composerDraftStore: store, composerDraftScope: scope, setInput, prediction: { options },
    onRemoveUnityCapture: removeUnityCapture, onRemoveAttachment: removeAttachment,
    onAttachFiles: (files: Parameters<typeof addComposerFiles>[0]) => void addComposerFiles(files),
    focusInput: Boolean(pendingReplyQuestionId),
  };
}

export function deliveryControls({ sending, foreground, activeChat, pendingParentWork, submitMessage, stopInteractiveActivity }: {
  sending: boolean;
  foreground?: { stopRequested?: boolean };
  activeChat?: Pick<ChatThread, "items"> | null;
  pendingParentWork: boolean;
  submitMessage: (event?: FormEvent, deliveryMode?: "steer" | "queue") => void;
  stopInteractiveActivity: () => void;
}) {
  return {
    sending,
    stopRequested: Boolean(foreground?.stopRequested) || activeChat?.items.some(item => item.type === "streaming" && item.stopRequested),
    queueAllowed: (Boolean(foreground) || pendingParentWork) && !foreground?.stopRequested,
    onSubmit: submitMessage,
    onQueue: () => void submitMessage(undefined, "queue"),
    onSteerNow: () => void submitMessage(undefined, "steer"),
    onStop: () => stopInteractiveActivity(),
  };
}

export type ComposerPrediction = { options: Omit<PredictionOptions, "hasDraft"> };

function PredictiveComposer({ prediction, ...props }: ComponentProps<typeof Composer> & { prediction: ComposerPrediction }) {
  const controller = useChatInputPrediction({ ...prediction.options, hasDraft: Boolean(props.input),
    eligible: prediction.options.eligible && !props.attachments?.length });
  return <Composer {...props} inputSuggestion={controller.suggestion} onInputActivity={controller.onInputActivity}
    onDismissInputSuggestion={controller.dismiss}
    setInput={(value) => { controller.onInputActivity(); props.setInput(value); }} />;
}

export function ChatInputDock({
  view, attention, queue, composerDraftStore: draftStore, composerDraftScope: draftScope = "", prediction,
  scopedPendingApprovals: approvalBlocks, approvalActions, approvalReveal, onApprove, onReject, onModifyApproval,
  sending, stopRequested, onStop, onStopQuestionContinuation, input = "", ...props
}: ApprovalDecisions & Omit<ComponentProps<typeof Composer>, "input" | "compact" | "questionPromptVisible" | "submissionBlocked" | "stopDisabled"> & {
  view: DockView;
  attention?: ReactNode;
  queue?: (sending: boolean) => ReactNode;
  composerDraftStore?: ComposerDraftStore;
  composerDraftScope?: string;
  prediction?: ComposerPrediction;
  input?: string;
  scopedPendingApprovals: AgentApproval[];
  approvalReveal?: { approvalId: string } | null;
  stopRequested?: boolean;
  onStopQuestionContinuation?: (question: AgentQuestion) => void | Promise<void>;
}) {
  const { activeQuestionContinuation, questionDock, pendingReplyQuestion, questionCardVisible, hasHistory, isLiveApproval } = view;
  const questionContinuationCanStop = Boolean(activeQuestionContinuation && onStopQuestionContinuation);
  const composerSending = sending || questionContinuationCanStop;
  const composerStopDisabled = Boolean(stopRequested || (!sending && activeQuestionContinuation && (
    String(activeQuestionContinuation.runtimeContinuation?.status || "").toLowerCase() === "cancelling"
    || !questionContinuationCancelTarget(activeQuestionContinuation)
  )));
  const composerStop = !sending && activeQuestionContinuation && onStopQuestionContinuation
    ? () => void onStopQuestionContinuation(activeQuestionContinuation)
    : onStop;
  return (
    <div className="shrink-0 bg-workspace/95 px-4 pb-4 pt-2 md:px-6 md:pb-5 md:pt-2" data-chat-composer-dock data-chat-composer-has-queue={queue ? "" : undefined}>
      <div className="mx-auto max-w-3xl">
        {attention}
        {questionDock}
        {queue?.(composerSending)}
        {!pendingReplyQuestion && <ChatApproval approvalBlocks={approvalBlocks.filter(approval => !view.attachedApprovalIds.has(approval.id))} approvalActions={approvalActions}
          hasLiveApproval={approvalBlocks.some(isLiveApproval)} approvalReveal={approvalReveal} approvalDisabled={sending}
          onApprove={onApprove} onReject={onReject} onModifyApproval={onModifyApproval} />}
        <DraftComposer {...props} input={input} draftStore={draftStore} draftScope={draftScope} prediction={prediction}
          sending={composerSending} stopDisabled={composerStopDisabled} onStop={composerStop}
          compact={hasHistory} questionPromptVisible={questionCardVisible}
          submissionBlocked={!pendingReplyQuestion && approvalBlocks.some(approval => approval.status === "pending")} />
      </div>
    </div>
  );
}

function DraftComposer({ draftStore, draftScope, prediction, ...props }: ComponentProps<typeof Composer> & {
  draftStore?: ComposerDraftStore;
  draftScope: string;
  prediction?: ComposerPrediction;
}) {
  const draft = useComposerDraftSubscription(draftStore, draftScope, { input: props.input, attachments: props.attachments ?? [] });
  const composer = { ...props, input: draft.input, attachments: draft.attachments,
    onRemoveUnityCapture: draftStore && !draft.unityCaptureRequested ? undefined : props.onRemoveUnityCapture,
  };
  return prediction ? <PredictiveComposer {...composer} prediction={prediction} /> : <Composer {...composer} />;
}
