import { useEffect, useState } from 'react';

import type {
  EditableSettings,
  PreservedExtraArgs,
  SettingsStateResponse,
} from '../../data/settingsApi';
import { launcherButton } from '../../grammar/viewTabLook';
import { formatBytesHuman, type LocalFieldDraft } from './curatorPipelineModel';
import { focusControlByAriaLabel } from './DetailSubpage';
import { flatSwitchRow, hairlineGroup, literalChip } from './secondaryStyles';
import {
  barGroup,
  boundedNumericInput,
  chipRow,
  collapsibleToggle,
  errorText,
  fieldBox,
  fieldLabel,
  flowSection,
  formGrid,
  hintText,
  inlineInputRow,
  sectionHead,
  sectionTitle,
  singleColumnStack,
  statusChip,
  switchButton,
} from './styles';

type IntParseOutcome =
  | { ok: true; value: number | undefined }
  | { ok: false; error: string };

function parsePositiveIntText(raw: string): IntParseOutcome {
  const trimmed = raw.trim();
  if (!trimmed) return { ok: true, value: undefined };
  if (!/^\d+$/.test(trimmed)) return { ok: false, error: 'Must be a positive whole number.' };
  const parsed = Number.parseInt(trimmed, 10);
  if (!Number.isSafeInteger(parsed) || parsed < 1) {
    return { ok: false, error: 'Must be a positive integer (>= 1).' };
  }
  return { ok: true, value: parsed };
}

function PositiveIntWorkflowField({
  fieldKey,
  label,
  ariaLabel,
  hint,
  settingKey,
  placeholder,
  value,
  invalidDraft,
  disabled,
  onCommit,
  onInvalidChange,
}: {
  fieldKey: string;
  label: string;
  ariaLabel: string;
  hint: string;
  settingKey: string;
  placeholder: string;
  value: number | undefined;
  invalidDraft: LocalFieldDraft | undefined;
  disabled: boolean;
  onCommit: (next: number | undefined) => void;
  onInvalidChange: (key: string, next: LocalFieldDraft | null) => void;
}) {
  const syncedText = value === undefined ? '' : String(value);
  const displayText = invalidDraft ? invalidDraft.raw : syncedText;
  const error = invalidDraft?.error ?? null;

  const handleChange = (raw: string) => {
    const outcome = parsePositiveIntText(raw);
    if (!outcome.ok) {
      onInvalidChange(fieldKey, { raw, error: outcome.error });
      return;
    }
    onInvalidChange(fieldKey, null);
    onCommit(outcome.value);
  };

  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>{label}</span>
      <input
        type="text"
        inputMode="numeric"
        className={boundedNumericInput}
        aria-label={ariaLabel}
        placeholder={placeholder}
        disabled={disabled}
        value={displayText}
        onChange={(event) => handleChange(event.target.value)}
      />
      {error ? (
        <span role="alert" className={errorText} data-testid={`workflow-error-${fieldKey}`}>
          {error}
        </span>
      ) : (
        <span className={hintText}>
          {hint} · <code>{settingKey}</code>
        </span>
      )}
    </label>
  );
}

function collectExtraArgsPaths(preserved: PreservedExtraArgs): string[] {
  const paths: string[] = [];
  for (const [role, flags] of Object.entries(preserved.roles)) {
    paths.push(`orchestration.roles.${role}.extraArgs (${flags.join(', ')})`);
  }
  for (const [level, roles] of Object.entries(preserved.rolesPerLevel)) {
    for (const [role, flags] of Object.entries(roles)) {
      paths.push(`orchestration.rolesPerLevel.${level}.${role}.extraArgs (${flags.join(', ')})`);
    }
  }
  for (const [harness, flags] of Object.entries(preserved.harnesses)) {
    paths.push(`orchestration.harnesses.${harness}.extraArgs (${flags.join(', ')})`);
  }
  return paths.sort();
}

