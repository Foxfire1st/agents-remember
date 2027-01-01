/**
 * Pure shared dynamic Paseo catalog types, matchers, scope-free choice resolution,
 * and per-(agentId, modelId) selected-model options cache helpers.
 * Strictly zero data -> cockpit imports.
 */

export const CURATOR_PIPELINE_AGENT_ID = 'curator-pipeline';

export interface RoleEffortChoice {
  id: string;
  label: string;
}

export interface CatalogDiscoveryState {
  source: 'fresh' | 'saved' | 'cold' | 'unknown';
  readAt: string | null;
  error?: string;
  warning?: string;
}

export interface RoleFeatureChoice {
  id: string;
  label: string;
  type: 'toggle' | 'select' | 'choice';
  value?: boolean | string | null;
  options?: RoleEffortChoice[];
  permissionBearing: boolean;
}

export interface RoleModelChoice {
  discovery?: {
    efforts?: CatalogDiscoveryState;
    features?: CatalogDiscoveryState;
    serviceTiers?: CatalogDiscoveryState;
  };
  id: string;
  label: string;
  efforts?: RoleEffortChoice[];
  defaultEffort?: string;
  isDefault?: boolean;
  serviceTiers?: RoleEffortChoice[];
  serviceTierError?: string;
  features?: RoleFeatureChoice[];
  available?: boolean;
  unavailableReason?: string;
}

export const EMPTY_ROLE_MODELS: RoleModelChoice[] = [];
export const EMPTY_ROLE_EFFORTS: RoleEffortChoice[] = [];

export interface RoleModeChoice {
  id: string;
  label: string;
  description?: string;
}

export interface RoleAgentChoice {
  discovery?: {
    models?: CatalogDiscoveryState;
    modes?: CatalogDiscoveryState;
    acceptsToolServers?: CatalogDiscoveryState;
  };
  modelsKnown?: boolean;
  modesKnown?: boolean;
  acceptsToolServers?: boolean;
  curatorOnly?: boolean;
  id: string;
  label: string;
  models: RoleModelChoice[];
  /** Set when the host could not list this agent's models; the agent stays selectable. */
  listingError?: string;
  modes?: RoleModeChoice[];
  /** The mode the host itself starts this agent's sessions in, when it names one. */
  defaultModeId?: string | null;
}

export interface SavedRoleCatalog {
  agents: RoleAgentChoice[];
  catalogDiscovery?: CatalogDiscoveryState;
  catalogOrigin?: string;
}

export interface ModelSelection {
  agentId: string;
  modelId: string;
}

export interface ModelOptions extends ModelSelection {
  features?: RoleModelChoice['features'];
  serviceTiers?: RoleModelChoice['serviceTiers'];
  discovery?: Pick<NonNullable<RoleModelChoice['discovery']>, 'features' | 'serviceTiers'>;
}

export interface ResolvedCatalogChoice {
  agent: RoleAgentChoice | undefined;
  models: RoleModelChoice[];
  nativeDefaultModel: RoleModelChoice | undefined;
  model: RoleModelChoice | undefined;
  efforts: RoleEffortChoice[];
  defaultEffort: RoleEffortChoice | undefined;
  modes: RoleModeChoice[];
}

export function matchesChoice(
  choice: { id: string; label: string },
  value: string | undefined,
): boolean {
  const name = value?.toLowerCase();
  return (
    name !== undefined &&
    (choice.id.toLowerCase() === name || choice.label.toLowerCase() === name)
  );
}

/** Exact case-sensitive profile ID matching for `curator-pipeline`; fuzzy matching elsewhere. */
export function matchesModelChoice(
  agentId: string | undefined,
  choice: { id: string; label: string },
  value: string | undefined,
): boolean {
  if (agentId === CURATOR_PIPELINE_AGENT_ID) {
    return value !== undefined && choice.id === value;
  }
  return matchesChoice(choice, value);
}

export function unknownModels(agent: RoleAgentChoice): boolean {
  return agent.discovery?.models?.source === 'unknown' || agent.modelsKnown === false;
}

