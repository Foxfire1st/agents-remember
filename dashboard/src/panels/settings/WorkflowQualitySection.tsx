import type {
  EditableSettings,
  PreservedExtraArgs,
  SettingsStateResponse,
} from '../../data/settingsApi';
import { launcherButton } from '../../grammar/viewTabLook';
import { formatBytesHuman, type LocalFieldDraft } from './curatorPipelineModel';
import { literalChip, switchFieldRow } from './secondaryStyles';
import {
  chipRow,
  errorText,
  fieldBox,
  fieldLabel,
  formGrid,
  hintText,
  inlineInputRow,
  sectionCard,
  sectionHead,
  sectionTitle,
  statusChip,
  switchButton,
  textInput,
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
        className={textInput}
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
        <span className={hintText}>{hint}</span>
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
    <div className={fieldBox} data-testid={testId}>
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

function PreservedDiskKeysCard({ state }: { state: SettingsStateResponse }) {
  const topLevel = state.preservedTopLevelKeys;
  const deferred = state.preservedDeferredKeys ?? [];
  const extraArgs = collectExtraArgsPaths(state.preservedExtraArgs);
  const unused = state.unusedKeys;
  const total = topLevel.length + deferred.length + extraArgs.length + unused.length;

  return (
    <section
      className={sectionCard}
      aria-label="Preserved inert and deferred keys"
      data-testid="settings-preserved-keys-section"
    >
      <div className={sectionHead}>
        <h3 className={sectionTitle}>Preserved On Disk (Read-Only Disclosure)</h3>
        <span className={statusChip({ tone: 'quiet' })}>
          {total} {total === 1 ? 'entry' : 'entries'}
        </span>
      </div>
      <span className={hintText}>
        Untouched top-level, deferred, and inert keys (such as <code>languages</code>,{' '}
        <code>gateDelegation</code>, <code>concurrency</code>, <code>extraArgs</code>, and{' '}
        <code>$comment</code>) are preserved verbatim on every save without fake editable knobs.
      </span>
      {total === 0 ? (
        <span className={hintText}>
          No preserved top-level, deferred, extraArgs, or inert keys are currently present on disk.
        </span>
      ) : (
        <>
          <PreservedKeyGroup
            label="Top-Level Keys"
            items={topLevel}
            testId="preserved-top-level-keys"
          />
          <PreservedKeyGroup
            label="Deferred Orchestration Keys"
            items={deferred}
            testId="preserved-deferred-keys"
          />
          <PreservedKeyGroup
            label="Preserved Claude extraArgs"
            items={extraArgs}
            testId="preserved-extra-args-keys"
          />
          <PreservedKeyGroup
            label="Inert / Unused Orchestration Keys"
            items={unused}
            testId="preserved-unused-keys"
          />
        </>
      )}
    </section>
  );
}

function WorkflowNumericFields({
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
    <div className={formGrid}>
      <PositiveIntWorkflowField
        fieldKey="maxRounds"
        label="Max Review Rounds · loops.defaults.maxRounds"
        ariaLabel="Max review rounds"
        hint="Default: 5 rounds per review stretch."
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
        label="Role Message Limit · roleMessageLimit"
        ariaLabel="Role message character limit"
        hint="Default: 1000 characters per role_message text."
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
      <PositiveIntWorkflowField
        fieldKey="commitCheckTimeoutSeconds"
        label="Commit Check Timeout (s) · landing.commitCheckTimeoutSeconds"
        ariaLabel="Commit check timeout seconds"
        hint="Default: 900 seconds for landing and code-sync commit checks."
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

function MasterFullCheckToggle({
  checked,
  disabled,
  onToggle,
}: {
  checked: boolean;
  disabled: boolean;
  onToggle: () => void;
}) {
  return (
    <div className={switchFieldRow}>
      <div>
        <span className={fieldLabel}>
          Master Full-Check Gate (orchestration.qualityGate.masterFullCheck)
        </span>
        <div className={hintText}>
          Default: false (user-layer only). When enabled, pre-PR previews and final master landings
          require an attested isolated Dagger full run.
        </div>
      </div>
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        aria-label="Master full-check gate"
        className={switchButton({ checked })}
        disabled={disabled}
        onClick={onToggle}
      >
        {checked ? 'Enabled' : 'Off'}
      </button>
    </div>
  );
}

function QualityGateFields({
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
  const memoryCapBytes = draft.qualityGate.memoryCapBytes;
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
    <>
      <MasterFullCheckToggle
        checked={masterFullCheck}
        disabled={disabled}
        onToggle={toggleMasterFullCheck}
      />
      <div className={fieldBox}>
        <div className={inlineInputRow}>
          <PositiveIntWorkflowField
            fieldKey="memoryCapBytes"
            label="Full Quality Gate Memory Cap Bytes (orchestration.qualityGate.memoryCapBytes)"
            ariaLabel="Quality gate memory cap in bytes"
            hint="Optional positive integer in bytes; leave empty for host-managed memory."
            placeholder="Host-managed (unset)"
            value={memoryCapBytes}
            invalidDraft={workflowDrafts.memoryCapBytes}
            disabled={disabled}
            onCommit={(val) =>
              onUpdateDraft((next) => {
                if (val === undefined) delete next.qualityGate.memoryCapBytes;
                else next.qualityGate.memoryCapBytes = val;
              })
            }
            onInvalidChange={onWorkflowDraftChange}
          />
          {memoryCapBytes !== undefined || workflowDrafts.memoryCapBytes !== undefined ? (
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
        <span className={hintText} data-testid="quality-gate-memory-cap-readout">
          Readable cap: <strong>{formatBytesHuman(memoryCapBytes)}</strong>
        </span>
      </div>
    </>
  );
}

export function WorkflowQualitySection({
  draft,
  baseSettings,
  state,
  workflowDrafts,
  disabled,
  onUpdateDraft,
  onWorkflowDraftChange,
}: {
  draft: EditableSettings;
  baseSettings: EditableSettings;
  state: SettingsStateResponse;
  workflowDrafts: Record<string, LocalFieldDraft>;
  disabled: boolean;
  onUpdateDraft: (mutator: (next: EditableSettings) => void) => void;
  onWorkflowDraftChange: (key: string, next: LocalFieldDraft | null) => void;
}) {
  return (
    <>
      <section
        className={sectionCard}
        aria-label="Workflow and Quality Gates"
        data-testid="settings-workflow-section"
      >
        <div className={sectionHead}>
          <h2 className={sectionTitle}>Workflow &amp; Quality Gates</h2>
          <span className={statusChip({ tone: 'info' })}>per-use runtime-read</span>
        </div>
        <WorkflowNumericFields
          draft={draft}
          workflowDrafts={workflowDrafts}
          disabled={disabled}
          onUpdateDraft={onUpdateDraft}
          onWorkflowDraftChange={onWorkflowDraftChange}
        />
        <QualityGateFields
          draft={draft}
          baseSettings={baseSettings}
          workflowDrafts={workflowDrafts}
          disabled={disabled}
          onUpdateDraft={onUpdateDraft}
          onWorkflowDraftChange={onWorkflowDraftChange}
        />
      </section>
      <PreservedDiskKeysCard state={state} />
    </>
  );
}
