/**
 * L77-R2: which turn ends that are not silent still give the parent a line.
 *
 * A parent is told of a child's end only when the end concerns it. A turn that
 * did not complete cannot report itself, and without the host's facts a turn
 * that holds no hand-off cannot be judged, so the line stays the safe act. A
 * permission wait gives none, and every other reason the end is left alone — a
 * hand-off, a reply to a waiting sender, a running subagent, a child in a turn,
 * a closed or archived seat — is the leaf's normal flow, not news for the parent.
 */

/** Whether a left-alone end with this reason still owes its parent the line. */
export function leftAloneEndOwesLine(reason: string, handoff: boolean, hostFactsUnavailable: boolean): boolean {
  if (reason === "permission-wait") return false;
  if (reason.startsWith("outcome-")) return true;
  return hostFactsUnavailable && !handoff;
}
