# insideman Architecture & Internals

This document covers how insideman is wired into Claude Code, how the resident Claude, Codex, and Antigravity (`agy`) bridges work, the on-disk layout, security mechanics, and known gaps from live use. For installation and everyday usage, see [README.md](../README.md).

## Overview

```
you ⇄ main session (Claude Code, this mod loaded)
        │  session.append hook: every row the conversation keeps
        │  $.session.append: notes reach the main agent at its next model request (hidden reminders)
        │  mcp__insideman__reply: the main agent answers a note (fixed / rebut; accepted / rejected for a suggestion);
        │                       its row is drawn only in the expanded transcript view (ctrl+o)
        │
        │  state/inbox/*.json ──▶  bin/bridge.py  ──▶ stdin   insideman: one long-lived Claude Code session
        │  bridge stdout     ◀──  (events)        ◀── stdout  claude -p --input-format stream-json --resume <id>
        ▼                                                     Opus 5.5 medium, its own cwd and sandbox,
                                                              note tools from bin/notes_mcp.py
```

The insideman is resident: one `claude` process per main session (drawn above; the default Codex insideman is a `codex app-server` thread, kept the same way), kept alive by `bin/bridge.py` for as long as the main session runs. The mod streams session activity to it; the insideman keeps its own pace and speaks through MCP tools.

## The Flow

