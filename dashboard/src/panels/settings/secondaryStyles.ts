import { css } from '../../../styled-system/css';
import { viewTabMetrics } from '../../grammar/viewTabLook';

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
  gridTemplateColumns: 'minmax(11rem, 15rem) minmax(0, 1fr)',
  gap: '0.4rem 0.75rem',
  margin: '0',
  fontSize: '0.76rem',
  lineHeight: '1.5',
  '@media (max-width: 40rem)': {
    gridTemplateColumns: 'minmax(0, 1fr)',
    gap: '0.25rem',
  },
});

export const definitionTerm = css({
  color: 'muted',
  fontSize: '0.7rem',
  letterSpacing: '0.06em',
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
  padding: '0.45rem 0.55rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
});

export const profileListBox = css({
  display: 'flex',
  flexDirection: 'column',
  gap: '0.35rem',
});

export const profileRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.45rem',
  padding: '0.4rem 0.55rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
  '&[data-selected="true"]': {
    borderColor: 'amber',
    borderLeftWidth: '2px',
  },
});

export const subCard = css({
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  background: 'bg',
  padding: '0.65rem',
  display: 'flex',
  flexDirection: 'column',
  gap: '0.55rem',
  minWidth: '0',
});

export const switchFieldRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  justifyContent: 'space-between',
  gap: '0.5rem',
  padding: '0.45rem 0.55rem',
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

export const literalChip = css({
  display: 'inline-flex',
  alignItems: 'center',
  fontSize: '0.74rem',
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
  fontSize: '0.76rem',
  paddingInline: '0.55rem',
  paddingBlock: '0.32rem',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '2px',
  background: 'bg',
  color: 'ink',
  flex: '1 1 12rem',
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
  ...viewTabMetrics,
  textTransform: 'none',
  letterSpacing: '0.02em',
  display: 'inline-flex',
  alignItems: 'center',
  background: 'bgPanel',
  color: 'ink',
  borderStyle: 'solid',
  borderColor: 'grid',
  cursor: 'pointer',
  '&[aria-pressed="true"]': {
    color: 'amber',
    borderColor: 'amber',
    fontWeight: '700',
  },
  _focusVisible: {
    outlineWidth: '2px',
    outlineStyle: 'solid',
    outlineColor: 'amber',
    outlineOffset: '2px',
  },
});
