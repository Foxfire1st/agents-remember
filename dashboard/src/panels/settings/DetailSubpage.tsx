import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react';

import {
  detailBackBar,
  detailBackButton,
  detailBody,
  detailHeader,
  detailHeaderActions,
  detailSubtitle,
  detailSwapShell,
  detailTitle,
  detailTitleGroup,
} from './secondaryStyles';
import { sectionSurface, singleColumnStack } from './styles';

export function ChevronRightIcon() {
  return (
    <svg
      viewBox="0 0 16 16"
      width="13"
      height="13"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M6 4l4 4-4 4" />
    </svg>
  );
}

export function focusControlByAriaLabel(containerTestId: string, ariaLabel: string): void {
  const container = document.querySelector(`[data-testid="${containerTestId}"]`);
  if (!container) return;
  const candidates = container.querySelectorAll<HTMLElement>('[aria-label]');
  for (const el of candidates) {
    if (el.getAttribute('aria-label') === ariaLabel) {
      el.focus();
      return;
    }
  }
}

export function restoreTriggerFocus(
  button: HTMLButtonElement | null | undefined,
  scrollContainer?: HTMLElement | null,
): void {
  if (!button) return;
  button.focus({ preventScroll: true });
  const container = scrollContainer ?? button.closest<HTMLElement>('[role="tabpanel"]');
  if (!container) return;
  const containerRect = container.getBoundingClientRect();
  const buttonRect = button.getBoundingClientRect();
  if (containerRect.height <= 0 || buttonRect.height <= 0) return;
  const visibleTop = Math.max(containerRect.top, 0);
  const visibleBottom = Math.min(containerRect.bottom, window.innerHeight);
  const isVisible = buttonRect.top >= visibleTop && buttonRect.bottom <= visibleBottom;
  if (!isVisible && typeof button.scrollIntoView === 'function') {
    button.scrollIntoView({ block: 'nearest' });
  }
}

export function useErrorAwareDisclosure(
  scopeKey: string,
  hasError: boolean,
  forceOpenSeq = 0,
): [boolean, () => void] {
  const [open, setOpen] = useState(hasError);
  const prevScopeRef = useRef(scopeKey);
  const prevForceSeqRef = useRef(forceOpenSeq);

  useEffect(() => {
    if (prevScopeRef.current !== scopeKey) {
      prevScopeRef.current = scopeKey;
      setOpen(hasError);
      return;
    }
    if (hasError) {
      setOpen(true);
    }
  }, [scopeKey, hasError]);

  useEffect(() => {
    if (forceOpenSeq > 0 && forceOpenSeq !== prevForceSeqRef.current) {
      prevForceSeqRef.current = forceOpenSeq;
      setOpen(true);
    }
  }, [forceOpenSeq]);

  const toggle = useCallback(() => {
    setOpen((cur) => !cur);
  }, []);

  return [open, toggle];
}

function swapMotionEnabled(el: HTMLElement | null): boolean {
  if (typeof window === 'undefined' || !el) return false;
  if (document.documentElement.getAttribute('data-effects') === 'off') return false;
  if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return false;
  const dur = window.getComputedStyle(el).transitionDuration;
  return Boolean(dur) && dur.split(',').some((part) => Number.parseFloat(part) > 0);
}

export interface DetailSubpageProps {
  title: string;
  subtitle?: string;
  titleTestId?: string;
  ariaLabel: string;
  testId: string;
  backLabel: string;
  backTestId: string;
  escapeBlocked?: boolean;
  focusSeq?: number;
  headerActions?: ReactNode;
  onBack: () => void;
  children: ReactNode;
}

export function DetailSubpage(props: DetailSubpageProps) {
  const {
    title,
    subtitle,
    titleTestId,
    ariaLabel,
    testId,
    backLabel,
    backTestId,
    escapeBlocked = false,
    focusSeq = 0,
    headerActions,
    onBack,
    children,
  } = props;
  const regionRef = useRef<HTMLElement | null>(null);
  const [entered, setEntered] = useState(false);

  useEffect(() => {
    if (!swapMotionEnabled(regionRef.current)) {
      setEntered(true);
      return;
    }
    void regionRef.current?.getBoundingClientRect();
    const frame = window.requestAnimationFrame(() => setEntered(true));
    return () => window.cancelAnimationFrame(frame);
  }, []);

  useEffect(() => {
    if (escapeBlocked) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      onBack();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [escapeBlocked, onBack]);

  useEffect(() => {
    const region = regionRef.current;
    if (region && !region.contains(document.activeElement)) {
      region.focus({ preventScroll: true });
    }
  }, [focusSeq, title]);

  return (
    <div className={singleColumnStack}>
      <div className={detailBackBar}>
        <button
          type="button"
          className={detailBackButton}
          data-testid={backTestId}
          onClick={onBack}
        >
          {backLabel}
        </button>
      </div>
      <section
        ref={regionRef}
        aria-label={ariaLabel}
        tabIndex={-1}
        className={`${sectionSurface} ${detailSwapShell}`}
        data-testid={testId}
        data-detail-surface={testId}
        data-entered={entered ? 'true' : 'false'}
      >
        <div className={detailHeader}>
          <div className={detailTitleGroup}>
            <h2 className={detailTitle} data-testid={titleTestId}>
              {title}
            </h2>
            {subtitle ? <span className={detailSubtitle}>· {subtitle}</span> : null}
          </div>
          {headerActions ? <div className={detailHeaderActions}>{headerActions}</div> : null}
        </div>
        <div className={detailBody}>{children}</div>
      </section>
    </div>
  );
}