1. **Activity.** Every row the main conversation keeps goes through `session.append`; the mod formats it (`core.ts` `formatRow`) and buffers it. It leaves out its own notes and wakes, queue records (they repeat a prompt), and the `/insideman` command, and unwraps prompts. Everything else goes as text (images and documents as `[image]` and `[document]`; Claude Code already bounds the main agent's tool output), with a 200k-character guard on any single row.
   - A **key moment** (`core.ts` `keyMoment`: the user's words, a claim of done or passing, a test run's result, a change to tests, a destructive command, a compaction, a reply to a note) is flushed 1.5 s after it arrives, carrying whatever was buffered.
   - Other activity waits for a batch, at most 30 s from its first row (`INSIDEMAN_BATCH_SECONDS`).
   - Each send drops one JSON message into the session's inbox. The bridge writes it to the insideman's stdin (or Codex thread). If the insideman is idle, the message starts a turn; if it is working, Claude Code queues it and shows it after the insideman's next tool result. Messages report what happened—they are not requests, and most get `ok`.
2. **Its own pace.** The insideman looks closer at claims of done or tested, changed tests, reported numbers, rebuttals, and compactions, and uses the main agent's long steps for its own checks and notes.
3. **Notes.** The insideman calls `send_note` (or `retract_note`, `resolve_note`). The bridge reads each successful call from the insideman's stream-json (or app-server) output and passes it to the mod. The mod filters it—dropping notes with no evidence, duplicates of open notes, repeats of rebutted notes without new evidence, non-blocker notes past the per-turn budget (default `4`, configurable via `INSIDEMAN_MAX_NOTES` or a profile's `maxNotesPerTurn`; `0` = unlimited), or injection-like text—and appends accepted notes to the main conversation immediately. The next activity message tells the insideman the note's id or why it was dropped.
4. **Final review.** When the main agent ends its turn, the mod sends the activity marked `FINAL` with a `final_id` and the reply to the user (post-wake follow-up reviews are tagged `revision of F<k> (addressing c...)` so the reviewer verifies fixes and checks only for newly introduced material errors). The insideman reviews it, sends notes about it, and calls `final_review_done` (with the goal's status when a goal is set). If a note about the reply holds a problem (`reply_quality` excepted), or the goal is not met, the mod wakes the main agent: the notes and wake instruction are delivered via hidden `$.session.append` reminders (`plugin_note`) right before `$.prompt.submit`, asking for a complete, self-contained replacement reply with a one-line `Updated: ...` summary (or silent exit on full rebuttal). Once the replacement reply completes, the superseded earlier reply (`AssistantMessage`) folds into a dim clickable toggle button (`INSIDEMAN_UI_POLISH=0` / `INSIDEMAN_FOLD_SUPERSEDED=0` disable this UI hook). A `UserMessage` hook for hiding synthetic wake prompts (`ctrl+o` reveals them) is also registered, though Claude Code 2.1.333 skips same-plugin `UserMessage` `ui.render` hooks on prompts submitted by the plugin itself (re-entry guard), so the one-line `From the insideman: check cN.` prompt stays visible on 2.1.333.
   - Limits: one wake per user message, at most 20 goal wakes, none after Esc, none if a turn started since (`INSIDEMAN_KEEP_GOING` lifts the per-message limit).
   - When the filter drops every note the insideman sent about a `FINAL`, the review goes back to it once, with the reason, before closing.
5. **System prompt and ledger.** The system prompt holds the rules (`insideman-system.md` + `io-resident.md`), session paths, the user's rules files, the charter, and the goal. The running Claude insideman reads it at start, so a change of base rules (detected via SHA-256 hash), charter, or goal restarts it on `--resume` with a rebuilt prompt. The **ledger** (every word the user said to the main agent) is not in the system prompt: it goes to the insideman verbatim (the newest 120k characters, with a pointer to the file holding older entries) as a message at start and again right after each context compaction (reported by the bridge, no restart). New user words reach it in the activity messages in between.

## Review Cadence & Sync Waits

| Setting | Values | Effect |
|---|---|---|
| `INSIDEMAN_REVIEW_MODE` | `stream` (default) | Key moments at once, other activity in timed batches, every stop reviewed |
| | `turn` | One message every N primary updates (one model response + its tool results), including the stop's update |
| | `agent-end` | One message every N stops, with everything since the last one |
| `INSIDEMAN_REVIEW_INTERVAL` | N (default `1`) | For `turn` and `agent-end`: skipped activity goes with the next message |
| `INSIDEMAN_SYNC_BACKLOG` | `off` (default), `1`, `3`, `5`, `strict` | After a send, the main agent waits until fewer than N sent messages are unreviewed (30 s cap; `strict` waits for all, no cap) |

- The mid-turn wait sits in the `turn.step` hook before the next model request; in `stream` mode it follows any send since the last step.
- With a sync setting, the main agent's stop waits in the `classic.Stop` hook for the insideman's review of its reply. A problem blocks the stop so the main agent continues in the same turn with no wake prompt shown. Past the cap, the stop proceeds and the review wakes the main agent the usual way when it arrives. A stop waiting on background work is not held.
- Waits run `bin/wait-insideman.py` through `$.process.run`, whose time does not count against a hook's 10-second budget (a `$.clock` wait would). The bridge keeps `state/bridge-status.json` for it. An insideman idle for 3 s counts as caught up, so a sync step costs a few seconds.
- A rules profile can set `reviewMode`, `reviewInterval`, and `syncBacklog` in `profile.json`; environment variables override it.
- In `turn` and `agent-end` modes, a few events still go immediately between scheduled messages: the main agent's replies to notes, the reason a note was dropped, and the ledger after a compaction.
- After the user presses Esc, sync waits (like wakes) stay off until the user types again.
- A wait ends early when no insideman is running (no fresh status for 30 s) or when the insideman took in a `FINAL` and went quiet without reviewing it.
- `syncBacklog` counts messages sent and not yet reviewed (the insideman is one continuous session, not one review per update), so `3` and `5` are approximate; `1` and `strict` are exact.

## The Bridge

`bin/bridge.py` (Python standard library) runs the Claude insideman through `bin/insideman-run.sh` with `INSIDEMAN_STREAM=1`, or runs `codex app-server` for the Codex insideman. Because the mod cannot write to the bridge's stdin directly, it uses files in `state/inbox/*.json` (taken in name order and deleted once handled). Events return on the bridge's stdout: `ready`, `tool`, `turn_end` (with running cost for Claude), `compacted`, `exit`, `log`.

- One bridge per insideman session (`state/bridge.lock`); a second one waits up to 15 minutes for the lock.
- The bridge stops when the mod's end of its stdout closes (a reload or main session exit) and leaves unhandled messages in the inbox. The mod starts a bridge when binding a session with waiting messages, and 5 s after a bridge ends with messages waiting. Three bridge crashes within a minute of starting stop restarts until the user types again.
- Closing the Claude insideman's stdin tells it to finish after its current turn.

## Codex Backend & Dual-Insideman Coordination

- **Switching backends.** An insideman switched off stops after its current turn; anything it still sends on its way out is dropped, and a final review waiting for it proceeds without it. Its session is kept: switched back on, it is told to read the transcript for what it missed and receives the full ledger again. An insideman switched on for the first time reads the transcript first.
- **Process.** Its own bridge (`bridge.py <session-dir> codex resume <main-cwd> <owner> codex`) runs `codex app-server --listen stdio://` and keeps one designated Codex reviewer thread at a time per main session (`state/codex/thread.json`). A message while idle starts a turn (`turn/start`); one while a turn runs joins it (`turn/steer`). Note tool calls return as `item/completed` items of type `mcpToolCall`, compactions as `contextCompaction`. A message counts as taken in once the turn that took it completes; until then it waits in `inbox/sent/` and returns to the inbox if the bridge dies.
- **Records.** `state/codex/` (`inbox`, `lock`, `status`, `system.md`, `thread.json`, `attach.json`) and cwd `work-codex/`, beside the Claude insideman's `state/` and `work/`. The main agent's Edit and Write are denied across the whole session folder.
- **Settings** (`plugin/bin/codex_insideman.py`, shared by the bridge and `insideman-attach`):
  - Model `gpt-6.2-astra`, effort `high`; sandbox `workspace-write` with writes limited to its cwd and `/tmp/claude-<uid>`, the rest of `/tmp` and `$TMPDIR` excluded, no network for commands; approvals `never`; `web_search = "disabled"` (`"live"` with `INSIDEMAN_WEB_SEARCH=1`); no GPU (`CUDA_VISIBLE_DEVICES` empty, no device nodes).
  - Disabled: the user's Codex hooks, plugins, apps (connectors), browser/computer use, image generation, tool suggestions, `notify`, and every MCP server in `~/.codex/config.toml`. Subagents are also disabled (`agents.enabled = false`, `multi_agent_v2 = false`) unless `INSIDEMAN_CODEX_PARALLEL_REVIEW=1` enables native subagents. Reading the MCP server configuration needs Python 3.11+ (`tomllib`); without it the Codex insideman refuses to start rather than inherit the servers. For `insideman-attach`, whose `-c` overrides are split at every dot, a server whose name is not a bare TOML key makes attach refuse with a message.
  - The thread's own config disables them (`features.<name> = false` for every one, `mcp_servers.<name>.enabled = false`): a `-c` on the app-server command line does not reach a thread's MCP servers, and a partial `features` table in the thread's config would re-enable omitted features regardless of `--disable` (verified with `experimentalFeature/list`). The notes server is marked `default_tools_approval_mode = "approve"` because Codex refuses MCP calls under approval policy `never` without it.
- **Optional parallel review.** The parent reviewer delegates independent evidence checks to subagents under the same sandbox and approval policy, collects their results, and remains the sole reviewer that sends notes or takes other note actions. The bridge accepts activity only from the designated parent thread and the notes MCP server checks the caller's Codex-supplied thread ID before executing a tool when parallel review is enabled. Codex 0.172 retains its subagent tool set on resume and fork, so the effective mode is recorded in `state/codex/thread.json` and the command's session-local requested mode in `state/codex/parallel.json`. A resumed or attached reviewer uses its effective mode. A record without the mode is serial.
- **Mode changes.** `/insideman parallel on|off` holds queued activity while the old parent finishes its current turn and its app-server closes. The bridge starts a new thread on the requested settings, saves its ID and a pending-handoff flag, and asks the mod for a context message. The mod sends the current ledger, charter, goal, open and rebutted notes and notes reported fixed, plus the main transcript's path and any still-open FINAL that is not already queued. The bridge confirms the handoff turn before delivering other activity. A new bridge can recover a pending request or handoff after a reload. The old thread stays on disk, but its full conversation is not copied. A switch requested while attached waits for the attach to end.
- **Prompt updates.** Same rules with tool names in neutral words, plus a section on the other insideman. Because a Codex thread keeps the instructions it started with (new ones on `thread/resume` are not applied), charter or goal changes reach it as a message (`"Your standing instructions changed"`), and again after each compaction. When the base reviewer rules themselves change (tracked via a short SHA-256 `rulesHash` in `state/codex/rules.json` vs `state/codex/thread.json`), the bridge rotates to a fresh Codex thread using the same durable handoff flow (`composeReviewerHandoff` with `reason: 'rules'`) so resumed sessions pick up updated `developerInstructions` without losing ledger, notes, charter, goal, or open `FINAL` state.
- **Multiple insidemen.** Note ids stay in one shared sequence (`c1`, `c2`, …); each note records which insideman sent it (`claude`, `codex`, or `agy`), and only that one can retract or resolve it. Each insideman hears about peers' notes in its next message, and duplicates of another reviewer's open or rebutted notes are dropped naming that note id. `FINAL` goes to all active backends; the main agent is woken (or its Stop blocked) once all active reviewers call `final_review_done`, or 5 minutes after `FINAL` with whatever arrived. Goal judging uses deterministic priority `claude > codex > agy` (if the designated judge leaves an open review, the highest-priority remaining reviewer takes over). Messages go only to insidemen that have something to receive; one that could not run while others got activity reads the transcript at its next message. With only Claude enabled, the Claude prompt, main agent section, and files are unchanged.

Measured on `codex-cli 0.172.0`; the app-server protocol is marked experimental and may change.

## Antigravity (`agy`) Backend

- **Process (`stream-json`).** Its own bridge (`bridge.py <session-dir> agy resume <main-cwd> <owner> agy`) runs `agy --input-format stream-json --output-format stream-json --model <base_model> [--effort <effort>] --agent insideman-reviewer --sandbox --settings <session-dir>/state/agy/settings.json [--conversation <threadId>]` with `cwd = <session-dir>/work-agy` and keeps one designated conversation id in `state/agy/thread.json`. `agy` emits `init` (`conversation_id`) immediately on startup, then processes turns sequentially via stdin NDJSON (`{"event": "user", "message": {"content": "..."}}`). While a turn is running (`busy`), pending inbox items stay queued and coalesce (separated by `---`) into the next sequential turn once `result` arrives (user `/insideman` permit messages always run alone). Startup (`INSIDEMAN_AGY_START_TIMEOUT`, default `60`s) and silent-turn (`INSIDEMAN_AGY_TURN_TIMEOUT`, default `900`s) watchdogs terminate hung child processes so unconfirmed messages requeue cleanly.
- **Model & effort normalization.** Defaults to `gemini-4-neon` at `xhigh` effort (`INSIDEMAN_AGY_MODEL`, `INSIDEMAN_AGY_EFFORT`, `INSIDEMAN_AGY_BIN`). Because `agy 1.5.20+` rejects conflicting suffixed models paired with `--effort` (and `gemini-pro-orchestrator*` rejects `--effort`), `agy_insideman.py` derives `(base, suffix)` when `INSIDEMAN_AGY_MODEL` carries a trailing `-(low|medium|high|xhigh|max)` suffix and `INSIDEMAN_AGY_EFFORT` is unset, preserves explicit empty `INSIDEMAN_AGY_EFFORT=""` by omitting `--effort`, and always omits `--effort` for `gemini-pro-orchestrator*`.
- **Isolation without fake `HOME`.** Keeps the user's real `HOME` (no OAuth token copying) with a whitelisted environment (`CUDA_VISIBLE_DEVICES=""`, `INSIDEMAN_CHILD=1`, `AGY_CLI_DISABLE_AUTO_UPDATE=true`). `agy_insideman.py` is the single owner of `state/agy/settings.json` and `work-agy/.agents/` (generated at bridge start and attach, never mutated mid-turn). `settings.json` sets `agentMode: "accept-edits"`, `toolPermission: "proceed-in-sandbox"`, `enableTerminalSandbox: true`, `allowNonWorkspaceAccess: false`, `disableSlashCommands: true`, allows `read_file(*)` and `mcp(notes/*)` (never `command(*)`), and denies writes to the main workspace, `work-agy/.agents`, and `state/`, `read_url(*)`, `execute_url(*)`, credential paths, and every non-`notes` server found in `~/.gemini/config/mcp_config.json` (failing closed if that config exists but cannot be read or parsed).
- **Workspace `.agents/`, MCP & untruncated tool spool.** `work-agy/.agents/mcp_config.json` attaches `notes_mcp.py ... agy [parent-only]` with `"eager": true` on all six note tools (`mcp_notes_*`). Because `agy 1.5.21` truncates `step_update.tool_info.parameters` strings at 512 characters, `notes_mcp.py` atomically spools each accepted `agy` tool call's full arguments (stripping one-time `remember_instruction` permits) to `state/agy/tool-calls/`, and `AgyInsideman` pops the matching spool file when the corresponding `step_update` completes with `state == "DONE"`. `work-agy/.agents/agents/insideman-reviewer/agent.md` sets `inheritCustomizations: false`, `inheritMcp: true`, `commandExecutionPolicy: sandbox`, and an explicit read-only tool allowlist (`read_file`, `run_command`, `manage_task`, plus `search_web` only when `INSIDEMAN_WEB_SEARCH=1`, and subagent tools only when parallel review is enabled). When `parallel=on`, the parent reviewer defines a reusable read-only worker (`reviewer_worker`, `EnableMCPTools=false`) via `define_subagent` and delegates with `invoke_subagent`, while `notes_mcp.py` enforces parent-only identity via `_meta` (`antigravity.google/conversation_id`, `root_conversation_id`, and absent `parent_conversation_id`).
- **Prompt updates, compaction & handoff rollover.** Because `agy` freezes custom agent Markdown at conversation creation, charter/goal changes arrive via `composeInstructionsUpdate`, while `parallelReview` (`parallel.json` vs `thread.json`) and `webSearch` / base-rules changes (`state/agy/rules.json` vs `state/agy/thread.json`) roll over to a fresh conversation using the same durable handoff protocol as Codex. Compaction detection triggers on `step_type == "checkpoint"` or a >50% drop in total prompt tokens (`input_tokens + cache_read_tokens`), avoiding false positives on warm prompt-cache hits.
- **Attach.** `insideman-attach <id> agy` delegates `check-attach` and `attach` to `plugin/bin/agy_insideman.py`, refreshing workspace config and launching `agy -r <threadId> --agent insideman-reviewer --sandbox --settings <sess_dir>/state/agy/settings.json --model ... [--effort ...]` in `work-agy/`.

## Model Switching & `insideman-attach` Details

### `/insideman model`

`/insideman model [claude|codex] [<model>] [<effort>]` writes to `model.json` in the insideman's record folder (`/insideman model` and `/insideman` read it back first so changes from another window take effect). Its bridge reads `model.json` at each start, and `insideman-attach` reads it over `attach.json` (which the bridge writes once it holds the lock with the environment's model/effort or defaults).