export function unknownServiceTiers(model: RoleModelChoice | undefined): boolean {
  return !model || model.discovery?.serviceTiers?.source === 'unknown';
}

export function unavailableModelReason(model: RoleModelChoice | undefined): string | null {
  if (!model || model.available !== false) return null;
  return model.unavailableReason || 'Profile ' + model.id + ' is currently unavailable.';
}

/** Scope-free resolution of agent, model, efforts, and modes against a dynamic catalog. */
export function resolveCatalogChoice(
  agents: RoleAgentChoice[],
  selection: { agentId?: string; modelId?: string; effortId?: string },
): ResolvedCatalogChoice {
  const agent = agents.find((row) => matchesChoice(row, selection.agentId));
  const models = agent?.models ?? EMPTY_ROLE_MODELS;
  const nativeDefaultModel = models.find((row) => row.isDefault);
  const model = selection.modelId
    ? models.find((row) => matchesModelChoice(agent?.id, row, selection.modelId))
    : nativeDefaultModel;
  const efforts = model?.efforts ?? EMPTY_ROLE_EFFORTS;
  const effortTarget = selection.effortId ?? model?.defaultEffort;
  const defaultEffort = efforts.find((row) => matchesChoice(row, effortTarget));
  return {
    agent,
    models,
    nativeDefaultModel,
    model,
    efforts,
    defaultEffort,
    modes: agent?.modes ?? [],
  };
}

export function modelOptionsCacheKey(
  agentId: string | undefined,
  modelId: string | undefined,
): string {
  return JSON.stringify([agentId, modelId]);
}

export function applyModelOptionsToAgents(
  agents: RoleAgentChoice[],
  selection: ModelSelection,
  answer: ModelOptions | null | undefined,
): RoleAgentChoice[] {
  return agents.map((agent) =>
    agent.id === selection.agentId
      ? {
          ...agent,
          models: agent.models.map((model) =>
            model.id === selection.modelId
              ? {
                  ...model,
                  features: answer?.features,
                  serviceTiers: answer?.serviceTiers,
                  discovery: {
                    ...model.discovery,
                    features: answer?.discovery?.features ?? { source: 'unknown', readAt: null },
                    serviceTiers: answer?.discovery?.serviceTiers ?? {
                      source: 'unknown',
                      readAt: null,
                    },
                  },
                }
              : model,
          ),
        }
      : agent,
  );
}

export const MODEL_OPTIONS_DEFERRED = Symbol('model options deferred');

export type ModelOptionsReadOutcome = ModelOptions | typeof MODEL_OPTIONS_DEFERRED | null;

export interface ModelOptionsCache<TRequest> {
  generation: number;
  settingsRevision: number;
  subscribe: (listener: () => void) => () => void;
  answer: (key: string) => ModelOptions | null | undefined;
  request: (key: string, body: TRequest, onDeferred?: () => void) => Promise<void>;
  clear: () => void;
}

/**
 * Shared per-(agentId, modelId) selected-model options cache with abort-on-clear and
 * generation tagging. Used by both RoleChatsPane and SettingsPanel.
 */
export function createModelOptionsCache<TRequest>(
  generation: number,
  reader: (body: TRequest, signal: AbortSignal) => Promise<ModelOptionsReadOutcome>,
  settingsRevision = 0,
): ModelOptionsCache<TRequest> {
  const answers = new Map<string, ModelOptions | null | undefined>();
  const listeners = new Set<() => void>();
  let controller = new AbortController();
  return {
    generation,
    settingsRevision,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    answer(key: string) {
      return answers.get(key);
    },
    async request(key: string, body: TRequest, onDeferred?: () => void) {
      if (answers.has(key)) return;
      answers.set(key, undefined);
      const { signal } = controller;
      const answer = await reader(body, signal);
      if (signal.aborted) return;
      if (answer === MODEL_OPTIONS_DEFERRED) {
        answers.delete(key);
        onDeferred?.();
        return;
      }
      answers.set(key, answer);
      for (const listener of listeners) listener();
    },
    clear() {
      controller.abort();
      answers.clear();
      controller = new AbortController();
    },
  };
}
