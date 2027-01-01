import { CURATOR_PIPELINE_AGENT_ID } from '../../data/paseoCatalog';
import type {
  CuratorProfileKind,
  CuratorProfileSettings,
  EditableSettings,
  StructuredOutputMode,
} from '../../data/settingsApi';

const DEFAULT_MAX_TOKENS = 65_536;
const DEFAULT_SMALL_CONTEXT_MAX_TOKENS = 16_384;
export const DEFAULT_HARNESS_OVERHEAD_TOKENS = 32_768;
export const PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS = 4_096;
const MIN_PROMPT_BUDGET_TOKENS = 8_192;
export const DEFAULT_TIMEOUT_SECONDS = 300;
export const DEFAULT_MAX_ITEMS_OPENAI = 4;
export const DEFAULT_MAX_ITEMS_HOST_SEAT = 16;
export const SUPPORTED_HOST_SEAT_HARNESS = 'claude';
export const PINNED_PASEO_VERSION = '0.17.4';

const MIN_CONTEXT_ROOM_OPENAI = 12_288;
const MIN_CONTEXT_ROOM_HOST_SEAT = 32_768;
const ENV_VAR_NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;
const SAFE_SHELL_ARG_RE = /^[A-Za-z0-9_@%+=:,./-]+$/;

export interface LocalFieldDraft {
  raw: string;
  error: string;
}

export const STRUCTURED_OUTPUT_MODES: readonly StructuredOutputMode[] = [
  'json_schema',
  'json_object',
  'none',
];

const OPENAI_COMPATIBLE_FIELDS: readonly (keyof CuratorProfileSettings)[] = [
  'kind',
  'baseUrl',
  'model',
  'maxContext',
  'maxTokens',
  'maxItemsPerBatch',
  'apiKeyEnv',
  'extraBody',
  'structuredOutput',
  'timeoutSeconds',
];

const HOST_SEAT_FIELDS: readonly (keyof CuratorProfileSettings)[] = [
  'kind',
  'harness',
  'model',
  'effort',
  'maxContext',
  'maxTokens',
  'maxItemsPerBatch',
  'reuseSession',
  'harnessOverheadTokens',
  'maxMessageChars',
  'timeoutSeconds',
];

export function fieldsForProfileKind(kind: CuratorProfileKind): readonly (keyof CuratorProfileSettings)[] {
  return kind === 'host_seat' ? HOST_SEAT_FIELDS : OPENAI_COMPATIBLE_FIELDS;
}

function defaultMaxTokensForContext(maxContext: number, overheadTokens = 0): number {
  const requiredRoom = overheadTokens > 0 ? MIN_CONTEXT_ROOM_HOST_SEAT : MIN_CONTEXT_ROOM_OPENAI;
  if (maxContext - DEFAULT_MAX_TOKENS - overheadTokens >= requiredRoom) {
    return DEFAULT_MAX_TOKENS;
  }
  return DEFAULT_SMALL_CONTEXT_MAX_TOKENS;
}

function computeEffectiveMaxTokens(profile: CuratorProfileSettings): number {
  if (typeof profile.maxTokens === 'number' && Number.isInteger(profile.maxTokens) && profile.maxTokens > 0) {
    return profile.maxTokens;
  }
  if (typeof profile.maxContext !== 'number' || !Number.isInteger(profile.maxContext) || profile.maxContext <= 0) {
    return DEFAULT_SMALL_CONTEXT_MAX_TOKENS;
  }
  const overhead =
    profile.kind === 'host_seat'
      ? (profile.harnessOverheadTokens ?? DEFAULT_HARNESS_OVERHEAD_TOKENS)
      : 0;
  return defaultMaxTokensForContext(profile.maxContext, overhead);
}

export interface PromptBudgetReadout {
  effectiveMaxTokens: number;
  overhead: number;
  budget: number | null;
  error: string | null;
}

export function computePromptBudgetReadout(profile: CuratorProfileSettings): PromptBudgetReadout {
  const overhead =
    profile.kind === 'host_seat'
      ? (profile.harnessOverheadTokens ?? DEFAULT_HARNESS_OVERHEAD_TOKENS)
      : 0;
  const effMax = computeEffectiveMaxTokens(profile);
  const maxContext = profile.maxContext;
  if (typeof maxContext !== 'number' || !Number.isInteger(maxContext) || maxContext <= 0) {
    return {
      effectiveMaxTokens: effMax,
      overhead,
      budget: null,
      error: 'maxContext must be a positive integer.',
    };
  }
  const budget = maxContext - effMax - overhead - PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS;
  const error =
    budget < MIN_PROMPT_BUDGET_TOKENS
      ? `Prompt budget ${budget.toLocaleString()} is below the ${MIN_PROMPT_BUDGET_TOKENS.toLocaleString()} token minimum.`
      : null;
  return { effectiveMaxTokens: effMax, overhead, budget, error };
}

export function isValidEnvVarName(value: string): boolean {
  return ENV_VAR_NAME_RE.test(value);
}

export type ExtraBodyParseResult =
  | { ok: true; value: Record<string, unknown> | undefined }
  | { ok: false; error: string };

export function parseExtraBodyJson(text: string): ExtraBodyParseResult {
  const trimmed = text.trim();
  if (!trimmed) return { ok: true, value: undefined };
  try {
    const parsed: unknown = JSON.parse(trimmed);
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      return { ok: false, error: 'extraBody must be a JSON object (for example {"temperature": 0}).' };
    }
    const obj = parsed as Record<string, unknown>;
    return { ok: true, value: Object.keys(obj).length > 0 ? obj : undefined };
  } catch (error) {
    const detail = error instanceof Error ? error.message : 'invalid JSON';
    return { ok: false, error: `Invalid extraBody JSON: ${detail}` };
  }
}

