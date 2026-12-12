import { useRef, useState } from "react";
import type { SettingsSearchEntry, SettingsSearchSelection } from "../lib/settings-search";
import type { ActiveView, SettingsSection } from "../lib/app-view";
import type { ModelSettingsPanel } from "../components/settings/settings-workspace";

type UseSettingsNavigationParams = {
  activeView: ActiveView;
  openSettings: () => Promise<void>;
};

export function useSettingsNavigation({ activeView, openSettings }: UseSettingsNavigationParams) {
  const [activeSettingsSection, setActiveSettingsSection] = useState<SettingsSection>("general");
  const [settingsSearchSelection, setSettingsSearchSelection] = useState<SettingsSearchSelection | null>(null);
  const [initialModelSettingsPanel, setInitialModelSettingsPanel] = useState<ModelSettingsPanel>();
  const searchRequestId = useRef(0);

  function openSettingsSection(section: SettingsSection = "general", modelPanel?: ModelSettingsPanel) {
    setSettingsSearchSelection(null);
    setInitialModelSettingsPanel(modelPanel);
    setActiveSettingsSection(section);
    if (activeView !== "settings") {
      void openSettings();
    }
  }

  function selectSettingsSearchResult(entry: SettingsSearchEntry) {
    openSettingsSection(entry.section);
    searchRequestId.current += 1;
    setSettingsSearchSelection({ entry, requestId: searchRequestId.current });
  }

  return {
    activeSettingsSection,
    settingsSearchSelection,
    initialModelSettingsPanel,
    openSettingsSection,
    selectSettingsSearchResult,
  };
}
