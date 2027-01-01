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
  hairlineGroup,
  installationSplitGrid,
  literalChip,
  subCard,
} from './secondaryStyles';
import {
  barGroup,
  cardBody,
  cardHeaderBar,
  chipRow,
  commandCode,
  fieldBox,
  fieldLabel,
  hintText,
  paneScrollColumn,
  sectionCard,
  sectionHead,
  sectionTitle,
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

function PaseoRuntimeSummary({ runtime }: { runtime: AppSettingsPaseoRuntime | null }) {
  if (!runtime) {
    return (
      <div className={subCard} data-testid="installation-paseo-runtime">
        <span className={sectionTitle}>Paseo Runtime</span>
        <span className={hintText}>No paseoRuntime block configured in installation settings.</span>
      </div>
    );
  }
  const providerEntries = Object.entries(runtime.providers).sort(([a], [b]) => a.localeCompare(b));

  return (
    <div className={subCard} data-testid="installation-paseo-runtime">
      <div className={sectionHead}>
        <span className={sectionTitle}>Paseo Runtime</span>
        <span className={statusChip({ tone: 'live' })}>redacted</span>
      </div>
      <dl className={definitionGrid}>
        <dt className={definitionTerm}>Listen</dt>
        <dd className={definitionDetail}>{runtime.listen ?? 'default'}</dd>
        <dt className={definitionTerm}>Home</dt>
        <dd className={definitionDetail}>{runtime.home ?? 'default'}</dd>
        <dt className={definitionTerm}>Install Prefix</dt>
        <dd className={definitionDetail}>{runtime.installPrefix ?? 'default'}</dd>
        <dt className={definitionTerm}>Embed Origins</dt>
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
      <div className={hairlineGroup}>
        <span className={fieldLabel}>Configured Providers (Environment Variable Names Only)</span>
        {providerEntries.length === 0 ? (
          <span className={hintText}>No provider overrides declared.</span>
        ) : (
          <div className={fieldBox}>
            {providerEntries.map(([providerId, provider]) => (
              <div
                key={providerId}
                className={commandRow}
                data-testid={`installation-provider-${providerId}`}
              >
                <div className={barGroup}>
                  <strong>{providerId}</strong>
                  <span className={statusChip({ tone: 'live' })}>redacted</span>
                </div>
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
      </div>
    </div>
  );
}

function AppSettingsCard({ appSettings }: { appSettings: AppSettingsProjection | undefined }) {
  return (
    <div className={paneScrollColumn}>
      <section
        className={sectionCard}
        aria-label="Installation settings read-only summary"
        data-testid="settings-installation-section"
      >
        <div className={cardHeaderBar}>
          <h2 className={sectionTitle}>Installation · agents-remember-settings.json</h2>
          <div className={barGroup}>
            <span className={statusChip({ tone: 'quiet' })}>Read-only</span>
            <span className={statusChip({ tone: 'live' })}>redacted</span>
          </div>
        </div>
        <div className={cardBody}>
          <span className={hintText}>
            Strictly allowlist-projected from installation settings. Provider secret values,
            commands, and headers never leave the backend.
          </span>
          {!appSettings ? (
            <span className={hintText}>Installation summary unavailable in this state payload.</span>
          ) : (
            <>
              <dl className={definitionGrid}>
                <dt className={definitionTerm}>Config Path</dt>
                <dd className={definitionDetail}>{appSettings.configPath}</dd>
                <dt className={definitionTerm}>Coordination Root</dt>
                <dd className={definitionDetail}>{appSettings.coordinationRoot}</dd>
                <dt className={definitionTerm}>Workspace Root</dt>
                <dd className={definitionDetail}>{appSettings.workspaceRoot}</dd>
                <dt className={definitionTerm}>Registered Repositories</dt>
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
                <dt className={definitionTerm}>Tool Logs</dt>
                <dd className={definitionDetail}>
                  keep {appSettings.toolLog.keepDays} days · max{' '}
                  {formatBytesHuman(appSettings.toolLog.maxBytes)} ({appSettings.toolLog.maxBytes}{' '}
                  B) · enclosure max {formatBytesHuman(appSettings.toolLog.enclosureMaxBytes)} (
                  {appSettings.toolLog.enclosureMaxBytes} B)
                </dd>
              </dl>
              <PaseoRuntimeSummary runtime={appSettings.paseoRuntime} />
            </>
          )}
        </div>
      </section>
    </div>
  );
}

export function InstallationSection({ state }: { state: SettingsStateResponse }) {
  const { protection } = state;
  const closedAtRest = !protection.fileOpen && !protection.folderOpen;

  return (
    <div className={installationSplitGrid} data-testid="settings-installation-split">
      <AppSettingsCard appSettings={state.appSettings} />
      <div className={paneScrollColumn}>
        <section
          className={sectionCard}
          aria-label="User settings file protection"
          data-testid="settings-protection-section"
        >
          <div className={cardHeaderBar}>
            <h3 className={sectionTitle}>Protection &amp; Trust Boundary</h3>
            <span className={statusChip({ tone: closedAtRest ? 'live' : 'warn' })}>
              {closedAtRest ? 'Closed at rest (444/555)' : 'Open for writing'}
            </span>
          </div>
          <div className={cardBody}>
            <dl className={definitionGrid}>
              <dt className={definitionTerm}>User Settings Path</dt>
              <dd className={definitionDetail}>{protection.userPath}</dd>
              <dt className={definitionTerm}>File Presence</dt>
              <dd className={definitionDetail}>
                {protection.fileExists ? 'Present on disk' : 'Not created yet'}
              </dd>
              <dt className={definitionTerm}>File Mode</dt>
              <dd className={definitionDetail}>
                {protection.fileOpen ? 'Writable (open)' : 'Read-only (444 / closed)'}
              </dd>
              <dt className={definitionTerm}>Folder Mode</dt>
              <dd className={definitionDetail}>
                {protection.folderOpen ? 'Writable (open)' : 'Entry-closed (555 / closed)'}
              </dd>
            </dl>
            <p className={hintText} style={{ margin: 0 }}>
              At rest, <code>settings.json</code> stays <code>444</code> inside a <code>555</code>{' '}
              folder so accidental writes fail closed. <code>POST /api/settings/user</code> is the
              sole surface permitted to transiently add owner-write on the verified directory FD
              around a pre-moded atomic replace (0 ms writable window on <code>settings.json</code>)
              and restore the directory mode in <code>finally</code>. Same-origin and runtime token
              checks defend against browser CSRF and accidental local scripts, not hostile same-UID
              loopback processes; any residual open folder after a hard crash is reported by{' '}
              <code>server_info.openUserSettings</code>.
            </p>
            <div className={hairlineGroup}>
              <CopyCommandRow
                label="Close Protection Command"
                command={protection.closeCommand}
                testId="installation-close-command"
              />
              <CopyCommandRow
                label="Manual Edit Unlock Command"
                command={protection.editCommand}
                testId="installation-edit-command"
              />
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}
