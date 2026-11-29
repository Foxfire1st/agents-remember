// The open's stage table (LRL-R03), as one closed line under Technical details. Opening it reads
// `/api/review/intent/stages?open=<this page's last open>` once -- a small in-memory read, never one
// of the review's own reads -- and draws the stages, both side build spans and the total. It is an
// observation of the open: nothing it draws changes the review's content, navigation or records.
import { css } from '../../../../styled-system/css';
import { useState } from 'react';
import { lastReviewOpen } from '../../../data/reviewOpen';

interface StageRow {
  stage: string;
  read: string;
  offsetSeconds: number;
  seconds: number;
  detail?: string;
  side?: string;
  cache?: string;
  state?: string;
  buildStartSeconds?: number;
  buildSeconds?: number;
}

interface StageSide {
  side: string;
  cache: string;
  state: string;
  tree?: string;
  buildStartSeconds?: number;
  buildSeconds?: number;
}

export interface StageTable {
  open: string | null;
  totalSeconds: number;
  closed: boolean;
  buildOverlap: boolean | null;
  reads: string[];
  trees: Record<string, string>;
  sides: StageSide[];
  stages: StageRow[];
  dropped?: number;
}

type State =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'ready'; table: StageTable }
  | { kind: 'absent'; detail: string };

const line = css({
  marginBlock: '0.6rem 0',
  fontFamily: 'mono',
  fontSize: '0.68rem',
  lineHeight: 1.35,
  '& > summary': { cursor: 'pointer', color: 'muted' },
  '& table': { borderCollapse: 'collapse', marginTop: '0.3rem', width: '100%' },
  '& th, & td': { textAlign: 'left', padding: '0.1rem 0.4rem 0.1rem 0', verticalAlign: 'top' },
  '& th': { color: 'muted', fontWeight: 600 },
  '& td': { whiteSpace: 'nowrap' },
});

function seconds(value: number | undefined): string {
  return value === undefined ? '–' : `${value.toFixed(3)}s`;
}

function buildLine(side: StageSide): string {
  return side.buildSeconds === undefined
    ? ''
    : ` · build ${seconds(side.buildStartSeconds)} +${seconds(side.buildSeconds)}`;
}

function overlapWords(table: StageTable): string {
  const built = table.sides.filter((side) => side.buildSeconds !== undefined);
  if (built.length === 0) return 'no build span in this open';
  if (built.length === 1) return 'one side build';
  return table.buildOverlap ? 'the two side builds overlapped' : 'the two side builds did not overlap';
}

function Rows({ table }: { table: StageTable }) {
  return (
    <table>
      <thead>
        <tr>
          <th>stage</th>
          <th>read</th>
          <th>offset</th>
          <th>seconds</th>
        </tr>
      </thead>
      <tbody>
        {table.stages.map((row, index) => (
          <tr
            key={`${row.read}:${row.stage}:${index}`}
            data-stage={row.stage}
            data-cache={row.cache ?? undefined}
          >
            <td>
              {row.stage}
              {row.side ? ` · ${row.side}` : ''}
              {row.cache ? ` · ${row.cache}` : ''}
              {row.detail ? ` · ${row.detail}` : ''}
            </td>
            <td>{row.read.replace('/api/review/', '')}</td>
            <td>{seconds(row.offsetSeconds)}</td>
            <td>{seconds(row.seconds)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Body({ table }: { table: StageTable }) {
  return (
    <div data-testid="review-stages-body">
      <p data-testid="review-stages-total">
        total {seconds(table.totalSeconds)} · {table.closed ? 'closed' : 'still open'} · {overlapWords(table)}
        {table.dropped === undefined ? '' : ` · ${table.dropped} rows dropped at the bound`}
      </p>
      <ul>
        {table.sides.map((side) => (
          <li
            key={side.side}
            data-testid={`review-stages-side-${side.side}`}
            data-cache={side.cache}
            data-state={side.state}
          >
            {side.side} · {side.cache} · {side.state}
            {side.tree ? ` · ${side.tree}` : ''}
            {buildLine(side)}
          </li>
        ))}
      </ul>
      <Rows table={table} />
    </div>
  );
}

export function StagesLine({ repo, master, leaf }: { repo: string; master: string; leaf: string }) {
  const [state, setState] = useState<State>({ kind: 'idle' });
  const load = (): void => {
    if (state.kind !== 'idle') return;
    const open = lastReviewOpen();
    if (open === null || open.leaf !== [repo, master, leaf].join('/')) {
      setState({ kind: 'absent', detail: 'This page has not opened a review of this leaf yet.' });
      return;
    }
    setState({ kind: 'loading' });
    void fetch(`/api/review/intent/stages?open=${encodeURIComponent(open.id)}`)
      .then(async (response) => {
        const body = (await response.json()) as { detail?: string; open?: StageTable };
        if (!response.ok || body.open === undefined) {
          throw new Error(body.detail ?? `the stage table could not be read (${response.status})`);
        }
        setState({ kind: 'ready', table: body.open });
      })
      .catch((error: unknown) => {
        setState({ kind: 'absent', detail: error instanceof Error ? error.message : String(error) });
      });
  };
  return (
    <details className={line} data-disclosure="identifiers" data-testid="review-stages">
      <summary onClick={load}>Stages · this open&apos;s stage table</summary>
      {state.kind === 'loading' ? <p>Reading the stage table…</p> : null}
      {state.kind === 'absent' ? <p data-testid="review-stages-absent">{state.detail}</p> : null}
      {state.kind === 'ready' ? <Body table={state.table} /> : null}
    </details>
  );
}
