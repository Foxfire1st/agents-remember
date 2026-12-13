# Install for Hermes

This page adds to the common install steps what holds for Hermes only: the
[provider entry](../concepts.md#host-provider) the host needs before it starts role agents on
Hermes, and which settings Hermes needs. The program names itself Hermes Agent; this documentation
calls it Hermes. Agents Remember registers no tool server in Hermes: every seat is launched with
its own bound server.

## Install steps

These are the four install steps. [Getting started](../getting-started.md) tells them in full, and
the page [Install](README.md) names them for every harness.

1. **Install the package.** Install the published package `agents-remember-mcp` with uv.
2. **Write the settings file.** Create `~/.config/agents-remember/agents-remember-settings.json`. It
   names the workspace root, the coordination root and your code repositories.
3. **Start the dashboard.** Run `agents-remember dashboard` and open the address it prints, by
   default `http://127.0.0.1:8765/`.
4. **Start Bootstrap from the dashboard.** Choose the role Bootstrap in the role launcher. On a
   machine where the host does not run yet, the launcher installs it first and then shows its
   harness, model, effort and mode choices. Choose them and press "Start". [Role agents on this
   harness](#role-agents-on-this-harness) says what the start does with Hermes.

## Role agents on this harness

Paseo 0.17.4 ships a bundled `hermes-provider` plugin with `requiresConfiguration: true`, so
Hermes is not enabled automatically: the host runs Hermes over the Agent Client Protocol (ACP)
once the settings file, `~/.config/agents-remember/agents-remember-settings.json`, names Hermes
under `paseoRuntime.providers`. The cold launcher writes that entry itself when the `hermes`
command is installed, as part of the one host-install step before it shows the choices. A machine
whose only harness is Hermes completes the cold first start in the four install steps. The entry it
writes is:

```json
{
  "hermes": { "extends": "acp", "label": "Hermes", "command": ["hermes", "acp"] }
}
```

In the entry, `"extends": "acp"` has the host drive the harness over ACP, `label` is the name that
the host shows for it, and `command` is the program with its arguments that the host starts.

Hermes documents an extra install step for `hermes acp`, the installation of its extra `acp` with
the package `agent-client-protocol`, and the check `hermes acp --check` in
[Hermes: ACP](https://hermes-agent.nousresearch.com/docs/user-guide/features/acp/). Install that
extra before the first Bootstrap start, so the command the host starts answers.

With the entry, every role can run on Hermes. You choose it for a role with `"harness": "hermes"`
under `orchestration.roles.<role>` in the user settings file,
`~/.config/agents-remember/settings.json`. `<role>` is the id of a role, for example `worker`. The
role launcher's agent selector chooses it for the chat it starts.

No registration in Hermes is needed in any case.

## What this harness needs

Each entry says what you see without the setting, the setting with its file and key, and who makes
it. The entries were checked on Hermes v0.23.6 with Paseo 0.17.4 (the host this build installs),
unless an entry names another ground under "Checked".

The keys of Agents Remember stand in the user settings file. That file can be read-only; the
[settings reference](../reference/settings-json.md) shows the two commands that open and close it.

- **A role agent on Hermes asks before every file edit.** Under Paseo 0.17.4's bundled
  `hermes-provider` plugin, Hermes sessions map legacy ACP `default` to the edit-approval default
  `"ask"` and list the modes the provider offers (`"ask"`, `"workspace_session"`, `"session"`, and
  `"full-access"`). Agents Remember chooses a [permission mode](../concepts.md#permission-mode)
  this way: use a launcher-chosen mode first; otherwise use the mode named by an applicable host
  profile, then the mode named by an applicable settings row; if neither applies, use the
  host-advertised default when the harness's modes are known and the host advertises a default; if
  no mode applies, send no mode field. When no higher source sets a mode, the last step supplies
  the host-advertised default (`"ask"` under Paseo 0.17.4's bundled `hermes-provider`) wherever the
  modes are known. [Harnesses](../reference/harnesses.md) gives the same rule across harnesses.
  - Setting: `orchestration.roles.<role>.mode` in the user settings file. Paseo 0.17.4 ships a
    bundled `hermes-provider` plugin (`requiresConfiguration: true`, so `paseoRuntime.providers.hermes`
    is still required to enable it) that maps Hermes's legacy ACP session modes (`default`,
    `accept_edits`, `dont_ask`) to Hermes's `edit_approval_policy` modes (`"ask"`,
    `"workspace_session"`, `"session"`) and adds `"full-access"` ("Approve tool requests without
    asking.") in place of generic ACP's `featureValues.auto_accept` toggle. Set `mode` to
    `"full-access"` to auto-approve tool requests (or `"ask"` / `"workspace_session"` / `"session"`
    for edit-approval modes), and omit `orchestration.roles.<role>.featureValues.auto_accept` on
    Hermes: Paseo 0.17.4 advertises `offered: []` for Hermes models (such as
    `opencode-go:deepseek-v4.1-flash`) and refuses unknown `featureValues` overrides, while generic
    `"extends": "acp"` harnesses (such as `antigravity-acp` and `opencode`) still use
    `featureValues.auto_accept`. Agents Remember passes a named mode to the host as named.
  - Who: you state `mode` in user settings. Agents Remember sends it with the start, so the first
    turn already runs with it. A repository's settings file that states `mode` or any
    `featureValues` entry other than `service_tier` and `fast_mode` is refused.
  - Checked: the keys, mode mapping, and feature-override refusal in Agents Remember and Paseo
    0.17.4 (`builtin-plugins/hermes-provider/server/provider.ts` and `legacy-modes.ts`) with Hermes
    v0.23.6.
- **Gateway-owned MCP spawning requires a seat-neutral `hermes-gateway`.** In Hermes v0.23.6,
  `hermes acp` is a thin viewer over `~/.hermes/gateway.sock`, and the persistent user-level
  `hermes-gateway` daemon spawns each seat's `agents-remember-task` forwarder outside `hermes acp`'s
  process subtree. Launch confirmation accepts this when exactly one live attached bound server
  matches the seat's `(agentId, requestId)` and none of its recorded ancestors carries another
  seat's `PASEO_AGENT_ID`, recording `ancestryChecked: false` and
  `ancestrySkippedReason: "external-mcp-spawner"` in the launch receipt. Hermes v0.23.6 also
  disconnects its short-lived discovery forwarder when `session.create` finishes tool discovery and
  reconnects on the first turn, leaving the seat's detached seat server (`serve.py`) live outside
  `hermes acp`'s subtree; on seat creation, when no attached server is present, launch confirmation
  settles on that exact-1 live detached seat server after a 1.0-second settle window (applying the
  same foreign-ancestor check) and records `ancestryChecked: false` with
  `ancestrySkippedReason: "external-mcp-spawner-detached-seat"`. Under `systemd --user` supervision
  (where `systemd --user` holds permitted capabilities such as `CAP_WAKE_ALARM` that deny same-UID
  reads of `/proc/<pid>/environ` with `EACCES`), external-spawner confirmation skips
  capability-protected same-UID ancestors whose permitted capabilities exceed the reader's
  effective capabilities and discloses them via `bindingConfirmation.skippedAncestors`
  (`[{"pid": <pid>, "reason": "capability-protected"}]`), while all other unreadable same-UID
  ancestors still fail closed with `unreadable-binding`. If no gateway is running on
  a non-systemd host, Hermes's unmanaged auto-spawn inherits the launching seat's `PASEO_AGENT_ID`,
  which causes subsequent seats to fail launch confirmation with `foreign-binding`.
  - Setting: run `hermes-gateway` as a seat-neutral pre-started or supervised daemon outside any
    Paseo seat — for example via `systemd --user` (`hermes-gateway.service`), `launchd`, or an
    explicit `hermes gateway start` in a plain user shell that carries no `PASEO_AGENT_ID`.
  - Who: you. If a gateway was accidentally auto-spawned inside a Paseo seat, restart it outside
    Paseo and start the role again.
  - Checked: live Hermes v0.23.6 (`hermes-gateway` under `systemd --user` carries zero `PASEO_*`
    variables; unmanaged `spawn_unmanaged_gateway` inherits `os.environ`) and Agents Remember launch
    confirmation tests.
- **Hermes updates can change ACP transport and MCP spawning without notice.** Upgrading Hermes in
  place can alter how `hermes acp` connects to `hermes-gateway` or prefixes MCP tool names.
  - Setting: pin your Hermes version rather than auto-updating during active runs, and smoke-test a
    role start after upgrading.
  - Who: you.
  - Checked: Hermes v0.21.7 → v0.23.6 transition.
- **Long MCP tool names are hash-shortened to 64 characters in Hermes v0.23.6.** Hermes renames
  editor-injected servers to `editor_agents_remember_task_<8hex>`, producing the 43-character prefix
  `mcp__editor_agents_remember_task_<8hex>__`. Core coordination tools (`role_message`, `role_start`,
  `task_doc`, `server_info`) stay at or below 64 characters unclamped. Tools longer than 21
  characters (12 tools across all role allowlists, including `worktree_closeout_preview` and
  `worktree_closeout_apply`) clamp to 12 visible characters plus `_<8hex>` (for example
  `...__worktree_clo_<8hex>`). Dispatch is unaffected because Hermes maps each shortened name back
  to the original tool, and both closeout tools keep distinct leading descriptions
  (`Read-only preview` vs `Apply an approved`).
  - Setting: none.
  - Who: Agents Remember keeps `agents-remember-task` stable and verifies clamped tool descriptions
    in tests.
  - Checked: Hermes v0.23.6 `gateway/session_local_mcp.py` and Agents Remember unit tests.
- **Session-local MCP tool timeout vs Hermes config timeout.** Hermes v0.23.6's
  `gateway/session_local_mcp.py` constructs editor-injected MCP sessions with a `tool_timeout=30`
  default rather than reading `~/.hermes/config.yaml`'s `timeouts.mcp.tool_call` (`300s` default)
  unless Hermes updates that wiring; long-running tool calls (such as `worktree_sync` or
  `worktree_closeout_apply`) can time out at the client while continuing on the seat server.
  - Setting: none in Agents Remember; check the tool-log row or `worktree_status` if a long call
    times out on the Hermes side.
  - Who: you / upstream Hermes.
  - Checked: Hermes v0.23.6 `gateway/session_local_mcp.py` source inspection.
- **Every inline script asks for approval.** This holds for `python3 -c`, for `node -e`, and for a
  script or a shell passed as a heredoc. The check is Hermes' own.
  - Setting: `command_allowlist` in `~/.hermes/config.yaml`, with the three entries shown below.
    Hermes reads the list when its process starts, so the list holds for agents started after the
    change.
  - Who: you. Agents Remember does not change the files of Hermes.
  - Checked: the three entry names, in the source of Hermes v0.21.7. The effect of the third
    entry was not tested.

  ```yaml
  command_allowlist:
    - script execution via -e/-c flag
    - script execution via heredoc
    - shell execution via heredoc
  ```

- **An approval that nobody answers is denied after five minutes.** The agent goes on without the
  command.
  - Setting: `approvals.timeout` in `~/.hermes/config.yaml`, in seconds. The default is 300.
  - Who: you.
  - Checked: the key and its default, in the source of Hermes v0.21.7. No approval was left
    unanswered for it.
- **After such a denial, the host can still show the prompt on the idle agent.** Hermes stops
  waiting without telling the host, and the host keeps a prompt until you answer it or until a
  turn of the agent ends without completing. A message to that agent is held while the prompt is
  open.
  - Setting: none. Deny the prompt in the agent's chat. Agents Remember then delivers the held
    message.
  - Who: you.
  - Checked: in the source of Hermes v0.21.7 and of the host this build installs; the hold,
    in the code of Agents Remember. No approval was left unanswered for it.
- **A reason you give when you deny a permission prompt does not reach the agent.** Hermes tells
  the agent only that the client denied the edit.
  - Setting: none. Deny the prompt, then send the reason to the agent as a message.
  - Who: you.
  - Checked: the fixed text of the denial, in the source of Hermes v0.21.7. No denial was
    made for it.
- **A message to a Hermes agent in the middle of a turn reaches the agent only when the turn
  ends.** The host cannot hand a message into a running turn of a harness that it drives over ACP,
  so the answer of `role_message` says `held`, with the reason `recipient-in-turn`
  ([Holds and refusals](../reference/mcp-tools.md#holds-and-refusals)).
  - Setting: none. Agents Remember holds the message and delivers it when the turn ends. Nothing
    has to be sent again.
  - Who: Agents Remember.
  - Checked: the hold and the answer, in the code of Agents Remember. No message was sent for it.
- **A role's model, effort or speed setting is refused.** The refusals are `model_not_offered`,
  `effort_not_offered` and `service_tier_not_offered`. Hermes names a model as
  `<its provider>:<model>`; a ChatGPT sign-in, for example, is the provider `openai-codex`. Through
  the host, Hermes offers no effort and no speed choice per agent.
  - Setting: `orchestration.roles.<role>.model` in the user settings file, written as the role
    launcher of the [dashboard](../dashboard.md) lists the model. State no `effort` and no
    `serviceTier` for a role that runs on Hermes. Hermes takes its effort from
    `agent.reasoning_effort` in `~/.hermes/config.yaml`, not from a role.
  - Who: you.
  - Checked: the refusals, in the code of Agents Remember; the model names and the missing
    choices, in the list that the host gives for Hermes v0.23.6 with Paseo 0.17.4. No refused start was run.
- **An agent that waits for its [helpers](../concepts.md#helper), the agents that it started in
  the background, stays idle after they have finished.** Hermes does not wake an agent whose turn
  has ended.
  - Setting: none. Shared role instructions tell every role agent to end waits with
    `WAITING FOR SUBAGENTS:` or `WAITING FOR BACKGROUND:`, and for an ACP harness Agents Remember
    also adds a note in the first message reminding the agent to end a helper wait with
    `WAITING FOR SUBAGENTS:` and a progress report. Three minutes after such a turn end, the
    [plug-in](../concepts.md#plug-in) that Agents Remember installs in the host sends the agent a
    message that asks for the helpers' progress.
  - Who: Agents Remember.
  - Checked: the instruction and the plug-in's question, in the code of Agents Remember. The
    behaviour of Hermes was not reproduced.
- **A role agent on Hermes can leave one browser helper behind for each browser session it opened.**
  A session starts the helper `browser_harness.daemon`, which has no timer of its own. A normal end
  of the Hermes process stops the session and that helper; a process that is killed or crashes
  leaves one helper for each session it had open, and the orphan reaper does not reach it, because
  that reaper scans only the `agent-browser-<session>` folders.
  - Setting: none acts on that helper. `browser.inactivity_timeout` in `~/.hermes/config.yaml` (120
    seconds as shipped; `BROWSER_INACTIVITY_TIMEOUT` is its legacy environment fallback) closes an
    idle session that a living process still holds. `AGENT_BROWSER_IDLE_TIMEOUT_MS` sets the timer of
    the other daemon, `agent-browser`.
  - Who: you.
  - Checked: the helper and its missing timer, the normal-exit stop of the sessions and the harness
    daemons, the reaper's folder pattern and the two settings, in the source of Hermes at the
    installed version (commit `6e7b83a2`).
- **Temporary files appear under `~/.hermes/cache/scratch`.** That folder is Hermes' default.
  - Setting: none. A role agent's instructions name the scratch folder of its task.
  - Who: nobody sets anything. Hermes chooses that folder; Agents Remember only names the role
    agent's own scratch folder.
  - Checked: the default folder, in the source of Hermes v0.21.7.
- **A role agent lists the tools of Agents Remember once, under its bound server
  `agents-remember-task`.** The host hands the seat that one server. A registration of an older
  installation is not needed; when the start finds that a seat may also load an AR server from the
  harness configuration, it warns that the registration should be removed.
  - Setting: none. A role agent's instructions name the tool server `agents-remember-task` for
    every tool call.
  - Who: Agents Remember.
  - Checked: in the code of Agents Remember. No role agent was started on Hermes for it.
- **In Hermes, `write_file` refuses to overwrite a file that the agent has not read from its first
  line to its last.** One read returns at most 2,000 lines and about 100,000 characters. The
  refusal names a "partial view".
  - Setting: none. The agent reads the remaining pages, or makes the change with `patch` of
    Hermes, as the refusal says.
  - Who: nobody sets anything.
  - Checked: the refusal and what counts as a partial read, in the source of Hermes v0.21.7.
    No file was written for it.

## Related pages

- [Install](README.md): the common steps and the other harnesses.
- [Getting started](../getting-started.md): the install steps in full.
- [The host](../host.md): the block `paseoRuntime` and what the host itself needs.
- [Roles and role agents](../roles.md): how role agents start and exchange messages.
