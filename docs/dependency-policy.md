# Dependency policy

This page states how Agents Remember declares, constrains and refreshes its dependencies. The
rule is the one the dependency audit measured the repository against: a declared constraint is a
range, and a lockfile is exact.

## A declared constraint is a range

- A Python dependency admits a line and refuses the next: a major line `>=X.Y.Z,<X+1` for an
  ordinary package, a minor line `>=0.X.Y,<0.X+1` for a `0.x` package. A four-part version such
  as `apsw>=3.53.4.0,<4` admits its project's 3.x line the same way. A build backend uses
  `>=X,<X+1`.
- An npm dependency uses a caret range: `^X.Y.Z`, where a `0.x` package's caret admits its own
  minor line (`^0.X.Y`). A type-only package may use a tilde range (`~X.Y.Z`) where the
  declaration deliberately follows one minor.
- A declared floor may name the patch the repository has proven — `ruff>=0.17.6,<0.18`,
  `react-native ^0.81.5`, `@types/react ~19.2.0`. The range, not the floor's precision, is the
  rule; a patch pin (`==`, or a bare `X.Y.Z` in npm) is not.
- A runtime names its minor line, not a patch. Python `3.14` and uv `0.13` come from
  `scripts/python-runtime-contract.env`. The Dagger module's `.python-version` names `3.14`.
  CI Node names its major line. GitHub Actions use a release tag `@vN`; an action may instead
  carry a full commit digest when the workflow needs that stronger pin, and a third-party action
  with no moving major tag uses the release tag's commit digest.
- A container base image names a tag and a digest, `repository:tag@sha256:...`; it never names
  `:latest`.

The lockfiles `mcp/uv.lock`, `dashboard/package-lock.json` and
`mcp/src/agents_remember/package_data/paseo_host/package-lock.json` hold the exact resolved
build. They are generated, never hand-edited: run `uv lock` for the Python lock and
`npm install --package-lock-only` for an npm lock after a declaration changes.

## Documented exceptions

An exact version may stand only in the entries below. Each entry names the contract that makes
the exact value necessary; a change to one of them moves every carrier in one change.

- **The Paseo host contract.** `mcp/src/agents_remember/package_data/paseo_host/contract.json`,
  `package.json` and `package-lock.json`, the plugin SDK `@getpaseo/plugin` in
  `mcp/src/agents_remember/package_data/paseo_plugin/package.json`, and the recorded
  `paseo-0-17` fixture stay on one exact host version. The Node archive URL and its SHA-256
  belong to the same contract. `python3 scripts/check-host-contract.py` checks the host
  manifest, the plugin SDK and the whole npm lock against it. The release checklist owns the
  coordinated change.
- **The Dagger engine line.** `dagger.json` names the engine `v0.21.x`, `dagger-io` is exact in
  `mcp/pyproject.toml`, and `mcp/src/agents_remember/worktrees/modules/quality/dagger_authority.py`
  plus `mcp/certification-profile-v1.json` carry the same line. The engine line moves as one
  change, not by a dependency update.
- **The Dagger Playwright image.** `.dagger/src/agents_remember_quality/main.py` names
  `mcr.microsoft.com/playwright:v<version>-noble@sha256:...` for the Playwright version the
  dashboard lock resolves, and `mcp/certification-profile-v1.json` carries the same tag and
  digest in its `imageReference`, `imageDigest` and `node-playwright-*` runtime identity. The tag
  and digest move together, and the tag follows the lock; a test reads the module's
  `PLAYWRIGHT_IMAGE`, compares its tag and digest with the profile's `imageReference`, every
  `imageDigest` and every `node-playwright-*` identity, and compares the tag with the dashboard
  lock, so a one-carrier move fails before it lands.
- **The Dagger toolchain.** `.dagger/src/agents_remember_quality/main.py` also declares
  `CODEX_VERSION`. It is an exact tool pin because the certified sandbox image and its protocol
  fixtures are measured against that release; it moves with the Dagger toolchain change owned by
  <!-- docs-check: identifier: the policy names the owning leaf of the exact Codex tool pin -->
  leaf `261125-DEP-L20` (`DEP-R19`), not by a dependency update.
