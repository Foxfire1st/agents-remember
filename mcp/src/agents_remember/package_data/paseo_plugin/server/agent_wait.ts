/**
 * The wait on another agent, and the cap on a declared wait's checks.
 *
 * A seat that needs another agent's decision sends its request with
 * `role_message` and ends its turn with a line of its last assistant message that
 * starts `WAITING FOR <agent>:`, where `<agent>` is a role or an agent id and the
 * words after the colon say what it waits for. The plugin arms no check for this
 * wait and sends the seat nothing: the seat wakes on the next message it
 * receives. `SUBAGENTS` and `BACKGROUND` keep their own meaning and are never
 * read as an agent. Whom a name stands for, and when the parent is told the
 * seat asked it nothing, is `awaited_agents.ts`'s.
 *
 * A helper or background wait is checked at most `DECLARED_WAIT_CHECK_LIMIT`
 * times in a row; a further declaring end arms no check, and the parent gets one
 * line marked with the count.
 *
 * Pure text only: the wait's state is `declared_wait_state.ts`'s, and the
 * decision that reads these functions is `turn_ended.ts`'s.
 */

import { BACKGROUND_WAIT_QUOTE_LIMIT, KEYWORD_LEAD } from "./background_wait.ts";

/** The declaration's opening words; the awaited agent and a colon follow them. */
export const AGENT_WAIT_PREFIX = "WAITING FOR ";

/** The roles a declaration may name; any other word is read only when it is an agent id. */
export const AGENT_WAIT_ROLES: ReadonlySet<string> = new Set([
  "architect",
  "investigator",
  "system-specialist",
  "orchestrator",
  "manager",
  "worker",
  "reviewer",
  "curator",
  "consolidator",
  "bootstrap",
]);

/**
 * Names a declaration may carry that are no agent: the developer is reached
 * through the Architect, a route the plugin cannot see, so such a wait is shown
 * and never gives the parent a line.
 */
export const AGENT_WAIT_NOT_AGENTS: ReadonlySet<string> = new Set(["developer"]);

/** The most checks a declared helper or background wait gets in a row. */
export const DECLARED_WAIT_CHECK_LIMIT = 3;

/** The two existing declarations' words, which are never an agent. */
const RESERVED_WORDS: ReadonlySet<string> = new Set(["SUBAGENTS", "BACKGROUND"]);

/** An agent id: the host's UUID form. */
const AGENT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** `WAITING FOR <word>:` and the rest of the line, behind the markers a keyword may carry. */
const DECLARATION = /^WAITING FOR ([A-Za-z0-9][A-Za-z0-9_-]*)[*_`"]*:(.*)$/;

/** One agent a seat waits on: the role or id it named, and what it waits for. */
export interface AgentWaitDeclaration {
  /** A role in lower case, or an agent id in lower case. */
  readonly agent: string;
  /** The words after the colon, shortened like the background declaration's. */
  readonly detail: string;
}

/** The named agent as a declaration reads it, or `null` when the word names none. */
export function awaitedAgentOf(word: string): string | null {
  if (RESERVED_WORDS.has(word)) return null;
  const lower = word.toLowerCase();
  if (AGENT_WAIT_ROLES.has(lower) || AGENT_WAIT_NOT_AGENTS.has(lower) || AGENT_ID.test(word)) return lower;
  return null;
}

/**
 * Every agent wait the ended turn's last assistant message declares, in line
 * order, one per named agent; the first line naming an agent gives its words.
 */
export function readAgentWaitDeclarations(text: string | null): AgentWaitDeclaration[] {
  if (text === null) return [];
  const found = new Map<string, AgentWaitDeclaration>();
  for (const raw of text.split(/\r?\n/)) {
    const matched = DECLARATION.exec(raw.replace(KEYWORD_LEAD, ""));
    if (matched === null) continue;
    const agent = awaitedAgentOf(matched[1]);
    if (agent === null || found.has(agent)) continue;
    const detail = matched[2].replace(/^[ \t*_`"]+/, "").trim();
    found.set(agent, { agent, detail: detail.slice(0, BACKGROUND_WAIT_QUOTE_LIMIT) });
  }
  return [...found.values()];
}

/** Whether a word is an agent id rather than a role. */
export function isAgentId(agent: string): boolean {
  return AGENT_ID.test(agent);
}

/**
 * One agent of an open wait, with what the wait has learnt of it so far: whether
 * the seat asked it in any turn of the open wait, and whether the parent has had
 * the line about it.
 */
export interface AwaitedAgent extends AgentWaitDeclaration {
  readonly requested: boolean;
  readonly told: boolean;
}

/** What the parent's line says of one agent the seat waits on and has asked nothing. */
export interface UnrequestedAgent {
  readonly agent: string;
  /** No agent of the seat's task, its parent or its children answers to the name. */
  readonly unresolved: boolean;
}

/** The parent's mark for an end that waits on agents it has asked nothing. */
export function unrequestedMark(agents: readonly UnrequestedAgent[]): string {
  const named = agents
    .map((awaited) => (awaited.unresolved ? `${awaited.agent} (no such agent on its task)` : awaited.agent))
    .join(", ");
  return ` · marked: waits on ${named} and has sent ${agents.length === 1 ? "it" : "them"} nothing`;
}

/** The parent's mark for a declaring end past the check limit. */
export function cappedMark(checks: number): string {
  return ` · marked: declared wait checked ${checks} times in a row, no further check`;
}

/** The parent's line with its marks, the line shortened so every mark stays whole. */
export function markLine(line: string, marks: readonly string[], limit: number): string {
  const added = marks.join("");
  const room = Math.max(0, limit - added.length);
  return `${line.length <= room ? line : line.slice(0, room)}${added}`;
}
