import { useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { SettingsSearchSelection } from "../../lib/settings-search";
import { Button } from "../ui/button";
import { McpClientPanel } from "./mcp-client-panel";

const tabs = ["server", "client"] as const;

export function McpSettingsSection({ endpoint, runtimeConnected, searchSelection, children }: {
  endpoint: string;
  runtimeConnected: boolean;
  searchSelection?: SettingsSearchSelection | null;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const [manual, setManual] = useState<{ tab: typeof tabs[number]; selection?: SettingsSearchSelection | null }>();
  const tab = manual && manual.selection === searchSelection ? manual.tab
    : searchSelection?.entry.panel === "mcp-client" ? "client" : "server";
  const setTab = (tab: typeof tabs[number]) => setManual({ tab, selection: searchSelection });
  return (
    <section className="grid grid-cols-1 min-w-0 gap-5 pb-6">
      <div className="flex flex-wrap items-center gap-4">
        <h1 className="text-xl font-semibold">{t("settings.navConnectors")}</h1>
        <div role="tablist" aria-label={t("settings.navConnectors")} className="flex rounded-lg bg-muted p-1">
          {tabs.map((id) => (
            <Button key={id} type="button" size="sm" variant="ghost" role="tab" id={`mcp-${id}-tab`}
              aria-selected={tab === id} aria-controls={`mcp-${id}-panel`} tabIndex={tab === id ? 0 : -1}
              className={tab === id ? "bg-card shadow-sm hover:bg-card" : "text-muted-foreground"}
              onClick={() => setTab(id)}
              onKeyDown={(event) => {
                if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(event.key)) return;
                event.preventDefault();
                const next = event.key === "Home" ? "server" : event.key === "End" ? "client" : id === "server" ? "client" : "server";
                setTab(next);
                document.getElementById(`mcp-${next}-tab`)?.focus();
              }}>
              {t(`mcp.${id}`)}
            </Button>
          ))}
        </div>
      </div>
      <div role="tabpanel" id="mcp-server-panel" aria-labelledby="mcp-server-tab" hidden={tab !== "server"}>
        {children}
      </div>
      <div role="tabpanel" id="mcp-client-panel" aria-labelledby="mcp-client-tab" hidden={tab !== "client"} data-settings-panel="mcp-client">
        {tab === "client" && <McpClientPanel key={endpoint} endpoint={endpoint} runtimeConnected={runtimeConnected} />}
      </div>
    </section>
  );
}
