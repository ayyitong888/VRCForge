import { X } from "lucide-react";
import { DataLine } from "../ui/data-line";
import { ModalShell } from "../ui/modal-shell";
import { OutputBlock } from "../ui/output-block";
import { Button } from "../ui/button";
import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "../../lib/api/http";

type Scope = { endpoint: string; chatId: string; projectPath: string; sessionId: string; clientTurnId: string };
export type InspectorScope = Omit<Scope, "clientTurnId"> & { key: string; clientTurnIds: string[] };
type RequestRecord = {
  reasoningAvailability?: "raw" | "summary" | "opaque" | "none" | "not_recorded";
  latencyMs?: number;
  tokenUsage?: Record<string, number | null>;
  output?: { kind: "text" | "text_and_tool_calls" | "tool_calls" | "empty" | "refusal"; functionCallCount: number };
  localDispatchId: string;
  requestOrdinal?: number;
  providerRequestId?: string;
  turnId: string;
  model: string;
  provider: string;
  protocol: string;
  status: string;
  permission?: string;
  configuredModel?: string;
  configuredProtocol?: string;
  thinkingLevel?: string;
  agentMode?: string;
  reasonCode?: string;
  finishReason?: string;
  availability?: "text" | "summary" | "opaque" | "not_returned" | "not_recorded";
  tools: { name: string; id: string; permission?: string }[];
  items?: { kind: "text" | "summary"; text: string }[];
};

async function load({ endpoint, ...scope }: Scope, localDispatchId = "", exportSelected = false) {
  const body = { ...scope, localDispatchId, export: exportSelected };
  type Result = { requests: RequestRecord[] };
  const result = hasTauriInternals()
    ? await invokeTauriWithAbort<Result>("fetch_provider_request_details", { request: { body, timeoutMs: 10000 } })
    : await requestJson<Result>(`${endpoint}/api/app/diagnostics/requests`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
  return result.requests;
}

function RequestBody({ scope, id }: { scope: Scope; id: string }) {
  const { t } = useTranslation();
  const [detail, setDetail] = useState<RequestRecord>();
  const [failed, setFailed] = useState(false);
  const active = useRef(false);
  useLayoutEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);
  useEffect(() => {
    void load(scope, id).then(([row]) => row ? setDetail(row) : setFailed(true), () => setFailed(true));
  }, [scope, id]);

  async function download() {
    try {
      const [row] = await load(scope, id, true);
      if (!active.current) return;
      if (!row) throw new Error();
      const url = URL.createObjectURL(new Blob([JSON.stringify(row, null, 2)], { type: "application/json" }));
      const link = document.createElement("a");
      link.href = url;
      link.download = `VRCForge-request-${id}.json`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch {
      setFailed(true);
    }
  }
  return <div className="space-y-3 border-t border-border p-4 [overflow-wrap:anywhere]">
    {failed && <div role="alert">{t("requestDetails.unavailable")}</div>}
    {!detail && !failed && t("requestDetails.loading")}
    {detail && <>
      {Object.entries(detail).map(([key, value]) => {
        if (key === "items" || value == null || value === "") return null;
        return typeof value === "object"
          ? <OutputBlock key={key} label={key} value={JSON.stringify(value, null, 2)} />
          : <DataLine key={key} mono label={key} value={String(value)} />;
      })}
      {detail.items?.map((part, index) =>
        <OutputBlock key={index} label={t(`requestDetails.${part.kind}`)} value={part.text} />)}
      <Button type="button" onClick={download}>{t("requestDetails.export")}</Button>
    </>}
  </div>;
}

function RequestRow({ scope, row, ordinal }: { scope: Scope; row: RequestRecord; ordinal: number }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const calls = row.output?.functionCallCount ?? row.tools.length;
  const kind = row.output?.kind;
  const reasoning = row.reasoningAvailability ?? (row.availability === "not_returned" ? "none" :
    row.availability === "text" ? "raw" : row.availability ?? "not_recorded");
  const usage = row.tokenUsage;
  const tokens = usage?.totalTokens ?? [usage?.inputTokens != null && `↓${usage.inputTokens}`,
    usage?.outputTokens != null && `↑${usage.outputTokens}`].filter(Boolean).join(" ");
  return <section className="overflow-hidden rounded-lg border border-border">
    <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}
      className="flex w-full flex-col gap-2 p-3 text-left hover:bg-muted focus-visible:ring-inset [overflow-wrap:anywhere]">
      <span className="flex w-full flex-wrap items-center gap-2">
        <strong className="tabular-nums">#{ordinal}</strong>
        {row.tools[0]?.name && <span className="rounded bg-secondary px-2 py-1 font-mono text-xs text-secondary-foreground">
          {row.tools[0].name}{calls > 1 && ` +${calls - 1}`}</span>}
        <span className="ml-auto rounded-full bg-muted px-2 py-1 text-xs font-medium">{row.status}</span>
      </span>
      <span className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
        <span>{row.provider} / {row.model}</span>
        {row.latencyMs != null && <span>{row.latencyMs} ms</span>}
        {tokens !== "" && <span>{tokens} Token</span>}
        {(kind === "text" || kind === "text_and_tool_calls") && <span>{t("requestDetails.message")}</span>}
        {calls > 0 && <span>{t("requestDetails.toolCalls", { count: calls })}</span>}
        {(kind === "empty" || kind === "refusal") && <span>{t(`requestDetails.${kind}`)}</span>}
        <span>{t(`requestDetails.${reasoning}`)}</span>
      </span>
    </button>
    {open && <RequestBody scope={scope} id={row.localDispatchId} />}
  </section>;
}

export function ProviderRequestDetails({ scope, onClose }: { scope: InspectorScope; onClose: () => void }) {
  const { t } = useTranslation();
  const title = useId();
  const [rows, setRows] = useState<{ scope: Scope; row: RequestRecord }[]>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const { endpoint, chatId, projectPath, sessionId } = scope;
    void Promise.all(scope.clientTurnIds.map(async clientTurnId => {
      const segment = { endpoint, chatId, projectPath, sessionId, clientTurnId };
      return (await load(segment)).map(row => ({ scope: segment, row }));
    })).then(groups => setRows(groups.flat()), () => setFailed(true));
  }, [scope]);
  return <ModalShell open onClose={onClose} labelledBy={title} className="w-[min(44rem,calc(100vw-3rem))] bg-card">
    <header className="mb-4 flex items-center justify-between">
      <h2 id={title} className="text-lg font-semibold">{t("requestDetails.title")}</h2>
      <Button type="button" variant="ghost" size="icon" aria-label={t("requestDetails.close")} onClick={onClose}>
        <X className="h-4 w-4" />
      </Button>
    </header>
    <div className="space-y-2 text-sm">
      {failed ? t("requestDetails.unavailable") : !rows ? t("requestDetails.loading") :
        !rows.length ? t("requestDetails.not_recorded") :
        rows.map(({ scope, row }, index) =>
          <RequestRow key={row.localDispatchId} scope={scope} row={row} ordinal={index + 1} />)}
    </div>
  </ModalShell>;
}
