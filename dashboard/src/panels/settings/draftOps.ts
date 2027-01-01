import type {
  CuratorProfileSettings,
  DependentClear,
  EditableSettings,
  RoleRowSettings,
  RoleStepUpSettings,
  SettingsPatchOperation,
} from '../../data/settingsApi';
import { cleanCuratorProfile, fieldsForProfileKind } from './curatorPipelineModel';
import { cloneEditableSettings, effectiveServiceTier, roleMetaFor } from './model';

const SCALAR_ROLE_FIELDS = ['harness', 'model', 'effort', 'mode', 'notes'] as const;
const CLEARABLE_SCALARS: ReadonlySet<string> = new Set(SCALAR_ROLE_FIELDS);

function pushScalarDiff(
  ops: SettingsPatchOperation[],
  path: string[],
  baseVal: string | number | undefined,
  draftVal: string | number | undefined,
): void {
  if (baseVal === draftVal) return;
  if (draftVal === undefined || draftVal === '') {
    if (baseVal !== undefined) ops.push({ op: 'remove', path });
    return;
  }
  ops.push({ op: 'set', path, value: draftVal });
}

function pushServiceTierDiff(
  ops: SettingsPatchOperation[],
  prefix: string[],
  baseRow: RoleRowSettings | RoleStepUpSettings | undefined,
  draftRow: RoleRowSettings | RoleStepUpSettings | undefined,
): void {
  const baseTier = effectiveServiceTier(baseRow);
  const draftTier = effectiveServiceTier(draftRow);
  if (baseTier === draftTier) return;
  if (draftTier !== undefined) {
    ops.push({ op: 'set', path: [...prefix, 'serviceTier'], value: draftTier });
    return;
  }
  if (baseRow?.serviceTier !== undefined) {
    ops.push({ op: 'remove', path: [...prefix, 'serviceTier'] });
  } else if (baseRow?.featureValues?.service_tier !== undefined) {
    ops.push({ op: 'remove', path: [...prefix, 'featureValues', 'service_tier'] });
  }
}

function pushFeatureValuesDiff(
  ops: SettingsPatchOperation[],
  prefix: string[],
  baseFeatures: Record<string, boolean | string> | undefined,
  draftFeatures: Record<string, boolean | string> | undefined,
): void {
  const keys = new Set([...Object.keys(baseFeatures ?? {}), ...Object.keys(draftFeatures ?? {})]);
  for (const key of [...keys].sort()) {
    if (key === 'service_tier') continue;
    const baseVal = baseFeatures?.[key];
    const draftVal = draftFeatures?.[key];
    if (baseVal === draftVal) continue;
    if (draftVal === undefined) ops.push({ op: 'remove', path: [...prefix, 'featureValues', key] });
    else ops.push({ op: 'set', path: [...prefix, 'featureValues', key], value: draftVal });
  }
}

function cleanStepUpObject(stepUp: RoleStepUpSettings, roleId: string): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const field of SCALAR_ROLE_FIELDS) {
    if (stepUp[field]) out[field] = stepUp[field];
  }
  const tier = effectiveServiceTier(stepUp);
  if (tier) out.serviceTier = tier;
  if (stepUp.featureValues) {
    const entries = Object.entries(stepUp.featureValues).filter(([k]) => k !== 'service_tier');
    if (entries.length) out.featureValues = Object.fromEntries(entries);
  }
  if (roleMetaFor(roleId).supportsAfterTries && stepUp.afterTries !== undefined) {
    out.afterTries = stepUp.afterTries;
  }
  return out;
}

function diffExistingStepUp(
  ops: SettingsPatchOperation[],
  stepPath: string[],
  roleId: string,
  baseStep: RoleStepUpSettings,
  draftStep: RoleStepUpSettings,
): void {
  for (const field of SCALAR_ROLE_FIELDS) {
    pushScalarDiff(ops, [...stepPath, field], baseStep[field], draftStep[field]);
  }
  pushServiceTierDiff(ops, stepPath, baseStep, draftStep);
  pushFeatureValuesDiff(ops, stepPath, baseStep.featureValues, draftStep.featureValues);
  if (roleMetaFor(roleId).supportsAfterTries) {
    pushScalarDiff(ops, [...stepPath, 'afterTries'], baseStep.afterTries, draftStep.afterTries);
  }
}

function pushStepUpDiff(
  ops: SettingsPatchOperation[],
  prefix: string[],
  roleId: string,
  baseStep: RoleStepUpSettings | undefined,
  draftStep: RoleStepUpSettings | undefined,
): void {
  const stepPath = [...prefix, 'stepUp'];
  if (!baseStep && !draftStep) return;
  if (!baseStep && draftStep) {
    ops.push({ op: 'set', path: stepPath, value: cleanStepUpObject(draftStep, roleId) });
    return;
  }
  if (baseStep && !draftStep) {
    ops.push({ op: 'remove', path: stepPath });
    return;
  }
  if (baseStep && draftStep) diffExistingStepUp(ops, stepPath, roleId, baseStep, draftStep);
}

