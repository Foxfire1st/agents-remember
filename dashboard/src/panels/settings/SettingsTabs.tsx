import { useRef, type KeyboardEvent } from 'react';

import { SETTINGS_ROLES, type SettingsSectionId } from './model';
import {
  alarmDot,
  amberDot,
  sectionTabButton,
  sectionTabList,
  tabCountBadge,
} from './styles';

export const SETTINGS_SECTIONS: ReadonlyArray<{
  id: SettingsSectionId;
  label: string;
  readOnly?: boolean;
}> = [
  { id: 'roles', label: 'Agent Roles' },
  { id: 'curator-pipeline', label: 'Curator Pipeline' },
  { id: 'workflow', label: 'Workflow & Gates' },
  { id: 'installation', label: 'Installation', readOnly: true },
];

function badgeText(id: SettingsSectionId, profileCount: number): string {
  if (id === 'roles') return String(SETTINGS_ROLES.length);
  if (id === 'curator-pipeline') return String(profileCount);
  if (id === 'workflow') return '5';
  return 'Read-only';
}

function nextIndexForKey(key: string, current: number, length: number): number {
  if (key === 'ArrowRight' || key === 'ArrowDown') return (current + 1) % length;
  if (key === 'ArrowLeft' || key === 'ArrowUp') return (current - 1 + length) % length;
  if (key === 'Home') return 0;
  if (key === 'End') return length - 1;
  return -1;
}

export interface SettingsTabsProps {
  activeSection: SettingsSectionId;
  profileCount: number;
  dirtySections: Record<SettingsSectionId, boolean>;
  errorSections: Record<SettingsSectionId, boolean>;
  onSelectSection: (section: SettingsSectionId) => void;
}

export function SettingsTabs({
  activeSection,
  profileCount,
  dirtySections,
  errorSections,
  onSelectSection,
}: SettingsTabsProps) {
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);

  const handleKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    const next = nextIndexForKey(event.key, index, SETTINGS_SECTIONS.length);
    if (next < 0) return;
    event.preventDefault();
    const target = SETTINGS_SECTIONS[next];
    onSelectSection(target.id);
    tabRefs.current[next]?.focus();
  };

  return (
    <div
      role="tablist"
      aria-label="Settings sections"
      aria-orientation="horizontal"
      className={sectionTabList}
      data-testid="settings-section-tablist"
    >
      {SETTINGS_SECTIONS.map((item, idx) => {
        const active = activeSection === item.id;
        const hasError = errorSections[item.id];
        const isDirty = dirtySections[item.id];
        return (
          <button
            key={item.id}
            ref={(el) => {
              tabRefs.current[idx] = el;
            }}
            id={`settings-tab-${item.id}`}
            type="button"
            role="tab"
            aria-selected={active}
            aria-controls={`settings-tabpanel-${item.id}`}
            tabIndex={active ? 0 : -1}
            className={sectionTabButton({ active })}
            data-testid={`settings-nav-${item.id}`}
            onClick={() => onSelectSection(item.id)}
            onKeyDown={(event) => handleKeyDown(event, idx)}
          >
            <span>{item.label}</span>
            <span className={tabCountBadge({ tone: active ? 'active' : 'idle' })}>
              {badgeText(item.id, profileCount)}
            </span>
            {hasError ? (
              <span
                className={alarmDot}
                aria-label={`${item.label} has validation errors`}
                data-testid={`settings-tab-error-${item.id}`}
              >
                ●
              </span>
            ) : isDirty ? (
              <span
                className={amberDot}
                aria-label={`${item.label} has unsaved changes`}
                data-testid={`settings-tab-dirty-${item.id}`}
              >
                ●
              </span>
            ) : null}
          </button>
        );
      })}
    </div>
  );
}
