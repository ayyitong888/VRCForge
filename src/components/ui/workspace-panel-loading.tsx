import { Loader2 } from "lucide-react";
import { useTranslation } from "react-i18next";

export function WorkspacePanelLoadingFallback({ label }: { label?: string }) {
  const { t } = useTranslation();
  return (
    <div
      role="status"
      aria-live="polite"
      className="flex h-full min-h-0 flex-1 flex-col items-center justify-center gap-3 bg-workspace px-6 text-sm text-muted-foreground select-none"
    >
      <Loader2 className="h-5 w-5 animate-spin text-accent" aria-hidden="true" />
      <span>{label || t("common.loading")}</span>
    </div>
  );
}
