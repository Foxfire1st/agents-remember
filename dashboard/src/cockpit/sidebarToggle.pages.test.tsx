// MIK-R89 v2 rule 8 and evidence 12: one shared toggle hides and shows every sidebar of every page.
// Each page is walked the same way: hide the sidebar, the toggle stays focusable, the main column
// takes the width, the choice is stored per page and side, and a new mount (a reload) restores it.
// The review page's two sides are walked in reviewChatColumn.test.tsx (chat) and by the review
// surface's own tests (tree).
import { act, cleanup, fireEvent, render, waitFor, type RenderResult } from '@testing-library/react';
import { useEffect, useState, type RefObject } from 'react';
import {
  Group,
  Panel,
  Separator,
  type GroupImperativeHandle,
  type Layout,
  type LayoutChangedMeta,
  type PanelImperativeHandle,
} from 'react-resizable-panels';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { dashboardStore } from '../data/store';
import { readerHash } from '../data/knowledgeReader';
import { GALLERY } from '../dev/fixtures';
import {
  sidebarKey,
  useSidebarPanelLayout,
  useSidebarPanelProps,
  type SidebarPage,
  type SidebarSide,
} from '../grammar/SidebarToggle';
import { ChangeSetViewer } from '../panels/changeset/ChangeSetViewer';
import { FileViewer } from '../panels/file-viewer/FileViewer';
import { KnowledgeReader } from '../panels/knowledge-reader/KnowledgeReader';
import { NotesReaderViewer } from '../panels/notes-reader/NotesReaderViewer';
import { SettingsPanel } from '../panels/settings/SettingsPanel';
import { CockpitShell } from './Cockpit';

// The diff column is CodeMirror; the walk needs only the layout around it.
vi.mock('../panels/changeset/ChangeSetPane', () => ({
  ChangeSetPane: ({ diff }: { diff: { path: string } }) => <div data-testid="changeset-pane">{diff.path}</div>,
}));

const CHANGESET = {
  scope: 'wt-a',
  code: [{ path: 'a.ts', insertions: 1, deletions: 0, status: 'M' }],
  memory: [],
  counters: {
    code: { files: 1, insertions: 1, deletions: 0 },
    memory: { files: 0, insertions: 0, deletions: 0 },
  },
};

function answer(url: string): { status: number; body: unknown } {
  if (url.startsWith('/api/files/repos'))
    return { status: 200, body: { repos: [{ repo: 'repo-a', mainline: { label: 'main' }, worktrees: [] }] } };
  if (url.startsWith('/api/changeset/task')) return { status: 200, body: CHANGESET };
  if (url.startsWith('/api/knowledge/')) return { status: 200, body: { state: 'refused', detail: 'not served here' } };
  if (url.startsWith('/api/settings/state')) {
    return {
      status: 200,
      body: {
        ok: true,
        userPath: '~/.config/agents-remember/settings.json',
        repoId: null,
        etag: 'e1',
        writeToken: 'tok-1',
        hostOnline: true,
        hostStatusDetail: null,
        loadError: null,
        protection: {
          userPath: '~/.config/agents-remember/settings.json',
          fileExists: true,
          fileOpen: false,
          folderOpen: false,
          closeCommand: 'agents-remember settings-close',
          editCommand: 'agents-remember settings-edit',
        },
        settings: {
          roles: {},
          rolesPerLevel: {},
          spawn: {},
          harnesses: {},
          curatorPipeline: {},
          loops: {},
          roleMessageLimit: null,
          landing: {},
          qualityGate: {},
        },
        preservedExtraArgs: { roles: {}, rolesPerLevel: {}, harnesses: {} },
        provenance: { repo: null, repoOverride: { source: null, fields: {} }, hostProfileMatches: {} },
        availableRepos: [],
        installation: {},
      },
    };
  }
  if (url.startsWith('/api/settings/catalog')) {
    return {
      status: 200,
      body: {
        ok: true,
        hostOnline: true,
        agents: [],
        curatorPipelineAgent: null,
        roleProfiles: [],
        roleProfilesReadAt: null,
        catalogOrigin: 'paseo:live',
        catalogDiscovery: { source: 'fresh', readAt: null },
        modelOptions: null,
        error: null,
      },
    };
  }
  return { status: 404, body: null };
}

beforeEach(() => {
  vi.stubGlobal('CSS', { escape: (value: string) => value });
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string) => {
      const { status, body } = answer(String(url));
      return new Response(JSON.stringify(body), { status });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  dashboardStore.getState().reset();
  window.localStorage.clear();
  window.location.hash = '';
});

interface PageWalk {
  name: string;
  page: SidebarPage;
  side: SidebarSide;
  mount: () => RenderResult;
  // The sidebar element the toggle hides, once the page has drawn it.
  sidebar: (view: RenderResult) => HTMLElement;
  // The main column takes the hidden sidebar's width.
  mainTakesWidth: (view: RenderResult, sidebar: HTMLElement) => void;
}

