# Install for Pi

This page adds to the common install steps what holds for Pi only: which role agents the host
starts on Pi, and which settings Pi needs. Agents Remember registers no tool server in Pi: every
seat is launched with its own bound server.

## Install steps

These are the four install steps. [Getting started](../getting-started.md) tells them in full, and
the page [Install](README.md) names them for every harness.

1. **Install the package.** Install the published package `agents-remember-mcp` with uv.
2. **Write the settings file.** Create `~/.config/agents-remember/agents-remember-settings.json`. It
   names the workspace root, the coordination root and your code repositories.
3. **Start the dashboard.** Run `agents-remember dashboard` and open the address it prints, by
   default `http://127.0.0.1:8765/`.
4. **Start Bootstrap from the dashboard.** Choose the role Bootstrap in the role launcher. On a
   machine where the host does not run yet, the launcher installs and starts it first and then
   shows its harness, model, effort and mode choices. Choose them and press "Start".
   [Role agents on this harness](#role-agents-on-this-harness) says what the start does with Pi.

## Role agents on this harness

The host has a built-in [host provider](../concepts.md#host-provider) for Pi; its id is `pi`. By
the code of Agents Remember, every role can run on Pi. You choose it for a role with
`"harness": "pi"` under `orchestration.roles.<role>` in the user settings file,
`~/.config/agents-remember/settings.json`. `<role>` is the id of a role, for example `worker`. The
role launcher's agent selector chooses it for the chat it starts. The host offers no
[permission mode](../concepts.md#permission-mode) for Pi, so Agents Remember sends none.

What this section says of role agents on Pi follows from the code of Agents Remember and of the
host; it was not tried with a role agent on Pi.

On a machine where the host does not run yet, choosing Bootstrap in the role launcher installs and
starts the host first and waits for its catalog (or refuses if the catalog does not answer). Once
the host answers, the launcher lists Pi and its models so the first Bootstrap start uses the
harness and model you choose.

## What this harness needs

Each entry says what you see without the setting, the setting with its file and key or its
command, and who makes it. The entries were checked on Pi 1.3.0, in the documentation that Pi
installs, with the host this build installs, unless an entry names another ground under
"Checked".

- **Any `pi` command run inside a trusted project installs that project's Pi packages into
  `<project>/.pi/npm`.** This holds for `pi --help` too. A project is trusted once you allow it at
  Pi's prompt or with `/trust`, or for one run with `--approve`. Pi applies a trust decision to the
  folders below the trusted one and installs the packages that a project's `.pi/settings.json`
  names.
  - Setting: run `pi` from a folder outside every trusted project, or with `--no-approve`.
  - Who: you, and every agent that calls `pi`. Agents Remember puts no `.pi` folder into a
    repository.
- **A role agent lists the tools of Agents Remember once, under its bound server
  `agents-remember-task`.** The host hands the seat that one server. A registration of an older
  installation is not needed; when the start finds that a seat may also load an AR server from the
  harness configuration, it warns that the registration should be removed.
  - Setting: none. A role agent's instructions name the tool server `agents-remember-task` for
    every tool call.
  - Who: Agents Remember.
  - Checked: in the code of Agents Remember. No role agent was started on Pi for it.

## Related pages

- [Install](README.md): the common steps and the other harnesses.
- [Getting started](../getting-started.md): the install steps in full.
- [The host](../host.md): what the host itself needs.
- [Roles and role agents](../roles.md): how role agents start and exchange messages.
