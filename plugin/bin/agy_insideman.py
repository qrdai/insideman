#!/usr/bin/env python3
"""The Antigravity CLI (`agy`) insideman's launch settings, shared by bridge.py (resident) and insideman-attach.

    agy_insideman.py check-attach <session-dir>                         fail if a handoff/mode switch is pending
    agy_insideman.py attach <session-dir> <main-cwd> [<profile.json>]   open the insideman's agy conversation here

The Antigravity insideman runs in its own working directory (`<session-dir>/work-agy`) with the user's real HOME
(no OAuth token copying), a clean whitelisted environment, `--sandbox`, `--agent insideman-reviewer`, and a
per-session `--settings <session-dir>/state/agy/settings.json` file that:

- uses `agentMode: "accept-edits"` and `toolPermission: "proceed-in-sandbox"` (never `"auto"`, never `command(*)`),
- denies writes to the main workspace, `<work-agy>/.agents`, and `<session-dir>/state`,
- denies `read_url(*)` and `execute_url(*)`,
- denies reading credential directories/files and denies non-`notes` user MCP servers from `~/.gemini/config/mcp_config.json`.

Workspace `.agents/mcp_config.json` attaches `notes_mcp.py` with `"eager": true` on all six note tools, and
`.agents/agents/insideman-reviewer/agent.md` isolates the reviewer (`inheritCustomizations: false`,
`inheritMcp: true`, `commandExecutionPolicy: sandbox`).

Standard library only.
"""
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

MODEL_DEFAULT = "gemini-4-neon"
EFFORT_DEFAULT = "xhigh"
EFFORT_SUFFIX_RE = re.compile(r"-(low|medium|high|xhigh|max)$", re.IGNORECASE)

NOTE_TOOL_NAMES = (
    "send_note",
    "retract_note",
    "resolve_note",
    "final_review_done",
    "reply_to_user",
    "remember_instruction",
)

CREDENTIAL_DIRS = (
    ".ssh",
    ".aws",
    ".azure",
    ".config/gcloud",
    ".config/gh",
    ".kube",
    ".docker",
    ".gnupg",
)
CREDENTIAL_FILES = (
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".git-credentials",
    ".codex/auth.json",
    ".claude/.credentials.json",
    ".claude.json",
    ".claude/settings.json",
    ".gemini/antigravity-cli/antigravity-oauth-token",
)

AGY_PARALLEL_REVIEW_GUIDANCE = (
    "Parallel review is enabled for this Antigravity insideman. When larger multi-file checks, independent "
    "investigations, or multi-subagent syntheses (for example, auditing code or data checks in parallel with "
    "research subagent transcripts and saved primary sources) would benefit from delegation, define a reusable "
    "read-only worker subagent once with `define_subagent` (`Name=\"reviewer_worker\"`, `EnableMCPTools=false`, "
    "`EnableWriteTools=true`, `EnableSubagentTools=false`, `Description=\"Read-only evidence-gathering reviewer "
    "worker\"`, and a `SystemPrompt` telling it to inspect files, diffs, git history, logs, and transcripts via "
    "`read_file` and sandboxed `run_command`, never edit the main project, never attempt to send notes or answer "
    "the user, and return concrete verified evidence via `send_message`), then invoke `reviewer_worker` via "
    "`invoke_subagent`. Give workers narrow, fresh-context briefs; do not share standing-instruction permits with "
    "them. Once you collect their evidence, terminate finished workers with `manage_subagents` (`Action=\"kill\"` "
    "or `\"kill_all\"`) so the turn completes cleanly. You are the sole reviewer responsible for all notes, their "
    "evidence, rebuttals, replies to the user, and final-review decisions. Collect and assess the results of any "
    "relevant checks before reporting findings or completing the final review. Keep simple checks yourself; "
    "delegation is optional."
)

AGY_PARALLEL_WEB_SEARCH_GUIDANCE = (
    "Web search is enabled for this session: both you and `reviewer_worker` subagents may use `search_web` "
    "to spot-check high-stakes external claims when no primary source is on disk."
)

# Whitelisted environment: keep real HOME and agy/Vertex/Gemini auth plus standard locale/proxy variables,
# while stripping Claude Code / Codex / messaging variables and disabling GPU access and auto-updates.
ENV_KEEP = [
    "HOME",
    "USER",
    "LOGNAME",
    "PATH",
    "SHELL",
    "LANG",
    "LC_ALL",
    "TERM",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "NO_PROXY",
    "https_proxy",
    "http_proxy",
    "no_proxy",
    "NODE_EXTRA_CA_CERTS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "AGY_CLI_MODEL_API_MAX_RETRIES",
    "GEMINI_API_KEY",
    "AGY_ADC_AUTH",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
]


