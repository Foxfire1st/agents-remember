import type {
  CatalogDiscoveryState,
  ModelOptions,
  RoleAgentChoice,
} from './paseoCatalog';

interface SettingsProtection {
  userPath: string;
  fileExists: boolean;
  fileOpen: boolean;
  folderOpen: boolean;
  closeCommand: string;
  editCommand: string;
}

export interface ProtectionRestoreError {
  message: string;
  currentMode: string;
  expectedMode: string;
  closeCommand: string;
}

interface SettingsIssue {
  path: string;
  code: string;
  message: string;
  severity: 'error' | 'warning';
}

interface DeferredExtraArgsConflict {
  path: string;
  role: string;
  level: string | null;
  targetHarness: string;
  flagNames: string[];
  code: 'deferred-extra-args-incompatible';
  message: string;
}

export interface DependentClear {
  path: string;
  reason: string;
}

export interface RoleStepUpSettings {
  harness?: string;
  model?: string;
  effort?: string;
  mode?: string;
  serviceTier?: string;
  featureValues?: Record<string, boolean | string>;
  notes?: string;
  afterTries?: number;
}

export interface RoleRowSettings {
  harness?: string;
  model?: string;
  effort?: string;
  mode?: string;
  serviceTier?: string;
  featureValues?: Record<string, boolean | string>;
  notes?: string;
  stepUp?: RoleStepUpSettings;
}

export type CuratorProfileKind = 'openai_compatible' | 'host_seat';
export type StructuredOutputMode = 'json_schema' | 'json_object' | 'none';

export interface CuratorProfileSettings {
  kind: CuratorProfileKind;
  baseUrl?: string;
  harness?: string;
  model?: string;
  effort?: string;
  maxContext?: number;
  maxTokens?: number;
  maxItemsPerBatch?: number;
  apiKeyEnv?: string;
  extraBody?: Record<string, unknown>;
  structuredOutput?: StructuredOutputMode;
  reuseSession?: boolean;
  harnessOverheadTokens?: number;
  maxMessageChars?: number;
  timeoutSeconds?: number;
}

export interface EditableSettings {
  roles: Record<string, RoleRowSettings>;
  rolesPerLevel: Record<string, Record<string, RoleRowSettings>>;
  spawn: { harness?: string };
  harnesses: Record<string, Record<string, never>>;
  curatorPipeline: {
    defaultProfile?: string;
    profiles?: Record<string, CuratorProfileSettings>;
  };
  loops: { defaults?: { maxRounds?: number } };
  roleMessageLimit: number | null;
  landing: { commitCheckTimeoutSeconds?: number };
  qualityGate: { masterFullCheck?: boolean; memoryCapBytes?: number };
}

export interface PreservedExtraArgs {
  roles: Record<string, string[]>;
  rolesPerLevel: Record<string, Record<string, string[]>>;
  harnesses: Record<string, string[]>;
}

interface RepoOverrideProvenance {
  source: string | null;
  fields: Record<string, unknown>;
  error?: string;
}

export interface HostProfileRoleMatch {
  profileId?: string | null;
  profileName?: string | null;
  fields: {
    harness?: string;
    model?: string;
    effort?: string;
    mode?: string;
    featureValues?: Record<string, boolean | string>;
    notesPresent?: boolean;
  };
}

export interface SettingsProvenance {
  repoOverrides?: RepoOverrideProvenance;
  hostProfiles?: {
    readAt: string | null;
    roles: Record<string, HostProfileRoleMatch>;
  };
}

interface AppSettingsProvider {
  envKeys: string[];
  redacted: true;
}

interface AppSettingsEmbedEntry {
  dashboardOrigin: string;
  frameBaseUrl: string;
}

export interface AppSettingsPaseoRuntime {
  installPrefix: string | null;
  home: string | null;
  listen: string | null;
  embed: AppSettingsEmbedEntry[];
  providers: Record<string, AppSettingsProvider>;
  redacted: true;
}

interface AppSettingsDashboard {
  autoStart: boolean;
  port: number;
}

interface AppSettingsToolLog {
  keepDays: number;
  maxBytes: number;
  enclosureMaxBytes: number;
}

export interface AppSettingsProjection {
  configPath: string;
  coordinationRoot: string;
  workspaceRoot: string;
  repositories: string[];
  dashboard: AppSettingsDashboard;
  toolLog: AppSettingsToolLog;
  paseoRuntime: AppSettingsPaseoRuntime | null;
  redacted: true;
}

