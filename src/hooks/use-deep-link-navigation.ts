import { useRef, useState } from "react";
import { resolveDeepLinkProject, type DeepLinkAnchor } from "../lib/chat-deep-link";
import type { ProjectType } from "../lib/chat-types";
import { useChatDeepLinks } from "./use-chat-deep-links";

type DeepLinkNavigation = {
  ready: boolean;
  projects: Parameters<typeof resolveDeepLinkProject>[1];
  isKnownChat: (chatId: string) => boolean;
  openChat: (chatId: string, messageId?: string) => Promise<boolean>;
  forkChat: (chatId: string, messageId?: string) => Promise<void>;
  newDraft: (projectPath: string, projectType: ProjectType, prompt: string, sourceChatId?: string) => void;
  notify: (message: "chat.linkTargetMissing" | "chat.linkProjectUnavailable" | "chat.linkAnchorMissing") => void;
};

export function useDeepLinkNavigation({ ready, projects, isKnownChat, openChat, forkChat, newDraft, notify }: DeepLinkNavigation) {
  const [anchor, setAnchor] = useState<DeepLinkAnchor>();
  const sequence = useRef(0);
  const openLink = useChatDeepLinks(ready, async (link) => {
    setAnchor(undefined);
    if (link.kind === "new") {
      const project = link.project ? resolveDeepLinkProject(link.project, projects) : undefined;
      const projectPath = project?.path || "";
      const projectType = project?.projectType || (projectPath ? "unity" : "general");
      newDraft(projectPath, projectType, link.prompt ?? "", link.from && isKnownChat(link.from) ? link.from : undefined);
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

  return { openLink, anchor };
}
