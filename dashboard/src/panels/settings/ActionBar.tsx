import { useEffect, useState, type RefObject } from 'react';

import type {
  SettingsStateResponse,
  SettingsValidateResponse,
} from '../../data/settingsApi';
import { launcherButton } from '../../grammar/viewTabLook';
import { truncateMiddlePath } from './model';
import { footerPathButton, srOnly } from './secondaryStyles';
import {
  barGroup,
  blockedHintButton,
  diffContainer,
  diffHeader,
  diffLine,
  diffPre,
  diffWrap,
  footerReassurance,
  hostDot,
  hostIndicator,
  primarySaveButton,
  protectionStatusBadge,
  statusFooter,
  statusFooterInner,
  unsavedPill,
  utilityBar,
  utilityButton,
  utilityCluster,
  utilityDivider,
} from './styles';
import type { SettingsCatalogSnapshot } from './useSettingsController';

function classifyDiffLine(line: string): 'add' | 'del' | 'hunk' | 'ctx' {
  if (line.startsWith('@@')) return 'hunk';
  if (line.startsWith('+') && !line.startsWith('+++')) return 'add';
  if (line.startsWith('-') && !line.startsWith('---')) return 'del';
  return 'ctx';
}

function formatCatalogStamp(catalog: SettingsCatalogSnapshot): string {
  const source = catalog.discovery.source;
  const readAt = catalog.discovery.readAt ? catalog.discovery.readAt.slice(11, 19) : 'never';
  return `Catalog: ${source} · ${readAt}`;
}

function LockIcon() {
  return (
    <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.4" aria-hidden="true">
      <rect x="3" y="7" width="10" height="7" rx="1.2" />
      <path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2" />
    </svg>
  );
}

function CopyIcon() {
  return (
    <svg
      viewBox="0 0 16 16"
      width="12"
      height="12"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.35"
      aria-hidden="true"
    >
      <rect x="5" y="5" width="8" height="8" rx="1" />
      <path d="M3 11V3h8" />
    </svg>
  );
}

function ProtectionStatus({ state }: { state: SettingsStateResponse }) {
  const locked = !state.protection.fileOpen && !state.protection.folderOpen;
  return (
    <span
      className={protectionStatusBadge({ locked })}
      data-testid="settings-protection-chip"
      title={
        locked
          ? 'Protected at rest (444/555) — Save atomically updates & relocks settings.json.'
          : `Unlocked — close with: ${state.protection.closeCommand}`
      }
    >
      <LockIcon />
      <span>{locked ? 'Protected at rest' : 'Unlocked'}</span>
    </span>
  );
}

export interface SettingsActionBarProps {
  state: SettingsStateResponse | null;
  catalog: SettingsCatalogSnapshot;
  catalogRefreshing: boolean;
  dirtyCount: number;
  canDiscard?: boolean;
  canSave: boolean;
  saveBlockedReason?: string | null;
  saving: boolean;
  validating: boolean;
  diffOpen: boolean;
  diffTriggerRef?: RefObject<HTMLButtonElement | null>;
  onRefreshCatalog: () => void;
  onToggleDiff: () => void;
  onDiscard: () => void;
  onReload: () => void;
  onSave: () => void;
  onJumpToError?: () => void;
}

function HostStatusCluster({ state }: { state: SettingsStateResponse | null }) {
  if (!state) return <div className={utilityCluster} />;
  return (
    <div className={utilityCluster}>
      <span
        className={hostIndicator({ online: state.hostOnline })}
        data-testid="settings-host-chip"
      >
        <span className={hostDot({ online: state.hostOnline })} aria-hidden="true" />
        <span>{state.hostOnline ? 'Host Online' : 'Host Offline'}</span>
      </span>
      <ProtectionStatus state={state} />
    </div>
  );
}

function saveButtonCopy(
  saving: boolean,
  dirtyCount: number,
  canSave: boolean,
  saveBlockedReason: string | null | undefined,
): { label: string; title: string } {
  const label = saving ? 'Saving…' : dirtyCount > 0 ? `Save all · ${dirtyCount}` : 'Save';
  const unit = dirtyCount === 1 ? 'change' : 'changes';
  const title =
    saveBlockedReason ??
    (canSave ? `Save ${dirtyCount} pending ${unit}` : 'No pending valid changes to save');
  return { label, title };
}

