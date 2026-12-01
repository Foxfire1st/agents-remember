// The mechanism behind `wireFixtureGuard.test.ts`: an AST + type-checker sweep that answers one
// question over the whole dashboard tree — "can a test assert against a payload the server could
// never send?"
//
// WHY A GUARD AND NOT JUST `tsc`. TypeScript already refuses an impossible field on a wire-typed
// object literal; `{ refusedPolarity: "amber" } satisfies EngineProcessEdge` does not compile. The
// leak is that a fixture can OPT OUT, and every opt-out is one token long:
//
//   `as EngineProcessEdge`          — an assertion skips excess-property checking entirely
//   `as unknown as TaskEntry` — and skips assignability as well
//   `as never` / `as any`           — assignable to the wire slot without naming a wire type at all
//   `// @ts-expect-error`           — the error is raised and then swallowed
//   `const raw = {…}; use(raw)`     — a literal loses FRESHNESS when it lands in a variable, and
//                                     excess-property checking only applies to fresh literals
//   `Object.assign(base, {…})`      — the result is an intersection, which is assignable
//   `use(JSON.parse(text))`         — `any` assigns to anything, with no assertion and no shape
//
// The last three are not assertions at all and no ban on `as` can see them; all three were
// confirmed against this repo's TypeScript before this file was written. So the guard is five
// rules, and four of them exist because banning `as` alone is not enough.
//
// WHAT MAKES IT FAIL-CLOSED
//   * The wire vocabulary is DISCOVERED, never listed: every exported type in a module that opens
//     with `// TypeScript mirror of` / `// Browser mirror of` (the house marker, carried by
//     both of them today) plus everything under `src/types/`. A new mirror module is covered the
//     day it is written, and `src/types/` is additionally required to carry the marker so the
//     convention cannot quietly lapse.
//   * A type reference the checker cannot resolve is REPORTED rather than skipped, so "the guard
//     did not understand this" reads as a failure instead of as a pass.
//   * The sanctioned-site registry is exact and bidirectional: it counts occurrences, so a second
//     cast in an already-listed file fails, and an entry that stops matching fails too. Nothing is
//     escapable by file, only by site, and only with a reason written next to it.
//
// SCOPE. Rule 1 runs over every scanned file. Rules 2–5 run over the FIXTURE SURFACE only — tests,
// fixture modules, the dev gallery, the Playwright suites. Outside it, a cast to a wire type is the
// decode boundary saying "I am trusting the server", which is a different (and legitimate) act from
// a test authoring the server's answer; those sites are registry-listed rather than rewritten.
//
// HOW IT READS THE TREE. Through `compilerProgram.ts`, the one module that talks to TypeScript 7's
// programmatic API. Every symbol this file meets is a handle with a stable `id`, so membership and
// the caches below are keyed by id rather than by object identity.
//
// ── WHAT THIS DOES NOT COVER ─────────────────────────────────────────────────────────────────────
// Recorded so the next reader knows the SHAPE of what is uncovered rather than inferring
// completeness from a clean run. Each of these was reproduced against this tree; none is fixed here.
//
//   1. RULE 4 READS FOUR NODE KINDS. `Identifier`, `CallExpression`, `PropertyAccessExpression` and
//      (for the union case only) `ObjectLiteralExpression`. `ElementAccessExpression` — `rows[0]` —
//      escapes, and so do `AwaitExpression`, `NewExpression` and `NonNullExpression` (`rows.at(0)!`).
//      This is the widest of the holes, because array indexing and `await` are the two most
//      idiomatic fixture accessors in this suite: `const row = rows[0]` reaching a wire slot is
//      unread today, and so is `sink(await built())`.
//
//   2. A GENERIC HELPER DEFEATS RULES 1 AND 4 TOGETHER. `function make<T>(shape: object): T { return
//      shape as T; }` names no wire type at the assertion (rule 1 sees a type PARAMETER, not
//      vocabulary), and `make<TaskEntry>({ … })` answers the wire type exactly, so rule 4
//      has no undeclared property to weigh. One helper re-opens every evasion the five rules close.
//
//   3. A NEW UNMARKED MIRROR MODULE IS INVISIBLE. The vocabulary is discovered from the house
//      marker, and the test's module assertion pins the modules that HAVE one — so a mirror
//      that LOSES its marker fails loudly, while one that never carried a marker never appears and
//      the assertion still passes. The discovery mechanism is fail-closed in one direction only.
//      Live instances today: `data/changeset.ts`, `data/files.ts`, `data/notes.ts` (see the test's
//      KNOWN GAP note for why widening the rule to "the header cites a .py file" was measured and
//      rejected).
//
//   4. TYPE PREDICATES AND ASSERTION FUNCTIONS NARROW WITH NO `as` ANYWHERE. `function isNode(v:
//      unknown): v is TaskEntry { return true; }` and `function assertNode(v: unknown):
//      asserts v is TaskEntry {}` both put an arbitrary value into a wire slot carrying a
//      wire type, with nothing syntactic to ban and nothing structural to compare.
//
//   5. A VALUE, NOT A NAME. Every rule here measures property NAMES. An override whose names are
//      all correct and whose VALUE is `undefined` on a field the server always sends is invisible
//      to all five — `taskEntry({ stage: undefined })` asserts nothing, suppresses
//      nothing and declares nothing undeclared. `exactOptionalPropertyTypes` is the general answer
//      and is NOT set on this project (measured: 381 errors across 107 files); the builders carry
//      the constraint themselves instead. See `fixtures/overrides.ts` and `fixtureOverrides.test.ts`.

