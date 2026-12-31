import type { HostProfileRoleMatch, SettingsProvenance } from '../../data/settingsApi';
import { launcherSelect } from '../../grammar/viewTabLook';
import type { EffectiveRoleLevel } from './model';
import {
  errorText,
  fieldBox,
  fieldLabel,
  hintText,
  provenanceList,
  sectionHead,
  sectionTitle,
} from './styles';

function matchingRepoEntries(
  provenance: SettingsProvenance,
  roleId: string,
  level: EffectiveRoleLevel | null,
): Array<[string, unknown]> {
  const fields = provenance.repoOverrides?.fields ?? {};
  const flatPrefix = `orchestration.roles.${roleId}.`;
  const levelPrefix = level ? `orchestration.rolesPerLevel.${level}.${roleId}.` : null;
  return Object.entries(fields).filter(
    ([key]) => key.startsWith(flatPrefix) || (levelPrefix !== null && key.startsWith(levelPrefix)),
  );
}

function RepoOverridesBlock({
  roleId,
  selectedRepo,
  repoSource,
  repoError,
  entries,
}: {
  roleId: string;
  selectedRepo: string | null;
  repoSource: string | null;
  repoError: string | undefined;
  entries: Array<[string, unknown]>;
}) {
  return (
    <div className={fieldBox}>
      {repoError ? (
        <span role="alert" className={errorText}>
          Repository settings error ({repoSource}): {repoError}
        </span>
      ) : null}
      <span className={fieldLabel}>
        Repository Overrides{repoSource ? ` (${repoSource})` : ''}
      </span>
      {entries.length > 0 ? (
        <ul className={provenanceList}>
          {entries.map(([path, value]) => (
            <li key={path}>
              <code>{path}</code> = <code>{JSON.stringify(value)}</code>
            </li>
          ))}
        </ul>
      ) : (
        <span className={hintText}>
          {selectedRepo
            ? `No field overrides for ${roleId} in ${selectedRepo}/system/settings.json.`
            : 'Select a configured repository to inspect repo-local field overrides.'}
        </span>
      )}
    </div>
  );
}

function HostProfileBlock({
  roleId,
  hostMatch,
}: {
  roleId: string;
  hostMatch: HostProfileRoleMatch | undefined;
}) {
  return (
    <div className={fieldBox}>
      <span className={fieldLabel}>Exact Paseo Host-Profile Match</span>
      {hostMatch ? (
        <ul className={provenanceList}>
          <li>
            Profile: <strong>{hostMatch.profileName ?? roleId}</strong>
            {hostMatch.profileId ? ` (${hostMatch.profileId})` : ''}
          </li>
          {Object.entries(hostMatch.fields).map(([key, value]) => (
            <li key={key}>
              <code>{key}</code> = <code>{JSON.stringify(value)}</code>
            </li>
          ))}
        </ul>
      ) : (
        <span className={hintText}>No exact Paseo host profile matches {roleId}.</span>
      )}
    </div>
  );
}

export function ProvenancePanel({
  roleId,
  level,
  provenance,
  availableRepos,
  selectedRepo,
  onSelectRepo,
}: {
  roleId: string;
  level: EffectiveRoleLevel | null;
  provenance: SettingsProvenance;
  availableRepos: string[];
  selectedRepo: string | null;
  onSelectRepo: (repoId: string | null) => void;
}) {
  const repoEntries = matchingRepoEntries(provenance, roleId, level);
  return (
    <div className={fieldBox} data-testid="settings-provenance-panel">
      <div className={sectionHead}>
        <h3 className={sectionTitle}>Per-Field Provenance (Future-Launch Precedence)</h3>
      </div>
      <span className={hintText}>
        Shows repository settings overrides and exact Paseo host-profile matches that apply on
        future launches for {roleId}.
      </span>
      <label className={fieldBox}>
        <span className={fieldLabel}>Inspect Repository Layer</span>
        <select
          className={launcherSelect}
          aria-label="Provenance repository"
          value={selectedRepo ?? ''}
          onChange={(event) => onSelectRepo(event.target.value || null)}
        >
          <option value="">None (user layer only)</option>
          {availableRepos.map((repo) => (
            <option key={repo} value={repo}>
              {repo}
            </option>
          ))}
        </select>
      </label>
      <RepoOverridesBlock
        roleId={roleId}
        selectedRepo={selectedRepo}
        repoSource={provenance.repoOverrides?.source ?? null}
        repoError={provenance.repoOverrides?.error}
        entries={repoEntries}
      />
      <HostProfileBlock roleId={roleId} hostMatch={provenance.hostProfiles?.roles?.[roleId]} />
    </div>
  );
}
