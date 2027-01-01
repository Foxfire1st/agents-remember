import { useCallback, useEffect, useRef, useState } from "react";
import {
  useDefaultLayout,
  useGroupRef,
  usePanelRef,
  type Layout,
  type LayoutChangedMeta,
} from "react-resizable-panels";

import { css } from "../../styled-system/css";

// The one shared sidebar toggle (MIK-R89 v2 rule 8, D359): every left and right sidebar of every page
// is hidden and shown by this control, and nothing else. The control lives in the main column, at its
// edge, never inside the sidebar it hides, so it stays reachable while that sidebar is hidden. Its look
// follows the developer's reference (panel-toggle-icon-reference-D359.png): a rounded frame with one
// divider near the panel's side, its band filled while the panel is shown.
//
// The state is remembered per page and side under `cockpit.sidebar.<page>.<side>`. The review page's
// chat side is the one exception: it always opens closed, so it is held in memory only
// (`remember: false`) and its owner resets it for each review it opens.

export type SidebarSide = "left" | "right";
export type SidebarPage = "operations" | "knowledge" | "files" | "changeset" | "notes" | "review" | "settings";

export function sidebarKey(page: SidebarPage, side: SidebarSide): string {
  return `cockpit.sidebar.${page}.${side}`;
}

function storage(): Storage | undefined {
  try {
    return globalThis.localStorage;
  } catch {
    return undefined;
  }
}

function readOpen(key: string, fallback: boolean): boolean {
  try {
    const raw = storage()?.getItem(key);
    return raw === "1" ? true : raw === "0" ? false : fallback;
  } catch {
    return fallback;
  }
}

export interface SidebarState {
  open: boolean;
  setOpen: (next: boolean) => void;
  toggle: () => void;
}

export function useSidebar(
  page: SidebarPage,
  side: SidebarSide,
  options: { remember?: boolean; initial?: boolean } = {},
): SidebarState {
  const remember = options.remember ?? true;
  const initial = options.initial ?? true;
  const key = sidebarKey(page, side);
  const [open, setState] = useState<boolean>(() => (remember ? readOpen(key, initial) : initial));
  const setOpen = useCallback(
    (next: boolean) => {
      setState(next);
      if (!remember) return;
      try {
        storage()?.setItem(key, next ? "1" : "0");
      } catch {
        // A storage failure keeps the choice for this page's lifetime only.
      }
    },
    [key, remember],
  );
  const toggle = useCallback(() => setOpen(!open), [open, setOpen]);
  return { open, setOpen, toggle };
}

// A resizable page's sidebar (react-resizable-panels) is hidden in place: the panel and its
// handle stay mounted, so the sidebar's own state survives, and the panel collapses to its
// zero collapsed size, so the main panel takes the whole row. The library restores the sidebar's
// own size when it expands again. A hidden panel is out of reach.
//
// v4 hides a panel by collapsing it: its own class and style reach an inner wrapper rather than
// the element the group lays out, so a display rule on the panel would leave the row unfilled.
export function useSidebarPanelProps(open: boolean) {
  const panel = usePanelRef();
  // After the group's own layout has been applied: a child's layout effect runs before the Group
  // registers itself, and a mount-time layout effect can be overwritten by the initial layout.
  useEffect(() => {
    const handle = panel.current;
    if (handle === null) return;
    if (open) handle.expand();
    else handle.collapse();
  }, [open, panel]);
  return {
    collapsible: true,
    collapsedSize: "0%",
    panelRef: panel,
    "aria-hidden": open ? undefined : true,
    inert: open ? undefined : true,
  } as const;
}

export function sidebarHandleProps(open: boolean) {
  return open ? {} : ({ style: { display: "none" }, disabled: true } as const);
}

export type SidebarPanelProps = ReturnType<typeof useSidebarPanelProps>;