function diffRoleRow(
  ops: SettingsPatchOperation[],
  prefix: string[],
  roleId: string,
  baseRow: RoleRowSettings | undefined,
  draftRow: RoleRowSettings | undefined,
): void {
  for (const field of SCALAR_ROLE_FIELDS) {
    pushScalarDiff(ops, [...prefix, field], baseRow?.[field], draftRow?.[field]);
  }
  pushServiceTierDiff(ops, prefix, baseRow, draftRow);
  pushFeatureValuesDiff(ops, prefix, baseRow?.featureValues, draftRow?.featureValues);
  if (roleMetaFor(roleId).supportsStepUp) {
    pushStepUpDiff(ops, prefix, roleId, baseRow?.stepUp, draftRow?.stepUp);
  }
}

function diffHarnesses(
  ops: SettingsPatchOperation[],
  base: Record<string, Record<string, never>>,
  draft: Record<string, Record<string, never>>,
): void {
  const ids = new Set([...Object.keys(base), ...Object.keys(draft)]);
  for (const id of [...ids].sort()) {
    const inBase = id in base;
    const inDraft = id in draft;
    if (!inBase && inDraft) ops.push({ op: 'set', path: ['orchestration', 'harnesses', id], value: {} });
    else if (inBase && !inDraft) ops.push({ op: 'remove', path: ['orchestration', 'harnesses', id] });
  }
}

function diffRolesPerLevel(
  ops: SettingsPatchOperation[],
  base: EditableSettings['rolesPerLevel'],
  draft: EditableSettings['rolesPerLevel'],
): void {
  const levels = new Set([...Object.keys(base), ...Object.keys(draft)]);
  for (const level of [...levels].sort()) {
    const baseLevel = base[level] ?? {};
    const draftLevel = draft[level] ?? {};
    const roles = new Set([...Object.keys(baseLevel), ...Object.keys(draftLevel)]);
    for (const role of [...roles].sort()) {
      diffRoleRow(
        ops,
        ['orchestration', 'rolesPerLevel', level, role],
        role,
        baseLevel[role],
        draftLevel[role],
      );
    }
  }
}

function pushBooleanDiff(
  ops: SettingsPatchOperation[],
  path: string[],
  baseVal: boolean | undefined,
  draftVal: boolean | undefined,
): void {
  if (baseVal === draftVal) return;
  if (draftVal === undefined) {
    if (baseVal !== undefined) ops.push({ op: 'remove', path });
    return;
  }
  ops.push({ op: 'set', path, value: draftVal });
}