function PreservedKeyGroup({
  label,
  items,
  testId,
}: {
  label: string;
  items: string[];
  testId: string;
}) {
  if (items.length === 0) return null;
  return (
    <div className={hairlineGroup} data-testid={testId}>
      <span className={fieldLabel}>{label}</span>
      <div className={chipRow}>
        {items.map((item) => (
          <span key={item} className={literalChip}>
            {item}
          </span>
        ))}
      </div>
    </div>
  );
}

function PreservedDiskKeysDisclosure({ state }: { state: SettingsStateResponse }) {
  const [open, setOpen] = useState(false);
  const topLevel = state.preservedTopLevelKeys;
  const deferred = state.preservedDeferredKeys ?? [];
  const extraArgs = collectExtraArgsPaths(state.preservedExtraArgs);
  const unused = state.unusedKeys;
  const total = topLevel.length + deferred.length + extraArgs.length + unused.length;

  return (
    <section
      className={flowSection}
      aria-label="Preserved inert and deferred keys"
      data-testid="settings-preserved-keys-section"
    >
      <button
        type="button"
        className={collapsibleToggle}
        aria-expanded={open}
        data-testid="settings-preserved-keys-toggle"
        onClick={() => setOpen((cur) => !cur)}
      >
        <span className={barGroup}>
          <span>{open ? '▾' : '▸'} Preserved on disk</span>
          <span className={statusChip({ tone: 'quiet' })}>
            {total} {total === 1 ? 'key' : 'keys'}
          </span>
        </span>
        <span className={hintText}>{open ? 'Hide' : 'Inspect read-only keys'}</span>
      </button>
      {open ? (
        <div className={fieldBox} style={{ gap: '0.75rem' }} data-testid="settings-preserved-keys-body">
          <span className={hintText}>
            Untouched top-level, deferred, and inert keys (such as <code>languages</code>,{' '}
            <code>gateDelegation</code>, <code>concurrency</code>, <code>extraArgs</code>, and{' '}
            <code>$comment</code>) are preserved verbatim on every save without fake editable knobs.
          </span>
          {total === 0 ? (
            <span className={hintText}>
              No preserved top-level, deferred, extraArgs, or inert keys are currently present on
              disk.
            </span>
          ) : (
            <>
              <PreservedKeyGroup
                label="Top-level keys"
                items={topLevel}
                testId="preserved-top-level-keys"
              />
              <PreservedKeyGroup
                label="Deferred orchestration keys"
                items={deferred}
                testId="preserved-deferred-keys"
              />
              <PreservedKeyGroup
                label="Preserved Claude extraArgs"
                items={extraArgs}
                testId="preserved-extra-args-keys"
              />
              <PreservedKeyGroup
                label="Inert / unused orchestration keys"
                items={unused}
                testId="preserved-unused-keys"
              />
            </>
          )}
        </div>
      ) : null}
    </section>
  );
}

function ReviewAndMessagingGroup({
  draft,
  workflowDrafts,
  disabled,
  onUpdateDraft,
  onWorkflowDraftChange,
}: {
  draft: EditableSettings;
  workflowDrafts: Record<string, LocalFieldDraft>;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onWorkflowDraftChange: (key: string, next: LocalFieldDraft | null) => void;
}) {
  return (
    <div className={flowSection}>
      <div className={sectionHead}>
        <h2 className={sectionTitle}>Review &amp; Messaging</h2>
        <span className={statusChip({ tone: 'info' })}>per-use runtime-read</span>
      </div>
      <div className={formGrid}>
        <PositiveIntWorkflowField
          fieldKey="maxRounds"
          label="Max review rounds"
          ariaLabel="Max review rounds"
          hint="Default: 5 rounds per review stretch"
          settingKey="loops.defaults.maxRounds"
          placeholder="5 (default)"
          value={draft.loops.defaults?.maxRounds}
          invalidDraft={workflowDrafts.maxRounds}
          disabled={disabled}
          onCommit={(val) =>
            onUpdateDraft((next) => {
              if (!next.loops.defaults) next.loops.defaults = {};
              if (val === undefined) delete next.loops.defaults.maxRounds;
              else next.loops.defaults.maxRounds = val;
            })
          }
          onInvalidChange={onWorkflowDraftChange}
        />
        <PositiveIntWorkflowField
          fieldKey="roleMessageLimit"
          label="Role message limit"
          ariaLabel="Role message character limit"
          hint="Default: 1000 characters per role_message"
          settingKey="roleMessageLimit"
          placeholder="1000 (default)"
          value={draft.roleMessageLimit ?? undefined}
          invalidDraft={workflowDrafts.roleMessageLimit}
          disabled={disabled}
          onCommit={(val) =>
            onUpdateDraft((next) => {
              next.roleMessageLimit = val ?? null;
            })
          }
          onInvalidChange={onWorkflowDraftChange}
        />
      </div>
    </div>
  );
}

