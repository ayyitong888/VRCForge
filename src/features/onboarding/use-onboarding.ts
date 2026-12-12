import { useEffect, useState } from "react";
import { setLocale, type LocaleCode } from "../../i18n";
import { ONBOARDING_FLAG_KEY } from "../../lib/app-preferences";
import {
  persistOnboardingLanguageGateCompletion,
  readOnboardingStoredState,
  resolveOnboardingLaunchState,
} from "./onboarding-language-gate-state";

type Phase = "closed" | "language" | "checklist" | "models" | "connectors" | "project";

type Inputs = {
  smokeMode: boolean;
  providerReadyForOnboarding: boolean;
  externalAgentVerified: boolean;
  showProjectModal: boolean;
  openSettingsSection: (section: "models" | "connectors") => void;
  openProjectPicker: () => void;
  showChat: () => void;
};

export function useOnboarding({
  smokeMode, providerReadyForOnboarding, externalAgentVerified, showProjectModal,
  openSettingsSection, openProjectPicker, showChat,
}: Inputs) {
  const [launch] = useState(() => resolveOnboardingLaunchState(readOnboardingStoredState(), smokeMode));
  const [phase, setPhase] = useState<Phase>(
    !launch.showOnboarding ? "closed" : launch.showLanguageGate ? "language" : "checklist",
  );
  const [stepIndex, setStepIndex] = useState(0);
  const guide = phase === "models" || phase === "connectors" ? phase : null;

  useEffect(() => {
    if (launch.migrateLanguageGateCompletion) persistOnboardingLanguageGateCompletion();
  }, [launch]);

  useEffect(() => {
    if (phase === "project" && !showProjectModal) setPhase("checklist");
  }, [phase, showProjectModal]);

  function returnFromSettings() {
    showChat();
    if (guide) setPhase("checklist");
  }

  useEffect(() => {
    if ((guide === "models" && providerReadyForOnboarding)
      || (guide === "connectors" && externalAgentVerified)) {
      returnFromSettings();
    }
  }, [guide, providerReadyForOnboarding, externalAgentVerified, showChat]);

  function configure(section: "models" | "connectors") {
    setPhase(section);
    openSettingsSection(section);
  }

  function finishOnboarding() {
    try {
      window.localStorage.setItem(ONBOARDING_FLAG_KEY, "true");
    } catch {
      // Keep onboarding close usable even if local storage is blocked.
    }
    setPhase("closed");
  }

  function restart() {
    try {
      window.localStorage.removeItem(ONBOARDING_FLAG_KEY);
    } catch {
      // Restart in memory when storage is blocked.
    }
    showChat();
    setStepIndex(0);
    setPhase("checklist");
  }

  async function completeOnboardingLanguageGate(locale: LocaleCode) {
    try {
      await setLocale(locale);
    } catch {
      return;
    }
    persistOnboardingLanguageGateCompletion();
    setPhase("checklist");
  }

  return {
    guide, restart, returnFromSettings,
    dialogOpen: phase === "language" || phase === "checklist",
    dialog: {
      languageOpen: phase === "language",
      checklistOpen: phase === "checklist",
      stepIndex,
      onContinue: completeOnboardingLanguageGate,
      onFinish: finishOnboarding,
      onPreviousStep: () => setStepIndex((value) => Math.max(0, value - 1)),
      onNextStep: () => setStepIndex((value) => value + 1),
      onOpenSettings: () => configure("models"),
      onOpenExternalSettings: () => configure("connectors"),
      onOpenProjectPicker: () => {
        setPhase("project");
        openProjectPicker();
      },
    },
  };
}
