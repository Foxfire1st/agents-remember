import { describe, expect, it, vi } from 'vitest';

import {
  applyModelOptionsToAgents,
  createModelOptionsCache,
  CURATOR_PIPELINE_AGENT_ID,
  matchesChoice,
  matchesModelChoice,
  MODEL_OPTIONS_DEFERRED,
  modelOptionsCacheKey,
  resolveCatalogChoice,
  unavailableModelReason,
  unknownModels,
  unknownServiceTiers,
  type RoleAgentChoice,
} from './paseoCatalog';

const AGENTS: RoleAgentChoice[] = [
  {
    id: 'codex',
    label: 'Codex',
    modelsKnown: true,
    modesKnown: true,
    modes: [{ id: 'auto', label: 'Auto' }],
    models: [
      {
        id: 'gpt-5',
        label: 'GPT-5',
        isDefault: true,
        efforts: [
          { id: 'medium', label: 'Medium' },
          { id: 'high', label: 'High' },
        ],
        defaultEffort: 'medium',
      },
    ],
  },
  {
    id: CURATOR_PIPELINE_AGENT_ID,
    label: 'Guided pipeline',
    curatorOnly: true,
    models: [
      { id: 'LocalQwen', label: 'Local Qwen', isDefault: true, available: true },
      {
        id: 'CloudCodex',
        label: 'Cloud Codex',
        available: false,
        unavailableReason: 'Non-Claude host_seat harness excluded.',
      },
    ],
  },
];

describe('paseoCatalog shared pure helpers', () => {
  it('matches ordinary choices case-insensitively and curator-pipeline models case-sensitively by ID', () => {
    expect(matchesChoice({ id: 'codex', label: 'Codex' }, 'CODEX')).toBe(true);
    expect(matchesModelChoice('codex', AGENTS[0].models[0], 'gpt-5')).toBe(true);
    expect(matchesModelChoice('codex', AGENTS[0].models[0], 'GPT-5')).toBe(true);
    expect(matchesModelChoice(CURATOR_PIPELINE_AGENT_ID, AGENTS[1].models[0], 'LocalQwen')).toBe(true);
    expect(matchesModelChoice(CURATOR_PIPELINE_AGENT_ID, AGENTS[1].models[0], 'localqwen')).toBe(false);
    expect(matchesModelChoice(CURATOR_PIPELINE_AGENT_ID, AGENTS[1].models[0], 'Local Qwen')).toBe(false);
  });

  it('resolves scope-free catalog choices, unknown discovery states, and unavailable reasons', () => {
    const resolved = resolveCatalogChoice(AGENTS, { agentId: 'codex' });
    expect(resolved.agent?.id).toBe('codex');
    expect(resolved.model?.id).toBe('gpt-5');
    expect(resolved.defaultEffort?.id).toBe('medium');
    expect(resolved.modes).toEqual([{ id: 'auto', label: 'Auto' }]);

    expect(unavailableModelReason(AGENTS[1].models[0])).toBeNull();
    expect(unavailableModelReason(AGENTS[1].models[1])).toContain('Non-Claude');
    expect(unknownModels({ ...AGENTS[0], modelsKnown: false })).toBe(true);
    expect(unknownModels(AGENTS[0])).toBe(false);
    expect(unknownServiceTiers(undefined)).toBe(true);
    expect(
      unknownServiceTiers({
        ...AGENTS[0].models[0],
        discovery: { serviceTiers: { source: 'fresh', readAt: null } },
      }),
    ).toBe(false);
  });

  it('caches per-(agentId, modelId) options, supports deferred retries, and merges onto agents', async () => {
    let calls = 0;
    const deferred = vi.fn();
    const cache = createModelOptionsCache<{ agentId: string; modelId: string }>(1, async (body, signal) => {
      calls += 1;
      if (calls === 1) return MODEL_OPTIONS_DEFERRED;
      if (signal.aborted) return null;
      return {
        agentId: body.agentId,
        modelId: body.modelId,
        features: [
          {
            id: 'plan_mode',
            label: 'Plan mode',
            type: 'toggle',
            value: false,
            permissionBearing: true,
          },
        ],
        discovery: {
          features: { source: 'fresh', readAt: null },
          serviceTiers: { source: 'fresh', readAt: null },
        },
      };
    });

    const key = modelOptionsCacheKey('codex', 'gpt-5');
    await cache.request(key, { agentId: 'codex', modelId: 'gpt-5' }, deferred);
    expect(deferred).toHaveBeenCalledTimes(1);
    expect(cache.answer(key)).toBeUndefined();

    await cache.request(key, { agentId: 'codex', modelId: 'gpt-5' }, deferred);
    const answer = cache.answer(key);
    expect(answer?.features?.[0]?.id).toBe('plan_mode');

    // Second request for the same key is deduplicated.
    await cache.request(key, { agentId: 'codex', modelId: 'gpt-5' });
    expect(calls).toBe(2);

    const merged = applyModelOptionsToAgents(AGENTS, { agentId: 'codex', modelId: 'gpt-5' }, answer);
    expect(merged[0].models[0].features?.[0]?.id).toBe('plan_mode');

    cache.clear();
    expect(cache.answer(key)).toBeUndefined();
  });
});
