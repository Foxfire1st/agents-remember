# Runtime Layout

This page lists what an installation of Agents Remember puts on disk: the folders of the
coordination root, what an install does for the host, where role agents get their scratch folders,
and the files outside the coordination root.

Two actions create these folders. The first Bootstrap start creates the coordination root when it
does not hold the folders `<coordination-root>/docs` and `<coordination-root>/tasks` yet. The tool
`runtime_install` creates what is missing and renews the copied files on every call.

## The coordination root

A first install creates this tree:

```text
<coordination-root>/
  docs/
    tool-details.md
  logs/
    mcp/
  memory-repos/
  notes/
  tasks/
  temp/
  worktrees/
```

| Folder | What it holds | Who writes it |
| --- | --- | --- |
| `<coordination-root>/docs/` | `tool-details.md`, the long descriptions that the short tool descriptions refer to | every install renews the file and removes every other file from the folder |
| `<coordination-root>/memory-repos/` | the memory repositories, one folder `ar-<id>` for each code repository | the install creates the folder; the tool `memory_init` creates a repository |
| `<coordination-root>/tasks/` | the task documents | the task-document tools |
| `<coordination-root>/worktrees/` | the enclosures, one for each task | the worktree tools; see [Worktrees And Closeout](worktrees-c09.md) |
| `<coordination-root>/notes/` | notes and reports | you and the role agents; the install creates the folder only |
| `<coordination-root>/temp/` | working files of the product, for example the full results of tools | the tools |
| `<coordination-root>/logs/mcp/` | the [tool log](../concepts.md#tool-log), one file `ar-tools-<date>.jsonl` for each day; the calls of a role agent on a task with an enclosure go to `<enclosure>/logs/` | the tool server; the setting `transcriptRoot` names another folder |

The tool server serves the skills from its own package; see [Skills](#skills).

More folders appear when the product is used:

| Path | What it holds | Written by |
| --- | --- | --- |
| `<coordination-root>/logs/dashboard/` | the dashboard's state `daemon.json`, its log `dashboard.log`, the log of the start before as `dashboard.log.1`, and `ensure.lock` | `agents-remember dashboard --daemon` |
| `<coordination-root>/logs/observer/` | the records the dashboard reads, among them `workspace/events.jsonl` | the product's own processes |
| `<coordination-root>/logs/seat-serving.jsonl` | one JSON line for each [forwarder](../concepts.md#forwarder) that became a tool server itself and for each [thread](../concepts.md#thread) that came to a [seat server](../concepts.md#seat-server) after it had lost one. A line holds `at`, `seat` (the id of the role agent), `pid`, `way` (`fallback` or `seat server`), `build` and `reason`. The file keeps its newest 500 lines | the tool server that serves the thread |
| `<coordination-root>/runtime/servers/<pid>.json` | one record for each running tool server and dashboard | each of those processes |
| `<coordination-root>/runtime/server-bindings/<pid>.json` | one binding and process-ancestry record for each running MCP tool server and each [forwarder](../concepts.md#forwarder); see [Server binding records](#server-binding-records) | each MCP tool server and each forwarder |
| `<coordination-root>/runtime/knowledge-index/` | the cache that `agents-remember knowledge-index` keeps when it is called with `--coordination-root <coordination-root>` | that command |
| `<coordination-root>/runtime/review-answers/`, `runtime/review-memos/`, `runtime/changeset-ranges/` and `runtime/capture-indexes/` | what the product keeps for the review page: prepared answers, memos, the ranges of change sets and the indexes of kept comparisons | the product's own processes |
| `<coordination-root>/controlplane/` | state that the product keeps between calls, among them `attention-notices.json` and the folder `lifecycle-enclosures/` | the product's own processes |
| `<coordination-root>/temp/tool-reports/<tool>/` | the full result of a tool call as one JSON file | the tool |
| `<coordination-root>/notes/reports/paseo-native-executions/` | the receipts of role starts that belong to no task, for example those of the Bootstrap role agent | `role_start`; `runtime_install` with `reconcile_shared_held_stores=true` writes waiting messages into closed seats' receipts |
| `<coordination-root>/.cache/skill-corpus/` | durable content-addressed copy (`<sha256>/l-01-agent-lifecycles/`) materialized atomically when the package runs from a non-filesystem archive; filesystem wheel and editable installs serve `runtime/skills/l-01-agent-lifecycles/` directly without copying | role-launch preparation |
| `<coordination-root>/benchmarks/` | the benchmark material; see [Benchmarks](#benchmarks) | `runtime_install` with `include_benchmarks=true` |

### Server binding records

Each running MCP tool server writes one JSON file at
`<coordination-root>/runtime/server-bindings/<pid>.json` before it starts serving. A
[seat server](../concepts.md#seat-server) runs apart from the harness that started its first
thread, so its parent is not that harness; its record says so with `"detached": true`. Each
[forwarder](../concepts.md#forwarder) writes a record of its own under its own PID once its seat
server has greeted it: the seat server's binding, with the forwarder's own parent and ancestry. It
writes it again when it joins a new seat server. These files stand in their own directory rather
than `<coordination-root>/runtime/servers/` so older builds reading server inventory continue to
see the unchanged `<pid>.json` records there.

Each record holds:

- `pid` and `processStart`: the server's process ID and Linux `/proc/<pid>/stat` start time (`null`
  when `/proc` is unavailable), used to detect PID reuse;
- `startedAt`: ISO-8601 UTC timestamp when the record was registered;
- `configPath`: path to the settings JSON file the server loaded;
- `parentPid`, `parentProcessStart` and `ancestors`: the immediate parent PID, its start time when
  readable, and up to 8 `{pid, processStart}` entries walked upward from the parent while `ppid > 1`
  (stopping at PID 1, a cycle, an unreadable entry, or when `/proc` is absent);
- `bindingState`: `bound` when the server started with a valid role-agent binding, `unbound` when no
  agent binding environment was present, or `unreadable` when a binding was present but failed
  validation;
- `binding`: for `bound` servers, `{agentId, requestId, role, sprintDocumentRef, masterDocumentRef,
  taskDocumentRef}` (`null` otherwise);
- `unreadableReason`: for `unreadable` servers, the validation error message (`null` otherwise);
- `detached`: `true` on a seat server's record. Other records leave the key out: a forwarder's, and
  that of a tool server the harness runs itself.

Each server and each forwarder removes its own file on normal exit through an idempotent cleanup
hook. When readers list live binding records, they verify liveness against `pid` and
`processStart` and unlink records belonging to exited or recycled processes. Under direct harness
roots, on legacy `open-held` re-confirmation, without harness roots, and without `/proc`,
confirmation leaves detached records out of its checks: detached records under harness roots or
belonging to other seats neither confirm the seat nor count against it, and the seat confirms on an
attached forwarder or harness-run server record. On seat creation (`mode="create"`) with non-empty
harness roots and no attached bound or unreadable record under roots or matching the seat
externally, confirmation falls back to live detached matching records strictly outside harness
roots: two or more refuse with `multiple-bound-servers`, a foreign `PASEO_AGENT_ID` refuses
immediately (`foreign-binding`), and an exact-1 clear record confirms after persisting continuously
for 1.0 second (`ancestryChecked: false`,
`ancestrySkippedReason: "external-mcp-spawner-detached-seat"`). On both attached and detached
external-spawner paths (including a detached seat server whose direct `parentPid` is a user
subreaper such as `systemd --user` holding `CAP_WAKE_ALARM`), a same-UID ancestor whose
`/proc/<pid>/environ` returns `EACCES` while holding permitted capabilities the reader lacks is
skipped and disclosed on `bindingConfirmation.skippedAncestors` (`reason: "capability-protected"`,
omitted when empty), whereas every other unreadable same-UID ancestor (zero or subset capabilities,
unreadable or malformed `status`, non-`EACCES` errors, or a recycled `parentPid`) still refuses
immediately with `unreadable-binding`.

## What `runtime_install` writes, removes and leaves

The tool takes four arguments. This page names `dry_run` and `include_benchmarks`;
[Tool details](../tool-details.md#runtime_install) describes all four, including `experiment` and
`reconcile_shared_held_stores`.

**It writes:**

- the coordination root and the folders of the tree above, where they are missing;
- `<coordination-root>/docs/tool-details.md`, copied from the package;
- the folder `<workspace-root>/.agents-remember/role-executions/`, and the line
  `.agents-remember/role-executions/` in `<workspace-root>/.gitignore`;
- with `include_benchmarks=true`, the folder `<coordination-root>/benchmarks/` and the line
  `benchmarks/` in `<coordination-root>/.gitignore`;
- its full result as `<coordination-root>/temp/tool-reports/runtime_install/<time>-install.json`.

**It removes** these when it finds them; the product does not use them:

- the folder `<coordination-root>/scripts`;
- the files `<coordination-root>/AGENTS.md`, `<coordination-root>/system/AGENTS.md` and
  `<coordination-root>/tasks/AGENTS.md`;
- a file under `<coordination-root>/docs/` that the package does not carry.

**It leaves alone** the memory repositories, the task documents, the enclosures and, by default,
the notes; with `reconcile_shared_held_stores=true`, it writes waiting messages into closed
seats' launch receipts under `notes/reports/paseo-native-executions/`. It writes neither the
user settings file nor the `paseoRuntime` block of the settings file. Leftover `providers/`,
`logs/providers/` and `logs/observer/providers/` folders from earlier installations are neither
read nor deleted by `runtime_install`; they are reported as removed stores and removed only by
`agents-remember removed-stores`.

With `dry_run=true` the call changes nothing. It counts what it would create, copy and remove,
says what it would do for the host, and writes no result file.

After the files, the call turns to the programs that run:

- **The host.** See the next section.
- **The dashboard.** A running dashboard that belongs to another build of the package is
  restarted. A dashboard that does not run stays stopped.
- **The tool servers.** The call restarts none. Its answer lists each running tool server and
  dashboard under `runningServers` with `currentness`. Its `state` is `current` when the process
  runs the Python files that its package holds now, `stale` when those files changed after the
  process loaded them, and `unknown` when the two cannot be compared. For a stale tool server the
  answer says "Restart or reconnect this MCP server." For a stale
  [seat server](../concepts.md#seat-server) it says "Reconnect the tool server in this seat's
  threads, or reload the seat. This server ends by itself when its last thread has left."

## What the install does for the host

The host's settings are the `paseoRuntime` block of the settings file. `runtime_install` reads the
block and never writes it; the first Bootstrap start writes it once.

- **Without the block**, `runtime_install` reports `"configured": false` in the `host` part of its
  answer and installs nothing for the host.
- **With the block**, it downloads the Node that the build pins, installs the host's packages,
  writes the host's configuration, copies the plug-in and starts a host that does not run.
- **A running host keeps running.** When a change needs a restart, the answer names the reasons
  under `host.restartRequired` and the command `agents-remember paseo provision`.

[The Host](../host.md) tells what is fetched, how to see the host's state and how to restart it.

The host's files stand outside the coordination root:

| Path | What it holds |
| --- | --- |
| `~/.local/share/agents-remember/node/node-v<version>-linux-x64/` | the Node the host runs on; under `XDG_DATA_HOME` when that is set |
| `~/.cache/agents-remember/node/` | the download of that Node, removed after the install; under `XDG_CACHE_HOME` when that is set |
| `<installPrefix>/` | the host program; `~/.local/share/agents-remember/paseo/prefix/` in the block a first Bootstrap start writes |
| `<home>/` | the host's home; `~/.local/state/agents-remember/paseo/` in the block a first Bootstrap start writes |
| `<home>/config.json` | the host's own configuration; an install writes the keys it owns and leaves the others |
| `<home>/paseo.pid` | the host's process record |

Agents Remember keeps its own files in the host's home under `<home>/agents-remember/`:

| File | What it holds | Written by |
| --- | --- | --- |
| `plugin/` | the installed copy of the plug-in | the install |
| `embed.json` | the embed list the plug-in reads | the install |
| `plugin-loaded.json` | which plug-in files and which embed list the running plug-in loaded | the install |
| `runtime.lock`, `start-outcome.json` | the lock that lets one install or start run at a time, and the result of the last start | installs and starts |
| `config-previous.json` | the host's configuration as it was before a change of the provider entries; present only until the host accepted the change | the install |
| `role-agents.json` | each registered role agent's role, task and report path; a closed session keeps its record | Agents Remember's Python registration and dashboard reconciliation |
| `host-activity.json` | the host activity the dashboard reads, including `closed` for a resumable session and `ended` with `archivedAt` for an archive | the plug-in |
| `acp-providers.json` | which harnesses the host runs over the Agent Client Protocol | the plug-in |
| `provider-limits.json` | active unsuppressed limits (`ar-provider-limits/v1`) for each [model provider](../concepts.md#model-provider) account report, their last recheck attempts, and the reports last read for each seat. When one window of a multi-window report is suppressed, `until` is recomputed to the latest remaining window; when none remain, the report is dropped and `clearedSeats` records the early release so held messages drain and the plug-in resumes pending work. | the product |
| `provider-limit-suppressions.json` | sibling sidecar beside `provider-limits.json`, written atomically under `provider-limits.lock`. Stores per-window `recordedAt` timestamps for live exhausted `(reportId, windowId, resetsAt)` windows and active window-scoped suppressions (`auto-tool-call` with causal turn-start evidence or `operator` via `agents-remember provider-limits`), pruned once `resetsAt` passes. | the product |
| `turn-ends.jsonl` | one JSON line for each message the plug-in sent back to an agent, each line it sent to a parent agent and each turn end it left alone | the plug-in |
| `turn-ends.1.jsonl` | the earlier `turn-ends.jsonl`; the plug-in turns the file over at 2 MiB | the plug-in |
| `turn-ends.error.json` | a failed write of `turn-ends.jsonl`, with its time and error | the plug-in |

## Scratch folders

A role agent gets a scratch folder and a report folder with its start. Which folders it gets
depends on its role.

| Role agent | Scratch folder | Report folder |
| --- | --- | --- |
| Worker, Consolidator, Reviewer or Curator of a task | `<enclosure>/scratch/<role>/<request-id>/` | `<enclosure>/role-reports/<role>/<request-id>/` |
| every other role agent | `<workspace-root>/.agents-remember/role-executions/<request-id>/scratch/` | `<workspace-root>/.agents-remember/role-executions/<request-id>/role-reports/` |

The install prepares the second row: it creates `<workspace-root>/.agents-remember/role-executions/`
and keeps the folder out of Git with the line in `<workspace-root>/.gitignore`. Inside each role
agent's report folder, `role-launch/` stores `.handover.txt`, `.handover.json`, the nested
`<stem>.details/<source_path>` folder of frozen step-detail files, and optional
`.opening-message.md` / `.held-batch-<sha256>.md` offload sidecars.

Some work cannot stand inside an enclosure, for example the
[sandbox of the whole product](https://github.com/Foxfire1st/agents-remember/blob/main/CONTRIBUTING.md#a-sandbox-of-the-whole-product),
a disposable copy of the product for tests, or a program that refuses a long path, such as a Unix
socket, whose path Linux limits to 108 bytes. For that work Agents Remember keeps one folder for
each enclosure outside the coordination root: `/var/tmp/agents-remember/ar-<12 hex digits>/`. The folder is readable by its owner only.
A file `.agents-remember-root.json` in it names the repository and the enclosure it belongs to.
Agents Remember removes the folder when the enclosure's work has ended.

## Files outside the coordination root

| Path | What it is | Written by |
| --- | --- | --- |
| `~/.config/agents-remember/agents-remember-settings.json` | the settings file | you; the first Bootstrap start adds the `paseoRuntime` block |
| `~/.config/agents-remember/settings.json` | the user settings file | the Bootstrap role agent, with the tool `user_settings_init` (create-only), and the live dashboard **Settings** tab (`POST /api/settings/user`), which saves allowlisted edits atomically via a pinned directory descriptor (`dirfd`) under the [read-only protection contract](settings-json.md#closing-the-users-file-to-writing) (file mode `444` / folder mode `555` at rest, transiently adding owner-write on `dirfd` only around a pre-moded atomic swap and restoring the original directory mode afterwards; locked read-only when the Paseo host is offline) |
| `<workspace-root>/.agents-remember/role-executions/` | scratch and report folders of role agents | `runtime_install` and `role_start` |
| `<workspace-root>/.gitignore` | one added line | `runtime_install` |
| the host's files (section [What the install does for the host](#what-the-install-does-for-the-host)) | Node, the host program and the host's home | the install |
| `/var/tmp/agents-remember/` | the scratch folders outside the enclosures | `role_start` |
| `~/.local/state/agents-remember/grammars` (or `AR_LANGUAGE_CACHE`) | hash-verified unpacked tree-sitter grammar wheels | `agents-remember languages warm` or lazy cold parse |
| `~/.cache/agents-remember/verification/` (or `AR_VERIFICATION_CACHE`; under `XDG_CACHE_HOME` when set) | pinned Bend2 + Lean `bendtt` verification toolchain (`toolchain/`) and tamper-checked `install-receipt.json` (recording the locally compiled `bendtt` kernel SHA-256) | explicit `agents-remember verification bootstrap` only; inspected read-only by `agents-remember verification readiness`, `agents-remember verification manifest`, `agents-remember verification check`, and `runtime_install` (`verificationReady`) |
| `~/projects/.agents-remember/handover-locators/<request-id>` | the handover locator: a link to the report folder of one role start, which holds the role agent's report file and its [handover](../concepts.md#handover) file, so that the path to the handover file stays short. The path lies under your home folder whatever the workspace root is. Agents Remember removes the link, and not the folder, when the time in which the role agent can be resumed ends | `role_start` |

The settings file and the user settings file stand under `XDG_CONFIG_HOME` when that variable is
set.

### The socket folder of the seat servers

The [seat servers](../concepts.md#seat-server) of your user listen in one folder:
`/run/user/<uid>/agents-remember/` when `/run/user/<uid>` is a folder that belongs to you, and
`/tmp/agents-remember-<uid>/` otherwise. `<uid>` is the number of your user. No environment
variable changes the place. A [forwarder](../concepts.md#forwarder) creates the folder with the
mode 0700. It uses no folder that belongs to another user, that other users can open or that is
a link; it then serves its thread itself. A forwarder also looks for its seat server in the other
of the two folders, without creating it, and starts a seat server only in the folder named
first. A role agent whose seat server started in `/tmp/agents-remember-<uid>/` therefore keeps it
when `/run/user/<uid>` appears; when `/run/user/<uid>` goes, the socket goes with it, and the role
agent has a second seat server in `/tmp/agents-remember-<uid>/` until the first one has ended.

| File | What it is | Written by |
| --- | --- | --- |
| `<seat>.<build>.sock` | the socket of one seat server, with the mode 0600. `<seat>` is 20 hexadecimal digits made from the id of the role agent and the path of the settings file; `<build>` is the first 12 digits of the digest of the package's Python files | the seat server; it removes the file when it ends |
| `<seat>.<build>.log` | what that seat server writes to its standard output and standard error. Once a minute the seat server looks at the file, and when it has grown over 1 MiB it keeps the last 64 KiB; between two looks the file can grow beyond that. A seat server that ends renames the file to `<seat>.<build>.<pid>.log`, with the number of its process, and removes that file when it has ended without an error | the seat server |
| `lock` | the lock that one process at a time holds: a forwarder while it removes what dead seat servers left and starts a seat server, and a seat server while it removes its socket at its end. A seat server waits at most 5 seconds for the lock at its end and removes its socket without it after that | the forwarders and the seat servers |
| `crashes.log` | the ends of the logs of seat servers that left their files behind, at most 64 KiB of each and 256 KiB in all | a forwarder, when it removes those files |

A seat server that starts holds its socket under a name that ends in `.tmp` until it listens.
A forwarder that starts a seat server first removes the socket and the log that a dead seat
server left.

## Benchmarks

With `include_benchmarks=true`, `runtime_install` copies the package's benchmark material to
`<coordination-root>/benchmarks/`: the cases, the documents and the templates. A later install
renews that material. It keeps what you produced under `<coordination-root>/benchmarks/user-runs/`
and removes generated workspaces under `<coordination-root>/benchmarks/workspaces/`. It does not
touch the memory repositories.

The [benchmark runner](../concepts.md#benchmark-runner) builds the workspace of each case, the
folder in which Codex runs the case, under `workspaces/<case-id>/` with two environments:
`source-only/`, where Codex works without memory, and `with-memory/`, where it works with a memory
repository. Both hold the same source checkout, an `AGENTS.md` made from a template and a marker
file `.benchmark-root`, which Codex takes as the root of its project. The environment
`with-memory/` also holds a memory repository and a file `.codex/config.toml` that registers its
tool server. See [benchmark methodology](../benchmarks-methodology.md).

## Skills

The tool server serves the skills of its own package as MCP resources. The resource
`skill://index.json` lists them, and a harness reads a skill and its files from the running
server. The [Skills Reference](skills.md) names the skills.

## The source repository

The layout of the source repository, and the scripts that renew its generated copies, are
described for contributors in
[CONTRIBUTING.md](https://github.com/Foxfire1st/agents-remember/blob/main/CONTRIBUTING.md).
