import { useState } from 'react';

import type {
  AppSettingsPaseoRuntime,
  AppSettingsProjection,
  SettingsStateResponse,
} from '../../data/settingsApi';
import { launcherButton } from '../../grammar/viewTabLook';
import { formatBytesHuman } from './curatorPipelineModel';
import {
  commandRow,
  definitionDetail,
  definitionGrid,
  definitionTerm,
  literalChip,
  providerListRow,
} from './secondaryStyles';
import {
  barGroup,
  chipRow,
  commandCode,
  fieldBox,
  fieldLabel,
  flowSection,
  hintText,
  sectionHead,
  sectionTitle,
  singleColumnStack,
  statusChip,
} from './styles';

function CopyCommandRow({
  label,
  command,
  testId,
}: {
  label: string;
  command: string;
  testId: string;
}) {
  const [copied, setCopied] = useState(false);
  const copy = () => {
    if (navigator.clipboard?.writeText) {
      void navigator.clipboard
        .writeText(command)
        .then(() => setCopied(true))
        .catch(() => {});
    }
  };
  return (
    <div className={fieldBox}>
      <span className={fieldLabel}>{label}</span>
      <div className={commandRow}>
        <code className={commandCode} data-testid={testId}>
          {command}
        </code>
        <button
          type="button"
          className={launcherButton({ selected: false })}
          aria-label={`Copy ${label}`}
          onClick={copy}
        >
          {copied ? 'Copied' : 'Copy command'}
        </button>
      </div>
    </div>
  );
}

