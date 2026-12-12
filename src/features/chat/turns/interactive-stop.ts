import type { CurrentTurn } from "./turn-types";

type Target = { sessionId?: string; clientTurnId?: string; turnId?: string };

export function createInteractiveStop({
  cancelPrediction, activeDesktopActions, foreground, stopCurrentRun, cancelDesktopAction,
  activeChatId, activeRuntimeCancelTarget, stopObservedRuntimeTurn, selectedCompaction, cancelCompaction,
}: {
  cancelPrediction: () => void;
  activeDesktopActions: readonly (Target & { actionId?: string; id?: string })[];
  foreground: readonly { turn: Pick<CurrentTurn, "sessionId" | "clientTurnId" | "chatId"> }[];
  stopCurrentRun: (chatId: string) => boolean;
  cancelDesktopAction: (actionId: string) => void;
  activeChatId: string;
  activeRuntimeCancelTarget?: Target | null;
  stopObservedRuntimeTurn: (target: Target, reason: string) => void;
  selectedCompaction: boolean;
  cancelCompaction: (chatId: string) => void;
}) {
  return function stopInteractiveActivity(actionId?: string) {
    cancelPrediction();
    if (actionId) {
      const action = activeDesktopActions.find((candidate) => (candidate.actionId || candidate.id) === actionId);
      const owner = action?.sessionId && action.clientTurnId && foreground.find(({ turn }) =>
        turn.sessionId === action.sessionId && turn.clientTurnId === action.clientTurnId);
      if (owner && stopCurrentRun(owner.turn.chatId)) {
        return;
      }
      void cancelDesktopAction(actionId);
      return;
    }
    if (activeChatId && stopCurrentRun(activeChatId)) return;
    if (activeRuntimeCancelTarget) {
      void stopObservedRuntimeTurn(activeRuntimeCancelTarget, "user_stop");
      return;
    }
    if (selectedCompaction && activeChatId) {
      cancelCompaction(activeChatId);
    }
  };
}
