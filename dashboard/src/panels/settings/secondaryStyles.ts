import { css, cva } from '../../../styled-system/css';
import { viewTabMetrics } from '../../grammar/viewTabLook';

export const curatorSplitGrid = css({
  display: 'grid',
  gridTemplateColumns: 'minmax(0, 38fr) minmax(0, 62fr)',
  gap: '0.75rem',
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

export const workflowSplitGrid = css({
  display: 'grid',
  gridTemplateColumns: 'minmax(0, 58fr) minmax(0, 42fr)',
  gap: '0.75rem',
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

export const installationSplitGrid = css({
  display: 'grid',
  gridTemplateColumns: 'minmax(0, 55fr) minmax(0, 45fr)',
  gap: '0.75rem',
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

export const inspectorIdentityBar = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  paddingBottom: '0.45rem',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'oklch(0.3 0.02 250 / 0.55)',
});

export const inspectorTitleGroup = css({
  display: 'inline-flex',
  alignItems: 'baseline',
  gap: '0.45rem',
  minWidth: '0',
});

export const inspectorHeading = css({
  margin: '0',
  fontSize: '1rem',
  fontWeight: '700',
  color: 'ink',
  lineHeight: '1.25',
  textTransform: 'none',
  letterSpacing: '0',
});

export const inspectorSubtitle = css({
  fontSize: '0.74rem',
  color: 'muted',
});

export const ghostActionButton = css({
  font: 'inherit',
  fontSize: '0.72rem',
  color: 'muted',
  background: 'transparent',
  border: 'none',
  paddingInline: '0.3rem',
  paddingBlock: '0.15rem',
  cursor: 'pointer',
  whiteSpace: 'nowrap',
  _hover: { color: 'ink' },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '1px',
  },
  _disabled: { opacity: '0.4', cursor: 'not-allowed' },
});

export const stepUpPrimaryGrid = cva({
  base: {
    display: 'grid',
    gap: '0.5rem',
    minWidth: '0',
    '@media (max-width: 40rem)': {
      gridTemplateColumns: 'minmax(0, 1fr)',
    },
  },
  variants: {
    columns: {
      two: { gridTemplateColumns: 'repeat(2, minmax(0, 1fr))' },
      three: { gridTemplateColumns: 'minmax(0, 1.38fr) minmax(0, 1.07fr) minmax(0, 0.72fr)' },
    },
  },
});

export const afterTriesBox = css({
  display: 'flex',
  alignItems: 'center',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bgPanel',
  paddingRight: '0.5rem',
  minWidth: '0',
  '&:focus-within': {
    borderColor: 'amber',
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '1px',
  },
});

export const afterTriesInput = css({
  font: 'inherit',
  fontSize: '0.76rem',
  paddingInline: '0.55rem',
  paddingBlock: '0.3rem',
  border: 'none',
  background: 'transparent',
  color: 'ink',
  minWidth: '0',
  flex: '1',
  width: '100%',
  outline: 'none',
  _disabled: { opacity: '0.55', cursor: 'not-allowed' },
});

export const afterTriesUnit = css({
  fontSize: '0.72rem',
  color: 'muted',
  whiteSpace: 'nowrap',
  flexShrink: 0,
});

export const segmentedGroup = css({
  display: 'inline-flex',
  alignItems: 'stretch',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bgPanel',
  overflow: 'hidden',
});

export const segmentedOption = cva({
  base: {
    font: 'inherit',
    fontSize: '0.72rem',
    paddingInline: '0.58rem',
    paddingBlock: '0.18rem',
    border: 'none',
    borderRightWidth: '1px',
    borderRightStyle: 'solid',
    borderRightColor: 'grid',
    cursor: 'pointer',
    whiteSpace: 'nowrap',
    transition: 'background-color 120ms ease, color 120ms ease',
    '&:last-child': { borderRightWidth: '0' },
    _focusVisible: {
      outlineWidth: '2px',
      outlineStyle: 'solid',
      outlineColor: 'amber',
      outlineOffset: '-2px',
    },
    _disabled: { opacity: '0.5', cursor: 'not-allowed' },
  },
  variants: {
    selected: {
      true: {
        background: 'oklch(0.82 0.16 75 / 0.16)',
        color: 'amber',
        fontWeight: '700',
      },
      false: {
        background: 'transparent',
        color: 'muted',
        _hover: { color: 'ink' },
      },
    },
  },
});

export const compactDefaultsSummary = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.45rem 0.6rem',
  paddingInline: '0.75rem',
  paddingBlock: '0.48rem',
  fontSize: '0.76rem',
});

export const harnessChipPill = css({
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.3rem',
  paddingLeft: '0.45rem',
  paddingRight: '0.22rem',
  paddingBlock: '0.12rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
  color: 'ink',
  fontSize: '0.72rem',
});

export const chipRemoveButton = css({
  font: 'inherit',
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  width: '18px',
  height: '18px',
  padding: '0',
  border: 'none',
  borderRadius: '2px',
  background: 'transparent',
  color: 'muted',
  cursor: 'pointer',
  lineHeight: '1',
  _hover: { color: 'alarm', background: 'oklch(0.67 0.22 25 / 0.14)' },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '1px',
  },
  _disabled: { opacity: '0.35', cursor: 'not-allowed' },
});