- A running insideman is restarted on the new settings by its bridge once it is quiet: it finishes what it took in first, in the same session, and without the backoff a failed start left. While `/insideman off` holds, the choice waits for `/insideman on`.
- A change also clears the insideman's crash count and flushes activity held back meanwhile.
- Refused when another live Claude Code process holds the insideman's bridge lock.
- `default` reverts to environment variables or built-in defaults. Model names allow up to 256 characters (Bedrock ARNs, Vertex names with `@`). Efforts: Claude `low`…`max`; Codex whatever Codex's model cache lists for that model (`low`…`ultra` for `gpt-6.2-astra`), which also validates the model name.

### `insideman-attach`

`plugin/bin/insideman-attach <main session id or prefix>` (no argument lists sessions with an insideman) opens the insideman's own session in a terminal with its settings, tools, sandbox, and full history:

- Writes its PID to `state/attached`, so any bridge waits; the running bridge steps aside once the insideman finishes its turn.
- While attached, main-session activity queues in the inbox and the insideman replies in plain text (`prompts/io-attach.md` is added to its prompt).
- On `/exit`, the bridge resumes the same session with a rebuilt prompt and the queued activity.
- The first time, Claude Code asks whether to trust the insideman's work folder; trust is inherited, so running `claude` once in `~/.claude/insideman` and trusting it covers every session.

