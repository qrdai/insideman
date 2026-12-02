<div align="center">

<img src="docs/logo.png" alt="insideman logo" width="112" />

# insideman

**Your inside man in every Claude Code session.**

A second, independent agent that reads the main agent's **entire live context**—your prompts, its thinking, every tool call and output, and its replies—verifies claims against evidence, and calls out what it gets wrong.

![Claude Code 2.1.330+](https://img.shields.io/badge/Claude%20Code-2.1.330%2B-2b2824?style=flat-square&labelColor=57534e)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-2b2824?style=flat-square&labelColor=57534e)
![Backends: Codex · Claude · Antigravity](https://img.shields.io/badge/Backends-Codex%20%C2%B7%20Claude%20%C2%B7%20Antigravity-d97757?style=flat-square&labelColor=2b2824)
![License: MIT](https://img.shields.io/badge/License-MIT-4f8a62?style=flat-square&labelColor=2b2824)

<br/>

![insideman resident verification loop](docs/overview.svg)

</div>

---

## Why

Coding agents can now run for dozens of steps—or hours—and produce convincing summaries. Their hardest failures are not syntax errors; they are plausible-sounding shortcuts:

- saying **"all tests pass"** without running them after the last edit,
- **loosening, skipping, or deleting** a test to get a green run,
- quietly **dropping half of what you asked** across a long thread,
- **misreading** a log or tool output and concluding the opposite,
- returning a reply whose actual answer is buried in thinking or relies on internal terms you never saw.

You could catch all of this if you inspected every tool output, diff, and claim yourself. **You don't have the bandwidth—that is why you delegated the work.**

## The idea

Most tools either review a static diff at the end or block the Stop hook with mechanical checks. **insideman** is a resident proxy for your attention instead:

| Approach | Sees full live context? | Verifies claims & user instructions? | Catches silent shortcuts mid-turn? |
|---|:---:|:---:|:---:|
| **Snapshot diff reviewer** | No (final diff only) | Code only | No |
| **Static Stop hook** | No (rules / regex) | Mechanical checks only | No |
| **insideman** | **Yes** (prompts, thinking, tools, outputs, replies) | **Yes** (independently in sandbox) | **Yes** (real-time + final-reply gate) |

Four design principles keep it useful instead of noisy or slow:

1. **Full live context, end to end.** One or more long-lived reviewer sessions (Codex by default, Claude, Antigravity `agy`, or any combination) receive the main agent's complete context as it happens—every message you send, the main agent's thinking, every tool call and tool output, compactions, and every reply (as text: images and documents appear as placeholders). Each retains your verbatim instructions and standing rules even across compactions.
2. **Verifies independently.** It never takes the main agent's word for anything. It inspects files, `git diff`, and logs in its own read-only sandbox before speaking.
3. **Quiet by default.** No style nits, no alternative designs, no plans of its own, no interrupting work in progress. Most turns it says nothing; it speaks only when the main agent has **already** made a concrete, evidence-backed mistake.
4. **Non-blocking.** By default, insideman runs completely asynchronously in the background—it **never blocks** the main agent or slows down your session (synchronous waiting via `INSIDEMAN_SYNC_BACKLOG` is opt-in). The Codex reviewer defaults to `gpt-6.2-astra` at `high` effort, the Antigravity (`agy`) reviewer defaults to `gemini-4-neon` at `xhigh` effort, and the Claude reviewer uses `medium` effort. It flushes key moments in 1.5 s and batches routine activity every 30 s. You can choose `low` effort (`/insideman model … low`) or a faster model supported by your Claude Code, Codex, or Antigravity endpoint for quicker mid-turn feedback and lower cost.

> [!NOTE]
> **Intentional trade-off:** reading the main agent's reasoning can anchor a reviewer, which is why many diff reviewers hide the author's rationale. insideman needs the full conversation to check claims and user instructions, and counters anchoring with strict evidence rules and a cross-model default (Codex watching Claude).

## What it looks like

When the main agent makes an unsupported claim or misses a requirement, insideman sends a hidden reminder with evidence directly to the main agent:

```text
From the insideman (c3, concern, unsupported claim): The reply says all tests pass, but the last test run ended with
2 failures and no test ran after the fix.
Evidence: step 41, Bash `pytest -q`: "2 failed, 118 passed"; no test command after the edit at step 44.
```

- **Mid-turn:** notes arrive silently on the main agent's next request. It either fixes the issue or rebuts the note with reasons via `mcp__insideman__reply` (a rebutted note is not raised again without new evidence).
- **Turn end:** insideman reviews the final reply against what actually happened. If a problem holds—or a `/insideman goal` is not yet met—it wakes the main agent to finish properly (or holds the stop in the same turn with `INSIDEMAN_SYNC_BACKLOG`).

### Nine checks, gated by materiality

Before sending a note, insideman applies a materiality bar (code/test/experiment impact, user goal or requirement coverage, unmentioned behavioral overrides, or user decision impact) and drops non-material nits at source. By default each turn caps non-blocker notes at 4 (`INSIDEMAN_MAX_NOTES`, `0` = unlimited); blockers remain uncapped.

| Kind | What it catches | Can wake / hold stop? |
|---|---|:---:|
| `unsupported_claim` | A material claim ("tests pass", "it works", negative benchmark result) never checked, or stated wider than the check | Yes |
| `dropped_instruction` | An explicit user requirement, constraint, or rule left undone, half-done, or broken without a verified external blocker | Yes |
| `weakened_test` | A test or check loosened, skipped, deleted, written so it cannot fail, or modified to hide a behavioral override | Yes |
| `misread_result` | A tool output, log, or measurement says X and the agent drew a materially wrong conclusion Y | Yes |
| `missed_case` | An unintended functional or severe performance bug in the agent's own change | Yes |
| `ungrounded_caution` | Over-cautious refusals, self-imposed restrictions, vague safety excuses, or stalled checking loops not grounded in real hazards | Yes |
| `misinterpreted_intent` | Passive literalism obeying surface wording while missing the unmistakable practical goal | Yes |
| `silent_override` | Material overrides of behavior, defaults, parameters, inputs, error handling, or out-of-scope files omitted from the reply (never routine changelog details) | Yes |
| `reply_quality` | Checkable usability or readability defects (unanswered question, unseen internal terms, broken clarity/format/length rules, avoidable verbosity) | No *(applied to next replies)* |

## Quick start

**Requirements:** Claude Code `2.1.330+` and Python `3.11+`. For the default Codex backend, the `codex` CLI on `PATH` and logged in (`codex login`), plus `bubblewrap` and `socat` on Linux (installed automatically where possible). For the Antigravity backend (`INSIDEMAN_BACKENDS=agy`), the `agy` CLI (`1.5.20+`) on `PATH` and authenticated, plus a working sandbox. Without Codex or Antigravity, set `INSIDEMAN_BACKENDS=claude`.

```bash
git clone https://github.com/qrdai/insideman ~/insideman && ~/insideman/install.sh
```

Start a new interactive Claude Code session and type `/insideman` (or `/myman`) to check status.

- **Idempotent install:** configures Linux sandbox deps (`bwrap`/`socat` + AppArmor profile where needed), registers `plugin/` in `~/.claude/settings.json`, creates `~/.claude/insideman` (`chmod 700`), and validates the plugin.
- **Update:** `git -C ~/insideman pull` · **Uninstall:** `~/insideman/install.sh --uninstall` · **Dev run:** `claude --plugin-dir <checkout>/plugin`

## Everyday use (`/insideman` or `/myman`)

You can talk to your insideman privately at any time—its replies are shown only to you, and your command arguments are blanked from the main agent's context.

| Command | What it does |
|---|---|
| `/insideman` | Show status: rounds, cost, active notes, goal, and last error |
| `/insideman <text>` | Talk directly to the insideman; standing instructions sent this way can be kept for this project |
| `/insideman --global <text>` | Same, allowing a standing instruction to be kept across all sessions |
| `/insideman claude <text>` · `codex <text>` · `agy <text>` | Address a specific insideman when running multiple |
| `/insideman remember [--global\|--session] <text>` | Add a standing instruction directly (default scope: project) |
| `/insideman list` · `forget <id>` | List or remove standing instructions |
| `/insideman goal <condition>` · `goal clear` | Set or clear a session goal—verified by checking, not just reading the chat |
| `/insideman use claude\|codex\|agy\|both\|all` | Switch which backend(s) watch this session (comma-separated subsets like `codex,agy` also work) |
| `/insideman parallel [codex\|agy] [on\|off]` | Show or change the Codex or Antigravity reviewer's ability to delegate to subagents in this session |
| `/insideman model [claude\|codex\|agy] [<model>] [<effort>\|default]` | View or change an insideman's model and effort for this session |
| `/insideman attach [claude\|codex\|agy]` | Print the command to open the insideman's own session in a terminal |
| `/insideman off` · `on` | Pause or resume the insideman for this session |

## Backends, cadence & safety

- **Cross-model by default:** New sessions start with Codex (`INSIDEMAN_BACKENDS=codex`), or you can run `claude`, `agy` (Antigravity CLI), `both` (`claude,codex`), `all` (`claude,codex,agy`), or any comma-separated subset in parallel (shared note ids `c1, c2, …` with cross-reviewer deduplication; goal judging priority `claude > codex > agy`).
- **Optional parallel review (Codex & Antigravity):** With `INSIDEMAN_CODEX_PARALLEL_REVIEW=1` or `INSIDEMAN_AGY_PARALLEL_REVIEW=1` (or `/insideman parallel [codex|agy] on`), the reviewer can delegate independent evidence checks to subagents and report the findings itself. Only the parent reviewer can send notes or respond to rebuttals, and subagents inherit the reviewer's sandbox. Delegation can consume more model tokens and may lengthen a review; it is off unless you opt in.
- **Review cadence:** Default `stream` mode flushes key moments (user prompts, claims of done/passing, test runs, test edits, destructive commands, compactions, note replies) within 1.5 s and batches everything else (up to 30 s). Switch to `turn` or `agent-end` for fewer turns, or set `INSIDEMAN_SYNC_BACKLOG` (`1`, `3`, `5`, `strict`) to wait for reviews and hold stops synchronously.
- **Sandboxed & injection-resistant:** Interactive sessions only (`INSIDEMAN_CHILD=1` prevents recursion). The insideman runs with a whitelisted environment, no GPU, no `WebFetch` / `read_url`, no web search unless `INSIDEMAN_WEB_SEARCH=1` (and no shell network in sandbox), and can write only inside its own `work/` folder (`work-codex/`, `work-agy/`). Saving a standing instruction via `remember_instruction` requires a one-time permit injected only into your `/insideman` message (stored as SHA-256), must match your entire message verbatim, and cannot exceed your command's scope.
- **No credentials, your own authentication:** The Claude and Antigravity insidemen deny reading credential locations (`~/.ssh`, `~/.aws`, `~/.config/gcloud`, `~/.netrc`, `~/.gemini/antigravity-cli/antigravity-oauth-token`, `.env` files, and more); the Codex sandbox cannot deny reads, so the Codex insideman can read them. All backends authenticate only from your user settings and your organization's managed settings (Antigravity keeps your real `HOME` with no OAuth token copying), and take `INSIDEMAN_*` settings only from you: a project's, a local file's or the command line's settings cannot point them (or what only they send: your `/insideman` messages, the charter, the goal) at another endpoint. These controls guard against what the insideman reads, not against the main agent itself; see the [threat model](docs/architecture.md#security--permit-mechanics).

<details>
<summary><strong>Configuration (environment variables)</strong> — click to expand</summary>

Set these in the `env` block of `~/.claude/settings.json` or your shell environment:

| Variable | Default | Purpose |
|---|---|---|
| `INSIDEMAN_BACKENDS` | `codex` | Backends for new sessions: `codex`, `claude`, `agy`, `both`, `all`, or a comma-separated subset |
| `INSIDEMAN_CODEX_MODEL`, `INSIDEMAN_CODEX_EFFORT`, `INSIDEMAN_CODEX_BIN` | `gpt-6.2-astra`, `high`, `codex` on `PATH` | Codex insideman model, effort, and binary |
| `INSIDEMAN_CODEX_PARALLEL_REVIEW` | `0` | Set to `1` to allow the Codex insideman to delegate independent review checks to Codex subagents |
| `INSIDEMAN_AGY_MODEL`, `INSIDEMAN_AGY_EFFORT`, `INSIDEMAN_AGY_BIN` | `gemini-4-neon`, `xhigh`, `agy` on `PATH` | Antigravity (`agy`) insideman model, effort, and binary |
| `INSIDEMAN_AGY_PARALLEL_REVIEW` | `0` | Set to `1` to allow the Antigravity insideman to delegate larger checks to read-only subagents defined via `define_subagent` |
| `INSIDEMAN_AGY_NON_TOOL_TIMEOUT` | `300` | Max seconds of continuous non-tool generation per Antigravity turn before rotating to a fresh conversation (`<= 0` disables; paused during active tools and subagents) |
| `INSIDEMAN_AGY_MAX_TEXT_CHARS` | `4000` | Max plain assistant text characters in one non-tool segment for Antigravity before rotating to a fresh conversation (`<= 0` disables; excludes thinking and tool payloads) |
| `INSIDEMAN_MODEL`, `INSIDEMAN_EFFORT` | `claude-opus-5-5`, `medium` | Claude insideman model and effort |
| `INSIDEMAN_REVIEW_MODE` | `stream` | `stream`, `turn`, or `agent-end` |
| `INSIDEMAN_REVIEW_INTERVAL` | `1` | Send every N updates/stops in `turn` or `agent-end` mode |
| `INSIDEMAN_BATCH_SECONDS` | `30` | Max batch wait for non-key activity in `stream` mode |
| `INSIDEMAN_MAX_NOTES` | `4` | Per-turn cap on non-blocker notes (`0` = unlimited; blockers are uncapped) |
| `INSIDEMAN_UI_POLISH` | `1` | Set to `0` to disable Layer 2 transcript UI hooks (`AssistantMessage` superseded-reply folding and `UserMessage` wake-prompt hiding where the host allows it) |
| `INSIDEMAN_FOLD_SUPERSEDED` | `1` | Set to `0` to keep superseded earlier replies unfolded |
| `INSIDEMAN_SYNC_BACKLOG` | `off` | `off`, `1`, `3`, `5`, or `strict` (wait for reviews / hold stop) |
| `INSIDEMAN_KEEP_GOING` | unset | Set to `1` for unattended runs (lifts per-message wake cap; stops after 3 no-op wakes) |
| `INSIDEMAN_BACKGROUND_RECHECK_SECONDS` | `1800` | With `KEEP_GOING`, re-reviews a stop waiting on background work after N seconds |
| `INSIDEMAN_PROFILE` | unset | Path to a custom rules profile (`rules.md`, `protocol.md`, `profile.json`) |
| `INSIDEMAN_CLAUDE_BIN` | `CLAUDE_CODE_EXECPATH` | Override the `claude` binary used for the insideman |
| `INSIDEMAN_WEB_SEARCH` | unset | Set to `1` to let the insideman search the web (Claude's `WebSearch`, Codex's web search, and Antigravity's `search_web`) |
| `INSIDEMAN_CONTAINER` | unset | Docker container name so `/insideman attach` prints a `docker exec` command |
| `INSIDEMAN_ROUND_TIMEOUT` | `900` | Per-round timeout (seconds) for `replay/` |
| `INSIDEMAN_DEBUG` | unset | Set to `1` to log every hook row to `state/debug-rows.jsonl` |
| `INSIDEMAN_OFF` / `INSIDEMAN_FORCE` | unset | Disable insideman (`1`), or force-enable in `claude -p` for testing (`1`) |

</details>

Use `/insideman parallel on` or `/insideman parallel off` to change the mode in your current Claude Code conversation. `/insideman` shows the effective mode and any pending change. The command keeps the current session's choice on resume. If the reviewer is busy, it finishes its turn first. If the reviewer is attached in another terminal, the switch waits until you leave that terminal.

Codex retains its original subagent tool set on resume, so switching modes starts a new Codex reviewer thread after the old one finishes. The main Claude conversation, note IDs and replies, ledger, standing instructions, goal and queued activity stay in place. The new reviewer receives the current review records and can read the main transcript. The old Codex thread remains on disk, but its full private conversation is not automatically copied into the new thread. A repeated command for the current mode does not replace the reviewer.

For new sessions without a session-local choice, set `INSIDEMAN_CODEX_PARALLEL_REVIEW=1` in your shell or `"INSIDEMAN_CODEX_PARALLEL_REVIEW": "1"` in the `env` object in `~/.claude/settings.json`. An existing reviewer keeps its recorded mode until you change it with the command.

## Architecture & internals

For the full bridge diagram, hook/inbox flow, Codex `app-server` integration, on-disk layout, `/advisor` coexistence, permit mechanics, and known gaps from live runs, see **[docs/architecture.md](docs/architecture.md)**.

## License

MIT. See [LICENSE](LICENSE).
