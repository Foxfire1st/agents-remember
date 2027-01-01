import { css, cva } from '../../../styled-system/css';
import { viewTabMetrics } from '../../grammar/viewTabLook';

export const settingsShell = css({
  display: 'flex',
  flexDirection: 'column',
  flex: '1',
  height: '100%',
  minHeight: '0',
  minWidth: '0',
  overflow: 'hidden',
  background: 'bg',
  color: 'ink',
});

export const topHeaderBar = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.2rem 0.3rem',
  paddingInline: '0.55rem',
  background: 'bg',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'grid',
  flexShrink: 0,
  '@media (max-width: 40rem)': {
    paddingInline: '0.5rem',
    gap: '0.3rem',
  },
});

export const sectionTabList = css({
  display: 'flex',
  alignItems: 'stretch',
  gap: '0.04rem',
  minWidth: '0',
  overflowX: 'auto',
  scrollbarWidth: 'thin',
  '@media (max-width: 40rem)': {
    width: '100%',
    borderBottomWidth: '1px',
    borderBottomStyle: 'solid',
    borderBottomColor: 'oklch(0.3 0.02 250 / 0.5)',
  },
});

export const sectionTabButton = cva({
  base: {
    font: 'inherit',
    position: 'relative',
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.24rem',
    paddingInline: '0.36rem',
    paddingBlock: '0.52rem',
    marginBottom: '-1px',
    fontSize: '0.72rem',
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
    lineHeight: '1.2',
    paddingInline: '0.28rem',
    paddingBlock: '0.05rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    whiteSpace: 'nowrap',
  },
  variants: {
    tone: {
      active: {
        color: 'amber',
        borderColor: 'oklch(0.82 0.16 75 / 0.5)',
        background: 'oklch(0.82 0.16 75 / 0.12)',
      },
      idle: {
        color: 'muted',
        borderColor: 'grid',
        background: 'bgPanel',
      },
    },
  },
});

export const utilityBar = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'flex-end',
  gap: '0.2rem',
  paddingBlock: '0.3rem',
  minWidth: '0',
  '@media (max-width: 40rem)': {
    width: '100%',
    justifyContent: 'flex-start',
    gap: '0.3rem',
  },
});

export const utilityDivider = css({
  width: '1px',
  height: '1rem',
  background: 'grid',
  flexShrink: 0,
  '@media (max-width: 40rem)': { display: 'none' },
});

export const barGroup = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.4rem',
  minWidth: '0',
});

export const hostIndicator = cva({
  base: {
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.25rem',
    fontSize: '0.7rem',
    fontWeight: '600',
    whiteSpace: 'nowrap',
    paddingInline: '0.1rem',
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
    width: '7px',
    height: '7px',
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
    gap: '0.22rem',
    fontSize: '0.69rem',
    paddingInline: '0.22rem',
    paddingBlock: '0.16rem',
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
    gap: '0.22rem',
    fontSize: '0.69rem',
    lineHeight: '1.25',
    paddingInline: '0.36rem',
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
  paddingInline: '0.38rem',
  paddingBlock: '0.19rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'oklch(0.82 0.16 75 / 0.55)',
  borderRadius: '2px',
  background: 'oklch(0.82 0.16 75 / 0.14)',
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
    lineHeight: '1.25',
    paddingInline: '0.58rem',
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
  paddingInline: '0.38rem',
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
    fontSize: '0.67rem',
    letterSpacing: '0.06em',
    textTransform: 'uppercase',
    paddingInline: '0.42rem',
    paddingBlock: '0.14rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    background: 'bg',
    whiteSpace: 'nowrap',
  },
  variants: {
    tone: {
      live: { color: 'mint', borderColor: 'oklch(0.88 0.16 165 / 0.5)' },
      warn: { color: 'amber', borderColor: 'oklch(0.82 0.16 75 / 0.55)' },
      alarm: { color: 'alarm', borderColor: 'oklch(0.67 0.22 25 / 0.6)' },
      info: { color: 'cyan', borderColor: 'oklch(0.85 0.13 200 / 0.5)' },
      quiet: { color: 'muted', borderColor: 'grid' },
    },
  },
});