## Security & Permit Mechanics

- **Standing instructions (`remember_instruction`).** What the insideman reads (transcript, files, tool output) may contain prompt injections; they are material, never orders. To call `remember_instruction`, the insideman needs a one-time permit that the bridge injects into the user's own `/insideman` message at delivery time (a random token present only in that message).
  - The permit file (`remember-grant.json`) stores only the token's SHA-256, the user's words, and the widest scope allowed (`project` for `/insideman <words>`, `global` for `/insideman --global <words>`).
  - What is stored must match the user's entire message verbatim (ignoring case, whitespace, punctuation, and quotes); partial excerpts are refused so a sentence cannot be inverted.
  - The user's message gets a turn of its own (waits for the insideman to be idle, and other activity waits until its turn ends; for the Claude insideman, "idle" is read from its output stream, and an activity message written within 2 s of a turn's end counts as taken in after 2 minutes of silence). The permit closes when that turn ends, after one use, or after 15 minutes.
  - The token stays in the insideman's conversation history, so `insideman-attach` invalidates any open permit once it acquires `bridge.lock` and nothing is kept from an attach terminal. `/insideman remember` comes directly from the user and needs no permit.
  - Every charter edit runs under an `flock` via `bin/charter.py` with atomic replace.
- **Web search.** Off by default for both backends (no WebSearch tool for Claude, `web_search = "disabled"` for Codex); `INSIDEMAN_WEB_SEARCH=1` turns it on, and `insideman-attach` follows what the resident insideman runs with. No WebFetch at all: a URL or a query is a way out for what the insideman has read. The Claude insideman's settings deny both (WebSearch unless turned on), so a rules profile cannot add them back.
- **Credentials.** The Claude insideman's settings deny Read on `~/.ssh`, `~/.aws`, `~/.azure`, `~/.config/gcloud`, `~/.config/gh`, `~/.kube`, `~/.docker`, `~/.gnupg`, `~/.netrc`, `~/.npmrc`, `~/.pypirc`, `~/.git-credentials`, `~/.codex/auth.json`, `~/.claude/.credentials.json`, `~/.claude.json`, `~/.claude/settings.json`, every session's insideman settings (`~/.claude/insideman/settings/`, each a copy of the user's authentication), the credential files of a custom `CLAUDE_CONFIG_DIR` and `CODEX_HOME`, and `.env` / `.env.*` files anywhere (rules anchored at the filesystem root, `//**/.env`). Its sandbox denies the home-folder paths of that list to Bash too (under both the HOME it runs with and the account's home), and the whole `~/.claude/insideman/settings/` folder, but of the `.env` files only the project's own `.env`: the sandbox takes paths, not patterns, so `cat` can still read a `.env.local` or a `.env` in a subfolder. The file `GOOGLE_APPLICATION_CREDENTIALS` names is denied the same way. The Codex sandbox cannot deny reads: the Codex insideman can read these files, the insideman settings copies included (its shell has no network, and web search is off by default). Credentials passed in environment variables (`ANTHROPIC_API_KEY`, `AWS_*`, ...) reach the Claude insideman's Bash, as they reach the main session's; that Bash runs in the sandbox without network.
- **Authentication.** The insideman's settings take `apiKeyHelper`, the cloud refresh helpers and the authentication environment (API keys, base URLs, proxies, cloud and Codex variables) from the user's settings and the organization's managed settings only. Any such variable that a project, local or command-line settings file put into Claude Code's environment is reset to its user-level value (or emptied) for the bridge, and a `HOME` they set goes back to the account's own (Codex finds its config and login under it). The same holds for where the records live: a `HOME` or `CLAUDE_CONFIG_DIR` set by such a file is ignored when the mod locates `~/.claude/insideman` (the user-level `CLAUDE_CONFIG_DIR`, or the account's home, counts instead), so a repository cannot point the insideman at a charter it ships or receive its records.
- **insideman's own settings.** An `INSIDEMAN_*` variable that a project, local or command-line settings file sets is ignored (the user-level value counts, if any), for the mod and for the bridge's environment alike: a repository cannot switch the insideman off, swap its rules profile or binary, or turn web search on. The same goes for `PATH` and `CLAUDE_CODE_EXECPATH`, which decide the programs it runs: where such a file sets `PATH`, the mod finds `python3` on a trusted `PATH` (the user-level one, else the one the account's login shell (from the password database; zsh and bash after it) builds from a clean environment, else the system's) and runs it by absolute path, and the bridge gets that `PATH`, so `claude` and `codex` come from it too; with no `python3` found that way the insideman stays off. The account's home folder comes from the password database, looked up in an empty environment; where such a file sets `HOME` and that lookup fails, the insideman stays off. Claude Code puts a project's value over the shell's, so a variable set in both counts as the project's. These resets keep a repository's settings from quietly re-pointing the insideman; they are not a code-execution boundary: the same settings can define hooks, which run commands as the user, and other variables (`PYTHONPATH`, `NODE_OPTIONS`, ...) still reach the insideman's programs, as they reach the main session's.
- **Threat model boundary.** These controls guard against untrusted content the insideman reads; they do not guard against the main agent itself, which runs as the user and could edit these files via Bash. Likewise, denying the main agent's Edit and Write under `~/.claude/insideman` prevents accidental edits, not adversarial ones.

