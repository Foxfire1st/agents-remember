import { css, cva } from '../../../styled-system/css';
import { viewTabMetrics } from '../../grammar/viewTabLook';

export const ghostActionButton = css({
  font: 'inherit',
  fontSize: '0.72rem',
  color: 'muted',
  background: 'transparent',
  border: 'none',
  paddingInline: '0.32rem',
  paddingBlock: '0.16rem',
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
    gap: '0.65rem',
    minWidth: '0',
    '@media (max-width: 40rem)': {
      gridTemplateColumns: 'minmax(0, 1fr)',
    },
  },
  variants: {
    columns: {
      two: { gridTemplateColumns: 'repeat(2, minmax(0, 1fr))' },
      three: { gridTemplateColumns: 'minmax(0, 1.35fr) minmax(0, 1.15fr) minmax(0, 0.8fr)' },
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
  background: 'bg',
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
  fontVariantNumeric: 'tabular-nums',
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
  background: 'bg',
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

export const compactDefaultsBar = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem 0.75rem',
  paddingInline: '0.95rem',
  paddingBlock: '0.58rem',
  fontSize: '0.75rem',
});

export const compactDefaultsEditor = css({
  paddingInline: '0.95rem',
  paddingBottom: '0.85rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '0.75rem',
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
  gap: '0.08rem',
});

export const modelPrimaryLine = css({
  color: 'ink',
  fontSize: '0.73rem',
  lineHeight: '1.3',
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
});

export const modelSubLine = css({
  color: 'muted',
  fontSize: '0.67rem',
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
  color: 'muted',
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
  gridTemplateColumns: 'minmax(10.5rem, 13.5rem) minmax(0, 1fr)',
  gap: '0.52rem 1rem',
  margin: '0',
  fontSize: '0.76rem',
  fontVariantNumeric: 'tabular-nums',
  lineHeight: '1.5',
  '@media (max-width: 40rem)': {
    gridTemplateColumns: 'minmax(0, 1fr)',
    gap: '0.22rem',
  },
});

export const definitionTerm = css({
  color: 'muted',
  fontSize: '0.71rem',
  fontWeight: '500',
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
  gap: '0.5rem',
  paddingBlock: '0.32rem',
  minWidth: '0',
  '& > code': {
    flex: '1 1 14rem',
    minWidth: '0',
  },
});

export const providerListRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  paddingBlock: '0.38rem',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'oklch(0.3 0.02 250 / 0.42)',
  '&:last-child': { borderBottomWidth: '0' },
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
  gap: '0.5rem',
  padding: '0.68rem 0.95rem',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'oklch(0.3 0.02 250 / 0.42)',
  background: 'transparent',
  transition: 'background-color 120ms ease',
  '&:last-child': { borderBottomWidth: '0' },
  _hover: { background: 'oklch(0.22 0.02 250)' },
  '&[data-selected="true"]': {
    background: 'oklch(0.24 0.025 250)',
  },
});

export const hairlineGroup = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.65rem',
  paddingTop: '1rem',
  borderTopWidth: '1px',
  borderTopStyle: 'solid',
  borderTopColor: 'oklch(0.3 0.02 250 / 0.5)',
  minWidth: '0',
});

export const quietReadoutBlock = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.28rem',
  padding: '0.65rem 0.8rem',
  background: 'bg',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'oklch(0.3 0.02 250 / 0.55)',
  borderRadius: '2px',
  fontVariantNumeric: 'tabular-nums',
  minWidth: '0',
});

export const flatSwitchRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.65rem',
  paddingBlock: '0.25rem',
  minWidth: '0',
});

export const codeTextarea = css({
  font: 'inherit',
  fontSize: '0.75rem',
  lineHeight: '1.5',
  padding: '0.48rem 0.6rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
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
  fontSize: '0.72rem',
  lineHeight: '1.35',
  paddingInline: '0.44rem',
  paddingBlock: '0.14rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'oklch(0.3 0.02 250 / 0.8)',
  borderRadius: '2px',
  background: 'bgPanel',
  color: 'ink',
  overflowWrap: 'anywhere',
});

export const inlineGrowInput = css({
  font: 'inherit',
  fontSize: '0.75rem',
  paddingInline: '0.55rem',
  paddingBlock: '0.3rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
  color: 'ink',
  flex: '1 1 10rem',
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

export const boundedSelectWrap = css({
  width: '100%',
  maxWidth: '20rem',
  minWidth: '0',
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

export const detailBackBar = css({
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  minWidth: '0',
});

export const detailBackButton = css({
  font: 'inherit',
  display: 'inline-flex',
  alignItems: 'center',
  gap: '0.35rem',
  paddingInline: '0.55rem',
  paddingBlock: '0.3rem',
  background: 'transparent',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'oklch(0.32 0.022 250)',
  borderRadius: '2px',
  color: 'ink',
  fontSize: '0.76rem',
  fontWeight: '600',
  cursor: 'pointer',
  transition: 'border-color 120ms ease, color 120ms ease, background-color 120ms ease',
  _hover: { borderColor: 'cyan', color: 'cyan', background: 'oklch(0.2 0.02 250 / 0.45)' },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '2px',
  },
});

export const detailSwapShell = css({
  opacity: 0,
  transform: 'translateY(4px)',
  transition: 'opacity 160ms cubic-bezier(0.16, 1, 0.3, 1), transform 160ms cubic-bezier(0.16, 1, 0.3, 1)',
  '&[data-entered="true"]': {
    opacity: 1,
    transform: 'translateY(0)',
  },
  '&:focus': {
    outline: 'none',
  },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '-2px',
  },
  '@media (prefers-reduced-motion: reduce)': {
    transition: 'none',
  },
});

export const detailHeader = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.45rem 0.75rem',
  paddingInline: '1.15rem',
  paddingBlock: '0.82rem',
  borderBottomWidth: '1px',
  borderBottomStyle: 'solid',
  borderBottomColor: 'grid',
  '@media (max-width: 40rem)': {
    paddingInline: '0.85rem',
    paddingBlock: '0.68rem',
  },
});

export const detailTitleGroup = css({
  display: 'inline-flex',
  alignItems: 'baseline',
  gap: '0.45rem',
  minWidth: '0',
});

export const detailTitle = css({
  margin: '0',
  fontSize: '1.06rem',
  fontWeight: '700',
  textTransform: 'none',
  color: 'ink',
  lineHeight: '1.25',
  letterSpacing: '-0.01em',
});

export const detailSubtitle = css({
  fontSize: '0.76rem',
  color: 'muted',
});

export const detailHeaderActions = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.45rem',
  minWidth: '0',
});

export const detailBody = css({
  padding: '1.15rem 1.15rem 1.5rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '1.05rem',
  minWidth: '0',
  '@media (max-width: 40rem)': {
    padding: '0.9rem 0.85rem 1.25rem',
  },
});

export const srOnly = css({
  position: 'absolute',
  width: '1px',
  height: '1px',
  padding: '0',
  margin: '-1px',
  overflow: 'hidden',
  clip: 'rect(0, 0, 0, 0)',
  whiteSpace: 'nowrap',
  border: '0',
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
