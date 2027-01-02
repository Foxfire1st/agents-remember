import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { forgetRememberedRoleDefaults } from '../../cockpit/launcherDefaultsMemory';
import type { CatalogDiscoveryState, RoleAgentChoice } from '../../data/paseoCatalog';
import {
  fetchSettingsCatalog,
  fetchSettingsState,
  saveSettingsPatch,
  SettingsApiError,
  validateSettingsPatch,
  type DependentClear,
  type EditableSettings,
  type ProtectionRestoreError,
  type SettingsPatchOperation,
  type SettingsStateResponse,
  type SettingsValidateResponse,
} from '../../data/settingsApi';
import { dashboardStore } from '../../data/store';
import { applyDependentClears, buildSettingsOperations } from './draftOps';
import {
  checkExtraArgsConflict,
  clearRoleOverridesInDraft,
  cloneEditableSettings,
  collectEmptyOverwritePaths,
  revertRoleInDraft,
  SETTINGS_ROLES,
} from './model';

export interface ExternalConflictState {
  detail: string;
  freshState: SettingsStateResponse | null;
  inspecting: boolean;
}

export interface SettingsCatalogSnapshot {
  agents: RoleAgentChoice[];
  origin: string;
  discovery: CatalogDiscoveryState;
  error: string | null;
}

const EMPTY_CATALOG: SettingsCatalogSnapshot = {
  agents: [],
  origin: 'paseo:unknown',
  discovery: { source: 'unknown', readAt: null },
  error: null,
};

function pruneExtraArgsRemovals(
  draft: EditableSettings,
  state: SettingsStateResponse | null,
  current: ReadonlySet<string>,
): Set<string> {
  if (!state || current.size === 0) return new Set(current);
  const next = new Set<string>();
  for (const role of SETTINGS_ROLES) {
    const flat = checkExtraArgsConflict(draft, state.preservedExtraArgs, role.id, null);
    if (flat.required && current.has(flat.path)) next.add(flat.path);
    if (role.effectiveLevel) {
      const lvl = checkExtraArgsConflict(draft, state.preservedExtraArgs, role.id, role.effectiveLevel);
      if (lvl.required && current.has(lvl.path)) next.add(lvl.path);
    }
  }
  return next;
}

function isAbortError(error: unknown): boolean {
  return error instanceof DOMException && error.name === 'AbortError';
}

function errorMessage(error: unknown, fallback: string): string {
  return error instanceof Error && error.message ? error.message : fallback;
}

function mergeRevalidatedState(
  current: SettingsStateResponse | null,
  fresh: SettingsStateResponse,
): SettingsStateResponse {
  if (!current) return fresh;
  return {
    ...current,
    hostOnline: fresh.hostOnline,
    hostStatusDetail: fresh.hostStatusDetail,
    protection: fresh.protection,
    provenance: fresh.provenance,
    appSettings: fresh.appSettings,
    preservedDeferredKeys: fresh.preservedDeferredKeys,
    repoId: fresh.repoId,
    availableRepos: fresh.availableRepos,
    writeToken: fresh.writeToken,
  };
}

function useSettingsStoreState() {
  const [loadedState, setLoadedState] = useState<SettingsStateResponse | null>(null);
  const [draft, setDraft] = useState<EditableSettings | null>(null);
  const [removedExtraArgs, setRemovedExtraArgs] = useState<Set<string>>(() => new Set());
  const [selectedRepo, setSelectedRepo] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [validating, setValidating] = useState(false);
  const [diffOpen, setDiffOpen] = useState(false);
  const [validation, setValidation] = useState<SettingsValidateResponse | null>(null);
  const [externalConflict, setExternalConflict] = useState<ExternalConflictState | null>(null);
  const [protectionRestoreError, setProtectionRestoreError] =
    useState<ProtectionRestoreError | null>(null);
  const [durabilityWarning, setDurabilityWarning] = useState<string | null>(null);
  const [saveNotice, setSaveNotice] = useState<string | null>(null);
  const [errorNotice, setErrorNotice] = useState<string | null>(null);
  const setters = useMemo(
    () => ({
      setLoadedState,
      setDraft,
      setRemovedExtraArgs,
      setSelectedRepo,
      setLoading,
      setValidating,
      setDiffOpen,
      setValidation,
      setExternalConflict,
      setProtectionRestoreError,
      setDurabilityWarning,
      setSaveNotice,
      setErrorNotice,
    }),
    [],
  );
  return {
    loadedState,
    draft,
    removedExtraArgs,
    selectedRepo,
    loading,
    validating,
    diffOpen,
    validation,
    externalConflict,
    protectionRestoreError,
    durabilityWarning,
    saveNotice,
    errorNotice,
    setters,
  };
}