def agy_bin():
    found = os.environ.get("INSIDEMAN_AGY_BIN") or shutil.which("agy")
    if found:
        return found
    for candidate in ("~/.gemini/antigravity-cli/bin/agy", "~/.local/bin/agy"):
        expanded = os.path.expanduser(candidate)
        if os.path.exists(expanded):
            return expanded
    return os.path.expanduser("~/.gemini/antigravity-cli/bin/agy")


def _split_model_suffix(model_name):
    """Split trailing `-(low|medium|high|xhigh|max)` suffix unless the model is an orchestrator."""
    m = (model_name or "").strip()
    if not m or m.lower().startswith("gemini-pro-orchestrator"):
        return m, None
    match = EFFORT_SUFFIX_RE.search(m)
    if not match:
        return m, None
    base = m[:match.start()]
    return (base or m), match.group(1).lower()


def resolve_env_model_effort():
    """Resolve `(model, effort)` from `INSIDEMAN_AGY_MODEL` and `INSIDEMAN_AGY_EFFORT`.

    - Explicit `INSIDEMAN_AGY_EFFORT=""` (env key present and empty): omit `--effort` (`""`), keep model slug as-is.
    - Explicit non-empty `INSIDEMAN_AGY_EFFORT`: use it (omitted for `gemini-pro-orchestrator*`), stripping any suffix from model.
    - Unset `INSIDEMAN_AGY_EFFORT`: if `INSIDEMAN_AGY_MODEL` has an effort suffix (e.g. `gemini-4-carbon-high`),
      derive `(base, suffix)`; if it is `gemini-pro-orchestrator*`, use `""`; otherwise default to `EFFORT_DEFAULT`.
    """
    raw_model = (os.environ.get("INSIDEMAN_AGY_MODEL") or "").strip()
    effort_present = "INSIDEMAN_AGY_EFFORT" in os.environ
    raw_effort = (os.environ.get("INSIDEMAN_AGY_EFFORT") or "").strip().lower()
    if effort_present:
        m = raw_model or MODEL_DEFAULT
        if m.lower().startswith("gemini-pro-orchestrator"):
            return m, ""
        if not raw_effort:
            return m, ""
        base, _ = _split_model_suffix(m)
        return base, raw_effort
    if not raw_model:
        return MODEL_DEFAULT, EFFORT_DEFAULT
    if raw_model.lower().startswith("gemini-pro-orchestrator"):
        return raw_model, ""
    base, suffix = _split_model_suffix(raw_model)
    return base, (suffix or EFFORT_DEFAULT)


def model():
    return resolve_env_model_effort()[0]


def effort():
    return resolve_env_model_effort()[1]


def normalize_model_effort(model_name, effort_name):
    """Return `(cli_model, cli_effort)` safe for `agy 1.5.20+`.

    - Passing `--model <base>-<effort>` together with `--effort <effort>` errors in `agy`
      (`conflicts with --effort=...`), so strip any trailing `-(low|medium|high|xhigh|max)` suffix
      from `model_name` whenever an effort is supplied.
    - If `effort_name` is empty/None, pass `model_name` as-is without `--effort`.
    - `gemini-pro-orchestrator*` models reject `--effort`, so always omit `--effort` for them.
    """
    m = (model_name or "").strip() or MODEL_DEFAULT
    e = (effort_name or "").strip().lower() if isinstance(effort_name, str) else ""
    if m.lower().startswith("gemini-pro-orchestrator"):
        return m, None
    if not e:
        return m, None
    base = EFFORT_SUFFIX_RE.sub("", m)
    return (base or m), e


def state_dir(sess_dir):
    return os.path.join(sess_dir, "state", "agy")


def work_dir(sess_dir):
    return os.path.join(sess_dir, "work-agy")


def settings_path(sess_dir):
    return os.path.join(state_dir(sess_dir), "settings.json")


def web_search():
    """Off unless INSIDEMAN_WEB_SEARCH=1: a query is a way out for what the insideman has read."""
    return os.environ.get("INSIDEMAN_WEB_SEARCH") == "1"


def requested_parallel_review(sess_dir):
    """A session-local /insideman parallel choice, if any."""
    try:
        with open(os.path.join(state_dir(sess_dir), "parallel.json"), encoding="utf-8") as f:
            enabled = json.load(f).get("enabled")
        return enabled if isinstance(enabled, bool) else None
    except (OSError, ValueError, AttributeError):
        return None