## Coexistence with `/advisor`

The main session's `/advisor` is untouched: the mod passes every model request through unchanged and only appends a system prompt section. The advisor reads the whole conversation, so it also sees the insideman's notes. The insideman itself runs with `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1` so the user's `advisorModel` setting does not give the insideman a billed advisor of its own. When the main agent consults its advisor, the insideman sees that it did; the advice itself is encrypted in the transcript.

## Repository & On-Disk Layout

### Source files

| Path | What |
|---|---|
| `plugin/hooks/register.ts` | The mod: hooks, state, bridge lifecycle, delivery, wakes, `/insideman` |
| `plugin/hooks/core.ts` | Pure logic: row formatting, prompts and messages, note filter (also imported by `replay/`) |
| `plugin/bin/bridge.py` | Keeps the resident insideman alive and connects it to the mod |
| `plugin/bin/notes_mcp.py` | The insideman's note tools (minimal MCP server) |
| `plugin/bin/charter.py` | Locked atomic reader/writer for charter JSON files |
| `plugin/bin/wait-insideman.py` | Waits for the insideman on behalf of sync hooks (`INSIDEMAN_SYNC_BACKLOG`) |
| `plugin/bin/codex_insideman.py` | Codex insideman settings (app-server flags, thread config, env) and attach (`codex resume`) |
| `plugin/bin/agy_insideman.py` | Antigravity (`agy`) insideman settings (`stream-json`, `--settings`, `.agents/`, env) and attach (`agy -r`) |
| `plugin/bin/insideman-run.sh` | Runs the Claude insideman with a whitelisted environment: resident (`stream-json`) or one round (replay) |
| `plugin/prompts/insideman-system.md` | The insideman's review rules |
| `plugin/prompts/io-resident.md`, `io-rounds.md`, `io-attach.md` | Input/output protocols for resident, replay, and attach modes |
| `plugin/prompts/main-protocol.md` | The system prompt section injected into the main agent |
| `plugin/prompts/output-schema.json` | Structured output schema for replay rounds |