import { declarationNode } from './compilerProgram';
import type {
  CompilerProgram,
  Expression,
  Node,
  SourceFile,
  Type,
  TypeNode,
  WireSymbol,
} from './compilerProgram';

export type WireFixtureRule =
  | 'wire-cast'
  | 'wire-position-cast'
  | 'wire-excess-property'
  | 'wire-any-value'
  | 'compiler-suppression';

export interface WireFixtureFinding {
  /** Repo-relative POSIX path of the offending file. */
  readonly file: string;
  readonly line: number;
  readonly rule: WireFixtureRule;
  /** Stable identity of the site: survives line moves, so the registry does not churn. */
  readonly key: string;
  readonly detail: string;
  readonly fixtureSurface: boolean;
}

/** One site allowed to do what the rules forbid, and the sentence that earns it. */
export interface SanctionedSite {
  readonly count: number;
  readonly reason: string;
}

/** Limits a sweep to the files a caller owns — used by the planted-bypass session. */
export interface SweepScope {
  readonly only?: RegExp;
}

// ── what counts as a wire type ───────────────────────────────────────────────

/** The house marker every mirror module carries on its first line. */
const MIRROR_MARKER = /^\s*\/\/\s*(TypeScript|Browser) mirror of\b/;

export function declaresItselfAMirror(sourceText: string): boolean {
  return MIRROR_MARKER.test(sourceText.split('\n', 1)[0] ?? '');
}

export function isWireModule(relativePath: string, sourceText: string): boolean {
  return relativePath.startsWith('src/types/') || declaresItselfAMirror(sourceText);
}

// ── what counts as the fixture surface ───────────────────────────────────────
// Everything a CONSUMER writes to describe the server's answer. `src/dev/` is in it because the
// gallery fixtures are hydrated straight into the store, and `fixtures.ts` anywhere is in it
// because that is where a per-file literal goes when it is promoted to a shared one.

export function isFixtureSurface(relativePath: string): boolean {
  return (
    /\.(test|spec)\.tsx?$/.test(relativePath) ||
    /(^|\/)fixtures?(\.ts|\.tsx|\/)/.test(relativePath) ||
    relativePath.startsWith('src/test/') ||
    relativePath.startsWith('src/dev/') ||
    relativePath.startsWith('e2e/')
  );
}

