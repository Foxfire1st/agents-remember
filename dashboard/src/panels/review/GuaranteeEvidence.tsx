// Server-computed formal verification evidence for one invariant or family guarantee.
//
// Renders strictly distinct from test checks (PRF-*), keeps stale/failed/exception/incomplete,
// partial/unknown scope, uncovered clauses, and disputed assumptions outside closed disclosures
// with `data-review-content` (INV-P4Z520), groups all hashes, digests, run IDs, and record IDs
// inside at most one `<details data-disclosure="identifiers">` (INV-S545PW), uses fit layout with
// zero nested scroll containers (INV-811GC5), and opens durable proof sources via onOpenFromCenter
// (INV-DYDMDD).

import { css } from '../../../styled-system/css';
import type {
  FormalAssumptionEvidence,
  FormalEvidenceStatus,
  FormalExceptionEvidence,
  FormalImpactTrigger,
  FormalIncompleteDiagnostic,
  FormalPackageEvidence,
  FormalScopeState,
  GuaranteeFormalEvidence,
  SubjectFormalEvidencePair,
} from '../../data/formalEvidence';
import { linkButton, muted, rows } from './familyCenterStyles';

const shell = css({
  borderWidth: '1px',
  borderStyle: 'solid',
  borderColor: 'grid',
  borderRadius: '3px',
  background: 'bg',
  padding: '0.6rem 0.75rem',
  minWidth: '0',
  display: 'grid',
  gap: '0.45rem',
  alignContent: 'start',
  overflowWrap: 'anywhere',
});

const headerRow = css({
  display: 'flex',
  flexWrap: 'wrap',
  alignItems: 'center',
  gap: '0.45rem',
  minWidth: '0',
});

const sectionTitle = css({
  color: 'cyan',
  fontSize: '0.7rem',
  letterSpacing: '0.1em',
  textTransform: 'uppercase',
  margin: '0',
});

const distinctionNote = css({
  color: 'muted',
  fontSize: '0.72rem',
  margin: '0',
});

const badgeBase = css({
  display: 'inline-flex',
  alignItems: 'center',
  borderWidth: '1px',
  borderStyle: 'solid',
  borderRadius: '2px',
  padding: '0.08rem 0.4rem',
  fontSize: '0.72rem',
  fontWeight: '600',
  letterSpacing: '0.04em',
  textTransform: 'uppercase',
  lineHeight: '1.35',
});

const statusBadgeStyles: Record<FormalEvidenceStatus, string> = {
  verified: css({ color: 'mint', borderColor: 'mint' }),
  stale: css({ color: 'amber', borderColor: 'amber' }),
  failed: css({ color: 'alarm', borderColor: 'alarm' }),
  exception: css({ color: 'cyan', borderColor: 'cyan' }),
  incomplete: css({ color: 'alarm', borderColor: 'alarm' }),
  unverified: css({ color: 'muted', borderColor: 'grid' }),
};

const scopeBadgeStyles: Record<'partial' | 'unknown', string> = {
  partial: css({ color: 'amber', borderColor: 'amber' }),
  unknown: css({ color: 'alarm', borderColor: 'alarm' }),
};

const calloutList = css({
  margin: '0',
  paddingLeft: '1.1rem',
  fontSize: '0.8rem',
  lineHeight: '1.55',
  overflowWrap: 'anywhere',
  color: 'ink',
});

const warningLabel = css({
  color: 'amber',
  fontSize: '0.72rem',
  fontWeight: '600',
  letterSpacing: '0.06em',
  textTransform: 'uppercase',
  margin: '0.15rem 0 0',
});

const alarmLabel = css({
  color: 'alarm',
  fontSize: '0.72rem',
  fontWeight: '600',
  letterSpacing: '0.06em',
  textTransform: 'uppercase',
  margin: '0.15rem 0 0',
});

const exceptionLabel = css({
  color: 'cyan',
  fontSize: '0.72rem',
  fontWeight: '600',
  letterSpacing: '0.06em',
  textTransform: 'uppercase',
  margin: '0.15rem 0 0',
});

const detailGroup = css({
  borderTopWidth: '1px',
  borderTopStyle: 'solid',
  borderTopColor: 'grid',
  paddingTop: '0.4rem',
  minWidth: '0',
  fontSize: '0.78rem',
  color: 'muted',
});

const detailSummary = css({
  cursor: 'pointer',
  color: 'ink',
  fontSize: '0.76rem',
});

const STATUS_LABELS: Record<FormalEvidenceStatus, string> = {
  verified: 'Verified',
  stale: 'Stale',
  failed: 'Failed',
  exception: 'Exception',
  incomplete: 'Incomplete',
  unverified: 'Unverified',
};

