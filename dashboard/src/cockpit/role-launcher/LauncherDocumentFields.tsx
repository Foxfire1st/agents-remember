import { css } from '../../../styled-system/css';
import { launcherSelect } from '../../grammar/viewTabLook';
import type { TaskDocumentRef } from '../../types/projection';
import {
  LAUNCHER_ROLES,
  optionIndex,
  refAtOptionIndex,
  roleDocumentScope,
  taskRefIdentity,
  usesRequestReceipts,
  type LauncherRole,
  type RoleLaunchSelection,
  type RoleTaskOption,
} from '../roleLaunchModel';
import { roleLauncherField } from './roleLauncherFields';

const roleLauncherRoleField = css({
  maxWidth: '9rem',
  flexShrink: 0.5,
  '@media (min-width: 90rem)': { minWidth: '5.5rem' },
});
const roleLauncherSprintField = css({
  maxWidth: '6rem',
  flexShrink: 0.5,
  '@media (min-width: 90rem)': { minWidth: '5rem' },
});
const roleLauncherMasterField = css({
  maxWidth: '6rem',
  flexShrink: 0.5,
  '@media (min-width: 90rem)': { minWidth: '5rem' },
});
const roleLauncherTaskField = css({
  maxWidth: '6rem',
  flexShrink: 0.5,
  '@media (min-width: 90rem)': { minWidth: '5rem' },
});

export interface DocumentFields {
  sprintOptions: RoleTaskOption[];
  masterOptions: RoleTaskOption[];
  taskOptions: RoleTaskOption[];
}

function boundRoleLabel(
  label: string,
  selected: boolean,
  bound: boolean,
  status: string | undefined,
): string {
  if (!bound || !selected) return label;
  // A held seat is called held and not running, idle or failed (MIK-R100 rule 5).
  if (status === 'held') return label + ' (held)';
  return status === 'running' ? label + ' (running)' : label;
}

// The hover text of a document selector: the complete rendered label it
// currently shows, what it selects, and the document identity behind it.
function docSelectTitle(
  options: RoleTaskOption[],
  ref: TaskDocumentRef | undefined,
  what: string,
  emptyText: string,
): string {
  const value = optionIndex(options, ref);
  if (value === '') return what;
  const selected = options[Number(value)];
  const label = selected ? selected.entry.title || selected.entry.id : emptyText;
  const identity =
    (selected && selected.ref ? `${selected.ref.repository}/${selected.ref.path}` : undefined) ??
    taskRefIdentity(ref);
  return identity ? `${label} — ${what}: ${identity}` : `${label} — ${what}`;
}

function RoleSelect({
  role,
  boundRoles,
  status,
  selection,
  busy,
  optionsLoading,
  retryLocked,
  onSelectionChange,
}: {
  role: LauncherRole;
  boundRoles: LauncherRole[] | undefined;
  status: string | undefined;
  selection: RoleLaunchSelection;
  busy: boolean;
  optionsLoading: boolean;
  retryLocked: boolean;
  onSelectionChange: (selection: RoleLaunchSelection) => void;
}) {
  return (
    <label className={`${roleLauncherField} ${roleLauncherRoleField}`}>
      <select
        className={launcherSelect}
        id="launcher-role"
        aria-label="Role"
        title={`${boundRoleLabel(LAUNCHER_ROLES.find((option) => option.id === role)?.label ?? role, true, Boolean(boundRoles), status)} — Role`}
        value={role}
        disabled={busy || optionsLoading || (!usesRequestReceipts(selection) && retryLocked)}
        onChange={(event) =>
          onSelectionChange(
            boundRoles
              ? { ...roleDocumentScope(selection), role: event.target.value as LauncherRole }
              : { role: event.target.value as LauncherRole },
          )
        }
      >
        {LAUNCHER_ROLES.filter((option) => !boundRoles || boundRoles.includes(option.id)).map(
          (option) => (
            <option key={option.id} value={option.id}>
              {boundRoleLabel(option.label, option.id === role, Boolean(boundRoles), status)}
            </option>
          ),
        )}
      </select>
    </label>
  );
}

function SprintSelect({
  sprintOptions,
  sprintDocumentRef,
  role,
  busy,
  optionsLoading,
  retryLocked,
  onSelectionChange,
}: {
  sprintOptions: RoleTaskOption[];
  sprintDocumentRef: TaskDocumentRef | undefined;
  role: LauncherRole;
  busy: boolean;
  optionsLoading: boolean;
  retryLocked: boolean;
  onSelectionChange: (selection: RoleLaunchSelection) => void;
}) {
  return (
    <label className={`${roleLauncherField} ${roleLauncherSprintField}`}>
      <select
        className={launcherSelect}
        aria-label="AR sprint"
        value={optionIndex(sprintOptions, sprintDocumentRef)}
        title={docSelectTitle(sprintOptions, sprintDocumentRef, 'Sprint', 'No sprint')}
        disabled={busy || optionsLoading || retryLocked}
        onChange={(event) => {
          const selected = refAtOptionIndex(sprintOptions, event.target.value);
          onSelectionChange({ role, ...(selected ? { sprintDocumentRef: selected } : {}) });
        }}
      >
        <option value="">No sprint</option>
        {sprintOptions.map((option, index) => (
          <option key={index} value={index} title={taskRefIdentity(option.ref)}>
            {option.entry.title || option.entry.id}
          </option>
        ))}
      </select>
    </label>
  );
}

