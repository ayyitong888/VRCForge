import { useCallback, useEffect, useRef, useState } from "react";
import { Globe, Plus, RefreshCw, Terminal, Wrench } from "lucide-react";
import { useTranslation } from "react-i18next";
import { requestMcpServers, type McpAction, type McpServer } from "../../lib/api/mcp-client";
import { ActionDialog } from "../ui/action-dialog";
import { Badge } from "../ui/badge";
import { Button } from "../ui/button";
import { Card } from "../ui/card";
import { Checkbox } from "../ui/checkbox";
import { McpImportForm, McpServerEditor } from "./mcp-server-editor";

const tones = { disabled: "muted", connecting: "info", authorizing: "info", connected: "ok", error: "danger" } as const;

function canSignIn(server: McpServer) {
  if (server.type !== "http" || !server.enabled || server.status === "authorizing" || !server.url) return false;
  if (server.headerKeys.some((key) => key.trim().toLowerCase() === "authorization")) return false;
  if (server.oauthSignedIn && server.status !== "error") return false;
  try {
    const { protocol, hostname } = new URL(server.url);
    const loopback = hostname === "localhost" || hostname === "[::1]" || /^127(\.\d+){3}$/.test(hostname);
    return protocol === "https:" || (protocol === "http:" && loopback);
  } catch {
    return false;
  }
}

function ToolList({ server, busy, onSubmit }: {
  server: McpServer;
  busy: boolean;
  onSubmit: (action: McpAction) => void;
}) {
  const { t } = useTranslation();
  const [draft, setDraft] = useState<string[] | null>(null);
  const selected = draft ?? server.readOnlyTools;
  const missing = server.readOnlyTools.filter((name) => !server.tools.some((tool) => tool.name === name));
  return (
    <details className="mt-3 text-sm">
      <summary className="cursor-pointer text-xs font-medium">{t("mcp.tools", { count: server.tools.length })}</summary>
      <p className="mt-3 text-xs leading-5 text-muted-foreground">{t("mcp.trustHint")}</p>
      {missing.length > 0 && <p className="mt-2 text-xs text-warning">{t("mcp.missing", { names: missing.join(", ") })}</p>}
      {server.tools.map(({ name, description }) => (
        <label key={name} className="mt-3 flex cursor-pointer items-start gap-2">
          <Checkbox className="mt-0.5" aria-label={t("mcp.trust", { name })} disabled={busy}
            checked={selected.includes(name)} onCheckedChange={(checked) =>
              setDraft(checked ? [...selected, name] : selected.filter((item) => item !== name))} />
          <span className="grid min-w-0 gap-1">
            <span className="font-medium">{name}</span>
            {description && <span className="whitespace-pre-wrap text-xs leading-5 text-muted-foreground">{description}</span>}
          </span>
        </label>
      ))}
      {(server.tools.length > 0 || missing.length > 0) && (
        <Button type="button" className="mt-3" size="sm" disabled={busy || (!draft && !missing.length)}
          onClick={() => onSubmit({ action: "trust", name: server.name,
            readOnlyTools: server.tools.filter((tool) => selected.includes(tool.name)).map((tool) => tool.name) })}>
          {t("mcp.saveTrust")}
        </Button>
      )}
    </details>
  );
}

type Editor = "add" | "import" | McpServer;

