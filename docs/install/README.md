# Install

Agents Remember is installed in the same four steps for every harness. This page names the steps
and links the page of each harness. [Getting started](../getting-started.md) tells the steps in
full.

Agents Remember registers no tool server in a harness. Every interactive role seat, the Bootstrap
included, starts with its own bound `agents-remember-task` server, which serves exactly that role's
tools.

## Platforms

The package declares Linux and macOS as its platforms, and it requires Python 3.14
(`>=3.14,<3.15`). Windows is supported through WSL, which counts as Linux.

The host, which runs the role agents, supports Linux x86_64 only. On another platform, choosing
Bootstrap in the role launcher in step 4 refuses at its host provisioning stage (before "Start"
can launch a seat), and no role agent starts. [Platforms without a host](../host.md#platforms-without-a-host)
tells what the host stage does there.

## The explainer's browser

The review page's explainer publishes a page only after a browser has loaded it, and no step here
installs that browser. At the first explanation that publishes a page, the product fetches
Playwright and its Chromium into its own folder under the user's data home, with the Node it
installs for the host: no Node, no Playwright and no browser command is yours to install. That one
fetch needs access to the npm registry and to Playwright's download host; later explanations fetch
nothing. A fetch that fails says on the review page — the Explanation tab, its "No explanation yet"
block or the line above an earlier page — what is missing and the command that gets it,
`agents-remember explainer-browser --fetch`; the chat may say it as well. This path is measured on Ubuntu 26.04; macOS is
not measured for it. [What the explainer needs](../guides/review-page-and-explainer.md#what-the-explainer-needs-before-it-can-publish)
tells it in full.

## Install steps

1. **Install the package.** Install the published package `agents-remember-mcp` with uv.
   [Getting started](../getting-started.md#1-install-the-package) also tells how to build and
   install the package from a checkout of the repository.
2. **Write the settings file.** Create `~/.config/agents-remember/agents-remember-settings.json`.
   It names the workspace root, the coordination root and your code repositories.
3. **Start the dashboard.** Run `agents-remember dashboard` and open the address it prints, by
   default `http://127.0.0.1:8765/`.
4. **Start Bootstrap from the dashboard.** On the tab "Chats", choose the role Bootstrap in the
   role launcher. On a machine where the host does not run yet, that launcher view creates the
   coordination root, installs and starts the host, and waits for its catalog before showing the
   host's harness, model, effort and mode choices. Choose them and press "Start" to start one role
   agent in the role Bootstrap. Continue the setup in that agent's chat below the launcher.

A machine where the host does not run yet needs no separate step: choosing Bootstrap in the role
launcher provisions and starts the host before you press "Start", then lists the host's harnesses,
models, efforts and modes (or refuses if the host catalog does not answer) so the first start uses
the choices you select.

## Choose your harness

Each page shows which harness id the role settings take, what AR's own seats need on that harness,
and what the harness itself needs.

- [Install for Claude Code](claude-code.md)
- [Install for Codex](codex.md)
- [Install for Hermes](hermes.md)
- [Install for Pi](pi.md)

The page of a harness names its harness id, the value that the key `harness` of the role settings
takes: `claude` for Claude Code, `codex` for Codex, `hermes` for Hermes with its provider entry,
and `pi` for Pi. `agents-remember paseo status --config <settings file>` shows under `providers`
which of them the host can run.

[Harnesses and role settings](../reference/harnesses.md) lists what every harness needs in one
place and describes the settings of a role. [The host](../host.md) describes the host itself.
