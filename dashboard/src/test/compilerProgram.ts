// The one seam between the dashboard's tests and TypeScript 7's programmatic API.
//
// WHY THIS MODULE EXISTS. TypeScript 7 replaced the in-process JavaScript compiler API with an API
// client that drives the compiler server: a program is opened as a *project* from a tsconfig, the
// AST arrives as client-side nodes, and every type question is a request. Three tests need that —
// the wire fixture guard, its override probes, and the load-independence scanner — and none of them
// should learn the surface. They open a `CompilerProgram` here and read `program` / `checker`.
//
// WHY A VIRTUAL TREE INSTEAD OF A tsconfig ON DISK. The guard lays fixture sources over the real
// dashboard tree so they import the REAL wire types, and the override probes must never exist on
// disk. So the compiler sees a `tsconfig.guard.json` that exists only here, and a `FileSystem` that
// answers for the files this module owns and returns `undefined` for everything else — the server
// then reads the real checkout. `undefined` is the documented "fall back to the real filesystem"
// answer for `readFile`, `fileExists` and `directoryExists`; `createVirtualFileSystem` cannot be
// used because it answers `false` for every directory it does not own, which makes real imports
// (and therefore real wire types) unresolvable.
//
// WHAT IT DOES NOT DO. It does not decide what a fixture may say, does not assert anything, and
// does not cache across sessions. Each `openCompilerProgram` spawns one compiler server and one
// program; callers close it when they are done.

import { readdirSync } from 'node:fs';
import path from 'node:path';

import { API } from 'typescript/unstable/sync';
import type { Checker, Program } from 'typescript/unstable/sync';
import type { Node } from 'typescript/unstable/ast';
import type { FileSystem } from 'typescript/unstable/fs';
import { getLeadingCommentRanges } from 'typescript/unstable/ast/scanner';
import * as is from 'typescript/unstable/ast/is';
import { SymbolFlags, TypeFlags } from 'typescript/unstable/sync';
import { SyntaxKind } from 'typescript/unstable/ast';

/** The TypeScript 7 enums and predicates a reader of the AST needs, from the same build. */
export interface CompilerKinds {
  readonly is: typeof is;
  readonly SyntaxKind: typeof SyntaxKind;
  readonly TypeFlags: typeof TypeFlags;
  readonly SymbolFlags: typeof SymbolFlags;
  readonly getLeadingCommentRanges: typeof getLeadingCommentRanges;
}

export interface CompilerProgram {
  /** The dashboard root this program was opened over. */
  readonly root: string;
  /** The current program; `updateFile` replaces it with a fresh snapshot. */
  readonly program: Program;
  readonly checker: Checker;
  readonly kinds: CompilerKinds;
  /**
   * Replace one virtual file's text and re-parse it. Returns the new program. The programs a
   * caller held before this call are stale; the session's `program`/`checker` follow the newest
   * snapshot.
   */
  updateFile(fileName: string, text: string): Program;
  close(): void;
}

export interface OpenCompilerProgramOptions {
  /** Dashboard root. Defaults to the directory two levels above this module. */
  root?: string;
  /** Extra sources, absolute paths. Laid over the real tree. */
  files?: Readonly<Record<string, string>>;
  /** Project roots relative to `root`. Defaults to `["src", "e2e"]`. */
  include?: readonly string[];
  /** Merged over the guard's compiler options. */
  compilerOptions?: Readonly<Record<string, unknown>>;
}

/**
 * The compiler options the guard reads the tree with. They mirror `tsconfig.app.json` closely
 * enough that the wire types resolve as they do under `tsc -b`, and they deliberately do NOT set
 * `exactOptionalPropertyTypes`: the override probes exist to prove the builders constrain a
 * required slot themselves, which only means something when the project-wide flag is off.
 *
 * `lib` is given NAMES. The `lib.es2022.d.ts` filename form that works in-process is silently
 * dropped by the TypeScript 7 server, which leaves every global (`Partial`, `Record`, `Pick`)
 * unresolved — and a guard reading `never`-typed slots through missing globals passes vacuously.
 */
const GUARD_COMPILER_OPTIONS: Readonly<Record<string, unknown>> = {
  target: 'ES2022',
  lib: ['ES2022', 'DOM', 'DOM.Iterable'],
  module: 'ESNext',
  moduleResolution: 'bundler',
  allowImportingTsExtensions: true,
  resolveJsonModule: true,
  jsx: 'react-jsx',
  strict: true,
  skipLibCheck: true,
  noEmit: true,
  types: ['node'],
};

/** The virtual tsconfig's path. Inside the dashboard so its `include` paths stay relative. */
const GUARD_CONFIG = 'tsconfig.guard.json';