// ── the sweep ────────────────────────────────────────────────────────────────

/** A type reference the checker could not resolve — reported, never skipped. */
const UNRESOLVED = '<unresolved>';

/**
 * The flags that make an export a wire TYPE rather than a value. Read from the exported enum rather
 * than copied as numbers: `TypeFlags` are renumbered in TypeScript 7, so a literal that suited
 * TypeScript 6 selects the wrong set, and `SymbolFlags` are read from the same build so the two
 * comparisons cannot disagree about which build produced them.
 */
function typeLikeMask(session: CompilerProgram): number {
  const { SymbolFlags } = session.kinds;
  return SymbolFlags.Interface | SymbolFlags.TypeAlias | SymbolFlags.Enum;
}

/** A wire-typed slot: the name written there, and every object shape it admits. */
export interface WireSlot {
  readonly name: string;
  /** One member for an ordinary slot; two or more when the slot is a union of wire types. */
  readonly members: readonly Type[];
}

/** The files the sweep reads: TypeScript under `src`/`e2e`, never a declaration file. */
function scannedFiles(
  session: CompilerProgram,
  scope: SweepScope,
): { name: string; relative: string }[] {
  const root = session.root.replace(/\\/g, '/').replace(/\/+$/, '');
  return session.program
    .getSourceFileNames()
    .map((name) => ({ name, relative: relativeTo(root, name) }))
    .filter(({ name, relative }) => {
      if (relative.startsWith('..') || relative.includes('node_modules')) return false;
      if (!/\.tsx?$/.test(name) || name.endsWith('.d.ts')) return false;
      if (!relative.startsWith('src/') && !relative.startsWith('e2e/')) return false;
      return !scope.only || scope.only.test(relative);
    });
}

function relativeTo(root: string, fileName: string): string {
  const normalized = fileName.replace(/\\/g, '/');
  return normalized.startsWith(`${root}/`) ? normalized.slice(root.length + 1) : normalized;
}

class WireVocabulary {
  private readonly symbols = new Set<number>();
  private readonly typeNameCache = new Map<number, string | null>();
  private readonly slotCache = new Map<number, WireSlot | null>();
  private readonly memberProperties = new Map<number, Set<string>>();

  constructor(
    private readonly session: CompilerProgram,
    files: readonly { readonly name: string; readonly relative: string }[],
  ) {
    const { checker } = session;
    const typeLike = typeLikeMask(session);
    for (const { name, relative } of files) {
      const sourceFile = session.program.getSourceFile(name);
      if (!sourceFile || !isWireModule(relative, sourceFile.text)) continue;
      const moduleSymbol = checker.getSymbolAtLocation(sourceFile);
      if (!moduleSymbol) continue;
      for (const exported of checker.getExportsOfModule(moduleSymbol)) {
        if (exported.flags & typeLike) this.symbols.add(exported.id);
      }
    }
  }

  get size(): number {
    return this.symbols.size;
  }

  has(symbol: WireSymbol | undefined): boolean {
    return symbol !== undefined && this.symbols.has(symbol.id);
  }

  private unalias(symbol: WireSymbol | undefined): WireSymbol | undefined {
    if (!symbol) return undefined;
    if (!(symbol.flags & this.session.kinds.SymbolFlags.Alias)) return symbol;
    try {
      return this.session.checker.getAliasedSymbol(symbol);
    } catch {
      return symbol;
    }
  }