function LandingGroup({
  draft,
  workflowDrafts,
  disabled,
  onUpdateDraft,
  onWorkflowDraftChange,
}: {
  draft: EditableSettings;
  workflowDrafts: Record<string, LocalFieldDraft>;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onWorkflowDraftChange: (key: string, next: LocalFieldDraft | null) => void;
}) {
  return (
    <div className={flowSection}>
      <h2 className={sectionTitle}>Landing</h2>
      <PositiveIntWorkflowField
        fieldKey="commitCheckTimeoutSeconds"
        label="Commit check timeout (s)"
        ariaLabel="Commit check timeout seconds"
        hint="Default: 900 seconds for landing and code-sync commit checks"
        settingKey="landing.commitCheckTimeoutSeconds"
        placeholder="900 (default)"
        value={draft.landing.commitCheckTimeoutSeconds}
        invalidDraft={workflowDrafts.commitCheckTimeoutSeconds}
        disabled={disabled}
        onCommit={(val) =>
          onUpdateDraft((next) => {
            if (val === undefined) delete next.landing.commitCheckTimeoutSeconds;
            else next.landing.commitCheckTimeoutSeconds = val;
          })
        }
        onInvalidChange={onWorkflowDraftChange}
      />
    </div>
  );
}

function MemoryCapRow({
  memoryCapBytes,
  invalidDraft,
  disabled,
  onUpdateDraft,
  onWorkflowDraftChange,
}: {
  memoryCapBytes: number | undefined;
  invalidDraft: LocalFieldDraft | undefined;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onWorkflowDraftChange: (key: string, next: LocalFieldDraft | null) => void;
}) {
  const syncedText = memoryCapBytes === undefined ? '' : String(memoryCapBytes);
  const displayText = invalidDraft ? invalidDraft.raw : syncedText;
  const error = invalidDraft?.error ?? null;

  const handleChange = (raw: string) => {
    const outcome = parsePositiveIntText(raw);
    if (!outcome.ok) {
      onWorkflowDraftChange('memoryCapBytes', { raw, error: outcome.error });
      return;
    }
    onWorkflowDraftChange('memoryCapBytes', null);
    onUpdateDraft((next) => {
      if (outcome.value === undefined) delete next.qualityGate.memoryCapBytes;
      else next.qualityGate.memoryCapBytes = outcome.value;
    });
  };

  return (
    <div className={fieldBox}>
      <label htmlFor="settings-quality-memory-cap" className={fieldLabel}>
        Memory cap (bytes)
      </label>
      <div className={inlineInputRow}>
        <input
          id="settings-quality-memory-cap"
          type="text"
          inputMode="numeric"
          className={boundedNumericInput}
          aria-label="Quality gate memory cap in bytes"
          placeholder="Host-managed (unset)"
          disabled={disabled}
          value={displayText}
          onChange={(event) => handleChange(event.target.value)}
        />
        <span
          className={statusChip({ tone: memoryCapBytes ? 'info' : 'quiet' })}
          data-testid="quality-gate-memory-cap-readout"
        >
          {formatBytesHuman(memoryCapBytes)}
        </span>
        {memoryCapBytes !== undefined || invalidDraft !== undefined ? (
          <button
            type="button"
            className={launcherButton({ selected: false })}
            disabled={disabled}
            onClick={() => {
              onWorkflowDraftChange('memoryCapBytes', null);
              onUpdateDraft((next) => {
                delete next.qualityGate.memoryCapBytes;
              });
            }}
          >
            Clear cap
          </button>
        ) : null}
      </div>
      {error ? (
        <span role="alert" className={errorText} data-testid="workflow-error-memoryCapBytes">
          {error}
        </span>
      ) : (
        <span className={hintText}>
          Optional positive integer in bytes; leave empty for host-managed memory ·{' '}
          <code>qualityGate.memoryCapBytes</code>
        </span>
      )}
    </div>
  );
}

