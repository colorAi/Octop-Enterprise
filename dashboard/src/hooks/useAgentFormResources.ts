import { useEffect, useState } from "react";
import { providerApi } from "../api/modules/provider";
import type { ModelPickerOption } from "../utils/modelOptions";

export interface AgentFormResources {
  models: ModelPickerOption[];
  modelsLoading: boolean;
}

/**
 * Load resolved models for agent create/edit drawers.
 */
export function useAgentFormResources(enabled: boolean): AgentFormResources {
  const [models, setModels] = useState<ModelPickerOption[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  useEffect(() => {
    if (!enabled) {
      setModels([]);
      return;
    }

    let cancelled = false;
    setModelsLoading(true);

    void providerApi
      .listResolvedModels()
      .then((data) => {
        if (!cancelled) setModels(data as ModelPickerOption[]);
      })
      .catch(() => {
        if (!cancelled) setModels([]);
      })
      .finally(() => {
        if (!cancelled) setModelsLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [enabled]);

  return { models, modelsLoading };
}