export const bannerStack = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.4rem',
  paddingInline: '0.75rem',
  paddingTop: '0.5rem',
  flexShrink: 0,
});

export const bannerBox = cva({
  base: {
    display: 'flex',
    flexWrap: 'wrap',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: '0.5rem',
    paddingInline: '0.65rem',
    paddingBlock: '0.45rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '3px',
    background: 'bgPanel',
    fontSize: '0.76rem',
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
  paddingInline: '0.45rem',
  paddingBlock: '0.18rem',
  background: 'bg',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  color: 'amber',
  fontSize: '0.74rem',
  overflowWrap: 'anywhere',
});

export const diffContainer = css({
  marginInline: '0.75rem',
  marginTop: '0.5rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'cyan',
  borderRadius: '3px',
  background: 'bgPanel',
  overflow: 'hidden',
  flexShrink: 0,
});

export const diffHeader = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  paddingInline: '0.65rem',
  paddingBlock: '0.35rem',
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
  padding: '0.55rem 0.65rem',
  maxHeight: '13rem',
  overflow: 'auto',
  fontSize: '0.75rem',
  lineHeight: '1.5',
  background: 'bg',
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
  overflow: 'hidden',
  padding: '0.65rem 0.75rem',
  '@media (max-width: 64rem)': {
    overflowY: 'auto',
    overscrollBehavior: 'contain',
  },
  '@media (max-width: 40rem)': {
    padding: '0.5rem',
  },
});

export const masterDetailGrid = css({
  display: 'grid',
  gridTemplateColumns: 'minmax(0, 53fr) minmax(0, 47fr)',
  gap: '0.65rem',
  flex: '1',
  minHeight: '0',
  minWidth: '0',
  overflow: 'hidden',
  '@media (max-width: 64rem)': {
    gridTemplateColumns: 'minmax(0, 1fr)',
    overflow: 'visible',
    flex: '0 0 auto',
  },
});

export const paneScrollColumn = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.65rem',
  minWidth: '0',
  minHeight: '0',
  overflowY: 'auto',
  overscrollBehavior: 'contain',
  '@media (max-width: 64rem)': {
    overflowY: 'visible',
  },
});

export const sectionCard = css({
  background: 'bgPanel',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  display: 'flex',
  flexDirection: 'column',
  minWidth: '0',
});

export const cardHeaderBar = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  paddingInline: '0.75rem',
  paddingBlock: '0.46rem',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'oklch(0.3 0.02 250 / 0.7)',
});

export const cardBody = css({
  padding: '0.65rem 0.75rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '0.65rem',
  minWidth: '0',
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
  fontSize: '0.72rem',
  fontWeight: '700',
  letterSpacing: '0.12em',
  textTransform: 'uppercase',
  color: 'cyan',
});

export const tableScroll = css({
  width: '100%',
  overflowX: 'auto',
});

