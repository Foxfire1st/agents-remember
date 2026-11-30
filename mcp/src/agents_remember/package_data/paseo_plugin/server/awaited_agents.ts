/**
 * Whom a seat's `WAITING FOR <agent>:` names, and whether its parent is owed the
 * line that the seat has asked that agent nothing.
 *
 * A declared name stands for agents: an agent id as given; `manager` as the
 * seat's recorded parent, or the current Manager of its master when that parent
 * is archived or missing; any other role as that role's agents on the seat's
 * task and the seat's own children of that role; `developer` as no agent.
 *
 * A message from the awaited agent ends the wait on it: a later `WAITING FOR`
 * that agent is a new wait and needs a new request. Within one open wait, one
 * request covers every turn.
 *
 * The parent gets the line at most once per open wait, and never when the named
 * agent is the seat's own child (work given to a child is its request, however
 * long ago it started), when the seat asked it in any turn of the open wait, or
 * when the name is no agent. A name that resolves to no agent gives the line,
 * which says so.
 *
 * The host's facts and the turn's calls reach this module through
 * `AwaitedAgentView`, built by `turn_ended.ts`, so the judgment reads no host
 * state of its own.
 */

import { AGENT_WAIT_NOT_AGENTS, isAgentId } from "./agent_wait.ts";
import type { AgentWaitDeclaration, AwaitedAgent, UnrequestedAgent } from "./agent_wait.ts";
import type { DeclaredWait, TurnEndedAgent, TurnEndedFacts } from "./turn_ended.ts";

/** One delivered `role_message` or non-refused `role_start` of the turn: where it names its recipient. */
export interface AgentRequest {
  /** The structured holders the call's row names its recipient in. */
  readonly candidates: readonly unknown[];
  /** The recipient id the call's answer names, for a row that keeps no arguments. */
  readonly answerRecipient: string | null;
}

/** What the judgment reads of the host and of the ended turn. */
export interface AwaitedAgentView {
  readonly records: Readonly<Record<string, TurnEndedFacts>>;
  /** Whether the host, or the events when it is unread, reports the agent archived. */
  readonly archived: (id: string) => boolean;
  /** The agent's parent by the host's label, else by the events' link. */
  readonly parentOf: (id: string) => string | null | undefined;
  /** The current Manager of a task's master, other than the excluded agents. */
  readonly currentManager: (task: string, excluded: readonly string[]) => string | null;
  /** The turn's requests, in row order. */
  readonly requests: readonly AgentRequest[];
  /** The agent whose message opened the ended turn, or `null` when no agent's did. */
  readonly openedBy: string | null;
}

/** The parts of a judged end: the agents it waits on, and those its parent is now told of. */
export interface AwaitedAgentsJudgment {
  readonly agents: AwaitedAgent[];
  readonly unrequested: UnrequestedAgent[];
  /** The open wait's agents whose own message opened the ended turn, which ends the wait on them. */
  readonly answered: string[];
}

function recordOf(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value) ? (value as Record<string, unknown>) : null;
}

/** The agents a declared name stands for on the seat's task; none for `developer`. */
export function awaitedAgentIds(seat: TurnEndedAgent, facts: TurnEndedFacts, name: string, view: AwaitedAgentView): string[] {
  if (isAgentId(name)) return [name];
  if (AGENT_WAIT_NOT_AGENTS.has(name)) return [];
  if (name === "manager") {
    const parent = seat.parentAgentId;
    if (parent !== null && view.records[parent] !== undefined && !view.archived(parent)) return [parent];
    const current = view.currentManager(facts.task, parent === null ? [seat.id] : [seat.id, parent]);
    return current === null ? [] : [current];
  }
  return Object.entries(view.records)
    .filter(([id, record]) => record.role === name && id !== seat.id && !view.archived(id))
    .filter(([id, record]) => record.task === facts.task || view.parentOf(id) === seat.id)
    .map(([id]) => id);
}

/** Whether one recipient holder names the awaited agent: by id, or by the role the name stands for. */
function namesAwaited(candidate: unknown, ids: readonly string[], role: string | undefined): boolean {
  if (typeof candidate === "string") return ids.includes(candidate.toLowerCase());
  const record = recordOf(candidate);
  if (record === null) return false;
  for (const key of ["agent_id", "agentId", "recipientAgentId", "recipient_agent_id", "to"]) {
    const value = record[key];
    if (typeof value === "string" && ids.includes(value.toLowerCase())) return true;
  }
  for (const key of ["role", "recipientRole", "recipient_role", "recipient"]) {
    const value = record[key];
    if (role !== undefined && typeof value === "string" && value.toLowerCase() === role) return true;
  }
  return Object.values(record).some(
    (value) => typeof value === "object" && value !== null && namesAwaited(value, ids, role),
  );
}

/** Whether one of the turn's requests went to the awaited agent. */
export function askedAgent(name: string, ids: readonly string[], view: AwaitedAgentView): boolean {
  const role = isAgentId(name) ? view.records[name]?.role : name;
  return view.requests.some(
    (request) =>
      request.candidates.some((candidate) => namesAwaited(candidate, ids, role)) ||
      (request.answerRecipient !== null && ids.includes(request.answerRecipient.toLowerCase())),
  );
}

/**
 * The agents this end waits on, each carrying what the open wait knew of it, and
 * those the parent is now told the seat has asked nothing.
 */
export function judgeAwaitedAgents(
  seat: TurnEndedAgent,
  facts: TurnEndedFacts,
  declared: readonly AgentWaitDeclaration[],
  previous: DeclaredWait | undefined,
  view: AwaitedAgentView,
): AwaitedAgentsJudgment {
  const answered = (previous?.agents ?? [])
    .map((awaited) => awaited.agent)
    .filter((agent) => view.openedBy !== null && awaitedAgentIds(seat, facts, agent, view).includes(view.openedBy));
  const agents: AwaitedAgent[] = [];
  const unrequested: UnrequestedAgent[] = [];
  for (const declaration of declared) {
    const before = answered.includes(declaration.agent)
      ? undefined
      : previous?.agents.find((awaited) => awaited.agent === declaration.agent);
    const ids = awaitedAgentIds(seat, facts, declaration.agent, view);
    const requested = (before?.requested ?? false) || askedAgent(declaration.agent, ids, view);
    const exempt = AGENT_WAIT_NOT_AGENTS.has(declaration.agent) || ids.some((id) => view.parentOf(id) === seat.id);
    const owed = !requested && !exempt && !(before?.told ?? false);
    if (owed) unrequested.push({ agent: declaration.agent, unresolved: ids.length === 0 });
    agents.push({ ...declaration, requested, told: (before?.told ?? false) || owed });
  }
  return { agents, unrequested, answered };
}