function MasterSelect({
  masterOptions,
  masterDocumentRef,
  role,
  sprintDocumentRef,
  busy,
  optionsLoading,
  retryLocked,
  onSelectionChange,
}: {
  masterOptions: RoleTaskOption[];
  masterDocumentRef: TaskDocumentRef | undefined;
  role: LauncherRole;
  sprintDocumentRef: TaskDocumentRef | undefined;
  busy: boolean;
  optionsLoading: boolean;
  retryLocked: boolean;
  onSelectionChange: (selection: RoleLaunchSelection) => void;
}) {
  return (
    <label className={`${roleLauncherField} ${roleLauncherMasterField}`}>
      <select
        className={launcherSelect}
        aria-label="AR master"
        value={optionIndex(masterOptions, masterDocumentRef)}
        title={docSelectTitle(
          masterOptions,
          masterDocumentRef,
          'Master',
          masterOptions.length ? 'Select master…' : 'No linked masters',
        )}
        disabled={busy || optionsLoading || retryLocked}
        onChange={(event) => {
          const selected = refAtOptionIndex(masterOptions, event.target.value);
          onSelectionChange({
            role,
            sprintDocumentRef,
            ...(selected ? { masterDocumentRef: selected } : {}),
          });
        }}
      >
        <option value="">{masterOptions.length ? 'Select master…' : 'No linked masters'}</option>
        {masterOptions.map((option, index) => (
          <option key={index} value={index} title={taskRefIdentity(option.ref)}>
            {option.entry.title || option.entry.id}
          </option>
        ))}
      </select>
    </label>
  );
}

function TaskSelect({
  taskOptions,
  taskDocumentRef,
  role,
  sprintDocumentRef,
  masterDocumentRef,
  busy,
  optionsLoading,
  retryLocked,
  onSelectionChange,
}: {
  taskOptions: RoleTaskOption[];
  taskDocumentRef: TaskDocumentRef | undefined;
  role: LauncherRole;
  sprintDocumentRef: TaskDocumentRef | undefined;
  masterDocumentRef: TaskDocumentRef | undefined;
  busy: boolean;
  optionsLoading: boolean;
  retryLocked: boolean;
  onSelectionChange: (selection: RoleLaunchSelection) => void;
}) {
  return (
    <label className={`${roleLauncherField} ${roleLauncherTaskField}`}>
      <select
        className={launcherSelect}
        aria-label="AR task"
        value={optionIndex(taskOptions, taskDocumentRef)}
        title={docSelectTitle(
          taskOptions,
          taskDocumentRef,
          'Task',
          taskOptions.length ? 'Select task…' : 'No leaf tasks',
        )}
        disabled={busy || optionsLoading || retryLocked}
        onChange={(event) => {
          const selected = refAtOptionIndex(taskOptions, event.target.value);
          onSelectionChange({
            role,
            ...(sprintDocumentRef ? { sprintDocumentRef } : {}),
            masterDocumentRef,
            ...(selected ? { taskDocumentRef: selected } : {}),
          });
        }}
      >
        <option value="">{taskOptions.length ? 'Select task…' : 'No leaf tasks'}</option>
        {taskOptions.map((option, index) => (
          <option key={index} value={index} title={taskRefIdentity(option.ref)}>
            {option.entry.title || option.entry.id}
          </option>
        ))}
      </select>
    </label>
  );
}

export function LauncherDocumentFields({
  fields,
  role,
  boundRoles,
  status,
  selection,
  documents,
  sprintDocumentRef,
  masterDocumentRef,
  taskDocumentRef,
  busy,
  optionsLoading,
  retryLocked,
  onSelectionChange,
}: {
  fields: { sprint: boolean; master: boolean; task: boolean };
  role: LauncherRole;
  boundRoles: LauncherRole[] | undefined;
  status: string | undefined;
  selection: RoleLaunchSelection;
  documents: DocumentFields;
  sprintDocumentRef: TaskDocumentRef | undefined;
  masterDocumentRef: TaskDocumentRef | undefined;
  taskDocumentRef: TaskDocumentRef | undefined;
  busy: boolean;
  optionsLoading: boolean;
  retryLocked: boolean;
  onSelectionChange: (selection: RoleLaunchSelection) => void;
}) {
  return (
    <>
      <RoleSelect
        role={role}
        boundRoles={boundRoles}
        status={status}
        selection={selection}
        busy={busy}
        optionsLoading={optionsLoading}
        retryLocked={retryLocked}
        onSelectionChange={onSelectionChange}
      />
      {fields.sprint ? (
        <SprintSelect
          sprintOptions={documents.sprintOptions}
          sprintDocumentRef={sprintDocumentRef}
          role={role}
          busy={busy}
          optionsLoading={optionsLoading}
          retryLocked={retryLocked}
          onSelectionChange={onSelectionChange}
        />
      ) : null}
      {fields.master ? (
        <MasterSelect
          masterOptions={documents.masterOptions}
          masterDocumentRef={masterDocumentRef}
          role={role}
          sprintDocumentRef={sprintDocumentRef}
          busy={busy}
          optionsLoading={optionsLoading}
          retryLocked={retryLocked}
          onSelectionChange={onSelectionChange}
        />
      ) : null}
      {fields.task ? (
        <TaskSelect
          taskOptions={documents.taskOptions}
          taskDocumentRef={taskDocumentRef}
          role={role}
          sprintDocumentRef={sprintDocumentRef}
          masterDocumentRef={masterDocumentRef}
          busy={busy}
          optionsLoading={optionsLoading}
          retryLocked={retryLocked}
          onSelectionChange={onSelectionChange}
        />
      ) : null}
    </>
  );
}