type SettingsStore = ReturnType<typeof useSettingsStoreState>;
type SettingsSetters = SettingsStore['setters'];

function invalidateDraftValidation(
  setters: SettingsSetters,
  draftMutationGenRef: { current: number },
  validateSeqRef: { current: number },
): void {
  draftMutationGenRef.current += 1;
  validateSeqRef.current += 1;
  setters.setValidating(false);
  setters.setValidation(null);
  setters.setDiffOpen(false);
  setters.setSaveNotice(null);
  setters.setErrorNotice(null);
}

function classifyApiSaveError(
  error: SettingsApiError,
  setters: SettingsSetters,
  writeTokenRef: { current: string | null },
): boolean {
  if (error.status === 409 && error.code === 'settings-modified-externally') {
    const fresh = (error.payload.state as SettingsStateResponse | undefined) ?? null;
    if (fresh?.writeToken) writeTokenRef.current = fresh.writeToken;
    setters.setExternalConflict({ detail: error.detail, freshState: fresh, inspecting: false });
    return true;
  }
  if (error.status === 422 && error.payload.validation) {
    setters.setValidation(error.payload.validation as SettingsValidateResponse);
    setters.setErrorNotice(error.detail);
    return true;
  }
  if (error.status === 503 && error.code === 'settings-host-offline') {
    setters.setLoadedState((cur) =>
      cur ? { ...cur, hostOnline: false, hostStatusDetail: error.detail } : cur,
    );
    return true;
  }
  return false;
}

function reportValidateError(error: unknown, setters: SettingsSetters): void {
  if (error instanceof SettingsApiError && error.status === 409) {
    setters.setExternalConflict({ detail: error.detail, freshState: null, inspecting: false });
  } else if (!isAbortError(error)) {
    setters.setErrorNotice(errorMessage(error, 'Validation failed.'));
  }
}

function useValidateAction(
  loadedState: SettingsStateResponse | null,
  selectedRepo: string | null,
  setters: SettingsSetters,
  operations: SettingsPatchOperation[],
  draftMutationGenRef: { current: number },
  validateSeqRef: { current: number },
) {
  const runValidate = useCallback(
    async (openDiffPanel: boolean) => {
      if (!loadedState) return;
      const startGen = draftMutationGenRef.current;
      const seq = ++validateSeqRef.current;
      const isCurrent = () =>
        seq === validateSeqRef.current && startGen === draftMutationGenRef.current;
      setters.setValidating(true);
      setters.setErrorNotice(null);
      try {
        const result = await validateSettingsPatch({
          expectedEtag: loadedState.etag,
          operations,
          repoId: selectedRepo,
        });
        if (!isCurrent()) return;
        setters.setValidation(result);
        if (openDiffPanel) setters.setDiffOpen(true);
      } catch (error) {
        if (isCurrent()) reportValidateError(error, setters);
      } finally {
        if (seq === validateSeqRef.current) setters.setValidating(false);
      }
    },
    [draftMutationGenRef, loadedState, operations, selectedRepo, setters, validateSeqRef],
  );
  return { runValidate };
}

function useSaveAction(
  loadedState: SettingsStateResponse | null,
  selectedRepo: string | null,
  setters: SettingsSetters,
  operations: SettingsPatchOperation[],
  writeTokenRef: { current: string | null },
  draftMutationGenRef: { current: number },
  validateSeqRef: { current: number },
) {
  const [saving, setSaving] = useState(false);
  const runSave = useCallback(async () => {
    const state = loadedState;
    if (!state || !state.hostOnline || state.loadError || operations.length === 0) return;
    const token = writeTokenRef.current;
    if (!token) {
      setters.setErrorNotice('Missing same-origin settings write token; reload the dashboard.');
      return;
    }
    setSaving(true);
    setters.setErrorNotice(null);
    setters.setSaveNotice(null);
    try {
      const result = await saveSettingsPatch(
        { expectedEtag: state.etag, operations, repoId: selectedRepo },
        token,
      );
      writeTokenRef.current = result.state.writeToken;
      draftMutationGenRef.current += 1;
      validateSeqRef.current += 1;
      setters.setLoadedState(result.state);
      setters.setDraft(cloneEditableSettings(result.state.settings));
      setters.setRemovedExtraArgs(new Set());
      setters.setValidating(false);
      setters.setValidation(null);
      setters.setDiffOpen(false);
      setters.setExternalConflict(null);
      setters.setProtectionRestoreError(result.protectionRestoreError);
      setters.setDurabilityWarning(result.durabilityWarning);
      setters.setSaveNotice('Settings saved.');
      forgetRememberedRoleDefaults();
      dashboardStore.getState().bumpSettingsRevision();
    } catch (error) {
      if (error instanceof SettingsApiError && classifyApiSaveError(error, setters, writeTokenRef)) {
        return;
      }
      if (!isAbortError(error)) setters.setErrorNotice(errorMessage(error, 'Save failed.'));
    } finally {
      setSaving(false);
    }
  }, [draftMutationGenRef, loadedState, operations, selectedRepo, setters, validateSeqRef, writeTokenRef]);
  return { saving, runSave };
}

