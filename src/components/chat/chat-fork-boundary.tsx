import { GitFork } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { AgentRuntimeRun } from "../../lib/api";
import { fetchCheckpoints } from "../../lib/api/checkpoints";
import { chatDeepLink } from "../../lib/chat-deep-link";
import { ChatDeepLink } from "./chat-deep-link";
import { normalizeProjectPathKey } from "../../lib/project-path";

export function ChatForkBoundary({ parentId, parentTitle, forkPointMessageId, onOpenParent }: {
  parentId: string;
  parentTitle: string;
  forkPointMessageId?: string;
  onOpenParent?: (id: string) => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="flex items-center gap-3 py-1 text-xs text-muted-foreground" data-chat-fork-boundary>
      <span className="h-px flex-1 bg-border" aria-hidden="true" />
      <ChatDeepLink chatId={parentId} href={chatDeepLink(parentId, forkPointMessageId)}
        onOpenFallback={onOpenParent ? () => onOpenParent(parentId) : undefined}
        className="inline-flex max-w-[80%] items-center gap-1.5 hover:text-foreground hover:underline">
        <GitFork aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
        <span className="truncate">{t("chat.forkFromTitle", { title: parentTitle })}</span>
      </ChatDeepLink>
      <span className="h-px flex-1 bg-border" aria-hidden="true" />
    </div>
  );
}

export function ChatForkCheckpointNotice({ endpoint, projectPath, checkpointId, runtimeRuns }: {
  endpoint?: string;
  projectPath?: string;
  checkpointId?: string;
  runtimeRuns: readonly AgentRuntimeRun[];
}) {
  const { t } = useTranslation();
  const [changedScope, setChangedScope] = useState("");
  const projectKey = normalizeProjectPathKey(projectPath);
  const scope = endpoint && projectPath && checkpointId ? JSON.stringify([endpoint, projectPath, checkpointId]) : "";
  const latestRun = scope ? runtimeRuns.find((run) => run.checkpointId && normalizeProjectPathKey(run.projectRoot) === projectKey) : undefined;
  const latestCheckpointId = latestRun?.checkpointId;
  const latestCheckpointRunStatus = latestRun?.status;
  useEffect(() => {
    if (!scope || !endpoint || !projectPath || !checkpointId) return;
    let cancelled = false;
    void fetchCheckpoints(endpoint, projectPath).then(({ ok, checkpoints }) => {
      if (cancelled || !ok) return;
      const current = checkpoints[0];
      setChangedScope(current?.id !== checkpointId || current.status === "consumed" ? scope : "");
    }).catch(() => undefined);
    return () => { cancelled = true; };
  }, [scope, endpoint, projectPath, checkpointId, latestCheckpointId, latestCheckpointRunStatus]);
  if (!scope || changedScope !== scope) return null;
  return (
    <p role="status" className="mb-2 rounded-md border border-border bg-muted/40 px-3 py-2 text-xs text-muted-foreground" data-fork-checkpoint-change>
      {t("chat.forkCheckpointChanged")}
    </p>
  );
}
