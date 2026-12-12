import { Card } from "../ui/card";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { SUPPORTED_LOCALES } from "../../i18n";
import { loadStartupAnimationEnabled, persistStartupAnimationEnabled } from "../../lib/app-preferences";
import { cn } from "../../lib/utils";
import { Switch } from "../ui/switch";
import { ThemeCustomizationPanel } from "./theme-customization-panel";
import type { ThemeCustomization } from "../../lib/theme-customization";

type Props = {
  currentLanguage: string;
  themeCustomization: ThemeCustomization;
  themeBackgroundError?: string;
  onLocaleChange: (code: string) => void;
  onThemeCustomizationChange: (next: Partial<ThemeCustomization>) => void;
  onResetThemeCustomization: () => void;
};

export function GeneralSettingsSection({
  currentLanguage,
  themeCustomization,
  themeBackgroundError = "",
  onLocaleChange,
  onThemeCustomizationChange,
  onResetThemeCustomization,
}: Props) {
  const { t } = useTranslation();
  const [startupAnimationEnabled, setStartupAnimationEnabled] = useState(loadStartupAnimationEnabled);
  return (
    <>
      <h1 className="text-xl font-semibold text-foreground">{t("settings.navGeneral")}</h1>

      <Card as="section" className="mt-6 p-4" data-settings-panel="startup-animation">
        <label className="flex items-center justify-between gap-5">
          <span className="min-w-0">
            <span id="settings-startup-animation-label" className="block text-sm font-medium">
              {t("settings.startupAnimation")}
            </span>
            <span id="settings-startup-animation-description" className="mt-1 block text-xs text-muted-foreground">
              {t("settings.startupAnimationDesc")}
            </span>
          </span>
          <Switch
            aria-labelledby="settings-startup-animation-label"
            aria-describedby="settings-startup-animation-description"
            checked={startupAnimationEnabled}
            onChange={(event) => {
              const enabled = event.currentTarget.checked;
              setStartupAnimationEnabled(enabled);
              persistStartupAnimationEnabled(enabled);
            }}
          />
        </label>
      </Card>

      <section className="mt-6" data-settings-panel="appearance">
        <ThemeCustomizationPanel
          value={themeCustomization}
          backgroundError={themeBackgroundError}
          onChange={onThemeCustomizationChange}
          onReset={onResetThemeCustomization}
        />
      </section>

      <section className="mt-6" data-settings-panel="language">
        <h2 className="text-base font-semibold">{t("settings.language")}</h2>
        <Card className="mt-3 p-4">
          <p className="text-sm text-muted-foreground">{t("settings.languageDesc")}</p>
          <div className="mt-4 flex flex-wrap gap-2">
            {SUPPORTED_LOCALES.map((loc) => (
              <button
                key={loc.code}
                type="button"
                aria-pressed={currentLanguage === loc.code}
                onClick={() => onLocaleChange(loc.code)}
                className={cn(
                  "rounded-md border px-3 py-1.5 text-sm font-medium transition-colors",
                  currentLanguage === loc.code
                    ? "border-primary bg-primary/10 text-primary"
                    : "border-border bg-card text-foreground hover:bg-accent",
                )}
              >
                {loc.label}
              </button>
            ))}
          </div>
        </Card>
      </section>

    </>
  );
}
