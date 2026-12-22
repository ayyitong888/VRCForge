import { useState } from "react";
import { Plus, X } from "lucide-react";
import { useTranslation } from "react-i18next";
import type { McpAction, McpServer } from "../../lib/api/mcp-client";
import { AppSelect } from "../ui/app-select";
import { Button } from "../ui/button";
import { Checkbox } from "../ui/checkbox";
import { Input } from "../ui/input";
import { Textarea } from "../ui/textarea";

type EditorProps = {
  servers: McpServer[];
  onSubmit: (action: McpAction) => void;
  onCancel: () => void;
  error: string;
  busy: boolean;
};

function EditorActions({ busy, onCancel, error, label, blocked }: Pick<EditorProps, "busy" | "onCancel" | "error"> & { label: string; blocked?: boolean }) {
  const { t } = useTranslation();
  return (
    <>
      {error && <p role="alert" className="text-sm text-destructive [overflow-wrap:anywhere]">{error}</p>}
      <div className="flex justify-end gap-2">
        <Button type="button" variant="outline" onClick={onCancel} disabled={busy}>{t("common.cancel")}</Button>
        <Button type="submit" disabled={busy || blocked}>{label}</Button>
      </div>
    </>
  );
}

export function McpImportForm(props: EditorProps) {
  const { t } = useTranslation();
  const [text, setText] = useState("");
  const [invalid, setInvalid] = useState(false);
  return (
    <form className="grid grid-cols-1 gap-4" onSubmit={(event) => {
      event.preventDefault();
      let mcpServers;
      try {
        mcpServers = JSON.parse(text)?.mcpServers;
      } catch {
        setInvalid(true);
        return;
      }
      if (!mcpServers || typeof mcpServers !== "object" || Array.isArray(mcpServers) || !Object.keys(mcpServers).length) {
        setInvalid(true);
        return;
      }
      props.onSubmit({ action: "import", mcpServers });
    }}>
      <label className="grid grid-cols-1 gap-2 text-sm">
        <span className="font-semibold">{t("mcp.import")}</span>
        <span className="text-xs leading-5 text-muted-foreground">{t("mcp.importHint")} {t("mcp.secretHint")}</span>
        <Textarea autoFocus required rows={8} autoComplete="off" className="font-mono text-xs"
          aria-label="mcpServers JSON" placeholder={'{"mcpServers":{"example":{"command":"node","args":["server.js"]}}}'}
          value={text} onChange={(event) => { setInvalid(false); setText(event.target.value); }} />
      </label>
      <EditorActions {...props} error={invalid ? t("mcp.invalidJson") : props.error} label={t("mcp.import")} />
    </form>
  );
}