def thread_record(sess_dir):
    """The designated parent conversation record, or an empty dict when none can be read."""
    try:
        with open(os.path.join(state_dir(sess_dir), "thread.json"), encoding="utf-8") as f:
            record = json.load(f)
        tid = record.get("threadId")
        return record if isinstance(tid, str) and tid else {}
    except (OSError, ValueError, AttributeError):
        return {}


def parallel_review(sess_dir=None):
    """The effective mode for the designated parent conversation, or the requested default for a fresh one."""
    if sess_dir is not None:
        try:
            with open(os.path.join(state_dir(sess_dir), "thread.json"), encoding="utf-8") as f:
                record = json.load(f)
            thread_id = record.get("threadId")
            return bool(isinstance(thread_id, str) and thread_id and record.get("parallelReview") is True)
        except FileNotFoundError:
            chosen = requested_parallel_review(sess_dir)
            if chosen is not None:
                return chosen
        except (OSError, ValueError, AttributeError):
            return False
    return os.environ.get("INSIDEMAN_AGY_PARALLEL_REVIEW") == "1"


def target_parallel_review(sess_dir):
    chosen = requested_parallel_review(sess_dir)
    return parallel_review(sess_dir) if chosen is None else chosen


def target_rules_hash(sess_dir):
    """The short SHA-256 hash of the base reviewer rules last written for this session, if any."""
    try:
        with open(os.path.join(state_dir(sess_dir), "rules.json"), encoding="utf-8") as f:
            value = json.load(f).get("rulesHash")
        return value if isinstance(value, str) and value else None
    except (OSError, ValueError, AttributeError):
        return None


def rules_switch_pending(sess_dir):
    """Whether an existing conversation's recorded rulesHash differs from the current target rulesHash."""
    target = target_rules_hash(sess_dir)
    if not target:
        return False
    record = thread_record(sess_dir)
    return bool(record.get("threadId") and record.get("rulesHash") != target)


def switch_pending(sess_dir):
    return target_parallel_review(sess_dir) != parallel_review(sess_dir) or rules_switch_pending(sess_dir)


def check_attach(sess_dir):
    record = thread_record(sess_dir)
    parallel_pending = target_parallel_review(sess_dir) != parallel_review(sess_dir)
    rules_pending = rules_switch_pending(sess_dir)
    handoff_pending = bool(record.get("handoffPending"))
    if handoff_pending or parallel_pending or rules_pending:
        if not parallel_pending and (rules_pending or record.get("handoffReason") == "rules"):
            print(
                "The Antigravity insideman is updating to the new reviewer rules. Wait for its handoff to finish, then attach again.",
                file=sys.stderr,
            )
        elif not parallel_pending and not rules_pending and record.get("handoffReason") == "runaway":
            print(
                "The Antigravity insideman is resetting its conversation after a runaway or stalled turn. Wait for its handoff to finish, then attach again.",
                file=sys.stderr,
            )
        else:
            print(
                "The Antigravity insideman is changing modes. Wait for its handoff to finish, then attach again.",
                file=sys.stderr,
            )
        return 1
    return 0