// A resizable page: the sidebar panel collapses to its zero collapsed size and its handle leaves
// the row, so the main panel is the row's one grown panel and takes the released width.
function panelGroupFilled(_view: RenderResult, sidebar: HTMLElement) {
  const group = sidebar.parentElement!;
  expect(sidebar.style.flexGrow).toBe('0');
  const grown = [...group.children].filter((child) => Number((child as HTMLElement).style.flexGrow) > 0);
  expect(grown).toHaveLength(1);
  expect(grown[0].hasAttribute('data-panel')).toBe(true);
  const handle = [...group.children].find((child) => child.hasAttribute('data-separator'))!;
  expect((handle as HTMLElement).style.display).toBe('none');
}

function operations(side: SidebarSide, columns: string): PageWalk {
  return {
    name: `Operations ${side}`,
    page: 'operations',
    side,
    mount: () => {
      dashboardStore.getState().applySnapshot(GALLERY.find((entry) => entry.name === 'engine-fleet')!.projection);
      return render(<CockpitShell initialView="operations" />);
    },
    sidebar: (view) => view.container.querySelector<HTMLElement>(side === 'left' ? '.rail--left' : '.rail--right')!,
    mainTakesWidth: (view) =>
      expect(view.container.querySelector<HTMLElement>('.shell__body')!.style.gridTemplateColumns).toBe(columns),
  };
}

function knowledge(side: SidebarSide): PageWalk {
  return {
    name: `Knowledge ${side}`,
    page: 'knowledge',
    side,
    mount: () => {
      window.location.hash = readerHash({ repo: 'repo-a', commit: 'published', view: 'path', path: '.' });
      return render(<KnowledgeReader />);
    },
    sidebar: (view) =>
      view.container.querySelector<HTMLElement>(side === 'left' ? '[data-reader-tree]' : '[data-reader-aside]')!,
    mainTakesWidth: panelGroupFilled,
  };
}

const PAGES: PageWalk[] = [
  operations('left', 'minmax(380px, 1fr) 300px'),
  operations('right', '340px minmax(380px, 1fr)'),
  knowledge('left'),
  knowledge('right'),
  {
    name: 'File Viewer',
    page: 'files',
    side: 'left',
    mount: () => render(<FileViewer />),
    sidebar: (view) => view.container.querySelector<HTMLElement>('[data-group] > [data-panel]')!,
    mainTakesWidth: panelGroupFilled,
  },
  {
    name: 'change-set page',
    page: 'changeset',
    side: 'left',
    mount: () => render(<ChangeSetViewer repo="repo-a" scope="wt-a" onBack={() => {}} />),
    sidebar: (view) => view.container.querySelector<HTMLElement>('[data-group] > [data-panel]')!,
    mainTakesWidth: panelGroupFilled,
  },
  {
    name: 'notes reader',
    page: 'notes',
    side: 'left',
    mount: () =>
      render(
        <NotesReaderViewer kind="notes" repo="repo-a" master="ops" folder onSelectNote={() => {}} onBack={() => {}} />,
      ),
    sidebar: (view) => view.container.querySelector<HTMLElement>('[data-group] > [data-panel]')!,
    mainTakesWidth: panelGroupFilled,
  },
  {
    name: 'Settings',
    page: 'settings',
    side: 'left',
    mount: () => render(<SettingsPanel active={true} />),
    sidebar: (view) => view.getByTestId('settings-section-rail'),
    mainTakesWidth: (_view, sidebar) => {
      expect(sidebar.style.display).toBe('none');
      expect(sidebar.parentElement!.style.gridTemplateColumns).toBe('minmax(0px, 1fr)');
    },
  },
];

async function drawn(walk: PageWalk, view: RenderResult): Promise<{ toggle: HTMLElement; sidebar: HTMLElement }> {
  const toggle = await view.findByTestId(`sidebar-toggle-${walk.page}-${walk.side}`);
  await waitFor(() => expect(walk.sidebar(view)).toBeTruthy());
  return { toggle, sidebar: walk.sidebar(view) };
}

describe('every sidebar has the one shared toggle (MIK-R89 v2 rule 8)', () => {
  it.each(PAGES)('$name: hides, stays reachable, gives its width, is remembered', async (walk) => {
    const first = walk.mount();
    const { toggle, sidebar } = await drawn(walk, first);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(sidebar.style.flexGrow).not.toBe('0');

    fireEvent.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    expect(sidebar.getAttribute('aria-hidden')).toBe('true');
    // The toggle is not inside what it hides: it stays in reach at the main column's edge.
    expect(sidebar.contains(toggle)).toBe(false);
    act(() => toggle.focus());
    expect(document.activeElement).toBe(toggle);
    walk.mainTakesWidth(first, sidebar);
    expect(window.localStorage.getItem(sidebarKey(walk.page, walk.side))).toBe('0');
    first.unmount();
    if (walk.page === 'knowledge') window.location.hash = '';

    // A reload restores the hidden side, and the toggle shows it again. (The jsdom layout engine
    // only applies an imperative collapse after its first layout, so the reload asserts the
    // remembered state and the expand; the released width is asserted on the click above.)
    const second = walk.mount();
    const again = await drawn(walk, second);
    expect(again.toggle.getAttribute('aria-expanded')).toBe('false');
    expect(again.sidebar.getAttribute('aria-hidden')).toBe('true');
    fireEvent.click(again.toggle);
    expect(again.sidebar.style.flexGrow).not.toBe('0');
    expect(again.sidebar.getAttribute('aria-hidden')).not.toBe('true');
    expect(window.localStorage.getItem(sidebarKey(walk.page, walk.side))).toBe('1');
  });

  it('draws no toggle where a page has no sidebar: the notes reader without a rail', () => {
    const view = render(
      <NotesReaderViewer kind="decisions" repo="repo-a" master="ops" title="Decisions" decisions={[]} onSelectNote={() => {}} onBack={() => {}} />,
    );
    expect(view.getByTestId('notes-reader-viewer')).toBeTruthy();
    expect(view.queryByTestId('sidebar-toggle-notes-left')).toBeNull();
  });
});

