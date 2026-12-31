import { describe, expect, it } from 'vitest';

import type { EditableSettings } from '../../data/settingsApi';
import { applyDependentClears, buildSettingsOperations } from './draftOps';
import { cloneEditableSettings, hasEmptyInstructionOverwrite } from './model';

function baseSettings(): EditableSettings {
  return {
    roles: {
      worker: {
        harness: 'claude',
        model: 'claude-opus',
        effort: 'high',
        serviceTier: 'fast',
        featureValues: { plan_mode: true },
      },
    },
    rolesPerLevel: {},
    spawn: { harness: 'codex' },
    harnesses: { custom1: {} },
    curatorPipeline: {},
    loops: { defaults: {} },
    roleMessageLimit: null,
    landing: {},
    qualityGate: {},
  };
}

describe('settings draft path operations', () => {
  it('emits non-overlapping set/remove ops without null values', () => {
    const base = baseSettings();
    const draft = cloneEditableSettings(base);
    draft.roles.worker.harness = 'codex';
    draft.roles.worker.model = 'gpt-5';
    delete draft.roles.worker.effort;
    draft.roles.worker.stepUp = { harness: 'claude', model: 'claude-opus', afterTries: 4 };
    draft.harnesses.custom2 = {};
    delete draft.harnesses.custom1;
    draft.spawn.harness = 'claude';

    const ops = buildSettingsOperations(
      base,
      draft,
      new Set(['orchestration.roles.worker.extraArgs']),
    );
    expect(ops).toEqual([
      { op: 'set', path: ['orchestration', 'spawn', 'harness'], value: 'claude' },
      { op: 'remove', path: ['orchestration', 'harnesses', 'custom1'] },
      { op: 'set', path: ['orchestration', 'harnesses', 'custom2'], value: {} },
      { op: 'set', path: ['orchestration', 'roles', 'worker', 'harness'], value: 'codex' },
      { op: 'set', path: ['orchestration', 'roles', 'worker', 'model'], value: 'gpt-5' },
      { op: 'remove', path: ['orchestration', 'roles', 'worker', 'effort'] },
      {
        op: 'set',
        path: ['orchestration', 'roles', 'worker', 'stepUp'],
        value: { harness: 'claude', model: 'claude-opus', afterTries: 4 },
      },
      { op: 'remove', path: ['orchestration', 'roles', 'worker', 'extraArgs'] },
    ]);
    for (const op of ops) {
      if (op.op === 'set') expect(op.value).not.toBeNull();
      else expect('value' in op).toBe(false);
    }
  });

  it('syncs serviceTier and featureValues.service_tier to a single op and omits afterTries on uncounted roles', () => {
    const base = baseSettings();
    base.roles.reviewer = { featureValues: { service_tier: 'flex' } };
    const draft = cloneEditableSettings(base);
    delete draft.roles.reviewer.featureValues;
    draft.roles.reviewer.stepUp = { model: 'gpt-5', afterTries: 2 };

    const ops = buildSettingsOperations(base, draft, new Set());
    expect(ops).toContainEqual({
      op: 'remove',
      path: ['orchestration', 'roles', 'reviewer', 'featureValues', 'service_tier'],
    });
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'roles', 'reviewer', 'stepUp'],
      value: { model: 'gpt-5' },
    });
  });

  it('applies dependent clears and detects empty <overwrite> instructions', () => {
    const draft = baseSettings();
    const cleared = applyDependentClears(draft, [
      { path: 'orchestration.roles.worker.model', reason: 'not offered' },
      { path: 'orchestration.roles.worker.serviceTier', reason: 'not offered' },
      { path: 'orchestration.roles.worker.featureValues.plan_mode', reason: 'not offered' },
    ]);
    expect(cleared.roles.worker.model).toBeUndefined();
    expect(cleared.roles.worker.serviceTier).toBeUndefined();
    expect(cleared.roles.worker.featureValues).toBeUndefined();

    expect(hasEmptyInstructionOverwrite('<overwrite>')).toBe(true);
    expect(hasEmptyInstructionOverwrite('\n  <overwrite>  \n  ')).toBe(true);
    expect(hasEmptyInstructionOverwrite('<overwrite>\nKeep concise.')).toBe(false);
    expect(hasEmptyInstructionOverwrite('Plain append note')).toBe(false);
  });
});
