#!/usr/bin/env python3
"""Keeps one insideman session alive and connects it to the mod.

    bridge.py <session-dir> <insideman-session-id> <new|resume> <main-cwd> <owner> [claude|codex|agy]

- Backend claude (the default): runs the insideman as a long-lived `claude -p --input-format stream-json` process
  (through insideman-run.sh with INSIDEMAN_STREAM=1) and keeps its stdin open. Its records are in
  <session-dir>/state/.
- Backend codex: runs `codex app-server` over stdio (bin/codex_insideman.py has its settings) with one thread per main
  session, kept in <session-dir>/state/codex/thread.json; its records are in <session-dir>/state/codex/. A message
  while the thread is idle starts a turn (turn/start); one while a turn runs joins it (turn/steer). The insideman-id
  argument is not used (the literal `codex`).
- Backend agy: runs `agy --input-format stream-json --output-format stream-json` (bin/agy_insideman.py has its
  settings) with one conversation per main session, kept in <session-dir>/state/agy/thread.json; its records are in
  <session-dir>/state/agy/. Turns run sequentially: while a turn is busy, pending inbox activity waits and coalesces
  into the next turn once `result` arrives. The insideman-id argument is not used (the literal `agy`).
- The mod cannot write to this process's stdin (its spawn closes it), so the mod drops messages as JSON files in
  <state>/inbox/, named <ms>-<seq>-<owner>.json, where owner is the main Claude Code process's pid.
  Each holds {"type": "activity", "text": ...}, {"type": "restart"} or {"type": "stop"}. They are taken in name
  order. An activity file moves to inbox/sent/ when written to the insideman and is deleted once a turn of the
  insideman has ended after it; if the insideman dies first, it goes back to the inbox and is sent again.
- Writes events for the mod to stdout, one JSON object per line:
  ready, tool (a successful call of one of the insideman's note tools), turn_end, compacted, exit, failed, busy, log.
- Keeps <state>/bridge-status.json current (busy, last output, writes no turn has ended after) for
  bin/wait-insideman.py, which the mod's sync hooks run to wait for the insideman.

A message written while the insideman is mid-turn is absorbed at its next tool boundary, as Claude Code does for any
session; one written while it is idle starts a turn. So the insideman keeps its own pace. Standard library only.
"""
import fcntl
import hashlib
import json
import re
import os
import secrets
import select
import signal
import subprocess
import sys
import threading
import time

NOTE_TOOLS = {
    "mcp__notes__send_note": "send_note",
    "mcp__notes__retract_note": "retract_note",
    "mcp__notes__resolve_note": "resolve_note",
    "mcp__notes__final_review_done": "final_review_done",
    "mcp__notes__reply_to_user": "reply_to_user",
    "mcp__notes__remember_instruction": "remember_instruction",
    "mcp_notes_send_note": "send_note",
    "mcp_notes_retract_note": "retract_note",
    "mcp_notes_resolve_note": "resolve_note",
    "mcp_notes_final_review_done": "final_review_done",
    "mcp_notes_reply_to_user": "reply_to_user",
    "mcp_notes_remember_instruction": "remember_instruction",
}
NOTE_TOOL_NAMES = frozenset(NOTE_TOOLS.values())
MAX_START_FAILURES = 5  # in a row: the bridge gives up and reports it
RESTART_WAIT_S = 900  # a restart (new prompt or model) lets the insideman finish what it took in, a final review included
HANDOFF_ACK_RETRY_S = 10  # time for the mod's serialized event handler to write the context snapshot
AGY_START_TIMEOUT_DEFAULT = 60.0  # seconds to wait for agy `init` before terminating a hung startup
AGY_TURN_TIMEOUT_DEFAULT = 900.0  # seconds of silence during an active agy turn before terminating to recover
AGY_NON_TOOL_TIMEOUT_DEFAULT = 300.0  # seconds of continuous non-tool generation before rotating to a fresh conversation
AGY_MAX_TEXT_CHARS_DEFAULT = 4000  # max plain assistant text chars in one non-tool segment before rotating
AGY_MAX_RUNAWAY_ROTATIONS = 3  # max consecutive runaway-triggered rotations without a clean completed turn
AGY_RUNAWAY_MARKER_RE = re.compile(r"<USER_REQUEST>|(?:\A|\r?\n)# Main session activity\s*·")
AGY_ACTIVE_STATES = frozenset({"ACTIVE", "RUNNING", "PENDING", "IN_PROGRESS"})

out_lock = threading.RLock()
mod_dead = threading.Event()


def emit(event, **fields):
    fields["event"] = event
    if mod_dead.is_set():
        return
    try:
        with out_lock:
            sys.stdout.write(json.dumps(fields, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    except (BrokenPipeError, ValueError, OSError):
        mod_dead.set()  # the main loop stops the insideman properly; never exit from here


def mod_gone():
    """The mod's end of our stdout is closed (a reload or the main session's exit): poll reports an error."""
    if mod_dead.is_set():
        return True
    try:
        p = select.poll()
        p.register(sys.stdout.fileno(), select.POLLERR | select.POLLHUP)
        return any(ev & (select.POLLERR | select.POLLHUP) for _, ev in p.poll(0))
    except (OSError, ValueError):
        return True


MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@\[\]-]{0,255}")  # Bedrock ARNs, Vertex names with @


def chosen_model(state):
    """The model and effort this session chose for the insideman (/insideman model): <state>/model.json, read at each start
    of the insideman, so a `restart` message puts a new choice into effect after its current turn."""
    try:
        with open(os.path.join(state, "model.json"), encoding="utf-8") as f:
            m = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: m[k] for k in ("model", "effort") if isinstance(m.get(k), str) and MODEL_RE.fullmatch(m[k])}


def attached_pid(state):
    """The pid of a live insideman-attach that has the insideman's session open (state/attached), or 0."""
    try:
        with open(os.path.join(state, "attached")) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return 0
    return pid if pid_alive(pid) else 0


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class Insideman:
    has_handoff = False
    backend_name = "claude"
    sequential = False

    def __init__(self, sess_dir, state, insideman_id, mode, main_cwd, lock_fd, sent_dir, inbox):
        self.sess_dir, self.state, self.insideman_id, self.mode, self.main_cwd = sess_dir, state, insideman_id, mode, main_cwd
        self.lock_fd, self.sent_dir, self.inbox = lock_fd, sent_dir, inbox
        self.here = os.path.dirname(os.path.abspath(__file__))
        self.proc = None
        self.pending = {}  # tool_use id -> (name, input), forwarded once its result succeeds
        self.busy = False
        self.ready = False
        self.last_output = time.time()
        self.start_failures = 0
        self.retry_at = 0.0
        self.sent = []  # (path in sent/, time written): deleted once a turn has ended after them
        self.state_lock = threading.Lock()
        self.started_at = 0.0
        self.last_write_at = 0.0
        self.last_result_at = 0.0
        self.unprocessed = []  # times of writes that no turn has been seen to end after (see confirm)

    def start(self):
        env = dict(os.environ, INSIDEMAN_STREAM="1")
        chosen = chosen_model(self.state)  # insideman-run.sh reads these
        if chosen.get("model"):
            env["INSIDEMAN_MODEL"] = chosen["model"]
        if chosen.get("effort"):
            env["INSIDEMAN_EFFORT"] = chosen["effort"]
        # One locked step: what the previous process took and did not see through goes back to the inbox, the state
        # is reset for this process, and the process is swapped. Its reader checks and acts under this lock too, so it
        # leaves the new process's sends and state alone.
        # pass_fds: the insideman process holds the session lock too, so it stays locked until the insideman has
        # really exited, even when this bridge is killed while the insideman finishes a turn
        with self.state_lock:
            self.requeue_locked()
            self.ready = False
            self.busy = False
            self.last_write_at = self.last_result_at = 0.0  # this process's own writes and turns
            self.unprocessed = []
            self.proc = subprocess.Popen(
                ["/bin/bash", os.path.join(self.here, "insideman-run.sh"), self.sess_dir, self.insideman_id, self.mode,
                 self.main_cwd],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, bufsize=1,
                pass_fds=[self.lock_fd])
        self.started_at = time.time()
        threading.Thread(target=self.read_stdout, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self.read_stderr, args=(self.proc,), daemon=True).start()

    def read_stderr(self, proc):
        tail = []
        for line in proc.stderr:
            tail = (tail + [line.rstrip()])[-20:]
        proc.wait()
        if tail and proc.returncode not in (0, None):
            emit("log", text="insideman stderr: " + " | ".join(tail)[-1500:])

    def read_stdout(self, proc):
        # Once start() has replaced this process, what is left of its output is still read (a note it sent is real),
        # but nothing of its turns counts: busy, ready, results and confirmations belong to the new process.
        for line in proc.stdout:
            with self.state_lock:
                if proc is self.proc:
                    self.last_output = time.time()
            try:
                d = json.loads(line)
            except ValueError:
                continue
            t = d.get("type")
            if t == "system" and d.get("subtype") == "init":
                with self.state_lock:
                    became = proc is self.proc and not self.ready
                    if became:
                        self.ready = True
                        self.mode = "resume"  # the session exists now: every later start continues it
                if became:
                    emit("ready", session_id=d.get("session_id"))
            elif t == "system" and d.get("subtype") == "compact_boundary":
                emit("compacted")
            elif t == "assistant":
                with self.state_lock:
                    if proc is self.proc:
                        self.busy = True
                for b in (d.get("message") or {}).get("content") or []:
                    if b.get("type") == "tool_use" and b.get("name") in NOTE_TOOLS:
                        self.pending[b.get("id")] = (NOTE_TOOLS[b["name"]], b.get("input") or {})
            elif t == "user":
                content = (d.get("message") or {}).get("content")
                for b in content if isinstance(content, list) else []:
                    if b.get("type") == "tool_result" and b.get("tool_use_id") in self.pending:
                        name, args = self.pending.pop(b["tool_use_id"])
                        if not b.get("is_error"):
                            emit("tool", name=name, input=args)
            elif t == "result":
                with self.state_lock:  # start() swaps the process under it: checked and applied as one step
                    if proc is not self.proc:
                        continue
                    self.busy = False
                    self.last_result_at = time.time()
                    # what was written just before the turn ended may not have been taken in (as confirm() has it)
                    self.unprocessed = [w for w in self.unprocessed if w > self.last_result_at - 2]
                    self.start_failures = 0  # a turn completed: the insideman works
                    self.confirm_locked(time.time())
                write_status(self.state, self)  # a waiting hook learns it at once
                emit("turn_end", cost=d.get("total_cost_usd"), is_error=bool(d.get("is_error")),
                     subtype=d.get("subtype"), turns=d.get("num_turns"))
        code = proc.wait()
        with self.state_lock:  # with start(), which swaps self.proc under it: our check and requeue are one step
            if proc is not self.proc:
                return
            self.busy = False
            self.requeue_locked()  # what it had not finished with goes back to the inbox
        if getattr(proc, "planned", False):  # we closed it: not a failure
            pass
        elif not self.ready or time.time() - self.started_at < 30:  # failed to start, or died right after
            self.start_failures += 1
            self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
        emit("exit", code=code, ready=self.ready, planned=bool(getattr(proc, "planned", False)))

    def confirm_locked(self, now):
        """A turn ended: what was written more than 2 s before it has been taken in. The caller holds state_lock."""
        keep = []
        for path, at in self.sent:
            if at < now - 2:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            else:
                keep.append((path, at))
        self.sent = keep

    def taken(self, path):
        """The message from inbox path was taken in by a turn that has ended (the user's own /insideman message, alone
        in its turn): confirmed now, so neither a restart's requeue nor the 2-second rule keeps it."""
        name = os.path.basename(path)
        with self.state_lock:
            for moved, at in [s for s in self.sent if os.path.basename(s[0]) == name]:
                self.sent.remove((moved, at))
                self.unprocessed = [w for w in self.unprocessed if w != at]
                try:
                    os.remove(moved)
                except FileNotFoundError:
                    pass

    def requeue_locked(self):
        """requeue() for a caller that holds state_lock."""
        for path, _ in self.sent:
            try:
                os.replace(path, os.path.join(self.inbox, os.path.basename(path)))
            except FileNotFoundError:
                pass
        self.sent = []

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def can_start(self):
        return time.time() >= self.retry_at

    def send(self, path, text):
        """Writes one activity message; the file moves to sent/ until a turn ends after it."""
        if not self.alive():
            if self.can_start():
                self.start()  # it requeued what the last process left: the next pass sends the oldest message first
            return False
        msg = {"type": "user", "message": {"role": "user", "content": text}}
        # recorded before the write: a turn that takes it can end (and its result be read) before write() returns
        # registered and recorded before the write: the insideman may take it, end its turn or exit before write()
        # returns, and the reader then confirms or requeues what it finds in sent/
        moved = os.path.join(self.sent_dir, os.path.basename(path))
        os.replace(path, moved)
        with self.state_lock:
            before = self.last_write_at
            written = self.last_write_at = time.time()
            self.sent.append((moved, written))
            self.unprocessed.append(written)
            self.busy = True
        try:
            self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError):
            with self.state_lock:
                self.sent = [s for s in self.sent if s[0] != moved]
                self.unprocessed = [w for w in self.unprocessed if w != written]  # this write only
                self.last_write_at, self.busy = before, False  # it is gone or going: nothing runs
            try:
                os.replace(moved, path)  # back to the inbox (unless the reader's requeue has already moved it)
            except FileNotFoundError:
                pass
            return False
        return True

    def quiet(self, seconds):
        """Idle: no turn running, no output for a while, and a turn ended after the last write. (What was written
        just before that turn ended may still be unconfirmed: on exit it goes back to the inbox, sent again at worst.)"""
        return (not self.busy and time.time() - self.last_output > seconds
                and (self.last_write_at == 0 or self.last_result_at > self.last_write_at))

    def close(self, wait=60):
        """Ends the insideman after its current turn: closing stdin is how a stream-json run is told to finish.
        What it had not been seen to take in goes back to the inbox when it exits."""
        if not self.alive():
            return
        self.proc.planned = True
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def tid_started(answer):
    """The turn id in an answer to turn/start (a turn/steer answer has none)."""
    return ((answer.get("result") or {}).get("turn") or {}).get("id")


