// The alias that kept the TypeScript 6 compiler API alive is retired, and this file is what stops it
// creeping back.
//
// WHY A TEST AS WELL AS THE LINT RULE. `dashboard/.oxlintrc.json` refuses the specifier, but lint
// runs on a different rail: `npm test` alone would not notice a re-added dependency, and a file
// outside lint's include patterns would not notice either. The two checks cover the ways it can
// come back — a manifest entry (which would make the alias installable again) and an import (which
// would make it loadable again).
//
// It also pins the port's one seam. TypeScript 7's programmatic surface is marked unstable, so
// exactly one module may reach for it: `src/test/compilerProgram.ts`. A second importer is how a
// future upgrade turns into a three-file archaeology exercise, so it fails here instead.
//
// The scan covers the source roots and the dashboard's own root config files (`vite.config.ts`,
// `vitest.config.ts`, and any other root script), because a config is loaded by the tooling exactly
// like a module and is where an unstable import would otherwise hide from both this test and the
// lint rule.

import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const ALIAS = 'typescript-compiler-api';
const UNSTABLE = 'typescript/unstable/';
const SEAM = 'src/test/compilerProgram.ts';
const SCANNED_ROOTS = ['src', 'e2e', 'scripts'];
const SCRIPT = /\.(?:tsx?|mjs|cjs|js)$/;

/** Every TypeScript or script file under one scanned root, POSIX-relative to the dashboard. */
function scannedSources(): { relative: string; text: string }[] {
  const walk = (directory: string): string[] => {
    let entries;
    try {
      entries = readdirSync(directory, { withFileTypes: true });
    } catch {
      return [];
    }
    return entries.flatMap((entry) => {
      if (entry.name === 'node_modules' || entry.name === 'dist') return [];
      const full = path.join(directory, entry.name);
      if (entry.isDirectory()) return walk(full);
      return SCRIPT.test(entry.name) && !entry.name.endsWith('.d.ts') ? [full] : [];
    });
  };
  const rootScripts = readdirSync(ROOT, { withFileTypes: true })
    .filter((entry) => entry.isFile() && SCRIPT.test(entry.name))
    .map((entry) => path.join(ROOT, entry.name));
  return [...SCANNED_ROOTS.flatMap((root) => walk(path.join(ROOT, root))), ...rootScripts].map(
    (full) => ({
      relative: path.relative(ROOT, full).split(path.sep).join('/'),
      text: readFileSync(full, 'utf8'),
    }),
  );
}

/** Files that import `specifier` by name — the specifier must be the whole quoted module name. */
function importersOf(specifier: string): string[] {
  const quoted = specifier.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const pattern = new RegExp(`(?:\\bfrom|\\bimport|\\brequire)\\s*\\(?\\s*['"]${quoted}['"]`);
  return scannedSources()
    .filter(({ text }) => pattern.test(text))
    .map(({ relative }) => relative)
    .sort();
}

/** Files that import anything under `prefix` — used for the unstable surface. */
function importersUnder(prefix: string): string[] {
  const quoted = prefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const pattern = new RegExp(`(?:\\bfrom|\\bimport|\\brequire)\\s*\\(?\\s*['"]${quoted}[^'"]*['"]`);
  return scannedSources()
    .filter(({ text }) => pattern.test(text))
    .map(({ relative }) => relative)
    .sort();
}

describe('the TypeScript 6 compiler-API alias stays retired', () => {
  it('is absent from package.json and the lock', () => {
    expect(readFileSync(path.join(ROOT, 'package.json'), 'utf8')).not.toContain(ALIAS);
    expect(readFileSync(path.join(ROOT, 'package-lock.json'), 'utf8')).not.toContain(ALIAS);
  });

  it('is imported by no dashboard source', () => {
    expect(importersOf(ALIAS)).toEqual([]);
  });
});

describe('the unstable compiler surface has exactly one seam', () => {
  it('is reached only from the seam module', () => {
    expect(importersUnder(UNSTABLE)).toEqual([SEAM]);
  });
});