export function McpServerEditor({ server, ...props }: EditorProps & { server?: McpServer }) {
  const { t } = useTranslation();
  const [name, setName] = useState(server?.name ?? "");
  const [type, setType] = useState<"stdio" | "http">(server?.type === "http" ? "http" : "stdio");
  const [command, setCommand] = useState(server?.command ?? "");
  const [args, setArgs] = useState(server?.args ?? []);
  const [url, setUrl] = useState(server?.url ?? "");
  const [startup, setStartup] = useState(String(server?.startupTimeoutSeconds ?? ""));
  const [call, setCall] = useState(String(server?.callTimeoutSeconds ?? ""));
  const [replace, setReplace] = useState(false);
  const [pairs, setPairs] = useState<{ key: string; value: string }[]>([]);
  const stdio = type === "stdio";
  const savedKeys = server ? (server.type === "stdio" ? server.envKeys : server.headerKeys) : [];
  const changed = server && server.type !== "invalid" && (server.type !== type || (stdio
    ? command !== server.command || JSON.stringify(args) !== JSON.stringify(server.args ?? [])
    : url !== server.url));
  const duplicateName = !server && props.servers.some((item) => item.name === name);
  const keys = pairs.map(({ key }) => stdio ? key.trim() : key.trim().toLowerCase());
  const duplicateKey = new Set(keys).size !== keys.length;
  const blocked = duplicateName || duplicateKey || (!!changed && savedKeys.length > 0 && !replace);
  return (
    <form className="grid grid-cols-1 min-w-0 gap-4 text-sm" autoComplete="off" onSubmit={(event) => {
      event.preventDefault();
      if (blocked || props.busy) return;
      const values = replace || pairs.length ? Object.fromEntries(pairs.map(({ key, value }) => [key.trim(), value])) : undefined;
      const timeouts = {
        startupTimeoutSeconds: startup ? Number(startup) : server?.startupTimeoutSeconds ? null : undefined,
        callTimeoutSeconds: call ? Number(call) : server?.callTimeoutSeconds ? null : undefined,
      };
      props.onSubmit({ action: "save", name, config: stdio
        ? { type: "stdio", command, args, env: values, ...timeouts }
        : { type: "http", url, headers: values, ...timeouts } });
    }}>
      {server?.type === "invalid" && <p className="text-sm text-warning">{t("mcp.invalidReplaceHint")}</p>}
      <div className="flex flex-wrap gap-3">
        <label className="grid grid-cols-1 min-w-0 flex-[2_1_14rem] gap-1">{t("mcp.name")}
          <Input autoFocus={!server} readOnly={!!server} required maxLength={64} pattern="\S(.*\S)?" value={name}
            onChange={(event) => setName(event.target.value)} />
        </label>
        <div className="grid grid-cols-1 min-w-0 flex-[1_1_9rem] gap-1">
          <label htmlFor="mcp-transport">{t("mcp.transport")}</label>
          <AppSelect id="mcp-transport" value={type} options={[{ label: "stdio", value: "stdio" }, { label: "HTTP", value: "http" }]}
            onValueChange={(value) => { setType(value as "stdio" | "http"); setPairs([]); setReplace(false); }} />
        </div>
      </div>
      {stdio ? (
        <>
          <label className="grid grid-cols-1 gap-1">{t("mcp.command")}
            <Input autoFocus={!!server} required value={command} onChange={(event) => setCommand(event.target.value)} placeholder="node" />
          </label>
          <div className="grid grid-cols-1 gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              {t("mcp.args")}
              <Button type="button" size="xs" variant="outline" onClick={() => setArgs([...args, ""])}>
                <Plus size={14} />{t("mcp.addArg")}
              </Button>
            </div>
            {args.map((arg, i) => (
              <div key={i} className="flex items-center gap-2">
                <Input className="flex-1" size="sm" value={arg} aria-label={t("mcp.arg", { index: i + 1 })}
                  onChange={(event) => setArgs(args.map((item, j) => j === i ? event.target.value : item))} />
                <Button type="button" variant="ghost" size="icon-sm" aria-label={t("mcp.removeArg", { index: i + 1 })}
                  onClick={() => setArgs(args.filter((_, j) => j !== i))}><X size={16} /></Button>
              </div>
            ))}
          </div>
        </>
      ) : (
        <label className="grid grid-cols-1 gap-1">{t("mcp.url")}
          <Input autoFocus={!!server} required type="url" value={url} onChange={(event) => setUrl(event.target.value)} placeholder="https://example.org/mcp" />
        </label>
      )}
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label className="grid min-w-0 gap-1">{t("mcp.startupTimeout")}
          <Input type="number" min="0" step="any" value={startup} placeholder={t("mcp.defaultTimeout")}
            onChange={(event) => setStartup(event.target.value)} />
        </label>
        <label className="grid min-w-0 gap-1">{t("mcp.callTimeout")}
          <Input type="number" min="0" step="any" value={call} placeholder={t("mcp.defaultTimeout")}
            onChange={(event) => setCall(event.target.value)} />
        </label>
      </div>
      <div className="grid grid-cols-1 gap-2 border-t border-border pt-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          {t(stdio ? "mcp.env" : "mcp.headers")}
          {(!savedKeys.length || replace) && (
            <Button type="button" size="xs" variant="outline" onClick={() => setPairs([...pairs, { key: "", value: "" }])}>
              <Plus size={14} />{t(stdio ? "mcp.addEnv" : "mcp.addHeader")}
            </Button>
          )}
        </div>
        <p className="text-xs leading-5 text-muted-foreground">{t("mcp.secretHint")}</p>
        {changed && <p className="text-xs leading-5 text-warning">{t("mcp.changed")}</p>}
        {savedKeys.length > 0 && (
          <>
            <p className="text-xs [overflow-wrap:anywhere]">{t("mcp.savedKeys", { keys: savedKeys.join(", ") })}</p>
            <label className="flex items-start gap-2 text-xs leading-5">
              <Checkbox className="mt-0.5" checked={replace} onCheckedChange={(checked) => { setReplace(checked); setPairs([]); }} />
              {t("mcp.replace")}
            </label>
          </>
        )}
        {pairs.map(({ key, value }, i) => (
          <div key={i} className="flex items-center gap-2">
            <Input size="sm" className="flex-1" required pattern=".*\S.*" value={key} aria-label={t("mcp.key")} placeholder={t("mcp.key")}
              onChange={(event) => setPairs(pairs.map((pair, j) => j === i ? { ...pair, key: event.target.value } : pair))} />
            <Input size="sm" className="flex-1" type="password" autoComplete="new-password" value={value}
              aria-label={t("mcp.value")} placeholder={t("mcp.value")}
              onChange={(event) => setPairs(pairs.map((pair, j) => j === i ? { ...pair, value: event.target.value } : pair))} />
            <Button type="button" variant="ghost" size="icon-sm" aria-label={t("mcp.removePair", { index: i + 1 })}
              onClick={() => setPairs(pairs.filter((_, j) => j !== i))}><X size={16} /></Button>
          </div>
        ))}
      </div>
      <EditorActions {...props} label={t("common.save")} blocked={blocked}
        error={duplicateName ? t("mcp.duplicateName") : duplicateKey ? t("mcp.duplicateKey") : props.error} />
    </form>
  );
}