function shellQuote(value: string): string {
  if (value.length > 0 && SAFE_SHELL_ARG_RE.test(value)) return value;
  return `'${value.replaceAll("'", "'\\''")}'`;
}

export function curateCheckCommand(profileId: string): string {
  return `agents-remember curate --check --profile ${shellQuote(profileId)}`;
}

export interface CuratorProfileReference {
  path: string;
  label: string;
}

function pipelineCuratorLevelRows(draft: EditableSettings) {
  const flatIsPipeline = draft.roles.curator?.harness === CURATOR_PIPELINE_AGENT_ID;
  const rows: Array<{ level: string; row: NonNullable<EditableSettings['roles'][string]> }> = [];
  for (const level of Object.keys(draft.rolesPerLevel).sort()) {
    const row = draft.rolesPerLevel[level]?.curator;
    if (!row) continue;
    const isPipeline = (row.harness ?? (flatIsPipeline ? CURATOR_PIPELINE_AGENT_ID : '')) === CURATOR_PIPELINE_AGENT_ID;
    if (isPipeline) rows.push({ level, row });
  }
  return rows;
}

function replaceOptionalModel(
  row: { model?: string },
  oldId: string,
  replacement: string | null,
): void {
  if (row.model !== oldId) return;
  if (replacement) row.model = replacement;
  else delete row.model;
}

export function findCuratorProfileReferences(
  draft: EditableSettings,
  profileId: string,
): CuratorProfileReference[] {
  const refs: CuratorProfileReference[] = [];
  if (draft.curatorPipeline.defaultProfile === profileId) {
    refs.push({
      path: 'orchestration.curatorPipeline.defaultProfile',
      label: 'Default Curator Pipeline profile',
    });
  }
  const flatCurator = draft.roles.curator;
  if (flatCurator?.harness === CURATOR_PIPELINE_AGENT_ID && flatCurator.model === profileId) {
    refs.push({
      path: 'orchestration.roles.curator.model',
      label: 'Curator role model (curator-pipeline)',
    });
  }
  for (const { level, row } of pipelineCuratorLevelRows(draft)) {
    if (row.model === profileId) {
      refs.push({
        path: `orchestration.rolesPerLevel.${level}.curator.model`,
        label: `Curator ${level}-level override model`,
      });
    }
  }
  return refs;
}

function updateCuratorReferences(
  draft: EditableSettings,
  oldId: string,
  replacement: string | null,
): void {
  if (draft.curatorPipeline.defaultProfile === oldId) {
    if (replacement) draft.curatorPipeline.defaultProfile = replacement;
    else delete draft.curatorPipeline.defaultProfile;
  }
  const flatCurator = draft.roles.curator;
  if (flatCurator?.harness === CURATOR_PIPELINE_AGENT_ID) {
    replaceOptionalModel(flatCurator, oldId, replacement);
  }
  for (const { row } of pipelineCuratorLevelRows(draft)) {
    replaceOptionalModel(row, oldId, replacement);
  }
}

export function renameProfileInDraft(
  draft: EditableSettings,
  oldId: string,
  newId: string,
  updateReferences: boolean,
): void {
  const profiles = draft.curatorPipeline.profiles;
  if (!profiles || !(oldId in profiles)) return;
  profiles[newId] = profiles[oldId];
  delete profiles[oldId];
  if (updateReferences) updateCuratorReferences(draft, oldId, newId);
}

export function deleteProfileInDraft(
  draft: EditableSettings,
  profileId: string,
  replacement: string | null,
): void {
  const profiles = draft.curatorPipeline.profiles;
  if (profiles && profileId in profiles) {
    delete profiles[profileId];
    if (Object.keys(profiles).length === 0) delete draft.curatorPipeline.profiles;
  }
  updateCuratorReferences(draft, profileId, replacement);
}

export function createDefaultProfile(kind: CuratorProfileKind): CuratorProfileSettings {
  if (kind === 'host_seat') {
    return {
      kind: 'host_seat',
      harness: SUPPORTED_HOST_SEAT_HARNESS,
      maxContext: 200_000,
      reuseSession: true,
    };
  }
  return {
    kind: 'openai_compatible',
    baseUrl: 'http://127.0.0.1:8080/v1',
    model: 'qwen3-coder',
    maxContext: 131_072,
    structuredOutput: 'json_schema',
  };
}

function isPresentProfileField(field: keyof CuratorProfileSettings, value: unknown): boolean {
  if (value === undefined || value === null) return false;
  if (typeof value === 'string' && value.trim() === '') return false;
  if (field === 'extraBody' && typeof value === 'object') {
    return Object.keys(value as Record<string, unknown>).length > 0;
  }
  return true;
}

export function cleanCuratorProfile(profile: CuratorProfileSettings): Record<string, unknown> {
  const cleaned: Record<string, unknown> = { kind: profile.kind };
  for (const field of fieldsForProfileKind(profile.kind)) {
    if (field === 'kind') continue;
    const value = profile[field];
    if (isPresentProfileField(field, value)) cleaned[field] = value;
  }
  return cleaned;
}

export function formatBytesHuman(bytes: number | undefined): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes <= 0) return 'host-managed';
  const gib = bytes / 1024 ** 3;
  if (gib >= 1) return `${gib.toFixed(gib >= 10 ? 1 : 2)} GiB`;
  const mib = bytes / 1024 ** 2;
  if (mib >= 1) return `${mib.toFixed(1)} MiB`;
  return `${bytes.toLocaleString()} B`;
}