function stableJson(value: unknown): string {
  if (value === null || typeof value !== 'object') return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(stableJson).join(',')}]`;
  const entries = Object.entries(value as Record<string, unknown>)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([k, v]) => `${JSON.stringify(k)}:${stableJson(v)}`);
  return `{${entries.join(',')}}`;
}

function diffSameKindCuratorProfile(
  ops: SettingsPatchOperation[],
  path: string[],
  baseProfile: CuratorProfileSettings,
  draftProfile: CuratorProfileSettings,
): void {
  const cleanBase = cleanCuratorProfile(baseProfile);
  const cleanDraft = cleanCuratorProfile(draftProfile);
  for (const field of fieldsForProfileKind(draftProfile.kind)) {
    if (field === 'kind') continue;
    const baseVal = cleanBase[field];
    const draftVal = cleanDraft[field];
    if (stableJson(baseVal) === stableJson(draftVal)) continue;
    if (draftVal === undefined) ops.push({ op: 'remove', path: [...path, field] });
    else ops.push({ op: 'set', path: [...path, field], value: draftVal });
  }
}

function diffSingleCuratorProfile(
  ops: SettingsPatchOperation[],
  profileId: string,
  baseProfile: CuratorProfileSettings | undefined,
  draftProfile: CuratorProfileSettings | undefined,
): void {
  const path = ['orchestration', 'curatorPipeline', 'profiles', profileId];
  if (!baseProfile && draftProfile) {
    ops.push({ op: 'set', path, value: cleanCuratorProfile(draftProfile) });
    return;
  }
  if (baseProfile && !draftProfile) {
    ops.push({ op: 'remove', path });
    return;
  }
  if (!baseProfile || !draftProfile) return;
  if (baseProfile.kind !== draftProfile.kind) {
    ops.push({ op: 'set', path, value: cleanCuratorProfile(draftProfile) });
    return;
  }
  diffSameKindCuratorProfile(ops, path, baseProfile, draftProfile);
}

function diffCuratorPipeline(
  ops: SettingsPatchOperation[],
  base: EditableSettings['curatorPipeline'],
  draft: EditableSettings['curatorPipeline'],
): void {
  pushScalarDiff(
    ops,
    ['orchestration', 'curatorPipeline', 'defaultProfile'],
    base.defaultProfile,
    draft.defaultProfile,
  );
  const baseProfiles = base.profiles ?? {};
  const draftProfiles = draft.profiles ?? {};
  const ids = new Set([...Object.keys(baseProfiles), ...Object.keys(draftProfiles)]);
  for (const id of [...ids].sort()) {
    diffSingleCuratorProfile(ops, id, baseProfiles[id], draftProfiles[id]);
  }
}

function diffWorkflowAndQualityGate(
  ops: SettingsPatchOperation[],
  base: EditableSettings,
  draft: EditableSettings,
): void {
  pushScalarDiff(
    ops,
    ['orchestration', 'loops', 'defaults', 'maxRounds'],
    base.loops.defaults?.maxRounds,
    draft.loops.defaults?.maxRounds,
  );
  pushScalarDiff(
    ops,
    ['orchestration', 'roleMessageLimit'],
    base.roleMessageLimit ?? undefined,
    draft.roleMessageLimit ?? undefined,
  );
  pushScalarDiff(
    ops,
    ['orchestration', 'landing', 'commitCheckTimeoutSeconds'],
    base.landing.commitCheckTimeoutSeconds,
    draft.landing.commitCheckTimeoutSeconds,
  );
  pushBooleanDiff(
    ops,
    ['orchestration', 'qualityGate', 'masterFullCheck'],
    base.qualityGate.masterFullCheck,
    draft.qualityGate.masterFullCheck,
  );
  pushScalarDiff(
    ops,
    ['orchestration', 'qualityGate', 'memoryCapBytes'],
    base.qualityGate.memoryCapBytes,
    draft.qualityGate.memoryCapBytes,
  );
}

/**
 * Compute minimal, strictly non-overlapping typed path operations between `base` and `draft`.
 */
export function buildSettingsOperations(
  base: EditableSettings,
  draft: EditableSettings,
  removedExtraArgs: ReadonlySet<string>,
): SettingsPatchOperation[] {
  const ops: SettingsPatchOperation[] = [];
  pushScalarDiff(ops, ['orchestration', 'spawn', 'harness'], base.spawn.harness, draft.spawn.harness);
  diffHarnesses(ops, base.harnesses, draft.harnesses);

  const flatRoles = new Set([...Object.keys(base.roles), ...Object.keys(draft.roles)]);
  for (const role of [...flatRoles].sort()) {
    diffRoleRow(ops, ['orchestration', 'roles', role], role, base.roles[role], draft.roles[role]);
  }
  diffRolesPerLevel(ops, base.rolesPerLevel, draft.rolesPerLevel);
  diffCuratorPipeline(ops, base.curatorPipeline, draft.curatorPipeline);
  diffWorkflowAndQualityGate(ops, base, draft);

  for (const dotted of [...removedExtraArgs].sort()) {
    const segments = dotted.split('.');
    if (segments.length >= 4 && segments[segments.length - 1] === 'extraArgs') {
      ops.push({ op: 'remove', path: segments });
    }
  }
  return ops;
}

function deleteFeatureKey(row: RoleRowSettings | RoleStepUpSettings, key: string): void {
  if (!row.featureValues || !(key in row.featureValues)) return;
  delete row.featureValues[key];
  if (Object.keys(row.featureValues).length === 0) delete row.featureValues;
}

function clearFieldOnRow(row: RoleRowSettings | RoleStepUpSettings, tail: string[]): void {
  const field = tail[0];
  if (field === 'featureValues' && tail[1]) {
    deleteFeatureKey(row, tail[1]);
    return;
  }
  if (field === 'serviceTier') {
    delete row.serviceTier;
    deleteFeatureKey(row, 'service_tier');
    return;
  }
  if (CLEARABLE_SCALARS.has(field)) {
    delete row[field as (typeof SCALAR_ROLE_FIELDS)[number]];
  }
}

function resolvePathTarget(
  draft: EditableSettings,
  parts: string[],
): { row: RoleRowSettings | undefined; tail: string[] } {
  if (parts[1] === 'roles' && parts.length >= 4) {
    return { row: draft.roles[parts[2]], tail: parts.slice(3) };
  }
  if (parts[1] === 'rolesPerLevel' && parts.length >= 5) {
    return { row: draft.rolesPerLevel[parts[2]]?.[parts[3]], tail: parts.slice(4) };
  }
  return { row: undefined, tail: [] };
}

function clearOnePath(draft: EditableSettings, dottedPath: string): void {
  const parts = dottedPath.split('.');
  if (parts[0] !== 'orchestration') return;
  const { row, tail } = resolvePathTarget(draft, parts);
  if (!row || tail.length === 0) return;
  if (tail[0] === 'stepUp' && row.stepUp) clearFieldOnRow(row.stepUp, tail.slice(1));
  else clearFieldOnRow(row, tail);
}

export function applyDependentClears(
  draft: EditableSettings,
  clears: readonly DependentClear[],
): EditableSettings {
  const next = cloneEditableSettings(draft);
  for (const item of clears) clearOnePath(next, item.path);
  return next;
}