export const modelStackCell = css({
  display: 'flex',
  flexDirection: 'column',
  minWidth: '0',
  gap: '0.06rem',
});

export const modelPrimaryLine = css({
  color: 'ink',
  fontSize: '0.69rem',
  lineHeight: '1.3',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
});

export const modelSubLine = css({
  color: 'muted',
  fontSize: '0.65rem',
  lineHeight: '1.25',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
});

export const stepUpInlineCell = css({
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.24rem',
  maxWidth: '100%',
  minWidth: '0',
});

export const stepUpTargetText = css({
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
  minWidth: '0',
});

export const stepUpTriesText = css({
  flexShrink: 0,
  whiteSpace: 'nowrap',
});

export const destructiveButton = css({
  font: 'inherit',
  ...viewTabMetrics,
  display: 'inline-flex',
  alignItems: 'center',
  justifyContent: 'center',
  background: 'bg',
  color: 'alarm',
  borderStyle: 'solid',
  borderColor: 'alarm',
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

export const definitionGrid = css({
  display: 'grid',
  gridTemplateColumns: 'minmax(10rem, 13.5rem) minmax(0, 1fr)',
  gap: '0.42rem 0.75rem',
  margin: '0',
  fontSize: '0.76rem',
  lineHeight: '1.5',
  '@media (max-width: 40rem)': {
    gridTemplateColumns: 'minmax(0, 1fr)',
    gap: '0.22rem',
  },
});

export const definitionTerm = css({
  color: 'muted',
  fontSize: '0.69rem',
  letterSpacing: '0.07em',
  textTransform: 'uppercase',
});

export const definitionDetail = css({
  margin: '0',
  color: 'ink',
  minWidth: '0',
  overflowWrap: 'anywhere',
});

export const commandRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.45rem',
  padding: '0.42rem 0.55rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
});

export const profileListBox = css({
  display: 'flex',
  flexDirection: 'column',
});

export const profileRow = css({
  position: 'relative',
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.4rem',
  padding: '0.5rem 0.75rem',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'oklch(0.3 0.02 250 / 0.5)',
  background: 'transparent',
  transition: 'background-color 120ms ease',
  '&:last-child': { borderBottomWidth: '0' },
  _hover: { background: 'oklch(0.22 0.02 250)' },
  '&[data-selected="true"]': {
    background: 'oklch(0.24 0.025 250)',
    boxShadow: 'inset 3px 0 0 var(--amber)',
  },
});

export const subCard = css({
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  background: 'bg',
  padding: '0.6rem 0.7rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '0.5rem',
  minWidth: '0',
});

export const hairlineGroup = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.55rem',
  paddingTop: '0.55rem',
  borderTopWidth: '1px',
  borderTopStyle: 'solid',
  borderTopColor: 'oklch(0.3 0.02 250 / 0.55)',
  minWidth: '0',
});

export const switchFieldRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  padding: '0.5rem 0.65rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
});

export const codeTextarea = css({
  font: 'inherit',
  fontSize: '0.75rem',
  lineHeight: '1.5',
  padding: '0.45rem 0.55rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bgPanel',
  color: 'ink',
  minHeight: '4.5rem',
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

export const literalChip = css({
  display: 'inline-flex',
  alignItems: 'center',
  fontSize: '0.73rem',
  lineHeight: '1.35',
  paddingInline: '0.45rem',
  paddingBlock: '0.16rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
  color: 'ink',
  overflowWrap: 'anywhere',
});

export const inlineGrowInput = css({
  font: 'inherit',
  fontSize: '0.75rem',
  paddingInline: '0.5rem',
  paddingBlock: '0.28rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
  color: 'ink',
  flex: '1 1 9rem',
  minWidth: '0',
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '1px',
    borderColor: 'amber',
  },
  _disabled: { opacity: '0.55', cursor: 'not-allowed' },
});

export const profileSelectButton = css({
  font: 'inherit',
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.35rem',
  background: 'transparent',
  border: 'none',
  padding: '0',
  color: 'ink',
  fontSize: '0.79rem',
  fontWeight: '600',
  cursor: 'pointer',
  textAlign: 'left',
  '&[aria-pressed="true"]': {
    color: 'amber',
    fontWeight: '700',
  },
  '&::after': {
    content: '""',
    position: 'absolute',
    inset: '0',
  },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '2px',
  },
});

export const footerPathButton = css({
  font: 'inherit',
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.35rem',
  background: 'transparent',
  border: 'none',
  padding: '0',
  color: 'muted',
  fontSize: 'inherit',
  textAlign: 'left',
  cursor: 'pointer',
  minWidth: '0',
  maxWidth: '100%',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
  _hover: { color: 'ink' },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '2px',
  },
});