  /**
   * The wire type a written type ANNOTATION reaches, following import aliases and local
   * `type X = …` indirection, and descending into arrays, unions, type arguments and members —
   * so `Partial<TaskDocNode>`, `TaskEntry[]`, `Record<string, Analytics>` and a local
   * alias of any of them all answer the same way. Returns `UNRESOLVED` for a name the checker
   * cannot bind, which the caller reports rather than ignores.
   */
  mentionedByTypeNode(node: TypeNode, depth = 0, seen = new Set<number>()): string | null {
    const { checker, kinds } = this.session;
    const { is } = kinds;
    if (depth > 12) return UNRESOLVED;
    let found: string | null = null;
    const visit = (child: Node): void => {
      if (found) return;
      if (is.isTypeReferenceNode(child)) {
        const name = is.isQualifiedName(child.typeName) ? child.typeName.right : child.typeName;
        // `as const` is the one type name here that is not a hole: it can only NARROW a literal,
        // and an impossible field is still rejected through it (verified against this TypeScript).
        if (name.getText() === 'const') return;
        const symbol = this.unalias(checker.getSymbolAtLocation(name));
        // A name the checker cannot bind comes back as a symbol with NO declarations rather than as
        // `undefined` on some paths. Either way the guard cannot say what the type is, so it says
        // so — "not understood" has to read as a failure, not as a pass.
        if (!symbol || (symbol.declarations ?? []).length === 0) {
          found = UNRESOLVED;
          return;
        }
        if (this.has(symbol)) {
          found = symbol.name;
          return;
        }
        if (!seen.has(symbol.id)) {
          seen.add(symbol.id);
          for (const declaration of symbol.declarations ?? []) {
            const alias = declarationNode(declaration, is.isTypeAliasDeclaration);
            if (!alias) continue;
            const inner = this.mentionedByTypeNode(alias.type, depth + 1, seen);
            if (inner) {
              found = inner;
              return;
            }
          }
        }
      }
      if (is.isTypeQueryNode(child)) {
        const queried = checker.getTypeAtLocation(child);
        const symbol = queried?.getAliasSymbol() ?? queried?.getSymbol();
        if (this.has(symbol)) {
          found = symbol!.name;
          return;
        }
      }
      child.forEachChild(visit);
    };
    visit(node);
    return found;
  }

  /** The wire type a RESOLVED type reaches — used for contextual types, which have no syntax. */
  mentionedByType(type: Type | undefined, depth = 0, seen = new Set<number>()): string | null {
    if (!type || depth > 8 || seen.has(type.id)) return null;
    seen.add(type.id);
    if (depth === 0 && this.typeNameCache.has(type.id))
      return this.typeNameCache.get(type.id) ?? null;
    const symbol = type.getAliasSymbol() ?? type.getSymbol();
    if (this.has(symbol)) {
      if (depth === 0) this.typeNameCache.set(type.id, symbol!.name);
      return symbol!.name;
    }
    if (type.isUnionType() || type.isIntersectionType()) {
      for (const member of type.getTypes()) {
        const hit = this.mentionedByType(member, depth + 1, seen);
        if (hit) return hit;
      }
    }
    for (const argument of type.getAliasTypeArguments()) {
      const hit = this.mentionedByType(argument, depth + 1, seen);
      if (hit) return hit;
    }
    if (depth === 0) this.typeNameCache.set(type.id, null);
    return null;
  }

  /**
   * The wire OBJECT shapes a contextual type admits, once `undefined`/`null` are stripped — or
   * null when the slot is absorbing (an index signature), not a wire type, or carries even one
   * member this cannot read.
   *
   * A UNION answers with EVERY member rather than with nothing. That is the point: TypeScript's
   * excess-property check against a non-discriminated union only requires each property to exist
   * in SOME member, so `TaskEntry | TaskSummary` admits both `key` (only the entry
   * declares it) and `objective` (only the summary declares it), a blend that neither
   * extra-forbid server model could send. Each admitted member must be checked separately.
   *
   * Still conservative in the other direction: one member the guard cannot name (an anonymous
   * literal in a discriminated union, say) abandons the whole slot rather than measuring a value
   * against half a union.
   */
  wireSlotTarget(type: Type): WireSlot | null {
    const cached = this.slotCache.get(type.id);
    if (cached !== undefined) return cached;
    const { TypeFlags } = this.session.kinds;
    const candidates = (type.isUnionType() ? type.getTypes() : [type]).filter(
      (member) => !(member.flags & (TypeFlags.Undefined | TypeFlags.Null)),
    );
    if (candidates.length === 0) {
      this.slotCache.set(type.id, null);
      return null;
    }
    const members: Type[] = [];
    for (const candidate of candidates) {
      const member = this.wireObject(candidate);
      if (!member) {
        this.slotCache.set(type.id, null);
        return null;
      }
      members.push(member);
    }
    // The name a finding reports is the one WRITTEN at the slot, so a union alias names itself.
    const alias = type.getAliasSymbol();
    const name =
      alias && this.has(alias)
        ? alias.name
        : members.map((member) => nameOfType(member) ?? UNRESOLVED).join(' | ');
    const slot = { name, members };
    this.slotCache.set(type.id, slot);
    return slot;
  }

