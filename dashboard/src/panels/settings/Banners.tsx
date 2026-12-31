import { useState } from 'react';

import type {
  DependentClear,
  ProtectionRestoreError,
  SettingsStateResponse,
  SettingsValidateResponse,
} from '../../data/settingsApi';
import { launcherButton } from '../../grammar/viewTabLook';
import {
  bannerBox,
  bannerStack,
  bannerTitle,
  barGroup,
  commandCode,
  diffPre,
  errorText,
  warningText,
} from './styles';
import type { ExternalConflictState } from './useSettingsController';

function OfflineBanner({
  state,
  onRefreshHost,
}: {
  state: SettingsStateResponse | null;
  onRefreshHost: () => void;
}) {
  if (!state || state.hostOnline) return null;
  return (
    <div role="status" className={bannerBox({ tone: 'warn' })} data-testid="settings-offline-banner">
      <div>
        <span className={bannerTitle({ tone: 'warn' })}>Read-only</span>
        <span>
          Host is offline — settings are locked until the host is back.
          {state.hostStatusDetail ? ` (${state.hostStatusDetail})` : ''}
        </span>
      </div>
      <button
        type="button"
        className={launcherButton({ selected: false })}
        onClick={onRefreshHost}
      >
        Refresh
      </button>
    </div>
  );
}

function LoadErrorBanner({ state }: { state: SettingsStateResponse | null }) {
  if (!state?.loadError) return null;
  return (
    <div role="alert" className={bannerBox({ tone: 'alarm' })} data-testid="settings-load-error">
      <div>
        <span className={bannerTitle({ tone: 'alarm' })}>Settings file could not be loaded</span>
        <span>
          {state.userPath}: {state.loadError}
        </span>
      </div>
    </div>
  );
}

function RestoreErrorBanner({ error }: { error: ProtectionRestoreError }) {
  const [copied, setCopied] = useState(false);
  const copyCommand = () => {
    if (navigator.clipboard?.writeText) {
      void navigator.clipboard.writeText(error.closeCommand).then(() => setCopied(true));
    }
  };
  return (
    <div role="alert" className={bannerBox({ tone: 'warn' })} data-testid="settings-restore-error">
      <div>
        <span className={bannerTitle({ tone: 'warn' })}>Saved · Protection restore warning</span>
        <span>
          Settings were saved, but directory protection could not be restored ({error.message};
          current {error.currentMode}, expected {error.expectedMode}). Run:
        </span>
        <div>
          <code className={commandCode} data-testid="settings-close-command">
            {error.closeCommand}
          </code>
        </div>
      </div>
      <button type="button" className={launcherButton({ selected: false })} onClick={copyCommand}>
        {copied ? 'Copied' : 'Copy command'}
      </button>
    </div>
  );
}

function ConflictBanner({
  conflict,
  onReload,
  onInspect,
}: {
  conflict: ExternalConflictState;
  onReload: () => void;
  onInspect: () => void;
}) {
  return (
    <div
      role="alert"
      className={bannerBox({ tone: 'alarm' })}
      data-testid="settings-conflict-banner"
    >
      <div>
        <span className={bannerTitle({ tone: 'alarm' })}>External modification conflict</span>
        <span>{conflict.detail} Your unsaved edits remain intact below.</span>
        {conflict.inspecting && conflict.freshState ? (
          <pre className={diffPre} data-testid="settings-fresh-state-preview">
            {JSON.stringify(conflict.freshState.settings, null, 2)}
          </pre>
        ) : null}
      </div>
      <div className={barGroup}>
        <button type="button" className={launcherButton({ selected: false })} onClick={onInspect}>
          {conflict.inspecting ? 'Hide fresh state' : 'Inspect fresh state'}
        </button>
        <button type="button" className={launcherButton({ selected: true })} onClick={onReload}>
          Reload from disk
        </button>
      </div>
    </div>
  );
}

function DeferredExtraArgsBanners({
  deferred,
  removedExtraArgs,
  onToggleRemoveExtraArgs,
}: {
  deferred: SettingsValidateResponse['deferredExtraArgsConflicts'];
  removedExtraArgs: ReadonlySet<string>;
  onToggleRemoveExtraArgs: (path: string, remove: boolean) => void;
}) {
  return (
    <>
      {deferred.map((conflict) => {
        const checked = removedExtraArgs.has(conflict.path);
        return (
          <div
            key={conflict.path}
            role="alert"
            className={bannerBox({ tone: 'warn' })}
            data-testid={`deferred-extra-args-banner-${conflict.role}`}
          >
            <div>
              <span className={bannerTitle({ tone: 'warn' })}>Preserved Claude extraArgs</span>
              <span>{conflict.message}</span>
            </div>
            <button
              type="button"
              className={launcherButton({ selected: checked })}
              onClick={() => onToggleRemoveExtraArgs(conflict.path, !checked)}
            >
              {checked ? 'Will remove extraArgs' : 'Confirm remove extraArgs'}
            </button>
          </div>
        );
      })}
    </>
  );
}

