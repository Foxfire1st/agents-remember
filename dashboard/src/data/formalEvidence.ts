// Wire types and pure lookup helper for server-computed GuaranteeFormalEvidence
// (models/verification/evidence.py, served on /api/review/trees as formal_evidence).
//
// Zero status, trigger, or impact recomputation happens in TypeScript: this module reads the
// server-computed before/after GuaranteeFormalEvidence records verbatim.

import type { ReviewTreesRead } from './reviewTrees';

export type FormalEvidenceStatus =
  | 'verified'
  | 'stale'
  | 'failed'
  | 'unverified'
  | 'exception'
  | 'incomplete';

export type FormalScopeState = 'declared' | 'partial' | 'unknown' | 'none';

export type FormalTargetKind =
  | 'invariant'
  | 'family'
  | 'assumption'
  | 'formal_claim'
  | 'proof_package';

export type FormalImpactTrigger =
  | 'code_or_anchor_changed'
  | 'guarantee_revised'
  | 'assumption_changed'
  | 'formal_source_changed'
  | 'upstream_claim_changed'
  | 'toolchain_changed';

export interface FormalSourceFile {
  path: string;
  sha256: string;
}

export interface FormalTriggerHit {
  trigger: FormalImpactTrigger;
  subject: string;
  detail: string;
  upstreamPath?: string[];
}

export interface FormalIncompleteDiagnostic {
  input: string;
  detail: string;
  claimId?: string;
  packageId?: string;
}

export interface FormalAssumptionEvidence {
  id: string;
  revision: number;
  status: string;
  proposition: string;
  stance?: string;
  disputed: boolean;
  reason?: string;
}

export interface FormalExceptionEvidence {
  claimId: string;
  valid: boolean;
  authorizer: string;
  task: string;
  reason: string;
  recordedAt: string;
  boundTargetRevision: number;
  invalidReason?: string;
}

export interface FormalCheckedDeclarationEvidence {
  name: string;
  emittedName: string;
  declarationDigest: string;
}

export interface FormalRunSummary {
  outcome: string;
  executedAt: string;
  resolutionId: string;
  sourceClosureSha256: string;
  emittedBendttSha256: string;
  kernelBinarySha256: string;
  negativeControlPassed: boolean;
  runnerRole: string;
  checkedDeclarations: FormalCheckedDeclarationEvidence[];
}

export interface FormalPackageEvidence {
  id: string;
  path: string;
  revision: number;
  status: string;
  title: string;
  engine: string;
  toolchainResolutionId: string;
  entrypoint: string;
  sourceFiles: FormalSourceFile[];
  latestRun?: FormalRunSummary;
}

export interface FormalClaimEvidence {
  claimId: string;
  path: string;
  revision: number;
  title: string;
  packageId: string;
  targetId: string;
  targetRevision: number;
  declarationName: string;
  declarationDigest: string;
  status: FormalEvidenceStatus;
  clauseSummary: string;
  uncoveredClauses: string[];
  codeScope: string[];
  assumptions: string[];
  upstreamClaimIds: string[];
  downstreamClaimIds: string[];
  triggers: FormalTriggerHit[];
  reasons: string[];
  hasException: boolean;
  exceptionValid: boolean;
  exception?: FormalExceptionEvidence;
  incompleteDiagnostics: FormalIncompleteDiagnostic[];
  sourcePaths: string[];
  package?: FormalPackageEvidence;
}

export interface GuaranteeFormalEvidence {
  targetId: string;
  targetKind: FormalTargetKind;
  status: FormalEvidenceStatus;
  scopeState: FormalScopeState;
  claimCount: number;
  statusCounts: Record<string, number>;
  claimIds: string[];
  packageIds: string[];
  triggers: FormalImpactTrigger[];
  reasons: string[];
  uncoveredClauses: string[];
  assumptions: FormalAssumptionEvidence[];
  disputedAssumptionIds: string[];
  upstreamClaimIds: string[];
  downstreamClaimIds: string[];
  exceptions: FormalExceptionEvidence[];
  sourcePaths: string[];
  packages: FormalPackageEvidence[];
  claims: FormalClaimEvidence[];
  incompleteDiagnostics: FormalIncompleteDiagnostic[];
}

export interface ReviewSideFormalEvidence {
  side: 'before' | 'after';
  state: 'available' | 'unavailable';
  detail?: string;
  guarantees: Record<string, GuaranteeFormalEvidence>;
  selector_map: Record<string, string>;
  has_formal_surface: boolean;
}

export interface ReviewFormalEvidence {
  before: ReviewSideFormalEvidence;
  after: ReviewSideFormalEvidence;
}

export interface SubjectFormalEvidencePair {
  before?: GuaranteeFormalEvidence;
  after?: GuaranteeFormalEvidence;
  beforeState: 'available' | 'unavailable';
  afterState: 'available' | 'unavailable';
  beforeDetail?: string;
  afterDetail?: string;
}

function lookupSide(
  side: ReviewSideFormalEvidence | undefined,
  subjectId: string,
): GuaranteeFormalEvidence | undefined {
  if (!side || side.state !== 'available') return undefined;
  const canonical = side.selector_map[subjectId] ?? subjectId;
  return side.guarantees[canonical];
}

// Pure lookup of the server-computed before/after formal evidence for one family or invariant.
// Returns null when the review tree response did not carry formal_evidence or neither side holds
// the requested subject.
export function formalEvidenceForSubject(
  leafTrees: ReviewTreesRead | null | undefined,
  subjectId: string | undefined,
): SubjectFormalEvidencePair | null {
  if (!leafTrees || leafTrees.phase !== 'trees' || !subjectId) return null;
  const formal = leafTrees.trees.formal_evidence;
  if (!formal) return null;
  const before = lookupSide(formal.before, subjectId);
  const after = lookupSide(formal.after, subjectId);
  const beforeUnavailable = formal.before.state === 'unavailable';
  const afterUnavailable = formal.after.state === 'unavailable';
  if (!before && !after && !beforeUnavailable && !afterUnavailable) return null;
  return {
    before,
    after,
    beforeState: formal.before.state,
    afterState: formal.after.state,
    beforeDetail: formal.before.detail,
    afterDetail: formal.after.detail,
  };
}

export function isMemoryChangePath(path: string): boolean {
  return path.startsWith('knowledge/') || path.startsWith('onboarding/');
}
