import { useContext, type ComponentPropsWithoutRef, type MouseEvent, type ReactNode } from "react";
import { CHAT_LINK_CLASS, ChatLinkTitlesContext, OpenChatLinkContext, chatDeepLink } from "../../lib/chat-deep-link";
import { cn } from "../../lib/utils";

export function ChatDeepLink({ chatId, children, className, href, "data-app-tooltip": tooltip, onOpenFallback, ...props }: ComponentPropsWithoutRef<"a"> & { chatId: string; "data-app-tooltip"?: string; onOpenFallback?: () => void }) {
  const label = useContext(ChatLinkTitlesContext)?.get(chatId) || children;
  return <VrcforgeDeepLink {...props} href={href || chatDeepLink(chatId)}
    className={className} data-app-tooltip={tooltip} onOpenFallback={onOpenFallback}>{label}</VrcforgeDeepLink>;
}

export function VrcforgeDeepLink({ href, children, className, onOpenFallback, "data-app-tooltip": tooltip, ...props }: Omit<ComponentPropsWithoutRef<"a">, "href"> & {
  href: string;
  onOpenFallback?: () => void;
  "data-app-tooltip"?: string;
  children: ReactNode;
}) {
  const open = useContext(OpenChatLinkContext);
  if (!open && !onOpenFallback) return <span data-app-tooltip={tooltip}>{children}</span>;
  const openLink = (event: MouseEvent<HTMLAnchorElement>) => {
    event.preventDefault();
    const selection = window.getSelection();
    if (selection && !selection.isCollapsed && selection.containsNode(event.currentTarget, true)) return;
    if (open) open(href);
    else onOpenFallback?.();
  };
  return <a {...props} data-app-tooltip={tooltip} className={cn(CHAT_LINK_CLASS, className)} href={href} onClick={openLink}
    onAuxClick={event => { if (event.button === 1) openLink(event); }}>{children}</a>;
}
