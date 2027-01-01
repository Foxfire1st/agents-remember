import type {
  SettingsStateResponse,
  SettingsValidateResponse,
} from '../../data/settingsApi';
import { SidebarToggle, type SidebarState } from '../../grammar/SidebarToggle';
import { launcherButton } from '../../grammar/viewTabLook';
import {
  barGroup,
  diffContainer,
  diffHeader,
  diffLine,
  diffPre,
  pathLabel,
  primarySaveButton,
  statusChip,
  stickyBar,
} from './styles';

function classifyDiffLine(line: string): 'add' | 'del' | 'hunk' | 'ctx' {
  if (line.startsWith('@@')) return 'hunk';
  if (line.startsWith('+') && !line.startsWith('+++')) return 'add';
  if (line.startsWith('-') && !line.startsWith('---')) return 'del';
  return 'ctx';
}

function ProtectionChip({ state }: { state: SettingsStateResponse }) {
  const locked = !state.protection.fileOpen && !state.protection.folderOpen;
  return (
    <span
      className={statusChip({ tone: locked ? 'live' : 'warn' })}
      data-testid="settings-protection-chip"
      title={
        locked
          ? 'User settings folder and file are protected read-only.'
          : `Unlocked — close with: ${state.protection.closeCommand}`
      }
    >
      {locked ? 'Protected' : 'Unlocked'}
    </span>
  );
}

function ActionBarStatus({
  rail,
  state,
}: {
  rail: SidebarState;
  state: SettingsStateResponse | null;
}) {
  const hostOnline = state?.hostOnline ?? false;
  return (
    <div className={barGroup}>
      <SidebarToggle
        side="left"
        open={rail.open}
        onToggle={rail.toggle}
        name="Settings sections sidebar"
        controls="settings-section-rail"
        testId="sidebar-toggle-settings-left"
      />
      <span className={pathLabel} data-testid="settings-user-path" title={state?.userPath ?? ''}>
        {state?.userPath ?? '~/.config/agents-remember/settings.json'}
      </span>
      {state ? (
        <>
          <span
            className={statusChip({ tone: hostOnline ? 'live' : 'alarm' })}
            data-testid="settings-host-chip"
          >
            {hostOnline ? 'Host: Online' : 'Host: Offline'}
          </span>
          <ProtectionChip state={state} />
        </>
      ) : null}
    </div>
  );
}

function ActionBarButtons({
  dirtyCount,
  canDiscard,
  canReviewDiff,
  canSave,
  saving,
  validating,
  diffOpen,
  onToggleDiff,
  onDiscard,
  onReload,
  onSave,
}: {
  dirtyCount: number;
  canDiscard: boolean;
  canReviewDiff: boolean;
  canSave: boolean;
  saving: boolean;
  validating: boolean;
  diffOpen: boolean;
  onToggleDiff: () => void;
  onDiscard: () => void;
  onReload: () => void;
  onSave: () => void;
}) {
  return (
    <div className={barGroup}>
      {dirtyCount > 0 ? (
        <span className={statusChip({ tone: 'warn' })} data-testid="settings-dirty-count">
          {dirtyCount} unsaved {dirtyCount === 1 ? 'change' : 'changes'}
        </span>
      ) : null}
      <button
        type="button"
        className={launcherButton({ selected: diffOpen })}
        disabled={!canReviewDiff || validating}
        aria-expanded={diffOpen}
        onClick={onToggleDiff}
      >
        {validating ? 'Validating…' : 'Review JSON diff'}
      </button>
      <button
        type="button"
        className={launcherButton({ selected: false })}
        disabled={!canDiscard || saving}
        onClick={onDiscard}
      >
        Discard
      </button>
      <button
        type="button"
        className={launcherButton({ selected: false })}
        disabled={saving}
        onClick={onReload}
      >
        Reload
      </button>
      <button
        type="button"
        className={primarySaveButton}
        disabled={!canSave || saving}
        onClick={onSave}
      >
        {saving ? 'Saving…' : 'Save'}
      </button>
    </div>
  );
}

export function SettingsActionBar({
  rail,
  state,
  dirtyCount,
  canDiscard,
  canSave,
  saving,
  validating,
  diffOpen,
  onToggleDiff,
  onDiscard,
  onReload,
  onSave,
}: {
  rail: SidebarState;
  state: SettingsStateResponse | null;
  dirtyCount: number;
  canDiscard?: boolean;
  canSave: boolean;
  saving: boolean;
  validating: boolean;
  diffOpen: boolean;
  onToggleDiff: () => void;
  onDiscard: () => void;
  onReload: () => void;
  onSave: () => void;
}) {
  const canReviewDiff = Boolean(state && !state.loadError);
  return (
    <header className={stickyBar} data-testid="settings-action-bar">
      <ActionBarStatus rail={rail} state={state} />
      <ActionBarButtons
        dirtyCount={dirtyCount}
        canDiscard={canDiscard ?? dirtyCount > 0}
        canReviewDiff={canReviewDiff}
        canSave={canSave}
        saving={saving}
        validating={validating}
        diffOpen={diffOpen}
        onToggleDiff={onToggleDiff}
        onDiscard={onDiscard}
        onReload={onReload}
        onSave={onSave}
      />
    </header>
  );
}

export function SettingsDiffPanel({
  open,
  validation,
  onClose,
}: {
  open: boolean;
  validation: SettingsValidateResponse | null;
  onClose: () => void;
}) {
  if (!open || !validation) return null;
  const lines = validation.diffText ? validation.diffText.split('\n') : [];
  return (
    <section
      className={diffContainer}
      aria-label="Settings JSON diff preview"
      data-testid="settings-diff-panel"
    >
      <div className={diffHeader}>
        <span>
          JSON Diff · {validation.changedPaths.length} changed{' '}
          {validation.changedPaths.length === 1 ? 'path' : 'paths'}
        </span>
        <button
          type="button"
          className={launcherButton({ selected: false })}
          onClick={onClose}
        >
          Hide diff
        </button>
      </div>
      <pre className={diffPre}>
        {lines.length > 0 ? (
          lines.map((line, index) => (
            <span key={index} className={diffLine({ kind: classifyDiffLine(line) })}>
              {line}
            </span>
          ))
        ) : (
          <span className={diffLine({ kind: 'ctx' })}>No effective JSON changes.</span>
        )}
      </pre>
    </section>
  );
}