const SCOPE_LABELS: Record<FormalScopeState, string> = {
  declared: 'Declared scope',
  partial: 'Partial scope',
  unknown: 'Unknown scope',
  none: 'No proof scope',
};

const TRIGGER_LABELS: Record<FormalImpactTrigger, string> = {
  code_or_anchor_changed: 'code or anchor changed',
  guarantee_revised: 'guarantee revised',
  assumption_changed: 'assumption changed',
  formal_source_changed: 'formal source changed',
  upstream_claim_changed: 'upstream claim changed',
  toolchain_changed: 'toolchain changed',
};

const REASON_HEADINGS: Record<FormalEvidenceStatus, string> = {
  failed: 'Failure details',
  incomplete: 'Incomplete formal evidence',
  exception: 'Exception details',
  stale: 'Staleness reasons',
  verified: 'Proof notes',
  unverified: 'Proof notes',
};

function readableProse(text: string): string {
  return text
    .replace(/\btoolchain_manifest\b/g, 'toolchain manifest')
    .replace(/\bformal_graph\b/g, 'formal graph')
    .replace(/\bcode_blobs\b/g, 'code blobs')
    .replace(/\bcode_blob\b/g, 'code blob')
    .replace(/\bcode_diff\b/g, 'code diff')
    .replace(/\bcode_or_anchor_changed\b/g, 'code or anchor changed')
    .replace(/\bguarantee_revised\b/g, 'guarantee revised')
    .replace(/\bassumption_changed\b/g, 'assumption changed')
    .replace(/\bformal_source_changed\b/g, 'formal source changed')
    .replace(/\bupstream_claim_changed\b/g, 'upstream claim changed')
    .replace(/\btoolchain_changed\b/g, 'toolchain changed');
}

function claimCountText(evidence: GuaranteeFormalEvidence): string {
  if (evidence.claimCount === 0) return 'No formal proof claims recorded';
  return `${evidence.claimCount} formal proof ${evidence.claimCount === 1 ? 'claim' : 'claims'}`;
}

function packageIdentifierLines(packages: FormalPackageEvidence[]): string[] {
  const lines: string[] = [];
  for (const pkg of packages) {
    lines.push(
      `Package ${pkg.id} · engine ${pkg.engine} · toolchain ${pkg.toolchainResolutionId} · entrypoint ${pkg.entrypoint}`,
    );
    const run = pkg.latestRun;
    if (!run) continue;
    lines.push(
      `Run ${pkg.id} · outcome ${run.outcome} · at ${run.executedAt} · resolution ${run.resolutionId} · source closure ${run.sourceClosureSha256} · bendtt ${run.emittedBendttSha256} · kernel ${run.kernelBinarySha256}`,
    );
    for (const decl of run.checkedDeclarations) {
      lines.push(`Declaration ${decl.name} (${decl.emittedName}) · ${decl.declarationDigest}`);
    }
  }
  return lines;
}

function relationIdentifierLines(
  active: GuaranteeFormalEvidence,
  before: GuaranteeFormalEvidence | undefined,
  after: GuaranteeFormalEvidence | undefined,
): string[] {
  const lines: string[] = [];
  if (active.assumptions.length > 0) {
    lines.push(
      `Assumptions: ${active.assumptions.map((item) => `${item.id}@r${item.revision}`).join(', ')}`,
    );
  }
  if (active.upstreamClaimIds.length > 0) {
    lines.push(`Upstream claims: ${active.upstreamClaimIds.join(', ')}`);
  }
  if (active.downstreamClaimIds.length > 0) {
    lines.push(`Downstream claims: ${active.downstreamClaimIds.join(', ')}`);
  }
  if (before && after && before.claimIds.join(',') !== after.claimIds.join(',')) {
    lines.push(`Before claims: ${before.claimIds.length ? before.claimIds.join(', ') : 'none'}`);
  }
  return lines;
}

function collectIdentifierLines(
  before: GuaranteeFormalEvidence | undefined,
  after: GuaranteeFormalEvidence | undefined,
): string[] {
  const active = after ?? before;
  if (!active) return [];
  const lines: string[] = [];
  if (active.claimIds.length > 0) lines.push(`Claims: ${active.claimIds.join(', ')}`);
  if (active.packageIds.length > 0) lines.push(`Packages: ${active.packageIds.join(', ')}`);
  for (const claim of active.claims) {
    lines.push(
      `Claim ${claim.claimId} · package ${claim.packageId} · declaration ${claim.declarationName} · digest ${claim.declarationDigest}`,
    );
  }
  lines.push(...packageIdentifierLines(active.packages));
  lines.push(...relationIdentifierLines(active, before, after));
  return lines;
}

