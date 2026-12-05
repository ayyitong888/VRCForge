import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { fetchChatToolDetail, type ChatToolDetailRef } from "../../lib/api";
import { Button } from "../ui/button";

export const ChatToolEndpoint = createContext("");

/** Mounted only inside an expanded invocation. Closing it also drops the parsed step. */
export function ChatToolDetail({ locator, status, children }: {
  locator: ChatToolDetailRef;
  status: string;
  children: (step: Record<string, unknown>) => ReactNode;
}) {
  const endpoint = useContext(ChatToolEndpoint);
  const { t } = useTranslation();
  const [attempt, retry] = useState(0);
  const [result, setResult] = useState<Record<string, unknown> | null>();
  // A new status can complete a previously opened in-flight tool.
  const { sessionId, clientTurnId, turnId, eventId, stepIndex, chatId, itemId, projectPath, approvalId } = locator;
  useEffect(() => {
    const request = new AbortController();
    setResult(undefined);
    void fetchChatToolDetail(endpoint, { sessionId, clientTurnId, turnId, eventId, stepIndex, chatId, itemId, projectPath, approvalId }, request.signal)
      .then(detail => { if (!request.signal.aborted) setResult(detail.ok ? detail.step : null); })
      .catch(() => { if (!request.signal.aborted) setResult(null); });
    return () => request.abort();
  }, [endpoint, sessionId, clientTurnId, turnId, eventId, stepIndex, chatId, itemId, projectPath, approvalId, status, attempt]);
  if (result === undefined) return <span role="status">{t("common.loading")}</span>;
  if (result === null) return <div role="status">{t("common.unavailable")} <Button type="button" variant="ghost" onClick={() => retry(value => value + 1)}>{t("doctor.retry")}</Button></div>;
  return <>{children(result)}</>;
}
