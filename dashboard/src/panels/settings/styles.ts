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

export const stickyBar = css({
  position: 'sticky',
  top: '0',
  zIndex: '4',
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  paddingInline: '0.75rem',
  paddingBlock: '0.5rem',
  background: 'bgPanel',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'grid',
  flexShrink: 0,
});

export const barGroup = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.4rem',
  minWidth: '0',
});

export const pathLabel = css({
  fontSize: '0.74rem',
  color: 'muted',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
  maxWidth: '28rem',
  '@media (max-width: 40rem)': { maxWidth: '100%', whiteSpace: 'normal', overflowWrap: 'anywhere' },
});

export const statusChip = cva({
  base: {
    fontSize: '0.68rem',
    letterSpacing: '0.06em',
    textTransform: 'uppercase',
    paddingInline: '0.45rem',
    paddingBlock: '0.16rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    background: 'bg',
    whiteSpace: 'nowrap',
  },
  variants: {
    tone: {
      live: { color: 'mint', borderColor: 'mint' },
      warn: { color: 'amber', borderColor: 'amber' },
      alarm: { color: 'alarm', borderColor: 'alarm' },
      info: { color: 'cyan', borderColor: 'cyan' },
      quiet: { color: 'muted', borderColor: 'grid' },
    },
  },
});

export const primarySaveButton = css({
  font: 'inherit',
  ...viewTabMetrics,
  fontWeight: '700',
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  background: 'amber',
  color: 'bg',
  borderStyle: 'solid',
  borderColor: 'amber',
  cursor: 'pointer',
  whiteSpace: 'nowrap',
  transition: 'opacity 120ms ease',
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '2px',
  },
  _disabled: { opacity: '0.45', cursor: 'not-allowed' },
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
  marginTop: '0.25rem',
  paddingInline: '0.45rem',
  paddingBlock: '0.2rem',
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
  borderColor: 'grid',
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
  maxHeight: '16rem',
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

export const workspaceGrid = css({
  display: 'grid',
  flex: '1',
  minHeight: '0',
  minWidth: '0',
  gap: '0.65rem',
  padding: '0.75rem',
  overflow: 'hidden',
  '@media (max-width: 40rem)': {
    display: 'flex',
    flexDirection: 'column',
    overflowY: 'auto',
    padding: '0.5rem',
  },
});

export const sectionRail = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.45rem',
  minWidth: '0',
  minHeight: '0',
  overflow: 'auto',
  overscrollBehavior: 'contain',
  padding: '0.6rem',
  background: 'bgPanel',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  '@media (max-width: 40rem)': {
    flexShrink: 0,
    overflow: 'visible',
  },
});

export const railHeading = css({
  margin: '0',
  fontSize: '0.68rem',
  fontWeight: '700',
  letterSpacing: '0.1em',
  textTransform: 'uppercase',
  color: 'cyan',
});

export const railNavButton = cva({
  base: {
    font: 'inherit',
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'space-between',
    gap: '0.35rem',
    width: '100%',
    textAlign: 'left',
    fontSize: '0.76rem',
    paddingInline: '0.5rem',
    paddingBlock: '0.32rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    background: 'bg',
    cursor: 'pointer',
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '1px',
    },
  },
  variants: {
    active: {
      true: { color: 'amber', borderColor: 'amber', borderLeftWidth: '2px' },
      false: { color: 'muted', borderColor: 'grid', _hover: { color: 'ink', borderColor: 'cyan' } },
    },
  },
});

export const mainColumn = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.75rem',
  minWidth: '0',
  minHeight: '0',
  overflowY: 'auto',
  overscrollBehavior: 'contain',
  paddingRight: '0.15rem',
  '@media (max-width: 40rem)': { overflowY: 'visible', paddingRight: '0' },
});

export const sectionCard = css({
  background: 'bgPanel',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  padding: '0.75rem',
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
  fontSize: '0.74rem',
  fontWeight: '700',
  letterSpacing: '0.12em',
  textTransform: 'uppercase',
  color: 'cyan',
});

export const tableScroll = css({
  width: '100%',
  overflowX: 'auto',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
});

export const fleetTable = css({
  width: '100%',
  borderCollapse: 'collapse',
  fontSize: '0.76rem',
  '& th': {
    textAlign: 'left',
    fontSize: '0.68rem',
    letterSpacing: '0.08em',
    textTransform: 'uppercase',
    color: 'cyan',
    background: 'bg',
    paddingInline: '0.55rem',
    paddingBlock: '0.4rem',
    borderBottomWidth: '1px',
    borderBottomStyle: 'solid',
    borderBottomColor: 'grid',
    whiteSpace: 'nowrap',
  },
  '& td': {
    paddingInline: '0.55rem',
    paddingBlock: '0.35rem',
    borderBottomWidth: '1px',
    borderBottomStyle: 'solid',
    borderBottomColor: 'grid',
    color: 'ink',
    whiteSpace: 'nowrap',
  },
  '& tbody tr': {
    position: 'relative',
  },
  '& tbody tr[data-selected="true"]': {
    background: 'bg',
  },
});

export const fleetRowButton = cva({
  base: {
    font: 'inherit',
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.35rem',
    background: 'transparent',
    border: 'none',
    padding: '0',
    cursor: 'pointer',
    textAlign: 'left',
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
      false: { color: 'ink', _hover: { color: 'cyan' } },
    },
  },
});

export const formGrid = css({
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(13.5rem, 1fr))',
  gap: '0.65rem',
  minWidth: '0',
});

export const fieldBox = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.25rem',
  minWidth: '0',
});

export const fieldLabel = css({
  fontSize: '0.7rem',
  letterSpacing: '0.08em',
  textTransform: 'uppercase',
  color: 'muted',
});

export const textInput = css({
  font: 'inherit',
  fontSize: '0.76rem',
  paddingInline: '0.55rem',
  paddingBlock: '0.32rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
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
  padding: '0.5rem 0.6rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
  color: 'ink',
  minHeight: '5.5rem',
  resize: 'vertical',
  width: '100%',
  maxWidth: '90ch',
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
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(16rem, 1fr))',
  gap: '0.45rem',
});

export const collapsibleBox = css({
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  background: 'bg',
  padding: '0.6rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '0.6rem',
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
  color: 'cyan',
  fontSize: '0.72rem',
  fontWeight: '700',
  letterSpacing: '0.1em',
  textTransform: 'uppercase',
  cursor: 'pointer',
  textAlign: 'left',
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '2px',
  },
});

export const mutedCell = css({ color: 'muted' });
export const amberDot = css({ color: 'amber', fontSize: '0.7rem' });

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
    fontSize: '0.72rem',
    letterSpacing: '0.06em',
    textTransform: 'uppercase',
    paddingInline: '0.6rem',
    paddingBlock: '0.24rem',
    borderWidth: '1px',
    borderStyle: 'solid',
    borderRadius: '2px',
    cursor: 'pointer',
    background: 'bgPanel',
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
      true: { color: 'mint', borderColor: 'mint' },
      false: { color: 'muted', borderColor: 'grid' },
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