function FormalHeader({
  status,
  scopeState,
  active,
}: {
  status: FormalEvidenceStatus;
  scopeState: FormalScopeState;
  active: GuaranteeFormalEvidence | undefined;
}) {
  return (
    <div className={headerRow}>
      <h3 className={sectionTitle}>Formal proofs</h3>
      <span
        className={`${badgeBase} ${statusBadgeStyles[status]}`}
        data-testid="formal-evidence-status"
        data-status={status}
      >
        {STATUS_LABELS[status]}
      </span>
      {scopeState === 'partial' || scopeState === 'unknown' ? (
        <span
          className={`${badgeBase} ${scopeBadgeStyles[scopeState]}`}
          data-testid="formal-evidence-scope"
          data-scope={scopeState}
        >
          {SCOPE_LABELS[scopeState]}
        </span>
      ) : null}
      <p className={distinctionNote}>
        {active ? claimCountText(active) : 'Formal evidence unavailable'} · separate from test
        checks
      </p>
    </div>
  );
}

function ReasonsBlock({
  status,
  reasons,
}: {
  status: FormalEvidenceStatus;
  reasons: string[];
}) {
  if (reasons.length === 0) return null;
  const labelStyle = status === 'failed' || status === 'incomplete' ? alarmLabel : warningLabel;
  return (
    <div data-testid="formal-evidence-reasons">
      <p className={labelStyle}>{REASON_HEADINGS[status]}</p>
      <ul className={calloutList}>
        {reasons.map((reason) => (
          <li key={reason}>{readableProse(reason)}</li>
        ))}
      </ul>
    </div>
  );
}

function UncoveredClausesBlock({ clauses }: { clauses: string[] }) {
  if (clauses.length === 0) return null;
  return (
    <div data-testid="formal-evidence-uncovered-clauses">
      <p className={warningLabel}>Uncovered clauses</p>
      <ul className={calloutList}>
        {clauses.map((clause) => (
          <li key={clause}>{clause}</li>
        ))}
      </ul>
    </div>
  );
}

function DisputedAssumptions({ items }: { items: FormalAssumptionEvidence[] }) {
  const disputed = items.filter((item) => item.disputed);
  if (disputed.length === 0) return null;
  return (
    <div data-testid="formal-evidence-disputed-assumptions">
      <p className={alarmLabel}>Disputed assumptions</p>
      <ul className={calloutList}>
        {disputed.map((item) => (
          <li key={item.id}>
            <strong>{item.stance ?? item.status}</strong>: {item.proposition || 'Assumed premise'}
            {item.reason ? ` — ${readableProse(item.reason)}` : ''}
          </li>
        ))}
      </ul>
    </div>
  );
}

function ExceptionNotice({ exceptions }: { exceptions: FormalExceptionEvidence[] }) {
  if (exceptions.length === 0) return null;
  return (
    <div data-testid="formal-evidence-exceptions">
      <p className={exceptionLabel}>Developer exception</p>
      <ul className={calloutList}>
        {exceptions.map((item) => (
          <li key={item.claimId}>
            <strong>{item.valid ? 'Bound exception' : 'Exception invalidated'}</strong> · authorized
            by {item.authorizer} ({item.task}): {readableProse(item.reason)}
            {item.invalidReason ? ` · ${readableProse(item.invalidReason)}` : ''}
          </li>
        ))}
      </ul>
    </div>
  );
}

function ClaimChainsLine({ upstream, downstream }: { upstream: string[]; downstream: string[] }) {
  const parts: string[] = [];
  if (upstream.length > 0) {
    parts.push(`Depends on ${upstream.length} upstream formal ${upstream.length === 1 ? 'claim' : 'claims'}`);
  }
  if (downstream.length > 0) {
    parts.push(`Feeds ${downstream.length} downstream formal ${downstream.length === 1 ? 'claim' : 'claims'}`);
  }
  if (parts.length === 0) return null;
  return (
    <p className={muted} data-testid="formal-evidence-chains">
      {parts.join(' · ')}
    </p>
  );
}

function IncompleteDiagnosticsBlock({ diagnostics }: { diagnostics: FormalIncompleteDiagnostic[] }) {
  if (diagnostics.length === 0) return null;
  return (
    <div role="alert" data-testid="formal-evidence-incomplete">
      <p className={alarmLabel}>Unreadable or missing formal inputs</p>
      <ul className={calloutList}>
        {diagnostics.map((diag, idx) => (
          <li key={`${diag.input}:${idx}`}>
            {readableProse(diag.input)}: {readableProse(diag.detail)}
          </li>
        ))}
      </ul>
    </div>
  );
}

