import type { WaitingSeat } from '../../types/projection';
import { formatLimitTime } from './limitTime';

const WAIT_NAMES: Record<Exclude<WaitingSeat['waitsFor'][number], 'agent'>, string> = {
  subagent: 'subagents',
  background: 'background',
};

/** One seat's waits in its own words; a wait on another agent says whom: `manager`, an agent id. */
function seatWaitNames(seat: WaitingSeat): string[] {
  return seat.waitsFor.flatMap((name) =>
    name === 'agent' ? (seat.awaits ?? []).map((awaited) => awaited.agent) : [WAIT_NAMES[name]],
  );
}

/** What a waiting task waits for, in its seats' own words: `subagents`, `background`, an agent, or several. */
export function waitWhat(seats: WaitingSeat[] | undefined): string {
  const names = new Set((seats ?? []).flatMap(seatWaitNames));
  return [...names].join(' and ');
}

/**
 * One line per waiting seat: role and agent, what it waits for since when, the check due, its
 * words. A wait on another agent has no check and adds what it waits on that agent for.
 */
export function waitLines(seats: WaitingSeat[] | undefined): string[] {
  return (seats ?? []).map((seat) =>
    [
      seat.role ?? 'seat',
      seat.agentId,
      `waits for ${waitWhat([seat])} since ${formatLimitTime(seat.since)}`,
      seat.checkDueAt ? `check due ${formatLimitTime(seat.checkDueAt)}` : '',
      seat.detail ?? '',
      ...(seat.awaits ?? []).map((awaited) => (awaited.detail ? `${awaited.agent}: ${awaited.detail}` : '')),
    ]
      .filter(Boolean)
      .join(' · '),
  );
}