function normalizeCatalogSnapshot(
  reply: Awaited<ReturnType<typeof fetchSettingsCatalog>>,
): SettingsCatalogSnapshot {
  return {
    agents: Array.isArray(reply.agents) ? reply.agents : [],
    origin: reply.catalogOrigin ?? 'paseo:unknown',
    discovery: reply.catalogDiscovery ?? { source: 'unknown', readAt: null },
    error: reply.error ?? null,
  };
}

function isAborted(signal: AbortSignal | undefined, error?: unknown): boolean {
  return Boolean(signal?.aborted) || (error !== undefined && isAbortError(error));
}

function useCatalogLoader() {
  const [catalog, setCatalog] = useState<SettingsCatalogSnapshot>(EMPTY_CATALOG);
  const [catalogGeneration, setCatalogGeneration] = useState(0);
  const [catalogRefreshing, setCatalogRefreshing] = useState(false);

  const loadCatalog = useCallback(
    async (opts: { refresh?: boolean; savedOnly?: boolean; signal?: AbortSignal } = {}) => {
      setCatalogRefreshing(true);
      try {
        const reply = await fetchSettingsCatalog(
          { refresh: Boolean(opts.refresh), savedOnly: Boolean(opts.savedOnly) },
          opts.signal,
        );
        if (isAborted(opts.signal)) return;
        setCatalog(normalizeCatalogSnapshot(reply));
        if (opts.refresh) setCatalogGeneration((n) => n + 1);
      } catch (error) {
        if (!isAborted(opts.signal, error)) {
          setCatalog((prev) => ({
            ...prev,
            error: errorMessage(error, 'Could not load host catalog.'),
          }));
        }
      } finally {
        if (!isAborted(opts.signal)) setCatalogRefreshing(false);
      }
    },
    [],
  );

  return { catalog, catalogGeneration, catalogRefreshing, loadCatalog };
}

function applyFreshState(
  setters: SettingsSetters,
  fresh: SettingsStateResponse,
  previous: SettingsStateResponse | null,
  dirty: boolean,
): void {
  setters.setSelectedRepo(fresh.repoId);
  if (!dirty) {
    setters.setLoadedState(fresh);
    setters.setDraft(cloneEditableSettings(fresh.settings));
    setters.setExternalConflict(null);
    return;
  }
  setters.setLoadedState((cur) => mergeRevalidatedState(cur, fresh));
  if (previous !== null && fresh.etag !== previous.etag) {
    setters.setExternalConflict({
      detail: 'Settings file changed on disk since this editor loaded.',
      freshState: fresh,
      inspecting: false,
    });
  }
}

