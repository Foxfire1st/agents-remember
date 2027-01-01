import { useEffect, useMemo, useSyncExternalStore } from 'react';

import {
  applyModelOptionsToAgents,
  createModelOptionsCache,
  MODEL_OPTIONS_DEFERRED,
  modelOptionsCacheKey,
  type ModelOptionsReadOutcome,
  type ModelSelection,
  type RoleAgentChoice,
  type RoleModelChoice,
} from '../../data/paseoCatalog';
import { fetchSettingsCatalog, SettingsApiError } from '../../data/settingsApi';

async function readSettingsModelOptions(
  selection: ModelSelection,
  signal: AbortSignal,
): Promise<ModelOptionsReadOutcome> {
  try {
    const reply = await fetchSettingsCatalog(
      { agentId: selection.agentId, modelId: selection.modelId },
      signal,
    );
    const options = reply.modelOptions;
    return options && options.agentId === selection.agentId && options.modelId === selection.modelId
      ? options
      : null;
  } catch (error) {
    if (error instanceof SettingsApiError && error.code === 'launch-in-progress') {
      return MODEL_OPTIONS_DEFERRED;
    }
    return null;
  }
}

function findTargetModel(
  agents: RoleAgentChoice[],
  agentId: string | undefined,
  modelId: string | undefined,
): RoleModelChoice | undefined {
  if (!agentId || !modelId) return undefined;
  return agents.find((row) => row.id === agentId)?.models.find((row) => row.id === modelId);
}

function optionsAlreadyFresh(model: RoleModelChoice | undefined): boolean {
  return (
    model?.discovery?.features?.source === 'fresh' &&
    model?.discovery?.serviceTiers?.source === 'fresh'
  );
}

export function useSettingsModelOptions({
  active,
  hostOnline,
  agents,
  agentId,
  modelId,
  catalogGeneration,
}: {
  active: boolean;
  hostOnline: boolean;
  agents: RoleAgentChoice[];
  agentId: string | undefined;
  modelId: string | undefined;
  catalogGeneration: number;
}): { agents: RoleAgentChoice[]; pending: boolean } {
  const key = modelOptionsCacheKey(agentId, modelId);
  const cache = useMemo(
    () => createModelOptionsCache(catalogGeneration, readSettingsModelOptions),
    [catalogGeneration],
  );
  const answer = useSyncExternalStore(cache.subscribe, () => cache.answer(key));
  useEffect(() => () => cache.clear(), [cache]);

  const targetModel = findTargetModel(agents, agentId, modelId);
  const needsFetch = Boolean(targetModel) && !optionsAlreadyFresh(targetModel);

  useEffect(() => {
    if (!active || !hostOnline || !needsFetch || !agentId || !modelId) return;
    void cache.request(key, { agentId, modelId });
  }, [active, hostOnline, needsFetch, agentId, modelId, key, cache]);

  if (!needsFetch || !agentId || !modelId) return { agents, pending: false };
  if (answer === undefined) return { agents, pending: active && hostOnline };
  return {
    agents: applyModelOptionsToAgents(agents, { agentId, modelId }, answer),
    pending: false,
  };
}