  /** One union member (or a whole non-union slot) read as a wire object type. */
  private wireObject(type: Type): Type | null {
    const { checker } = this.session;
    let target = type;
    if (!this.has(target.getAliasSymbol() ?? target.getSymbol())) {
      // `Partial<TaskDocNode>` is the shape every builder here takes, and it declares exactly the
      // wire type's property NAMES — so unwrap a single-argument alias and keep reading. Anything
      // with two arguments (`Record<string, Analytics>`) is left alone; it absorbs keys anyway.
      const typeArguments = target.getAliasTypeArguments();
      const sole = typeArguments.length === 1 ? typeArguments[0] : undefined;
      if (!sole || !this.has(sole.getAliasSymbol() ?? sole.getSymbol())) return null;
      target = sole;
    }
    if (checker.getIndexInfosOfType(target).length > 0) return null;
    return target;
  }

  /** The property names one admitted wire object declares, cached per member type. */
  propertiesOf(member: Type): Set<string> {
    const key = member.getAliasSymbol()?.id ?? member.getSymbol()?.id ?? -1;
    let properties = this.memberProperties.get(key);
    if (!properties) {
      properties = new Set(
        this.session.checker.getPropertiesOfType(member).map((property) => property.name),
      );
      this.memberProperties.set(key, properties);
    }
    return properties;
  }
}

function nameOfType(type: Type): string | undefined {
  return (type.getAliasSymbol() ?? type.getSymbol())?.name;
}

/**
 * Lines carrying a real compiler-suppression directive.
 *
 * Read from the AST's comment TRIVIA rather than from raw lines, which matters twice over: this
 * repo's `contract.test.ts` discusses `@ts-expect-error` in prose three times without using it, and
 * this guard's own test file carries planted directives inside template literals. A line-wise regex
 * calls both of those a suppression; trivia sees neither. A raw scanner is not enough either — it
 * does not re-scan template interpolation, and one real file's nested templates send it backwards.
 */
function directiveLines(session: CompilerProgram, sourceFile: SourceFile): number[] {
  const { kinds } = session;
  const text = sourceFile.text;
  const seen = new Set<number>();
  const lines: number[] = [];
  const consider = (
    ranges:
      readonly { readonly pos: number; readonly end: number; readonly kind: number }[] | undefined,
  ): void => {
    for (const range of ranges ?? []) {
      if (range.kind !== kinds.SyntaxKind.SingleLineCommentTrivia || seen.has(range.pos)) continue;
      seen.add(range.pos);
      if (!DIRECTIVE.test(text.slice(range.pos, range.end))) continue;
      lines.push(sourceFile.getLineAndCharacterOfPosition(range.pos).line + 1);
    }
  };
  const visit = (node: Node): void => {
    consider(kinds.getLeadingCommentRanges(text, node.getFullStart()));
    node.forEachChild(visit);
  };
  visit(sourceFile);
  return lines.sort((left, right) => left - right);
}