def env():
    out = {k: os.environ[k] for k in ENV_KEEP if os.environ.get(k)}
    out["CUDA_VISIBLE_DEVICES"] = ""
    out["INSIDEMAN_CHILD"] = "1"
    out["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return out


def user_mcp_servers(home=None):
    """Non-'notes' MCP server names in ~/.gemini/config/mcp_config.json, denied via settings.json.

    An absent or empty/whitespace-only file has no servers; a non-empty unreadable or malformed file fails
    closed so user MCP servers are never silently inherited by the reviewer.
    """
    base = home or os.environ.get("HOME") or os.path.expanduser("~")
    path = os.path.join(base, ".gemini", "config", "mcp_config.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except OSError as e:
        raise RuntimeError(f"cannot read Antigravity MCP config {path}: {e}") from e
    if not raw.strip():
        return []
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise RuntimeError(f"cannot parse Antigravity MCP config {path}: {e}") from e
    if not isinstance(data, dict):
        raise RuntimeError(f"invalid Antigravity MCP config {path}: root must be a JSON object")
    servers = data.get("mcpServers")
    if servers is None:
        return []
    if not isinstance(servers, dict):
        raise RuntimeError(f"invalid Antigravity MCP config {path}: mcpServers must be a JSON object")
    return sorted(name for name in servers if isinstance(name, str) and name and name != "notes")


def _dedupe(items):
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def settings_dict(
    sess_dir,
    main_cwd,
    home=None,
    real_home=None,
    claude_cfg=None,
    codex_home=None,
    google_credentials=None,
    user_servers=None,
):
    """Build `<sess_dir>/state/agy/settings.json` for `--settings`."""
    primary_home = (home or os.environ.get("HOME") or os.path.expanduser("~")).rstrip("/")
    homes = _dedupe([primary_home, (real_home or "").rstrip("/")])
    cfg = (claude_cfg or os.environ.get("CLAUDE_CONFIG_DIR") or (f"{primary_home}/.claude" if primary_home else "")).rstrip("/")
    c_home = (codex_home or os.environ.get("CODEX_HOME") or (f"{primary_home}/.codex" if primary_home else "")).rstrip("/")
    g_creds = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "") if google_credentials is None else google_credentials
    work = work_dir(sess_dir).rstrip("/")
    state_root = os.path.join(sess_dir, "state").rstrip("/")

    deny = []
    if main_cwd:
        deny.append(f"write_file({main_cwd.rstrip('/')})")
    deny.extend([
        f"write_file({work}/.agents)",
        f"write_file({state_root})",
        "read_url(*)",
        "execute_url(*)",
    ])

    cred_paths = []
    for h in homes:
        for rel in CREDENTIAL_DIRS:
            cred_paths.append(f"{h}/{rel}")
        for rel in CREDENTIAL_FILES:
            cred_paths.append(f"{h}/{rel}")
    if cfg:
        for rel in (".credentials.json", "settings.json", ".claude.json", "insideman/settings"):
            cred_paths.append(f"{cfg}/{rel}")
    if c_home:
        cred_paths.append(f"{c_home}/auth.json")
    if g_creds:
        cred_paths.append(g_creds)
    if main_cwd:
        cred_paths.append(f"{main_cwd.rstrip('/')}/.env")

    for path in _dedupe(cred_paths):
        deny.append(f"read_file({path})")

    servers = user_mcp_servers(primary_home) if user_servers is None else user_servers
    for name in servers:
        if name and name != "notes":
            deny.append(f"mcp({name}/*)")

    return {
        "agentMode": "accept-edits",
        "toolPermission": "proceed-in-sandbox",
        "enableTerminalSandbox": True,
        "allowNonWorkspaceAccess": False,
        "disableSlashCommands": True,
        "permissions": {
            "allow": ["read_file(*)", "mcp(notes/*)"],
            "deny": _dedupe(deny),
        },
    }


def mcp_config_dict(sess_dir, main_cwd, profile_json, parallel=None):
    """Build `<work-agy>/.agents/mcp_config.json` attaching `notes_mcp.py` with eager tools."""
    parallel = parallel_review(sess_dir) if parallel is None else parallel
    args = [os.path.join(HERE, "notes_mcp.py"), sess_dir, main_cwd, profile_json or "", "agy"]
    if parallel:
        args.append("parent-only")
    return {
        "mcpServers": {
            "notes": {
                "command": "python3",
                "args": args,
                "tools": {name: {"eager": True} for name in NOTE_TOOL_NAMES},
            }
        }
    }


def reviewer_tools(parallel=False, search=False):
    tools = ["read_file", "run_command", "manage_task"]
    if search:
        tools.append("search_web")
    if parallel:
        tools.extend(["invoke_subagent", "define_subagent", "manage_subagents", "send_message"])
    return tools


def render_reviewer_agent(system_body, parallel=False, search=False):
    """Render `<work-agy>/.agents/agents/insideman-reviewer/agent.md`."""
    tools_yaml = "\n".join(f"  - {t}" for t in reviewer_tools(parallel=parallel, search=search))
    body = system_body.rstrip()
    if parallel:
        guidance = AGY_PARALLEL_REVIEW_GUIDANCE
        if search:
            guidance = f"{guidance}\n\n{AGY_PARALLEL_WEB_SEARCH_GUIDANCE}"
        if AGY_PARALLEL_REVIEW_GUIDANCE not in body:
            body = f"{body}\n\n## Parallel review\n\n{guidance}"
        elif search and AGY_PARALLEL_WEB_SEARCH_GUIDANCE not in body:
            body = f"{body}\n\n{AGY_PARALLEL_WEB_SEARCH_GUIDANCE}"
    return (
        "---\n"
        "name: insideman-reviewer\n"
        "description: Insideman read-only reviewer for the main Claude Code session\n"
        "mainAgent: true\n"
        "subagent: false\n"
        "inheritCustomizations: false\n"
        "inheritMcp: true\n"
        "commandExecutionPolicy: sandbox\n"
        "tools:\n"
        f"{tools_yaml}\n"
        "---\n\n"
        f"{body}\n"
    )


def _write_atomic(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)


def write_workspace_config(sess_dir, main_cwd, profile_json="", parallel=None, search=None, system_body=None):
    """Write fresh `settings.json`, `.agents/mcp_config.json`, and `insideman-reviewer/agent.md`.

    Static `.agents/agents/reviewer-worker/agent.md` is intentionally not written because `agy 1.5.21` hides
    static custom subagents under `inheritCustomizations: false`; parallel mode instead uses `define_subagent`
    + `invoke_subagent`. Any legacy `reviewer-worker/agent.md` left from an earlier run is cleaned up.
    """
    parallel = parallel_review(sess_dir) if parallel is None else parallel
    search = web_search() if search is None else search
    if system_body is None:
        sys_path = os.path.join(state_dir(sess_dir), "system.md")
        with open(sys_path, encoding="utf-8") as f:
            system_body = f.read()

    work = work_dir(sess_dir)
    os.makedirs(work, exist_ok=True)

    settings = settings_dict(sess_dir, main_cwd)
    _write_atomic(settings_path(sess_dir), json.dumps(settings, indent=2, ensure_ascii=False) + "\n")

    mcp_cfg = mcp_config_dict(sess_dir, main_cwd, profile_json, parallel=parallel)
    _write_atomic(
        os.path.join(work, ".agents", "mcp_config.json"),
        json.dumps(mcp_cfg, indent=2, ensure_ascii=False) + "\n",
    )

    reviewer_path = os.path.join(work, ".agents", "agents", "insideman-reviewer", "agent.md")
    _write_atomic(reviewer_path, render_reviewer_agent(system_body, parallel=parallel, search=search))

    worker_path = os.path.join(work, ".agents", "agents", "reviewer-worker", "agent.md")
    try:
        os.remove(worker_path)
    except FileNotFoundError:
        pass
    try:
        os.rmdir(os.path.dirname(worker_path))
    except OSError:
        pass


def stream_argv(sess_dir, thread_id=None, model_name=None, effort_name=None):
    """Build `agy` argv for headless resident `stream-json` mode."""
    base_model, norm_effort = normalize_model_effort(
        model() if model_name is None else model_name,
        effort() if effort_name is None else effort_name,
    )
    argv = [
        agy_bin(),
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--model",
        base_model,
    ]
    if norm_effort:
        argv += ["--effort", norm_effort]
    argv += [
        "--agent",
        "insideman-reviewer",
        "--sandbox",
        "--settings",
        settings_path(sess_dir),
    ]
    if thread_id:
        argv += ["--conversation", thread_id]
    return argv


def attach_argv(sess_dir, thread_id, prompt="", model_name=None, effort_name=None):
    """Build `agy -r <threadId>` argv with the same sandbox, settings, agent, model, and effort."""
    base_model, norm_effort = normalize_model_effort(
        model() if model_name is None else model_name,
        effort() if effort_name is None else effort_name,
    )
    argv = [
        agy_bin(),
        "-r",
        thread_id,
        "--agent",
        "insideman-reviewer",
        "--sandbox",
        "--settings",
        settings_path(sess_dir),
        "--model",
        base_model,
    ]
    if norm_effort:
        argv += ["--effort", norm_effort]
    if prompt:
        argv += ["-i", prompt]
    return argv


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "check-attach":
        return check_attach(sys.argv[2])
    if len(sys.argv) < 4 or sys.argv[1] != "attach":
        print(__doc__, file=sys.stderr)
        return 64
    sess_dir, main_cwd = sys.argv[2], sys.argv[3]
    profile_json = sys.argv[4] if len(sys.argv) > 4 else ""
    record = thread_record(sess_dir)
    thread_id = record.get("threadId")
    if not thread_id:
        print(
            "This Antigravity insideman has no conversation yet: it starts with the main session's next activity.",
            file=sys.stderr,
        )
        return 1
    if check_attach(sess_dir):
        return 1
    try:
        write_workspace_config(sess_dir, main_cwd, profile_json, parallel=parallel_review(sess_dir))
    except (RuntimeError, OSError, ValueError) as e:
        print(f"insideman: {e}", file=sys.stderr)
        return 1
    try:
        with open(os.path.join(HERE, "..", "prompts", "io-attach.md"), encoding="utf-8") as f:
            prompt = "(From the insideman mod, not the user.)\n" + f.read().strip()
    except OSError:
        prompt = ""
    os.chdir(work_dir(sess_dir))
    argv = attach_argv(sess_dir, thread_id, prompt)
    os.execvpe(agy_bin(), argv, env())


if __name__ == "__main__":
    sys.exit(main())
