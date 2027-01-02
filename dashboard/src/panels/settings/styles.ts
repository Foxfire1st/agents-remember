import { css, cva } from '../../../styled-system/css';
import { viewTabMetrics } from '../../grammar/viewTabLook';

export const settingsShell = css({
  position: 'relative',
  display: 'flex',
  flexDirection: 'column',
  flex: '1',
  height: '100%',
  minHeight: '0',
  minWidth: '0',
  overflow: 'hidden',
  background: 'bg',
  color: 'ink',
  isolation: 'isolate',
  '& ::selection': {
    background: 'oklch(0.82 0.16 75 / 0.28)',
    color: 'ink',
  },
  '& input, & textarea': {
    caretColor: 'amber',
  },
});

export const topHeaderBar = css({
  width: '100%',
  background: 'bg',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'grid',
  flexShrink: 0,
  zIndex: 5,
});

export const topHeaderInner = css({
  width: '100%',
  maxWidth: '57.5rem',
  marginInline: 'auto',
  paddingInline: '1.25rem',
  display: 'flex',
  flexDirection: 'column',
  minWidth: '0',
  '@media (max-width: 40rem)': {
    paddingInline: '0.75rem',
  },
});

export const utilityBar = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.35rem 0.65rem',
  paddingTop: '0.52rem',
  paddingBottom: '0.34rem',
  minWidth: '0',
});

export const utilityCluster = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.28rem',
  minWidth: '0',
});

export const sectionTabList = css({
  display: 'flex',
  alignItems: 'stretch',
  gap: '0.28rem',
  minWidth: '0',
  overflowX: 'auto',
  scrollbarWidth: 'thin',
  scrollbarColor: 'var(--grid) transparent',
});

export const sectionTabButton = cva({
  base: {
    font: 'inherit',
    position: 'relative',
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.32rem',
    paddingInline: '0.3rem',
    paddingTop: '0.32rem',
    paddingBottom: '0.52rem',
    marginBottom: '-1px',
    fontSize: '0.74rem',
    fontWeight: '500',
    letterSpacing: '0.01em',
    background: 'transparent',
    border: 'none',
    borderBottomWidth: '2px',
    borderBottomStyle: 'solid',
    cursor: 'pointer',
    whiteSpace: 'nowrap',
    flexShrink: 0,
    transition: 'color 120ms ease, border-color 120ms ease',
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '-2px',
    },
  },
  variants: {
    active: {
      true: {
        color: 'amber',
        borderBottomColor: 'amber',
        fontWeight: '600',
      },
      false: {
        color: 'muted',
        borderBottomColor: 'transparent',
        _hover: { color: 'ink' },
      },
    },
  },
});

export const tabCountBadge = cva({
  base: {
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    fontSize: '0.63rem',
    fontVariantNumeric: 'tabular-nums',
    lineHeight: '1.2',
    paddingInline: '0.3rem',
    paddingBlock: '0.06rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    whiteSpace: 'nowrap',
  },
  variants: {
    tone: {
      active: {
        color: 'amber',
        borderColor: 'oklch(0.82 0.16 75 / 0.45)',
        background: 'oklch(0.82 0.16 75 / 0.1)',
      },
      idle: {
        color: 'muted',
        borderColor: 'oklch(0.3 0.02 250 / 0.85)',
        background: 'bgPanel',
      },
    },
  },
});

export const utilityDivider = css({
  width: '1px',
  height: '0.95rem',
  background: 'grid',
  flexShrink: 0,
  marginInline: '0.12rem',
  '@media (max-width: 40rem)': { display: 'none' },
});

export const barGroup = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.45rem',
  minWidth: '0',
});

export const hostIndicator = cva({
  base: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.3rem',
    fontSize: '0.7rem',
    fontWeight: '600',
    whiteSpace: 'nowrap',
  },
  variants: {
    online: {
      true: { color: 'mint' },
      false: { color: 'alarm' },
    },
  },
});

export const hostDot = cva({
  base: {
    width: '6px',
    height: '6px',
    borderRadius: '999px',
    display: 'inline-block',
    flexShrink: 0,
  },
  variants: {
    online: {
      true: { background: 'mint' },
      false: { background: 'alarm' },
    },
  },
});