/** The dashboard root, resolved from this module rather than from the process cwd. */
export function dashboardRoot(): string {
  return path.resolve(path.dirname(new URL(import.meta.url).pathname), '..', '..');
}

function posix(value: string): string {
  return value.replace(/\\/g, '/').replace(/\/+$/, '');
}

/**
 * The real tree with the virtual files laid over it. Every answer this filesystem does not own is
 * `undefined`, which the server reads as "ask the real filesystem".
 */
function layeredFileSystem(files: ReadonlyMap<string, string>): FileSystem {
  const directories = new Map<string, { files: Set<string>; directories: Set<string> }>();
  for (const fileName of files.keys()) {
    const parts = posix(fileName).split('/');
    for (let depth = 1; depth < parts.length; depth += 1) {
      const directory = parts.slice(0, depth).join('/') || '/';
      let entry = directories.get(directory);
      if (!entry) {
        entry = { files: new Set(), directories: new Set() };
        directories.set(directory, entry);
      }
      if (depth === parts.length - 1) entry.files.add(parts[depth]!);
      else entry.directories.add(parts[depth]!);
    }
  }
  return {
    readFile: (fileName) => files.get(posix(fileName)),
    fileExists: (fileName) => (files.has(posix(fileName)) ? true : undefined),
    directoryExists: (directoryName) => (directories.has(posix(directoryName)) ? true : undefined),
    getAccessibleEntries: (directoryName) => {
      const virtual = directories.get(posix(directoryName));
      if (!virtual) return undefined;
      const real = { files: [] as string[], directories: [] as string[] };
      try {
        for (const entry of readdirSync(directoryName, { withFileTypes: true })) {
          if (entry.isDirectory()) real.directories.push(entry.name);
          else real.files.push(entry.name);
        }
      } catch {
        // A directory that exists only virtually has nothing to merge.
      }
      return {
        files: [...new Set([...real.files, ...virtual.files])],
        directories: [...new Set([...real.directories, ...virtual.directories])],
      };
    },
    realpath: (value) => value,
  };
}

/**
 * Open one TypeScript 7 program over the dashboard tree.
 *
 * The virtual files are visible to the compiler from the first snapshot: `include` covers the real
 * `src` and `e2e` roots, and the layered filesystem adds the planted ones on top.
 */
export function openCompilerProgram(options: OpenCompilerProgramOptions = {}): CompilerProgram {
  const root = options.root ?? dashboardRoot();
  const configPath = path.join(root, GUARD_CONFIG);
  const files = new Map<string, string>();
  for (const [fileName, text] of Object.entries(options.files ?? {})) {
    files.set(posix(fileName), text);
  }
  files.set(
    posix(configPath),
    JSON.stringify({
      compilerOptions: { ...GUARD_COMPILER_OPTIONS, ...options.compilerOptions },
      include: options.include ?? ['src', 'e2e'],
    }),
  );

  const api = new API({ cwd: root, fs: layeredFileSystem(files) });
  let snapshot = api.updateSnapshot({ openProjects: [configPath] });
  let project = snapshot.getProject(configPath) ?? snapshot.getProjects()[0];
  if (!project) {
    api.close();
    throw new Error(`the compiler opened no project for ${configPath}`);
  }
  let closed = false;

  const current = () => {
    if (closed) throw new Error('this compiler program is closed');
    return project!;
  };

  return {
    root,
    get program() {
      return current().program;
    },
    get checker() {
      return current().checker;
    },
    kinds: { is, SyntaxKind, TypeFlags, SymbolFlags, getLeadingCommentRanges },
    updateFile(fileName: string, text: string) {
      const key = posix(fileName);
      files.set(key, text);
      snapshot = api.updateSnapshot({ fileChanges: { changed: [key] } });
      project = snapshot.getProject(configPath) ?? snapshot.getProjects()[0];
      return current().program;
    },
    close() {
      if (closed) return;
      closed = true;
      api.close();
    },
  };
}

/** The AST node a symbol is declared by, following the handle TypeScript 7 hands back. */
export function declarationNode<T extends Node>(
  declaration: { resolve(): Node | undefined },
  guard: (node: Node) => node is T,
): T | undefined {
  const node = declaration.resolve();
  return node && guard(node) ? node : undefined;
}

// The types a caller reasons about travel through this module, so that no other dashboard module
// imports the unstable surface. They are re-exported rather than redeclared: a structural copy
// would drift the moment a TypeScript upgrade adds a member.
export type {
  Checker,
  Diagnostic,
  Program,
  Symbol as WireSymbol,
  Type,
} from 'typescript/unstable/sync';
export type { Expression, Identifier, Node, SourceFile, TypeNode } from 'typescript/unstable/ast';
