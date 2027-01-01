import { describe, expect, it } from 'vitest';

import type { EditableSettings } from '../../data/settingsApi';
import { applyDependentClears, buildSettingsOperations } from './draftOps';
import {
  computePromptBudgetReadout,
  curateCheckCommand,
  deleteProfileInDraft,
  findCuratorProfileReferences,
  formatBytesHuman,
  isValidEnvVarName,
  parseExtraBodyJson,
  renameProfileInDraft,
} from './curatorPipelineModel';
import {
  applyInstructionTextChange,
  clearRoleOverridesInDraft,
  cloneEditableSettings,
  dirtySectionsForOperations,
  hasEmptyInstructionOverwrite,
  isCautionMode,
  parseInstructionNotes,
  revertRoleInDraft,
  switchInstructionMode,
} from './model';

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

  it('diffs curatorPipeline profiles, atomic renames/deletes, and workflow/qualityGate fields without nulls', () => {
    const base = baseSettings();
    base.roles.curator = { harness: 'curator-pipeline', model: 'local' };
    base.curatorPipeline = {
      defaultProfile: 'local',
      profiles: {
        local: {
          kind: 'openai_compatible',
          baseUrl: 'http://127.0.0.1:8080/v1',
          model: 'qwen3',
          maxContext: 131_072,
          structuredOutput: 'json_schema',
        },
        legacy: {
          kind: 'host_seat',
          harness: 'claude',
          maxContext: 200_000,
          reuseSession: true,
        },
      },
    };
    const draft = cloneEditableSettings(base);
    expect(findCuratorProfileReferences(draft, 'local').map((r) => r.path)).toEqual([
      'orchestration.curatorPipeline.defaultProfile',
      'orchestration.roles.curator.model',
    ]);
    renameProfileInDraft(draft, 'local', 'local-v2', true);
    deleteProfileInDraft(draft, 'legacy', null);
    draft.loops.defaults = { maxRounds: 8 };
    draft.roleMessageLimit = 1200;
    draft.landing.commitCheckTimeoutSeconds = 1200;
    draft.qualityGate.masterFullCheck = true;
    draft.qualityGate.memoryCapBytes = 4_294_967_296;

    const ops = buildSettingsOperations(base, draft, new Set());
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'roles', 'curator', 'model'],
      value: 'local-v2',
    });
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'curatorPipeline', 'defaultProfile'],
      value: 'local-v2',
    });
    expect(ops).toContainEqual({
      op: 'remove',
      path: ['orchestration', 'curatorPipeline', 'profiles', 'local'],
    });
    expect(ops).toContainEqual({
      op: 'remove',
      path: ['orchestration', 'curatorPipeline', 'profiles', 'legacy'],
    });
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'curatorPipeline', 'profiles', 'local-v2'],
      value: {
        kind: 'openai_compatible',
        baseUrl: 'http://127.0.0.1:8080/v1',
        model: 'qwen3',
        maxContext: 131_072,
        structuredOutput: 'json_schema',
      },
    });
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'loops', 'defaults', 'maxRounds'],
      value: 8,
    });
    expect(ops).toContainEqual({
      op: 'set',
      path: ['orchestration', 'qualityGate', 'masterFullCheck'],
      value: true,
    });
    for (const op of ops) {
      if (op.op === 'set') expect(op.value).not.toBeNull();
    }
  });

  it('validates Curator Pipeline prompt budgets, env var names, extraBody JSON, shell quoting, and byte formatting', () => {
    expect(
      computePromptBudgetReadout({
        kind: 'openai_compatible',
        maxContext: 131_072,
      }),
    ).toMatchObject({ effectiveMaxTokens: 65_536, budget: 61_440, error: null });
    expect(
      computePromptBudgetReadout({
        kind: 'host_seat',
        harness: 'claude',
        maxContext: 120_000,
      }),
    ).toMatchObject({ effectiveMaxTokens: 16_384, overhead: 32_768, error: null });

    expect(isValidEnvVarName('OPENAI_API_KEY')).toBe(true);
    expect(isValidEnvVarName('sk-secret')).toBe(false);
    expect(parseExtraBodyJson('{"temperature": 0}')).toEqual({ ok: true, value: { temperature: 0 } });
    expect(parseExtraBodyJson('[]').ok).toBe(false);
    expect(curateCheckCommand("team's profile")).toBe(
      "agents-remember curate --check --profile 'team'\\''s profile'",
    );
    expect(formatBytesHuman(8_589_934_592)).toBe('8.00 GiB');
  });

  it('maps byte-safe Append/Overwrite instructions, caution modes, section dirtiness, and per-role revert/clear', () => {
    // Parse existing append & overwrite payloads without touching inline non-sentinel text.
    expect(parseInstructionNotes(undefined)).toEqual({ mode: 'append', body: '' });
    expect(parseInstructionNotes('Keep concise.')).toEqual({ mode: 'append', body: 'Keep concise.' });
    expect(parseInstructionNotes('<overwrite>\nReplace all.')).toEqual({
      mode: 'overwrite',
      body: 'Replace all.',
    });
    expect(parseInstructionNotes('  \n<overwrite>\r\nLine 1\r\nLine 2')).toEqual({
      mode: 'overwrite',
      body: 'Line 1\r\nLine 2',
    });
    expect(parseInstructionNotes('<overwrite> inline text')).toEqual({
      mode: 'append',
      body: '<overwrite> inline text',
    });

    // Clicking the already-active mode is a byte-identical no-op.
    const exotic = '\n  <overwrite>  \r\nExact body\r\n';
    expect(switchInstructionMode(exotic, 'overwrite', 'overwrite')).toBe(exotic);
    expect(switchInstructionMode('Keep concise.', 'append', 'append')).toBe('Keep concise.');

    // Switching Append <-> Overwrite round-trips cleanly and exposes empty overwrite.
    expect(switchInstructionMode('Keep concise.', 'append', 'overwrite')).toBe(
      '<overwrite>\nKeep concise.',
    );
    expect(switchInstructionMode('<overwrite>\nKeep concise.', 'overwrite', 'append')).toBe(
      'Keep concise.',
    );
    expect(switchInstructionMode(undefined, 'append', 'overwrite')).toBe('<overwrite>');
    expect(hasEmptyInstructionOverwrite(switchInstructionMode(undefined, 'append', 'overwrite'))).toBe(
      true,
    );

    // Pasting <overwrite> auto-flips to overwrite without double prefixing.
    expect(applyInstructionTextChange('append', '<overwrite>\nStrict')).toEqual({
      mode: 'overwrite',
      notes: '<overwrite>\nStrict',
    });
    expect(applyInstructionTextChange('overwrite', '<overwrite>\nStrict')).toEqual({
      mode: 'overwrite',
      notes: '<overwrite>\nStrict',
    });
    expect(applyInstructionTextChange('overwrite', '')).toEqual({
      mode: 'overwrite',
      notes: '<overwrite>',
    });

    // Caution modes & per-role revert vs clear.
    expect(isCautionMode('bypass')).toBe(true);
    expect(isCautionMode('bypassPermissions')).toBe(true);
    expect(isCautionMode('full-access')).toBe(true);
    expect(isCautionMode('auto')).toBe(false);

    const base = baseSettings();
    const draft = cloneEditableSettings(base);
    draft.roles.worker.effort = 'max';
    draft.roles.reviewer = { harness: 'codex', model: 'gpt-5' };
    draft.loops.defaults = { maxRounds: 8 };
    const ops = buildSettingsOperations(base, draft, new Set());
    expect(dirtySectionsForOperations(ops)).toEqual({
      roles: true,
      'curator-pipeline': false,
      workflow: true,
      installation: false,
    });

    revertRoleInDraft(draft, base, 'worker');
    expect(draft.roles.worker.effort).toBe('high');
    expect(draft.roles.reviewer?.model).toBe('gpt-5');

    clearRoleOverridesInDraft(draft, 'worker');
    expect(draft.roles.worker).toBeUndefined();
  });
});
