import { CURATOR_PIPELINE_AGENT_ID, type RoleAgentChoice } from '../../data/paseoCatalog';
import type {
  EditableSettings,
  PreservedExtraArgs,
  RoleRowSettings,
  RoleStepUpSettings,
  SettingsProvenance,
} from '../../data/settingsApi';

export type EffectiveRoleLevel = 'leaf' | 'master' | 'portfolio';
export type SettingsSectionId = 'roles' | 'curator-pipeline' | 'workflow' | 'installation';
export type InstructionMode = 'append' | 'overwrite';

export interface SettingsRoleMeta {
  id: string;
  label: string;
  subtitle?: string;
  effectiveLevel: EffectiveRoleLevel | null;
  supportsStepUp: boolean;
  supportsAfterTries: boolean;
  allowsCuratorPipeline: boolean;
  supportsExtraArgs: boolean;
  levelNote?: string;
}

const EXTRA_ARGS_HARNESSES: ReadonlySet<string> = new Set(['claude']);

export const SETTINGS_ROLES: readonly SettingsRoleMeta[] = [
  {
    id: 'worker',
    label: 'Worker',
    effectiveLevel: 'leaf',
    supportsStepUp: true,
    supportsAfterTries: true,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
  },
  {
    id: 'reviewer',
    label: 'Reviewer',
    effectiveLevel: 'leaf',
    supportsStepUp: true,
    supportsAfterTries: false,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
  },
  {
    id: 'curator',
    label: 'Curator',
    effectiveLevel: 'leaf',
    supportsStepUp: true,
    supportsAfterTries: true,
    allowsCuratorPipeline: true,
    supportsExtraArgs: true,
  },
  {
    id: 'manager',
    label: 'Manager',
    effectiveLevel: 'master',
    supportsStepUp: true,
    supportsAfterTries: false,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
  },
  {
    id: 'architect',
    label: 'Architect',
    effectiveLevel: 'portfolio',
    supportsStepUp: true,
    supportsAfterTries: false,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
  },
  {
    id: 'orchestrator',
    label: 'Orchestrator',
    effectiveLevel: 'portfolio',
    supportsStepUp: true,
    supportsAfterTries: false,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
  },
  {
    id: 'consolidator',
    label: 'Consolidator',
    effectiveLevel: 'leaf',
    supportsStepUp: true,
    supportsAfterTries: true,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
  },
  {
    id: 'investigator',
    label: 'Investigator',
    effectiveLevel: 'portfolio',
    supportsStepUp: true,
    supportsAfterTries: false,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
  },
  {
    id: 'bootstrap',
    label: 'Bootstrap',
    effectiveLevel: null,
    supportsStepUp: true,
    supportsAfterTries: false,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
  },
  {
    id: 'review-presenter',
    label: 'Review Presenter',
    subtitle: 'explainer',
    effectiveLevel: null,
    supportsStepUp: false,
    supportsAfterTries: false,
    allowsCuratorPipeline: false,
    supportsExtraArgs: false,
  },
  {
    id: 'consolidation-reviewer',
    label: 'Consolidation Reviewer',
    effectiveLevel: 'leaf',
    supportsStepUp: true,
    supportsAfterTries: false,
    allowsCuratorPipeline: false,
    supportsExtraArgs: true,
    levelNote:
      'Consolidation Reviewer uses the leaf level (orchestration.rolesPerLevel.leaf.consolidation-reviewer) and refines the Reviewer seat on consolidation runs.',
  },
];

export function roleMetaFor(roleId: string): SettingsRoleMeta {
  return SETTINGS_ROLES.find((role) => role.id === roleId) ?? SETTINGS_ROLES[0];
}

export function cloneEditableSettings(settings: EditableSettings): EditableSettings {
  return JSON.parse(JSON.stringify(settings)) as EditableSettings;
}

/** Exact client mirror of backend `has_empty_instruction_overwrite`. */
export function hasEmptyInstructionOverwrite(text: string | undefined): boolean {
  if (typeof text !== 'string' || !text.trim()) return false;
  const lines = text.split(/\r?\n/);
  const firstIndex = lines.findIndex((line) => line.trim().length > 0);
  if (firstIndex < 0 || lines[firstIndex].trim() !== '<overwrite>') return false;
  const remaining = [...lines.slice(0, firstIndex), ...lines.slice(firstIndex + 1)].join('\n');
  return remaining.trim().length === 0;
}

export function effectiveServiceTier(
  row: RoleRowSettings | RoleStepUpSettings | undefined,
): string | undefined {
  if (!row) return undefined;
  if (row.serviceTier) return row.serviceTier;
  const featureTier = row.featureValues?.service_tier;
  return typeof featureTier === 'string' && featureTier.trim() ? featureTier : undefined;
}

export function effectiveRoleHarness(
  draft: EditableSettings,
  roleId: string,
  level?: EffectiveRoleLevel | null,
): string | undefined {
  if (level) {
    const levelHarness = draft.rolesPerLevel[level]?.[roleId]?.harness;
    if (levelHarness) return levelHarness;
  }
  return draft.roles[roleId]?.harness || draft.spawn.harness || undefined;
}