function ProofSourceLinks({
  paths,
  onOpenFromCenter,
}: {
  paths: string[];
  onOpenFromCenter?: (path: string) => void;
}) {
  if (paths.length === 0) return null;
  return (
    <div data-testid="formal-evidence-sources">
      <p className={muted}>Durable proof sources:</p>
      <ul className={rows}>
        {paths.map((sourcePath) => (
          <li key={sourcePath}>
            {onOpenFromCenter ? (
              <button
                type="button"
                className={linkButton}
                data-testid="formal-evidence-open-source"
                data-path={sourcePath}
                onClick={() => onOpenFromCenter(sourcePath)}
              >
                {sourcePath}
              </button>
            ) : (
              <code>{sourcePath}</code>
            )}
          </li>
        ))}
      </ul>
    </div>
  );
}

function ActiveEvidenceDetails({
  active,
  status,
  onOpenFromCenter,
}: {
  active: GuaranteeFormalEvidence;
  status: FormalEvidenceStatus;
  onOpenFromCenter?: (path: string) => void;
}) {
  return (
    <>
      {active.triggers.length > 0 ? (
        <p className={muted} data-testid="formal-evidence-triggers">
          Affected by: {active.triggers.map((trigger) => TRIGGER_LABELS[trigger]).join(', ')}
        </p>
      ) : null}
      <ReasonsBlock status={status} reasons={active.reasons} />
      <UncoveredClausesBlock clauses={active.uncoveredClauses} />
      <DisputedAssumptions items={active.assumptions} />
      <ExceptionNotice exceptions={active.exceptions} />
      <ClaimChainsLine upstream={active.upstreamClaimIds} downstream={active.downstreamClaimIds} />
      <IncompleteDiagnosticsBlock diagnostics={active.incompleteDiagnostics} />
      <ProofSourceLinks paths={active.sourcePaths} onOpenFromCenter={onOpenFromCenter} />
    </>
  );
}

function TransitionNotice({ evidence }: { evidence: SubjectFormalEvidencePair }) {
  if (!evidence.before || !evidence.after || evidence.before.status === evidence.after.status) {
    return null;
  }
  return (
    <p className={muted} data-testid="formal-evidence-transition">
      Before: {STATUS_LABELS[evidence.before.status]} → After:{' '}
      {STATUS_LABELS[evidence.after.status]}
    </p>
  );
}

function UnavailableNotice({ evidence }: { evidence: SubjectFormalEvidencePair }) {
  if (evidence.afterState !== 'unavailable') return null;
  const suffix = evidence.afterDetail ? `: ${readableProse(evidence.afterDetail)}` : '';
  return (
    <p className={muted} role="alert" data-testid="formal-evidence-unavailable">
      After side formal evidence unavailable{suffix}.
    </p>
  );
}

function IdentifiersDisclosure({ lines }: { lines: string[] }) {
  if (lines.length === 0) return null;
  return (
    <details
      className={detailGroup}
      data-disclosure="identifiers"
      data-testid="formal-evidence-identifiers"
    >
      <summary className={detailSummary}>Formal proof identifiers and digests</summary>
      {lines.map((line, idx) => (
        <p key={idx} className={muted}>
          {line}
        </p>
      ))}
    </details>
  );
}

function resolvedState(evidence: SubjectFormalEvidencePair): {
  status: FormalEvidenceStatus;
  scopeState: FormalScopeState;
  active: GuaranteeFormalEvidence | undefined;
} {
  const active = evidence.after ?? evidence.before;
  if (evidence.afterState === 'unavailable') {
    return { status: 'incomplete', scopeState: 'unknown', active };
  }
  return {
    status: active?.status ?? 'unverified',
    scopeState: active?.scopeState ?? 'none',
    active,
  };
}

export function GuaranteeEvidence({
  evidence,
  onOpenFromCenter,
}: {
  evidence: SubjectFormalEvidencePair | null | undefined;
  onOpenFromCenter?: (path: string) => void;
}) {
  if (!evidence) return null;
  const { status, scopeState, active } = resolvedState(evidence);
  const identifierLines = collectIdentifierLines(evidence.before, evidence.after);
  return (
    <section
      className={shell}
      data-review-content="formal-evidence"
      data-testid="review-formal-evidence"
      data-formal-status={status}
      data-formal-scope={scopeState}
    >
      <FormalHeader status={status} scopeState={scopeState} active={active} />
      <TransitionNotice evidence={evidence} />
      <UnavailableNotice evidence={evidence} />
      {active ? (
        <ActiveEvidenceDetails active={active} status={status} onOpenFromCenter={onOpenFromCenter} />
      ) : null}
      <IdentifiersDisclosure lines={identifierLines} />
    </section>
  );
}
