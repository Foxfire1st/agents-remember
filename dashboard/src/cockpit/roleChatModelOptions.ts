import { useEffect, useMemo, useSyncExternalStore } from 'react';

import {
  applyModelOptionsToAgents,
  createModelOptionsCache,
  MODEL_OPTIONS_DEFERRED,
  modelOptionsCacheKey,
  type ModelOptions,
  type ModelOptionsReadOutcome,
  type ModelSelection,
} from '../data/paseoCatalog';
import { resolveAgentChoice } from './role-launcher/roleLauncherDisplay';
import {
  launchChoiceProblem,
  type RoleAgentChoice,
  type RoleDocumentScope,
  type RoleLaunchSelection,
  type SavedRoleCatalog,
  type RoleDefaults,
} from './roleLaunchModel';

type ModelOptionsRequest = RoleDocumentScope & ModelSelection;

async function readOptions(
  body: ModelOptionsRequest,
  signal: AbortSignal,
): Promise<ModelOptionsReadOutcome> {
  try {
    const response = await fetch('/api/role-launch/options', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    });
    const value = (await response.json()) as {
      modelOptions?: ModelOptions;
      launchInProgress?: boolean;
    };
    if (response.status === 409 && value.launchInProgress === true) return MODEL_OPTIONS_DEFERRED;
    const answer = value.modelOptions;
    return response.ok && answer?.agentId === body.agentId && answer.modelId === body.modelId
      ? answer
      : null;
  } catch {
    return null;
  }
}

interface ShownModelOptions {
  catalog: SavedRoleCatalog & { roleDefaults: RoleDefaults };
  selection: RoleLaunchSelection;
  scope: RoleDocumentScope;
  metadataGeneration?: number;
  metadataSettingsRevision?: number;
  active: boolean;
  catalogRefresh: number;
  optionsRefresh: number;
  settingsRevision?: number;
  waitForLaunch: () => void;
}

export function useShownModelOptions({
  catalog,
  selection,
  scope,
  metadataGeneration,
  metadataSettingsRevision,
  active,
  catalogRefresh,
  optionsRefresh,
  settingsRevision = 0,
  waitForLaunch,
}: ShownModelOptions) {
  const { agentId, modelId } = shownModel(catalog, selection);
  const key = modelOptionsCacheKey(agentId, modelId);
  const cache = useMemo(
    () => createModelOptionsCache(catalogRefresh, readOptions, settingsRevision),
    [catalogRefresh, settingsRevision],
  );
  const settled =
    metadataGeneration === cache.generation &&
    (metadataSettingsRevision ?? cache.settingsRevision) === cache.settingsRevision;
  const answer = useSyncExternalStore(cache.subscribe, () => cache.answer(key));
  useEffect(() => () => cache.clear(), [cache]);
  useEffect(() => {
    if (!active || !settled || !agentId || !modelId) return;
    void cache.request(key, { ...scope, agentId, modelId }, waitForLaunch);
    // An options reread can retry a request the launch lock deferred.
  }, [active, settled, agentId, modelId, key, cache, scope, optionsRefresh, waitForLaunch]);

  // Once Refresh or a settings save clears the choices, saved metadata can show the model but
  // only this generation's answer can supply its options.
  const requireCurrentOptions = settled || catalogRefresh > 0 || settingsRevision > 0;
  return presentModelOptions(catalog, {
    target: { agentId, modelId },
    requireCurrentOptions,
    answer,
    selection,
  });
}

function shownModel(
  catalog: ShownModelOptions['catalog'],
  selection: RoleLaunchSelection,
): Partial<ModelSelection> {
  const { selectedAgent, selectedModel } = resolveAgentChoice(
    catalog.agents,
    catalog.roleDefaults,
    selection,
  );
  return { agentId: selectedAgent?.id, modelId: selectedModel?.id };
}

function presentModelOptions(
  catalog: ShownModelOptions['catalog'],
  {
    target: { agentId, modelId },
    requireCurrentOptions,
    answer,
    selection,
  }: {
    target: Partial<ModelSelection>;
    requireCurrentOptions: boolean;
    answer: ModelOptions | null | undefined;
    selection: RoleLaunchSelection;
  },
) {
  const fresh = answer?.discovery?.features?.source === 'fresh';
  const { agents, roleDefaults } = catalog;
  if (!agentId || !modelId || (!requireCurrentOptions && !fresh)) {
    return { agents, roleDefaults, pending: false, fresh };
  }
  const offered = applyModelOptionsToAgents(agents, { agentId, modelId }, fresh ? answer : null);
  return {
    agents: offered,
    roleDefaults: resolveRoleDefaults(catalog, offered, selection, fresh),
    pending: answer === undefined,
    fresh,
  };
}

function resolveRoleDefaults(
  { roleDefaults, catalogDiscovery }: ShownModelOptions['catalog'],
  agents: RoleAgentChoice[],
  selection: RoleLaunchSelection,
  fresh: boolean,
): RoleDefaults {
  if (!fresh || selection.agentOverride || roleDefaults.available === false) return roleDefaults;
  const problem = launchChoiceProblem(roleDefaults, agents, {}, catalogDiscovery);
  return problem ? { ...roleDefaults, available: false } : roleDefaults;
}

export function withoutModelFeatureValues(selection: RoleLaunchSelection): RoleLaunchSelection {
  if (!selection.agentOverride?.featureValues) return selection;
  const agentOverride = { ...selection.agentOverride };
  delete agentOverride.featureValues;
  const next = { ...selection };
  if (Object.keys(agentOverride).length) next.agentOverride = agentOverride;
  else delete next.agentOverride;
  return next;
}