export function roleRowHasContent(row: RoleRowSettings | undefined): boolean {
  if (!row) return false;
  return Boolean(
    row.harness ||
      row.model ||
      row.effort ||
      row.mode ||
      row.serviceTier ||
      row.notes ||
      row.stepUp ||
      (row.featureValues && Object.keys(row.featureValues).length > 0),
  );
}

export function preservedExtraArgsFor(
  preserved: PreservedExtraArgs,
  roleId: string,
  level?: EffectiveRoleLevel | null,
): string[] {
  if (level) return preserved.rolesPerLevel[level]?.[roleId] ?? [];
  return preserved.roles[roleId] ?? [];
}

function extraArgsPathFor(roleId: string, level?: EffectiveRoleLevel | null): string {
  return level
    ? `orchestration.rolesPerLevel.${level}.${roleId}.extraArgs`
    : `orchestration.roles.${roleId}.extraArgs`;
}

export interface ExtraArgsConflictCheck {
  required: boolean;
  path: string;
  targetHarness: string;
  flagNames: string[];
}

export function checkExtraArgsConflict(
  draft: EditableSettings,
  preserved: PreservedExtraArgs,
  roleId: string,
  level?: EffectiveRoleLevel | null,
): ExtraArgsConflictCheck {
  const flagNames = preservedExtraArgsFor(preserved, roleId, level);
  const path = extraArgsPathFor(roleId, level);
  if (!flagNames.length) return { required: false, path, targetHarness: '', flagNames: [] };
  const targetHarness = effectiveRoleHarness(draft, roleId, level) ?? '';
  const required = Boolean(targetHarness) && !EXTRA_ARGS_HARNESSES.has(targetHarness);
  return { required, path, targetHarness, flagNames };
}

export function harnessesForRole(
  agents: RoleAgentChoice[],
  customHarnesses: Record<string, Record<string, never>>,
  options: { allowCuratorPipeline: boolean },
): RoleAgentChoice[] {
  const offered = agents.filter(
    (agent) =>
      options.allowCuratorPipeline ||
      (agent.id !== CURATOR_PIPELINE_AGENT_ID && agent.curatorOnly !== true),
  );
  const seen = new Set(offered.map((agent) => agent.id.toLowerCase()));
  const extras: RoleAgentChoice[] = [];
  for (const id of Object.keys(customHarnesses).sort()) {
    if (id === CURATOR_PIPELINE_AGENT_ID || seen.has(id.toLowerCase())) continue;
    extras.push({ id, label: `${id} (custom)`, models: [], modelsKnown: false, modesKnown: false });
  }
  return [...offered, ...extras];
}

export function provenanceBadgeLabel(
  provenance: SettingsProvenance,
  roleId: string,
  level: EffectiveRoleLevel | null,
): string {
  const hasHost = Boolean(provenance.hostProfiles?.roles?.[roleId]);
  const repoFields = provenance.repoOverrides?.fields ?? {};
  const flatPrefix = `orchestration.roles.${roleId}.`;
  const levelPrefix = level ? `orchestration.rolesPerLevel.${level}.${roleId}.` : null;
  const hasRepo = Object.keys(repoFields).some(
    (key) => key.startsWith(flatPrefix) || (levelPrefix !== null && key.startsWith(levelPrefix)),
  );
  if (hasHost && hasRepo) return 'host + repo';
  if (hasHost) return 'host profile';
  if (hasRepo) return 'repo override';
  return 'user';
}

export function collectEmptyOverwritePaths(draft: EditableSettings): string[] {
  const paths: string[] = [];
  for (const [role, row] of Object.entries(draft.roles)) {
    if (hasEmptyInstructionOverwrite(row.notes)) paths.push(`orchestration.roles.${role}.notes`);
    if (hasEmptyInstructionOverwrite(row.stepUp?.notes)) {
      paths.push(`orchestration.roles.${role}.stepUp.notes`);
    }
  }
  for (const [level, roles] of Object.entries(draft.rolesPerLevel)) {
    for (const [role, row] of Object.entries(roles)) {
      if (hasEmptyInstructionOverwrite(row.notes)) {
        paths.push(`orchestration.rolesPerLevel.${level}.${role}.notes`);
      }
      if (hasEmptyInstructionOverwrite(row.stepUp?.notes)) {
        paths.push(`orchestration.rolesPerLevel.${level}.${role}.stepUp.notes`);
      }
    }
  }
  return paths;
}

const CAUTION_MODE_RE = /bypass|full[-_ ]?access|danger|unrestricted|yolo/i;

export function isCautionMode(mode: string | undefined): boolean {
  return Boolean(mode && CAUTION_MODE_RE.test(mode));
}

export function isRoleDirty(
  roleId: string,
  operations: readonly { path: string[] }[],
): boolean {
  return operations.some(
    (op) =>
      (op.path[1] === 'roles' && op.path[2] === roleId) ||
      (op.path[1] === 'rolesPerLevel' && op.path[3] === roleId),
  );
}