export const protectionStatusBadge = cva({
  base: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.24rem',
    fontSize: '0.69rem',
    paddingInline: '0.26rem',
    paddingBlock: '0.14rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    whiteSpace: 'nowrap',
    '& svg': { width: '12px', height: '12px', flexShrink: 0 },
  },
  variants: {
    locked: {
      true: { color: 'muted', borderColor: 'transparent', background: 'transparent' },
      false: {
        color: 'amber',
        borderColor: 'oklch(0.82 0.16 75 / 0.55)',
        background: 'oklch(0.82 0.16 75 / 0.12)',
      },
    },
  },
});

export const utilityButton = cva({
  base: {
    font: 'inherit',
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    gap: '0.24rem',
    fontSize: '0.7rem',
    lineHeight: '1.25',
    paddingInline: '0.46rem',
    paddingBlock: '0.24rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    cursor: 'pointer',
    whiteSpace: 'nowrap',
    transition: 'background-color 120ms ease, border-color 120ms ease, color 120ms ease',
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '1px',
    },
    _disabled: { opacity: '0.45', cursor: 'not-allowed' },
  },
  variants: {
    active: {
      true: {
        background: 'oklch(0.85 0.13 200 / 0.14)',
        borderColor: 'cyan',
        color: 'cyan',
      },
      false: {
        background: 'bgPanel',
        borderColor: 'grid',
        color: 'ink',
        _hover: { borderColor: 'cyan', color: 'ink' },
      },
    },
  },
});

export const unsavedPill = css({
  display: 'inline-flex',
  alignItems: 'center',
  fontSize: '0.69rem',
  fontWeight: '600',
  fontVariantNumeric: 'tabular-nums',
  paddingInline: '0.4rem',
  paddingBlock: '0.18rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'oklch(0.82 0.16 75 / 0.5)',
  borderRadius: '2px',
  background: 'oklch(0.82 0.16 75 / 0.12)',
  color: 'amber',
  whiteSpace: 'nowrap',
});

export const primarySaveButton = cva({
  base: {
    font: 'inherit',
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    fontSize: '0.71rem',
    fontWeight: '700',
    fontVariantNumeric: 'tabular-nums',
    lineHeight: '1.25',
    paddingInline: '0.65rem',
    paddingBlock: '0.24rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    whiteSpace: 'nowrap',
    transition: 'opacity 120ms ease, background-color 120ms ease, border-color 120ms ease',
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '2px',
    },
  },
  variants: {
    ready: {
      true: {
        background: 'amber',
        color: 'bg',
        borderColor: 'amber',
        cursor: 'pointer',
        _hover: { opacity: '0.92' },
      },
      false: {
        background: 'bgPanel',
        color: 'muted',
        borderColor: 'grid',
        opacity: '0.55',
        cursor: 'not-allowed',
      },
    },
  },
});

export const blockedHintButton = css({
  font: 'inherit',
  fontSize: '0.69rem',
  paddingInline: '0.42rem',
  paddingBlock: '0.2rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'oklch(0.67 0.22 25 / 0.65)',
  borderRadius: '2px',
  background: 'oklch(0.67 0.22 25 / 0.12)',
  color: 'alarm',
  cursor: 'pointer',
  whiteSpace: 'nowrap',
  _hover: { borderColor: 'alarm' },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '1px',
  },
});

export const statusChip = cva({
  base: {
    fontSize: '0.64rem',
    letterSpacing: '0.06em',
    textTransform: 'uppercase',
    fontVariantNumeric: 'tabular-nums',
    paddingInline: '0.38rem',
    paddingBlock: '0.12rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    background: 'bg',
    whiteSpace: 'nowrap',
  },
  variants: {
    tone: {
      live: { color: 'mint', borderColor: 'oklch(0.88 0.16 165 / 0.45)' },
      warn: { color: 'amber', borderColor: 'oklch(0.82 0.16 75 / 0.5)' },
      alarm: { color: 'alarm', borderColor: 'oklch(0.67 0.22 25 / 0.55)' },
      info: { color: 'cyan', borderColor: 'oklch(0.85 0.13 200 / 0.45)' },
      quiet: { color: 'muted', borderColor: 'grid' },
    },
  },
});

export const bannerStack = css({
  width: '100%',
  maxWidth: '57.5rem',
  marginInline: 'auto',
  paddingInline: '1.25rem',
  paddingTop: '0.65rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '0.45rem',
  flexShrink: 0,
  '@media (max-width: 40rem)': {
    paddingInline: '0.75rem',
  },
});

