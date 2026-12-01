/**
 * One declaring turn end after its declaration is judged: the run of answered
 * checks, the capped and unrequested rows, the parent's one line, then the check.
 *
 * A helper or background wait gets at most `DECLARED_WAIT_CHECK_LIMIT` checks in
 * a row. A check counts when the turn it opened ends by declaring a checked wait
 * again; past the limit a declaring end arms no check, the seat gets nothing and
 * the parent's line is marked with the count. An agent wait the seat asked
 * nothing marks the same line. One line per ended turn carries every mark. A
 * turn that did not complete cannot report itself, so it gives the line with or
 * without a mark; any other end without a mark gives the parent nothing, a
 * hand-off included (L77-R2), and a hand-off's end writes its left-alone row
 * saying no parent line was sent.
 *
 * The parent send and the check's timer stay in `turn_ended.ts`, which hands them
 * in through `DeclaredEndPorts`.
 */

import { DECLARED_WAIT_CHECK_LIMIT, cappedMark, markLine, unrequestedMark, type UnrequestedAgent } from "./agent_wait.ts";
import { waitRowKind } from "./background_wait.ts";
import { announceWait, checkedNames, holdsCheckedWait } from "./declared_wait_state.ts";
import { turnEndRow, withoutParentLine } from "./turn_log.ts";
import type { DeclaredWait, TurnEndedFacts, TurnEndedOutcome, TurnEndedTracker } from "./turn_ended.ts";

/** What the decision that read the end hands in. */
export interface DeclaredEndPorts {
  readonly handoff: boolean;
  /** The turn did not complete (failed, cancelled or no outcome reported). */
  readonly incomplete: boolean;
  /** The turn was opened by the plugin's own check and no hand-off reset the run. */
  readonly answeredCheck: boolean;
  /** The row time of this end. */
  readonly at: string;
  /** The parent's plain line for this end, which the marks are added to. */
  readonly baseLine: string;
  /** The longest line the parent is sent. */
  readonly lineLimit: number;
  /** The most seats whose run is kept; the oldest is evicted past it. */
  readonly runLimit: number;
  /** The parent's line: the precomposed marked line, or the plain line when undefined. */
  readonly sendParentLine: (precomposed: string | undefined) => Promise<TurnEndedOutcome>;
  /** Arms the declared wait's check. */
  readonly armCheck: () => void;
  /** Whether a close, unload or newer declaration overtook the parent send. */
  readonly obsolete: () => boolean;
}

/** The seat's run of answered checks after this end; an end the plugin's check opened counts it. */
export function countWaitCheck(tracker: TurnEndedTracker, seat: string, answeredCheck: boolean, runLimit: number): number {
  const previous = tracker.waitChecks.get(seat) ?? 0;
  if (!answeredCheck) return previous;
  const checks = previous + 1;
  tracker.waitChecks.delete(seat);
  tracker.waitChecks.set(seat, checks);
  while (tracker.waitChecks.size > runLimit) {
    const oldest = tracker.waitChecks.keys().next();
    if (oldest.done === true) break;
    tracker.waitChecks.delete(oldest.value);
  }
  return checks;
}

/** The declaring end's rows, parent line and check, in that order. */
export async function noteDeclaredEnd(
  tracker: TurnEndedTracker,
  seat: string,
  facts: TurnEndedFacts,
  opened: DeclaredWait,
  unrequested: readonly UnrequestedAgent[],
  ports: DeclaredEndPorts,
): Promise<TurnEndedOutcome> {
  const checked = holdsCheckedWait(opened);
  const checks = checked ? countWaitCheck(tracker, seat, ports.answeredCheck, ports.runLimit) : 0;
  const capped = checks >= DECLARED_WAIT_CHECK_LIMIT;
  const marks: string[] = [];
  if (capped) {
    for (const name of checkedNames(opened)) {
      const reason = `checked ${checks} times in a row; no further check`;
      tracker.append(turnEndRow(waitRowKind(name, "capped"), facts, seat, opened.ordinal, reason, ports.at));
    }
    marks.push(cappedMark(checks));
  }
  if (unrequested.length > 0) {
    const reason = `asked nothing of ${unrequested.map((awaited) => awaited.agent).join(", ")}`;
    tracker.append(turnEndRow(waitRowKind("agent", "unrequested"), facts, seat, opened.ordinal, reason, ports.at));
    marks.push(unrequestedMark(unrequested));
  }
  // L77-R2: a wait the plugin gives up on, or a turn that cannot report itself,
  // reaches the parent; a hand-off beside the declaration is no news for it, and
  // its row says so.
  const owed = marks.length > 0 || ports.incomplete;
  if (!owed && ports.handoff) {
    tracker.append(withoutParentLine(turnEndRow("left-alone", facts, seat, tracker.silentEnds.get(seat) ?? 0, "hand-off", ports.at)));
  }
  const precomposed = marks.length === 0 ? undefined : markLine(ports.baseLine, marks, ports.lineLimit);
  const parentLine: TurnEndedOutcome = owed ? await ports.sendParentLine(precomposed) : { kind: "none" };
  if (ports.obsolete() || tracker.declarations.get(seat) !== opened) return parentLine;
  if (checked && !capped) ports.armCheck();
  announceWait(tracker, seat);
  return { kind: "declared", seat, ordinal: opened.ordinal };
}