class CodexInsideman:
    """The insideman as a Codex app-server thread (JSON-RPC over stdio, one JSON object per line).

    The same face to the main loop as Insideman: start, send, alive, can_start, quiet, close, and the fields
    write_status reads. Calls to the app-server are answered by id; the reader thread hands each answer to the call
    waiting for it. Server requests (approvals, questions) are declined: nobody answers for the insideman, and its note
    tools need no approval (bin/codex_insideman.py sets default_tools_approval_mode)."""

    has_handoff = True
    backend_name = "codex"
    sequential = False

    def __init__(self, sess_dir, state, main_cwd, lock_fd, sent_dir, inbox):
        import codex_insideman  # beside this file
        self.cc = codex_insideman
        self.parallel_review = self.cc.parallel_review(sess_dir)
        initial_record = self.cc.thread_record(sess_dir)
        self.awaiting_handoff = bool(initial_record.get("handoffPending"))
        self.handoff_token = None
        self.handoff_prior = None
        self.handoff_reason = initial_record.get("handoffReason") if self.awaiting_handoff else None
        self.handoff_at = 0.0
        self.handoff_requests = 0
        self.sess_dir, self.state, self.main_cwd = sess_dir, state, main_cwd
        self.lock_fd, self.sent_dir, self.inbox = lock_fd, sent_dir, inbox
        prof = os.environ.get("INSIDEMAN_PROFILE") or ""
        self.profile_json = os.path.join(prof, "profile.json") if prof and os.path.isfile(os.path.join(prof, "profile.json")) else ""
        self.proc = None
        self.busy = False
        self.ready = False
        self.thread_id = None
        self.turn_id = None
        self.done_turns = []  # turns seen to complete, so a late answer to turn/start does not reopen one
        self.failed_turns = set()
        self.last_output = time.time()
        self.start_failures = 0
        self.retry_at = 0.0
        self.sent = []  # (path in sent/, turn id): deleted once that turn has completed
        self.state_lock = threading.Lock()  # sent, turn state, pending calls
        self.write_lock = threading.Lock()  # the app-server's stdin: the main loop and the reader thread both write
        self.calls = {}  # request id -> [Event, answer]
        self.next_id = 0
        self.started_at = 0.0
        self.last_write_at = 0.0
        self.last_result_at = 0.0
        self.unprocessed = []  # the turn ids of messages written and not yet seen through to their turn's end
        self.tokens = None
        self.gen = 0  # the app-server process's generation: a send that straddles its exit records nothing
        # the model and effort the environment gave this bridge, under any the session chooses (model.json)
        self.env_model = {k: os.environ.get(k) for k in ("INSIDEMAN_CODEX_MODEL", "INSIDEMAN_CODEX_EFFORT")}

    def thread_file(self):
        return os.path.join(self.state, "thread.json")

    def switch_pending(self):
        target = self.cc.target_parallel_review(self.sess_dir)
        return (target != self.parallel_review
                or target != self.cc.parallel_review(self.sess_dir)
                or self.cc.rules_switch_pending(self.sess_dir))

    def write_thread_record(self, record):
        tmp = self.thread_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f)
        os.replace(tmp, self.thread_file())

    def announce_ready(self, new=False, fallback=False):
        extra = {}
        if self.awaiting_handoff:
            self.handoff_token = secrets.token_hex(16)
            self.handoff_at = time.time()
            self.handoff_requests += 1
            extra = {"handoff": self.handoff_prior, "handoffToken": self.handoff_token}
            if self.handoff_reason:
                extra["handoffReason"] = self.handoff_reason
        emit("ready", session_id=self.thread_id, new=new, fallback=fallback, parallel_review=self.parallel_review, **extra)

    def accepts_handoff(self, msg):
        return (self.awaiting_handoff and self.handoff_token and msg.get("type") == "handoff"
                and msg.get("threadId") == self.thread_id and msg.get("handoffToken") == self.handoff_token)

    def start(self):
        self.parallel_review = self.cc.target_parallel_review(self.sess_dir)
        # this session's model and effort (/insideman model) over the environment's; codex_insideman reads os.environ
        chosen = chosen_model(self.state)
        for key, var in (("model", "INSIDEMAN_CODEX_MODEL"), ("effort", "INSIDEMAN_CODEX_EFFORT")):
            value = chosen.get(key) or self.env_model.get(var)
            if value:
                os.environ[var] = value
            else:
                os.environ.pop(var, None)
        work = self.cc.work_dir(self.sess_dir)
        os.makedirs(work, exist_ok=True)
        with self.state_lock:
            self.gen += 1  # a send under way for the previous process records nothing
            self.requeue_locked()  # what it took and did not see through goes back to the inbox now
        try:
            proc = subprocess.Popen(self.cc.app_server_argv(self.sess_dir, self.parallel_review), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, bufsize=1, cwd=work, env=self.cc.env(),
                                    pass_fds=[self.lock_fd])
        except OSError as e:  # no codex binary, say: a failed start, tried again later like any other
            with self.state_lock:
                self.proc = None
                self.ready = self.busy = False
                self.turn_id = self.thread_id = None
            self.start_failures += 1
            self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
            emit("log", text=f"codex: could not run {self.cc.codex_bin()}: {e}")
            emit("exit", code=None, ready=False)
            return
        with self.state_lock:
            # the new process and a fresh state become current together: the old one's exit handler, if it runs
            # late, sees a process that is not current and changes nothing (on_exit)
            self.proc = proc
            self.ready = False
            self.busy = False
            self.turn_id = None
            self.thread_id = None
            self.handoff_token = None
            self.last_write_at = self.last_result_at = 0.0
            self.unprocessed = []
        self.started_at = time.time()
        threading.Thread(target=self.read_stdout, args=(self.proc,), daemon=True).start()
        threading.Thread(target=Insideman.read_stderr, args=(self, self.proc), daemon=True).start()
        threading.Thread(target=self.handshake, args=(self.proc,), daemon=True).start()

    def write(self, msg):
        with self.write_lock:
            self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()

    def call(self, method, params, timeout=60):
        """One request; its answer, or {"error": ...} when the app-server is gone or did not answer in time."""
        ev = threading.Event()
        with self.state_lock:
            self.next_id += 1
            rid = self.next_id
            self.calls[rid] = [ev, None]
        try:
            self.write({"id": rid, "method": method, "params": params})
        except (BrokenPipeError, ValueError, OSError, AttributeError):
            with self.state_lock:
                self.calls.pop(rid, None)
            return {"error": {"message": "the app-server is gone"}}
        ev.wait(timeout)
        with self.state_lock:
            answer = self.calls.pop(rid, [None, None])[1]
        return answer if answer is not None else {"error": {"message": f"{method}: no answer within {timeout} s"}}

    def handshake(self, proc):
        """initialize, then the session's thread: resumed when there is one, else started with the system prompt."""
        r = self.call("initialize", {"clientInfo": {"name": "insideman", "version": "1"}})
        if "result" not in r:
            return self.give_up(proc, f"initialize failed: {json.dumps(r.get('error'))[:300]}")
        try:
            self.write({"method": "initialized"})
        except (BrokenPipeError, ValueError, OSError):
            return
        try:
            params = self.cc.thread_params(self.sess_dir, self.main_cwd, self.profile_json, self.parallel_review)
        except Exception as e:  # e.g. a Codex config that cannot be read: refused, not inherited (codex_insideman.py)
            return self.give_up(proc, f"thread settings failed: {e}")
        record = self.cc.thread_record(self.sess_dir)
        tid = record.get("threadId")
        target_hash = self.cc.target_rules_hash(self.sess_dir)
        handoff = record.get("previousThreadId") if record.get("handoffPending") else None
        handoff_reason = record.get("handoffReason") if record.get("handoffPending") else None
        if record.get("handoffPending") and (not isinstance(handoff, str) or not handoff):
            return self.give_up(proc, "thread/resume has a pending handoff without a previous thread id")
        parallel_changed = bool(tid and (record.get("parallelReview") is True) != self.parallel_review)
        rules_changed = bool(tid and target_hash and record.get("rulesHash") != target_hash)
        if parallel_changed or rules_changed:
            # Codex's tool set and developerInstructions are fixed for a thread, even on thread/resume or thread/fork.
            # Keep the old conversation on disk and create a new designated reviewer. The mod reconstructs its context
            # before any queued activity.
            handoff, tid = handoff or tid, None
            handoff_reason = "parallel" if parallel_changed else "rules"
        fallback = False
        if tid:
            r = self.call("thread/resume", {"threadId": tid, **params}, 120)
            if "result" not in r:
                err = json.dumps(r.get("error"))[:300]
                if not re.search(r"no rollout found|thread[^\"]{0,80} not found", err, re.I):
                    # a timeout or a passing fault: the thread may well be there, so no new one; a start failure
                    return self.give_up(proc, f"thread/resume {tid} failed ({err}); trying again later")
                emit("log", text=f"codex: thread {tid} is gone ({err}); starting a new thread")
                tid, fallback = None, True
        new = not tid
        if new:
            try:
                with open(os.path.join(self.state, "system.md"), encoding="utf-8") as f:
                    instructions = f.read()
            except OSError:
                return self.give_up(proc, "no system.md for the Codex insideman")
            r = self.call("thread/start", {**params, "developerInstructions": instructions}, 120)
            tid = ((r.get("result") or {}).get("thread") or {}).get("id")
            if not tid:
                return self.give_up(proc, f"thread/start failed: {json.dumps(r.get('error'))[:300]}")
            if proc is not self.proc:
                return
            if (self.cc.target_parallel_review(self.sess_dir) != self.parallel_review
                    or self.cc.target_rules_hash(self.sess_dir) != target_hash):
                # A newer choice or rules update arrived before this new thread became designated. Leave the old record intact.
                proc.planned = True
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                return
            record = {"threadId": tid, "at": time.time(), "parallelReview": self.parallel_review}
            if target_hash:
                record["rulesHash"] = target_hash
            if handoff:
                record.update(previousThreadId=handoff, handoffPending=True)
                if handoff_reason:
                    record["handoffReason"] = handoff_reason
            try:
                self.write_thread_record(record)
            except OSError as e:
                return self.give_up(proc, f"thread/start could not record its parent: {e}")
        if proc is not self.proc:
            return
        self.thread_id = tid
        self.awaiting_handoff = bool(handoff)
        self.handoff_prior = handoff
        self.handoff_reason = handoff_reason if handoff else None
        self.handoff_requests = 0
        self.ready = True
        self.announce_ready(new, fallback)

    def give_up(self, proc, text):
        emit("log", text="codex: " + text)
        try:
            proc.kill()  # read_stdout counts it as a failed start
        except OSError:
            pass

    def read_stdout(self, proc):
        for line in proc.stdout:
            if proc is not self.proc:
                continue
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if "id" in m and "method" not in m:
                with self.state_lock:
                    waiting = self.calls.get(m["id"])
                    if waiting:
                        self.last_output = time.time()
                        waiting[1] = m
                if waiting:
                    waiting[0].set()
            elif "id" in m:
                try:
                    self.write({"id": m["id"], "error": {"code": -32000, "message": "the insideman takes no approvals or questions"}})
                except (BrokenPipeError, ValueError, OSError):
                    pass
            else:
                self.notification(m.get("method"), m.get("params") or {})
        code = proc.wait()
        was_ready = self.on_exit(proc)
        if was_ready is None:
            return  # an earlier process's exit, after a restart replaced it
        if getattr(proc, "planned", False):  # we closed it: not a failure
            pass
        elif not was_ready or time.time() - self.started_at < 30:  # failed to start, or died right after
            self.start_failures += 1
            self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
        emit("exit", code=code, ready=was_ready, planned=bool(getattr(proc, "planned", False)))

    def on_exit(self, proc):
        """The app-server is gone: a new generation, so a send under way records nothing (its file stays in the
        inbox); what was sent and not yet seen through goes back to the inbox. Returns whether it was ready, or None
        when `proc` is no longer the current process (a restart replaced it): then nothing changes."""
        with self.state_lock:
            if proc is not self.proc:
                return None
            self.gen += 1
            was_ready = self.ready
            self.busy = False
            self.ready = False
            self.turn_id = None
            for waiting in self.calls.values():
                waiting[0].set()  # their callers see no answer
            # in the same hold as the identity check: a replacement cannot have sent anything that this would take
            self.requeue_locked()
        return was_ready

    def notification(self, method, p):
        if not self.thread_id or p.get("threadId") != self.thread_id:
            return  # without the designated parent thread's identity, nothing counts as its activity or actions
        self.last_output = time.time()
        if method == "turn/started":
            tid = (p.get("turn") or {}).get("id")
            with self.state_lock:
                if tid and tid not in self.done_turns:
                    self.turn_id = tid
                    self.busy = True
        elif method == "turn/completed":
            turn = p.get("turn") or {}
            now = time.time()
            status = turn.get("status")
            with self.state_lock:
                self.done_turns = (self.done_turns + [turn.get("id")])[-50:]
                if status != "completed":
                    self.failed_turns.add(turn.get("id"))
                self.failed_turns.intersection_update(self.done_turns)
                if self.turn_id in (None, turn.get("id")):
                    self.turn_id = None
                    self.busy = False
            self.last_result_at = now
            if not self.awaiting_handoff:
                self.start_failures = 0  # a turn completed: the insideman works
            self.confirm(turn.get("id"))
            write_status(self.state, self)
            emit("turn_end", cost=None, is_error=status == "failed", subtype=status, tokens=self.tokens)
        elif method == "item/completed":
            item = p.get("item") or {}
            kind = item.get("type")
            if (kind == "mcpToolCall" and item.get("server") == "notes" and item.get("status") == "completed"
                    and not item.get("error") and not (item.get("result") or {}).get("isError")):
                # A refused call (a remember_instruction without its permit) is no event.
                args = item.get("arguments")
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {}
                name = item.get("tool")
                args = args if isinstance(args, dict) else {}
                if name in NOTE_TOOL_NAMES:
                    emit("tool", name=name, input=args)
            elif kind == "contextCompaction":
                emit("compacted")
        elif method == "thread/tokenUsage/updated":
            total = ((p.get("tokenUsage") or {}).get("total") or {})
            self.tokens = total.get("totalTokens")
        elif method == "error":
            emit("log", text="codex error: " + json.dumps(p)[:500])

    def confirm(self, turn_id):
        """That turn has completed: the messages it took in (started it, or joined it by steer) are done."""
        with self.state_lock:
            keep = []
            for path, tid in self.sent:
                if tid == turn_id:
                    self.finish_message(path, tid)
                else:
                    keep.append((path, tid))
            self.sent = keep
            self.unprocessed = [t for t in self.unprocessed if t != turn_id]

    def finish_message(self, path, turn_id):
        """Confirm an inbox file, including the durable first turn of a replacement reviewer."""
        name = os.path.basename(path)
        if self.awaiting_handoff and name == f"handoff-{self.handoff_token}.json":
            if turn_id in self.failed_turns:
                # A failed first turn cannot certify a handoff. It may have sent notes or completed a FINAL
                # before failing, so ask the mod for fresh context rather than repeating that snapshot.
                self.start_failures += 1
                self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
                self.handoff_at = 0.0
                emit("log", text="codex: handoff turn did not complete; requesting fresh context")
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                return
            record = self.cc.thread_record(self.sess_dir)
            try:
                if record.get("threadId") != self.thread_id:
                    raise ValueError("the designated thread record changed during handoff")
                record.pop("handoffPending", None)
                record.pop("handoffReason", None)
                self.write_thread_record(record)
            except (OSError, ValueError) as e:
                # Do not deliver ordinary activity without durable completion. A fresh snapshot on retry also
                # avoids replaying a FINAL that was completed by the preceding handoff turn.
                self.start_failures += 1
                self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
                self.handoff_at = 0.0
                emit("log", text=f"codex: handoff finished but its record could not be updated: {e}; retrying")
            else:
                self.awaiting_handoff = False
                self.handoff_reason = None
                self.start_failures = 0
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    def requeue(self):
        with self.state_lock:
            self.requeue_locked()

    def requeue_locked(self):
        """requeue() for a caller that holds state_lock."""
        for path, _ in self.sent:
            try:
                os.replace(path, os.path.join(self.inbox, os.path.basename(path)))
            except FileNotFoundError:
                pass
        self.sent = []
        self.unprocessed = []

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def can_start(self):
        return time.time() >= self.retry_at

    def send(self, path, text):
        """Writes one activity message: a new turn, or into the running one. False: try again on a later pass."""
        if not self.alive():
            if self.can_start():
                self.start()
            return False
        if not self.ready:
            return False
        gen = self.gen
        write_at = time.time()  # before the write: a turn that takes it can only end after this
        if self.parallel_review:
            # Repeat the thread's mode guidance after resume/compaction without replacing the parent thread or
            # relying on its original developerInstructions.
            text = f"{text}\n\n(From the insideman mod, not the user.)\n{self.cc.PARALLEL_REVIEW_GUIDANCE}"
        inp = [{"type": "text", "text": text}]
        answer = None
        into = self.turn_id
        if into:
            answer = self.call("turn/steer", {"threadId": self.thread_id, "expectedTurnId": into, "input": inp}, 30)
            if "result" not in answer:
                if self.turn_id:
                    return False  # the turn runs on but took nothing in: again on the next pass
                answer = None  # it ended meanwhile: a new turn below
        if answer is None:
            answer = self.call("turn/start", {"threadId": self.thread_id, "input": inp}, 60)
            tid = ((answer.get("result") or {}).get("turn") or {}).get("id")
            if not tid:
                emit("log", text=f"codex: turn/start failed ({json.dumps(answer.get('error'))[:300]})")
                return False
            into = tid
        moved = os.path.join(self.sent_dir, os.path.basename(path))
        with self.state_lock:
            if gen != self.gen:
                return False  # the app-server exited meanwhile: the file stays in the inbox for the next one
            if answer is not None and into == tid_started(answer) and into not in self.done_turns:
                self.turn_id = into
                self.busy = True
            done = into in self.done_turns  # the turn that took it (started it or accepted the steer) has completed
            if not done:
                os.replace(path, moved)
                self.sent.append((moved, into))
                self.unprocessed.append(into)
        if done:
            with self.state_lock:
                self.finish_message(path, into)
        self.last_write_at = write_at
        return True

    def quiet(self, seconds):
        """Idle: no turn running, every message written seen through to its turn's end, no output for a while (not
        Insideman's timestamp order: a turn may end before send() has recorded its write)."""
        with self.state_lock:
            return not self.busy and not self.unprocessed and time.time() - self.last_output > seconds

    def close(self, wait=60):
        """Ends the app-server after the running turn (up to `wait` seconds); its thread stays on disk for a resume."""
        if not self.alive():
            return
        self.proc.planned = True
        end = time.time() + wait
        while self.busy and time.time() < end and self.alive():
            time.sleep(0.2)
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)