interface LayoutProbe {
  group: RefObject<GroupImperativeHandle | null>;
  panel: RefObject<PanelImperativeHandle | null>;
  changed: (layout: Layout, meta: LayoutChangedMeta) => void;
}

function PanelLayoutProbe({ probe }: { probe: { current: LayoutProbe | null } }) {
  const [open, setOpen] = useState(true);
  const sidebar = useSidebarPanelProps(open);
  const layout = useSidebarPanelLayout('test.sidebar.layout', sidebar, setOpen);
  useEffect(() => {
    probe.current = { group: layout.groupRef, panel: sidebar.panelRef, changed: layout.onLayoutChanged };
  }, [layout, probe, sidebar.panelRef]);
  return (
    <>
      <button type="button" data-testid="probe-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
        toggle
      </button>
      <Group groupRef={layout.groupRef} defaultLayout={layout.defaultLayout} onLayoutChanged={layout.onLayoutChanged}>
        <Panel id="probe-side" defaultSize="30%" minSize="15%" {...sidebar}>
          side
        </Panel>
        <Separator />
        <Panel id="probe-main" defaultSize="70%" minSize="40%">
          main
        </Panel>
      </Group>
    </>
  );
}

// react-resizable-panels 4 collapses a collapsible panel when a separator drag crosses its collapse
// threshold. Left alone that put the panel at 0 px while the application still said open: no
// aria-hidden, its focusables in the tab order, the toggle truthy, and the 0/100 layout stored over
// the split. A drag to the zero edge is the same request as the toggle's hide, so it must leave the
// same state and keep the split.
describe('a sidebar drag that collapses the panel', () => {
  it('is taken as the hide: state, aria and the remembered split agree', () => {
    const probe: { current: LayoutProbe | null } = { current: null };
    const view = render(<PanelLayoutProbe probe={probe} />);
    const p = probe.current!;
    const split = { 'probe-side': 26, 'probe-main': 74 };
    // The split the user had before the drag, as the group reports it (jsdom has no pixel layout,
    // so the callback carries it; the real browser probe measures it).
    act(() => p.changed(split, { isUserInteraction: false, requestedLayout: split }));
    act(() => p.panel.current!.collapse());

    const write = vi.spyOn(Storage.prototype, 'setItem');
    const restore = vi.spyOn(p.group.current!, 'setLayout');
    act(() =>
      p.changed(
        { 'probe-side': 0, 'probe-main': 100 },
        { isUserInteraction: true, requestedLayout: { 'probe-side': 0, 'probe-main': 100 } },
      ),
    );

    expect(view.getByTestId('probe-toggle').getAttribute('aria-expanded')).toBe('false');
    expect(view.getByTestId('probe-side').getAttribute('aria-hidden')).toBe('true');
    expect(view.getByTestId('probe-side').hasAttribute('inert')).toBe(true);
    expect(p.panel.current!.isCollapsed()).toBe(true);
    // The split before the drag is put back before the panel collapses again, so the library
    // remembers it, and the collapsed 0/100 layout is not stored.
    expect(restore).toHaveBeenCalledWith(split);
    expect(write).not.toHaveBeenCalled();
    write.mockRestore();
    restore.mockRestore();

    fireEvent.click(view.getByTestId('probe-toggle'));
    expect(view.getByTestId('probe-toggle').getAttribute('aria-expanded')).toBe('true');
    expect(view.getByTestId('probe-side').getAttribute('aria-hidden')).not.toBe('true');
    expect(p.panel.current!.isCollapsed()).toBe(false);
  });

  it('still saves an ordinary separator split', () => {
    const probe: { current: LayoutProbe | null } = { current: null };
    const view = render(<PanelLayoutProbe probe={probe} />);
    const p = probe.current!;
    const dragged = { 'probe-side': 37, 'probe-main': 63 };

    const write = vi.spyOn(Storage.prototype, 'setItem');
    act(() => p.changed(dragged, { isUserInteraction: true, requestedLayout: dragged }));

    expect(write).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(write.mock.calls[0][1]))).toEqual(dragged);
    expect(view.getByTestId('probe-toggle').getAttribute('aria-expanded')).toBe('true');
    write.mockRestore();
  });
});