// Mirrors TypeScript's own `commentDirectiveRegEx`, which honours a suppression only in a
// SINGLE-LINE comment.
const DIRECTIVE = /^\/\/\/?\s*@ts-(expect-error|ignore)\b/;

/**
 * Every type name the guard treats as a wire type. Exported so the guard's own tests can refuse a
 * VACUOUS run: if the mirror-marker convention lapsed, this would come back empty and all four
 * rules would pass in silence.
 */
export function wireTypeNames(session: CompilerProgram, scope: SweepScope = {}): string[] {
  const { checker } = session;
  const typeLike = typeLikeMask(session);
  const names: string[] = [];
  for (const { name, relative } of scannedFiles(session, scope)) {
    const sourceFile = session.program.getSourceFile(name);
    if (!sourceFile || !isWireModule(relative, sourceFile.text)) continue;
    const moduleSymbol = checker.getSymbolAtLocation(sourceFile);
    if (!moduleSymbol) continue;
    for (const exported of checker.getExportsOfModule(moduleSymbol)) {
      if (exported.flags & typeLike) names.push(`${relative}:${exported.name}`);
    }
  }
  return names.sort();
}

export function collectWireFixtureFindings(
  session: CompilerProgram,
  scope: SweepScope = {},
): WireFixtureFinding[] {
  const { checker, kinds } = session;
  const files = scannedFiles(session, scope);
  const vocabulary = new WireVocabulary(session, files);
  const findings: WireFixtureFinding[] = [];

  for (const { name, relative } of files) {
    const sourceFile = session.program.getSourceFile(name);
    if (!sourceFile) continue;
    const fixtureSurface = isFixtureSurface(relative);
    const lineOf = (node: Node): number =>
      sourceFile.getLineAndCharacterOfPosition(node.getStart()).line + 1;
    const push = (rule: WireFixtureRule, line: number, key: string, detail: string): void => {
      findings.push({
        file: relative,
        line,
        rule,
        key: `${relative} :: ${key}`,
        detail,
        fixtureSurface,
      });
    };

    const visit = (node: Node): void => {
      if (kinds.is.isAsExpression(node) || kinds.is.isTypeAssertion(node)) {
        const written = node.type.getText();
        const asserted = vocabulary.mentionedByTypeNode(node.type);
        if (asserted) {
          // RULE 1 — the assertion names a wire type (directly, through an alias, or inside a
          // generic). Everywhere, because a builder that does this in app code is a fixture too.
          push('wire-cast', lineOf(node), `as ${written}`, `asserts ${asserted}`);
        } else if (fixtureSurface && written !== 'const') {
          // RULE 2 — the assertion does NOT name a wire type but lands in a wire-typed slot:
          // `as never`, `as any`, `as unknown`. Rule 1 is blind to these by construction.
          const contextual = checker.getContextualType(node);
          const target = contextual ? vocabulary.mentionedByType(contextual) : null;
          if (target) {
            push(
              'wire-position-cast',
              lineOf(node),
              `as ${written} into ${target}`,
              `asserted \`as ${written}\` where ${target} is expected`,
            );
          }
        }
      }

      // RULES 3 and 4 — what reaches a wire-typed slot, read from the VALUE rather than from any
      // syntax. Both exist because the two remaining evasions carry no assertion at all.
      if (
        fixtureSurface &&
        isCandidateForExcessCheck(session, node) &&
        !isDeclarationName(session, node)
      ) {
        const contextual = checker.getContextualType(node);
        const slot = contextual ? vocabulary.wireSlotTarget(contextual) : null;
        // A FRESH object literal is TypeScript's own job and is skipped — EXCEPT against a union,
        // which is exactly where TypeScript stops doing that job properly: its excess-property
        // check there only asks that each property exist in SOME member, so a fresh literal can
        // carry fields from two mutually exclusive server models and still compile.
        const fresh = kinds.is.isObjectLiteralExpression(node);
        if (slot && (!fresh || slot.members.length > 1)) {
          const valueType = checker.getTypeAtLocation(node);
          const targetName = slot.name;
          // RULE 3 — an `any`-typed value reaching a wire-typed slot. `JSON.parse`, an untyped
          // helper and a `: any` local all answer `any`, and `any` assigns to anything WITHOUT an
          // assertion for rule 1 to find and without properties for rule 4 to weigh. It is also
          // the shape a "checked" helper takes when the check is vacuous — passing `any` to a
          // function whose parameter type is the wire type proves nothing, which is the mistake
          // `fixtures/wire.ts::reparsed` was making before this rule was written.
          if (valueType && valueType.flags & kinds.TypeFlags.Any) {
            push(
              'wire-any-value',
              lineOf(node),
              `any into ${targetName}`,
              `an \`any\`-typed value reaches ${targetName}, so nothing checks it`,
            );
          }
          // RULE 4 — a shape the wire slot could never hold. Two ways that happens: a property no
          // member of the slot declares (excess-property checking extended to NON-FRESH values,
          // which is what TypeScript stops doing once a literal has been through a variable or
          // `Object.assign`), or — on a union — a blend of properties no SINGLE member declares.
          const verdict =
            valueType === undefined
              ? null
              : excessPropertyVerdict(session, vocabulary, valueType, slot);
          if (verdict) {
            push(
              'wire-excess-property',
              lineOf(node),
              `${targetName} + ${verdict.properties.join(',')}`,
              verdict.detail,
            );
          }
        }
      }
      node.forEachChild(visit);
    };
    visit(sourceFile);

    if (fixtureSurface) {
      // RULE 5 — a fixture file may not silence the compiler without saying why. An
      // `@ts-expect-error` above a wire-typed literal makes the impossible field compile.
      for (const line of directiveLines(session, sourceFile)) {
        push('compiler-suppression', line, '@ts-expect-error', 'compiler diagnostic suppressed');
      }
    }
  }
  return findings;
}