export const bannerBox = cva({
  base: {
    display: 'flex',
    flexWrap: 'wrap',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: '0.5rem',
    paddingInline: '0.75rem',
    paddingBlock: '0.5rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '3px',
    background: 'bgPanel',
    fontSize: '0.75rem',
    lineHeight: '1.45',
  },
  variants: {
    tone: {
      alarm: { borderColor: 'alarm', color: 'ink' },
      warn: { borderColor: 'amber', color: 'ink' },
      info: { borderColor: 'cyan', color: 'ink' },
      live: { borderColor: 'mint', color: 'ink' },
    },
  },
});

export const bannerTitle = cva({
  base: { fontWeight: '700', marginRight: '0.4rem' },
  variants: {
    tone: {
      alarm: { color: 'alarm' },
      warn: { color: 'amber' },
      info: { color: 'cyan' },
      live: { color: 'mint' },
    },
  },
});

export const commandCode = css({
  display: 'inline-block',
  paddingInline: '0.4rem',
  paddingBlock: '0.22rem',
  background: 'bg',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'oklch(0.3 0.02 250 / 0.8)',
  borderRadius: '2px',
  color: 'amber',
  fontSize: '0.65rem',
  letterSpacing: '-0.01em',
  overflowWrap: 'anywhere',
});

export const diffWrap = css({
  width: '100%',
  maxWidth: '57.5rem',
  marginInline: 'auto',
  paddingInline: '1.25rem',
  paddingTop: '0.6rem',
  flexShrink: 0,
  '@media (max-width: 40rem)': {
    paddingInline: '0.75rem',
  },
});

export const diffContainer = css({
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'cyan',
  borderRadius: '3px',
  background: 'bgPanel',
  overflow: 'hidden',
});

export const diffHeader = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  paddingInline: '0.75rem',
  paddingBlock: '0.4rem',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'grid',
  fontSize: '0.72rem',
  color: 'cyan',
  textTransform: 'uppercase',
  letterSpacing: '0.08em',
});

export const diffPre = css({
  margin: '0',
  padding: '0.6rem 0.75rem',
  maxHeight: '13rem',
  overflow: 'auto',
  fontSize: '0.74rem',
  lineHeight: '1.5',
  background: 'bg',
  scrollbarWidth: 'thin',
  scrollbarColor: 'var(--grid) transparent',
});

export const diffLine = cva({
  base: { display: 'block', whiteSpace: 'pre', minWidth: 'max-content' },
  variants: {
    kind: {
      add: { color: 'mint' },
      del: { color: 'alarm' },
      hunk: { color: 'cyan' },
      ctx: { color: 'muted' },
    },
  },
});

export const tabPanelContainer = css({
  display: 'flex',
  flexDirection: 'column',
  flex: '1',
  minHeight: '0',
  minWidth: '0',
  overflowY: 'auto',
  overscrollBehavior: 'contain',
  paddingBlock: '1.25rem 2rem',
  scrollbarWidth: 'thin',
  scrollbarColor: 'var(--grid) transparent',
  '@media (max-width: 40rem)': {
    paddingBlock: '0.85rem 1.4rem',
  },
});

export const singleColumnStack = css({
  width: '100%',
  maxWidth: '57.5rem',
  marginInline: 'auto',
  paddingInline: '1.25rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '1.1rem',
  minWidth: '0',
  '@media (max-width: 40rem)': {
    paddingInline: '0.75rem',
    gap: '0.85rem',
  },
});

export const sectionSurface = css({
  background: 'bgPanel',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  display: 'flex',
  flexDirection: 'column',
  minWidth: '0',
});

export const surfaceHeader = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  paddingInline: '0.95rem',
  paddingBlock: '0.6rem',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'oklch(0.3 0.02 250 / 0.65)',
});

export const sectionHead = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
});

export const sectionTitle = css({
  margin: '0',
  fontSize: '0.73rem',
  fontWeight: '700',
  letterSpacing: '0.1em',
  textTransform: 'uppercase',
  color: 'cyan',
});

export const flowSection = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.72rem',
  paddingTop: '1.1rem',
  borderTopWidth: '1px',
  borderTopStyle: 'solid',
  borderTopColor: 'oklch(0.3 0.02 250 / 0.55)',
  minWidth: '0',
  '&:first-child': {
    paddingTop: '0',
    borderTopWidth: '0',
  },
});

export const tableScroll = css({
  width: '100%',
  overflowX: 'auto',
});