function ValidationBanner({
  validation,
  removedExtraArgs,
  onApplyClears,
  onToggleRemoveExtraArgs,
}: {
  validation: SettingsValidateResponse;
  removedExtraArgs: ReadonlySet<string>;
  onApplyClears: (clears: readonly DependentClear[]) => void;
  onToggleRemoveExtraArgs: (path: string, remove: boolean) => void;
}) {
  const errors = [...validation.fieldErrors, ...validation.catalogErrors];
  const warnings = validation.catalogWarnings;
  const clears = validation.dependentClears;
  if (!errors.length && !warnings.length && !clears.length && !validation.deferredExtraArgsConflicts.length) {
    return null;
  }
  return (
    <>
      {errors.length > 0 ? (
        <div
          role="alert"
          className={bannerBox({ tone: 'alarm' })}
          data-testid="settings-validation-errors"
        >
          <div>
            <span className={bannerTitle({ tone: 'alarm' })}>Validation errors</span>
            {errors.map((issue, idx) => (
              <div key={`${issue.path}-${issue.code}-${idx}`} className={errorText}>
                <strong>{issue.path}:</strong> {issue.message}
              </div>
            ))}
          </div>
          {clears.length > 0 ? (
            <button
              type="button"
              className={launcherButton({ selected: false })}
              onClick={() => onApplyClears(clears)}
            >
              Clear incompatible fields ({clears.length})
            </button>
          ) : null}
        </div>
      ) : null}
      <DeferredExtraArgsBanners
        deferred={validation.deferredExtraArgsConflicts}
        removedExtraArgs={removedExtraArgs}
        onToggleRemoveExtraArgs={onToggleRemoveExtraArgs}
      />
      {warnings.length > 0 ? (
        <div
          role="status"
          className={bannerBox({ tone: 'warn' })}
          data-testid="settings-validation-warnings"
        >
          <div>
            <span className={bannerTitle({ tone: 'warn' })}>Warnings</span>
            {warnings.map((issue, idx) => (
              <div key={`${issue.path}-${issue.code}-${idx}`} className={warningText}>
                <strong>{issue.path}:</strong> {issue.message}
              </div>
            ))}
          </div>
        </div>
      ) : null}
    </>
  );
}

function StatusNoticeBanners({
  durabilityWarning,
  errorNotice,
  saveNotice,
}: {
  durabilityWarning: string | null;
  errorNotice: string | null;
  saveNotice: string | null;
}) {
  return (
    <>
      {durabilityWarning ? (
        <div role="status" className={bannerBox({ tone: 'warn' })}>
          <span>{durabilityWarning}</span>
        </div>
      ) : null}
      {errorNotice ? (
        <div
          role="alert"
          className={bannerBox({ tone: 'alarm' })}
          data-testid="settings-error-notice"
        >
          <span>{errorNotice}</span>
        </div>
      ) : null}
      {saveNotice ? (
        <div
          role="status"
          className={bannerBox({ tone: 'live' })}
          data-testid="settings-save-notice"
        >
          <span>{saveNotice}</span>
        </div>
      ) : null}
    </>
  );
}

export function SettingsBanners({
  state,
  conflict,
  protectionRestoreError,
  durabilityWarning,
  saveNotice,
  errorNotice,
  validation,
  removedExtraArgs,
  onRefreshHost,
  onReloadFromDisk,
  onInspectFresh,
  onApplyClears,
  onToggleRemoveExtraArgs,
}: {
  state: SettingsStateResponse | null;
  conflict: ExternalConflictState | null;
  protectionRestoreError: ProtectionRestoreError | null;
  durabilityWarning: string | null;
  saveNotice: string | null;
  errorNotice: string | null;
  validation: SettingsValidateResponse | null;
  removedExtraArgs: ReadonlySet<string>;
  onRefreshHost: () => void;
  onReloadFromDisk: () => void;
  onInspectFresh: () => void;
  onApplyClears: (clears: readonly DependentClear[]) => void;
  onToggleRemoveExtraArgs: (path: string, remove: boolean) => void;
}) {
  return (
    <div className={bannerStack}>
      <OfflineBanner state={state} onRefreshHost={onRefreshHost} />
      <LoadErrorBanner state={state} />
      {conflict ? (
        <ConflictBanner
          conflict={conflict}
          onReload={onReloadFromDisk}
          onInspect={onInspectFresh}
        />
      ) : null}
      {protectionRestoreError ? <RestoreErrorBanner error={protectionRestoreError} /> : null}
      <StatusNoticeBanners
        durabilityWarning={durabilityWarning}
        errorNotice={errorNotice}
        saveNotice={saveNotice}
      />
      {validation ? (
        <ValidationBanner
          validation={validation}
          removedExtraArgs={removedExtraArgs}
          onApplyClears={onApplyClears}
          onToggleRemoveExtraArgs={onToggleRemoveExtraArgs}
        />
      ) : null}
    </div>
  );
}