class AgyInsideman:
    """The insideman as a long-lived Antigravity CLI (`agy`) `stream-json` process over stdio.

    `agy --input-format stream-json --output-format stream-json` emits an `init` event immediately at startup
    (carrying `conversation_id`), then processes user messages sequentially (`{"event": "user", "message": {"content": ...}}`),
    emitting `step_update` and `result` events for each turn. Unlike Codex, there is no mid-turn steering: while
    `self.busy` is True, `send` / `send_batch` returns False so pending inbox activity stays queued and coalesces into
    the next turn once `result` arrives.

    Like Codex, `agy` freezes custom agent instructions and tool lists on conversation resume, so parallel-mode
    switches and base-rules hash changes roll over to a fresh conversation using the same durable handoff protocol.
    """

    has_handoff = True
    backend_name = "agy"
    sequential = True

    def __init__(self, sess_dir, state, main_cwd, lock_fd, sent_dir, inbox):
        import agy_insideman  # beside this file
        self.cc = agy_insideman
        self.parallel_review = self.cc.parallel_review(sess_dir)
        initial_record = self.cc.thread_record(sess_dir)
        self.awaiting_handoff = bool(initial_record.get("handoffPending"))
        self.handoff_token = None
        self.handoff_prior = None
        self.handoff_reason = initial_record.get("handoffReason") if self.awaiting_handoff else None
        self.handoff_at = 0.0
        self.handoff_requests = 0
        self.sess_dir, self.state, self.main_cwd = sess_dir, state, main_cwd
        self.lock_fd, self.sent_dir, self.inbox = lock_fd, sent_dir, inbox
        prof = os.environ.get("INSIDEMAN_PROFILE") or ""
        self.profile_json = os.path.join(prof, "profile.json") if prof and os.path.isfile(os.path.join(prof, "profile.json")) else ""
        self.proc = None
        self.busy = False
        self.ready = False
        self.thread_id = None
        self.last_output = time.time()
        self.start_failures = 0
        self.retry_at = 0.0
        self.sent = []  # (path in sent/, turn_id)
        self.unprocessed = []  # turn_ids written and not yet seen through to `result`
        self.turn_seq = 0
        self.active_turn = None
        self.state_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.started_at = 0.0
        self.last_write_at = 0.0
        self.last_result_at = 0.0
        self.tokens = None
        self.last_prompt_tokens = 0
        self.compacted_this_turn = False
        self.emitted_steps = set()
        self.turn_plain_text = ""
        self.turn_plain_step = None
        self.turn_step_has_delta = False
        self.turn_acted = False
        self.active_tool_steps = set()
        self.active_subagents = set()
        self.waiting_for_subagents = False
        self._turn_runaway_reason = None
        self.non_tool_since = 0.0
        self.runaway_rotations = 0
        self._pending_runaway_handoff = False
        self._runaway_prior_tid = None
        self.gen = 0
        self._force_new = False
        self.env_model = {k: os.environ[k] for k in ("INSIDEMAN_AGY_MODEL", "INSIDEMAN_AGY_EFFORT") if k in os.environ}

    def thread_file(self):
        return os.path.join(self.state, "thread.json")

    def tool_calls_dir(self):
        return os.path.join(self.state, "tool-calls")

    def _clear_stale_tool_calls(self):
        d = self.tool_calls_dir()
        try:
            names = os.listdir(d)
        except FileNotFoundError:
            return
        for name in names:
            if name.endswith((".json", ".tmp")):
                try:
                    os.remove(os.path.join(d, name))
                except OSError:
                    pass

    def _pop_spooled_tool_call(self, tool_name):
        """Pop the earliest matching untruncated MCP argument payload spooled by notes_mcp.py."""
        d = self.tool_calls_dir()
        try:
            names = sorted(n for n in os.listdir(d) if n.endswith(".json") and not n.startswith("."))
        except FileNotFoundError:
            return None
        for name in names:
            path = os.path.join(d, name)
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("name") == tool_name and isinstance(data.get("input"), dict):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                return data["input"]
        return None

    @staticmethod
    def _timeout_env(var, default):
        raw = os.environ.get(var)
        if raw is None or not raw.strip():
            return default
        try:
            val = float(raw.strip())
            return val if val >= 0 else default
        except ValueError:
            return default

    @staticmethod
    def _limit_env(var, default, cast=float):
        """Parse a positive numeric limit from env; values <= 0 disable the limit, invalid values fall back to default."""
        raw = os.environ.get(var)
        if raw is None or not raw.strip():
            return default
        try:
            val = cast(raw.strip())
        except ValueError:
            return default
        if val != val or val in (float("inf"), float("-inf")):
            return default
        return val if val > 0 else cast(0)

    @staticmethod
    def _terminate_proc(proc):
        try:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        except OSError:
            pass

    def _reset_turn_tracking_locked(self, now=0.0):
        self.turn_plain_text = ""
        self.turn_plain_step = None
        self.turn_step_has_delta = False
        self.turn_acted = False
        self.active_tool_steps = set()
        self.active_subagents = set()
        self.waiting_for_subagents = False
        self._turn_runaway_reason = None
        self.non_tool_since = now

    def _discard_sent_locked(self, *, only_handoff=False, turn_id=None):
        """Remove confirmed or obsolete sent files without requeuing them. Caller holds state_lock."""
        handoff_name = f"handoff-{self.handoff_token}.json" if self.handoff_token else None
        keep = []
        removed_turns = set()
        for path, tid in self.sent:
            matches_turn = turn_id is None or tid == turn_id
            matches_kind = (not only_handoff) or (bool(handoff_name) and os.path.basename(path) == handoff_name)
            if matches_turn and matches_kind:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                removed_turns.add(tid)
            else:
                keep.append((path, tid))
        self.sent = keep
        if turn_id is None and not only_handoff:
            self.unprocessed = []
        elif removed_turns:
            self.unprocessed = [t for t in self.unprocessed if t not in removed_turns]

    def _check_plain_text_runaway(self, text):
        if not text:
            return None
        match = AGY_RUNAWAY_MARKER_RE.search(text)
        if match:
            marker = match.group(0).strip()
            return f"runaway output detected (marker {marker!r} in plain assistant text)"
        max_chars = self._limit_env("INSIDEMAN_AGY_MAX_TEXT_CHARS", AGY_MAX_TEXT_CHARS_DEFAULT, int)
        if max_chars > 0 and len(text) > max_chars:
            return f"runaway output detected (plain assistant text exceeded {max_chars} chars)"
        return None

    def _abort_runaway(self, proc, log_reason, *, confirm_sent=None, turn_id=None, wait_exit=False, guard=None):
        """Terminate a runaway or stalled agy turn and arm a fresh-conversation handoff rotation."""
        with self.state_lock:
            if proc is not None and (proc is not self.proc or getattr(proc, "_runaway_handled", False)):
                return False
            if guard is not None and not guard():
                return False
            if proc is not None:
                proc._runaway_handled = True
                proc.planned = True
            target_turn = self.active_turn if turn_id is None else turn_id
            should_confirm = self.turn_acted if confirm_sent is None else bool(confirm_sent)
            if should_confirm:
                self._discard_sent_locked(only_handoff=False, turn_id=target_turn)
                self.last_result_at = time.time()
            elif self.awaiting_handoff:
                self._discard_sent_locked(only_handoff=True, turn_id=target_turn)
            self.runaway_rotations += 1
            prior_tid = self.handoff_prior if (self.awaiting_handoff and self.handoff_prior) else self.thread_id
            if self.runaway_rotations <= AGY_MAX_RUNAWAY_ROTATIONS:
                circuit_broken = False
                self._pending_runaway_handoff = True
                self._runaway_prior_tid = prior_tid
            else:
                circuit_broken = True
                self._pending_runaway_handoff = False
                self._runaway_prior_tid = None
                self.start_failures = MAX_START_FAILURES
        if circuit_broken:
            emit(
                "log",
                text=(
                    f"agy: {log_reason}; circuit breaker reached after "
                    f"{AGY_MAX_RUNAWAY_ROTATIONS} consecutive runaway rotations"
                ),
            )
        else:
            emit("log", text=f"agy: {log_reason}; rotating to a fresh conversation")
        write_status(self.state, self)
        if proc is not None:
            if wait_exit:
                self._terminate_proc(proc)
            else:
                try:
                    proc.terminate()
                except OSError:
                    pass
        return True

    def check_timeouts(self):
        """Terminate hung startups, silent turns, or turns stuck in continuous non-tool generation."""
        with self.state_lock:
            proc = self.proc
            ready = self.ready
            busy = self.busy
            started_at = self.started_at
            last_activity = max(self.last_output, self.last_write_at)
            non_tool_since = self.non_tool_since
            has_active_tools = bool(self.active_tool_steps)
            waiting_for_subagents = self.waiting_for_subagents
        if (
            proc is None
            or proc.poll() is not None
            or getattr(proc, "_timed_out", False)
            or getattr(proc, "_runaway_handled", False)
        ):
            return False
        now = time.time()
        start_timeout = self._timeout_env("INSIDEMAN_AGY_START_TIMEOUT", AGY_START_TIMEOUT_DEFAULT)
        turn_timeout = self._timeout_env("INSIDEMAN_AGY_TURN_TIMEOUT", AGY_TURN_TIMEOUT_DEFAULT)
        non_tool_timeout = self._limit_env("INSIDEMAN_AGY_NON_TOOL_TIMEOUT", AGY_NON_TOOL_TIMEOUT_DEFAULT, float)
        if not ready and start_timeout > 0 and started_at > 0 and now - started_at > start_timeout:
            proc._timed_out = True
            emit("log", text=f"agy: timed out waiting for init after {int(start_timeout)}s; terminating")
            self._terminate_proc(proc)
            return True
        if ready and busy and turn_timeout > 0 and last_activity > 0 and now - last_activity > turn_timeout:
            proc._timed_out = True
            emit("log", text=f"agy: turn silent for {int(turn_timeout)}s; terminating to recover")
            self._terminate_proc(proc)
            return True
        if (
            ready
            and busy
            and not has_active_tools
            and not waiting_for_subagents
            and non_tool_timeout > 0
            and non_tool_since > 0
            and (now - non_tool_since) >= non_tool_timeout
        ):
            secs = int(non_tool_timeout) if non_tool_timeout >= 1 else round(non_tool_timeout, 2)
            return self._abort_runaway(
                proc,
                f"non-tool generation exceeded {secs}s",
                wait_exit=True,
                guard=lambda: (
                    self.ready
                    and self.busy
                    and not self.active_tool_steps
                    and not self.waiting_for_subagents
                    and self.non_tool_since > 0
                    and (time.time() - self.non_tool_since) >= non_tool_timeout
                    and not getattr(proc, "_timed_out", False)
                ),
            )
        return False

    def switch_pending(self):
        target = self.cc.target_parallel_review(self.sess_dir)
        return (
            self._pending_runaway_handoff
            or target != self.parallel_review
            or target != self.cc.parallel_review(self.sess_dir)
            or self.cc.rules_switch_pending(self.sess_dir)
        )

    def write_thread_record(self, record):
        tmp = self.thread_file() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(record, f)
        os.replace(tmp, self.thread_file())

    def announce_ready(self, new=False, fallback=False):
        extra = {}
        if self.awaiting_handoff:
            self.handoff_token = secrets.token_hex(16)
            self.handoff_at = time.time()
            self.handoff_requests += 1
            extra = {"handoff": self.handoff_prior, "handoffToken": self.handoff_token}
            if self.handoff_reason:
                extra["handoffReason"] = self.handoff_reason
        emit("ready", session_id=self.thread_id, new=new, fallback=fallback, parallel_review=self.parallel_review, **extra)

    def accepts_handoff(self, msg):
        return (
            self.awaiting_handoff
            and self.handoff_token
            and msg.get("type") == "handoff"
            and msg.get("threadId") == self.thread_id
            and msg.get("handoffToken") == self.handoff_token
        )

    def _record_start_failure(self, log_text):
        with self.state_lock:
            self.proc = None
            self.ready = self.busy = False
            self.active_turn = self.thread_id = None
        self.start_failures += 1
        self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
        emit("log", text="agy: " + log_text)
        emit("exit", code=None, ready=False)

    def start(self):
        self.parallel_review = self.cc.target_parallel_review(self.sess_dir)
        chosen = chosen_model(self.state)
        for key, var in (("model", "INSIDEMAN_AGY_MODEL"), ("effort", "INSIDEMAN_AGY_EFFORT")):
            if key in chosen:
                os.environ[var] = chosen[key]
            elif var in self.env_model:
                os.environ[var] = self.env_model[var]
            else:
                os.environ.pop(var, None)

        record = self.cc.thread_record(self.sess_dir)
        tid = record.get("threadId")
        target_hash = self.cc.target_rules_hash(self.sess_dir)
        handoff = record.get("previousThreadId") if record.get("handoffPending") else None
        handoff_reason = record.get("handoffReason") if record.get("handoffPending") else None
        if record.get("handoffPending") and (not isinstance(handoff, str) or not handoff):
            return self._record_start_failure("conversation resume has a pending handoff without a previous conversation id")

        parallel_changed = bool(tid and (record.get("parallelReview") is True) != self.parallel_review)
        rules_changed = bool(tid and target_hash and record.get("rulesHash") != target_hash)
        if parallel_changed or rules_changed:
            handoff, tid = handoff or tid, None
            handoff_reason = "parallel" if parallel_changed else "rules"

        runaway_rollover = False
        if self._pending_runaway_handoff:
            prior = self._runaway_prior_tid or handoff or tid
            runaway_rollover = True
            if prior:
                handoff, tid = prior, None
                handoff_reason = "parallel" if parallel_changed else ("rules" if rules_changed else "runaway")
            else:
                tid = None

        fallback = False
        if self._force_new:
            tid, fallback, self._force_new = None, True, False

        try:
            self.cc.write_workspace_config(self.sess_dir, self.main_cwd, self.profile_json, parallel=self.parallel_review)
        except FileNotFoundError:
            return self._record_start_failure("no system.md for the Antigravity insideman")
        except (RuntimeError, OSError, ValueError) as e:
            return self._record_start_failure(f"workspace config failed: {e}")

        self._clear_stale_tool_calls()

        work = self.cc.work_dir(self.sess_dir)
        os.makedirs(work, exist_ok=True)
        with self.state_lock:
            self.gen += 1
            self.requeue_locked()
        argv = self.cc.stream_argv(self.sess_dir, thread_id=tid)
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                cwd=work,
                env=self.cc.env(),
                pass_fds=[self.lock_fd],
            )
        except OSError as e:
            return self._record_start_failure(f"could not run {self.cc.agy_bin()}: {e}")

        proc._launch_ctx = {
            "tid": tid,
            "new": not tid,
            "fallback": fallback or (runaway_rollover and not handoff),
            "handoff": handoff,
            "handoff_reason": handoff_reason,
            "runaway_rollover": runaway_rollover,
            "target_hash": target_hash,
            "parallel_review": self.parallel_review,
        }
        proc._stderr_tail = []
        proc._init_error = ""
        with self.state_lock:
            self.proc = proc
            self.ready = False
            self.busy = False
            self.thread_id = None
            self.active_turn = None
            self.handoff_token = None
            self.last_write_at = self.last_result_at = 0.0
            self.unprocessed = []
            self.emitted_steps = set()
            self.last_prompt_tokens = 0
            self.compacted_this_turn = False
            self._reset_turn_tracking_locked()
            self.started_at = time.time()
        t_out = threading.Thread(target=self.read_stdout, args=(self.proc,), daemon=True)
        t_err = threading.Thread(target=self.read_stderr, args=(self.proc,), daemon=True)
        self.proc._readers = (t_out, t_err)
        self.proc._err_reader = t_err
        t_out.start()
        t_err.start()

    def read_stderr(self, proc):
        tail = []
        try:
            for line in proc.stderr:
                tail = (tail + [line.rstrip()])[-20:]
                proc._stderr_tail = tail
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass
        proc.wait()
        if tail and proc.returncode not in (0, None):
            emit("log", text="agy stderr: " + " | ".join(tail)[-1500:])

    def _handle_init(self, proc, d):
        ctx = getattr(proc, "_launch_ctx", {})
        init_payload = d.get("init") if isinstance(d.get("init"), dict) else {}
        cid = d.get("conversation_id") or init_payload.get("conversation_id") or ctx.get("tid")
        if not isinstance(cid, str) or not cid:
            emit("log", text="agy: init event missing conversation_id")
            try:
                proc.kill()
            except OSError:
                pass
            return
        if ctx.get("new"):
            if (
                self.cc.target_parallel_review(self.sess_dir) != ctx.get("parallel_review")
                or self.cc.target_rules_hash(self.sess_dir) != ctx.get("target_hash")
            ):
                proc.planned = True
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass
                return
            record = {"threadId": cid, "at": time.time(), "parallelReview": bool(ctx.get("parallel_review"))}
            if ctx.get("target_hash"):
                record["rulesHash"] = ctx["target_hash"]
            if ctx.get("handoff"):
                record["previousThreadId"] = ctx["handoff"]
                record["handoffPending"] = True
                if ctx.get("handoff_reason"):
                    record["handoffReason"] = ctx["handoff_reason"]
            try:
                self.write_thread_record(record)
            except OSError as e:
                emit("log", text=f"agy: init could not record conversation id: {e}")
                try:
                    proc.kill()
                except OSError:
                    pass
                return
        with self.state_lock:
            if proc is not self.proc:
                return
            self.thread_id = cid
            if ctx.get("runaway_rollover"):
                self._pending_runaway_handoff = False
                self._runaway_prior_tid = None
            self.awaiting_handoff = bool(ctx.get("handoff"))
            self.handoff_prior = ctx.get("handoff")
            self.handoff_reason = ctx.get("handoff_reason") if ctx.get("handoff") else None
            self.handoff_requests = 0
            self.ready = True
        self.announce_ready(new=bool(ctx.get("new")), fallback=bool(ctx.get("fallback")))

    def _handle_step_update(self, d, proc=None):
        su = d.get("step_update") if isinstance(d.get("step_update"), dict) else d
        cid = su.get("conversation_id") or d.get("conversation_id")
        if not self.thread_id:
            return None
        target_proc = proc if proc is not None else self.proc
        if cid != self.thread_id:
            # Child subagent activity resets the parent's non-tool cap without counting as parent output/actions.
            if isinstance(cid, str) and cid:
                with self.state_lock:
                    if (proc is None or proc is self.proc) and self.busy:
                        self.non_tool_since = time.time()
            return None
        if self._turn_runaway_reason:
            # A completed agent_response already flagged runaway after turn_acted, yet the turn continued past it.
            reason = self._turn_runaway_reason
            self._turn_runaway_reason = None
            self._abort_runaway(target_proc, reason, confirm_sent=True)
            return "abort"
        step_type = su.get("step_type")
        state = su.get("state")
        step_index = su.get("step_index")
        step_key = (cid, step_index, step_type) if step_index is not None else None
        if step_type in ("tool", "subagent"):
            now = time.time()
            tool_key = step_index if step_index is not None else f"{step_type}:{su.get('tool_name') or ''}"
            with self.state_lock:
                self.turn_plain_text = ""
                self.turn_plain_step = None
                self.turn_step_has_delta = False
                self.waiting_for_subagents = False
                self.non_tool_since = now
                if state in AGY_ACTIVE_STATES:
                    self.active_tool_steps.add(tool_key)
                elif state:
                    self.active_tool_steps.discard(tool_key)
            if step_type == "subagent":
                if state == "DONE":
                    sub_info = su.get("subagent_info") if isinstance(su.get("subagent_info"), dict) else {}
                    subs = sub_info.get("subagents") if isinstance(sub_info.get("subagents"), list) else []
                    with self.state_lock:
                        for item in subs:
                            if isinstance(item, dict) and isinstance(item.get("conversation_id"), str) and item["conversation_id"]:
                                self.active_subagents.add(item["conversation_id"])
                return None
            if state != "DONE":
                return None
            tool_info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            if tool_info.get("error"):
                return None
            if step_key is not None:
                if step_key in self.emitted_steps:
                    return None
                self.emitted_steps.add(step_key)
            raw_name = su.get("tool_name") or tool_info.get("name") or ""
            if raw_name == "manage_subagents":
                params = tool_info.get("parameters")
                if isinstance(params, str):
                    try:
                        params = json.loads(params)
                    except ValueError:
                        params = {}
                params = params if isinstance(params, dict) else {}
                action = str(params.get("Action") or params.get("action") or "").lower()
                with self.state_lock:
                    if action == "kill_all":
                        self.active_subagents.clear()
                    elif action == "kill":
                        cids = params.get("ConversationIds") or params.get("conversation_ids") or []
                        if isinstance(cids, list):
                            for scid in cids:
                                if isinstance(scid, str):
                                    self.active_subagents.discard(scid)
                return None
            mapped = NOTE_TOOLS.get(raw_name)
            if mapped:
                args = self._pop_spooled_tool_call(mapped)
                if args is None:
                    args = tool_info.get("parameters")
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    args = args if isinstance(args, dict) else {}
                with self.state_lock:
                    self.turn_acted = True
                emit("tool", name=mapped, input=args)
            return None
        if step_type == "system_message":
            with self.state_lock:
                self.waiting_for_subagents = False
                self.non_tool_since = time.time()
                self.turn_plain_text = ""
                self.turn_plain_step = None
                self.turn_step_has_delta = False
            return None
        if step_type == "thinking":
            with self.state_lock:
                if self.waiting_for_subagents:
                    self.waiting_for_subagents = False
                    self.non_tool_since = time.time()
            return None
        if step_type == "checkpoint" and state in ("DONE", None):
            if step_key is not None:
                if step_key in self.emitted_steps:
                    return None
                self.emitted_steps.add(step_key)
            self.compacted_this_turn = True
            emit("compacted")
            return None
        if step_type == "agent_response":
            with self.state_lock:
                if self.waiting_for_subagents:
                    self.waiting_for_subagents = False
                    self.non_tool_since = time.time()
                if step_index is not None and step_index != self.turn_plain_step:
                    self.turn_plain_step = step_index
                    self.turn_step_has_delta = False
                chunk = ""
                raw_delta = su.get("text_delta")
                if isinstance(raw_delta, str) and raw_delta:
                    chunk = raw_delta
                    self.turn_step_has_delta = True
                elif state == "DONE" and not self.turn_step_has_delta:
                    raw_text = su.get("text")
                    if isinstance(raw_text, str) and raw_text:
                        chunk = raw_text
                if chunk:
                    self.turn_plain_text += chunk
                plain_text = self.turn_plain_text
                acted = self.turn_acted
            runaway_reason = self._check_plain_text_runaway(plain_text)
            if runaway_reason:
                if state == "DONE" and acted:
                    with self.state_lock:
                        self._turn_runaway_reason = runaway_reason
                else:
                    self._abort_runaway(target_proc, runaway_reason)
                    return "abort"
            else:
                max_chars = self._limit_env("INSIDEMAN_AGY_MAX_TEXT_CHARS", AGY_MAX_TEXT_CHARS_DEFAULT, int)
                if max_chars <= 0 and len(plain_text) > 4096:
                    with self.state_lock:
                        # Bound buffer memory when char cap is disabled while preserving cross-chunk marker matching.
                        self.turn_plain_text = " " + self.turn_plain_text[-2048:]
            if state == "DONE":
                usage = su.get("usage") if isinstance(su.get("usage"), dict) else {}
                inp = usage.get("input_tokens")
                cache_read = usage.get("cache_read_tokens") or 0
                if isinstance(inp, int) and inp >= 0 and isinstance(cache_read, int) and cache_read >= 0:
                    prompt_tokens = inp + cache_read
                    if prompt_tokens > 0:
                        if self.last_prompt_tokens >= 20000 and prompt_tokens < self.last_prompt_tokens * 0.5 and not self.compacted_this_turn:
                            self.compacted_this_turn = True
                            emit("compacted")
                        self.last_prompt_tokens = prompt_tokens
                with self.state_lock:
                    if self.active_subagents and not self.active_tool_steps and not self._turn_runaway_reason:
                        self.waiting_for_subagents = True
        return None

    def _handle_result(self, proc, d):
        res = d.get("result") if isinstance(d.get("result"), dict) else d
        status = res.get("status")
        usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
        if usage.get("total_tokens") is not None:
            self.tokens = usage.get("total_tokens")
        is_error = (status not in (None, "SUCCESS", "completed")) or bool(res.get("error"))
        now = time.time()
        with self.state_lock:
            if proc is not self.proc or getattr(proc, "_runaway_handled", False):
                return False
            if not self.ready:
                err_msg = str(res.get("error") or status or "pre-init error")
                proc._init_error = err_msg
                emit("log", text=f"agy: init failed: {err_msg}")
                return False
            runaway_reason = self._turn_runaway_reason
            if not runaway_reason:
                res_text = res.get("response")
                if isinstance(res_text, str) and res_text:
                    match = AGY_RUNAWAY_MARKER_RE.search(res_text)
                    if match:
                        marker = match.group(0).strip()
                        runaway_reason = f"runaway output detected (marker {marker!r} in assistant response)"
            was_handoff = self.awaiting_handoff
            acted = self.turn_acted
            turn_id = self.active_turn
            self.active_turn = None
            if not runaway_reason:
                self.busy = False
            self.compacted_this_turn = False
            self._reset_turn_tracking_locked()
            self.last_result_at = now
            if not was_handoff and not is_error and not runaway_reason:
                self.start_failures = 0
                self.runaway_rotations = 0
        if runaway_reason:
            if acted and not was_handoff:
                self.confirm(turn_id, failed=is_error)
                write_status(self.state, self)
                emit(
                    "turn_end",
                    cost=None,
                    is_error=is_error,
                    subtype=status or ("ERROR" if is_error else "SUCCESS"),
                    tokens=self.tokens,
                )
            self._abort_runaway(proc, runaway_reason, confirm_sent=False, turn_id=turn_id)
            return True
        self.confirm(turn_id, failed=is_error)
        write_status(self.state, self)
        emit(
            "turn_end",
            cost=None,
            is_error=is_error,
            subtype=status or ("ERROR" if is_error else "SUCCESS"),
            tokens=self.tokens,
        )
        return False

    def read_stdout(self, proc):
        try:
            for line in proc.stdout:
                if proc is not self.proc:
                    continue
                if getattr(proc, "_runaway_handled", False):
                    break
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                self.last_output = time.time()
                ev = d.get("event")
                if ev == "init":
                    self._handle_init(proc, d)
                elif ev == "step_update":
                    if self._handle_step_update(d, proc=proc) == "abort":
                        break
                elif ev == "result":
                    if self._handle_result(proc, d):
                        break
                elif ev == "error":
                    err_text = d.get("error") or d.get("message") or json.dumps(d)[:500]
                    if not self.ready:
                        proc._init_error = str(err_text)
                    emit("log", text=f"agy error: {err_text}")
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass
        try:
            code = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            code = proc.wait()
        try:
            with self.write_lock:
                proc.stdin.close()
        except OSError:
            pass
        err_reader = getattr(proc, "_err_reader", None)
        if err_reader is not None:
            err_reader.join(timeout=2)
        was_ready = self.on_exit(proc)
        if was_ready is None:
            return
        ctx = getattr(proc, "_launch_ctx", {})
        if not was_ready and ctx.get("tid") and not getattr(proc, "planned", False):
            err_text = " ".join(filter(None, [getattr(proc, "_init_error", ""), " ".join(getattr(proc, "_stderr_tail", []))]))
            if re.search(r"conversation[^\n]{0,80}(not found|does not exist)|no conversation|invalid conversation", err_text, re.I):
                emit("log", text=f"agy: conversation {ctx['tid']} is gone; starting a new conversation")
                self._force_new = True
                self.retry_at = 0.0
                emit("exit", code=code, ready=False, planned=True)
                return
        if getattr(proc, "planned", False):
            pass
        elif not was_ready or time.time() - self.started_at < 30:
            self.start_failures += 1
            self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
        emit("exit", code=code, ready=was_ready, planned=bool(getattr(proc, "planned", False)))

    def on_exit(self, proc):
        with self.state_lock:
            if proc is not self.proc:
                return None
            self.gen += 1
            was_ready = self.ready
            self.busy = False
            self.ready = False
            self.active_turn = None
            self._reset_turn_tracking_locked()
            self.requeue_locked()
        return was_ready

    def confirm(self, turn_id, failed=False):
        with self.state_lock:
            keep = []
            for path, tid in self.sent:
                if tid == turn_id or turn_id is None:
                    self.finish_message(path, failed=failed)
                else:
                    keep.append((path, tid))
            self.sent = keep
            if turn_id is None:
                self.unprocessed = []
            else:
                self.unprocessed = [t for t in self.unprocessed if t != turn_id]

    def finish_message(self, path, failed=False):
        name = os.path.basename(path)
        if self.awaiting_handoff and name == f"handoff-{self.handoff_token}.json":
            if failed:
                self.start_failures += 1
                self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
                self.handoff_at = 0.0
                emit("log", text="agy: handoff turn did not complete; requesting fresh context")
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                return
            record = self.cc.thread_record(self.sess_dir)
            try:
                if record.get("threadId") != self.thread_id:
                    raise ValueError("the designated conversation record changed during handoff")
                record.pop("handoffPending", None)
                record.pop("handoffReason", None)
                self.write_thread_record(record)
            except (OSError, ValueError) as e:
                self.start_failures += 1
                self.retry_at = time.time() + min(300, 5 * 2 ** self.start_failures)
                self.handoff_at = 0.0
                emit("log", text=f"agy: handoff finished but its record could not be updated: {e}; retrying")
            else:
                self.awaiting_handoff = False
                self.handoff_reason = None
                self.start_failures = 0
        try:
            os.remove(path)
        except FileNotFoundError:
            pass

    def requeue_locked(self):
        for path, _ in self.sent:
            try:
                os.replace(path, os.path.join(self.inbox, os.path.basename(path)))
            except FileNotFoundError:
                pass
        self.sent = []
        self.unprocessed = []

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def can_start(self):
        return time.time() >= self.retry_at

    def send(self, path, text):
        return self.send_batch([(path, text)])

    def send_batch(self, items):
        """Send one or more coalesced inbox messages as a single sequential `agy` turn."""
        if not items:
            return False
        if not self.alive():
            if self.can_start():
                self.start()
            return False
        with self.state_lock:
            if not self.ready or self.busy:
                return False
            gen = self.gen
            proc = self.proc
            self.turn_seq += 1
            turn_id = f"agy-turn-{self.turn_seq}"
            moved_pairs = []
            try:
                for path, _ in items:
                    moved = os.path.join(self.sent_dir, os.path.basename(path))
                    os.replace(path, moved)
                    moved_pairs.append((path, moved))
            except OSError:
                for orig, moved in moved_pairs:
                    try:
                        os.replace(moved, orig)
                    except OSError:
                        pass
                return False
            now = time.time()
            self.active_turn = turn_id
            self.busy = True
            self.compacted_this_turn = False
            self._reset_turn_tracking_locked(now=now)
            self.last_write_at = now
            for _, moved in moved_pairs:
                self.sent.append((moved, turn_id))
            self.unprocessed.append(turn_id)

        combined = items[0][1] if len(items) == 1 else "\n\n---\n\n".join(text for _, text in items)
        payload = {"event": "user", "message": {"content": combined}}
        try:
            with self.write_lock:
                proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError, AttributeError):
            with self.state_lock:
                if gen == self.gen:
                    self.sent = [s for s in self.sent if s[1] != turn_id]
                    self.unprocessed = [t for t in self.unprocessed if t != turn_id]
                    if self.active_turn == turn_id:
                        self.active_turn = None
                        self.busy = False
                        self._reset_turn_tracking_locked()
            for orig, moved in moved_pairs:
                try:
                    os.replace(moved, orig)
                except FileNotFoundError:
                    pass
            return False
        return True

    def quiet(self, seconds):
        with self.state_lock:
            return not self.busy and not self.unprocessed and time.time() - self.last_output > seconds

    def close(self, wait=60):
        proc = self.proc
        if proc is None:
            return
        if proc.poll() is None:
            proc.planned = True
            end = time.time() + wait
            while self.busy and time.time() < end and proc.poll() is None:
                time.sleep(0.2)
            try:
                with self.write_lock:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
        else:
            try:
                with self.write_lock:
                    proc.stdin.close()
            except OSError:
                pass
        for reader in getattr(proc, "_readers", ()):
            reader.join(timeout=2)


