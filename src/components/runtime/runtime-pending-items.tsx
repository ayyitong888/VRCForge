import { ClipboardCheck, Hand, HelpCircle, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { RuntimeSection } from "./runtime-sidebar-ui";

const pendingKinds = {
  question: { icon: HelpCircle, label: "questionCard.label" },
  userAction: { icon: Hand, label: "questionCard.userAction" },
  acceptance: { icon: ClipboardCheck, label: "questionCard.visualCheckpoint.label" },
  approval: { icon: ShieldCheck, label: "workspace.pendingConfirmation" },
} as const;

export type RuntimePendingItem = {
  id: string;
  kind: keyof typeof pendingKinds;
  title: string;
  chatTitle: string;
  onOpen: () => void;
};

export function RuntimePendingItems({ items }: { items: RuntimePendingItem[] }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(true);
  return (
    <RuntimeSection title={t("workspace.runtimePendingItems")} count={items.length}
      collapsed={!open} onToggle={() => setOpen((current) => !current)} contentClassName="p-0">
      <ul className="app-scrollbar m-0 max-h-36 list-none overflow-y-auto overscroll-contain p-0" data-runtime-pending-list>
        {!items.length ? <li className="px-3 py-2.5 text-xs text-muted-foreground">{t("workspace.noRuntimePendingItems")}</li> : null}
        {items.map((item) => {
          const { icon: Icon, label } = pendingKinds[item.kind];
          return (
            <li key={item.id}>
              <button type="button" onClick={item.onOpen}
                data-vrcforge-status={item.kind !== "approval" ? "runtime-question" : undefined}
                data-runtime-pending-kind={item.kind}
                className="flex h-12 w-full items-center gap-2 px-3 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                data-app-tooltip={item.title}>
                <Icon className="h-4 w-4 shrink-0 text-primary" aria-hidden="true" />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{item.title}</span>
                  <span className="block truncate text-xs text-muted-foreground">{t(label)} · {item.chatTitle}</span>
                </span>
              </button>
            </li>
          );
        })}
      </ul>
    </RuntimeSection>
  );
}