/**
 * Expressions worth an excess-property reading: things that carry a shape but are not fresh —
 * plus the object literal, which IS fresh and is admitted only so the union case can be read (see
 * the `fresh` guard at the call site, which is what keeps this from second-guessing `tsc`).
 */
function isCandidateForExcessCheck(session: CompilerProgram, node: Node): node is Expression {
  const { is } = session.kinds;
  return (
    is.isIdentifier(node) ||
    is.isCallExpression(node) ||
    is.isPropertyAccessExpression(node) ||
    is.isObjectLiteralExpression(node)
  );
}

/**
 * Whether an identifier is a NAME rather than a value. A name carries no slot of its own — the
 * value beside it does — so asking the checker about it is work spent to learn nothing, and there
 * are a great many of them. This skips only declaration and member names; every expression
 * position, shorthand property value included, is still read.
 */
function isDeclarationName(session: CompilerProgram, node: Node): boolean {
  const { is } = session.kinds;
  if (!is.isIdentifier(node)) return false;
  const parent = node.parent;
  if (!parent) return true;
  if (is.isPropertyAccessExpression(parent) && parent.name === node) return true;
  if (is.isPropertyAssignment(parent) && parent.name === node) return true;
  if (is.isVariableDeclaration(parent) && parent.name === node) return true;
  if (is.isParameterDeclaration(parent) && parent.name === node) return true;
  if (is.isBindingElement(parent) && parent.name === node) return true;
  if (is.isFunctionDeclaration(parent) || is.isMethodDeclaration(parent))
    return parent.name === node;
  if (
    is.isImportSpecifier(parent) ||
    is.isNamespaceImport(parent) ||
    is.isExportSpecifier(parent)
  ) {
    return true;
  }
  if (is.isJsxAttribute(parent) && parent.name === node) return true;
  return false;
}

interface ExcessPropertyVerdict {
  /** The property names that make the value impossible — what the finding's key is built from. */
  readonly properties: string[];
  readonly detail: string;
}

