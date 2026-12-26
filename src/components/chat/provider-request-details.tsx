import { useState } from "react";
import { useTranslation } from "react-i18next";
import { hasTauriInternals, invokeTauriWithAbort, requestJson } from "../../lib/api/http";

type Scope = { endpoint: string; chatId: string; projectPath: string; sessionId: string; clientTurnId: string };
type RequestRecord = {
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
  availability: "text" | "summary" | "opaque" | "not_returned" | "not_recorded";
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

function RecordView({ scope, record }: { scope: Scope; record: RequestRecord }) {
  const { t } = useTranslation();
  const [detail, setDetail] = useState<RequestRecord>();
  const [failed, setFailed] = useState(false);
  const id = record.localDispatchId;
  async function read(exportSelected: boolean) {
    setFailed(false);
    try {
      const [row] = await load(scope, id, exportSelected);
      if (!row) throw new Error();
      if (!exportSelected) return setDetail(row);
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
  return <details className="my-1 rounded border border-current/15 px-3 py-2"
    onToggle={event => { if (event.currentTarget.open) void read(false); else setDetail(undefined); }}>
    <summary className="cursor-pointer break-words">
      #{record.requestOrdinal} · {record.provider} / {record.model} · {record.protocol} · {record.status} · {t(`requestDetails.${record.availability}`)}
    </summary>
    <div className="mt-2 space-y-1 break-all font-mono">
      <div>{record.turnId} / {id}</div>
      <div>{[record.agentMode, record.thinkingLevel, record.configuredModel,
        record.configuredProtocol !== record.protocol && record.configuredProtocol].filter(Boolean).join(" · ")}</div>
      <div>{[record.providerRequestId, record.permission, record.finishReason, record.reasonCode].filter(Boolean).join(" · ")}</div>
      {record.tools.map((tool, index) => <div key={index}>{[tool.name, tool.id, tool.permission].filter(Boolean).join(" · ")}</div>)}
    </div>
    {detail?.items?.map((part, index) => <div key={index} className="mt-2">
      <strong>{t(`requestDetails.${part.kind}`)}</strong>
      <pre className="mt-1 max-h-72 overflow-auto whitespace-pre-wrap break-words font-sans">{part.text}</pre>
    </div>)}
    {failed && <div role="alert">{t("requestDetails.unavailable")}</div>}
    {detail && <button type="button" className="mt-2 underline" onClick={() => void read(true)}>{t("requestDetails.export")}</button>}
  </details>;
}

export function ProviderRequestDetails(scope: Scope) {
  const { t } = useTranslation();
  const [rows, setRows] = useState<RequestRecord[]>();
  const [failed, setFailed] = useState(false);
  return <details className="my-2 text-xs text-muted-foreground" onToggle={event => {
    if (event.target !== event.currentTarget) return;
    if (!event.currentTarget.open) return setRows(undefined);
    setFailed(false);
    void load(scope).then(setRows, () => setFailed(true));
  }}>
    <summary className="cursor-pointer">{t("requestDetails.title")}</summary>
    {failed ? t("requestDetails.unavailable") : !rows ? t("requestDetails.loading") :
      !rows.length ? t("requestDetails.not_recorded") :
      rows.map(row => <RecordView key={row.localDispatchId} scope={scope} record={row} />)}
  </details>;
}