export interface SettingsStateResponse {
  ok: boolean;
  userPath: string;
  fileExists: boolean;
  etag: string | null;
  hostOnline: boolean;
  hostStatusDetail: string | null;
  protection: SettingsProtection;
  settings: EditableSettings;
  preservedExtraArgs: PreservedExtraArgs;
  preservedTopLevelKeys: string[];
  preservedDeferredKeys?: string[];
  unusedKeys: string[];
  loadError: string | null;
  repoId: string | null;
  availableRepos: string[];
  provenance: SettingsProvenance;
  appSettings?: AppSettingsProjection;
  writeToken: string | null;
}

export type SettingsPatchOperation =
  | { op: 'set'; path: string[]; value: unknown }
  | { op: 'remove'; path: string[] };

export interface SettingsValidateRequest {
  expectedEtag: string | null;
  operations: SettingsPatchOperation[];
  repoId?: string | null;
}

export interface SettingsValidateResponse {
  ok: boolean;
  valid: boolean;
  hostOnline: boolean;
  fieldErrors: SettingsIssue[];
  catalogErrors: SettingsIssue[];
  catalogWarnings: SettingsIssue[];
  dependentClears: DependentClear[];
  deferredExtraArgsConflicts: DeferredExtraArgsConflict[];
  diffText: string;
  changedPaths: string[];
}

export interface SettingsSaveResponse {
  ok: boolean;
  saved: boolean;
  etag: string;
  state: SettingsStateResponse;
  durabilityWarning: string | null;
  protectionRestoreError: ProtectionRestoreError | null;
}

export interface SettingsCatalogRequest {
  savedOnly?: boolean;
  refresh?: boolean;
  agentId?: string;
  modelId?: string;
}

export interface SettingsCatalogResponse {
  ok: boolean;
  hostOnline: boolean;
  agents: RoleAgentChoice[];
  curatorPipelineAgent: RoleAgentChoice | null;
  roleProfiles: Array<Record<string, unknown>>;
  roleProfilesReadAt: string | null;
  catalogOrigin: string;
  catalogDiscovery: CatalogDiscoveryState;
  modelOptions: ModelOptions | null;
  error: string | null;
}

export class SettingsApiError extends Error {
  status: number;
  code: string;
  detail: string;
  payload: Record<string, unknown>;

  constructor(status: number, code: string, detail: string, payload: Record<string, unknown> = {}) {
    super(detail);
    this.name = 'SettingsApiError';
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.payload = payload;
  }
}

async function readJsonResponse<T>(response: Response): Promise<T> {
  const payload = (await response.json().catch(() => ({}))) as Record<string, unknown>;
  if (!response.ok) {
    const code =
      typeof payload.code === 'string'
        ? payload.code
        : payload.launchInProgress === true
          ? 'launch-in-progress'
          : `http-${response.status}`;
    const detail =
      typeof payload.detail === 'string'
        ? payload.detail
        : `Settings request failed (HTTP ${response.status}).`;
    throw new SettingsApiError(response.status, code, detail, payload);
  }
  return payload as T;
}

export async function fetchSettingsState(
  repoId?: string | null,
  signal?: AbortSignal,
): Promise<SettingsStateResponse> {
  const query = repoId ? `?repo=${encodeURIComponent(repoId)}` : '';
  const response = await fetch(`/api/settings/state${query}`, {
    method: 'GET',
    cache: 'no-store',
    signal,
  });
  return readJsonResponse<SettingsStateResponse>(response);
}

export async function fetchSettingsCatalog(
  request: SettingsCatalogRequest,
  signal?: AbortSignal,
): Promise<SettingsCatalogResponse> {
  const response = await fetch('/api/settings/catalog', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    cache: 'no-store',
    body: JSON.stringify(request),
    signal,
  });
  return readJsonResponse<SettingsCatalogResponse>(response);
}

export async function validateSettingsPatch(
  request: SettingsValidateRequest,
  signal?: AbortSignal,
): Promise<SettingsValidateResponse> {
  const response = await fetch('/api/settings/user/validate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    cache: 'no-store',
    body: JSON.stringify(request),
    signal,
  });
  return readJsonResponse<SettingsValidateResponse>(response);
}

export async function saveSettingsPatch(
  request: SettingsValidateRequest,
  writeToken: string,
  signal?: AbortSignal,
): Promise<SettingsSaveResponse> {
  const response = await fetch('/api/settings/user', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-AR-Settings-Token': writeToken,
    },
    cache: 'no-store',
    body: JSON.stringify(request),
    signal,
  });
  return readJsonResponse<SettingsSaveResponse>(response);
}
