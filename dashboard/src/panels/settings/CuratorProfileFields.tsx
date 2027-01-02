import { useEffect, useRef, useState } from 'react';

import type { RoleAgentChoice } from '../../data/paseoCatalog';
import type {
  CuratorProfileSettings,
  StructuredOutputMode,
} from '../../data/settingsApi';
import { launcherButton, launcherSelect } from '../../grammar/viewTabLook';
import {
  HostSeatFields,
  PositiveIntInput,
  TimeoutInput,
  updateProfileField,
} from './CuratorHostSeatFields';
import { useErrorAwareDisclosure } from './DetailSubpage';
import {
  computePromptBudgetReadout,
  curateCheckCommand,
  DEFAULT_MAX_ITEMS_OPENAI,
  DEFAULT_TIMEOUT_SECONDS,
  isValidEnvVarName,
  parseExtraBodyJson,
  PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS,
  STRUCTURED_OUTPUT_MODES,
  type LocalFieldDraft,
} from './curatorPipelineModel';
import {
  codeTextarea,
  commandRow,
  hairlineGroup,
  quietReadoutBlock,
} from './secondaryStyles';
import {
  collapsibleToggle,
  commandCode,
  errorText,
  fieldBox,
  fieldLabel,
  formGrid,
  hintText,
  sectionTitle,
  statusChip,
  textInput,
} from './styles';

function PromptBudgetBanner({ profile }: { profile: CuratorProfileSettings }) {
  const readout = computePromptBudgetReadout(profile);
  const maxSource = profile.maxTokens !== undefined ? 'explicit' : 'auto from maxContext';
  return (
    <div className={quietReadoutBlock} data-testid="curator-effective-max-tokens">
      <span className={fieldLabel}>Computed token budget</span>
      <span className={hintText}>
        effective_max_tokens: <strong>{readout.effectiveMaxTokens.toLocaleString()}</strong> (
        {maxSource})
        {profile.kind === 'host_seat'
          ? ` · harnessOverhead: ${readout.overhead.toLocaleString()}`
          : ''}
        {` · protocol margin: ${PROTOCOL_AND_TOKENIZER_MARGIN_TOKENS.toLocaleString()}`}
        {readout.budget !== null ? (
          <>
            {' · '}prompt budget: <strong>{readout.budget.toLocaleString()}</strong> tokens
          </>
        ) : null}
      </span>
      {readout.error ? (
        <span role="alert" className={errorText} data-testid="curator-prompt-budget-error">
          {readout.error}
        </span>
      ) : null}
    </div>
  );
}

function CliCheckRow({ profileId }: { profileId: string }) {
  const [copied, setCopied] = useState(false);
  const command = curateCheckCommand(profileId);
  useEffect(() => {
    setCopied(false);
  }, [command]);
  const copy = () => {
    if (navigator.clipboard?.writeText) {
      void navigator.clipboard
        .writeText(command)
        .then(() => setCopied(true))
        .catch(() => {});
    }
  };
  return (
    <div className={hairlineGroup}>
      <span className={sectionTitle}>CLI Preflight Check</span>
      <div className={commandRow}>
        <code className={commandCode} data-testid="curator-cli-check-command">
          {command}
        </code>
        <button type="button" className={launcherButton({ selected: false })} onClick={copy}>
          {copied ? 'Copied' : 'Copy command'}
        </button>
      </div>
      <span className={hintText}>
        Run in a terminal; the browser never triggers outbound profile probes.
      </span>
    </div>
  );
}