- **Vendored data and parser measurements.** The `o200k_base` vocabulary SHA-256 in
  `mcp/src/agents_remember/models/tokens.py`, the kit hashes in
  `mcp/src/agents_remember/package_data/canvas/kit/manifest.json`, the language catalog lock
  `mcp/src/agents_remember/package_data/citations/language_catalog.lock.json`, and the parser
  cache keys in `mcp/src/agents_remember/memory_quality/style/citations/grammars.py` name the
  exact bytes or version the code was measured against. A test re-derives each value where a
  derivation exists.
- **The explainer browser.** `explainer_browser.PLAYWRIGHT_VERSION` is read from the generated
  `mcp/src/agents_remember/package_data/canvas/explainer-browser.lock.json`, which
  `scripts/sync-playwright-version.py` derives from the dashboard's `@playwright/test` resolution
  in `dashboard/package-lock.json`. The dashboard lock is the one source: the script's `--check`
  and the fast hook report a stale copy, and a test fails when the module, the generated file,
  the Dagger image tag or the explainer's answer drifts from the lock.
- **The formal verification toolchain manifest.**
  `mcp/src/agents_remember/package_data/verification/toolchain_manifest.json` (loaded via
  `importlib.resources`) pins exact Bend2 (`v2.0.41`) and Lean (`v4.34.0`) `linux-x64` release
  archive URLs and SHA-256 digests, plus `bend`, `base.bend`, `bendtt.lean`, `effs` tree, and
  deterministic smoke `.bendtt` digests. It intentionally carries no hardcoded compiled kernel
  binary SHA-256; explicit `agents-remember verification bootstrap` compiles `bendtt.lean`
  locally, verifies smoke pass and false-control rejection, and records the local kernel digest in
  `install-receipt.json` under `~/.cache/agents-remember/verification/`.

## Refreshing the locks

Two paths exist. Both leave the declared ranges in charge of what is admissible; neither
rewrites a declaration to a newer exact version.

1. **Renovate.** `.github/renovate.json5` configures the Python project and `uv.lock`, both npm
   locks, the GitHub Actions workflows and the Dagger Playwright image in the module and the
   certification profile. Non-major updates arrive as one grouped pull request on a weekly
   schedule. Vulnerability alerts open a pull request immediately. Lockfile maintenance
   refreshes the resolved builds. The Paseo host files take no ordinary version update — their
   exact versions move only through the coordinated release-checklist change — while their
   lockfile maintenance remains enabled.
2. **Weekly fallback workflow.** `.github/workflows/dependency-refresh.yml` is the documented
   path when the Renovate GitHub App is not installed. It runs weekly, or on demand: it upgrades
   `mcp/uv.lock` inside the declared ranges, refreshes `dashboard/package-lock.json` inside its
   ranges, scans all three locks with `osv-scanner`, and opens or updates one pull request on the
   fixed branch `dependency-refresh/weekly`. It skips its run when an open pull request already
   carries that branch, a Renovate branch, or the `dependency-refresh` or `dependencies` label.
   It does not touch the Paseo host contract, whose exact versions move only through the
   coordinated release-checklist change.

A security advisory is the exception to the weekly schedule: Renovate's vulnerability alerts act
at once. The fallback workflow reports a fixable vulnerability on its next run and opens the
refresh pull request; it does not claim to be immediate.

## Checking a change

`uv lock --check` proves that `mcp/uv.lock` is current against `mcp/pyproject.toml`. `npm ci` in
`dashboard/` proves that the dashboard lock contains the manifest. `python3
scripts/sync-playwright-version.py --check` proves that the explainer's Playwright lock is the
dashboard lock's resolution. `python3
scripts/check-host-contract.py` proves the Paseo contract. `bash .githooks/_gate.sh targeted`
runs the repository's deterministic checks. The release checklist adds the same checks to a
release.
