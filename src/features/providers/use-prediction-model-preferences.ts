import { useState } from "react";
import {
  loadInputPredictionModels, loadInputPredictionReasoning,
  persistInputPredictionModels, persistInputPredictionReasoning,
} from "../../lib/app-preferences";

export function usePredictionModelPreferences(provider: string, savedModel: string) {
  const [models, setModels] = useState(loadInputPredictionModels);
  const [reasoning, setReasoning] = useState(loadInputPredictionReasoning);
  const inputPredictionModel = models[provider] || "";
  const effectiveInputPredictionModel = inputPredictionModel || savedModel;
  const key = JSON.stringify([provider, effectiveInputPredictionModel]);

  return {
    inputPredictionModel,
    effectiveInputPredictionModel,
    inputPredictionReasoningEffort: reasoning[key] || "",
    onInputPredictionReasoningChange(effort: string) {
      const next = { ...reasoning };
      if (effort) next[key] = effort;
      else delete next[key];
      setReasoning(next);
      persistInputPredictionReasoning(next);
    },
    onSaveInputPredictionModel(model: string) {
      const next = { ...models };
      if (model) next[provider] = model;
      else delete next[provider];
      setModels(next);
      persistInputPredictionModels(next);
    },
  };
}
