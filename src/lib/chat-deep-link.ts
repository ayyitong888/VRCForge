import { createContext } from "react";
import { isAbsoluteLocalPath } from "./app-runtime";
import { normalizeProjectPathKey } from "./project-path";

export const OpenChatLinkContext = createContext<((uri: string) => void) | null>(null);
export const ChatLinkTitlesContext = createContext<ReadonlyMap<string, string> | null>(null);

export const CHAT_LINK_CLASS = "text-primary underline decoration-primary/45 underline-offset-2 hover:decoration-primary";

const CHAT_LINK_SOURCE = String.raw`(?<![^\s(<\[{"“‘：，。！？、（【「『])vrcforge:\/\/chat\/[a-z\d._~%-]+(?:\?msg=[a-z\d._~%-]+)?(?![a-z\d._~%/?#&=-])`;
export const MAX_DEEP_LINK_DRAFT_LENGTH = 4_000;

export type VrcforgeDeepLink =
  | { kind: "chat" | "fork"; chatId: string; messageId?: string }
  | { kind: "new"; project?: string; prompt?: string; from?: string };

export type DeepLinkAnchor = { chatId: string; messageId: string; sequence: number };

function isLinkId(id: string, maximum?: number) {
  return Boolean(id) && (maximum === undefined || id.length <= maximum)
    && !/[\\/\x00-\x1f\x7f]/.test(id) && id !== "." && id !== "..";
}

export function parseVrcforgeDeepLink(value: string): VrcforgeDeepLink | null {
  if (value.length > 32_767 || /[\x00-\x1f\x7f]/.test(value)) return null;
  const match = /^vrcforge:\/\/(chat|new|fork)(?:\/([^/?#]+))?(?:\?([^#]*))?$/i.exec(value);
  if (!match) return null;
  const kind = match[1].toLowerCase() as "chat" | "new" | "fork";
  const allowed = kind === "chat" ? ["msg"] : kind === "fork" ? ["at"] : ["project", "prompt", "from"];
  const query = new Map<string, string>();
  try {
    for (const entry of (match[3] || "").split("&").filter(Boolean)) {
      const separator = entry.indexOf("=");
      if (separator < 0) return null;
      const key = decodeURIComponent(entry.slice(0, separator));
      if (!allowed.includes(key) || query.has(key)) return null;
      try {
        query.set(key, decodeURIComponent(entry.slice(separator + 1).replace(/\+/g, " ")));
      } catch {
        if (key === "project") query.set(key, "\x00");
        else if (key === "msg" || key === "from") query.set(key, "");
        else return null;
      }
    }
    if (kind === "new") {
      if (match[2]) return null;
      const from = query.get("from");
      const prompt = query.get("prompt");
      return { kind, project: query.get("project"),
        prompt: prompt === undefined ? undefined : Array.from(prompt.replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, ""))
          .slice(0, MAX_DEEP_LINK_DRAFT_LENGTH).join(""),
        from: from && isLinkId(from) ? from : undefined };
    }
    const chatId = decodeURIComponent(match[2] || "");
    if (!isLinkId(chatId)) return null;
    const anchor = query.get(kind === "chat" ? "msg" : "at");
    if (anchor !== undefined && !isLinkId(anchor, 256)) {
      return kind === "chat" ? { kind, chatId, messageId: "" } : null;
    }
    return { kind, chatId, messageId: anchor };
  } catch {
    return null;
  }
}

type DeepLinkProject = {
  path?: string;
  name?: string;
  id?: string;
  projectId?: string;
  projectType?: "general" | "unity";
  sources?: string[];
  directoryState?: string;
};

export function resolveDeepLinkProject(project: string, catalog: readonly DeepLinkProject[]) {
  const key = normalizeProjectPathKey(project);
  if (!key || /[\x00-\x1f\x7f]/.test(project) || key.split("\\").some(part => part === "." || part === "..")) return undefined;
  const registered = catalog.filter(row => row.path && isAbsoluteLocalPath(row.path)
    && (!row.directoryState || row.directoryState === "incomplete")
    && row.sources?.some(source => ["custom", "manual", "vcc", "alcom", "unity-hub"].includes(source)));
  const byPath = registered.find(row => normalizeProjectPathKey(row.path) === key);
  if (byPath) return byPath;
  if (/[\\/:]/.test(project)) return undefined;
  const byId = registered.filter(row => row.projectId === project || row.id === project);
  if (byId.length) return byId.length === 1 ? byId[0] : undefined;
  const byName = registered.filter(row => row.name === project);
  return byName.length === 1 ? byName[0] : undefined;
}

export function chatLinksInText(text: string, titles: ReadonlyMap<string, string>) {
  return Array.from(text.matchAll(new RegExp(CHAT_LINK_SOURCE, "gi"))).flatMap(match => {
    const token = match[0];
    const href = titles.has(chatIdFromDeepLink(token) || "") ? token : token.replace(/\.+$/, "");
    const chatId = chatIdFromDeepLink(href);
    const title = chatId ? titles.get(chatId) : undefined;
    return chatId && title ? [{ start: match.index, href, chatId, title }] : [];
  });
}

export function chatIdFromDeepLink(value: string): string | null {
  const link = parseVrcforgeDeepLink(value);
  return link?.kind === "chat" ? link.chatId : null;
}

function encodeLinkPart(value: string) {
  return encodeURIComponent(value).replace(/[!'()*]/g, character =>
    "%" + character.charCodeAt(0).toString(16).toUpperCase(),
  );
}

export function chatDeepLink(chatId: string, messageId?: string): string {
  return `vrcforge://chat/${encodeLinkPart(chatId)}${messageId ? `?msg=${encodeLinkPart(messageId)}` : ""}`;
}

export function isCodexChatDeepLink(value: string): boolean {
  return /^codex:\/\/threads\/[\da-fA-F]{8}(?:-[\da-fA-F]{4}){3}-[\da-fA-F]{12}$/.test(value);
}
