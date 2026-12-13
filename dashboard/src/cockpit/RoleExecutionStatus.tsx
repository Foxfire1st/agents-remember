// The launcher shows one actionable failure line. Execution details belong to the chat.
import { GUIDED_PIPELINE_EXECUTION_KIND, type RoleScopedExecution } from "./roleLaunchModel";
import { StepUpStatus } from "./role-launcher/StepUpControl";

export const HOST_UNREACHABLE_LINE = "The host is unreachable. Check the connection and refresh.";

function pipelineFailure(execution: RoleScopedExecution | undefined): string | undefined {
  if (execution?.executionKind !== GUIDED_PIPELINE_EXECUTION_KIND) return undefined;
  if (execution.status.toLowerCase() !== "failed") return undefined;
  return execution.detail || execution.stopReason || "Guided curation pipeline failed.";
}

function pipelineProgressLine(execution: RoleScopedExecution | undefined): string | undefined {
  if (execution?.executionKind !== GUIDED_PIPELINE_EXECUTION_KIND) return undefined;
  const status = execution.status.toLowerCase();
  if (status !== "starting" && status !== "running") return undefined;
  const profile = execution.pipelineProfile ? " (" + execution.pipelineProfile + ")" : "";
  return status === "starting"
    ? "Starting guided pipeline" + profile + "…"
    : "Guided pipeline running" + profile + "…";
}

function executionFailure(execution: RoleScopedExecution | undefined): string {
  const reason = execution?.hostUnreachableReason;
  const hostFailure = execution?.hostUnreachable
    ? HOST_UNREACHABLE_LINE + (reason ? " (" + reason + ")" : "")
    : undefined;
  const uncertainty = execution?.status.toLowerCase() === "unknown"
    ? "The launch is unresolved. " + (execution.detail || "No usable execution receipt has been returned.") + " Refresh the result or retry the same saved request."
    : undefined;
  return [hostFailure, uncertainty, pipelineFailure(execution)].filter(Boolean).join(" ");
}

function executionStatusNotice(
  execution: RoleScopedExecution | undefined,
  catalogWarning: string | undefined,
): { testId: string; text: string } | null {
  const warning = execution?.warning?.trim();
  if (warning) return { testId: "role-execution-warning", text: warning };
  const pipelineStatus = pipelineProgressLine(execution);
  if (pipelineStatus) return { testId: "role-pipeline-status", text: pipelineStatus };
  const discoveryWarning = catalogWarning?.trim();
  if (discoveryWarning) return { testId: "role-catalog-warning", text: discoveryWarning };
  return null;
}

export function RoleExecutionStatus({
  execution,
  failure,
  failureTestId,
  catalogWarning,
  className,
  showStepUp = true,
}: {
  execution?: RoleScopedExecution;
  failure?: string;
  failureTestId?: string;
  catalogWarning?: string;
  className: string;
  showStepUp?: boolean;
}) {
  const message = [failure, executionFailure(execution)].filter(Boolean).join(" ");
  if (message) {
    return (
      <div className={className} role="alert" data-testid={failure ? failureTestId : "role-host-unreachable"} style={{ color: "var(--alarm)" }}>
        {message}
      </div>
    );
  }
  const notice = executionStatusNotice(execution, catalogWarning);
  if (notice) {
    return (
      <div className={className} role="status" data-testid={notice.testId}>
        {notice.text}
      </div>
    );
  }
  return showStepUp ? <StepUpStatus execution={execution} /> : null;
}

/** Revive is offered only for an execution the backend calls revivable. */
export function RoleReviveControl({
  execution,
  enabled,
  className,
  onRevive,
}: {
  execution: RoleScopedExecution | undefined;
  enabled: boolean;
  className: string;
  onRevive: () => void;
}) {
  if (execution?.canRevive !== true) return null;
  return (
    <button className={className} type="button" aria-label="Revive role" title="Resume this agent's closed session; no message is sent" disabled={!enabled} onClick={onRevive}>
      Revive
    </button>
  );
}