export const fleetTable = css({
  width: '100%',
  borderCollapse: 'collapse',
  tableLayout: 'fixed',
  fontSize: '0.72rem',
  fontVariantNumeric: 'tabular-nums',
  '& col:nth-child(1)': { width: '21.5%' },
  '& col:nth-child(2)': { width: '28.5%' },
  '& col:nth-child(3)': { width: '22.5%' },
  '& col:nth-child(4)': { width: 'auto' },
  '& col:nth-child(5)': { width: '2.1rem' },
  '& th': {
    textAlign: 'left',
    fontSize: '0.66rem',
    fontWeight: '600',
    letterSpacing: '0.07em',
    textTransform: 'uppercase',
    color: 'muted',
    paddingInline: '0.45rem',
    paddingBlock: '0.5rem',
    borderBottomWidth: '1px',
    borderBottomStyle: 'solid',
    borderBottomColor: 'grid',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
  },
  '& th:first-child, & td:first-child': {
    paddingLeft: '0.95rem',
  },
  '& th:last-child, & td:last-child': {
    paddingLeft: '0.2rem',
    paddingRight: '0.85rem',
    textAlign: 'right',
    overflow: 'visible',
    textOverflow: 'clip',
  },
  '& td': {
    paddingInline: '0.45rem',
    paddingBlock: '0.6rem',
    borderBottomWidth: '1px',
    borderBottomStyle: 'solid',
    borderBottomColor: 'oklch(0.3 0.02 250 / 0.42)',
    color: 'ink',
    verticalAlign: 'middle',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
  },
  '& tbody tr': {
    position: 'relative',
    transition: 'background-color 120ms ease',
    _hover: { background: 'oklch(0.22 0.02 250)' },
  },
  '& tbody tr:last-child td': {
    borderBottomWidth: '0',
  },
  '& tbody tr[data-selected="true"]': {
    background: 'oklch(0.24 0.025 250)',
  },
  '@media (max-width: 40rem)': {
    '& col:nth-child(1)': { width: '40%' },
    '& col:nth-child(2)': { width: 'auto' },
    '& col:nth-child(3), & col:nth-child(4)': { display: 'none' },
    '& col:nth-child(5)': { width: '2rem' },
    '& th:nth-child(3), & td:nth-child(3), & th:nth-child(4), & td:nth-child(4)': {
      display: 'none',
    },
    '& th:first-child, & td:first-child': { paddingLeft: '0.7rem' },
    '& th:last-child, & td:last-child': { paddingLeft: '0.15rem', paddingRight: '0.6rem' },
  },
});

export const fleetRowButton = cva({
  base: {
    font: 'inherit',
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.32rem',
    maxWidth: '100%',
    overflow: 'hidden',
    background: 'transparent',
    border: 'none',
    padding: '0',
    cursor: 'pointer',
    textAlign: 'left',
    fontSize: '0.75rem',
    '& > span:first-child': {
      overflow: 'hidden',
      textOverflow: 'ellipsis',
      whiteSpace: 'nowrap',
    },
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '2px',
    },
    '&::after': {
      content: '""',
      position: 'absolute',
      inset: '0',
    },
  },
  variants: {
    selected: {
      true: { color: 'amber', fontWeight: '700' },
      false: { color: 'ink', fontWeight: '500' },
    },
  },
});

export const rowChevron = cva({
  base: {
    display: 'inline-flex',
    alignItems: 'center',
    justifyContent: 'center',
    flexShrink: 0,
    transition: 'color 120ms ease, transform 120ms ease',
    '@media (prefers-reduced-motion: reduce)': { transition: 'none' },
  },
  variants: {
    selected: {
      true: { color: 'amber', transform: 'translateX(1px)' },
      false: { color: 'oklch(0.55 0.02 250)' },
    },
  },
});

export const formGrid = css({
  display: 'grid',
  gridTemplateColumns: 'repeat(2, minmax(0, 1fr))',
  gap: '0.75rem 0.9rem',
  minWidth: '0',
  '@media (max-width: 40rem)': {
    gridTemplateColumns: 'minmax(0, 1fr)',
  },
});

export const fieldBox = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.28rem',
  minWidth: '0',
});

export const fieldLabel = css({
  fontSize: '0.72rem',
  fontWeight: '500',
  letterSpacing: '0.01em',
  color: 'muted',
});

export const textInput = css({
  font: 'inherit',
  ...viewTabMetrics,
  textTransform: 'none',
  letterSpacing: '0.01em',
  fontSize: '0.76rem',
  fontVariantNumeric: 'tabular-nums',
  paddingInline: '0.58rem',
  paddingBlock: '0.32rem',
  borderStyle: 'solid',
  borderColor: 'grid',
  background: 'bg',
  color: 'ink',
  minWidth: '0',
  width: '100%',
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '1px',
    borderColor: 'amber',
  },
  _disabled: { opacity: '0.55', cursor: 'not-allowed' },
});

