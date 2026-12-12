import { Card } from "../ui/card";
import { useTranslation } from "react-i18next";
import { type RunningEnterAction } from "../../lib/app-preferences";
import { Switch } from "../ui/switch";
import { AppSelect } from "../ui/app-select";

type Props = {
  inputPredictionEnabled: boolean;
  onInputPredictionChange: (enabled: boolean) => void;
  runningEnterAction: RunningEnterAction;
  onRunningEnterActionChange: (action: RunningEnterAction) => void;
};

export function ChatSettingsSection({
  inputPredictionEnabled,
  onInputPredictionChange,
  runningEnterAction,
  onRunningEnterActionChange,
}: Props) {
  const { t } = useTranslation();
  return (
    <>
      <h1 className="text-xl font-semibold text-foreground">{t("settings.navChat")}</h1>
      <Card as="section" className="mt-6 space-y-5 p-4" data-settings-panel="enter">
        <label className="flex items-center justify-between gap-5">
          <span className="min-w-0">
            <span id="settings-input-prediction-label" className="block text-sm font-medium">{t("settings.inputPrediction")}</span>
            <span id="settings-input-prediction-description" className="mt-1 block text-xs text-muted-foreground">{t("settings.inputPredictionDesc")}</span>
          </span>
          <Switch
            aria-labelledby="settings-input-prediction-label" aria-describedby="settings-input-prediction-description"
            checked={inputPredictionEnabled} onChange={(event) => onInputPredictionChange(event.currentTarget.checked)} />
        </label>
        <div className="border-t border-border pt-4">
          <label className="block text-sm font-medium" htmlFor="settings-running-enter-action">
            {t("settings.runningEnterAction")}
          </label>
          <AppSelect
            id="settings-running-enter-action"
            className="mt-3 max-w-full py-2"
            value={runningEnterAction}
            onValueChange={(value) => onRunningEnterActionChange(value === "steer" ? "steer" : "queue")}
            options={[
              { value: "queue", label: t("settings.runningEnterQueue") },
              { value: "steer", label: t("settings.runningEnterSteer") },
            ]}
          />
        </div>
      </Card>

    </>
  );
}