function ExtraBodyEditor({
  profileId,
  extraBody,
  invalidDraft,
  resetGeneration,
  disabled,
  onChange,
  onExtraBodyDraftChange,
}: {
  profileId: string;
  extraBody: Record<string, unknown> | undefined;
  invalidDraft: LocalFieldDraft | undefined;
  resetGeneration: number;
  disabled: boolean;
  onChange: (next: Record<string, unknown> | undefined) => void;
  onExtraBodyDraftChange: (profileId: string, next: LocalFieldDraft | null) => void;
}) {
  const serialized =
    extraBody && Object.keys(extraBody).length > 0 ? JSON.stringify(extraBody, null, 2) : '';
  const [text, setText] = useState(() => (invalidDraft ? invalidDraft.raw : serialized));
  const lastProfileIdRef = useRef(profileId);
  const lastSerializedRef = useRef(serialized);
  const lastResetGenRef = useRef(resetGeneration);

  useEffect(() => {
    const contextChanged =
      lastProfileIdRef.current !== profileId ||
      lastResetGenRef.current !== resetGeneration ||
      lastSerializedRef.current !== serialized;
    if (!contextChanged) return;
    lastProfileIdRef.current = profileId;
    lastResetGenRef.current = resetGeneration;
    lastSerializedRef.current = serialized;
    setText(invalidDraft ? invalidDraft.raw : serialized);
  }, [invalidDraft, profileId, resetGeneration, serialized]);

  const handleTextChange = (nextText: string) => {
    setText(nextText);
    const parsed = parseExtraBodyJson(nextText);
    if (!parsed.ok) {
      onExtraBodyDraftChange(profileId, { raw: nextText, error: parsed.error });
      return;
    }
    onExtraBodyDraftChange(profileId, null);
    const nextSerialized = parsed.value ? JSON.stringify(parsed.value, null, 2) : '';
    lastSerializedRef.current = nextSerialized;
    onChange(parsed.value);
  };

  const error = invalidDraft?.error ?? null;
  const displayText = invalidDraft ? invalidDraft.raw : text;

  return (
    <label className={fieldBox}>
      <span className={fieldLabel}>Extra request body (JSON)</span>
      <textarea
        className={codeTextarea}
        aria-label="Profile extraBody JSON"
        disabled={disabled}
        placeholder='{"temperature": 0}'
        value={displayText}
        onChange={(event) => handleTextChange(event.target.value)}
      />
      {error ? (
        <span role="alert" className={errorText} data-testid="curator-extrabody-error">
          {error}
        </span>
      ) : (
        <span className={hintText}>Optional JSON object merged into completion requests.</span>
      )}
    </label>
  );
}

function isOpenAiAdvancedPopulated(
  profile: CuratorProfileSettings,
  invalidExtraBodyDraft: LocalFieldDraft | undefined,
): boolean {
  const hasExtraBody = Boolean(profile.extraBody && Object.keys(profile.extraBody).length > 0);
  const hasCustomTimeout =
    profile.timeoutSeconds !== undefined && profile.timeoutSeconds !== DEFAULT_TIMEOUT_SECONDS;
  return hasExtraBody || hasCustomTimeout || Boolean(invalidExtraBodyDraft);
}

function OpenAiAdvancedDisclosure({
  profileId,
  profile,
  invalidExtraBodyDraft,
  resetGeneration,
  forceOpenSeq,
  disabled,
  onChange,
  onExtraBodyDraftChange,
}: {
  profileId: string;
  profile: CuratorProfileSettings;
  invalidExtraBodyDraft: LocalFieldDraft | undefined;
  resetGeneration: number;
  forceOpenSeq?: number;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
  onExtraBodyDraftChange: (profileId: string, next: LocalFieldDraft | null) => void;
}) {
  const populated = isOpenAiAdvancedPopulated(profile, invalidExtraBodyDraft);
  const hasError = Boolean(invalidExtraBodyDraft);
  const [open, toggleOpen] = useErrorAwareDisclosure(
    `${profileId}:${resetGeneration}`,
    hasError,
    forceOpenSeq,
  );

  return (
    <div className={hairlineGroup} data-testid="curator-profile-advanced">
      <button
        type="button"
        className={collapsibleToggle}
        aria-expanded={open}
        data-testid="curator-profile-advanced-toggle"
        onClick={toggleOpen}
      >
        <span>{open ? '▾' : '▸'} Advanced (Extra request body &amp; timeout)</span>
        {!open && populated ? (
          <span className={statusChip({ tone: hasError ? 'alarm' : 'quiet' })}>
            {hasError ? 'error' : 'configured'}
          </span>
        ) : null}
      </button>
      {open ? (
        <div className={fieldBox} style={{ gap: '0.75rem' }}>
          <TimeoutInput
            value={profile.timeoutSeconds}
            defaultSeconds={DEFAULT_TIMEOUT_SECONDS}
            disabled={disabled}
            onChange={(val) => onChange(updateProfileField(profile, 'timeoutSeconds', val))}
          />
          <ExtraBodyEditor
            profileId={profileId}
            extraBody={profile.extraBody}
            invalidDraft={invalidExtraBodyDraft}
            resetGeneration={resetGeneration}
            disabled={disabled}
            onChange={(nextBody) => onChange(updateProfileField(profile, 'extraBody', nextBody))}
            onExtraBodyDraftChange={onExtraBodyDraftChange}
          />
        </div>
      ) : null}
    </div>
  );
}