def write_status(state, cop):
    """state/bridge-status.json, replaced whole: what bin/wait-insideman.py reads to tell whether the insideman has caught up."""
    changing = getattr(cop, "has_handoff", False) and (cop.awaiting_handoff or cop.switch_pending())
    st = {"at": time.time(), "alive": cop.alive(), "busy": bool(cop.busy or changing), "last_output": cop.last_output,
          "last_write": cop.last_write_at, "last_result": cop.last_result_at, "unprocessed": len(cop.unprocessed),
          "start_failures": cop.start_failures}
    tmp = os.path.join(state, f"bridge-status.json.{threading.get_ident()}.tmp")  # the reader thread writes it too
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f)
        os.replace(tmp, os.path.join(state, "bridge-status.json"))
    except OSError:
        pass


def write_attach_info(state, backend):
    """<state>/attach.json: what insideman-attach needs to open the insideman as this bridge runs it (the profile, the
    binary, the tools, and the model and effort this bridge's environment gives, or the defaults; never empty, so an
    attach terminal's own environment does not decide). Written once the bridge holds the lock, so only the process
    that drives the insideman writes it. The session's own choice (model.json) goes over the model and effort."""
    env = os.environ
    if backend == "codex":
        import codex_insideman as cc  # beside this file; os.environ is as the mod launched this bridge
        info = {"profile": env.get("INSIDEMAN_PROFILE", ""), "model": cc.model(), "effort": cc.effort(),
                "codexBin": env.get("INSIDEMAN_CODEX_BIN", ""), "webSearch": env.get("INSIDEMAN_WEB_SEARCH", "")}
    elif backend == "agy":
        import agy_insideman as ac  # beside this file; os.environ is as the mod launched this bridge
        info = {"profile": env.get("INSIDEMAN_PROFILE", ""), "model": ac.model(), "effort": ac.effort(),
                "agyBin": env.get("INSIDEMAN_AGY_BIN", ""), "webSearch": env.get("INSIDEMAN_WEB_SEARCH", "")}
    else:
        info = {"profile": env.get("INSIDEMAN_PROFILE", ""), "claudeBin": env.get("INSIDEMAN_CLAUDE_BIN", ""),
                "tools": env.get("INSIDEMAN_TOOLS", ""),
                "model": env.get("INSIDEMAN_MODEL") or "claude-opus-5-5",  # insideman-run.sh's defaults
                "effort": env.get("INSIDEMAN_EFFORT") or "medium", "webSearch": env.get("INSIDEMAN_WEB_SEARCH", "")}
    tmp = os.path.join(state, f"attach.json.{os.getpid()}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(info, f)
        os.replace(tmp, os.path.join(state, "attach.json"))
    except OSError:
        pass


PERMIT_SECONDS = 15 * 60  # at most: the main loop closes it when the user's turn ends (close_permit)


def with_permit(state, text, words, scope):
    """The user's own /insideman message gets its permit for remember_instruction here, as it is delivered: a one-time
    token only this message carries. remember-grant.json, which the insideman can read, holds its SHA-256, the user's
    words (what may be kept: the whole of them) and the widest scope the user's command allows; no file holds
    the token before the insideman has the message."""
    token = secrets.token_hex(16)
    scope = scope if scope in ("project", "global") else "project"
    grant = {"sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(), "until": time.time() + PERMIT_SECONDS,
             "words": words, "scope": scope}
    tmp = os.path.join(state, ".remember-grant.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(grant, f)
    os.replace(tmp, os.path.join(state, "remember-grant.json"))
    widest = "session, project or global" if scope == "global" else "session or project"
    return (f'{text}\n\n(To keep a standing instruction from this message, call remember_instruction with permit '
            f'"{token}", text = the user\'s whole message copied verbatim, scope = {widest}: one use, '
            f'this message only.)')


def settled(cop):
    """Idle with nothing it may still take up: quiet, and every write seen through to a turn's end. Claude keeps a
    write made within 2 s of a turn's end as unconfirmed (it may start the next turn); after 2 minutes of silence it
    counts as taken, so the bridge never waits on it for ever. A heuristic: a next turn slower than that to show any
    output could still share its turn with the user's message."""
    return cop.quiet(0.5) and (not cop.unprocessed or time.time() - cop.last_output > 120)


def close_permit(state):
    """The user's turn is over: so is its permit (whether or not it was used)."""
    tmp = os.path.join(state, ".remember-grant.json.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"until": 0}, f)
        os.replace(tmp, os.path.join(state, "remember-grant.json"))
    except OSError:
        pass


def take_inbox(inbox, owner):
    """The next message files in name order: (path, parsed). Files another live main process wrote are not ours; those of a
    process that is gone are taken over. A half-written file waits, and blocks the ones after it."""
    try:
        names = sorted(n for n in os.listdir(inbox) if n.endswith(".json"))
    except FileNotFoundError:
        return []
    out = []
    for n in names:
        parts = n[:-5].split("-")
        writer = parts[2] if len(parts) >= 3 else owner
        path = os.path.join(inbox, n)
        if writer != owner and writer.isdigit() and pid_alive(int(writer)):
            # another live main process's message is not ours (its FINAL ids could collide with ours). One left for
            # 10 minutes (that process stopped trying, or the pid was reused) is set aside so it blocks nothing.
            try:
                if time.time() - os.path.getmtime(path) > 600:
                    os.replace(path, path + ".orphan")
            except OSError:
                pass
            continue
        try:
            with open(path, encoding="utf-8") as f:
                out.append((path, json.load(f)))
        except (ValueError, OSError):
            age = time.time() - os.path.getmtime(path) if os.path.exists(path) else 0
            if age > 30:  # written 30 s ago and still no JSON: it never will be
                os.replace(path, path + ".bad")
                continue
            break
    return out


def _has_final_header(text, final_id):
    prefix = f"## FINAL · final_id {final_id}"
    return any(line == prefix or line.startswith(prefix + " ") for line in str(text).splitlines())


def coalesce_activity_batch(activities, max_chars=500_000):
    """Collect leading non-permit activity messages into one batch, stopping before any permit message or size cap."""
    batch = []
    total_chars = 0
    for p_item, m_item in activities:
        if m_item.get("permit"):
            break
        t_item = str(m_item.get("text", ""))
        if batch and total_chars + len(t_item) > max_chars:
            break
        batch.append((p_item, t_item))
        total_chars += len(t_item)
    return batch


def handoff_text(msg, waiting):
    """Replay a still-open FINAL only when it is not already in the ordinary activity queue."""
    text = str(msg.get("text", ""))
    final_id = msg.get("finalId")
    if final_id and msg.get("finalText") and not any(
            queued.get("type") == "activity" and (queued.get("finalId") == final_id or
                _has_final_header(queued.get("text", ""), final_id))
            for _, queued in waiting):
        text += "\n\n" + msg["finalText"]
    return text


def failed_message(cop):
    """Failure text emitted when the bridge stops after hitting its start-failure or runaway circuit-breaker limit."""
    if getattr(cop, "runaway_rotations", 0) > AGY_MAX_RUNAWAY_ROTATIONS:
        return "the Antigravity insideman hit consecutive runaway turns; restart or resume to retry"
    return f"the insideman failed to start {cop.start_failures} times in a row"


def main():
    sess_dir, insideman_id, mode, main_cwd = sys.argv[1:5]
    owner = sys.argv[5] if len(sys.argv) > 5 else ""
    backend = sys.argv[6] if len(sys.argv) > 6 else "claude"
    if backend not in ("claude", "codex", "agy"):
        raise ValueError(f"unsupported backend: {backend}")
    state = os.path.join(sess_dir, "state") if backend == "claude" else os.path.join(sess_dir, "state", backend)
    inbox = os.path.join(state, "inbox")
    sent_dir = os.path.join(inbox, "sent")
    os.makedirs(sent_dir, exist_ok=True)

    # One insideman process per session. The lock is held by this bridge and by its insideman process, which may
    # outlive the bridge while it finishes a turn (a reload). The holder writes its main process's pid in the file:
    # held for our own main process, or for one that is gone, we wait; held for another live main process (a
    # second terminal on this session), that one drives the insideman and we stop.
    lock_path = os.path.join(state, "bridge.lock")
    lock = open(lock_path, "a+")
    deadline = time.time() + 900
    waited_for_user = False
    while True:
        if attached_pid(state):
            # the user has the insideman's session open (insideman-attach): wait, however long, until they leave it
            if mod_gone():
                return
            waited_for_user = True
            deadline = time.time() + 900
            time.sleep(0.5)
            continue
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if mod_gone():
                return
            try:
                with open(lock_path) as f:
                    holder = f.read().strip()
            except OSError:
                holder = ""
            if holder.isdigit() and holder != owner and pid_alive(int(holder)):
                emit("busy", other=True)
                return
            if time.time() > deadline:
                emit("busy", other=False)
                return
            time.sleep(0.5)
    lock.seek(0)
    lock.truncate()
    lock.write(owner)
    lock.flush()
    # what an earlier bridge had sent but not seen taken in goes out again (only now that the insideman is ours)
    for n in sorted(os.listdir(sent_dir)):
        os.replace(os.path.join(sent_dir, n), os.path.join(inbox, n))

    write_attach_info(state, backend)

    if waited_for_user:
        # what the user had the insideman keep may have changed the charter: the mod rebuilds the prompt first
        emit("resumed")
        time.sleep(2)

    if backend == "codex":
        cop = CodexInsideman(sess_dir, state, main_cwd, lock.fileno(), sent_dir, inbox)
    elif backend == "agy":
        cop = AgyInsideman(sess_dir, state, main_cwd, lock.fileno(), sent_dir, inbox)
    else:
        cop = Insideman(sess_dir, state, insideman_id, mode, main_cwd, lock.fileno(), sent_dir, inbox)
    has_handoff = getattr(cop, "has_handoff", False)
    restart_wanted = False
    permit_hold = False  # the user's own /insideman message is in a turn of its own: other activity waits
    permit_until = 0.0
    permit_path = ""
    close_permit(state)  # one left open by a bridge that stopped mid-turn is void: its token is in the history
    stopping = threading.Event()  # a signal only sets it: stop() takes locks the signal may have interrupted

    def stop():
        close_permit(state)
        if attached_pid(state):
            emit("paused")  # stopped by insideman-attach: the mod does not count it as a crash
        cop.close(wait=30)
        os._exit(0)

    def on_signal(*_):
        stopping.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGHUP, on_signal)
    status_at = 0.0
    while True:
        if stopping.is_set():
            stop()
        if hasattr(cop, "check_timeouts"):
            cop.check_timeouts()
        if time.time() - status_at >= 0.5:
            write_status(state, cop)
            status_at = time.time()
        if mod_gone():  # nobody would read what the insideman does with the next message: leave it in the inbox
            stop()
        if cop.start_failures >= MAX_START_FAILURES:
            close_permit(state)
            if has_handoff:  # join reader threads / on_exit even when the reviewer exited quickly (e.g. circuit breaker)
                cop.close(wait=30)
            emit("failed", text=failed_message(cop))
            return
        if permit_hold and (not cop.alive() or cop.quiet(0.5) or time.time() > permit_until):
            # the turn of the user's own message has ended (or the insideman is gone, or the permit expired). Nothing
            # else was written while it held, so a quiet insideman has taken that message in: confirmed now
            if cop.alive() and cop.quiet(0.5) and hasattr(cop, "taken"):
                cop.taken(permit_path)
            permit_hold = False
            close_permit(state)
        waiting = take_inbox(inbox, owner)
        for path, msg in [w for w in waiting if w[1].get("type") == "parallel"]:
            # The choice itself is durable in parallel.json; a repeated command also retries a failed transition.
            os.remove(path)
            if has_handoff:
                cop.start_failures = 0
                cop.retry_at = 0.0
                cop.handoff_requests = 0
                cop.handoff_at = 0.0
        for path, msg in [w for w in waiting if w[1].get("type") == "restart"]:
            # before the messages queued ahead of it, so they reach the restarted insideman (a new prompt or model);
            # new settings are also a new chance for an insideman that failed to start: no backoff wait for them
            restart_wanted = True
            os.remove(path)
            if not cop.alive():
                cop.retry_at = 0.0
        for path, msg in [w for w in waiting if w[1].get("type") == "stop"]:
            os.remove(path)
            stop()  # before any activity: a stop never waits behind a message
        parallel_pending = has_handoff and cop.switch_pending()
        handing_off = has_handoff and cop.awaiting_handoff
        if has_handoff and cop.ready:
            for path, msg in [w for w in waiting if w[1].get("type") == "handoff"]:
                if not cop.accepts_handoff(msg):
                    os.remove(path)  # an already completed or superseded handoff is not an activity message
        activities = [w for w in waiting if w[1].get("type") == "activity"]
        if activities and not (restart_wanted or parallel_pending or handing_off or permit_hold):
            path, msg = activities[0]
            text = str(msg.get("text", ""))
            permit = msg.get("permit")
            if permit:
                # the user's message waits for the insideman to be idle, so that no activity shares its turn
                if not (cop.alive() and not settled(cop)):
                    p = permit if isinstance(permit, dict) else {}
                    if cop.send(path, with_permit(state, text, str(p.get("words") or ""), str(p.get("scope") or ""))):
                        permit_hold, permit_until, permit_path = True, time.time() + PERMIT_SECONDS, path
                    else:
                        close_permit(state)  # not delivered: its token reached no one (the message goes again)
                    write_status(state, cop)  # at once: a waiting hook must not read the idle status from before it
                    status_at = time.time()
            elif getattr(cop, "sequential", False):
                batch = coalesce_activity_batch(activities)
                if batch:
                    cop.send_batch(batch)
                write_status(state, cop)
                status_at = time.time()
            else:
                cop.send(path, text)
                write_status(state, cop)  # at once: a waiting hook must not read the idle status from before it
                status_at = time.time()
        if restart_wanted or parallel_pending:
            # Never end a starting handshake or a user-permit turn just to switch modes. Once the old reviewer
            # is quiet, stop its process before starting the replacement under the same bridge lock.
            idle = not cop.alive() or ((not has_handoff or cop.ready) and cop.quiet(3))
            if idle and (not has_handoff or not permit_hold):
                cop.close(wait=RESTART_WAIT_S)
                if restart_wanted:
                    cop.retry_at = 0.0  # an explicitly requested restart permits a retry of failed settings
                if not cop.alive() and cop.can_start():
                    cop.start()
                    restart_wanted = False
                    emit("log", text="insideman restarting on the requested settings")
        elif handing_off:
            if not cop.alive() and cop.can_start():
                cop.start()
            elif cop.ready and not cop.busy and cop.can_start():
                for path, msg in waiting:
                    if cop.accepts_handoff(msg):
                        if cop.send(path, handoff_text(msg, waiting)):
                            cop.handoff_requests = 0
                        else:
                            cop.start_failures += 1
                            cop.retry_at = time.time() + min(300, 5 * 2 ** cop.start_failures)
                        write_status(state, cop)
                        status_at = time.time()
                        break  # other waiting activity is not delivered until this context turn completes
                else:
                    if time.time() - cop.handoff_at >= HANDOFF_ACK_RETRY_S:
                        if cop.handoff_requests >= MAX_START_FAILURES:
                            if getattr(cop, "handoff_reason", None) == "rules":
                                emit("log", text=f"{cop.backend_name}: did not receive the rules-update handoff context; restart or resume to retry")
                            elif getattr(cop, "handoff_reason", None) == "runaway":
                                emit("log", text=f"{cop.backend_name}: did not receive the recovery handoff context after conversation reset; restart or resume to retry")
                            else:
                                emit("log", text=f"{cop.backend_name}: did not receive the handoff context; retry /insideman parallel")
                            cop.start_failures = MAX_START_FAILURES
                        else:
                            cop.announce_ready()  # a failed or lost acknowledgement can be regenerated by the mod
        time.sleep(0.25)


if __name__ == "__main__":
    main()