export function McpClientPanel({ endpoint, runtimeConnected }: { endpoint: string; runtimeConnected: boolean }) {
  const { t } = useTranslation();
  const [servers, setServers] = useState<McpServer[]>();
  const [editor, setEditor] = useState<Editor | null>(null);
  const [remove, setRemove] = useState<string>();
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const pending = useRef<AbortController>();

  const request = useCallback(async (action?: McpAction, poll = false) => {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    if (!poll) {
      setBusy(true);
      setError("");
    }
    try {
      const result = await requestMcpServers(endpoint, action, controller.signal);
      if (controller.signal.aborted) return;
      setServers(result.servers);
      if (action) setEditor(null);
    } catch (cause) {
      if (!controller.signal.aborted) setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      if (!controller.signal.aborted) setBusy(false);
    }
  }, [endpoint]);

  useEffect(() => {
    if (runtimeConnected) void request();
    return () => pending.current?.abort();
  }, [request, runtimeConnected]);

  useEffect(() => {
    if (!runtimeConnected || busy || error || !servers?.some((server) => server.status === "connecting" || server.status === "authorizing")) return;
    const timer = window.setTimeout(() => void request(undefined, true), 1000);
    return () => window.clearTimeout(timer);
  }, [runtimeConnected, busy, error, servers, request]);

  const open = (next: Editor | null) => {
    setError("");
    setEditor(next);
  };
  const form = { servers: servers ?? [], busy, error, onSubmit: request, onCancel: () => open(null) };
  return (
    <Card className="min-w-0 p-5 [overflow-wrap:anywhere]">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="flex items-center gap-2 text-xl font-semibold">
          <Wrench size={16} className="shrink-0 text-primary" />{t("mcp.title")}
        </h2>
        {runtimeConnected && !editor && (
          <div className="flex flex-wrap gap-2">
            <Button variant="ghost" size="icon-sm" aria-label={t("common.refresh")} title={t("common.refresh")} disabled={busy}
              onClick={() => void request()}><RefreshCw size={15} /></Button>
            <Button variant="outline" size="sm" disabled={!servers || busy} onClick={() => open("import")}>{t("mcp.import")}</Button>
            <Button size="sm" disabled={!servers || busy} onClick={() => open("add")}><Plus size={15} />{t("mcp.add")}</Button>
          </div>
        )}
      </div>
      <p className="mt-3 text-sm leading-6 text-muted-foreground">{t("mcp.hint")}</p>
      <p className="mb-4 mt-1 text-xs leading-5 text-muted-foreground">{t("mcp.permissions")}</p>
      {!runtimeConnected ? <p role="status" className="text-sm">{t("common.unavailable")}</p>
        : editor === "import" ? <McpImportForm {...form} />
        : editor ? <McpServerEditor {...form} server={editor === "add" ? undefined : editor} />
        : (
          <>
            {error && <p role="alert" className="mb-3 text-sm text-destructive">{error}</p>}
            {!servers && busy && <p role="status" className="text-sm">{t("common.loading")}</p>}
            {servers?.length === 0 && <p className="border-t border-border pt-4 text-sm">{t("mcp.empty")}</p>}
            {servers?.map((server) => {
              const { name, type, enabled, status, capabilities, oauthSignedIn } = server;
              const login = canSignIn(server);
              const logout = type === "http" && oauthSignedIn && status !== "authorizing";
              const Icon = type === "stdio" ? Terminal : Globe;
              return (
                <section key={name} aria-label={name} className="border-t border-border py-4 last:pb-0">
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex min-w-0 flex-wrap items-center gap-2">
                      <Icon size={16} className="text-muted-foreground" />
                      <h3 className="text-sm font-semibold">{name}</h3>
                      <span className="text-xs text-muted-foreground">{type === "http" ? "HTTP" : "stdio"}</span>
                      <Badge role="status" className="h-6 px-2" tone={tones[status]}>{t(`mcp.${status}`)}</Badge>
                    </div>
                    <div className="flex flex-wrap gap-1">
                      {enabled && status === "error" && (
                        <Button size="sm" variant="outline" disabled={busy} onClick={() => void request({ action: "retry", name })}>{t("mcp.retry")}</Button>
                      )}
                      <Button size="sm" variant={enabled ? "outline" : "secondary"} disabled={busy}
                        onClick={() => void request({ action: enabled ? "disable" : "enable", name })}>
                        {t(status === "authorizing" ? "mcp.cancelLogin" : enabled ? "mcp.disable" : "mcp.enable")}
                      </Button>
                      <Button size="sm" variant="ghost" disabled={busy} onClick={() => open(server)}>{t("mcp.edit")}</Button>
                      <Button size="sm" variant="ghost" disabled={busy} className="text-destructive" onClick={() => setRemove(name)}>{t("mcp.remove")}</Button>
                    </div>
                  </div>
                  <p className="mt-1 whitespace-pre-wrap text-xs leading-5 text-muted-foreground">
                    {type === "stdio" ? [server.command, ...(server.args ?? [])].join(" ") : server.url}
                  </p>
                  {server.error && <p className="mt-2 text-sm text-destructive">{server.error}</p>}
                  {(login || logout) && (
                    <div className="mt-2 flex flex-wrap items-center gap-2">
                      {login && (
                        <Button size="sm" variant="outline" disabled={busy} onClick={() => void request({ action: "login", name })}>
                          {t(oauthSignedIn ? "mcp.loginAgain" : "mcp.login")}
                        </Button>
                      )}
                      {logout && (
                        <>
                          <Button size="sm" variant="outline" disabled={busy} onClick={() => void request({ action: "logout", name })}>
                            {t("mcp.logout")}
                          </Button>
                          <span className="text-xs text-muted-foreground">{t("mcp.logoutHint")}</span>
                        </>
                      )}
                    </div>
                  )}
                  {capabilities?.includes("resources") && <p className="mt-2 text-xs text-muted-foreground">{t("mcp.resources")}</p>}
                  {capabilities?.includes("prompts") && <p className="mt-2 text-xs text-muted-foreground">{t("mcp.prompts")}</p>}
                  {(status === "connected" || server.readOnlyTools.length > 0) && (
                    <ToolList key={JSON.stringify(server.readOnlyTools)} server={server} busy={busy} onSubmit={request} />
                  )}
                </section>
              );
            })}
            {remove && <ActionDialog onClose={() => setRemove(undefined)} action={{
              title: t("mcp.removeTitle", { name: remove }), confirmLabel: t("mcp.remove"), destructive: true,
              onConfirm: () => void request({ action: "remove", name: remove }),
            }} />}
          </>
        )}
    </Card>
  );
}