function SaveActionCluster({
  dirtyCount,
  canDiscard,
  canSave,
  saveBlockedReason,
  saving,
  onDiscard,
  onReload,
  onSave,
  onJumpToError,
}: Pick<
  SettingsActionBarProps,
  | 'dirtyCount'
  | 'canDiscard'
  | 'canSave'
  | 'saveBlockedReason'
  | 'saving'
  | 'onDiscard'
  | 'onReload'
  | 'onSave'
  | 'onJumpToError'
>) {
  const { label, title } = saveButtonCopy(saving, dirtyCount, canSave, saveBlockedReason);
  const showDiscard = Boolean(canDiscard ?? dirtyCount > 0);
  return (
    <>
      {dirtyCount > 0 ? (
        <span
          className={unsavedPill}
          data-testid="settings-dirty-count"
          aria-label={`${dirtyCount} unsaved ${dirtyCount === 1 ? 'change' : 'changes'}`}
        >
          {dirtyCount} unsaved
        </span>
      ) : null}
      {saveBlockedReason && onJumpToError ? (
        <button
          type="button"
          className={blockedHintButton}
          data-testid="settings-jump-to-error"
          title={saveBlockedReason}
          onClick={onJumpToError}
        >
          Fix error
        </button>
      ) : null}
      {showDiscard ? (
        <button
          type="button"
          className={utilityButton({ active: false })}
          disabled={saving}
          onClick={onDiscard}
        >
          Discard
        </button>
      ) : null}
      <button
        type="button"
        className={utilityButton({ active: false })}
        disabled={saving}
        onClick={onReload}
      >
        Reload
      </button>
      <button
        type="button"
        className={primarySaveButton({ ready: canSave && !saving })}
        disabled={!canSave || saving}
        title={title}
        onClick={onSave}
      >
        {label}
      </button>
    </>
  );
}

export function SettingsActionBar(props: SettingsActionBarProps) {
  const canReviewDiff = Boolean(props.state && !props.state.loadError);
  return (
    <div className={utilityBar} data-testid="settings-action-bar">
      <HostStatusCluster state={props.state} />
      <div className={utilityCluster}>
        <button
          type="button"
          className={utilityButton({ active: false })}
          aria-label="Refresh catalog"
          title={`Refresh host catalog (${formatCatalogStamp(props.catalog)})`}
          disabled={props.catalogRefreshing}
          onClick={props.onRefreshCatalog}
        >
          {props.catalogRefreshing ? 'Refreshing…' : 'Catalog ↻'}
        </button>
        <button
          ref={props.diffTriggerRef}
          type="button"
          className={utilityButton({ active: props.diffOpen })}
          disabled={!canReviewDiff || props.validating}
          aria-expanded={props.diffOpen}
          aria-controls="settings-diff-panel"
          onClick={props.onToggleDiff}
        >
          {props.validating ? 'Validating…' : 'Review JSON diff'}
        </button>
        <span className={utilityDivider} aria-hidden="true" />
        <SaveActionCluster
          dirtyCount={props.dirtyCount}
          canDiscard={props.canDiscard}
          canSave={props.canSave}
          saveBlockedReason={props.saveBlockedReason}
          saving={props.saving}
          onDiscard={props.onDiscard}
          onReload={props.onReload}
          onSave={props.onSave}
          onJumpToError={props.onJumpToError}
        />
      </div>
    </div>
  );
}

export function SettingsDiffPanel({
  active = true,
  open,
  validation,
  onClose,
}: {
  active?: boolean;
  open: boolean;
  validation: SettingsValidateResponse | null;
  onClose: () => void;
}) {
  useEffect(() => {
    if (!active || !open) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [active, open, onClose]);

  if (!open || !validation) return null;
  const lines = validation.diffText ? validation.diffText.split('\n') : [];
  return (
    <div className={diffWrap}>
      <section
        id="settings-diff-panel"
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
    </div>
  );
}

export function SettingsFooter({
  state,
  catalog,
  narrow = false,
}: {
  state: SettingsStateResponse | null;
  catalog: SettingsCatalogSnapshot;
  narrow?: boolean;
}) {
  const [copied, setCopied] = useState(false);
  const fullPath = state?.userPath ?? '~/.config/agents-remember/settings.json';
  const displayPath = truncateMiddlePath(fullPath, narrow ? 32 : 56);
  const locked = state ? !state.protection.fileOpen && !state.protection.folderOpen : true;

  useEffect(() => {
    if (!copied) return;
    const timer = window.setTimeout(() => setCopied(false), 1800);
    return () => window.clearTimeout(timer);
  }, [copied]);

  const copyPath = () => {
    if (navigator.clipboard?.writeText) {
      void navigator.clipboard
        .writeText(fullPath)
        .then(() => setCopied(true))
        .catch(() => {});
    }
  };

  return (
    <footer className={statusFooter} data-testid="settings-footer">
      <div className={statusFooterInner}>
        <div className={barGroup} style={{ maxWidth: '100%' }}>
          <button
            type="button"
            className={footerPathButton}
            data-testid="settings-user-path"
            title={fullPath}
            onClick={copyPath}
          >
            <span>{displayPath}</span>
            <CopyIcon />
            {copied ? <span>Copied</span> : null}
            <span className={srOnly}>
              {displayPath !== fullPath ? ` (copy full path ${fullPath})` : ' (copy path)'}
            </span>
          </button>
          <span className={footerReassurance}>
            <span aria-hidden="true">·</span>
            <span>
              {locked
                ? 'Protected at rest (444/555) — Save atomically updates & relocks'
                : 'Unlocked at rest — close protection via Installation tab command'}
            </span>
          </span>
        </div>
        <span data-testid="settings-catalog-freshness">{formatCatalogStamp(catalog)}</span>
      </div>
    </footer>
  );
}
