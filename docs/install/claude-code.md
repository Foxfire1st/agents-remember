# Install for Claude Code

This page adds to the common install steps what holds for Claude Code only: which role agents the
host starts on Claude Code, and which settings Claude Code needs. Agents Remember registers no
tool server in Claude Code: every seat is launched with its own bound server.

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
   does with Claude Code.

## Role agents on this harness

The host has a built-in [host provider](../concepts.md#host-provider) for Claude Code; its id is
`claude`. Every role can run on Claude Code. You choose it for a role with `"harness": "claude"`
under `orchestration.roles.<role>` in the user settings file,
`~/.config/agents-remember/settings.json`. `<role>` is the id of a role, for example `worker`;
[The keys of a role row](../reference/harnesses.md#the-keys-of-a-role-row) lists the ids. The role
launcher's agent selector chooses it for the chat it starts.

Agents Remember asks for no minimum version of Claude Code. The host offers some models of its
list only when Claude Code has at least the version that the list names for the model. A role
with a model that the host does not offer is refused with `model_not_offered` (see
[What this harness needs](#what-this-harness-needs)).

A machine where the host does not run yet lists no harness. The first Bootstrap start then takes
the host's default harness and model; once the host runs, the launcher lists Claude Code and its
models.

## What this harness needs

Each entry says what you see without the setting, the setting with its file and key, and who makes
it. The entries were checked on Claude Code 2.1.321 with the host this build installs, unless an
entry names another ground under "Checked".

The keys of Agents Remember stand in the user settings file. That file can be read-only; the
[settings reference](../reference/settings-json.md) shows the two commands that open and close it.

- **A role agent reviews its tool calls itself in the mode the host starts it in.** Without a
  [permission mode](../concepts.md#permission-mode) in the user settings file, the agent starts in
  the default mode that the host names for Claude Code, `auto`. That mode is the host's classifier
  review: it decides each call itself instead of asking you first. Only the tool `server_info` of
  the tool server is approved beforehand.
  - Setting: `orchestration.roles.<role>.mode` in the user settings file, for example `"auto"`. The
    host offers `plan`, `default`, `acceptEdits`, `auto` and `bypassPermissions` for Claude Code.
  - Who: you state the permission mode. Agents Remember sends it with the start, and the role
    launcher's "Role mode override" chooses one for the chat it starts. A repository's settings
    file that states one is refused, and no `role_start` call accepts one.
  - Checked: the start mode and the key, in the code of Agents Remember; the permission modes and
    their labels, in the source of the host this build installs. The prompt itself was not
    reproduced.
- **A long-running role agent compacts its conversation earlier or later than you want.** To
  compact, Claude Code continues the conversation from a summary of it. It compacts when the
  conversation reaches a size in tokens: the smaller of the setting below and the model's largest
  context window.
  - Setting: `modelSettings.<model>.autoCompactWindow` in `~/.claude/settings.json`: a number of
    tokens from 100000 to 1000000, or `"auto"`.
  - Who: you. Agents Remember does not write the settings of Claude Code.
  - Checked: the key, its range and the threshold, in the settings schema and the texts that
    Claude Code 2.1.321 carries.
- **A role agent lists the tools of Agents Remember once, under the name of its bound tool server,
  `agents-remember-task`.** Agents Remember hands the host one denied-tool rule for that agent,
  `mcp__agents-remember`, so a user registration of an older installation would not load a second
  copy.
  - Setting: none. At each start, Agents Remember hands the host the rule together with the rules
    that the entry `claude` of the host's configuration `config.json`, in the
    [host's home](../host.md#where-it-lives-on-disk), already denies.
  - Who: Agents Remember.
- **A role's model is refused with `model_not_offered`.** Agents Remember refuses a model that the
  host's list for Claude Code does not hold. The host offers the models of its own list and the
  models that `~/.claude/settings.json` names, for example under `model`.
  - Setting: `orchestration.roles.<role>.model` in the user settings file, with a model that the
    role launcher of the [dashboard](../dashboard.md) lists. The version of the host comes with the
    build of Agents Remember; you do not choose it.
  - Who: you.
  - Checked: the refusal, in the code of Agents Remember; the two sources of the list, in the
    source of the host this build installs. No refused start was run.
- **A role agent reports that a tool call was declined although nobody declined it.** A message
  that reaches an agent on Claude Code while a call runs can stop that call. Claude Code then gives
  the agent, as the result of the call, the words "The user doesn't want to proceed with this tool
  use." Claude Code 2.1.321 adds that the call was stopped while it ran, that it may have run in
  part or in full, and that no permission prompt was involved.
  - Setting: none. Advice: check the effect of the call before the call is repeated.
  - Who: nobody sets anything. Agents Remember ships no instruction for it.
  - Checked: on a sandbox with Claude Code 2.1.321. The message `/compact`, sent into a turn in
    which a shell call ran, stopped the call within four seconds, and the agent quoted these words
    as the result. A call of a tool server and a message of another agent were not tried.

## Related pages

- [Install](README.md): the common steps and the other harnesses.
- [Getting started](../getting-started.md): the install steps in full.
- [The host](../host.md): what the host itself needs.
- [Roles and role agents](../roles.md): how role agents start and exchange messages.
