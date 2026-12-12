import { useMemo, useState } from "react";
import type { ConversationItem } from "../../lib/chat-types";
import type { ConversationSteeringProjection } from "../../lib/chat-steering-projection";
import { conversationItemStart, type ChatProcessRound } from "../../lib/chat-process-rounds";
import { agentReplyPreviewText, conversationItemRenderKey } from "../../lib/conversation-utils";
import { responseWithItemTimeline } from "../../lib/chat-timeline-presentation";
import type { ChatPositionMarker } from "./chat-position-rail";

export function useChatTurnMarkers(
  conversationItems: readonly ConversationItem[],
  conversationRenderScope: string,
  indexedNavigation: readonly {id: string; preview: string}[] | undefined,
  { initialUsersByTurnId, messagesByTurn, questionMessages }: Pick<ConversationSteeringProjection, "initialUsersByTurnId" | "messagesByTurn" | "questionMessages">,
  processRounds: ReadonlyMap<ConversationItem, ChatProcessRound>,
  expandProcess: (key: string) => void,
) {
  const [steeringReveal, setSteeringReveal] = useState<{ ownerKey: string; sequence: number }>();
  const { navigationMarkers, steeringAnchorsByOwner } = useMemo(() => {
    const occurrences = new Map<string, number>();
    const seenTurns = new Set<string>();
    const markers: ChatPositionMarker[] = [];
    const steeringAnchorsByOwner = new Map<string, Map<string, string>>();
    const responsesByTurn = new Map<string, Extract<ConversationItem, { type: "agent" }>>();
    for (const item of conversationItems) {
      if (item.type === "agent" && item.response.clientTurnId) {
        const last = processRounds.get(item)?.last;
        responsesByTurn.set(item.response.clientTurnId, last?.type === "agent" ? last : item);
      }
    }
    const addUser = (user: Extract<ConversationItem, { type: "user" | "question_answer" }>, key: string, reveal?: ChatPositionMarker["reveal"]) => {
      if (user.text.trim() === "<task-notification-trigger/>") return;
      const turn = user.type === "user" ? user.clientTurnId || user.id : user.id;
      if (seenTurns.has(turn)) return;
      seenTurns.add(turn);
      const preview = user.text.trim();
      const response = user.type === "user" ? responsesByTurn.get(turn) : undefined;
      markers.push({ id: user.id, key, reveal, preview,
        getAssistantPreview: response ? () => agentReplyPreviewText(responseWithItemTimeline(response)).trim() : undefined,
      });
    };
    for (const item of conversationItems) {
      const renderKey = conversationItemRenderKey(item, conversationRenderScope, occurrences);
      if (item.type === "user" || item.type === "question_answer") {
        addUser(item, renderKey);
        continue;
      }
      const turnId = item.type === "agent" ? item.response.clientTurnId : item.type === "streaming" ? item.clientTurnId : "";
      const initialUser = turnId ? initialUsersByTurnId.get(turnId) : undefined;
      if (initialUser) {
        addUser(initialUser, conversationItemRenderKey(initialUser, conversationRenderScope, occurrences));
      }
      const turnMessages = [
        ...(item.type === "agent" || item.type === "streaming" ? messagesByTurn.get(item) || [] : []),
        ...(turnId ? questionMessages.get(turnId) || [] : []).filter(message => message.kind === "answer").map(message => message.answer),
      ].sort((a, b) => conversationItemStart(a) - conversationItemStart(b));
      if (turnMessages.length) {
        const anchors = new Map<string, string>();
        const reveal = () => {
          const round = processRounds.get(item);
          if (round) expandProcess(round.key);
          setSteeringReveal((current) => ({ ownerKey: renderKey, sequence: (current?.sequence ?? 0) + 1 }));
          return () => setSteeringReveal(undefined);
        };
        for (const message of turnMessages) {
          if (message.type === "question_answer") {
            addUser(message, message.id);
            continue;
          }
          const key = `${renderKey}:steer:${message.id}`;
          anchors.set(message.id, key);
          addUser(message, key, reveal);
        }
        steeringAnchorsByOwner.set(renderKey, anchors);
      }
    }
    if (indexedNavigation) {
      const visible = new Map(markers.map(marker => [marker.id, marker]));
      const all = indexedNavigation.map(turn => {
        const current = visible.get(turn.id);
        visible.delete(turn.id);
        return current || { ...turn, key: turn.id, offscreen: true };
      });
      return {navigationMarkers: [...all, ...visible.values()], steeringAnchorsByOwner};
    }
    return { navigationMarkers: markers, steeringAnchorsByOwner };
  }, [expandProcess, conversationItems, conversationRenderScope, indexedNavigation, initialUsersByTurnId, messagesByTurn, questionMessages, processRounds]);
  return { navigationMarkers, steeringAnchorsByOwner, steeringReveal };
}