// A separator drag can cross v4's own collapse threshold and leave a collapsible sidebar at 0 px
// while the application still says it is open: no aria-hidden, its focusable content in the tab
// order, the toggle aria-expanded="true", and the collapsed 0/100 layout written over the user's
// split, so the next expand or mount comes back at minSize. A drag to the zero edge is the same
// request as the toggle's hide, so it is taken as one: open turns false, the layout from before
// the drag returns and the panel collapses from there, which makes the remembered size the split.
// The collapsed layout is never stored. Only a user drag is treated this way; the toggle's own
// collapse and the library's other layout changes pass through untouched.
export function useSidebarPanelLayout(
  layoutId: string,
  sidebar: SidebarPanelProps,
  setOpen: (next: boolean) => void,
) {
  const group = useGroupRef();
  const { defaultLayout, onLayoutChanged: persist } = useDefaultLayout({
    id: layoutId,
    onlySaveAfterUserInteractions: true,
  });
  const openLayout = useRef<Layout | null>(null);
  // The group's effects run before this one, so its first layout is readable here; a drag that is
  // the first user action still has a split to return to.
  useEffect(() => {
    const current = group.current;
    if (current !== null && sidebar.panelRef.current?.isCollapsed() !== true) {
      openLayout.current = current.getLayout();
    }
  }, [group, sidebar.panelRef]);
  const onLayoutChanged = useCallback(
    (next: Layout, meta: LayoutChangedMeta) => {
      const handle = sidebar.panelRef.current;
      if (meta.isUserInteraction && handle?.isCollapsed() === true) {
        setOpen(false);
        if (openLayout.current !== null) group.current?.setLayout(openLayout.current);
        handle.collapse();
        return;
      }
      if (handle?.isCollapsed() !== true) openLayout.current = next;
      persist(next, meta);
    },
    [group, persist, setOpen, sidebar.panelRef],
  );
  return { groupRef: group, defaultLayout, onLayoutChanged };
}

const look = css({
  width: "26px",
  height: "24px",
  display: "inline-grid",
  placeItems: "center",
  flex: "none",
  padding: "0",
  background: "transparent",
  borderWidth: "1px",
  borderStyle: "solid",
  borderColor: "transparent",
  borderRadius: "3px",
  color: "muted",
  cursor: "pointer",
  _hover: { color: "cyan", borderColor: "grid", background: "bgPanel" },
  "&[aria-expanded='true']": { color: "cyan" },
  _focusVisible: { outlineWidth: "1px", outlineStyle: "solid", outlineColor: "amber", outlineOffset: "1px" },
  "& svg": { width: "16px", height: "16px", display: "block" },
});

export interface SidebarToggleProps {
  side: SidebarSide;
  open: boolean;
  onToggle: () => void;
  // What the sidebar holds, in the accessible name: "Tree sidebar", "Chat sidebar", "Task list sidebar".
  name: string;
  // The id of the sidebar element (aria-controls), when it has one.
  controls?: string;
  // The key that toggles it, shown in the title (the review page's `[` and `]`).
  keyHint?: string;
  testId?: string;
}

export function SidebarToggle({ side, open, onToggle, name, controls, keyHint, testId }: SidebarToggleProps) {
  const line = side === "right" ? 10.5 : 5.5;
  const bandX = side === "right" ? 10.5 : 1.5;
  const title = `${open ? "Hide" : "Show"} ${name.toLowerCase()}${keyHint ? ` (${keyHint})` : ""}`;
  return (
    <button
      type="button"
      className={look}
      aria-label={name}
      aria-expanded={open}
      aria-controls={controls}
      title={title}
      data-testid={testId}
      data-sidebar-side={side}
      onClick={onToggle}
    >
      <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.25" aria-hidden="true">
        <rect x="1.5" y="2.5" width="13" height="11" rx="1.6" />
        {open ? (
          <rect x={bandX} y="2.5" width="4" height="11" fill="currentColor" fillOpacity=".28" stroke="none" />
        ) : null}
        <line x1={line} y1="2.5" x2={line} y2="13.5" />
      </svg>
    </button>
  );
}