function excessPropertyVerdict(
  session: CompilerProgram,
  vocabulary: WireVocabulary,
  valueType: Type,
  slot: WireSlot,
): ExcessPropertyVerdict | null {
  const { checker, kinds } = session;
  const { TypeFlags } = kinds;
  // A union VALUE says nothing this rule can act on, and neither does `any`/`unknown`. An
  // INTERSECTION is read on purpose: `Object.assign(node, { … })` answers `Wire & { … }`, which is
  // assignable to the wire type and is the second of the two ways a value smuggles a field past
  // `tsc`.
  if (valueType.isUnionType()) return null;
  if (valueType.flags & (TypeFlags.Any | TypeFlags.Unknown)) return null;
  const shaped = (valueType.flags & TypeFlags.Object) !== 0 || valueType.isIntersectionType();
  if (!shaped) return null;
  if (
    !valueType.isIntersectionType() &&
    vocabulary.has(valueType.getAliasSymbol() ?? valueType.getSymbol())
  ) {
    return null;
  }
  if (checker.getIndexInfosOfType(valueType).length > 0) return null;

  const carried = checker.getPropertiesOfType(valueType).map((property) => property.name);
  const members = slot.members.map((member) => ({
    name: nameOfType(member) ?? slot.name,
    properties: vocabulary.propertiesOf(member),
  }));

  // (a) A property NO member declares. For an ordinary one-member slot this is the whole rule, and
  // it reads exactly as it did before unions were handled.
  const undeclared = carried.filter(
    (name) => !members.some((member) => member.properties.has(name)),
  );
  if (undeclared.length > 0) {
    return {
      properties: undeclared,
      detail: `carries ${undeclared.join(', ')}, which ${slot.name} does not declare`,
    };
  }

  // (b) Every property exists in SOME member, but no SINGLE member declares them all — the value is
  // a blend of two mutually exclusive server models, which is what TypeScript's excess-property
  // check against a non-discriminated union lets through.
  if (members.length < 2) return null;
  if (members.some((member) => carried.every((name) => member.properties.has(name)))) return null;
  const blended = carried.filter(
    (name) => members.filter((member) => member.properties.has(name)).length < members.length,
  );
  return {
    properties: blended,
    detail:
      `combines ${blended.join(', ')}, which no single member of ${slot.name} declares — ` +
      `${members.map((member) => member.name).join(' and ')} are mutually exclusive shapes`,
  };
}

// ── registry reconciliation ──────────────────────────────────────────────────

export interface RegistryVerdict {
  /** Sites the guard found that no registry entry covers — a new fixture hole. */
  readonly unregistered: string[];
  /** Registry entries that no longer match any site — a stale exemption. */
  readonly spent: string[];
  /** Entries whose occurrence count moved — a new cast hiding behind an old exemption. */
  readonly miscounted: string[];
  /** Entries with no written reason. */
  readonly unreasoned: string[];
}

export function reconcileWithRegistry(
  findings: readonly WireFixtureFinding[],
  registry: Readonly<Record<string, SanctionedSite>>,
): RegistryVerdict {
  const observed = new Map<string, number>();
  for (const finding of findings) observed.set(finding.key, (observed.get(finding.key) ?? 0) + 1);

  const unregistered: string[] = [];
  const miscounted: string[] = [];
  for (const [key, count] of observed) {
    const entry = registry[key];
    if (!entry) unregistered.push(`${key}  (${count}×)`);
    else if (entry.count !== count)
      miscounted.push(`${key}  registry ${entry.count}× vs found ${count}×`);
  }
  const spent = Object.keys(registry).filter((key) => !observed.has(key));
  const unreasoned = Object.entries(registry)
    .filter(([, entry]) => entry.reason.trim().length === 0)
    .map(([key]) => key);

  return {
    unregistered: unregistered.sort(),
    spent: spent.sort(),
    miscounted: miscounted.sort(),
    unreasoned,
  };
}
