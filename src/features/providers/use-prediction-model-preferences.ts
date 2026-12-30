import { useState } from "react";
import type { ProviderApiType } from "../../lib/api/types";
import { parseVertexProjectLocation } from "../../lib/vertex-account";
import {
  loadInputPredictionModels, loadInputPredictionReasoning,
  persistInputPredictionModels, persistInputPredictionReasoning,
} from "../../lib/app-preferences";

function publicEndpoint(provider: string, baseUrl: string) {
  if (!baseUrl) return "";
  try {
    const url = new URL(baseUrl);
    return url.origin + url.pathname.replace(/\/$/, "");
  } catch {
    // Vertex uses a project/location pair instead of a URL. Never persist an unparsed credential.
    return provider === "vertexai" ? parseVertexProjectLocation(baseUrl) : "";
  }
}

export function usePredictionModelPreferences(
  provider: string, savedModel: string, baseUrl: string, apiType: ProviderApiType,
) {
  const scope = JSON.stringify([provider, publicEndpoint(provider, baseUrl.trim()), apiType]);
  const [models, setModels] = useState(loadInputPredictionModels);
  const [reasoning, setReasoning] = useState(loadInputPredictionReasoning);
  const inputPredictionModel = models[scope] || "";
  const effectiveInputPredictionModel = inputPredictionModel || savedModel;
  const key = JSON.stringify([scope, effectiveInputPredictionModel]);

  return {
    inputPredictionScope: scope,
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
      if (model) next[scope] = model;
      else delete next[scope];
      setModels(next);
      persistInputPredictionModels(next);
    },
  };
}