function OpenAiAuthAndOutputRow({
  profile,
  disabled,
  onChange,
}: {
  profile: CuratorProfileSettings;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
}) {
  const apiKeyEnv = profile.apiKeyEnv ?? '';
  const invalidEnv = Boolean(apiKeyEnv) && !isValidEnvVarName(apiKeyEnv);
  return (
    <>
      <label className={fieldBox}>
        <span className={fieldLabel}>API key env var</span>
        <input
          type="text"
          className={textInput}
          aria-label="Profile apiKeyEnv"
          placeholder="OPENAI_API_KEY"
          disabled={disabled}
          value={apiKeyEnv}
          onChange={(event) => onChange(updateProfileField(profile, 'apiKeyEnv', event.target.value))}
        />
        {invalidEnv ? (
          <span role="alert" className={errorText} data-testid="curator-apikeyenv-error">
            Must be an environment variable name matching [A-Za-z_][A-Za-z0-9_]* — never an inline
            secret.
          </span>
        ) : (
          <span className={hintText}>Environment variable name only; never store secrets.</span>
        )}
      </label>
      <label className={fieldBox}>
        <span className={fieldLabel}>Structured output</span>
        <select
          className={launcherSelect}
          aria-label="Profile structuredOutput"
          disabled={disabled}
          value={profile.structuredOutput ?? 'json_schema'}
          onChange={(event) =>
            onChange(
              updateProfileField(
                profile,
                'structuredOutput',
                event.target.value as StructuredOutputMode,
              ),
            )
          }
        >
          {STRUCTURED_OUTPUT_MODES.map((mode) => (
            <option key={mode} value={mode}>
              {mode}
            </option>
          ))}
        </select>
      </label>
    </>
  );
}

function OpenAiConnectionGroup({
  profile,
  disabled,
  onChange,
}: {
  profile: CuratorProfileSettings;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
}) {
  return (
    <div className={fieldBox} style={{ gap: '0.6rem' }}>
      <span className={sectionTitle}>Connection</span>
      <div className={formGrid}>
        <label className={fieldBox}>
          <span className={fieldLabel}>Base URL</span>
          <input
            type="text"
            className={textInput}
            aria-label="Profile baseUrl"
            placeholder="http://127.0.0.1:8080/v1"
            disabled={disabled}
            value={profile.baseUrl ?? ''}
            onChange={(event) => onChange(updateProfileField(profile, 'baseUrl', event.target.value))}
          />
        </label>
        <label className={fieldBox}>
          <span className={fieldLabel}>Model</span>
          <input
            type="text"
            className={textInput}
            aria-label="Profile model"
            placeholder="qwen3-coder"
            disabled={disabled}
            value={profile.model ?? ''}
            onChange={(event) => onChange(updateProfileField(profile, 'model', event.target.value))}
          />
        </label>
        <OpenAiAuthAndOutputRow profile={profile} disabled={disabled} onChange={onChange} />
      </div>
    </div>
  );
}

