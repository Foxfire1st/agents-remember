// The Stages line (LRL-R03) reads this page's last open's table once, on the reader's click, and
// names the stage rows, both side cache states and the build spans; it never sends an opening read.
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';

import { OPEN_HEADER, openingHeader, resetReviewOpenForTests } from '../../../data/reviewOpen';
import { StagesLine } from './StagesLine';

afterEach(() => {
  cleanup();
  resetReviewOpenForTests();
  vi.unstubAllGlobals();
});

const TABLE = {
  open: 'open-1',
  totalSeconds: 8.25,
  closed: true,
  buildOverlap: true,
  reads: ['/api/review/intent/entries'],
  trees: { memoryBefore: 'tree-b', memoryAfter: 'tree-a' },
  sides: [
    { side: 'before', cache: 'miss', state: 'available', tree: 'tree-b', buildStartSeconds: 0.4, buildSeconds: 7.5 },
    { side: 'after', cache: 'miss', state: 'available', tree: 'tree-a', buildStartSeconds: 0.5, buildSeconds: 7.4 },
  ],
  stages: [
    { stage: 'request', read: '/api/review/intent/entries', offsetSeconds: 0, seconds: 0 },
    { stage: 'side', read: '/api/review/intent/entries', offsetSeconds: 0.4, seconds: 7.5, side: 'before', cache: 'miss' },
  ],
};

// One page load that has started its open: the first opening read mints it.
function openedPage(): string {
  const header = openingHeader('/api/review/intent?repo=r&master=m&leaf=l');
  expect(header).toBeDefined();
  return (header ?? {})[OPEN_HEADER].split(';')[0].trim();
}

function answer(body: unknown, status = 200): ReturnType<typeof vi.fn> {
  const fetch = vi.fn(async () => new Response(JSON.stringify(body), { status }));
  vi.stubGlobal('fetch', fetch);
  return fetch;
}

it("reads the open's table once and draws its spans, cache states and stages", async () => {
  const open = openedPage();
  const fetch = answer({ status: 'stages', open: { ...TABLE, open } });
  const view = render(<StagesLine repo="r" master="m" leaf="l" />);
  fireEvent.click(view.getByText(/Stages/));
  await waitFor(() => expect(view.queryByTestId('review-stages-body')).not.toBeNull());
  expect(fetch.mock.calls[0][0]).toBe(`/api/review/intent/stages?open=${open}`);
  const total = view.getByTestId('review-stages-total').textContent ?? '';
  expect(total).toContain('total 8.250s');
  expect(total).toContain('overlapped');
  const before = view.getByTestId('review-stages-side-before');
  expect(before.getAttribute('data-cache')).toBe('miss');
  expect(before.textContent).toContain('+7.500s');
  expect(view.getByText('side · before · miss').closest('[data-stage="side"]')).not.toBeNull();
});

it('names a half-cached open as one side build and keeps the hit side spanless', async () => {
  const open = openedPage();
  answer({
    status: 'stages',
    open: {
      ...TABLE,
      open,
      buildOverlap: null,
      sides: [
        { side: 'before', cache: 'hit', state: 'available', tree: 'tree-b' },
        { side: 'after', cache: 'miss', state: 'available', tree: 'tree-a', buildStartSeconds: 0.0, buildSeconds: 7.5 },
      ],
      stages: [
        { stage: 'side', read: '/api/review/trees', offsetSeconds: 0, seconds: 0, side: 'before', cache: 'hit' },
        { stage: 'side', read: '/api/review/trees', offsetSeconds: 0, seconds: 7.5, side: 'after', cache: 'miss' },
      ],
    },
  });
  const view = render(<StagesLine repo="r" master="m" leaf="l" />);
  fireEvent.click(view.getByText(/Stages/));
  await waitFor(() => expect(view.queryByTestId('review-stages-body')).not.toBeNull());
  const total = view.getByTestId('review-stages-total').textContent ?? '';
  expect(total).toContain('one side build');
  const before = view.getByTestId('review-stages-side-before');
  expect(before.getAttribute('data-cache')).toBe('hit');
  expect(before.textContent).not.toContain('build');
  expect(view.getByTestId('review-stages-side-after').textContent).toContain('+7.500s');
});

it('reads nothing when this page has not opened a review of the leaf', () => {
  const fetch = vi.fn();
  vi.stubGlobal('fetch', fetch);
  const view = render(<StagesLine repo="r" master="other" leaf="l" />);
  fireEvent.click(view.getByText(/Stages/));
  expect(fetch).not.toHaveBeenCalled();
  expect(view.getByTestId('review-stages-absent').textContent).toContain('has not opened');
});

it('names why a table could not be read instead of drawing an empty one', async () => {
  openedPage();
  answer({ status: 'not-found', detail: 'no open with that id has a stage table' }, 404);
  const view = render(<StagesLine repo="r" master="m" leaf="l" />);
  fireEvent.click(view.getByText(/Stages/));
  await waitFor(() =>
    expect(view.getByTestId('review-stages-absent').textContent).toContain('no open with that id'),
  );
});
