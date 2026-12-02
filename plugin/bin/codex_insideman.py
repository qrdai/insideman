#!/usr/bin/env python3
"""The Codex insideman's launch settings, shared by bridge.py (resident) and insideman-attach (the user's terminal).

    codex_insideman.py attach <session-dir> <main-cwd>   open the insideman's Codex thread in this terminal

The Codex insideman gets what the Claude insideman gets (bin/insideman-run.sh): its own working folder, read access
everywhere, writes only there and in Claude Code's temp folder, no network for its commands, no GPU, no approvals,
web search, the note tools of notes_mcp.py, and none of the user's own Codex hooks, plugins, connectors, MCP servers
or notify program. Measured on codex-cli 0.172.0:

- notes_mcp.py's tools are refused under approval policy `never` unless its server entry says
  `default_tools_approval_mode = "approve"`.
- A user MCP server is switched off only by the thread's own config (`mcp_servers.<name>.enabled = false`); a `-c`
  on the app-server command line does not reach the thread.
- Features: `--disable` on the app-server command line does reach a thread, but a `features` table in the thread's
  config replaces it, and features it leaves out go back to their defaults (experimentalFeature/list with the
  threadId). So the thread config lists every feature to switch off, and the command line does too.
- A thread keeps the developer instructions it started with: new ones on thread/resume are not applied.

Standard library only (tomllib: Python 3.11+).
"""
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
FEATURES_OFF = ["apps", "hooks", "plugins", "browser_use", "computer_use", "image_generation", "remote_plugin",
                "tool_suggest", "multi_agent_v2"]  # agents.enabled controls the native subagent tools in 0.172
PARALLEL_REVIEW_GUIDANCE = (
    "Parallel review is enabled for this Codex insideman. When independent checks or multi-subagent syntheses "
    "(for example, auditing code or data checks in parallel with research subagent transcripts and saved primary "
    "sources) would benefit from delegation, you may send each to a Codex subagent. Brief subagents to gather "
    "evidence only, without editing the main project, sending notes, answering the user, saving instructions, or "
    "judging the final reply themselves. Have them report their evidence and conclusions to you. Give them narrow, "
    "fresh-context briefs; do not share standing-instruction permits with them. "
    "You are the sole reviewer responsible for all notes, their evidence, rebuttals, replies to the user, and "
    "final-review decisions. Collect and assess the results of any relevant checks before reporting findings or "
    "completing the final review. "
    "Keep simple checks yourself; delegation is optional."
)
# what the insideman needs to run and to reach the user's Codex account; the rest of the main session's environment
# (its messaging socket, CLAUDE* variables, CUDA devices) stays out, as in insideman-run.sh
ENV_KEEP = ["HOME", "USER", "LOGNAME", "PATH", "SHELL", "LANG", "LC_ALL", "TERM", "TMPDIR", "XDG_CONFIG_HOME",
            "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy",
            "http_proxy", "no_proxy", "CODEX_HOME", "OPENAI_API_KEY", "OPENAI_BASE_URL", "NODE_EXTRA_CA_CERTS",
            "SSL_CERT_FILE", "SSL_CERT_DIR"]


def model():
    return os.environ.get("INSIDEMAN_CODEX_MODEL") or "gpt-6.2-astra"


def effort():
    return os.environ.get("INSIDEMAN_CODEX_EFFORT") or "high"


def codex_bin():
    found = os.environ.get("INSIDEMAN_CODEX_BIN") or shutil.which("codex")
    return found or os.path.expanduser("~/.local/bin/codex")


def state_dir(sess_dir):
    return os.path.join(sess_dir, "state", "codex")


def work_dir(sess_dir):
    return os.path.join(sess_dir, "work-codex")


def tmp_root():
    """Claude Code's temp folder, which the Claude insideman's sandbox also lets it write."""
    return os.path.join(os.environ.get("TMPDIR") or "/tmp", f"claude-{os.getuid()}")


def web_search():
    """Off unless INSIDEMAN_WEB_SEARCH=1: a query is a way out for what the insideman has read."""
    return "live" if os.environ.get("INSIDEMAN_WEB_SEARCH") == "1" else "disabled"