function OpenAiBudgetGroup({
  profile,
  disabled,
  onChange,
}: {
  profile: CuratorProfileSettings;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
}) {
  const effMax = computePromptBudgetReadout(profile).effectiveMaxTokens;
  return (
    <div className={hairlineGroup}>
      <span className={sectionTitle}>Prompt &amp; Token Budget</span>
      <div className={formGrid}>
        <PositiveIntInput
          label="Max context"
          ariaLabel="Profile maxContext"
          value={profile.maxContext}
          placeholder="131072"
          disabled={disabled}
          onChange={(val) => onChange(updateProfileField(profile, 'maxContext', val))}
        />
        <PositiveIntInput
          label="Max tokens"
          ariaLabel="Profile maxTokens"
          value={profile.maxTokens}
          placeholder={`${effMax} (auto)`}
          disabled={disabled}
          onChange={(val) => onChange(updateProfileField(profile, 'maxTokens', val))}
        />
        <PositiveIntInput
          label="Max items per batch"
          ariaLabel="Profile maxItemsPerBatch"
          value={profile.maxItemsPerBatch}
          placeholder={`${DEFAULT_MAX_ITEMS_OPENAI} (default)`}
          disabled={disabled}
          onChange={(val) => onChange(updateProfileField(profile, 'maxItemsPerBatch', val))}
        />
      </div>
      <PromptBudgetBanner profile={profile} />
    </div>
  );
}

interface OpenAiCompatibleFieldsProps {
  profileId: string;
  profile: CuratorProfileSettings;
  invalidExtraBodyDraft: LocalFieldDraft | undefined;
  resetGeneration: number;
  advancedForceOpenSeq?: number;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
  onExtraBodyDraftChange: (profileId: string, next: LocalFieldDraft | null) => void;
}

function OpenAiCompatibleFields(props: OpenAiCompatibleFieldsProps) {
  return (
    <>
      <OpenAiConnectionGroup
        profile={props.profile}
        disabled={props.disabled}
        onChange={props.onChange}
      />
      <OpenAiBudgetGroup
        profile={props.profile}
        disabled={props.disabled}
        onChange={props.onChange}
      />
      <OpenAiAdvancedDisclosure
        profileId={props.profileId}
        profile={props.profile}
        invalidExtraBodyDraft={props.invalidExtraBodyDraft}
        resetGeneration={props.resetGeneration}
        forceOpenSeq={props.advancedForceOpenSeq}
        disabled={props.disabled}
        onChange={props.onChange}
        onExtraBodyDraftChange={props.onExtraBodyDraftChange}
      />
    </>
  );
}

export interface CuratorProfileFieldsProps {
  profileId: string;
  profile: CuratorProfileSettings;
  agents: RoleAgentChoice[];
  customHarnesses: Record<string, Record<string, never>>;
  invalidExtraBodyDraft: LocalFieldDraft | undefined;
  resetGeneration: number;
  advancedForceOpenSeq?: number;
  disabled: boolean;
  onChange: (next: CuratorProfileSettings) => void;
  onExtraBodyDraftChange: (profileId: string, next: LocalFieldDraft | null) => void;
}

export function CuratorProfileFields(props: CuratorProfileFieldsProps) {
  const { profileId, profile, disabled } = props;
  return (
    <>
      {profile.kind === 'openai_compatible' ? (
        <OpenAiCompatibleFields
          profileId={profileId}
          profile={profile}
          invalidExtraBodyDraft={props.invalidExtraBodyDraft}
          resetGeneration={props.resetGeneration}
          advancedForceOpenSeq={props.advancedForceOpenSeq}
          disabled={disabled}
          onChange={props.onChange}
          onExtraBodyDraftChange={props.onExtraBodyDraftChange}
        />
      ) : (
        <>
          <HostSeatFields
            profile={profile}
            agents={props.agents}
            customHarnesses={props.customHarnesses}
            defaultTimeoutSeconds={DEFAULT_TIMEOUT_SECONDS}
            disabled={disabled}
            onChange={props.onChange}
          />
          <PromptBudgetBanner profile={profile} />
        </>
      )}
      <CliCheckRow profileId={profileId} />
    </>
  );
}