function ConfiguredProvidersSection({
  providers,
}: {
  providers: AppSettingsPaseoRuntime['providers'];
}) {
  const providerEntries = Object.entries(providers).sort(([a], [b]) => a.localeCompare(b));
  return (
    <section
      className={flowSection}
      aria-label="Configured providers"
      data-testid="installation-providers-section"
    >
      <div className={sectionHead}>
        <div className={barGroup}>
          <h2 className={sectionTitle}>Configured Providers</h2>
          <span className={statusChip({ tone: 'live' })}>Redacted</span>
        </div>
        <span className={hintText}>Environment variable names only; zero secret values</span>
      </div>
      {providerEntries.length === 0 ? (
        <span className={hintText}>No provider overrides declared.</span>
      ) : (
        <div>
          {providerEntries.map(([providerId, provider]) => (
            <div
              key={providerId}
              className={providerListRow}
              data-testid={`installation-provider-${providerId}`}
            >
              <strong>{providerId}</strong>
              <div className={chipRow}>
                {provider.envKeys.length === 0 ? (
                  <span className={hintText}>No env keys</span>
                ) : (
                  provider.envKeys.map((key) => (
                    <span key={key} className={literalChip}>
                      {key}
                    </span>
                  ))
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

function PaseoRuntimeSection({ runtime }: { runtime: AppSettingsPaseoRuntime | null }) {
  if (!runtime) {
    return (
      <section className={flowSection} data-testid="installation-paseo-runtime">
        <h2 className={sectionTitle}>Paseo Runtime</h2>
        <span className={hintText}>No paseoRuntime block configured in installation settings.</span>
      </section>
    );
  }

  return (
    <>
      <section className={flowSection} data-testid="installation-paseo-runtime">
        <div className={sectionHead}>
          <h2 className={sectionTitle}>Paseo Runtime</h2>
          <span className={statusChip({ tone: 'live' })}>redacted</span>
        </div>
        <dl className={definitionGrid}>
          <dt className={definitionTerm}>Listen</dt>
          <dd className={definitionDetail}>{runtime.listen ?? 'default'}</dd>
          <dt className={definitionTerm}>Home</dt>
          <dd className={definitionDetail}>{runtime.home ?? 'default'}</dd>
          <dt className={definitionTerm}>Install prefix</dt>
          <dd className={definitionDetail}>{runtime.installPrefix ?? 'default'}</dd>
          <dt className={definitionTerm}>Embed origins</dt>
          <dd className={definitionDetail}>
            {runtime.embed.length === 0 ? (
              <span className={hintText}>None configured</span>
            ) : (
              <div className={chipRow}>
                {runtime.embed.map((entry, idx) => (
                  <span key={`${entry.dashboardOrigin}-${idx}`} className={literalChip}>
                    {entry.dashboardOrigin} → {entry.frameBaseUrl}
                  </span>
                ))}
              </div>
            )}
          </dd>
        </dl>
      </section>
      <ConfiguredProvidersSection providers={runtime.providers} />
    </>
  );
}

function AppSettingsDetails({ appSettings }: { appSettings: AppSettingsProjection | undefined }) {
  return (
    <>
      <section
        className={flowSection}
        aria-label="Installation settings read-only summary"
        data-testid="settings-installation-section"
      >
        <div className={sectionHead}>
          <h2 className={sectionTitle}>Installation · agents-remember-settings.json</h2>
          <span className={statusChip({ tone: 'live' })}>Read-only · Redacted</span>
        </div>
        <span className={hintText}>
          Strictly allowlist-projected from installation settings. Provider secret values, commands,
          and headers never leave the backend.
        </span>
        {!appSettings ? (
          <span className={hintText}>Installation summary unavailable in this state payload.</span>
        ) : (
          <dl className={definitionGrid}>
            <dt className={definitionTerm}>Config path</dt>
            <dd className={definitionDetail}>{appSettings.configPath}</dd>
            <dt className={definitionTerm}>Coordination root</dt>
            <dd className={definitionDetail}>{appSettings.coordinationRoot}</dd>
            <dt className={definitionTerm}>Workspace root</dt>
            <dd className={definitionDetail}>{appSettings.workspaceRoot}</dd>
            <dt className={definitionTerm}>Registered repositories</dt>
            <dd className={definitionDetail}>
              {appSettings.repositories.length === 0 ? (
                <span className={hintText}>None registered</span>
              ) : (
                <div className={chipRow}>
                  {appSettings.repositories.map((repo) => (
                    <span key={repo} className={literalChip}>
                      {repo}
                    </span>
                  ))}
                </div>
              )}
            </dd>
            <dt className={definitionTerm}>Dashboard</dt>
            <dd className={definitionDetail}>
              port {appSettings.dashboard.port} · autoStart{' '}
              {appSettings.dashboard.autoStart ? 'enabled' : 'disabled'}
            </dd>
            <dt className={definitionTerm}>Tool logs</dt>
            <dd className={definitionDetail}>
              keep {appSettings.toolLog.keepDays} days · max{' '}
              {formatBytesHuman(appSettings.toolLog.maxBytes)} ({appSettings.toolLog.maxBytes} B) ·
              enclosure max {formatBytesHuman(appSettings.toolLog.enclosureMaxBytes)} (
              {appSettings.toolLog.enclosureMaxBytes} B)
            </dd>
          </dl>
        )}
      </section>
      {appSettings ? <PaseoRuntimeSection runtime={appSettings.paseoRuntime} /> : null}
    </>
  );
}

export function InstallationSection({ state }: { state: SettingsStateResponse }) {
  const { protection } = state;
  const closedAtRest = !protection.fileOpen && !protection.folderOpen;

  return (
    <div className={singleColumnStack} data-testid="settings-installation-column">
      <AppSettingsDetails appSettings={state.appSettings} />
      <section
        className={flowSection}
        aria-label="User settings file protection"
        data-testid="settings-protection-section"
      >
        <div className={sectionHead}>
          <h2 className={sectionTitle}>Protection &amp; Trust Boundary</h2>
          <span className={statusChip({ tone: closedAtRest ? 'live' : 'warn' })}>
            {closedAtRest ? 'Closed at rest (444/555)' : 'Open for writing'}
          </span>
        </div>
        <dl className={definitionGrid}>
          <dt className={definitionTerm}>User settings path</dt>
          <dd className={definitionDetail}>{protection.userPath}</dd>
          <dt className={definitionTerm}>File presence</dt>
          <dd className={definitionDetail}>
            {protection.fileExists ? 'Present on disk' : 'Not created yet'}
          </dd>
          <dt className={definitionTerm}>File mode</dt>
          <dd className={definitionDetail}>
            {protection.fileOpen ? 'Writable (open)' : 'Read-only (444 / closed)'}
          </dd>
          <dt className={definitionTerm}>Folder mode</dt>
          <dd className={definitionDetail}>
            {protection.folderOpen ? 'Writable (open)' : 'Entry-closed (555 / closed)'}
          </dd>
        </dl>
        <p className={hintText} style={{ margin: 0 }}>
          At rest, <code>settings.json</code> stays <code>444</code> inside a <code>555</code>{' '}
          folder; <code>POST /api/settings/user</code> transiently unlocks only the verified
          directory descriptor around a pre-moded atomic replace (0 ms writable window) and relocks
          in <code>finally</code>. Same-origin and runtime token checks defend against browser CSRF
          and accidental scripts (not hostile same-UID loopback processes), and{' '}
          <code>server_info.openUserSettings</code> reports any residual open folder.
        </p>
        <div className={fieldBox} style={{ gap: '0.65rem' }}>
          <CopyCommandRow
            label="Close protection command"
            command={protection.closeCommand}
            testId="installation-close-command"
          />
          <CopyCommandRow
            label="Manual edit unlock command"
            command={protection.editCommand}
            testId="installation-edit-command"
          />
        </div>
      </section>
    </div>
  );
}