def requested_parallel_review(sess_dir):
    """A session-local /insideman parallel choice, if any."""
    try:
        with open(os.path.join(state_dir(sess_dir), "parallel.json"), encoding="utf-8") as f:
            enabled = json.load(f).get("enabled")
        return enabled if isinstance(enabled, bool) else None
    except (OSError, ValueError, AttributeError):
        return None


def thread_record(sess_dir):
    """The designated parent thread, or an empty record when none can be read."""
    try:
        with open(os.path.join(state_dir(sess_dir), "thread.json"), encoding="utf-8") as f:
            record = json.load(f)
        tid = record.get("threadId")
        return record if isinstance(tid, str) and tid else {}
    except (OSError, ValueError, AttributeError):
        return {}


def parallel_review(sess_dir=None):
    """The effective mode for the designated parent, or the requested default for a fresh thread.

    Codex 0.172 keeps the subagent tool set from the original thread on resume. Bind launch settings to the
    recorded mode for resume/attach; records from before parallel review are serial. The resident bridge creates
    a new parent (instead of resuming it) to apply a different requested mode.
    """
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
    return os.environ.get("INSIDEMAN_CODEX_PARALLEL_REVIEW") == "1"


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
    """Whether an existing thread's recorded base-rules hash differs from the current target rules hash."""
    target = target_rules_hash(sess_dir)
    if not target:
        return False
    record = thread_record(sess_dir)
    return bool(record.get("threadId") and record.get("rulesHash") != target)


def check_attach(sess_dir):
    record = thread_record(sess_dir)
    parallel_pending = target_parallel_review(sess_dir) != parallel_review(sess_dir)
    rules_pending = rules_switch_pending(sess_dir)
    handoff_pending = bool(record.get("handoffPending"))
    if handoff_pending or parallel_pending or rules_pending:
        if not parallel_pending and (rules_pending or record.get("handoffReason") == "rules"):
            print(
                "The Codex insideman is updating to the new reviewer rules. Wait for its handoff to finish, then attach again.",
                file=sys.stderr,
            )
        else:
            print("The Codex insideman is changing modes. Wait for its handoff to finish, then attach again.", file=sys.stderr)
        return 1
    return 0


def env():
    out = {k: os.environ[k] for k in ENV_KEEP if os.environ.get(k)}
    out["CUDA_VISIBLE_DEVICES"] = ""
    out["INSIDEMAN_CHILD"] = "1"
    return out


def user_mcp_servers():
    """The MCP servers the user's own Codex config defines: each is switched off for the insideman."""
    home = os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
    path = os.path.join(home, "config.toml")
    if not os.path.exists(path):
        return []
    # fail closed: a config that cannot be read could hold servers the insideman would then inherit
    try:
        import tomllib  # Python 3.11+
    except ImportError:
        raise RuntimeError("the Codex insideman needs Python 3.11 or later (tomllib) to switch off your MCP servers")
    with open(path, "rb") as f:
        servers = tomllib.load(f).get("mcp_servers") or {}
    return [name for name in servers if isinstance(name, str) and name != "notes"]


def notes_server(sess_dir, main_cwd, profile_json, parallel=None):
    args = [os.path.join(HERE, "notes_mcp.py"), sess_dir, main_cwd, profile_json or "", "codex"]
    parallel = parallel_review(sess_dir) if parallel is None else parallel
    if parallel:
        args.append("parent-only")
    return {"command": "python3", "enabled": True,
            "args": args,
            "default_tools_approval_mode": "approve"}


def thread_config(sess_dir, main_cwd, profile_json, parallel=None):
    parallel = parallel_review(sess_dir) if parallel is None else parallel
    servers = {name: {"enabled": False} for name in user_mcp_servers()}
    servers["notes"] = notes_server(sess_dir, main_cwd, profile_json, parallel)
    return {
        "model_reasoning_effort": effort(),
        "web_search": web_search(),
        "notify": [],
        "features": {f: False for f in FEATURES_OFF},
        "agents": {"enabled": parallel},
        "mcp_servers": servers,
        "sandbox_workspace_write": {"writable_roots": [tmp_root()], "exclude_slash_tmp": True,
                                    "exclude_tmpdir_env_var": True, "network_access": False},
    }