export const fleetTable = css({
  width: '100%',
  borderCollapse: 'collapse',
  tableLayout: 'fixed',
  fontSize: '0.68rem',
  '& col:nth-child(1)': { width: '23.5%' },
  '& col:nth-child(2)': { width: '30.5%' },
  '& col:nth-child(3)': { width: '19.5%' },
  '& col:nth-child(4)': { width: '26.5%' },
  '& th': {
    textAlign: 'left',
    fontSize: '0.64rem',
    fontWeight: '600',
    letterSpacing: '0.06em',
    textTransform: 'uppercase',
    color: 'muted',
    paddingInline: '0.32rem',
    paddingBlock: '0.42rem',
    borderBottomWidth: '1px',
    borderBottomStyle: 'solid',
    borderBottomColor: 'grid',
    overflow: 'hidden',
    textOverflow: 'ellipsis',
    whiteSpace: 'nowrap',
  },
  '& th:first-child, & td:first-child': {
    paddingLeft: '0.52rem',
  },
  '& th:last-child, & td:last-child': {
    paddingRight: '0.52rem',
  },
  '& td': {
    paddingInline: '0.32rem',
    paddingBlock: '0.44rem',
    borderBottomWidth: '1px',
    borderBottomStyle: 'solid',
    borderBottomColor: 'oklch(0.3 0.02 250 / 0.5)',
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
  '& tbody tr[data-selected="true"] td:first-child': {
    boxShadow: 'inset 3px 0 0 var(--amber)',
  },
  '@media (max-width: 40rem)': {
    '& col:nth-child(1)': { width: '44%' },
    '& col:nth-child(2)': { width: '56%' },
    '& col:nth-child(3), & col:nth-child(4)': { display: 'none' },
    '& th:nth-child(3), & td:nth-child(3), & th:nth-child(4), & td:nth-child(4)': {
      display: 'none',
    },
    '& th:nth-child(2), & td:nth-child(2)': {
      paddingRight: '0.6rem',
    },
  },
});

export const fleetRowButton = cva({
  base: {
    font: 'inherit',
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.28rem',
    maxWidth: '100%',
    overflow: 'hidden',
    background: 'transparent',
    border: 'none',
    padding: '0',
    cursor: 'pointer',
    textAlign: 'left',
    fontSize: '0.71rem',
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

export const formGrid = css({
  display: 'grid',
  gridTemplateColumns: 'repeat(2, minmax(0, 1fr))',
  gap: '0.6rem 0.75rem',
  minWidth: '0',
  '@media (max-width: 40rem)': {
    gridTemplateColumns: 'minmax(0, 1fr)',
  },
});

export const fieldBox = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.24rem',
  minWidth: '0',
});

export const fieldLabel = css({
  fontSize: '0.68rem',
  fontWeight: '600',
  letterSpacing: '0.09em',
  textTransform: 'uppercase',
  color: 'muted',
});

export const textInput = css({
  font: 'inherit',
  ...viewTabMetrics,
  textTransform: 'none',
  letterSpacing: '0.02em',
  fontSize: '0.76rem',
  paddingInline: '0.55rem',
  paddingBlock: '0.3rem',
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

export const notesTextarea = css({
  font: 'inherit',
  fontSize: '0.76rem',
  lineHeight: '1.5',
  padding: '0.48rem 0.6rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bgPanel',
  color: 'ink',
  minHeight: '4.6rem',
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
  color: 'muted',
  lineHeight: '1.45',
  maxWidth: '90ch',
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
  gap: '0.45rem',
});

export const recessedBox = css({
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  background: 'bg',
  padding: '0.58rem 0.7rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '0.55rem',
  minWidth: '0',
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
  padding: '0',
  color: 'muted',
  fontSize: '0.73rem',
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
  gap: '0.35rem',
});

export const inlineInputRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.4rem',
});

export const switchButton = cva({
  base: {
    font: 'inherit',
    fontSize: '0.68rem',
    fontWeight: '700',
    letterSpacing: '0.08em',
    textTransform: 'uppercase',
    paddingInline: '0.58rem',
    paddingBlock: '0.2rem',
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
        borderColor: 'oklch(0.85 0.13 200 / 0.65)',
        background: 'oklch(0.85 0.13 200 / 0.12)',
      },
      false: {
        color: 'muted',
        borderColor: 'grid',
        background: 'bgPanel',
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
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.25rem 0.9rem',
  paddingInline: '0.75rem',
  paddingBlock: '0.36rem',
  background: 'bgPanel',
  borderTopWidth: '1px',
  borderTopStyle: 'solid',
  borderTopColor: 'grid',
  fontSize: '0.72rem',
  color: 'muted',
  flexShrink: 0,
  '@media (max-width: 40rem)': {
    paddingInline: '0.5rem',
    paddingBlock: '0.3rem',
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
