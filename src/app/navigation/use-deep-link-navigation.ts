import { useRef, useState } from "react";
import { resolveDeepLinkProject, type DeepLinkAnchor } from "../../lib/chat-deep-link";
import type { ProjectType } from "../../lib/chat-types";
import { useChatDeepLinks } from "../../hooks/use-chat-deep-links";

type DeepLinkNavigation = {
  ready: boolean;
  projects: Parameters<typeof resolveDeepLinkProject>[1];
  isKnownChat: (chatId: string) => boolean;
  openChat: (chatId: string, messageId?: string) => Promise<boolean>;
  forkChat: (chatId: string, messageId?: string) => Promise<void>;
  createLinkedDraft: (projectPath: string, projectType: ProjectType) => string;
  seedLinkedConversationDraft: (id: string, text: string) => void;
  markLinkedDraft: (id: string) => void;
  onLinkedDraft: (id: string, path: string, sourceChatId?: string) => void;
  notify: (message: "chat.linkTargetMissing" | "chat.linkProjectUnavailable" | "chat.linkAnchorMissing") => void;
};

export function useDeepLinkNavigation({
  ready, projects, isKnownChat, openChat, forkChat, notify,
  createLinkedDraft, seedLinkedConversationDraft, markLinkedDraft, onLinkedDraft,
}: DeepLinkNavigation) {
  const [anchor, setAnchor] = useState<DeepLinkAnchor>();
  const sequence = useRef(0);
  const openLink = useChatDeepLinks(ready, async (link) => {
    setAnchor(undefined);
    if (link.kind === "new") {
      const project = link.project ? resolveDeepLinkProject(link.project, projects) : undefined;
      const projectPath = project?.path || "";
      const projectType = project?.projectType || (projectPath ? "unity" : "general");
      const id = createLinkedDraft(projectPath, projectType);
      markLinkedDraft(id);
      seedLinkedConversationDraft(id, link.prompt ?? "");
      onLinkedDraft(id, projectPath, link.from && isKnownChat(link.from) ? link.from : undefined);
      if (link.project && !project) notify("chat.linkProjectUnavailable");
      return;
    }
    if (link.kind === "fork") {
      await forkChat(link.chatId, link.messageId);
      return;
    }
    if (!await openChat(link.chatId, link.messageId)) {
      notify("chat.linkTargetMissing");
    } else if (link.messageId !== undefined) {
      sequence.current += 1;
      setAnchor({ chatId: link.chatId, messageId: link.messageId, sequence: sequence.current });
    }
  });

  return { openLink, anchor, dismissAnchor: () => setAnchor(undefined) };
}