const SECTION_BY_OP_GROUP: Readonly<Record<string, SettingsSectionId>> = {
  roles: 'roles',
  rolesPerLevel: 'roles',
  spawn: 'roles',
  harnesses: 'roles',
  curatorPipeline: 'curator-pipeline',
  loops: 'workflow',
  roleMessageLimit: 'workflow',
  landing: 'workflow',
  qualityGate: 'workflow',
};

export function dirtySectionsForOperations(
  operations: readonly { path: string[] }[],
): Record<SettingsSectionId, boolean> {
  const dirty: Record<SettingsSectionId, boolean> = {
    roles: false,
    'curator-pipeline': false,
    workflow: false,
    installation: false,
  };
  for (const op of operations) {
    const section = SECTION_BY_OP_GROUP[op.path[1] ?? ''];
    if (section) dirty[section] = true;
  }
  return dirty;
}

export function roleStepUpHasSecondaryFields(stepUp: RoleStepUpSettings | undefined): boolean {
  if (!stepUp) return false;
  return Boolean(
    stepUp.effort ||
      stepUp.mode ||
      effectiveServiceTier(stepUp) ||
      stepUp.notes ||
      (stepUp.featureValues && Object.keys(stepUp.featureValues).length > 0),
  );
}

const OVERWRITE_SENTINEL = '<overwrite>';
const LEADING_OVERWRITE_RE = /^(?:[ \t]*\r?\n)*[ \t]*<overwrite>[ \t]*(?:\r?\n|$)/;

export function parseInstructionNotes(notes: string | undefined): {
  mode: InstructionMode;
  body: string;
} {
  if (typeof notes !== 'string' || notes.length === 0) {
    return { mode: 'append', body: '' };
  }
  const match = LEADING_OVERWRITE_RE.exec(notes);
  if (!match) return { mode: 'append', body: notes };
  return { mode: 'overwrite', body: notes.slice(match[0].length) };
}

export function switchInstructionMode(
  currentNotes: string | undefined,
  currentMode: InstructionMode,
  targetMode: InstructionMode,
): string | undefined {
  if (currentMode === targetMode) return currentNotes;
  const parsed = parseInstructionNotes(currentNotes);
  if (targetMode === 'overwrite') {
    return parsed.body.length > 0 ? `${OVERWRITE_SENTINEL}\n${parsed.body}` : OVERWRITE_SENTINEL;
  }
  return parsed.body.length > 0 ? parsed.body : undefined;
}

export function applyInstructionTextChange(
  currentMode: InstructionMode,
  rawInput: string,
): { mode: InstructionMode; notes: string | undefined } {
  const leading = LEADING_OVERWRITE_RE.exec(rawInput);
  if (leading) {
    const body = rawInput.slice(leading[0].length);
    return {
      mode: 'overwrite',
      notes: body.length > 0 ? `${OVERWRITE_SENTINEL}\n${body}` : OVERWRITE_SENTINEL,
    };
  }
  if (currentMode === 'overwrite') {
    return {
      mode: 'overwrite',
      notes: rawInput.length > 0 ? `${OVERWRITE_SENTINEL}\n${rawInput}` : OVERWRITE_SENTINEL,
    };
  }
  return {
    mode: 'append',
    notes: rawInput.length > 0 ? rawInput : undefined,
  };
}

export function revertRoleInDraft(
  draft: EditableSettings,
  base: EditableSettings,
  roleId: string,
): void {
  const baseFlat = base.roles[roleId];
  if (baseFlat) draft.roles[roleId] = JSON.parse(JSON.stringify(baseFlat)) as RoleRowSettings;
  else delete draft.roles[roleId];

  const level = roleMetaFor(roleId).effectiveLevel;
  if (!level) return;
  const baseLevel = base.rolesPerLevel[level]?.[roleId];
  if (baseLevel) {
    if (!draft.rolesPerLevel[level]) draft.rolesPerLevel[level] = {};
    draft.rolesPerLevel[level][roleId] = JSON.parse(JSON.stringify(baseLevel)) as RoleRowSettings;
  } else if (draft.rolesPerLevel[level]) {
    delete draft.rolesPerLevel[level][roleId];
    if (Object.keys(draft.rolesPerLevel[level]).length === 0) delete draft.rolesPerLevel[level];
  }
}

export function clearRoleOverridesInDraft(draft: EditableSettings, roleId: string): void {
  delete draft.roles[roleId];
  const level = roleMetaFor(roleId).effectiveLevel;
  if (level && draft.rolesPerLevel[level]) {
    delete draft.rolesPerLevel[level][roleId];
    if (Object.keys(draft.rolesPerLevel[level]).length === 0) delete draft.rolesPerLevel[level];
  }
}

export function truncateMiddlePath(path: string, maxLength = 46): string {
  if (path.length <= maxLength) return path;
  const keepStart = Math.max(8, Math.floor((maxLength - 1) * 0.42));
  const keepEnd = Math.max(12, maxLength - 1 - keepStart);
  return `${path.slice(0, keepStart)}…${path.slice(path.length - keepEnd)}`;
}
