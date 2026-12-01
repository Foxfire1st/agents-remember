# Install for Codex

This page adds to the common install steps what holds for Codex only: which role agents the host
starts on Codex, and which settings Codex needs. Agents Remember registers no tool server in Codex:
every seat is launched with its own bound server.

## Install steps

These are the four install steps. [Getting started](../getting-started.md) tells them in full, and
the page [Install](README.md) names them for every harness.

1. **Install the package.** Install the published package `agents-remember-mcp` with uv.
2. **Write the settings file.** Create `~/.config/agents-remember/agents-remember-settings.json`. It
   names the workspace root, the coordination root and your code repositories.
3. **Start the dashboard.** Run `agents-remember dashboard` and open the address it prints, by
   default `http://127.0.0.1:8765/`.
4. **Start Bootstrap from the dashboard.** Choose the role Bootstrap in the role launcher and
   press "Start". [Role agents on this harness](#role-agents-on-this-harness) says what the start
   does with Codex.

## Role agents on this harness

The host has a built-in [host provider](../concepts.md#host-provider) for Codex; its id is
`codex`. Every role can run on Codex. You choose it for a role with `"harness": "codex"` under
`orchestration.roles.<role>` in the user settings file, `~/.config/agents-remember/settings.json`.
`<role>` is the id of a role, for example `worker`;
[The keys of a role row](../reference/harnesses.md#the-keys-of-a-role-row) lists the ids. The role
launcher's agent selector chooses it for the chat it starts.

A machine where the host does not run yet lists no harness. The first Bootstrap start then takes
the host's default harness and model; once the host runs, the launcher lists Codex and its models.

Codex connects each [helper](../concepts.md#helper) of a role agent to the role agent's tool
server for itself: it starts the command of `agents-remember-task` once for the chat of the role
agent and once for each helper. Each start is a [forwarder](../concepts.md#forwarder), and all
of them join the one [seat server](../concepts.md#seat-server) of the role agent. The role agent
and its helpers share that server, so a long call of one of them slows the calls of the others.

## What this harness needs

Each entry says what you see without the setting, the setting with its file and key, and who makes
it. The entries were checked on Codex 0.166.0 and 0.160.0 with the host this build installs,
unless an entry names another ground under "Checked".

The keys of Agents Remember stand in two files. The user settings file is
`~/.config/agents-remember/settings.json`. That file can be read-only; the [settings
reference](../reference/settings-json.md) shows the two commands that open and close it. The
settings file is `~/.config/agents-remember/agents-remember-settings.json`.

- **A new Codex role seat starts with its role's allowlist on its own `agents-remember-task`
  server approved.** The bound `agents-remember-task` server advertises only that role's canonical
  allowlist (`ROLE_TOOL_ALLOWLISTS[role]`), and Codex's startup grant preapproves that exact ordered
  list. Resumed or reloaded seats keep their startup grant, and tools added by later builds require
  replacing the seat.
  - Checked in the Paseo 0.16.2 source for which grant the host restores on resume or reload.
    In one sandbox startup in `auto-review`, the Codex seat completed a `task_doc` write through
    its own task server, and `paseo permit ls` returned no pending permissions.
- **The seat's approval mode governs shell commands and other tool servers.** Without a mode in the
  user settings file, the agent starts in the default mode that the
  host names for Codex, `auto-review`. Agents Remember picks no mode of its own.
  - Setting: `orchestration.roles.<role>.mode` in the user settings file, for example
    `"auto-review"`. The host offers `auto`, `auto-review` and `full-access` for Codex. In the mode
    `auto-review` the host gives Codex the approval policy `on-request` and names its automatic
    reviewer; an approval that the review does not settle still reaches you as a prompt in the
    agent's chat. In `auto` the host starts Codex with the policy `on-request` too and keeps a
    prompt open until you answer it.
  - Who: you state the mode. Agents Remember sends it with the start, and the role launcher's
    "Role mode override" chooses one for the chat it starts, with the source "start call". You
    change the mode of a running agent in its chat.
  - Checked in source: the launch's mode and settings key in Agents Remember, and the modes,
    policies and reviewers in the installed host.
- **Agents Remember tool calls in Codex role seats use Codex's 300-second default.** Paseo 0.16.2
  passes the seat's standard I/O or HTTP connection settings without a per-server timeout.
  Codex rejects a table containing only `tool_timeout_sec` in `config.toml` because a server
  definition requires a `command` or a `url`.
  - **Checked in source.** The Paseo 0.16.2 MCP protocol schema and Codex adapter's
    `toCodexMcpConfig` omit the timeout on both transports. Codex 0.170.0 validates the
    transport in its [MCP configuration parser](https://github.com/openai/codex/blob/29eb79e9866b3262a777fdf8195c1b9e63684c91/codex-rs/config/src/mcp_types.rs#L519-L574).
  - A standard I/O role-seat measurement reached the default when a large `knowledge_write` preview
    ran for more than 300 seconds. The call timed out in the agent's turn, and the server answered
    later. The measurement used a user table named `agents-remember`, while the host supplied the
    seat's `agents-remember-task` definition.
  - The agent's sandbox can write to the code repository's object store only when that store is
    inside a writable folder. A command that needs to write outside those folders must run outside
    the agent's sandbox.
- **A Codex agent that the host starts uses another sign-in or another session store than your own
  Codex.** Codex finds both through the variables `CODEX_HOME` and `CODEX_SQLITE_HOME`. A running
  host gives its agents the values of the shell or the program that started it, so the same agent
  can lose its sessions after a restart of the host from a shell with other values; see
  [When a restart is owed](../host.md#when-a-restart-is-owed).
  - Setting: `paseoRuntime.providers.codex.env` in the settings file, with the variables
    `CODEX_HOME` and `CODEX_SQLITE_HOME`. The key `codex` stands under `paseoRuntime.providers`,
    for example `{"codex": {"env": {"CODEX_HOME": "/home/<you>/codex"}}}`; the
    [settings reference](../reference/settings-json.md#paseoruntime) shows the whole value.
  - Who: you write the entry. Agents Remember hands it to the host unchanged.
    `agents-remember paseo status --config <settings file>` names under `inheritedHarnessHomes` a
    variable that the running host took from the shell that started it and that no entry states.
    `agents-remember paseo provision` refuses a restart that would change such a value, with
    `harness-home-would-change`.
  - Checked: the entry, the report and the refusal, in the code of Agents Remember. No host was
    restarted for it.
- **A role agent lists the tools of Agents Remember once, under its bound server
  `agents-remember-task`.** The host hands the seat that one server. A registration of an older
  installation is not needed; when the start finds that a seat may also load an AR server from the
  harness configuration, it warns that the registration should be removed.
  - Setting: none. A role agent's instructions name the tool server `agents-remember-task` for
    every tool call.
  - Who: Agents Remember.
  - Checked: in the code of Agents Remember. No role agent was started on Codex for it.
- **A reason you give when you deny a permission prompt does not reach the agent.** The host hands
  Codex only the decision.
  - Setting: none. Deny the prompt, then send the reason to the agent as a message.
  - Who: you.
  - Checked: in the source of the host this build installs. No prompt was denied for it.

## Related pages

- [Install](README.md): the common steps and the other harnesses.
- [Getting started](../getting-started.md): the install steps in full.
- [The host](../host.md): what the host itself needs.
- [Roles and role agents](../roles.md): how role agents start and exchange messages.
