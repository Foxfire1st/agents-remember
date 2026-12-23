// FV3-R05@v1 tests for GuaranteeEvidence.tsx and Intent Reviewer formal evidence mounts.
// Covers all 6 statuses, distinctness from PRF-* tests, INV-P4Z520 (outside disclosures with
// data-review-content), INV-S545PW (at most 1 grouped identifiers disclosure), INV-811GC5 (fit
// layout, zero nested scroll boxes), INV-DYDMDD (opening durable proof sources via
// onOpenFromCenter + memory route detection), and zero raw snake_case tokens in visible prose.

import { readFileSync } from 'node:fs';
import path from 'node:path';
import { cleanup, fireEvent, render, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  formalEvidenceForSubject,
  isMemoryChangePath,
  type FormalEvidenceStatus,
  type GuaranteeFormalEvidence,
  type ReviewFormalEvidence,
  type SubjectFormalEvidencePair,
} from '../../data/formalEvidence';
import type { ReviewKnowledgePane, ReviewResult } from '../../data/review';
import type { ReviewTreesRead } from '../../data/reviewTrees';
import { GuaranteeComparisonBlock } from './FamilyGuarantees';
import { GuaranteeEvidence } from './GuaranteeEvidence';
import { SelectedStatement } from './SubjectReview';

afterEach(cleanup);

function makeEvidence(overrides: Partial<GuaranteeFormalEvidence> = {}): GuaranteeFormalEvidence {
  return {
    targetId: 'INV-FV0501',
    targetKind: 'invariant',
    status: 'verified',
    scopeState: 'declared',
    claimCount: 1,
    statusCounts: { verified: 1 },
    claimIds: ['FCL-FV0501'],
    packageIds: ['PPK-FV0501'],
    triggers: [],
    reasons: [],
    uncoveredClauses: [],
    assumptions: [],
    disputedAssumptionIds: [],
    upstreamClaimIds: [],
    downstreamClaimIds: [],
    exceptions: [],
    sourcePaths: ['knowledge/formal-sources/ok/main.bend'],
    packages: [
      {
        id: 'PPK-FV0501',
        path: 'knowledge/proof-packages/PPK-FV0501-ok.json',
        revision: 1,
        status: 'active',
        title: 'Proof package ok',
        engine: 'bend2',
        toolchainResolutionId: 'bend2-res-v1',
        entrypoint: 'knowledge/formal-sources/ok/main.bend',
        sourceFiles: [
          {
            path: 'knowledge/formal-sources/ok/main.bend',
            sha256: 'sha256:1111111111111111111111111111111111111111111111111111111111111111',
          },
        ],
        latestRun: {
          outcome: 'passed',
          executedAt: '2026-12-22T12:00:00+00:00',
          resolutionId: 'bend2-res-v1',
          sourceClosureSha256:
            'sha256:2222222222222222222222222222222222222222222222222222222222222222',
          emittedBendttSha256:
            'sha256:3333333333333333333333333333333333333333333333333333333333333333',
          kernelBinarySha256:
            'sha256:4444444444444444444444444444444444444444444444444444444444444444',
          negativeControlPassed: true,
          runnerRole: 'curator',
          checkedDeclarations: [
            {
              name: 'thmVerified',
              emittedName: 'ok/thmVerified',
              declarationDigest:
                'sha256:5555555555555555555555555555555555555555555555555555555555555555',
            },
          ],
        },
      },
    ],
    claims: [
      {
        claimId: 'FCL-FV0501',
        path: 'knowledge/formal-claims/FCL-FV0501.json',
        revision: 1,
        title: 'Verified claim',
        packageId: 'PPK-FV0501',
        targetId: 'INV-FV0501',
        targetRevision: 1,
        declarationName: 'thmVerified',
        declarationDigest:
          'sha256:5555555555555555555555555555555555555555555555555555555555555555',
        status: 'verified',
        clauseSummary: 'Covers core guarantee.',
        uncoveredClauses: [],
        codeScope: ['src/core.py'],
        assumptions: [],
        upstreamClaimIds: [],
        downstreamClaimIds: [],
        triggers: [],
        reasons: [],
        hasException: false,
        exceptionValid: false,
        incompleteDiagnostics: [],
        sourcePaths: ['knowledge/formal-sources/ok/main.bend'],
      },
    ],
    incompleteDiagnostics: [],
    ...overrides,
  };
}