export const boundedNumericInput = css({
  font: 'inherit',
  ...viewTabMetrics,
  textTransform: 'none',
  letterSpacing: '0.01em',
  fontSize: '0.76rem',
  fontVariantNumeric: 'tabular-nums',
  paddingInline: '0.58rem',
  paddingBlock: '0.32rem',
  borderStyle: 'solid',
  borderColor: 'grid',
  background: 'bgPanel',
  color: 'ink',
  minWidth: '0',
  width: '100%',
  maxWidth: '14rem',
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '1px',
    borderColor: 'amber',
  },
  _disabled: { opacity: '0.55', cursor: 'not-allowed' },
});

export const notesTextarea = css({
  font: 'inherit',
  fontSize: '0.76rem',
  lineHeight: '1.5',
  padding: '0.52rem 0.65rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
  color: 'ink',
  minHeight: '5rem',
  resize: 'vertical',
  width: '100%',
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '1px',
    borderColor: 'amber',
  },
  _disabled: { opacity: '0.55', cursor: 'not-allowed' },
});

export const hintText = css({
  fontSize: '0.72rem',
  fontWeight: '400',
  color: 'muted',
  lineHeight: '1.48',
  maxWidth: '72ch',
});

export const warningText = css({
  fontSize: '0.72rem',
  color: 'amber',
  lineHeight: '1.45',
});

export const errorText = css({
  fontSize: '0.72rem',
  color: 'alarm',
  lineHeight: '1.45',
});

export const featureList = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.5rem',
});

export const collapsibleToggle = css({
  font: 'inherit',
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  width: '100%',
  background: 'transparent',
  border: 'none',
  paddingBlock: '0.2rem',
  paddingInline: '0',
  color: 'muted',
  fontSize: '0.74rem',
  fontWeight: '600',
  cursor: 'pointer',
  textAlign: 'left',
  _hover: { color: 'ink' },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '2px',
  },
});

export const mutedCell = css({ color: 'muted' });
export const cautionCell = css({ color: 'amber', fontWeight: '500' });
export const amberDot = css({ color: 'amber', fontSize: '0.62rem', lineHeight: '1' });
export const alarmDot = css({ color: 'alarm', fontSize: '0.62rem', lineHeight: '1' });

export const chipRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.38rem',
});

export const inlineInputRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.45rem',
});

export const switchButton = cva({
  base: {
    font: 'inherit',
    fontSize: '0.68rem',
    fontWeight: '700',
    letterSpacing: '0.08em',
    textTransform: 'uppercase',
    paddingInline: '0.62rem',
    paddingBlock: '0.22rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    cursor: 'pointer',
    whiteSpace: 'nowrap',
    transition: 'border-color 120ms ease, color 120ms ease, background-color 120ms ease',
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '1px',
    },
    _disabled: { opacity: '0.5', cursor: 'not-allowed' },
  },
  variants: {
    checked: {
      true: {
        color: 'cyan',
        borderColor: 'oklch(0.85 0.13 200 / 0.6)',
        background: 'oklch(0.85 0.13 200 / 0.12)',
      },
      false: {
        color: 'muted',
        borderColor: 'grid',
        background: 'bg',
      },
    },
  },
});

export const provenanceList = css({
  margin: '0',
  paddingLeft: '1rem',
  fontSize: '0.74rem',
  color: 'ink',
  lineHeight: '1.5',
});

export const statusFooter = css({
  width: '100%',
  background: 'bgPanel',
  borderTopWidth: '1px',
  borderTopStyle: 'solid',
  borderTopColor: 'grid',
  fontSize: '0.71rem',
  fontVariantNumeric: 'tabular-nums',
  color: 'muted',
  flexShrink: 0,
  zIndex: 5,
});

export const statusFooterInner = css({
  width: '100%',
  maxWidth: '57.5rem',
  marginInline: 'auto',
  paddingInline: '1.25rem',
  paddingBlock: '0.42rem',
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.25rem 0.9rem',
  '@media (max-width: 40rem)': {
    paddingInline: '0.75rem',
    paddingBlock: '0.32rem',
    fontSize: '0.68rem',
  },
});

export const footerReassurance = css({
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.4rem',
  '@media (max-width: 40rem)': {
    display: 'none',
  },
});