def thread_params(sess_dir, main_cwd, profile_json, parallel=None):
    """The thread/start and thread/resume parameters (thread/start adds the developer instructions)."""
    return {"cwd": work_dir(sess_dir), "model": model(), "sandbox": "workspace-write", "approvalPolicy": "never",
            "config": thread_config(sess_dir, main_cwd, profile_json, parallel)}


def app_server_argv(sess_dir=None, parallel=None):
    parallel = parallel_review(sess_dir) if parallel is None else parallel
    argv = [codex_bin(), "app-server", "--listen", "stdio://", "-c", f"agents.enabled={_toml(parallel)}"]
    for f in FEATURES_OFF:
        argv += ["--disable", f]
    return argv


def _toml(value):
    return json.dumps(value, ensure_ascii=False)  # strings, lists of strings and booleans read the same in TOML


def attach_argv(sess_dir, main_cwd, profile_json, thread_id, prompt):
    """`codex resume` with the same model, sandbox, tools and isolation as the resident insideman."""
    cfg = thread_config(sess_dir, main_cwd, profile_json)
    notes = cfg["mcp_servers"]["notes"]
    sw = cfg["sandbox_workspace_write"]
    argv = [codex_bin(), "resume", thread_id, "--no-daemon", "-m", model(), "-s", "workspace-write", "-a", "never",
            "-C", work_dir(sess_dir),
            "-c", f"model_reasoning_effort={_toml(effort())}", "-c", f"web_search={_toml(web_search())}", "-c", "notify=[]",
            "-c", f"agents.enabled={_toml(cfg['agents']['enabled'])}",
            "-c", f"mcp_servers.notes.command={_toml(notes['command'])}",
            "-c", f"mcp_servers.notes.args={_toml(notes['args'])}",
            "-c", 'mcp_servers.notes.default_tools_approval_mode="approve"', "-c", "mcp_servers.notes.enabled=true",
            "-c", f"sandbox_workspace_write.writable_roots={_toml(sw['writable_roots'])}",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
            "-c", "sandbox_workspace_write.network_access=false"]
    for name in user_mcp_servers():
        # a -c path is split at every dot, quoted or not: a server named "corp.jira" cannot be switched off this way
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            raise RuntimeError(f"your Codex MCP server {name!r} cannot be switched off for an attached session (its name "
                               "is not a bare TOML key); rename it to open the Codex insideman's session here")
        argv += ["-c", f"mcp_servers.{name}.enabled=false"]
    for f in FEATURES_OFF:
        argv += ["--disable", f]
    if cfg['agents']['enabled']:
        prompt = f"{prompt}\n\n(From the insideman mod, not the user.)\n{PARALLEL_REVIEW_GUIDANCE}".strip()
    if prompt:
        argv.append(prompt)
    return argv


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "check-attach":
        return check_attach(sys.argv[2])  # preflight before insideman-attach pauses the resident reviewer
    if len(sys.argv) < 4 or sys.argv[1] != "attach":
        print(__doc__, file=sys.stderr)
        return 64
    sess_dir, main_cwd = sys.argv[2], sys.argv[3]
    profile_json = sys.argv[4] if len(sys.argv) > 4 else ""
    try:
        with open(os.path.join(state_dir(sess_dir), "thread.json"), encoding="utf-8") as f:
            record = json.load(f)
            thread_id = record["threadId"]
    except (OSError, ValueError, KeyError):
        print("This Codex insideman has no thread yet: it starts with the main session's next activity.", file=sys.stderr)
        return 1
    if check_attach(sess_dir):  # repeat after the attach has obtained the bridge lock
        return 1
    try:
        with open(os.path.join(HERE, "..", "prompts", "io-attach.md"), encoding="utf-8") as f:
            prompt = "(From the insideman mod, not the user.)\n" + f.read().strip()
    except OSError:
        prompt = ""
    os.chdir(work_dir(sess_dir))
    try:
        argv = attach_argv(sess_dir, main_cwd, profile_json, thread_id, prompt)
    except (RuntimeError, OSError, ValueError) as e:
        print(f"insideman: {e}", file=sys.stderr)
        return 1
    os.execvpe(codex_bin(), argv, env())


if __name__ == "__main__":
    sys.exit(main())