function pair(
  after: GuaranteeFormalEvidence,
  before?: GuaranteeFormalEvidence,
): SubjectFormalEvidencePair {
  return {
    before: before ?? after,
    after,
    beforeState: 'available',
    afterState: 'available',
  };
}

describe('GuaranteeEvidence', () => {
  it.each<[FormalEvidenceStatus, string]>([
    ['verified', 'Verified'],
    ['stale', 'Stale'],
    ['failed', 'Failed'],
    ['unverified', 'Unverified'],
    ['exception', 'Exception'],
    ['incomplete', 'Incomplete'],
  ])('renders explicit %s status distinctly from test checks', (status, label) => {
    const ev =
      status === 'unverified'
        ? makeEvidence({
            status: 'unverified',
            scopeState: 'none',
            claimCount: 0,
            statusCounts: {},
            claimIds: [],
            packageIds: [],
            sourcePaths: [],
            packages: [],
            claims: [],
          })
        : makeEvidence({ status });
    const view = render(<GuaranteeEvidence evidence={pair(ev)} />);
    const root = view.getByTestId('review-formal-evidence');
    expect(root.getAttribute('data-review-content')).toBe('formal-evidence');
    expect(root.getAttribute('data-formal-status')).toBe(status);
    expect(within(root).getByTestId('formal-evidence-status').textContent).toBe(label);
    expect(root.textContent).toContain('Formal proofs');
    expect(root.textContent).toContain('separate from test checks');
  });

  it('never styles developer exception identically to verified', () => {
    const verifiedView = render(<GuaranteeEvidence evidence={pair(makeEvidence({ status: 'verified' }))} />);
    const verifiedClass = verifiedView.getByTestId('formal-evidence-status').className;
    verifiedView.unmount();

    const excView = render(
      <GuaranteeEvidence
        evidence={pair(
          makeEvidence({
            status: 'exception',
            exceptions: [
              {
                claimId: 'FCL-FV0506',
                valid: true,
                authorizer: 'developer',
                task: '261222-FV3',
                reason: 'Bound exception approved for legacy adapter.',
                recordedAt: '2026-12-22T12:00:00+00:00',
                boundTargetRevision: 1,
              },
            ],
          }),
        )}
      />,
    );
    const excBadge = excView.getByTestId('formal-evidence-status');
    expect(excBadge.textContent).toBe('Exception');
    expect(excBadge.className).not.toBe(verifiedClass);
    expect(excView.getByTestId('formal-evidence-exceptions').closest('details')).toBeNull();
  });

  it('keeps stale/failed/incomplete, partial/unknown scope, uncovered clauses, and disputed assumptions outside disclosures (INV-P4Z520)', () => {
    const after = makeEvidence({
      status: 'incomplete',
      scopeState: 'unknown',
      triggers: ['assumption_changed', 'upstream_claim_changed'],
      reasons: ['Assumption disputed by reviewer', 'toolchain_manifest missing'],
      uncoveredClauses: ['rollback timeout recovery path'],
      assumptions: [
        {
          id: 'ASM-FV0501',
          revision: 1,
          status: 'active',
          proposition: 'Monotonic clock never rewinds.',
          stance: 'disputed',
          disputed: true,
          reason: 'Host NTP step can rewind clock.',
        },
      ],
      disputedAssumptionIds: ['ASM-FV0501'],
      upstreamClaimIds: ['FCL-UP1'],
      downstreamClaimIds: ['FCL-DOWN1', 'FCL-DOWN2'],
      incompleteDiagnostics: [
        { input: 'toolchain_manifest', detail: 'Manifest file could not be read.' },
      ],
    });
    const before = makeEvidence({ status: 'verified' });

    const view = render(<GuaranteeEvidence evidence={pair(after, before)} />);
    const root = view.getByTestId('review-formal-evidence');
    expect(root.getAttribute('data-review-content')).toBe('formal-evidence');

    for (const testId of [
      'formal-evidence-status',
      'formal-evidence-scope',
      'formal-evidence-transition',
      'formal-evidence-triggers',
      'formal-evidence-reasons',
      'formal-evidence-uncovered-clauses',
      'formal-evidence-disputed-assumptions',
      'formal-evidence-chains',
      'formal-evidence-incomplete',
    ]) {
      const node = within(root).getByTestId(testId);
      expect(node.closest('details')).toBeNull();
    }
    expect(within(root).getByTestId('formal-evidence-transition').textContent).toContain(
      'Before: Verified → After: Incomplete',
    );
    expect(within(root).getByTestId('formal-evidence-scope').textContent).toBe('Unknown scope');
    expect(within(root).getByTestId('formal-evidence-uncovered-clauses').textContent).toContain(
      'rollback timeout recovery path',
    );
    expect(within(root).getByTestId('formal-evidence-disputed-assumptions').textContent).toContain(
      'Monotonic clock never rewinds.',
    );

    // Zero raw snake_case trigger/diagnostic tokens leak into visible text outside <details>.
    const visibleClone = root.cloneNode(true) as HTMLElement;
    for (const disclosure of visibleClone.querySelectorAll('details')) disclosure.remove();
    const visibleText = visibleClone.textContent ?? '';
    expect(visibleText).not.toMatch(/\b(assumption_changed|upstream_claim_changed|toolchain_manifest)\b/);
    expect(visibleText).toContain('assumption changed');
    expect(visibleText).toContain('upstream claim changed');
    expect(visibleText).toContain('toolchain manifest');
  });

  it('caps technical identifiers and hashes to at most one grouped disclosure even with many claims (INV-S545PW)', () => {
    const manyClaims = Array.from({ length: 12 }, (_, idx) => ({
      claimId: `FCL-CAP0${idx}`,
      path: `knowledge/formal-claims/FCL-CAP0${idx}.json`,
      revision: 1,
      title: `Claim ${idx}`,
      packageId: 'PPK-FV0501',
      targetId: 'INV-FV0501',
      targetRevision: 1,
      declarationName: `thm${idx}`,
      declarationDigest: `sha256:${String(idx).padStart(64, 'a')}`,
      status: 'verified' as const,
      clauseSummary: 'Covers clause.',
      uncoveredClauses: [],
      codeScope: ['src/core.py'],
      assumptions: ['ASM-FV0502'],
      upstreamClaimIds: [],
      downstreamClaimIds: [],
      triggers: [],
      reasons: [],
      hasException: false,
      exceptionValid: false,
      incompleteDiagnostics: [],
      sourcePaths: ['knowledge/formal-sources/ok/main.bend'],
    }));
    const ev = makeEvidence({
      claimCount: manyClaims.length,
      statusCounts: { verified: manyClaims.length },
      claimIds: manyClaims.map((c) => c.claimId),
      claims: manyClaims,
    });

    const view = render(<GuaranteeEvidence evidence={pair(ev)} />);
    const root = view.getByTestId('review-formal-evidence');
    const disclosures = root.querySelectorAll('details');
    expect(disclosures).toHaveLength(1);
    expect(disclosures[0].getAttribute('data-disclosure')).toBe('identifiers');
    expect(disclosures[0].open).toBe(false);
    expect(disclosures[0].textContent).toContain('sha256:');
    expect(disclosures[0].textContent).toContain('FCL-CAP011');
    expect(disclosures[0].textContent).toContain('PPK-FV0501');

    // Unverified with 0 claims renders 0 disclosures.
    view.unmount();
    const emptyView = render(
      <GuaranteeEvidence
        evidence={pair(
          makeEvidence({
            status: 'unverified',
            scopeState: 'none',
            claimCount: 0,
            statusCounts: {},
            claimIds: [],
            packageIds: [],
            sourcePaths: [],
            packages: [],
            claims: [],
          }),
        )}
      />,
    );
    expect(emptyView.getByTestId('review-formal-evidence').querySelectorAll('details')).toHaveLength(
      0,
    );
  });

  it('uses fit layout with zero nested scroll boxes (INV-811GC5) and opens durable proof sources via onOpenFromCenter (INV-DYDMDD)', () => {
    const onOpen = vi.fn();
    const view = render(<GuaranteeEvidence evidence={pair(makeEvidence())} onOpenFromCenter={onOpen} />);
    const root = view.getByTestId('review-formal-evidence');

    // Verify no element carries inline scroll/maxHeight constraints.
    for (const el of [root, ...root.querySelectorAll<HTMLElement>('*')]) {
      expect(el.style.overflow).not.toMatch(/auto|scroll/);
      expect(el.style.overflowY).not.toMatch(/auto|scroll/);
      expect(el.style.maxHeight).toBe('');
    }

    const sourceButton = within(root).getByTestId('formal-evidence-open-source');
    expect(sourceButton.getAttribute('data-path')).toBe('knowledge/formal-sources/ok/main.bend');
    fireEvent.click(sourceButton);
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(onOpen).toHaveBeenCalledWith('knowledge/formal-sources/ok/main.bend');
    expect(isMemoryChangePath('knowledge/formal-sources/ok/main.bend')).toBe(true);
    expect(isMemoryChangePath('src/core.py')).toBe(false);
  });

  it('mounts cleanly inside FamilyGuarantees and SubjectReview and resolves via UUID selector_map', () => {
    const captured = JSON.parse(
      readFileSync(
        path.join(path.dirname(new URL(import.meta.url).pathname), 'familyReview.identical.captured.json'),
        'utf8',
      ),
    ) as ReviewResult;
    const entry = captured.payload!.family_context!.entries[0];
    const onOpen = vi.fn();

    const formal: ReviewFormalEvidence = {
      before: {
        side: 'before',
        state: 'available',
        guarantees: { 'FAM-FV0501': makeEvidence({ targetId: 'FAM-FV0501', targetKind: 'family', status: 'verified' }) },
        selector_map: { [entry.family_id]: 'FAM-FV0501' },
        has_formal_surface: true,
      },
      after: {
        side: 'after',
        state: 'available',
        guarantees: {
          'FAM-FV0501': makeEvidence({
            targetId: 'FAM-FV0501',
            targetKind: 'family',
            status: 'stale',
            scopeState: 'partial',
            uncoveredClauses: ['fallback edge case'],
          }),
        },
        selector_map: { [entry.family_id]: 'FAM-FV0501' },
        has_formal_surface: true,
      },
    };
    const leafTrees: ReviewTreesRead = {
      phase: 'trees',
      trees: {
        state: 'trees',
        repository_id: 'demo',
        master: '261222_fv3',
        leaf_id: '261222-FV3-L5',
        knowledge_sides: [],
        formal_evidence: formal,
      },
    };
    const lookedUp = formalEvidenceForSubject(leafTrees, entry.family_id);
    expect(lookedUp?.after?.status).toBe('stale');
    expect(lookedUp?.before?.status).toBe('verified');

    const famView = render(
      <GuaranteeComparisonBlock entry={entry} layout="inline" formalEvidence={lookedUp} onOpenFromCenter={onOpen} />,
    );
    expect(famView.getByTestId('formal-evidence-status').textContent).toBe('Stale');
    expect(famView.getByTestId('formal-evidence-scope').textContent).toBe('Partial scope');
    fireEvent.click(famView.getByTestId('formal-evidence-open-source'));
    expect(onOpen).toHaveBeenCalledWith('knowledge/formal-sources/ok/main.bend');
    famView.unmount();

    const knowledge: ReviewKnowledgePane = {
      selection_state: 'subject_selected',
      invariant_ids: ['inv-uuid-1'],
      family_ids: [],
      revision_groups: [],
      unresolved: [],
      before_statement: { state: 'present', text: 'Before statement.', language: 'text', detail: '' },
      after_statement: { state: 'present', text: 'After statement.', language: 'text', detail: '' },
      before_conditions: [],
      after_conditions: [],
      field_changes: [],
      revision_selection: {
        record_kind: 'invariant',
        record_id: 'inv-uuid-1',
        state: 'compared',
        before_revision_id: 'rev-1',
        after_revision_id: 'rev-1',
        before_heads: ['rev-1'],
        after_heads: ['rev-1'],
        before_retained: ['rev-1'],
        after_retained: ['rev-1'],
        statement: 'Selected invariant.',
      },
    };
    const subjView = render(
      <SelectedStatement
        knowledge={knowledge}
        subject={{ kind: 'invariant', id: 'inv-uuid-1' }}
        layout="inline"
        formalEvidence={pair(makeEvidence({ status: 'failed', reasons: ['Negative control failed'] }))}
        onOpenFromCenter={onOpen}
      />,
    );
    expect(subjView.getByTestId('formal-evidence-status').textContent).toBe('Failed');
    expect(subjView.getByTestId('formal-evidence-reasons').closest('details')).toBeNull();
  });
});