function useSettingsRevalidation(args: {
  active: boolean;
  setters: SettingsSetters;
  initializedRef: { current: boolean };
  dirtyRef: { current: boolean };
  loadedStateRef: { current: SettingsStateResponse | null };
  selectedRepoRef: { current: string | null };
  writeTokenRef: { current: string | null };
  loadCatalog: (opts?: { refresh?: boolean; savedOnly?: boolean }) => Promise<void>;
}) {
  const { active, setters, initializedRef, dirtyRef, loadedStateRef, selectedRepoRef, writeTokenRef, loadCatalog } = args;

  const revalidateKeepingDraft = useCallback(
    async (opts: { repoId?: string | null; reloadCatalogIfOnline?: boolean } = {}) => {
      const targetRepo = opts.repoId !== undefined ? opts.repoId : selectedRepoRef.current;
      try {
        const fresh = await fetchSettingsState(targetRepo);
        writeTokenRef.current = fresh.writeToken;
        const previous = loadedStateRef.current;
        const wasOffline = previous ? !previous.hostOnline : false;
        applyFreshState(setters, fresh, previous, dirtyRef.current);
        if ((wasOffline || opts.reloadCatalogIfOnline) && fresh.hostOnline) {
          await loadCatalog({ refresh: false, savedOnly: false });
        }
      } catch (error) {
        if (!isAbortError(error)) {
          setters.setErrorNotice(errorMessage(error, 'Could not refresh settings status.'));
        }
      }
    },
    [dirtyRef, loadCatalog, loadedStateRef, selectedRepoRef, setters, writeTokenRef],
  );

  useEffect(() => {
    if (!active) return;
    const onFocus = () => {
      if (initializedRef.current) void revalidateKeepingDraft();
    };
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [active, initializedRef, revalidateKeepingDraft]);

  return revalidateKeepingDraft;
}

function useRoleDraftActions(
  setters: SettingsSetters,
  loadedStateRef: { current: SettingsStateResponse | null },
  draftMutationGenRef: { current: number },
  validateSeqRef: { current: number },
) {
  const mutateRoleDraft = useCallback(
    (mutator: (cloned: EditableSettings, base: EditableSettings) => void) => {
      const base = loadedStateRef.current?.settings;
      if (!base) return;
      setters.setDraft((current) => {
        if (!current) return current;
        const cloned = cloneEditableSettings(current);
        mutator(cloned, base);
        setters.setRemovedExtraArgs((prev) =>
          pruneExtraArgsRemovals(cloned, loadedStateRef.current, prev),
        );
        return cloned;
      });
      invalidateDraftValidation(setters, draftMutationGenRef, validateSeqRef);
    },
    [draftMutationGenRef, loadedStateRef, setters, validateSeqRef],
  );

  const revertRoleDraft = useCallback(
    (roleId: string) => mutateRoleDraft((cloned, base) => revertRoleInDraft(cloned, base, roleId)),
    [mutateRoleDraft],
  );

  const clearRoleOverrides = useCallback(
    (roleId: string) => mutateRoleDraft((cloned) => clearRoleOverridesInDraft(cloned, roleId)),
    [mutateRoleDraft],
  );

  return { revertRoleDraft, clearRoleOverrides };
}

function useDraftActions(
  loadedState: SettingsStateResponse | null,
  selectedRepo: string | null,
  externalConflict: ExternalConflictState | null,
  setters: SettingsSetters,
  loadedStateRef: { current: SettingsStateResponse | null },
  writeTokenRef: { current: string | null },
  draftMutationGenRef: { current: number },
  validateSeqRef: { current: number },
) {
  const roleActions = useRoleDraftActions(setters, loadedStateRef, draftMutationGenRef, validateSeqRef);

  const updateDraft = useCallback(
    (mutator: (next: EditableSettings) => void) => {
      setters.setDraft((current) => {
        if (!current) return current;
        const cloned = cloneEditableSettings(current);
        mutator(cloned);
        setters.setRemovedExtraArgs((prev) =>
          pruneExtraArgsRemovals(cloned, loadedStateRef.current, prev),
        );
        return cloned;
      });
      invalidateDraftValidation(setters, draftMutationGenRef, validateSeqRef);
    },
    [draftMutationGenRef, loadedStateRef, setters, validateSeqRef],
  );

  const toggleRemoveExtraArgs = useCallback(
    (path: string, remove: boolean) => {
      setters.setRemovedExtraArgs((prev) => {
        const next = new Set(prev);
        if (remove) next.add(path);
        else next.delete(path);
        return next;
      });
      invalidateDraftValidation(setters, draftMutationGenRef, validateSeqRef);
    },
    [draftMutationGenRef, setters, validateSeqRef],
  );

  const discardDraft = useCallback(() => {
    if (!loadedState) return;
    setters.setDraft(cloneEditableSettings(loadedState.settings));
    setters.setRemovedExtraArgs(new Set());
    invalidateDraftValidation(setters, draftMutationGenRef, validateSeqRef);
  }, [draftMutationGenRef, loadedState, setters, validateSeqRef]);

  const inspectFreshConflict = useCallback(async () => {
    if (!externalConflict) return;
    if (externalConflict.freshState) {
      setters.setExternalConflict((cur) => (cur ? { ...cur, inspecting: !cur.inspecting } : cur));
      return;
    }
    try {
      const fresh = await fetchSettingsState(selectedRepo);
      writeTokenRef.current = fresh.writeToken;
      setters.setExternalConflict((cur) =>
        cur ? { ...cur, freshState: fresh, inspecting: true } : cur,
      );
    } catch (error) {
      setters.setErrorNotice(errorMessage(error, 'Could not fetch fresh disk state.'));
    }
  }, [externalConflict, selectedRepo, setters, writeTokenRef]);

  const applyClears = useCallback(
    (clears: readonly DependentClear[]) => {
      setters.setDraft((current) => (current ? applyDependentClears(current, clears) : current));
      invalidateDraftValidation(setters, draftMutationGenRef, validateSeqRef);
    },
    [draftMutationGenRef, setters, validateSeqRef],
  );

  return {
    updateDraft,
    toggleRemoveExtraArgs,
    discardDraft,
    ...roleActions,
    inspectFreshConflict,
    applyClears,
  };
}

function useInitialSettingsLoader(
  active: boolean,
  setters: SettingsSetters,
  writeTokenRef: { current: string | null },
  initializedRef: { current: boolean },
  draftMutationGenRef: { current: number },
  validateSeqRef: { current: number },
  loadCatalog: (opts?: { refresh?: boolean; savedOnly?: boolean; signal?: AbortSignal }) => Promise<void>,
) {
  const loadInitial = useCallback(
    async (repoId: string | null, signal?: AbortSignal): Promise<boolean> => {
      setters.setLoading(true);
      setters.setErrorNotice(null);
      try {
        const state = await fetchSettingsState(repoId, signal);
        if (signal?.aborted) return false;
        writeTokenRef.current = state.writeToken;
        draftMutationGenRef.current += 1;
        validateSeqRef.current += 1;
        setters.setLoadedState(state);
        setters.setSelectedRepo(state.repoId);
        setters.setDraft(cloneEditableSettings(state.settings));
        setters.setRemovedExtraArgs(new Set());
        setters.setValidating(false);
        setters.setValidation(null);
        setters.setDiffOpen(false);
        setters.setExternalConflict(null);
        await loadCatalog({ savedOnly: !state.hostOnline, signal });
        return !signal?.aborted;
      } catch (error) {
        if (!isAbortError(error) && !signal?.aborted) {
          setters.setErrorNotice(errorMessage(error, 'Could not load settings state.'));
        }
        return false;
      } finally {
        if (!signal?.aborted) setters.setLoading(false);
      }
    },
    [draftMutationGenRef, loadCatalog, setters, validateSeqRef, writeTokenRef],
  );

  useEffect(() => {
    if (!active || initializedRef.current) return;
    initializedRef.current = true;
    const controller = new AbortController();
    let settled = false;
    void loadInitial(null, controller.signal).then((ok) => {
      if (ok) settled = true;
      else if (!controller.signal.aborted) initializedRef.current = false;
    });
    return () => {
      controller.abort();
      if (!settled) initializedRef.current = false;
    };
  }, [active, initializedRef, loadInitial]);

  return loadInitial;
}

function useControllerToolbarActions(args: {
  diffOpen: boolean;
  selectedRepo: string | null;
  setters: SettingsSetters;
  draftMutationGenRef: { current: number };
  validateSeqRef: { current: number };
  runValidate: (openDiffPanel: boolean) => Promise<void>;
  loadInitial: (repoId: string | null, signal?: AbortSignal) => Promise<boolean>;
  revalidateKeepingDraft: (opts?: { repoId?: string | null; reloadCatalogIfOnline?: boolean }) => Promise<void>;
  loadCatalog: (opts?: { refresh?: boolean; savedOnly?: boolean; signal?: AbortSignal }) => Promise<void>;
}) {
  const {
    diffOpen,
    selectedRepo,
    setters,
    draftMutationGenRef,
    validateSeqRef,
    runValidate,
    loadInitial,
    revalidateKeepingDraft,
    loadCatalog,
  } = args;
  return {
    toggleDiff: useCallback(() => {
      if (diffOpen) setters.setDiffOpen(false);
      else void runValidate(true);
    }, [diffOpen, runValidate, setters]),
    closeDiff: useCallback(() => {
      setters.setDiffOpen(false);
    }, [setters]),
    invalidateValidation: useCallback(() => {
      invalidateDraftValidation(setters, draftMutationGenRef, validateSeqRef);
    }, [draftMutationGenRef, setters, validateSeqRef]),
    reloadFromDisk: useCallback(() => {
      setters.setProtectionRestoreError(null);
      setters.setDurabilityWarning(null);
      setters.setSaveNotice(null);
      void loadInitial(selectedRepo);
    }, [loadInitial, selectedRepo, setters]),
    refreshHostStatus: useCallback(
      () => void revalidateKeepingDraft({ reloadCatalogIfOnline: true }),
      [revalidateKeepingDraft],
    ),
    refreshCatalog: useCallback(
      () => void loadCatalog({ refresh: true, savedOnly: false }),
      [loadCatalog],
    ),
    selectRepo: useCallback(
      (repoId: string | null) => void revalidateKeepingDraft({ repoId }),
      [revalidateKeepingDraft],
    ),
  };
}

function useDerivedSettings(
  loadedState: SettingsStateResponse | null,
  draft: EditableSettings | null,
  removedExtraArgs: Set<string>,
) {
  const operations = useMemo(
    () =>
      loadedState && draft
        ? buildSettingsOperations(loadedState.settings, draft, removedExtraArgs)
        : [],
    [loadedState, draft, removedExtraArgs],
  );
  const emptyOverwritePaths = useMemo(
    () => (draft ? collectEmptyOverwritePaths(draft) : []),
    [draft],
  );
  return { operations, emptyOverwritePaths };
}

function useControllerRefs(
  loadedState: SettingsStateResponse | null,
  selectedRepo: string | null,
  dirty: boolean,
) {
  const writeTokenRef = useRef<string | null>(null);
  const initializedRef = useRef(false);
  const draftMutationGenRef = useRef(0);
  const validateSeqRef = useRef(0);
  const loadedStateRef = useRef<SettingsStateResponse | null>(null);
  loadedStateRef.current = loadedState;
  const selectedRepoRef = useRef<string | null>(null);
  selectedRepoRef.current = selectedRepo;
  const dirtyRef = useRef(false);
  dirtyRef.current = dirty;
  return {
    writeTokenRef,
    initializedRef,
    draftMutationGenRef,
    validateSeqRef,
    loadedStateRef,
    selectedRepoRef,
    dirtyRef,
  };
}

export function useSettingsController(active: boolean) {
  const { setters, ...stateValues } = useSettingsStoreState();
  const { catalog, catalogGeneration, catalogRefreshing, loadCatalog } = useCatalogLoader();
  const { operations, emptyOverwritePaths } = useDerivedSettings(
    stateValues.loadedState,
    stateValues.draft,
    stateValues.removedExtraArgs,
  );
  const refs = useControllerRefs(
    stateValues.loadedState,
    stateValues.selectedRepo,
    operations.length > 0,
  );

  const loadInitial = useInitialSettingsLoader(
    active,
    setters,
    refs.writeTokenRef,
    refs.initializedRef,
    refs.draftMutationGenRef,
    refs.validateSeqRef,
    loadCatalog,
  );
  const revalidateKeepingDraft = useSettingsRevalidation({
    active,
    setters,
    ...refs,
    loadCatalog,
  });
  const { runValidate } = useValidateAction(
    stateValues.loadedState,
    stateValues.selectedRepo,
    setters,
    operations,
    refs.draftMutationGenRef,
    refs.validateSeqRef,
  );
  const { saving, runSave } = useSaveAction(
    stateValues.loadedState,
    stateValues.selectedRepo,
    setters,
    operations,
    refs.writeTokenRef,
    refs.draftMutationGenRef,
    refs.validateSeqRef,
  );
  const draftActions = useDraftActions(
    stateValues.loadedState,
    stateValues.selectedRepo,
    stateValues.externalConflict,
    setters,
    refs.loadedStateRef,
    refs.writeTokenRef,
    refs.draftMutationGenRef,
    refs.validateSeqRef,
  );
  const toolbarActions = useControllerToolbarActions({
    diffOpen: stateValues.diffOpen,
    selectedRepo: stateValues.selectedRepo,
    setters,
    draftMutationGenRef: refs.draftMutationGenRef,
    validateSeqRef: refs.validateSeqRef,
    runValidate,
    loadInitial,
    revalidateKeepingDraft,
    loadCatalog,
  });

  return {
    ...stateValues,
    ...draftActions,
    ...toolbarActions,
    catalog,
    catalogGeneration,
    catalogRefreshing,
    operations,
    emptyOverwritePaths,
    saving,
    runSave,
  };
}