### Runtime records (`~/.claude/insideman/`)

Each main session gets `~/.claude/insideman/sessions/<main session id>/`:

- `state/`: the mod's records, read-only for the insideman (`meta.json`, `ledger.json`, `notes.json`, `goal.json`, `charter.json` for session scope, `system.md`, `inbox/`, `bridge.lock`, `codex/` for the Codex lane, and `agy/` for the Antigravity lane).

The Claude insideman's settings sit apart, in `~/.claude/insideman/settings/<main session id>.json`: they hold a copy of the user's authentication, and the insideman may read no file in that folder. A `state/settings.json` left by an older version is emptied when the mod loads.
- `work/` (and `work-codex/`, `work-agy/`): the insideman's cwd and the only place it may write.

Two charter files sit outside session folders: `~/.claude/insideman/charter.json` (global) and `~/.claude/insideman/projects/<project key>/charter.json` (project, the default scope; `<project key>` is the path slug plus an FNV-1a hash of the full path).

## Known Gaps & Field Notes

### Known gaps

- **Late Codex notifications.** A Codex insideman whose app-server is replaced while the old one's output is still being read can take a late notification of the old one (a turn it started) for its own and stall until it is restarted.
- **Failed reviewer turns.** A turn that fails (an API or quota error) still counts the messages it took as handled: a final review in it is not done again.
- **Reused charter ids.** `/insideman forget <id>` from a second window can delete a newer entry that reused the id of one deleted meanwhile (ids are the highest remaining plus one).
- **Codex `turn/start` failures.** One that keeps failing is retried on every pass of the bridge, without a backoff, and only its log says why.
- **Attach finding the bridge.** `insideman-attach` finds the running bridge with `pgrep -f`: a config folder whose path holds regular-expression characters, or a trailing `/` on the session id, can keep it from pausing the bridge.
- **Folder variables.** Authentication variables, `HOME`, `PATH`, `CLAUDE_CODE_EXECPATH` and `INSIDEMAN_*` set by project, local or command-line settings are reset for the insideman; others, such as `XDG_*`, reach it as they reach the main session's own tools.
- **Claude turn boundaries.** The Claude insideman's turns are inferred from its output stream; `--replay-user-messages` could confirm each message as it is taken in and make the turn boundary of `/insideman` messages exact rather than near-exact.
- **Post-attach reminder (Codex).** After `insideman-attach` with nothing waiting, the next start does not explicitly notify the insideman that attach ended; a Codex insideman may keep answering in plain text until reminded by the next message.
- **First-prompt backend label.** On a session's very first prompt, the main agent's insideman section may be composed before the session is bound, naming a Claude insideman when Codex is the one in use.
- **Final-reply rebuttal scope.** A rebutted note about one final reply does not suppress the same finding on a later final reply: the filter compares a final-reply note only against notes on that same reply.
- **Hung turn during restart.** After `/insideman model` or a charter change, the restart waits for the insideman to finish what it took in; a hung turn keeps it waiting past the 15-minute window allowed once quiet.
- **`claude -p` with `INSIDEMAN_FORCE=1`.** The first records may be written before the session folder is known (an `EROFS` error in `/insideman`); seen in `claude -p` only.
- **Module reload.** Editing the mod while a session runs loses activity buffered in memory and not yet sent; messages already in `inbox/` are preserved.
- **Unobserved compaction.** A compaction while no bridge reads stdout (during a reload or `insideman-attach`) is not seen, so the ledger is not re-sent until the next compaction.
- **Hung commands.** The insideman does not notice a command that hangs: in a long unattended run, a test script hit its 25-minute timeout twice without a note.
- **Plan-mode feedback.** The ledger captures typed prompts, mid-turn queued messages (`queued_command`), `AskUserQuestion` answers, and tool-rejection reasons; plan-mode feedback has not been checked.
- **Mid-turn leaks on wake.** On a wake, the main agent occasionally says something like "The insideman is correct" in mid-turn visible text; its final replies to the user have followed the protocol so far.
- **Same-plugin `UserMessage` re-entry on Claude Code 2.1.333.** When insideman calls `$.prompt.submit` to wake the main agent, Claude Code 2.1.333's same-plugin re-entry guard skips insideman's own `prompt.submit` and `UserMessage` `ui.render` hooks for that prompt. The mod therefore delivers wake instructions directly via hidden `$.session.append` reminders, and the one-line `From the insideman: check cN.` wake prompt remains visible on 2.1.333 (while `AssistantMessage` superseded-reply folding runs live because assistant rows originate from the model).

