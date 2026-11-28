# Dependency policy

This page states how Agents Remember declares, constrains and refreshes its dependencies. The
rule is the one the dependency audit measured the repository against: a declared constraint is a
range, and a lockfile is exact.

## A declared constraint is a range

- A Python dependency names its admitted line: `>=X.Y,<X+1`. A `0.x` package uses
  `>=0.X,<0.X+1`. A build backend uses `>=X,<X+1`.
- An npm dependency uses `^X.Y.0`. A `0.x` package uses `^0.X.0`.
- A runtime names its minor line, not a patch. Python `3.14` and uv `0.13` come from
  `scripts/python-runtime-contract.env`. The Dagger module's `.python-version` names `3.14`.
  CI Node names its major line. GitHub Actions use a release tag `@vN`; an action may instead
  carry a full commit digest when the workflow needs that stronger pin.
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
  `paseo-0-16` fixture stay on one exact host version. The Node archive URL and its SHA-256
  belong to the same contract. `python3 scripts/check-host-contract.py` checks the host
  manifest, the plugin SDK and the whole npm lock against it. The release checklist owns the
  coordinated change.
- **The Dagger engine line.** `dagger.json` names the engine `v0.21.x`, `dagger-io` is exact in
  `mcp/pyproject.toml`, and `mcp/src/agents_remember/worktrees/modules/quality/dagger_authority.py`
  plus `mcp/certification-profile-v1.json` carry the same line. The engine line moves as one
  change, not by a dependency update.
- **The Dagger Playwright image.** `.dagger/src/agents_remember_quality/main.py` names
  `mcr.microsoft.com/playwright:v1.60.0-noble@sha256:...`, and
  `mcp/certification-profile-v1.json` carries the same tag and digest. The tag and digest
  move together.
- **Vendored data and parser measurements.** The `o200k_base` vocabulary SHA-256 in
  `mcp/src/agents_remember/models/tokens.py`, the kit hashes in
  `mcp/src/agents_remember/package_data/canvas/kit/manifest.json`, the language catalog lock
  `mcp/src/agents_remember/package_data/citations/language_catalog.lock.json`, and the parser
  cache keys in `mcp/src/agents_remember/memory_quality/style/citations/grammars.py` name the
  exact bytes or version the code was measured against. A test re-derives each value where a
  derivation exists.
- **The explainer browser.** `PLAYWRIGHT_VERSION` in
  `mcp/src/agents_remember/canvas/explainer_browser.py` stays in lockstep with the dashboard's
  `@playwright/test` dependency.

## Refreshing the locks

Two paths exist. Both leave the declared ranges in charge of what is admissible; neither
rewrites a declaration to a newer exact version.

1. **Renovate.** `.github/renovate.json5` configures the Python project and `uv.lock`, both npm
   locks, the GitHub Actions workflows and the Dagger Playwright image. Non-major updates arrive
   as one grouped pull request on a weekly schedule. Vulnerability alerts open a pull request
   immediately. Lockfile maintenance refreshes the resolved builds.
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
scripts/check-host-contract.py` proves the Paseo contract. `bash .githooks/_gate.sh targeted`
runs the repository's deterministic checks. The release checklist adds the same checks to a
release.
