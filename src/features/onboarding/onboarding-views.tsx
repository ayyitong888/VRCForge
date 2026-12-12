import { lazy, type ComponentProps } from "react";
import i18n, { setLocale, type LocaleCode } from "../../i18n";
import type { SettingsSection } from "../../lib/app-view";

const OnboardingOverlay = lazy(() =>
  import("../../components/onboarding/onboarding-overlay").then((module) => ({ default: module.OnboardingOverlay })),
);
const ExternalSetupTour = lazy(() =>
  import("../../components/onboarding/external-setup-tour").then((module) => ({ default: module.ExternalSetupTour })),
);
const ProviderSetupTour = lazy(() =>
  import("../../components/onboarding/provider-setup-tour").then((module) => ({ default: module.ProviderSetupTour })),
);
const OnboardingLanguageGate = lazy(() =>
  import("../../components/onboarding/onboarding-language-gate").then((module) => ({ default: module.OnboardingLanguageGate })),
);

type DialogProps = Omit<ComponentProps<typeof OnboardingOverlay>, "open" | "currentLanguage" | "onLocaleChange"> & {
  languageOpen: boolean;
  checklistOpen: boolean;
  onContinue: (locale: LocaleCode) => void;
};

export function OnboardingDialogs({ languageOpen, checklistOpen, onContinue, ...checklist }: DialogProps) {
  if (languageOpen) {
    return <OnboardingLanguageGate open currentLanguage={i18n.language} onContinue={onContinue} onSkip={checklist.onFinish} />;
  }
  if (!checklistOpen) return null;
  return <OnboardingOverlay open {...checklist} currentLanguage={i18n.language} onLocaleChange={setLocale} />;
}

// Mount with SettingsWorkspace in one Suspense boundary so the targets exist on first effect.
export function OnboardingSettingsTour({ guide, section, gatewayEnabled, onReturn }: {
  guide: "models" | "connectors" | null;
  section: SettingsSection;
  gatewayEnabled: boolean;
  onReturn: () => void;
}) {
  if (guide !== section) return null;
  return guide === "models"
    ? <ProviderSetupTour open onReturn={onReturn} />
    : <ExternalSetupTour open gatewayEnabled={gatewayEnabled} onReturn={onReturn} />;
}