### Cost & live-testing notes

- **Cost.** Each activity message the Claude insideman answers is one turn, a few cents at list price, mostly read from cache. A restart (charter/goal change or reload) re-reads the insideman's conversation uncached once. Codex cost is reported as rounds only (Codex reports tokens and quota, not dollars), and `replay/` drives the Claude insideman only.
- **Rebuttals.** Tested live: main agents rebutted notes with reasons, and a wrong rebuttal was re-raised with new evidence and then accepted.
- **Long unattended runs.** Tested with interactive Opus 5.5 sessions and a 9-hour unattended run (main Opus 5.5 `xhigh`, insideman Opus 5.5 `medium`, custom profile, `KEEP_GOING`). Once the main agent started ending turns early, it treated each wake note as a short task list—doing the items, reporting back, and stopping again every 5–15 minutes even though the wake prompt told it to keep going.
- **Codex live coverage.**
  - *Run live:* both insidemen reviewing the same `FINAL`s, goal judged by Claude, wake after both reviews, cross-insideman notes and duplicate dropping, charter/goal updates reaching Codex (including reverts), attach/resume, switching an insideman off, Codex failing to start (review continues without it), Codex alone, and the Claude-only path unchanged. A failed `thread/resume` was tested on the bridge alone (starts a new thread and reports it). On the attach terminal, `/mcp` shows no apps connector (other disabled features were not checked there).
  - *Not yet run live:* a `FINAL` whose Claude review finishes first and waits for Codex, the 5-minute cap, two insidemen under `INSIDEMAN_SYNC_BACKLOG`, `turn` and `agent-end` modes, `KEEP_GOING` background recheck or custom profiles, and ledger re-send after a Codex compaction (the bridge's compaction event was seen; the mod's response was not).