function QualityGateGroup({
  draft,
  baseSettings,
  workflowDrafts,
  disabled,
  onUpdateDraft,
  onWorkflowDraftChange,
}: {
  draft: EditableSettings;
  baseSettings: EditableSettings;
  workflowDrafts: Record<string, LocalFieldDraft>;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onWorkflowDraftChange: (key: string, next: LocalFieldDraft | null) => void;
}) {
  const masterFullCheck = Boolean(draft.qualityGate.masterFullCheck);
  const toggleMasterFullCheck = () => {
    const nextVal = !masterFullCheck;
    onUpdateDraft((next) => {
      if (!nextVal && baseSettings.qualityGate.masterFullCheck === undefined) {
        delete next.qualityGate.masterFullCheck;
      } else {
        next.qualityGate.masterFullCheck = nextVal;
      }
    });
  };
  return (
    <div className={flowSection}>
      <h2 className={sectionTitle}>Quality Gate</h2>
      <div className={flatSwitchRow}>
        <div className={fieldBox} style={{ gap: '0.18rem' }}>
          <span className={fieldLabel}>Master full-check gate</span>
          <span className={hintText}>
            Require an attested isolated Dagger full run for pre-PR previews and final master
            landings (user-layer only) · <code>qualityGate.masterFullCheck</code>
          </span>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={masterFullCheck}
          aria-label="Master full-check gate"
          className={switchButton({ checked: masterFullCheck })}
          disabled={disabled}
          onClick={toggleMasterFullCheck}
        >
          {masterFullCheck ? 'Enabled' : 'Off'}
        </button>
      </div>
      <MemoryCapRow
        memoryCapBytes={draft.qualityGate.memoryCapBytes}
        invalidDraft={workflowDrafts.memoryCapBytes}
        disabled={disabled}
        onUpdateDraft={onUpdateDraft}
        onWorkflowDraftChange={onWorkflowDraftChange}
      />
    </div>
  );
}

export function WorkflowQualitySection({
  draft,
  baseSettings,
  state,
  workflowDrafts,
  errorFocusRequest,
  disabled,
  onUpdateDraft,
  onWorkflowDraftChange,
}: {
  draft: EditableSettings;
  baseSettings: EditableSettings;
  state: SettingsStateResponse;
  workflowDrafts: Record<string, LocalFieldDraft>;
  errorFocusRequest?: { ariaLabel: string; seq: number } | null;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onWorkflowDraftChange: (key: string, next: LocalFieldDraft | null) => void;
}) {
  useEffect(() => {
    if (!errorFocusRequest) return;
    const timer = window.setTimeout(() => {
      focusControlByAriaLabel('settings-workflow-section', errorFocusRequest.ariaLabel);
    }, 0);
    return () => window.clearTimeout(timer);
  }, [errorFocusRequest]);

  return (
    <div className={singleColumnStack} data-testid="settings-workflow-section">
      <ReviewAndMessagingGroup
        draft={draft}
        workflowDrafts={workflowDrafts}
        disabled={disabled}
        onUpdateDraft={onUpdateDraft}
        onWorkflowDraftChange={onWorkflowDraftChange}
      />
      <LandingGroup
        draft={draft}
        workflowDrafts={workflowDrafts}
        disabled={disabled}
        onUpdateDraft={onUpdateDraft}
        onWorkflowDraftChange={onWorkflowDraftChange}
      />
      <QualityGateGroup
        draft={draft}
        baseSettings={baseSettings}
        workflowDrafts={workflowDrafts}
        disabled={disabled}
        onUpdateDraft={onUpdateDraft}
        onWorkflowDraftChange={onWorkflowDraftChange}
      />
      <PreservedDiskKeysDisclosure state={state} />
    </div>
  );
}
