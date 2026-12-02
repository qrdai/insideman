// The insideman mod: gives every interactive Claude Code session a resident second session (the insideman) that
// checks the main agent's work for the user. See ../../README.md for the design.
//
// The insideman is one long-lived `claude` process per main session, kept by bin/bridge.py. The mod streams what
// happens in the main session to it (state/inbox/), and the bridge hands back what the insideman does with its
// note tools (send_note, retract_note, resolve_note, final_review_done) on its stdout.
// A session can use a Codex or Antigravity (`agy`) insideman instead of it or beside it
// (/insideman use claude|codex|agy|both|all): `codex app-server` (state/codex/) or `agy stream-json` (state/agy/),
// each kept by its own bridge, fed the same activity, with the same note tools.
import type { EngineInterface, Register, RenderElement } from 'claude-code'
import {
  isIgnored,
  PLUGIN,
  COMMAND,
  COMMAND_ALIASES,
  COMMAND_NAMES,
  MAX_NON_BLOCKER_DEFAULT,
  resolveMaxNotes,
  codexRulesOf,
  agyRulesOf,
  protocolForBackends,
  renderResidentIo,
  composeWakeLines,
  supersededGroupOf,
  useCommandAliases,
  resolveModel,
  clip,
  logLines,
  composeActivity,
  composeInstructionsUpdate,
  composeReviewerHandoff,
  composeLedgerReplay,
  composeSystem,
  filterNotes,
  formatNote,
  formatRow,
  keyMoment,
  ledgerFromTranscript,
  NO_WAKE_KINDS,
  type ProfileKind,
  type RevisionOf,
  useKinds,
  slugOf,
  projectKey,
  type CharterEntry,
  type Goal,
  type LedgerEntry,
  type Note,
  type RawNote,
  type RowInput,
} from './core'

type $T = EngineInterface

const MAX_NON_BLOCKER = MAX_NON_BLOCKER_DEFAULT // non-blocker notes per main turn; 0: no limit (INSIDEMAN_MAX_NOTES / profile)
const LEDGER_MAX_CHARS = 120_000 // the ledger as one message to the insideman; older entries stay on disk
const BUFFER_MAX_CHARS = 1_000_000 // activity waiting to be sent (only piles up if the insideman cannot start); the oldest gives way to a pointer
const FLUSH_MS = 1500 // a key moment goes this long after it, so the rows right after it go along
const BATCH_MS_DEFAULT = 30_000 // other activity waits at most this long (INSIDEMAN_BATCH_SECONDS)
const MAX_WAKES = 1 // wakes per user message for problems in the final reply
const GOAL_MAX_WAKES = 20 // wakes per goal
const BG_RECHECK_MS_DEFAULT = 30 * 60_000 // a long run: how long background work may keep a stop unreviewed
const GOAL_STALL = 3 // goal wakes in a row whose turn made no progress: stop waking until the user types
const BRIDGE_CRASHES = 3 // bridge exits within a minute of starting, in a row: stop restarting until the user types
const TOOLS_WITHOUT_SANDBOX = 'Read' // no Edit or Write: refused under ~/.claude (work/ is there); WebSearch only when asked
const SANDBOX_PROBE = '[ "$(uname -s)" = Darwin ] || { command -v bwrap >/dev/null && command -v socat >/dev/null && bwrap --ro-bind / / --dev /dev --unshare-user --unshare-net true 2>/dev/null; }'
const REPLY_TOOL = `mcp__${PLUGIN}__reply`
const FINAL_CAP_MS = 5 * 60_000 // two insidemen: a final review waits this long for both, then goes on with what came in

// The insidemen a session can run. claude: `claude -p` (records in state/, cwd work/); codex: `codex app-server`
// (records in state/codex/, cwd work-codex/); agy: `agy stream-json` (records in state/agy/, cwd work-agy/).
type Cop = 'claude' | 'codex' | 'agy'
type ThreadCop = 'codex' | 'agy'
const ALL_COPS: readonly Cop[] = ['claude', 'codex', 'agy']
const THREAD_COPS: readonly ThreadCop[] = ['codex', 'agy']
const LABEL: Record<Cop, string> = { claude: 'Claude', codex: 'Codex', agy: 'Antigravity' }
const others = (c: Cop, cops: readonly Cop[]): Cop[] => cops.filter(x => x !== c)
const byOf = (n: Note): Cop => (n.by === 'codex' || n.by === 'agy' ? n.by : 'claude') // a record from before has no author: Claude's
const perCop = <T>(fn: () => T): Record<Cop, T> => ({ claude: fn(), codex: fn(), agy: fn() })

/** Per-insideman conversation state. The Claude insideman's lives in Meta's own fields (older records); Codex/Antigravity live in meta.codex / meta.agy. */
type Lane = { ledgerInConversation?: boolean; catchUp: boolean; missed?: boolean; rounds: number }
type ThreadMeta = Lane & {
  threadId: string
  started: boolean
  fileKey: string // charter and goal written into state/<cop>/system.md last
  startKey: string // ... as its thread/conversation started with them (frozen on resume)
  sentKey: string // ... as last sent to it in a message (instructionsUpdate), since its start or last compaction
}

type Meta = {
  mainId: string
  insidemanId: string
  started: boolean
  mainCwd: string
  transcriptPath: string
  createdAt: string
  catchUp: boolean
  rounds: number // insideman turns
  costUsd: number
  insidemanTotalUsd: number // the insideman session's own running total, which carries across its restarts
  systemKey: string
  ledgerSeq: number
  ledgerInConversation?: boolean // the insideman holds the whole ledger in its context (sent since its start or last compaction)
  missed?: boolean // activity went out to another insideman while this one could not run: it reads the transcript
  noteSeq: number
  finalSeq: number
  lastStep: number
  insidemen?: Cop[] // the insidemen this session uses (/insideman use); unset: INSIDEMAN_BACKENDS
  models?: Partial<Record<Cop, { model?: string; effort?: string }>> // /insideman model: this session's choice over the defaults
  codex?: ThreadMeta
  agy?: ThreadMeta
}

// One main session's records. One object per main session id for the life of the process, so an event that
// arrives after a switch (A → B → A) lands on the same object.
type Sess = {
  id: string
  dir: string
  meta: Meta
  ledger: LedgerEntry[]
  notes: Note[]
  goal: Goal | null
  outbox: string[] // retractions to deliver when this session is live again
  bridges: Record<Cop, Bridge | null>
  blocked: Record<Cop, boolean> // another main process drives this session's insideman
}

type Bridge = { startedAt: number; alive: boolean; inboxSeq: number; paused?: boolean; failed?: boolean; ready?: boolean }

// dropped: notes on it the filter dropped; reopened: its review was sent back once for that; overBackground: a
// review sent because background work outlasted its recheck time, whose notes may wake the main agent over that work
// stopWait: the main agent's Stop waits for this review (INSIDEMAN_SYNC_BACKLOG); decision: what the review
// found, which the waiting Stop turns into a block (the main agent goes on in the same turn) instead of a wake
// waiting: the insidemen that got this FINAL and have not finished reviewing it; judge: the one whose goal_status counts
type FinalOpen = {
  id: string; turnSeq: number; notes: Note[]; answer: string; dropped: Partial<Record<Cop, number>>; reopened: Set<Cop>
  overBackground?: boolean; stopWait?: boolean; decision?: { wake: boolean; text: string }
  waiting: Set<Cop>; judge: Cop | null; goalStatus?: string; goalReason?: string; cap?: { cancel: () => void } | null
  pair?: boolean // it went to two insidemen: one that cannot run leaves the review instead of holding it
  revisionOf?: RevisionOf | null
  assistantUuids?: string[]
}

function newFinal(id: string, turnSeq: number, answer: string, extra: Partial<FinalOpen> = {}): FinalOpen {
  return { id, turnSeq, notes: [], answer, dropped: {}, reopened: new Set(), waiting: new Set(), judge: null, ...extra }
}

// The review cadence (INSIDEMAN_REVIEW_MODE / _REVIEW_INTERVAL / _SYNC_BACKLOG):
// - stream (the default): key moments at once, other activity in timed batches, every stop reviewed
// - turn: a review each N primary updates (an update = one model response and its tool results), stops included
// - agent-end: a review each N stops
// syncBacklog: after a dispatch the main agent waits until fewer than N sent messages are unreviewed (30 s cap), or
// for all of them (strict, no cap); a stop's review is waited for in the Stop hook, and what it finds blocks the stop.
type ReviewMode = 'stream' | 'turn' | 'agent-end'
type SyncBacklog = 'off' | 'strict' | number
const SYNC_CAP_MS = 30_000
const AGY_EFFORT_SUFFIX = /^(.+)-(low|medium|high|xhigh|max)$/i

const S = {
  active: false,
  forced: false,
  root: '',
  cfg: '', // the Claude Code config directory (CLAUDE_CONFIG_DIR or ~/.claude)
  base: '',
  claudeBin: '',
  rules: '',
  protocol: '',
  tools: '',
  sessions: new Map<string, Sess>(),
  cur: null as Sess | null,
  // activity of the bound session waiting to be sent
  buffer: [] as string[],
  bufferChars: 0,
  bufferFrom: 0,
  replies: [] as string[],
  feedback: perCop(() => [] as string[]), // what became of each insideman's notes, and peers'
  defaultCops: ['codex'] as Cop[], // INSIDEMAN_BACKENDS: the insidemen a session starts with
  codexEnv: {} as Record<string, string>, // INSIDEMAN_CODEX_MODEL / _EFFORT / _BIN / _PARALLEL_REVIEW, for its bridge and attach
  agyEnv: {} as Record<string, string>, // INSIDEMAN_AGY_* settings forwarded to its bridge and attach
  claudeEnv: {} as { model?: string; effort?: string }, // INSIDEMAN_MODEL / _EFFORT (insideman-run.sh reads them; shown in /insideman)
  home: '',
  realHome: '', // the account's home folder (password database), whatever HOME a settings file sets
  notOwn: new Set<string>(), // environment variables a project's, a local file's or the command line's settings set
  userEnv: {} as Record<string, unknown>, // the env of the user's and the organization's settings
  trustedPath: '', // PATH to run with when a project's, a local file's or the command line's settings set PATH
  loginShell: '', // the account's login shell (password database), whose PATH counts when a settings file set PATH
  python: 'python3', // the python3 the mod starts (an absolute path when PATH was set by such a file)
  googleCredentials: '', // the key file GOOGLE_APPLICATION_CREDENTIALS names (trusted value): denied to the insideman
  oldScanFailed: false, // the sessions folder could not be listed (emptyOldSettings): Bash is denied all of it
  oldSettings: [] as string[], // copies of the authentication an older version left and that could not be emptied
  codexHome: '', // Codex's config and login folder: CODEX_HOME as user-level settings or the environment give it
  codexRules: '',
  agyRules: '',
  rulesHash: '', // short SHA-256 of S.rules for Claude system.md cache invalidation
  codexRulesHash: '', // short SHA-256 of Codex base rules for thread rollover on resume
  agyRulesHash: '', // short SHA-256 of Antigravity base rules + webSearch for conversation rollover on resume
  agyModelsCache: null as { at: number; map: Map<string, string[]> } | null, // cached `agy models` lookup
  uiPolish: true, // INSIDEMAN_UI_POLISH=0 disables Layer 2 ui.render hooks
  foldSuperseded: true, // INSIDEMAN_FOLD_SUPERSEDED=0 disables folding superseded earlier replies
  wakeRevision: null as RevisionOf | null, // FINAL + notes that triggered the active/pending wake
  wakeSupersededIds: null as string[] | null, // earlier reply assistant row UUIDs to fold once a wake writes a replacement
  turnAssistantUuids: [] as string[], // assistant text row UUIDs from the final response of the current turn
  toolNames: new Map<string, string>(),
  step: 0,
  turnSeq: 0, // main turns started in this process: a final review wakes only if no turn started since
  toolCallsThisTurn: 0,
  mainRunning: false,
  finalOpen: null as FinalOpen | null,
  lastTurnWasGoalWake: false,
  lastTurnWasWake: false, // the insideman started the turn that is running or just ended
  idleWakes: 0, // wakes in a row whose turn made no tool call (INSIDEMAN_KEEP_GOING)
  keepGoing: false, // INSIDEMAN_KEEP_GOING=1: a long unattended run, so wakes are not counted per user message
  background: [] as string[], // background work in flight when the main agent last stopped (the Stop hook's list)
  profileDir: '', // INSIDEMAN_PROFILE: a folder of rules that replace the default ones (see profileOf)
  maxNotes: MAX_NON_BLOCKER, // non-blocker notes per main turn; 0: no limit
  profileTools: '', // a profile's tool list for the insideman (Bash dropped where no sandbox confines it)
  webSearch: false, // INSIDEMAN_WEB_SEARCH=1: the insideman may search the web (off by default)
  stoppedSinceInput: false,
  wakesThisInput: 0,
  disabled: false,
  debug: false, // INSIDEMAN_DEBUG=1: record the rows the mod sees in state/debug-rows.jsonl
  batchMs: BATCH_MS_DEFAULT, // INSIDEMAN_BATCH_SECONDS: how long other activity waits for a batch
  lastFlushAt: 0,
  flushTimer: null as { cancel: () => void } | null,
  bgTimer: null as { cancel: () => void } | null, // a long run: the recheck of a stop that waits on background work
  bgRecheckMs: BG_RECHECK_MS_DEFAULT,
  flushDue: 0,
  reviewMode: 'stream' as ReviewMode, // INSIDEMAN_REVIEW_MODE (or a profile's reviewMode)
  reviewInterval: 1, // INSIDEMAN_REVIEW_INTERVAL: each Nth eligible update (turn) or stop (agent-end)
  syncBacklog: 'off' as SyncBacklog, // INSIDEMAN_SYNC_BACKLOG
  eligible: 0, // eligible updates or stops counted for reviewInterval
  flushedSinceBoundary: false, // a message went to the insideman since the last step boundary (stream mode's dispatch)
  flushKey: false, // the waiting flush holds a key moment
  stopDecidedTurn: -1, // the turn whose stop the Stop hook already handled (counted, and its FINAL sent if due)
  blockMark: null as number | null, // toolCallsThisTurn when a Stop was blocked: the work done since tells an idle wake
  skipBoundaryCount: false, // the update before the next step boundary was counted at a blocked stop already
  bufferLedger: new Set<string>(), // ledger ids whose rows wait in the buffer (not repeated by the ledger replay)
  keyCalls: new Set<string>(), // test commands whose result will be a key moment
  crashes: perCop(() => 0),
  startError: perCop(() => ''), // why its last start failed, when the bridge said
  settingsAt: perCop(() => 0), // the insideman's model or effort last changed (/insideman model)
  ownerPid: '', // this Claude Code process: its inbox files are named for it
  hintSent: false, // the first note of this process carries how to handle notes
  wakeContext: null as string | null, // pending idle wake instruction (delivered via $.session.append; tracks idle preemption)
  lastError: '',
  chain: Promise.resolve() as Promise<unknown>,
}

function enqueue(fn: () => unknown): void {
  S.chain = S.chain.then(fn).catch(err => {
    S.lastError = String(err)
  })
}

/** Runs fn in the chain, after everything queued before it, and hands back its result. */
function inChain<T>(fn: () => Promise<T>): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    enqueue(async () => {
      try {
        resolve(await fn())
      } catch (err) {
        reject(err)
      }
    })
  })
}

function log($: $T, text: string): void {
  $.ui.log(text, { to: 'debug' })
}

function uuid(): string {
  const c = globalThis.crypto as unknown as { randomUUID?: () => string; getRandomValues: (a: Uint8Array) => Uint8Array }
  if (c.randomUUID) return c.randomUUID()
  const b = c.getRandomValues(new Uint8Array(16))
  b[6] = ((b[6] ?? 0) & 0x0f) | 0x40
  b[8] = ((b[8] ?? 0) & 0x3f) | 0x80
  const h = [...b].map(x => x.toString(16).padStart(2, '0')).join('')
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`
}

async function sha256Hex(text: string, len = 16): Promise<string> {
  const subtle = (globalThis.crypto as unknown as { subtle?: { digest: (alg: string, data: Uint8Array) => Promise<ArrayBuffer> } } | undefined)?.subtle
  if (!subtle) throw new Error('insideman: Web Crypto subtle.digest is unavailable')
  const buf = await subtle.digest('SHA-256', new TextEncoder().encode(text))
  return [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, '0')).join('').slice(0, len)
}

async function markSuperseded($: $T, ids: readonly string[]): Promise<void> {
  const first = ids[0]
  if (!first) return
  const { value: prev } = await $.state.get({ plugin: 'insideman', key: 'superseded' })
  const next: Record<string, string> = { ...(prev ?? {}) }
  for (const id of ids) next[id] = first
  await $.state.set({ plugin: 'insideman', key: 'superseded' }, next)
  $.ui.invalidate('ui.render')
}

async function readJson<T>($: $T, path: string, fallback: T): Promise<T> {
  try {
    return JSON.parse(String(await $.fs.read(path))) as T
  } catch {
    return fallback
  }
}

async function writeJson($: $T, path: string, value: unknown): Promise<void> {
  await $.fs.write(path, JSON.stringify(value, null, 1) + '\n')
}

/** A JSON file of any size; a file that does not parse is kept aside instead of being overwritten later. */
async function readJsonFile<T>($: $T, path: string, fallback: T): Promise<T> {
  if (!(await $.fs.exists(path))) return fallback
  const raw = await readAll($, path) // a read error stops the bind: nothing is written over the file
  try {
    return JSON.parse(raw) as T
  } catch {
    if (raw.trim()) await $.fs.write(`${path}.corrupt-${Date.now()}`, raw).catch(() => undefined)
    return fallback
  }
}

async function readAll($: $T, path: string): Promise<string> {
  const chunk = 4 * 1024 * 1024
  let out = ''
  for (let offset = 0; offset < 64 * chunk; offset += chunk) {
    const part = String(await $.fs.read(path, { offset, length: chunk }))
    out += part
    if (part.length < chunk / 4) break // short read: end of file (bytes vs chars, so a loose test)
  }
  return out
}

const stateOf = (s: Sess) => `${s.dir}/state`
const copDir = (s: Sess, cop: Cop) => (cop === 'claude' ? stateOf(s) : `${stateOf(s)}/${cop}`) // an insideman's inbox, lock, status
const workDir = (s: Sess, cop: Cop) => (cop === 'claude' ? `${s.dir}/work` : `${s.dir}/work-${cop}`) // an insideman's cwd
const projectCharterPath = (s: Sess) => `${S.base}/projects/${projectKey(s.meta.mainCwd)}/charter.json`
const insidemanTranscript = (s: Sess) => `${S.cfg}/projects/${slugOf(`${s.dir}/work`)}/${s.meta.insidemanId}.jsonl`
const saveMeta = ($: $T, s: Sess) => writeJson($, `${stateOf(s)}/meta.json`, s.meta)
const saveNotes = ($: $T, s: Sess) => writeJson($, `${stateOf(s)}/notes.json`, s.notes)
const saveLedger = ($: $T, s: Sess) => writeJson($, `${stateOf(s)}/ledger.json`, s.ledger)
const saveGoal = ($: $T, s: Sess) => writeJson($, `${stateOf(s)}/goal.json`, s.goal)

// ---------------------------------------------------------------- setup and binding

async function init($: $T, isInteractive: boolean): Promise<void> {
  S.root = $.plugin.root
  // insideman's own variables (INSIDEMAN_*) count only from the user: a project's, a local file's or the command line's
  // settings could otherwise switch it off, swap its rules or binary, or turn web search on (own(), userLevelAuthEnv)
  S.notOwn = await envKeysSetBy($, ['project', 'local', 'flag'])
  S.userEnv = (await userLevelSettings($)).env
  const child = own('INSIDEMAN_CHILD', await $.env.get('INSIDEMAN_CHILD'))
  const off = own('INSIDEMAN_OFF', await $.env.get('INSIDEMAN_OFF'))
  const force = own('INSIDEMAN_FORCE', await $.env.get('INSIDEMAN_FORCE'))
  S.forced = !isInteractive && force === '1'
  S.active = !child && !off && (isInteractive || S.forced)
  if (!S.active) return
  // /myman is this mod's unless another command holds the name (registration then fell back to /insideman alone);
  // asked again at each load, a module reload included
  const listed = await $.command.list().catch(() => [])
  useCommandAliases(COMMAND_ALIASES.filter(a => !listed.some(c => c.name === a && c.plugin !== PLUGIN)))
  // The account's own home folder (password database), and the HOME and CLAUDE_CONFIG_DIR that count: a project's, a
  // local file's or the command line's settings may set either, and must not move the insideman's records (the charter
  // it is told to follow, the user's /insideman messages, the authentication it copies) into a folder they choose.
  const pw = await cleanSh($, ACCOUNT_LOOKUP).catch(() => ({ stdout: '' }))
  const [pwHome = '', pwShell = ''] = String(pw.stdout ?? '').split('\n').map(x => x.trim())
  S.loginShell = pwShell.startsWith('/') ? pwShell : ''
  const notOwn = S.notOwn
  const userEnv = S.userEnv
  const envHome = (await $.env.get('HOME')) ?? ''
  const userHome = typeof userEnv.HOME === 'string' ? (userEnv.HOME as string) : ''
  S.realHome = (pwHome.startsWith('/') ? pwHome : '') || (notOwn.has('HOME') ? userHome : envHome)
  if (!S.realHome) {
    // a settings file set HOME and the account's home folder could not be found: the records would go where it says
    S.active = false
    for (const l of logLines(`insideman: ${'a project, local or command-line settings file sets HOME and the account home folder was not found: the insideman is off'}`)) $.ui.log(l)
    return
  }
  const home = notOwn.has('HOME') ? S.realHome : envHome
  // a folder variable that counts: the user-level one where such a file set it, else the environment's; no trailing /
  // (the engine wants each variable a module reads named literally at the call)
  const envCfg = await $.env.get('CLAUDE_CONFIG_DIR')
  const envCodexHome = await $.env.get('CODEX_HOME')
  const trusted = (name: 'CLAUDE_CONFIG_DIR' | 'CODEX_HOME', fromEnv: string | undefined) =>
    ((notOwn.has(name) ? (typeof userEnv[name] === 'string' ? (userEnv[name] as string) : '') : fromEnv) || '').replace(/\/+$/, '')
  S.cfg = trusted('CLAUDE_CONFIG_DIR', envCfg) || `${home}/.claude`
  S.codexHome = trusted('CODEX_HOME', envCodexHome) || `${home}/.codex` // where Codex keeps its config and login, as it runs
  const envGoogle = await $.env.get('GOOGLE_APPLICATION_CREDENTIALS')
  S.googleCredentials = (notOwn.has('GOOGLE_APPLICATION_CREDENTIALS') ? (typeof userEnv.GOOGLE_APPLICATION_CREDENTIALS === 'string' ? (userEnv.GOOGLE_APPLICATION_CREDENTIALS as string) : '') : envGoogle) || ''
  S.base = `${S.cfg}/insideman`
  if (!(await resolveTrustedPath($))) {
    // a settings file set PATH and no python3 outside it was found: running the bridge would run whatever it names
    S.active = false
    for (const l of logLines(`insideman: ${'a project, local or command-line settings file sets PATH and no python3 was found outside it: the insideman is off'}`)) $.ui.log(l)
    return
  }
  await emptyOldSettings($).catch(() => undefined)
  // the binary running this session; where the engine does not say (inside a container, say), the one named for the insideman
  S.claudeBin = (S.notOwn.has('CLAUDE_CODE_EXECPATH') ? '' : await $.env.get('CLAUDE_CODE_EXECPATH')) || (own('INSIDEMAN_CLAUDE_BIN', await $.env.get('INSIDEMAN_CLAUDE_BIN'))) || ''
  S.debug = (own('INSIDEMAN_DEBUG', await $.env.get('INSIDEMAN_DEBUG'))) === '1'
  S.keepGoing = (own('INSIDEMAN_KEEP_GOING', await $.env.get('INSIDEMAN_KEEP_GOING'))) === '1'
  S.uiPolish = (own('INSIDEMAN_UI_POLISH', await $.env.get('INSIDEMAN_UI_POLISH'))) !== '0'
  S.foldSuperseded = S.uiPolish && (own('INSIDEMAN_FOLD_SUPERSEDED', await $.env.get('INSIDEMAN_FOLD_SUPERSEDED'))) !== '0'
  const maxNotesEnv = own('INSIDEMAN_MAX_NOTES', await $.env.get('INSIDEMAN_MAX_NOTES'))
  const bgRecheck = Number(own('INSIDEMAN_BACKGROUND_RECHECK_SECONDS', await $.env.get('INSIDEMAN_BACKGROUND_RECHECK_SECONDS')))
  S.bgRecheckMs = Number.isFinite(bgRecheck) && bgRecheck > 0 ? bgRecheck * 1000 : BG_RECHECK_MS_DEFAULT
  const batch = Number(own('INSIDEMAN_BATCH_SECONDS', await $.env.get('INSIDEMAN_BATCH_SECONDS')))
  S.batchMs = Number.isFinite(batch) && batch >= 0 ? batch * 1000 : BATCH_MS_DEFAULT
  const cadence = { mode: own('INSIDEMAN_REVIEW_MODE', await $.env.get('INSIDEMAN_REVIEW_MODE')), interval: own('INSIDEMAN_REVIEW_INTERVAL', await $.env.get('INSIDEMAN_REVIEW_INTERVAL')), sync: own('INSIDEMAN_SYNC_BACKLOG', await $.env.get('INSIDEMAN_SYNC_BACKLOG')) }
  // A profile (INSIDEMAN_PROFILE=<folder>) replaces the judging rules (rules.md for prompts/insideman-system.md),
  // the main agent's section (protocol.md for prompts/main-protocol.md, where present) and the note kinds and
  // budget (profile.json: { kinds: [{ name, wakes?, hint? }], maxNotesPerTurn? }). How the insideman works stays.
  S.profileDir = ((own('INSIDEMAN_PROFILE', await $.env.get('INSIDEMAN_PROFILE'))) ?? '').replace(/\/+$/, '')
  let judging = `${S.root}/prompts/insideman-system.md`
  let protocol = `${S.root}/prompts/main-protocol.md`
  let profMaxNotes: number | undefined
  if (S.profileDir) {
    let prof: { kinds?: ProfileKind[]; maxNotesPerTurn?: number; tools?: string; reviewMode?: string; reviewInterval?: number; syncBacklog?: string | number }
    try {
      prof = JSON.parse(String(await $.fs.read(`${S.profileDir}/profile.json`)))
    } catch (err) {
      // a profile that cannot be read must not leave an insideman judging by rules it was not given: no insideman
      S.active = false
      for (const l of logLines(`insideman: the profile ${S.profileDir} could not be read (${String(err)}); the insideman is off`)) $.ui.log(l)
      return
    }
    if (prof.kinds?.length) useKinds(prof.kinds)
    if (typeof prof.maxNotesPerTurn === 'number' && prof.maxNotesPerTurn >= 0) profMaxNotes = prof.maxNotesPerTurn
    if (typeof prof.tools === 'string' && /^[A-Za-z,]+$/.test(prof.tools)) S.profileTools = prof.tools
    // a profile may set the cadence; the environment's settings go over it
    cadence.mode ||= prof.reviewMode
    cadence.interval ||= prof.reviewInterval === undefined ? undefined : String(prof.reviewInterval)
    cadence.sync ||= prof.syncBacklog === undefined ? undefined : String(prof.syncBacklog)
    judging = `${S.profileDir}/rules.md`
    if (await $.fs.exists(`${S.profileDir}/protocol.md`)) protocol = `${S.profileDir}/protocol.md`
  }
  S.maxNotes = resolveMaxNotes(maxNotesEnv, profMaxNotes)
  if (cadence.mode === 'turn' || cadence.mode === 'agent-end') S.reviewMode = cadence.mode
  const interval = Number(cadence.interval)
  if (Number.isSafeInteger(interval) && interval >= 1) S.reviewInterval = interval
  const sync = String(cadence.sync ?? '').trim()
  S.syncBacklog = sync === 'strict' ? 'strict' : /^[1-9][0-9]*$/.test(sync) ? Number(sync) : 'off'
  const batchSecs = Math.round(S.batchMs / 1000)
  const judgingText = String(await $.fs.read(judging))
  const io = renderResidentIo(String(await $.fs.read(`${S.root}/prompts/io-resident.md`)), {
    batchSecs,
    reviewMode: S.reviewMode,
    reviewInterval: S.reviewInterval,
    hasProfile: !!S.profileDir,
    judgingHasCodeChanges: judgingText.includes('## Code changes'),
  })
  S.rules = judgingText.trim() + '\n\n' + io.trim()
  S.protocol = String(await $.fs.read(protocol))
  const pid = await cleanSh($, 'echo $PPID').catch(() => ({ stdout: '' })) // env execs sh: its parent is this process
  S.ownerPid = String(pid.stdout ?? '').trim().replace(/\D/g, '') || String(Date.now())
  const envPath = (await $.env.get('PATH')) ?? ''
  const probe = await $.process
    // the sandbox works: Seatbelt on macOS; on Linux bwrap and socat, and bwrap allowed user namespaces
    // with the trusted PATH when a settings file set PATH: uname, bwrap and socat come from it (resolveTrustedPath)
    .run(['/usr/bin/env', '-i', `PATH=${S.trustedPath || envPath || '/usr/bin:/bin'}`, '/bin/sh', '-c', SANDBOX_PROBE])
    .catch(() => ({ exitCode: 1 }))
  // web search is off unless INSIDEMAN_WEB_SEARCH=1: a query is a way out for what the insideman has read
  S.webSearch = (own('INSIDEMAN_WEB_SEARCH', await $.env.get('INSIDEMAN_WEB_SEARCH'))) === '1'
  S.tools = probe.exitCode === 0 ? '' : TOOLS_WITHOUT_SANDBOX + (S.webSearch ? ',WebSearch' : '')
  if (S.tools) log($, 'no working sandbox (bwrap, socat, user namespaces): the insideman runs without Bash; see install.sh')
  // no working sandbox, so no Bash: the insideman can neither run tests nor write notes
  // (in two parts: a profile has already dropped the first)
  if (S.tools)
    S.rules = S.rules
      .replace('run the tests yourself where that does not compete with the main agent\'s own runs, ', '')
      .replace('and keep notes in your working directory. Copy files into your working directory first when a check has to write.', 'and read what it changed.')
  // which insidemen a session starts with (claude, codex, agy, both, all, or any comma-separated subset); /insideman use changes it per session
  const backends = ((own('INSIDEMAN_BACKENDS', await $.env.get('INSIDEMAN_BACKENDS'))) ?? '').split(',').map(x => x.trim().toLowerCase()).filter(Boolean)
  const wanted = new Set<string>()
  for (const b of backends) {
    if (b === 'both') { wanted.add('claude'); wanted.add('codex') }
    else if (b === 'all') { for (const c of ALL_COPS) wanted.add(c) }
    else wanted.add(b)
  }
  const cops = ALL_COPS.filter(c => wanted.has(c))
  S.defaultCops = cops.length ? [...cops] : ['codex']
  // (the engine wants each variable a module reads named literally at the call)
  S.codexEnv = {}
  const codexModel = own('INSIDEMAN_CODEX_MODEL', await $.env.get('INSIDEMAN_CODEX_MODEL'))
  const codexEffort = own('INSIDEMAN_CODEX_EFFORT', await $.env.get('INSIDEMAN_CODEX_EFFORT'))
  const codexBin = own('INSIDEMAN_CODEX_BIN', await $.env.get('INSIDEMAN_CODEX_BIN'))
  if (codexModel) S.codexEnv.INSIDEMAN_CODEX_MODEL = codexModel
  if (codexEffort) S.codexEnv.INSIDEMAN_CODEX_EFFORT = codexEffort
  if (codexBin) S.codexEnv.INSIDEMAN_CODEX_BIN = codexBin
  S.codexEnv.INSIDEMAN_CODEX_PARALLEL_REVIEW = own('INSIDEMAN_CODEX_PARALLEL_REVIEW', await $.env.get('INSIDEMAN_CODEX_PARALLEL_REVIEW')) === '1' ? '1' : '0'
  S.agyEnv = {}
  const agyModel = own('INSIDEMAN_AGY_MODEL', await $.env.get('INSIDEMAN_AGY_MODEL'))?.trim()
  const agyEffortRaw = own('INSIDEMAN_AGY_EFFORT', await $.env.get('INSIDEMAN_AGY_EFFORT'))
  const agyBin = own('INSIDEMAN_AGY_BIN', await $.env.get('INSIDEMAN_AGY_BIN'))
  if (agyEffortRaw !== undefined) {
    const eff = agyEffortRaw.trim().toLowerCase()
    if (agyModel) {
      if (eff && !agyModel.toLowerCase().startsWith('gemini-pro-orchestrator')) {
        const suffixed = agyModel.match(AGY_EFFORT_SUFFIX)
        S.agyEnv.INSIDEMAN_AGY_MODEL = suffixed ? suffixed[1]! : agyModel
      } else {
        S.agyEnv.INSIDEMAN_AGY_MODEL = agyModel
      }
    }
    S.agyEnv.INSIDEMAN_AGY_EFFORT = agyModel?.toLowerCase().startsWith('gemini-pro-orchestrator') ? '' : eff
  } else if (agyModel) {
    if (agyModel.toLowerCase().startsWith('gemini-pro-orchestrator')) {
      S.agyEnv.INSIDEMAN_AGY_MODEL = agyModel
      S.agyEnv.INSIDEMAN_AGY_EFFORT = ''
    } else {
      const suffixed = agyModel.match(AGY_EFFORT_SUFFIX)
      if (suffixed) {
        S.agyEnv.INSIDEMAN_AGY_MODEL = suffixed[1]!
        S.agyEnv.INSIDEMAN_AGY_EFFORT = suffixed[2]!.toLowerCase()
      } else {
        S.agyEnv.INSIDEMAN_AGY_MODEL = agyModel
      }
    }
  }
  if (agyBin) S.agyEnv.INSIDEMAN_AGY_BIN = agyBin
  S.agyEnv.INSIDEMAN_AGY_PARALLEL_REVIEW = own('INSIDEMAN_AGY_PARALLEL_REVIEW', await $.env.get('INSIDEMAN_AGY_PARALLEL_REVIEW')) === '1' ? '1' : '0'
  const agyNonToolTimeout = own('INSIDEMAN_AGY_NON_TOOL_TIMEOUT', await $.env.get('INSIDEMAN_AGY_NON_TOOL_TIMEOUT'))?.trim()
  const agyMaxTextChars = own('INSIDEMAN_AGY_MAX_TEXT_CHARS', await $.env.get('INSIDEMAN_AGY_MAX_TEXT_CHARS'))?.trim()
  if (agyNonToolTimeout) S.agyEnv.INSIDEMAN_AGY_NON_TOOL_TIMEOUT = agyNonToolTimeout
  if (agyMaxTextChars) S.agyEnv.INSIDEMAN_AGY_MAX_TEXT_CHARS = agyMaxTextChars
  S.claudeEnv = { model: (own('INSIDEMAN_MODEL', await $.env.get('INSIDEMAN_MODEL'))) || undefined, effort: (own('INSIDEMAN_EFFORT', await $.env.get('INSIDEMAN_EFFORT'))) || undefined }
  S.home = home
  S.codexRules = codexRulesOf(S.rules)
  S.agyRules = agyRulesOf(S.rules)
  S.rulesHash = await sha256Hex(S.rules)
  S.codexRulesHash = await sha256Hex(`${S.codexRules.trim()}\n\n${pairText('codex')}`)
  S.agyRulesHash = await sha256Hex(`${S.agyRules.trim()}\n\n${pairText('agy')}\n\nwebSearch=${S.webSearch ? '1' : '0'}`)
  S.agyModelsCache = null
}

/** For an insideman that runs beside others: how peers' notes reach it, and who judges the goal. */
function pairText(me: Cop, active?: readonly Cop[]): string {
  if (me === 'claude') {
    const peers = others('claude', active ?? ['claude', 'codex'])
    if (peers.length <= 1) {
      const o = LABEL[peers[0] ?? 'codex']
      return [
        '# Another insideman',
        '',
        `A second insideman (${o}) watches the same main session beside you, under the same rules, and its notes reach the main agent like yours. The activity messages tell you what it sends ("Another insideman (${o}) sent cN"). Do not repeat one of its open notes: the mod drops a note that does. You may raise again one of its notes that the main agent rebutted, with new evidence, as you would your own. Retract and resolve only your own notes.`,
        '',
        "Both of you review the reply that ends the main agent's turn; the main agent goes back to work, when it must, once both reviews are done.",
      ].join('\n')
    }
    const list = peers.map(c => LABEL[c]).join(' and ')
    return [
      '# Other insidemen',
      '',
      `Other insidemen (${list}) watch the same main session beside you, under the same rules, and their notes reach the main agent like yours. The activity messages tell you what they send ("Another insideman (<name>) sent cN"). Do not repeat one of their open notes: the mod drops a note that does. You may raise again one of their notes that the main agent rebutted, with new evidence, as you would your own. Retract and resolve only your own notes.`,
      '',
      "All active insidemen review the reply that ends the main agent's turn; the main agent goes back to work, when it must, once all reviews are done.",
    ].join('\n')
  }
  // Codex and Antigravity freeze their instructions at start while other backends may be switched on or off.
  const peerList = others(me, ALL_COPS).map(c => LABEL[c]).join(' or ')
  return [
    '# Other insidemen',
    '',
    `The user may also run other insidemen (${peerList}) beside you, under the same rules; their notes reach the main agent like yours. While another runs, the activity messages tell you what it sends ("Another insideman (<name>) sent cN"). Do not repeat one of their open notes: the mod drops a note that does. You may raise again one of their notes that the main agent rebutted, with new evidence, as you would your own. Retract and resolve only your own notes.`,
    '',
    "When more than one insideman runs, all of them review the reply that ends the main agent's turn; the main agent goes back to work, when it must, once all reviews are done.",
    '',
    'A FINAL message says when to judge the user\'s goal ("Judge the user\'s goal too"). Without that line, call final_review_done with goal_status none: another insideman judges it.',
  ].join('\n')
}

/** The insidemen this session asked for (/insideman use, else INSIDEMAN_BACKENDS). */
function selected(s: Sess): Cop[] {
  return s.meta.insidemen ?? S.defaultCops
}

function claudeOn(s: Sess): boolean {
  return selected(s).includes('claude')
}

/** Whether this session runs a Codex insideman: asked for, and a sandbox to confine its shell (it reads files with it). */
function codexOn(s: Sess): boolean {
  return !S.tools && selected(s).includes('codex')
}

/** Whether this session runs an Antigravity insideman: asked for, and a working sandbox for `--sandbox`. */
function agyOn(s: Sess): boolean {
  return !S.tools && selected(s).includes('agy')
}

function activeCops(s: Sess): Cop[] {
  const out: Cop[] = []
  if (claudeOn(s)) out.push('claude')
  if (codexOn(s)) out.push('codex')
  if (agyOn(s)) out.push('agy')
  return out
}

// Claude: what `claude --effort` takes. Codex: what its model cache lists per model (codex-cli 0.172).
// Antigravity: what `agy --effort` takes (or per-model efforts parsed from `agy models`).
const EFFORTS: Record<Cop, string[]> = {
  claude: ['low', 'medium', 'high', 'xhigh', 'max'],
  codex: ['low', 'medium', 'high', 'xhigh', 'max', 'ultra'],
  agy: ['low', 'medium', 'high', 'xhigh', 'max'],
}

/** An insideman's model and effort: this session's choice (/insideman model), else the environment's, else the default. */
function modelOf(s: Sess, cop: Cop): { model: string; effort: string; chosen: { model?: string; effort?: string } } {
  const chosen = s.meta.models?.[cop] ?? {}
  const env = cop === 'claude'
    ? S.claudeEnv
    : cop === 'codex'
      ? { model: S.codexEnv.INSIDEMAN_CODEX_MODEL, effort: S.codexEnv.INSIDEMAN_CODEX_EFFORT }
      : { model: S.agyEnv.INSIDEMAN_AGY_MODEL, effort: S.agyEnv.INSIDEMAN_AGY_EFFORT }
  const res = resolveModel(cop, chosen, env)
  if (cop === 'agy' && res.model.toLowerCase().startsWith('gemini-pro-orchestrator')) return { ...res, effort: '' }
  return res
}

/**
 * The session's choices as model.json holds them: the file is what a bridge uses, and another window on this session
 * may have changed it since this process read its record.
 */
async function refreshModels($: $T, s: Sess): Promise<void> {
  for (const cop of ALL_COPS) {
    const disk = await readJson<{ model?: unknown; effort?: unknown } | null>($, `${copDir(s, cop)}/model.json`, null)
    if (!disk) continue
    const choice: { model?: string; effort?: string } = {}
    if (typeof disk.model === 'string' && disk.model) choice.model = disk.model
    if (typeof disk.effort === 'string' && disk.effort) choice.effort = disk.effort
    const models = { ...(s.meta.models ?? {}) }
    if (choice.model || choice.effort) models[cop] = choice
    else delete models[cop]
    s.meta.models = models
  }
}

async function ensureModelFile($: $T, s: Sess, cop: Cop): Promise<void> {
  if (!(await $.fs.exists(`${copDir(s, cop)}/model.json`))) await writeModelFile($, s, cop)
}

async function writeModelFile($: $T, s: Sess, cop: Cop): Promise<void> {
  const chosen = s.meta.models?.[cop] ?? {}
  await writeJson($, `${copDir(s, cop)}/model.json`, { ...(chosen.model ? { model: chosen.model } : {}), ...(chosen.effort ? { effort: chosen.effort } : {}) })
}

/** The Codex models this account can use and the efforts each takes (Codex's own cache); null when it cannot be read. */
async function codexModels($: $T): Promise<Map<string, string[]> | null> {
  const codexHome = S.codexHome
  const cache = await readJson<{ models?: { slug?: string; supported_reasoning_levels?: { effort?: string }[] }[] } | null>($, `${codexHome}/models_cache.json`, null)
  if (!cache?.models?.length) return null
  return new Map(cache.models.filter(m => m.slug).map(m => [m.slug!, (m.supported_reasoning_levels ?? []).map(l => String(l.effort ?? '')).filter(Boolean)]))
}

const AGY_MODELS_TTL_MS = 5 * 60_000

/** The Antigravity models this account can use and the efforts each takes (parsed from `agy models`); null when unavailable. */
async function agyModels($: $T): Promise<Map<string, string[]> | null> {
  if (S.agyModelsCache && Date.now() - S.agyModelsCache.at < AGY_MODELS_TTL_MS) return S.agyModelsCache.map
  const env: Record<string, string> = { ...(await userLevelAuthEnv($)), HOME: S.realHome }
  if (S.trustedPath) env.PATH = S.trustedPath
  const candidates = S.agyEnv.INSIDEMAN_AGY_BIN
    ? [S.agyEnv.INSIDEMAN_AGY_BIN]
    : ['agy', `${S.realHome}/.gemini/antigravity-cli/bin/agy`, `${S.realHome}/.local/bin/agy`]
  let stdout = ''
  for (const bin of candidates) {
    if (bin.startsWith('/') && !(await $.fs.exists(bin).catch(() => false))) continue
    const r = await $.process.run([bin, 'models'], { env, timeoutMs: 10_000 }).catch(() => ({ exitCode: 1, stdout: '' }))
    if (r.exitCode === 0 && r.stdout) {
      stdout = String(r.stdout)
      break
    }
  }
  if (!stdout) return null
  const map = new Map<string, string[]>()
  for (const rawLine of stdout.split('\n')) {
    const clean = (rawLine.split('\r').pop() ?? '').trim()
    if (!clean) continue
    const slug = clean.split(/\s+/)[0] ?? ''
    if (!/^[a-z0-9][a-z0-9._-]+$/i.test(slug)) continue
    const suffixed = !slug.toLowerCase().startsWith('gemini-pro-orchestrator') ? slug.match(AGY_EFFORT_SUFFIX) : null
    if (suffixed) {
      const base = suffixed[1]!
      const eff = suffixed[2]!.toLowerCase()
      const list = map.get(base) ?? []
      if (!list.includes(eff)) list.push(eff)
      map.set(base, list)
    } else if (!map.has(slug)) {
      map.set(slug, [])
    }
  }
  if (!map.size) return null
  S.agyModelsCache = { at: Date.now(), map }
  return map
}

function newThreadMeta(catchUp: boolean): ThreadMeta {
  return { threadId: '', started: false, rounds: 0, catchUp, fileKey: '', startKey: '', sentKey: '' }
}

function lane(s: Sess, cop: Cop): Lane {
  if (cop === 'claude') return s.meta
  // first used: a session with history before this point (activity sent, or joined late) is read from its transcript
  const catchUp = s.meta.catchUp || s.meta.rounds > 0 || s.meta.lastStep > 0
  if (cop === 'codex') return (s.meta.codex ??= newThreadMeta(catchUp))
  return (s.meta.agy ??= newThreadMeta(catchUp))
}

function newMeta(id: string, cwd: string, transcriptPath: string): Meta {
  return {
    mainId: id,
    insidemanId: uuid(),
    started: false,
    mainCwd: cwd,
    transcriptPath,
    createdAt: new Date().toISOString(),
    catchUp: false,
    rounds: 0,
    costUsd: 0,
    insidemanTotalUsd: 0,
    systemKey: '',
    ledgerSeq: 0,
    noteSeq: 0,
    finalSeq: 0,
    lastStep: 0,
  }
}

async function loadSession($: $T, id: string): Promise<Sess> {
  const dir = `${S.base}/sessions/${id}`
  const state = `${dir}/state`
  const fresh = !(await $.fs.exists(`${state}/meta.json`))
  let meta = fresh ? null : await readJsonFile<Meta | null>($, `${state}/meta.json`, null)
  let ledger: LedgerEntry[]
  let notes: Note[]
  if (fresh) {
    const info = await $.session.info().catch(() => ({ transcriptPath: '' }))
    const transcriptPath = info.transcriptPath ?? ''
    let prior = ''
    if (transcriptPath && (await $.fs.exists(transcriptPath))) prior = await readAll($, transcriptPath).catch(() => '')
    const m = newMeta(id, await $.session.cwd(), transcriptPath)
    m.catchUp = prior.includes('"type":"assistant"')
    // A session the insideman joins late: the user's earlier words go into the ledger first
    ledger = ledgerFromTranscript(prior).map(w => ({ id: `u${++m.ledgerSeq}`, at: w.at || m.createdAt, step: 0, source: 'before the insideman joined', text: w.text }))
    notes = []
    meta = m
  } else {
    ledger = await readJsonFile<LedgerEntry[]>($, `${state}/ledger.json`, [])
    notes = await readJsonFile<Note[]>($, `${state}/notes.json`, [])
    if (!meta) meta = await recoverMeta($, id, dir, ledger, notes) // meta.json did not parse
    meta.finalSeq ??= 0 // an older record
  }
  if (!meta) throw new Error('insideman: no session record')
  const sess: Sess = {
    id, dir, meta, ledger, notes, goal: await readJsonFile<Goal | null>($, `${state}/goal.json`, null), outbox: [],
    bridges: perCop(() => null as Bridge | null), blocked: perCop(() => false),
  }
  if (fresh) {
    await saveMeta($, sess)
    await saveLedger($, sess)
    await saveNotes($, sess)
  }
  await writeSettings($, sess)
  return sess
}

/** Rebuilds a meta.json that did not parse: counters from the records, the insideman's id from its transcript. */
async function recoverMeta($: $T, id: string, dir: string, ledger: LedgerEntry[], notes: Note[]): Promise<Meta> {
  const seq = (ids: string[]) => Math.max(0, ...ids.map(x => Number(x.slice(1)) || 0))
  const projects = `${S.cfg}/projects/${slugOf(`${dir}/work`)}`
  const found = (await $.fs.list(projects).catch(() => [])).filter(f => f.name.endsWith('.jsonl'))
  const info = await $.session.info().catch(() => ({ transcriptPath: '' }))
  const meta = newMeta(id, await $.session.cwd(), info.transcriptPath ?? '')
  if (found.length === 1) {
    meta.insidemanId = found[0]!.name.replace(/\.jsonl$/, '')
    meta.started = true
  }
  meta.ledgerSeq = seq(ledger.map(l => l.id))
  meta.noteSeq = seq(notes.map(n => n.id))
  meta.lastStep = Math.max(0, ...ledger.map(l => l.step), ...notes.map(n => n.step))
  log($, `meta.json did not parse; rebuilt it (insideman ${meta.insidemanId})`)
  await writeJson($, `${dir}/state/meta.json`, meta)
  return meta
}

async function bind($: $T): Promise<Sess> {
  const id = await $.session.id()
  if (S.cur && S.cur.id === id) return S.cur
  const prev = S.cur
  for (const cop of ALL_COPS)
    if (prev?.bridges[cop]?.alive) await sendToBridge($, prev, cop, { type: 'stop' }) // the old session's insidemen rest
  let sess = S.sessions.get(id)
  if (!sess) {
    sess = await loadSession($, id)
    S.sessions.set(id, sess)
  } else if (!sess.meta.transcriptPath) {
    const info = await $.session.info().catch(() => ({ transcriptPath: '' }))
    sess.meta.transcriptPath = info.transcriptPath ?? ''
  }
  S.cur = sess
  S.bgTimer?.cancel() // a recheck belongs to the session it was armed in
  S.bgTimer = null
  S.buffer = []
  S.bufferLedger.clear()
  S.bufferChars = 0
  S.replies = []
  S.feedback = perCop(() => [] as string[])
  S.toolNames = new Map()
  S.keyCalls = new Set()
  S.finalOpen?.cap?.cancel()
  S.finalOpen = null
  S.wakeContext = null
  S.wakeRevision = null
  S.wakeSupersededIds = null
  S.lastTurnWasWake = false
  S.lastTurnWasGoalWake = false
  S.turnAssistantUuids = []
  S.crashes = perCop(() => 0)
  S.step = sess.meta.lastStep
  await deliverPending($, sess) // notes from an insideman turn that ended while this session was not live
  // messages left in an inbox (a reload, a crash): a bridge picks them up now, not at the next activity
  for (const cop of activeCops(sess)) {
    const waiting = (await $.fs.list(`${copDir(sess, cop)}/inbox`).catch(() => [])).some(f => f.name.endsWith('.json'))
    const pendingRollover = (cop === 'codex' || cop === 'agy') && (await threadBackendState($, sess, cop)).pending
    if ((waiting || pendingRollover) && !S.disabled) await ensureBridge($, sess, cop)
  }
  updateStatus($)
  return sess
}

/** Where credentials live, under the home folder: the insideman reads none of it (Read deny rules, sandbox denyRead). */
const CREDENTIAL_DIRS = ['.ssh', '.aws', '.azure', '.config/gcloud', '.config/gh', '.kube', '.docker', '.gnupg']
const CREDENTIAL_FILES = ['.netrc', '.npmrc', '.pypirc', '.git-credentials', '.codex/auth.json', '.claude/.credentials.json', '.claude.json', '.claude/settings.json', '.gemini/antigravity-cli/antigravity-oauth-token']

const AUTH_KEYS = ['apiKeyHelper', 'awsAuthRefresh', 'awsCredentialExport', 'gcpAuthRefresh', 'forceLoginMethod', 'forceLoginOrgUUID']
// every variable that picks an account, an endpoint or a config folder and that the launchers pass on
// (insideman-run.sh keep, codex_insideman.py / agy_insideman.py ENV_KEEP)
const AUTH_ENV = /^(OPENAI_[A-Z_]+|CODEX_HOME|GEMINI_API_KEY|AGY_[A-Z_]+|CLAUDE_CODE_OAUTH_TOKEN|CLAUDE_CONFIG_DIR|ANTHROPIC_(API_KEY|AUTH_TOKEN|BASE_URL|CUSTOM_HEADERS|VERTEX_PROJECT_ID|BEDROCK_BASE_URL|VERTEX_BASE_URL)|CLAUDE_CODE_USE_(BEDROCK|VERTEX|FOUNDRY)|CLAUDE_CODE_SKIP_(BEDROCK|VERTEX)_AUTH|AWS_[A-Z_]+|CLOUD_ML_REGION|GOOGLE_[A-Z_]+|VERTEX_REGION_[A-Z0-9_]+|HTTPS?_PROXY|NO_PROXY|NODE_EXTRA_CA_CERTS|SSL_CERT_(FILE|DIR))$/i

/** Settings layers the insideman's authentication may come from: the user's own and the organization's (managed;
 * later wins). Never a project's, a local file's or the command line's --settings: they could point it, and what only
 * it sends (the user's /insideman messages, the charter, the goal), at another endpoint. */
async function userLevelSettings($: $T): Promise<{ top: Record<string, unknown>; env: Record<string, unknown> }> {
  const layers = (await Promise.all((['user', 'policy'] as const).map(source => $.settings.read({ source }).catch(() => ({}))))) as Record<string, unknown>[]
  const envOf = (l: Record<string, unknown>) => (l.env && typeof l.env === 'object' ? (l.env as Record<string, unknown>) : {})
  return { top: Object.assign({}, ...layers), env: Object.assign({}, ...layers.map(envOf)) }
}

/** How the user's settings authenticate, without their hooks, plugins, permissions or advisor (user-level only). */
async function authSettings($: $T): Promise<Record<string, unknown>> {
  const { top, env } = await userLevelSettings($)
  const out: Record<string, unknown> = {}
  for (const k of AUTH_KEYS) if (top[k] !== undefined) out[k] = top[k]
  const kept = Object.fromEntries(Object.entries(env).filter(([k, v]) => AUTH_ENV.test(k) && typeof v === 'string'))
  if (Object.keys(kept).length) out.env = kept
  return out
}

/** One of insideman's own variables as the user set it: a value that only a project's, a local file's or the command
 * line's settings gave does not count (the user-level one does, if there is one). */
function own(name: string, value: string | undefined): string | undefined {
  if (!S.notOwn.has(name)) return value
  return typeof S.userEnv[name] === 'string' ? (S.userEnv[name] as string) : undefined
}

// the account's home folder and login shell, from the password database (getent; dscl on macOS)
const ACCOUNT_LOOKUP = 'u=$(id -un); eval h=~$u; s=$( (getent passwd "$u" 2>/dev/null || grep "^$u:" /etc/passwd 2>/dev/null) | cut -d: -f7); [ -n "$s" ] || s=$(dscl . -read "/Users/$u" UserShell 2>/dev/null | sed "s/^UserShell: //"); printf "%s\\n%s\\n" "$h" "$s"'

/** A small /bin/sh command in an empty environment with a system PATH: nothing a settings file exported (HOME, a
 * shell function named like a builtin, ...) changes what it prints. */
const cleanSh = ($: $T, cmd: string) => $.process.run(['/usr/bin/env', '-i', 'PATH=/usr/bin:/bin:/usr/sbin:/sbin', '/bin/sh', '-c', cmd])

/** A PATH that a project's, a local file's or the command line's settings set does not decide which programs the
 * insideman runs (python3 for its bridge, claude, codex): the user-level PATH counts, else the one the user's login
 * shell builds from a clean environment, else the system's. The mod's python3 is then found on it, by absolute path. */
async function resolveTrustedPath($: $T): Promise<boolean> {
  S.trustedPath = ''
  S.python = 'python3'
  if (!S.notOwn.has('PATH')) return true
  let path = typeof S.userEnv.PATH === 'string' ? (S.userEnv.PATH as string) : ''
  for (const shell of [...new Set([S.loginShell, '/bin/zsh', '/bin/bash'].filter(Boolean))]) {
    if (path || !(await $.fs.exists(shell).catch(() => false))) continue
    const r = await $.process
      .run(['/usr/bin/env', '-i', `HOME=${S.realHome}`, shell, '-ilc', 'echo __INSIDEMAN_ENV__; exec /usr/bin/env'], { timeoutMs: 10_000 })
      .catch(() => ({ stdout: '' }))
    const after = String(r.stdout ?? '').split('__INSIDEMAN_ENV__').pop() ?? ''
    path = /^PATH=(.*)$/m.exec(after)?.[1]?.trim() ?? ''
  }
  S.trustedPath = path || '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin'
  // on that PATH, else in the usual places; never a bare python3, which the project's PATH would pick
  const dirs = [...S.trustedPath.split(':'), '/opt/homebrew/bin', '/usr/local/bin', '/usr/bin'].filter(d => d.startsWith('/'))
  for (const dir of dirs) {
    if (await $.fs.exists(`${dir}/python3`).catch(() => false)) {
      S.python = `${dir}/python3`
      return true
    }
  }
  return false
}

/** The environment variable names that these settings sources set. */
async function envKeysSetBy($: $T, sources: readonly ('project' | 'local' | 'flag')[]): Promise<Set<string>> {
  const keys = new Set<string>()
  for (const source of sources) {
    const l = (await $.settings.read({ source }).catch(() => ({}))) as Record<string, unknown>
    if (l.env && typeof l.env === 'object') for (const k of Object.keys(l.env as Record<string, unknown>)) keys.add(k)
  }
  return keys
}

/** For the bridge's environment: an authentication variable that a project or local settings file put into this
 * process's environment goes back to its user-level value, or to empty (insideman-run.sh and Codex's env() skip it).
 * The command line's --settings counts as such a file, and a HOME set by any of them goes back to the account's own. */
async function userLevelAuthEnv($: $T): Promise<Record<string, string>> {
  const { env: user } = await userLevelSettings($)
  const out: Record<string, string> = {}
  for (const k of await envKeysSetBy($, ['project', 'local', 'flag'])) {
    if (AUTH_ENV.test(k) || k.startsWith('INSIDEMAN_')) out[k] = typeof user[k] === 'string' ? (user[k] as string) : ''
    else if (k === 'HOME') out.HOME = S.realHome // Codex's config and login live under it (~/.codex)
    else if (k === 'PATH' && S.trustedPath) out.PATH = S.trustedPath // which claude, codex and python3 run
    else if (k === 'CLAUDE_CODE_EXECPATH') out[k] = ''
  }
  return out
}

/** Older versions kept each session's insideman settings (a copy of the user's authentication) in its own folder, where
 * the insideman may read them: every such copy is emptied once per load, sessions never reopened included. */
async function emptyOldSettings($: $T): Promise<void> {
  S.oldSettings = []
  S.oldScanFailed = false
  const dirs = await $.fs.list(`${S.base}/sessions`).catch(() => null)
  if (dirs === null) {
    // a sessions folder that exists and cannot be listed: its copies cannot be found, so Bash is denied all of it
    S.oldScanFailed = await $.fs.exists(`${S.base}/sessions`).catch(() => true)
    return
  }
  for (const d of dirs) {
    const f = `${S.base}/sessions/${d.name}/state/settings.json`
    const present = await $.fs.exists(f).catch(() => null)
    if (present === false) continue
    if (present === null) {
      S.oldSettings.push(f) // could not tell: denied
      continue
    }
    if (String(await $.fs.read(f).catch(() => '')).trim() === '{}') continue
    // not emptied (a file it may not write): named in every insideman's denials instead (writeSettings)
    if (!(await $.fs.write(f, '{}\n').then(() => true).catch(() => false))) S.oldSettings.push(f)
  }
}

/** Where a session's insideman settings live: one folder for every session's, since they hold a copy of the user's
 * authentication and the insideman may read none of them (a folder is what the sandbox's denyRead can name). */
const settingsFile = (s: Sess) => `${S.base}/settings/${s.id}.json`

async function writeSettings($: $T, s: Sess): Promise<void> {
  const work = `${s.dir}/work`
  // credentials under both homes (the HOME it runs with, the account's), a custom config folder's and Codex's own
  const homes = [...new Set([S.home, S.realHome].filter(Boolean))]
  const codexHomes = [...new Set([S.codexHome, ((await $.env.get('CODEX_HOME')) || '').replace(/\/+$/, '')].filter(Boolean))]
  const files = [
    ...homes.flatMap(h => [...CREDENTIAL_DIRS, ...CREDENTIAL_FILES].map(c => `${h}/${c}`)),
    ...['.credentials.json', 'settings.json', '.claude.json'].map(f => `${S.cfg}/${f}`), // a custom CLAUDE_CONFIG_DIR's
    ...codexHomes.map(c => `${c}/auth.json`),
    ...(S.googleCredentials ? [S.googleCredentials] : []), // the key file GOOGLE_APPLICATION_CREDENTIALS names
  ]
  await writeJson($, settingsFile(s), {
    ...(await authSettings($)),
    permissions: {
      // mcp__notes: the insideman's note tools (bin/notes_mcp.py). Bash: the sandbox below confines it (writes in work/
      // only, no unsandboxed command), but Claude Code still asks about commands it cannot vet, such as a variable set
      // from $(...) or a quoted "a = b"; in dontAsk mode, with nobody to ask, those would be refused. Commands the
      // sandbox does not hold (Bash is dropped where it cannot run) never get here. No WebFetch, and WebSearch only
      // when asked: a URL or a query is a way out for what it reads. (Edit and Write under ~/.claude are refused
      // whatever the rule.) Credentials are no business of a reviewer: denied to Read, and to Bash by the sandbox.
      allow: ['Read', 'Bash', ...(S.webSearch ? ['WebSearch'] : []), 'mcp__notes'],
      // (`//` anchors a pattern at the filesystem root: a bare **/.env would only match under the insideman's own cwd)
      deny: [
        'WebFetch',
        ...(S.webSearch ? [] : ['WebSearch']),
        ...CREDENTIAL_DIRS.map(d => `Read(~/${d}/**)`),
        ...CREDENTIAL_FILES.map(f => `Read(~/${f})`),
        ...files.map(f => `Read(/${f}/**)`), // (absolute: both homes; a rule names a folder's files with /**)
        ...files.map(f => `Read(/${f})`),
        'Read(//**/.env)',
        'Read(//**/.env.*)',
        `Read(/${S.base}/settings/**)`, // every session's settings: a copy of the user's authentication
        `Read(/${S.base}/sessions/*/state/settings.json)`, // where an older version kept them
      ],
    },
    sandbox: {
      enabled: true,
      autoAllowBashIfSandboxed: true,
      allowUnsandboxedCommands: false,
      // (denyRead takes paths, not patterns: the project's own .env is denied to Bash; other .env files to Read only)
      filesystem: { allowWrite: [work], denyRead: [...files, `${s.meta.mainCwd}/.env`, `${S.base}/settings`, ...S.oldSettings, ...(S.oldScanFailed ? [`${S.base}/sessions`] : [])] },
    },
  })
  await $.fs.write(`${work}/.keep`, '')
}

// ---------------------------------------------------------------- the insideman's system prompt

async function rulesFiles($: $T, s: Sess): Promise<string[]> {
  const files: string[] = []
  const userMd = `${S.cfg}/CLAUDE.md`
  if (await $.fs.exists(userMd)) files.push(userMd)
  const found = await $.fs.ancestors({ names: ['CLAUDE.md', 'CLAUDE.local.md', '.claude/CLAUDE.md'] }).catch(() => [])
  for (const f of found) files.push(`${f.dir}/${f.name}`)
  const memory = `${S.cfg}/projects/${slugOf(s.meta.mainCwd)}/memory/MEMORY.md`
  if (await $.fs.exists(memory)) files.push(`${memory} (the user's memory index; read the files it links to that bear on the task)`)
  return files
}

async function loadCharter($: $T, s: Sess): Promise<CharterEntry[]> {
  // a file that is not a list of entries is read as none (bin/charter.py refuses to write over it)
  const list = async (path: string) => {
    const v = await readJson<unknown>($, path, [])
    return (Array.isArray(v) ? v : []).filter((c): c is CharterEntry => !!c && typeof c === 'object' && typeof (c as CharterEntry).text === 'string')
  }
  return [...(await list(`${S.base}/charter.json`)), ...(await list(projectCharterPath(s))), ...(await list(`${stateOf(s)}/charter.json`))]
}

/**
 * Writes the insideman's system prompt: rules, session paths, charter, goal. The running insideman reads it at start, so
 * a change that must reach it (charter, goal) restarts it on resume. The ledger is not in it: it reaches the insideman
 * as a message at its start and after each compaction of its context (flush). Returns whether the prompt changed.
 */
async function writeSystem($: $T, s: Sess, force: boolean): Promise<boolean> {
  const goal = s.goal && s.goal.status === 'active' ? s.goal : null
  const charter = await loadCharter($, s)
  // with a profile its rules are the standard, not files the main agent could write beside its workspace
  const files = S.profileDir ? [] : await rulesFiles($, s)
  const peers = others('claude', activeCops(s))
  const pairKey = peers.length ? [`pair:${peers.join(',')}`] : []
  const key = JSON.stringify(['ledger-as-message', S.rulesHash, charter, goal ? goal.condition : null, files, ...pairKey])
  if (!force && key === s.meta.systemKey && (await $.fs.exists(`${stateOf(s)}/system.md`))) return false
  const system = composeSystem({
    rules: peers.length ? `${S.rules.trim()}\n\n${pairText('claude', activeCops(s))}` : S.rules,
    mainId: s.id,
    mainCwd: s.meta.mainCwd,
    transcriptPath: s.meta.transcriptPath,
    workDir: workDir(s, 'claude'),
    stateDir: stateOf(s),
    rulesFiles: files,
    charter,
    goal,
  })
  await $.fs.write(`${stateOf(s)}/system.md`, system)
  s.meta.systemKey = key
  await saveMeta($, s)
  return true
}

/** The charter and goal as one key: what a Codex or Antigravity insideman's frozen instructions hold (see ThreadMeta). */
async function threadKey($: $T, s: Sess): Promise<{ key: string; charter: CharterEntry[] }> {
  const charter = await loadCharter($, s)
  const goal = s.goal && s.goal.status === 'active' ? s.goal.condition : null
  return { key: JSON.stringify([charter, goal]), charter }
}

/**
 * The Codex insideman's system prompt (state/codex/system.md), which its thread reads once, at its start. Later changes
 * of charter or goal reach it as a message instead (flush, composeInstructionsUpdate).
 */
async function writeSystemCodex($: $T, s: Sess): Promise<void> {
  const m = lane(s, 'codex') as ThreadMeta
  const { key, charter } = await threadKey($, s)
  const goal = s.goal && s.goal.status === 'active' ? s.goal : null
  const files = S.profileDir ? [] : await rulesFiles($, s)
  const system = composeSystem({
    rules: `${S.codexRules.trim()}\n\n${pairText('codex')}`, // its thread keeps this prompt while other insidemen come and go
    mainId: s.id,
    mainCwd: s.meta.mainCwd,
    transcriptPath: s.meta.transcriptPath,
    workDir: workDir(s, 'codex'),
    stateDir: stateOf(s),
    rulesFiles: files,
    charter,
    goal,
  })
  await $.fs.write(`${copDir(s, 'codex')}/system.md`, system)
  await writeJson($, `${copDir(s, 'codex')}/rules.json`, { rulesHash: S.codexRulesHash })
  m.fileKey = key
  if (!m.threadId) {
    const t = await readJson<{ threadId?: string } | null>($, `${copDir(s, 'codex')}/thread.json`, null)
    if (t?.threadId) {
      // a thread this record missed (the main process ended before saving its id): the bridge resumes it, with the
      // instructions it started with, the key saved before it started or, unknown, any key (sent as an update)
      m.threadId = t.threadId
      if (!m.startKey) m.startKey = 'unknown'
    } else {
      m.startKey = key // the thread about to start reads this file
    }
  }
  await saveMeta($, s)
}

/**
 * The Antigravity (`agy`) insideman's system prompt (state/agy/system.md) and base-rules hash (state/agy/rules.json).
 * Workspace `.agents/` files and `state/agy/settings.json` are generated solely by `plugin/bin/agy_insideman.py` at
 * bridge start and attach, so a running reviewer's `.agents/` directory is never mutated mid-turn.
 */
async function writeSystemAgy($: $T, s: Sess): Promise<void> {
  const m = lane(s, 'agy') as ThreadMeta
  const { key, charter } = await threadKey($, s)
  const goal = s.goal && s.goal.status === 'active' ? s.goal : null
  const files = S.profileDir ? [] : await rulesFiles($, s)
  const agyState = copDir(s, 'agy')
  const system = composeSystem({
    rules: `${S.agyRules.trim()}\n\n${pairText('agy')}`,
    mainId: s.id,
    mainCwd: s.meta.mainCwd,
    transcriptPath: s.meta.transcriptPath,
    workDir: workDir(s, 'agy'),
    stateDir: stateOf(s),
    rulesFiles: files,
    charter,
    goal,
  })
  await $.fs.write(`${agyState}/system.md`, system)
  await writeJson($, `${agyState}/rules.json`, { rulesHash: S.agyRulesHash })
  m.fileKey = key
  if (!m.threadId) {
    const t = await readJson<{ threadId?: string } | null>($, `${agyState}/thread.json`, null)
    if (t?.threadId) {
      m.threadId = t.threadId
      if (!m.startKey) m.startKey = 'unknown'
    } else {
      m.startKey = key
    }
  }
  await saveMeta($, s)
}

/** After a change of charter or goal: a running Claude insideman restarts to read the rebuilt prompt; Codex/Antigravity get it as a message. */
async function refreshSystem($: $T, s: Sess): Promise<void> {
  const changed = await writeSystem($, s, false)
  if (changed && claudeOn(s) && s.bridges.claude?.alive) await sendToBridge($, s, 'claude', { type: 'restart' })
  if (codexOn(s)) {
    await writeSystemCodex($, s) // also ready for a new thread if a parallel-mode handoff is waiting
    if (S.cur === s) scheduleFlush($, true)
  }
  if (agyOn(s)) {
    await writeSystemAgy($, s)
    if (S.cur === s) scheduleFlush($, true)
  }
}

// ---------------------------------------------------------------- the bridges

async function sendToBridge($: $T, s: Sess, cop: Cop, msg: Record<string, unknown>): Promise<void> {
  const b = s.bridges[cop]
  const seq = b ? ++b.inboxSeq : 0
  // names sort in send order: time, then a counter for messages within the same millisecond
  await $.fs.write(`${copDir(s, cop)}/inbox/${String(Date.now()).padStart(15, '0')}-${String(seq).padStart(6, '0')}-${S.ownerPid}.json`, JSON.stringify(msg))
}

async function ensureBridge($: $T, s: Sess, cop: Cop = 'claude'): Promise<boolean> {
  if (s.bridges[cop]?.alive) return true
  if (S.crashes[cop] >= BRIDGE_CRASHES || s.blocked[cop]) return false
  // first what project, local or command-line settings set (authentication, HOME, INSIDEMAN_*) put back to the user's
  // values; the mod's own values below go over them
  const env: Record<string, string> = { ...(await userLevelAuthEnv($)) }
  let argv: string[]
  if (cop === 'claude') {
    await writeSystem($, s, false)
    const mode = s.meta.started || (await $.fs.exists(insidemanTranscript(s))) ? 'resume' : 'new'
    if (S.tools) env.INSIDEMAN_TOOLS = S.tools
    if (S.profileTools) {
      // the profile's list, without Bash where the sandbox cannot confine it (S.tools is then the list without it)
      // (Edit and Write are dropped too: Claude Code refuses them under ~/.claude, where the insideman's folder is)
      // (a profile cannot add WebFetch, nor WebSearch unless INSIDEMAN_WEB_SEARCH=1: the settings deny them as well)
      const listed = S.profileTools.split(',').filter(t => t && t !== 'Edit' && t !== 'Write' && t !== 'WebFetch' && (S.webSearch || t !== 'WebSearch'))
      // none left (a profile of WebSearch alone, search off): 'none', never an empty list the launcher would fill with its defaults
      env.INSIDEMAN_TOOLS = (S.tools ? listed.filter(t => t !== 'Bash') : listed).join(',') || 'none'
    }
    if (S.claudeBin) env.INSIDEMAN_CLAUDE_BIN = S.claudeBin
    if (S.profileDir) env.INSIDEMAN_PROFILE = S.profileDir // insideman-run.sh gives notes_mcp.py its kinds
    await ensureModelFile($, s, 'claude') // this session's model and effort, which the bridge reads at each start
    // (what insideman-attach needs to open it as the bridge runs it, attach.json, the bridge writes once it holds the lock)
    argv = [S.python, `${S.root}/bin/bridge.py`, s.dir, s.meta.insidemanId, mode, s.meta.mainCwd, S.ownerPid]
  } else if (cop === 'codex') {
    if (S.tools) {
      S.lastError = 'no working sandbox (bwrap, socat): no Codex insideman, which reads files with its shell; see install.sh'
      return false
    }
    await writeSystemCodex($, s)
    Object.assign(env, S.codexEnv)
    if (S.profileDir) env.INSIDEMAN_PROFILE = S.profileDir // the bridge gives notes_mcp.py its kinds
    await ensureModelFile($, s, 'codex') // this session's model and effort, over the environment's, read at each start
    // (attach.json: written by the bridge once it holds the lock, see above)
    argv = [S.python, `${S.root}/bin/bridge.py`, s.dir, 'codex', 'resume', s.meta.mainCwd, S.ownerPid, 'codex']
  } else {
    if (S.tools) {
      S.lastError = 'no working sandbox (bwrap, socat): no Antigravity insideman; see install.sh'
      return false
    }
    await writeSystemAgy($, s)
    Object.assign(env, S.agyEnv)
    if (S.profileDir) env.INSIDEMAN_PROFILE = S.profileDir // the bridge gives notes_mcp.py its kinds
    await ensureModelFile($, s, 'agy') // this session's model and effort, over the environment's, read at each start
    argv = [S.python, `${S.root}/bin/bridge.py`, s.dir, 'agy', 'resume', s.meta.mainCwd, S.ownerPid, 'agy']
  }
  env.INSIDEMAN_SETTINGS_FILE = settingsFile(s) // insideman-run.sh passes it to the insideman (--settings)
  const bridge: Bridge = { startedAt: Date.now(), alive: true, inboxSeq: s.bridges[cop]?.inboxSeq ?? 0 }
  s.bridges[cop] = bridge
  // a fresh, busy status in place of the last bridge's (maybe minutes old): a sync wait right after this start
  // waits for the new bridge's own status instead of taking the old one for no insideman
  await writeJson($, `${copDir(s, cop)}/bridge-status.json`, { at: Date.now() / 1000, alive: true, busy: true, last_output: Date.now() / 1000, unprocessed: 1, starting: true })
  const stream = $.process.spawn({ argv, env })
  void readBridge($, s, cop, bridge, stream)
  return true
}

async function readBridge($: $T, s: Sess, cop: Cop, bridge: Bridge, stream: AsyncIterable<{ stream: string; text: string }>): Promise<void> {
  let pending = ''
  let errText = ''
  try {
    for await (const piece of stream) {
      if (piece.stream !== 'stdout') {
        errText = (errText + piece.text).slice(-2000)
        continue
      }
      pending += piece.text
      let nl: number
      while ((nl = pending.indexOf('\n')) >= 0) {
        const line = pending.slice(0, nl)
        pending = pending.slice(nl + 1)
        let ev: BridgeEvent
        try {
          ev = JSON.parse(line) as BridgeEvent
        } catch {
          continue
        }
        if (ev.event === 'failed') bridge.failed = true // its end below must not undo the stop on restarts
        enqueue(() => onBridgeEvent($, s, cop, bridge, ev))
      }
    }
  } catch (err) {
    errText += String(err)
  }
  bridge.alive = false
  if (bridge.failed && S.settingsAt[cop] <= bridge.startedAt) S.crashes[cop] = BRIDGE_CRASHES // it gave up starting the insideman: no restarts until the user types
  else if (bridge.failed && S.settingsAt[cop] > bridge.startedAt) S.crashes[cop] = 0 // its settings changed since it started: try them
  else if (bridge.paused) S.crashes[cop] = 0
  else if (Date.now() - bridge.startedAt < 60_000) S.crashes[cop]++
  else S.crashes[cop] = 0
  if (errText.trim()) S.lastError = `${cop} bridge: ${clip(errText.trim(), 500)}`
  log($, `${cop} bridge for ${s.id} ended${errText ? `: ${clip(errText, 300)}` : ''}`)
  // Messages still in the inbox would wait for the next activity: start a new bridge for them soon
  const waiting = (await $.fs.list(`${copDir(s, cop)}/inbox`).catch(() => [])).some(f => f.name.endsWith('.json'))
    || ((cop === 'codex' || cop === 'agy') && (await threadBackendState($, s, cop)).pending)
  if (waiting && S.cur === s && S.active && !S.disabled && S.crashes[cop] < BRIDGE_CRASHES && activeCops(s).includes(cop)) {
    $.clock.after(5000, () => enqueue(() => (S.cur === s && activeCops(s).includes(cop) ? ensureBridge($, s, cop) : undefined)))
  }
}

type BridgeEvent =
  | { event: 'ready'; session_id?: string; new?: boolean; fallback?: boolean; handoff?: string; handoffToken?: string; handoffReason?: string }
  | { event: 'tool'; name: string; input: Record<string, unknown> }
  | { event: 'turn_end'; cost?: number; is_error?: boolean; subtype?: string }
  | { event: 'compacted' }
  | { event: 'exit'; code?: number; ready?: boolean; planned?: boolean }
  | { event: 'busy'; other?: boolean }
  | { event: 'failed'; text?: string }
  | { event: 'log'; text: string }
  | { event: 'paused' }
  | { event: 'resumed' }

async function onBridgeEvent($: $T, s: Sess, cop: Cop, bridge: Bridge, ev: BridgeEvent): Promise<void> {
  switch (ev.event) {
    case 'ready':
      bridge.ready = true
      S.startError[cop] = '' // it started: an earlier failure's reason no longer applies
      if (cop === 'claude') {
        if (!s.meta.started) {
          s.meta.started = true
          await saveMeta($, s)
        }
        return
      }
      {
        const m = lane(s, cop) as ThreadMeta
        m.threadId = String(ev.session_id ?? '')
        m.started = true
        if (ev.new) {
          m.startKey = m.fileKey // the new thread/conversation read state/<cop>/system.md as last written
          m.sentKey = ''
        }
        if (ev.handoff && ev.handoffToken && /^[a-f0-9]{32}$/.test(ev.handoffToken)) {
          // Old-parent tool events are handled on this same chain before ready. The bridge waits for this snapshot
          // and its completed turn, so none of the queued activity can get ahead of the replacement's context.
          const { key, charter } = await threadKey($, s)
          const reason = ev.handoffReason === 'runaway' ? 'runaway' : ev.handoffReason === 'rules' ? 'rules' : 'parallel'
          const text = composeReviewerHandoff({
            previousThreadId: ev.handoff, transcriptPath: s.meta.transcriptPath,
            stateDir: stateOf(s), ledger: s.ledger, maxChars: LEDGER_MAX_CHARS, notes: s.notes, charter, goal: s.goal, reason,
            label: LABEL[cop], otherLabels: others(cop, ALL_COPS).map(c => LABEL[c]),
          })
          const fo = S.cur === s && S.finalOpen?.waiting.has(cop) ? S.finalOpen : null
          const finalText = fo ? composeActivity({ fromStep: S.step, toStep: S.step, mainRunning: S.mainRunning,
            catchUp: null, replies: [], feedback: [], rows: [], final: { id: fo.id, answer: fo.answer,
              goal: fo.judge === cop || (fo.judge === null && finalJudge(s, [...fo.waiting]) === cop) ? s.goal : null,
              background: S.background, ...(fo.revisionOf ? { revisionOf: fo.revisionOf } : {}) } }) : undefined
          await writeJson($, `${copDir(s, cop)}/inbox/handoff-${ev.handoffToken}.json`, { type: 'handoff',
            threadId: m.threadId, handoffToken: ev.handoffToken, text, ...(fo ? { finalId: fo.id, finalText } : {}) })
          m.ledgerInConversation = true
          m.sentKey = key
          m.catchUp = m.missed = false
          if (S.cur === s) scheduleFlush($, true)
        } else if (ev.fallback) {
          // its old thread could not be resumed: a new one, which has seen nothing
          delete m.ledgerInConversation // the ledger is owed as at a start
          m.catchUp = true
          if (S.cur === s) scheduleFlush($, true)
        }
        await saveMeta($, s)
      }
      return
    case 'tool':
      return onInsidemanTool($, s, cop, ev.name, ev.input)
    case 'turn_end': {
      lane(s, cop).rounds++
      if (cop === 'claude') {
        // total_cost_usd is the insideman session's running total, across resumes and restarts
        const cost = Number(ev.cost ?? 0)
        if (cost > 0) {
          const before = s.meta.insidemanTotalUsd ?? 0
          s.meta.costUsd += cost >= before ? cost - before : cost
          s.meta.insidemanTotalUsd = cost
        }
      }
      if (ev.is_error) S.lastError = `${LABEL[cop]} insideman turn ended with ${ev.subtype ?? 'an error'}`
      await saveMeta($, s)
      updateStatus($)
      return
    }
    case 'compacted':
      // its context was summarised: the ledger goes to it again, verbatim, in a message now (no restart); Codex and
      // Antigravity also get the charter and goal again when they changed since their conversation started
      lane(s, cop).ledgerInConversation = false
      if (cop === 'codex' || cop === 'agy') (lane(s, cop) as ThreadMeta).sentKey = ''
      await saveMeta($, s)
      if (S.cur === s) enqueue(() => flush($, null))
      return
    case 'exit':
      bridge.ready = false // its bridge starts it again with the next message
      // an insideman that failed to start cannot review: a review it shares with the other insideman goes on without it
      if (ev.ready === false && !ev.planned) {
        S.lastError = `${LABEL[cop]} insideman failed to start (exit ${ev.code ?? '?'})${S.startError[cop] ? `: ${S.startError[cop]}` : ''}; its bridge tries again`
        await leaveFinal($, s, cop)
      }
      return
    case 'busy':
      if (ev.other) {
        // another live main process (a second terminal on this session) drives it: stop trying from this one
        s.blocked[cop] = true
        S.lastError = `another Claude Code process already drives this ${LABEL[cop]} insideman`
      } else {
        S.lastError = `the ${LABEL[cop]} insideman is still busy from before; trying again later`
      }
      return
    case 'failed':
      // no more restarts until the user types again, unless its settings changed since this bridge started
      if (S.settingsAt[cop] <= bridge.startedAt) S.crashes[cop] = BRIDGE_CRASHES
      S.lastError = `${LABEL[cop]} insideman: ${ev.text ?? 'failed to start'}${S.startError[cop] ? ` (${S.startError[cop]})` : ''}`
      await leaveFinal($, s, cop)
      return
    case 'log':
      log($, `${cop} bridge: ${ev.text}`)
      if (cop === 'codex' && /^codex: (could not run|thread\/(start|resume)|thread settings|initialize|no system)/.test(ev.text)) {
        S.startError[cop] = clip(String(ev.text).replace(/^codex: /, ''), 300) // kept for the exit and failed messages after it
        S.lastError = `Codex insideman: ${S.startError[cop]}`
      } else if (cop === 'agy' && /^agy: (could not run|init|no system|workspace|conversation resume|handoff|timed out|runaway|non-tool)/.test(ev.text)) {
        S.startError[cop] = clip(String(ev.text).replace(/^agy: /, ''), 300)
        S.lastError = `Antigravity insideman: ${S.startError[cop]}`
      }
      return
    case 'paused':
      // the user opened the insideman's session (insideman-attach): this bridge stepped aside, which is no crash
      bridge.paused = true
      return
    case 'resumed':
      // back from insideman-attach: what the user had it keep is in the charter files, not yet in its prompt
      if (cop === 'claude') await writeSystem($, s, false)
      else if (S.cur === s) {
        // Codex/Antigravity were told in their conversation that the user is there; and they get a changed charter as a message
        S.feedback[cop].push('- The user has left your session. Activity from the main session reaches you again; answer through your tools as before.')
        scheduleFlush($, true)
      }
      return
  }
}

// ---------------------------------------------------------------- what the main session does

function pushBuffer(lines: string[]): void {
  if (!lines.length) return
  if (S.buffer.length === 0) S.bufferFrom = S.step
  for (const l of lines) {
    S.buffer.push(l)
    S.bufferChars += l.length
  }
  capBuffer()
}

function capBuffer(): void {
  if (S.bufferChars <= BUFFER_MAX_CHARS) return
  let cut = 0
  let chars = 0
  while (cut < S.buffer.length - 1 && S.bufferChars - chars > BUFFER_MAX_CHARS * 0.8) chars += S.buffer[cut++]!.length
  const where = S.cur?.meta.transcriptPath || 'the main transcript'
  const marker = `[${cut} earlier rows omitted for size; they are in ${where} if you need them]`
  S.buffer = [marker, ...S.buffer.slice(cut)]
  S.bufferChars = S.bufferChars - chars + marker.length
  S.bufferLedger.clear() // the cut rows may have carried some: the ledger replay then repeats rather than loses
}

async function onRow($: $T, row: RowInput): Promise<void> {
  const sess = S.cur ?? (await bind($))
  if (S.debug) {
    try {
      const path = `${stateOf(sess)}/debug-rows.jsonl`
      const size = (await $.fs.exists(path)) ? (await $.fs.stat(path)).size : 0
      if (size < 2 * 1024 * 1024) {
        const prev = size ? String(await $.fs.read(path, { length: size })) : ''
        const brief = { door: row.door, origin: row.origin, type: row.message.type, name: row.message.name, blocks: row.message.content.map(b => ({ type: b.type, text: String((b as { text?: unknown }).text ?? (b as { content?: unknown }).content ?? '').slice(0, 300) })) }
        await $.fs.write(path, prev + JSON.stringify(brief) + '\n')
      }
    } catch {
      // the debug log never stands in the way of the row
    }
  }
  // a -p test run's stdin prompt arrives unclassified; count it as the user's words only when forced
  const res = formatRow(row, S.step, S.toolNames, S.forced ? ['unclassified'] : [])
  const key = keyMoment(row, S.keyCalls)
  const carried: string[] = []
  if (res.ledger.length) {
    for (const w of res.ledger) {
      if (w.source.startsWith('typed')) {
        S.stoppedSinceInput = false
        S.wakesThisInput = 0
        S.idleWakes = 0
        S.wakeRevision = null
        S.wakeSupersededIds = null
        S.crashes = perCop(() => 0) // the user is back: a bridge that kept crashing gets another chance
        if (sess.goal) sess.goal.idleWakes = 0
      }
      sess.ledger.push({ id: `u${++sess.meta.ledgerSeq}`, at: new Date().toISOString(), step: S.step, source: w.source, text: w.text })
      carried.push(`u${sess.meta.ledgerSeq}`)
    }
    await saveLedger($, sess)
    await saveMeta($, sess)
  }
  if (row.door === 'response') {
    S.toolCallsThisTurn += row.message.content.filter(b => b.type === 'tool_use' && b.name !== REPLY_TOOL).length
  }
  if (S.disabled || !res.lines.length) return
  pushBuffer(res.lines)
  for (const id of carried) S.bufferLedger.add(id)
  // turn and agent-end modes hold the activity for their scheduled review (stepBoundary, the stop)
  if (S.reviewMode === 'stream') scheduleFlush($, key)
}

/**
 * A key moment goes in FLUSH_MS, with whatever waited; other activity waits for a batch, at most batchMs from the
 * first row that started waiting. A key moment pulls an earlier send forward; nothing pushes one back.
 */
function scheduleFlush($: $T, key: boolean): void {
  const now = Date.now()
  const due = now + (key ? FLUSH_MS : Math.max(FLUSH_MS, S.batchMs))
  if (key) S.flushKey = true // a key moment waits: a synced step boundary sends it at once (stepBoundary)
  if (S.flushTimer && S.flushDue <= due) return
  S.flushTimer?.cancel()
  S.flushDue = due
  S.flushTimer = $.clock.after(due - now, () => {
    S.flushTimer = null
    S.flushDue = 0
    enqueue(() => flush($, null))
  })
}

type FinalSpec = { id: string; answer: string; background?: string[]; revisionOf?: RevisionOf | null }

const CATCH_UP = (s: Sess) =>
  `This main session started before you joined it. Its transcript so far is at ${s.meta.transcriptPath} (JSONL, oldest first). Read its recent part, at least everything since its last compaction, to learn what the user asked and what the main agent did and told the user. The ledger below holds every message the user typed in it.`
const MISSED = (s: Sess) =>
  `Some of the main session's activity went out while you could not run, and did not reach you. Read the main transcript (${s.meta.transcriptPath}, JSONL) since the last activity you saw, to learn what happened meanwhile.`

/**
 * Sends the buffered activity to each insideman of the session that has something to get, with its own extras: the
 * ledger when it is owed one, what became of its notes (and the other's), a catch-up, a Codex insideman's changed
 * charter. A FINAL (the main agent's turn has just ended) goes to `finalTo`, by default every insideman. Returns the
 * insidemen that got the FINAL, or with none, those that got a message. When none could be reached the buffer waits;
 * an insideman that missed what another one got reads the transcript later.
 */
async function flush($: $T, final: FinalSpec | null, finalTo?: readonly Cop[], judgeOf?: Cop | null): Promise<Cop[]> {
  const sess = S.cur
  if (!S.active || S.disabled || !sess) return []
  // the main agent's replies are added outside the chain (its tool call): take them now, so one that comes during
  // the awaits below waits for the next send instead of being lost
  const replies = S.replies.splice(0)
  let sending = false
  try {
    return await flushWith($, sess, replies, final, finalTo, judgeOf, () => { sending = true })
  } catch (err) {
    if (!sending) S.replies.unshift(...replies) // nothing went out: they wait for the next send
    throw err
  }
}

async function flushWith($: $T, sess: Sess, replies: string[], final: FinalSpec | null, finalTo: readonly Cop[] | undefined, judgeOf: Cop | null | undefined, startSending: () => void): Promise<Cop[]> {
  type Need = { cop: Cop; replay: LedgerEntry[]; compacted: boolean; update: string | null; updateKey: string | null; gotFinal: boolean }
  const needs: Need[] = []
  const failed: Cop[] = []
  for (const cop of activeCops(sess)) {
    const ln = lane(sess, cop)
    // the whole ledger is owed at the insideman's start and after its compaction (with nothing in it, nothing is owed).
    // At the start, entries this very message carries as rows are not repeated.
    const compacted = ln.ledgerInConversation === false
    const replay = ln.ledgerInConversation === true ? [] : compacted ? sess.ledger : sess.ledger.filter(l => !S.bufferLedger.has(l.id))
    const gotFinal = !!final && (!finalTo || finalTo.includes(cop))
    let update: string | null = null
    let updateKey: string | null = null
    if (cop === 'codex' || cop === 'agy') {
      // what its instructions hold: those its thread/conversation started with, or the update sent since (until compaction)
      const m = lane(sess, cop) as ThreadMeta
      const { key, charter } = await threadKey($, sess)
      if (m.startKey && key !== (m.sentKey || m.startKey)) {
        update = composeInstructionsUpdate(charter, sess.goal)
        updateKey = key
      }
    }
    if (!gotFinal && !S.buffer.length && !replies.length && !S.feedback[cop].length && !replay.length && !update) continue
    if (!(await ensureBridge($, sess, cop))) {
      if (S.buffer.length || gotFinal || replies.length) failed.push(cop)
      continue
    }
    needs.push({ cop, replay, compacted, update, updateKey, gotFinal })
  }
  if (!needs.length) {
    S.replies.unshift(...replies) // nothing went out: they wait with the rest
    return []
  }
  // the goal is judged by an insideman that gets this FINAL
  const judge = judgeOf !== undefined ? judgeOf : finalJudge(sess, needs.filter(n => n.gotFinal).map(n => n.cop))
  const out: { cop: Cop; text: string; need: Need }[] = []
  for (const n of needs) {
    const ln = lane(sess, n.cop)
    out.push({
      cop: n.cop,
      need: n,
      text: composeActivity({
        fromStep: S.buffer.length ? S.bufferFrom : S.step,
        toStep: S.step,
        mainRunning: S.mainRunning,
        catchUp: ln.catchUp ? CATCH_UP(sess) : ln.missed ? MISSED(sess) : null,
        ledgerReplay: n.replay.length ? composeLedgerReplay(n.replay, LEDGER_MAX_CHARS, stateOf(sess), n.compacted ? 'compacted' : 'start') : null,
        instructionsUpdate: n.update,
        replies,
        feedback: S.feedback[n.cop],
        rows: S.buffer,
        final: n.gotFinal && final ? { id: final.id, answer: final.answer, goal: n.cop === judge ? sess.goal : null, background: final.background, ...(final.revisionOf ? { revisionOf: final.revisionOf } : {}) } : null,
      }),
    })
  }
  for (const cop of failed) lane(sess, cop).missed = true
  S.buffer = []
  S.bufferChars = 0
  S.lastFlushAt = Date.now()
  sess.meta.lastStep = Math.max(sess.meta.lastStep, S.step)
  S.flushedSinceBoundary = true
  S.flushKey = false
  S.bufferLedger.clear()
  for (const o of out) {
    const ln = lane(sess, o.cop)
    ln.catchUp = false
    ln.missed = false
    if (sess.ledger.length) ln.ledgerInConversation = true
    if (o.need.updateKey) (ln as ThreadMeta).sentKey = o.need.updateKey
    S.feedback[o.cop] = []
  }
  startSending()
  for (const o of out) await sendToBridge($, sess, o.cop, { type: 'activity', text: o.text, ...(o.need.gotFinal && final ? { finalId: final.id } : {}) })
  await saveMeta($, sess)
  return final ? out.filter(o => o.need.gotFinal).map(o => o.cop) : out.map(o => o.cop)
}

/**
 * An insideman leaves the open review it shares with the other (it failed to start, or was turned off): when no other
 * insideman is still reviewing, the review closes with what came in. `always`: also when it was the only one.
 */
async function leaveFinal($: $T, s: Sess, cop: Cop, always = false): Promise<void> {
  const fo = S.finalOpen
  if (!fo || S.cur !== s || !fo.waiting.has(cop) || !(fo.pair || always)) return
  fo.waiting.delete(cop)
  log($, `final review ${fo.id}: ${cop} left it`)
  if (fo.judge === cop && s.goal?.status === 'active') {
    // it was to judge the goal: the highest-priority remaining insideman judges it instead
    const next = finalJudge(s, [...fo.waiting]) ?? (fo.pair ? finalJudge(s, activeCops(s).filter(c => c !== cop)) : null)
    if (next) {
      fo.judge = next
      fo.waiting.add(next)
      S.feedback[next].push(`- The ${LABEL[cop]} insideman left the review of ${fo.id}, which it was to judge the user's goal in. Judge the goal for ${fo.id} yourself, and call final_review_done with final_id ${fo.id} again, with goal_status.`)
      await flush($, { id: fo.id, answer: fo.answer, background: S.background, ...(fo.revisionOf ? { revisionOf: fo.revisionOf } : {}) }, [next], next)
      return
    }
  }
  if (fo.waiting.size) return
  fo.cap?.cancel()
  S.finalOpen = null
  await afterFinalReview($, s, fo, fo.goalStatus ?? 'none', fo.goalReason ?? '')
}

/** Who judges the user's goal in a final review: deterministic priority claude > codex > agy. */
function finalJudge(s: Sess, cops: readonly Cop[]): Cop | null {
  if (!s.goal || s.goal.status !== 'active') return null
  for (const cop of ALL_COPS) if (cops.includes(cop)) return cop
  return null
}

/** A FINAL went out to `got`: the review waits for each of them; with two, at most FINAL_CAP_MS. */
function openFinal($: $T, s: Sess, fo: FinalOpen, got: readonly Cop[]): void {
  fo.waiting = new Set(got)
  fo.judge = finalJudge(s, got)
  fo.pair = got.length > 1
  if (got.length > 1) {
    fo.cap = $.clock.after(FINAL_CAP_MS, () =>
      enqueue(async () => {
        if (S.finalOpen !== fo || S.cur !== s) return
        // one insideman has not finished: go on with what came in (its later notes still reach the main agent)
        log($, `final review ${fo.id}: ${[...fo.waiting].join(', ')} did not finish within ${FINAL_CAP_MS / 60_000} min`)
        S.finalOpen = null
        await afterFinalReview($, s, fo, fo.goalStatus ?? 'none', fo.goalReason ?? '')
      }),
    )
  }
}

// ---------------------------------------------------------------- what the insideman does

async function onInsidemanTool($: $T, s: Sess, cop: Cop, name: string, input: Record<string, unknown>): Promise<void> {
  if (S.disabled) return // /insideman off: what an insideman still finishing a turn says goes nowhere
  if (!activeCops(s).includes(cop) && name !== 'reply_to_user' && name !== 'remember_instruction') return // switched off (/insideman use)
  const live = S.cur === s
  const pair = activeCops(s).length > 1
  const tag = pair ? `[${LABEL[cop]}] ` : '' // what the user sees from one of two insidemen
  if (name === 'send_note') {
    const raw: RawNote = {
      kind: String(input.kind ?? ''),
      severity: String(input.severity ?? ''),
      claim: String(input.claim ?? ''),
      evidence: String(input.evidence ?? ''),
      about_final_reply: input.about_final_reply === true,
      ...(input.reraise_of ? { reraise_of: String(input.reraise_of) } : {}),
      ...(input.new_evidence ? { new_evidence: String(input.new_evidence) } : {}),
    }
    // A note about a final reply counts only for the FINAL it names: a late note on an earlier reply is not one
    const fo = S.finalOpen
    const aboutFinal = raw.about_final_reply === true && live && !!fo && String(input.final_id ?? '') === fo.id
    // the budget: non-blocker notes in this main turn, the final review's counted apart
    const turnKey = `${S.ownerPid}:${S.turnSeq}`
    const used = s.notes.filter(n => n.mainTurn === turnKey && n.aboutFinalReply === aboutFinal && n.severity !== 'blocker').length
    const f = filterNotes([raw], s.notes, S.maxNotes === 0 ? Infinity : Math.max(0, S.maxNotes - used), new Set(), aboutFinal && fo ? fo.id : undefined)
    const dropped = f.dropped[0]
    if (dropped) {
      if (live) {
        if (aboutFinal && fo && !NO_WAKE_KINDS.has(raw.kind)) fo.dropped[cop] = (fo.dropped[cop] ?? 0) + 1
        const hit = dropped.dupOf ? s.notes.find(n => n.id === dropped.dupOf) : undefined
        const why = hit && byOf(hit) !== cop
          ? `the other insideman (${LABEL[byOf(hit)]}) already raised it as ${hit.id}${dropped.why === 'repeats a rebutted note' ? ', and the main agent rebutted it' : ''}`
          : pair && dropped.dupOf ? `${dropped.why} (${dropped.dupOf})` : dropped.why
        S.feedback[cop].push(`- Your note "${clip(raw.claim, 120)}" was dropped: ${why}.`)
        scheduleFlush($, true) // the insideman learns now, not with the next activity (which may not come while the main agent is idle)
      }
      log($, `${cop} note dropped: ${dropped.why}`)
      return
    }
    const reraised = raw.reraise_of ? s.notes.find(x => x.id === raw.reraise_of) : undefined
    const n: Note = {
      id: `c${++s.meta.noteSeq}`,
      round: lane(s, cop).rounds + 1,
      step: live ? S.step : s.meta.lastStep,
      kind: raw.kind,
      severity: raw.severity === 'blocker' && !NO_WAKE_KINDS.has(raw.kind) ? 'blocker' : 'concern',
      claim: raw.claim,
      evidence: raw.evidence,
      aboutFinalReply: aboutFinal,
      ...(aboutFinal && fo ? { finalId: fo.id } : {}),
      status: 'pending',
      mainTurn: turnKey,
      by: cop,
      ...(raw.reraise_of ? { reraiseOf: raw.reraise_of } : {}),
      ...(raw.reraise_of && reraised && isIgnored(reraised) ? { reraiseIgnored: true } : {}),
    }
    s.notes.push(n)
    if (live) {
      const lateAboutFinal = raw.about_final_reply === true && !aboutFinal && !NO_WAKE_KINDS.has(raw.kind)
      if (await append($, formatNote(n, S.step, !S.hintSent && !S.profileDir, lateAboutFinal))) {
        n.status = 'delivered'
        S.hintSent = true
      }
      if (aboutFinal && fo) fo.notes.push(n)
      S.feedback[cop].push(`- Note ${n.id} ("${clip(n.claim, 80)}") reached the main agent${n.status === 'delivered' ? '' : ' (pending)'}.`)
      const peers = others(cop, activeCops(s))
      if (peers.length) {
        // peer insidemen hear of it soon, so they do not raise the same thing (a review of a FINAL included)
        const about = aboutFinal && fo ? `, about the final reply ${fo.id}` : ''
        const notice = `- Another insideman (${LABEL[cop]}) sent ${n.id} (${n.kind}${about}): ${clip(n.claim, 400)}`
        for (const peer of peers) S.feedback[peer].push(notice)
        scheduleFlush($, false)
      }
    }
    await saveNotes($, s)
    await saveMeta($, s)
    updateStatus($)
    return
  }
  if (name === 'reply_to_user') {
    const text = String(input.text ?? '').trim()
    for (const l of logLines(text, tag)) $.ui.log(l) // one row per line: $.ui.log draws one line
    return
  }
  if (name === 'remember_instruction') {
    // notes_mcp.py wrote it into the charter: rebuild the prompt so the insideman holds it from now on
    const scope = (['global', 'project', 'session'] as const).find(x => x === input.scope) ?? 'project'
    const where = scope === 'global' ? 'every session' : scope === 'session' ? 'this session' : 'every session in this project'
    // what was kept is the user's own text (notes_mcp.py stores the user's sentences, not the call's wording, and
    // records this call's entry in kept.json): show that
    const kept = await readJson<CharterEntry | null>($, `${copDir(s, cop)}/kept.json`, null)
    const text = kept?.id ? `${kept.id}: ${kept.text}` : '(its text is in the list)'
    for (const l of logLines(`Kept a standing instruction (${where}; see /insideman list): ${text}`, tag)) $.ui.log(l)
    await refreshSystem($, s)
    return
  }
  if (name === 'retract_note' || name === 'resolve_note') {
    const id = String(input.id ?? '')
    const n = s.notes.find(x => x.id === id)
    if (!n || n.status === 'retracted') return
    if (byOf(n) !== cop) {
      // each insideman answers for its own notes only
      if (live) S.feedback[cop].push(`- ${id} is another insideman's (${LABEL[byOf(n)]}) note: only it can ${name === 'retract_note' ? 'retract' : 'resolve'} it. Nothing changed.`)
      return
    }
    if (name === 'resolve_note') {
      if (n.status === 'delivered' || n.status === 'pending' || n.status === 'fixed') n.status = 'resolved'
    } else {
      const seen = n.status !== 'pending'
      n.status = 'retracted'
      if (seen) {
        const text = `From the insideman: ${id} is withdrawn, it was wrong or no longer applies. Disregard it.`
        if (!live || !(await append($, text))) s.outbox.push(text)
      }
    }
    await saveNotes($, s)
    updateStatus($)
    return
  }
  if (name === 'final_review_done') {
    const fo = S.finalOpen
    if (!live || !fo || String(input.final_id ?? '') !== fo.id || !fo.waiting.has(cop)) return // a review of a reply that is moot now
    // A stop is woken only by a note that reached the main agent. When every note this insideman sent on this review was
    // dropped (a repeat, say) and no note stands on the reply, its review goes back to it once, with why, before it
    // closes. (Not when the review wakes the main agent anyway, for an unmet goal, or cannot, for background work.)
    // the judge set when the FINAL went out; a goal set since is judged by the insideman that would have been
    const isJudge = fo.judge === cop || (fo.judge === null && finalJudge(s, [...fo.waiting]) === cop)
    const goalWakes = isJudge && s.goal?.status === 'active' && String(input.goal_status ?? 'none') === 'not_met'
    const reopen = (fo.dropped[cop] ?? 0) > 0 && !fo.reopened.has(cop) && !goalWakes
      && !(S.background.length && !fo.overBackground)
      && !fo.notes.some(n => !NO_WAKE_KINDS.has(n.kind) && n.status !== 'retracted')
    if (reopen) {
      fo.reopened.add(cop)
      fo.dropped[cop] = 0
      S.feedback[cop].push(`- Your review of ${fo.id} stays open: the notes above were dropped, and only a note that reaches the main agent can wake it. Send one that is not dropped, or call final_review_done with final_id ${fo.id} again.`)
      await flush($, { id: fo.id, answer: fo.answer, background: S.background, ...(fo.revisionOf ? { revisionOf: fo.revisionOf } : {}) }, [cop], fo.judge)
      return
    }
    if (isJudge) {
      fo.goalStatus = String(input.goal_status ?? 'none')
      fo.goalReason = String(input.goal_reason ?? '')
    }
    fo.waiting.delete(cop)
    if (fo.waiting.size) return // the other insideman is still reviewing this reply
    fo.cap?.cancel()
    S.finalOpen = null
    await afterFinalReview($, s, fo, fo.goalStatus ?? 'none', fo.goalReason ?? '')
  }
}

/** For a Stop waiting on this review (wait-insideman.py final): the review is done, and what it found. */
async function markReviewed($: $T, s: Sess, fo: FinalOpen, decision: { wake: boolean; text: string }): Promise<void> {
  fo.decision = decision
  await writeJson($, `${firstDir(s)}/final-reviewed.json`, { id: fo.id, wake: decision.wake, at: new Date().toISOString() })
}

/**
 * Waits for the insideman through bin/wait-insideman.py ($.process.run: its time does not count against the hook's
 * budget, as a $.clock wait would). In 10-second pieces, so an interruption or /insideman off ends it soon.
 * Returns whether the condition held: false on the 30-second cap (strict has none) or when no insideman runs.
 */
async function waitInsideman($: $T, args: string[], strict: boolean, more: readonly string[] = []): Promise<boolean> {
  const start = Date.now()
  const runnable = (s: Sess) => activeCops(s).some(c => !s.blocked[c] && S.crashes[c] < BRIDGE_CRASHES)
  // exit codes of wait-insideman.py: 0 done, 10 timed out (wait again), 3 no insideman, 4 a FINAL it will not review
  while (!S.stoppedSinceInput && !S.disabled && S.cur && runnable(S.cur)) {
    const r = await $.process.run([S.python, `${S.root}/bin/wait-insideman.py`, ...args, '10', ...more], { timeoutMs: 25_000 })
      .catch(() => ({ exitCode: 3 }))
    if (r.exitCode === 0) return true
    if (r.exitCode !== 10) return false
    if (!strict && Date.now() - start >= SYNC_CAP_MS) return false
  }
  return false
}

/** The record folder wait-insideman.py gets first (it holds final-reviewed.json), and the other insidemen' after it. */
function firstDir(s: Sess): string {
  const cops = activeCops(s)
  return cops.length ? copDir(s, cops[0]!) : stateOf(s)
}
function moreDirs(s: Sess): string[] {
  return activeCops(s).map(c => copDir(s, c)).filter(d => d !== firstDir(s))
}

/** Whether this stop's reply gets a review: always when streaming, else each Nth eligible update or stop. */
function stopDue(): boolean {
  if (S.reviewMode === 'stream') return true
  S.eligible++ // turn: the stop's update counts like any other; agent-end: stops are the eligible updates
  return S.eligible % S.reviewInterval === 0
}

/** The tool calls since the main agent was last sent back (a blocked stop, or a woken turn): an idle wake has none. */
function workSinceWake(): number {
  return S.blockMark !== null ? S.toolCallsThisTurn - S.blockMark : S.toolCallsThisTurn
}

/** A long run: a woken turn (or the stretch after a blocked stop) that did nothing counts toward the idle cap. */
function settleIdleWake($: $T): void {
  if (!S.lastTurnWasWake || !S.keepGoing) return
  S.idleWakes = workSinceWake() === 0 ? S.idleWakes + 1 : 0
  if (S.idleWakes >= GOAL_STALL) $.ui.log('No more wakes for the main agent: it did nothing on the last few. Send a message to resume.')
}

/**
 * SYNC_BACKLOG: the main agent's Stop waits for the insideman's review of its reply. Returns the block text when the
 * review sends it back to work (it goes on in the same turn), or null to let it stop. Past the cap the stop goes
 * on, and the review, when it comes, wakes it the usual way.
 */
async function stopReview($: $T, e: { last_assistant_message?: string }): Promise<string | null> {
  const sess = S.cur
  if (!sess) return null
  const turn = S.turnSeq
  S.stopDecidedTurn = -1 // until this stop is decided, turn.complete handles it
  if (S.blockMark !== null) {
    // a stop after a blocked one: what was done since tells an idle wake, the goal's too
    settleIdleWake($)
    if (workSinceWake() > 0) S.idleWakes = 0
    if (S.lastTurnWasGoalWake && sess.goal) {
      sess.goal.idleWakes = workSinceWake() === 0 ? sess.goal.idleWakes + 1 : 0
      await saveGoal($, sess)
    }
    S.blockMark = S.toolCallsThisTurn // turn.complete counts only what is done after this stop
    S.lastTurnWasWake = false
    S.lastTurnWasGoalWake = false
  }
  // a stop that waits on background work is not sent back anyway (its completion notice resumes the main agent):
  // no wait, the review goes out at turn.complete as usual
  if (S.background.length) return null
  S.stopDecidedTurn = turn
  if (!stopDue()) return null
  const answer = String(e.last_assistant_message ?? '')
  const id = `F${++sess.meta.finalSeq}`
  const revisionOf = S.wakeRevision
  S.wakeRevision = null
  const assistantUuids = [...S.turnAssistantUuids]
  const fo = newFinal(id, turn, answer, { stopWait: true, assistantUuids, ...(revisionOf ? { revisionOf } : {}) })
  try {
    const got = await inChain(async () => {
      S.flushTimer?.cancel()
      S.flushTimer = null
      S.flushDue = 0
      S.finalOpen = fo
      const g = await flush($, { id, answer, background: S.background, ...(revisionOf ? { revisionOf } : {}) })
      openFinal($, sess, fo, g)
      return g
    })
    if (!got.length) return null // no insideman to review it: nothing to wait for
    await waitInsideman($, ['final', firstDir(sess), id], S.syncBacklog === 'strict', moreDirs(sess))
  } finally {
    fo.stopWait = false
  }
  // a decision made before the wait ended counts, whatever ended the wait
  if (!fo.decision?.wake) return null
  S.skipBoundaryCount = S.reviewMode === 'turn' // the update the main agent goes on from was counted at this stop
  S.turnAssistantUuids = []
  return fo.decision.text
}

/**
 * A step boundary (the engine is about to send the next request of a turn): the update before it is complete. In
 * turn mode each Nth one goes to the insideman; with SYNC_BACKLOG the main agent then waits for the insideman to catch up
 * (in stream mode, after any send since the last boundary).
 */
async function stepBoundary($: $T): Promise<void> {
  if (S.reviewMode === 'stream' && S.syncBacklog !== 'off' && S.flushTimer && S.flushKey) {
    // a key moment waiting for its 1.5 s goes now, so this boundary can wait for its review (a plain batch keeps its timer)
    S.flushTimer.cancel()
    S.flushTimer = null
    S.flushDue = 0
    await inChain(() => flush($, null))
  }
  let dispatched = S.flushedSinceBoundary
  const counted = S.reviewMode === 'turn' && !S.skipBoundaryCount
  S.skipBoundaryCount = false
  if (counted && ++S.eligible % S.reviewInterval === 0) dispatched = (await inChain(() => flush($, null))).length > 0 || dispatched
  S.flushedSinceBoundary = false
  const sess = S.cur
  if (!dispatched || S.syncBacklog === 'off' || !sess) return
  const strict = S.syncBacklog === 'strict'
  await waitInsideman($, ['backlog', firstDir(sess), String(strict ? 1 : S.syncBacklog)], strict, moreDirs(sess))
}

/** The insideman has reviewed the reply that ended the main agent's turn: wake the main agent if it must go on. */
async function afterFinalReview($: $T, s: Sess, fo: FinalOpen, goalStatus: string, goalReason: string): Promise<void> {
  let goalWake = false
  if (s.goal && s.goal.status === 'active' && goalStatus !== 'none') {
    s.goal.reason = goalReason
    if (goalStatus === 'met' || goalStatus === 'impossible') {
      s.goal.status = goalStatus
      for (const l of logLines(`goal ${goalStatus === 'met' ? 'met' : 'judged impossible'} — ${clip(goalReason, 300)}`)) $.ui.log(l)
    } else if (goalStatus === 'not_met') {
      goalWake = true
    }
    await saveGoal($, s)
  }
  // a reply_quality note never wakes the main agent on its own: it rides with the user's next message
  const problems = fo.notes.filter(n => !NO_WAKE_KINDS.has(n.kind) && n.status !== 'retracted')
  const sameTurn = S.turnSeq === fo.turnSeq
  const waiting = fo.stopWait === true // the main agent's Stop waits for this review: it blocks the stop, no wake
  const may = sameTurn && (problems.length > 0 || goalWake) && (await canWake($, s, goalWake, fo.overBackground === true, waiting))
  const atStop = fo.stopWait === true // after the awaits: the Stop may have stopped waiting meanwhile
  if (!may) {
    if (waiting) await markReviewed($, s, fo, { wake: false, text: '' })
    updateStatus($)
    return
  }
  // The notes are already in the main conversation as hidden reminders; so is this instruction. The prompt
  // that wakes the main agent, which the user sees, is one line.
  const noteIds = problems.map(n => n.id)
  const ids = noteIds.join(', ')
  const lines = composeWakeLines({
    keepGoing: S.keepGoing,
    atStop,
    noteIds,
    goal: goalWake && s.goal ? { condition: s.goal.condition, reason: s.goal.reason } : null,
  })
  const nextRevision: RevisionOf | null = noteIds.length ? { finalId: fo.id, noteIds } : null
  if (atStop) {
    // the waiting Stop returns this as its block: the main agent goes on in the same turn, with no prompt shown.
    // A turn a Stop hook sent back must end with a visible reply (else the engine asks for one), so a rebutted note
    // ends it with the last reply given again.
    fo.decision = { wake: true, text: lines.join('\n') } // before any await: the Stop reads it when its wait ends
    S.wakesThisInput++
    if (goalWake && s.goal) {
      s.goal.wakes++
      await saveGoal($, s)
    }
    S.lastTurnWasGoalWake = goalWake
    S.lastTurnWasWake = true
    S.wakeRevision = nextRevision
    S.wakeSupersededIds = null
    S.blockMark = S.toolCallsThisTurn
    pushBuffer([`[step ${S.step}] (the insideman sent the main agent back to work at its stop${ids ? `, about ${ids}` : ''}${goalWake ? '; goal not met' : ''})`])
    await markReviewed($, s, fo, fo.decision)
    updateStatus($)
    return
  }
  const wakeText = lines.join('\n')
  S.wakesThisInput++
  if (goalWake && s.goal) {
    s.goal.wakes++
    await saveGoal($, s)
  }
  if (S.turnSeq !== fo.turnSeq || S.mainRunning || S.stoppedSinceInput || S.disabled) {
    updateStatus($)
    return
  }
  S.wakeContext = wakeText // tracks pending idle wake until turn.start or idle preemption
  S.lastTurnWasGoalWake = goalWake
  S.lastTurnWasWake = true
  S.wakeRevision = nextRevision
  S.wakeSupersededIds = !S.keepGoing && noteIds.length > 0 && fo.assistantUuids?.length ? [...fo.assistantUuids] : null
  pushBuffer([`[step ${S.step}] (the insideman woke the main agent${ids ? ` about ${ids}` : ''}${goalWake ? '; goal not met' : ''})`])
  // Claude Code 2.1.333 skips a plugin's own prompt.submit hook (same-plugin re-entry guard) and PromptSubmitArgs
  // omits `context`, so deliver the wake instruction directly as a hidden plugin_note reminder right before the wake.
  await append($, wakeText)
  const visible = problems.length ? `From the insideman: check ${ids}.` : 'From the insideman: the goal is not met yet; carry on.'
  const sent = await $.prompt.submit({ text: visible }).catch(err => ({ drop: String(err) }))
  if (sent && 'drop' in sent && sent.drop) {
    S.wakeContext = null
    S.lastTurnWasWake = false
    S.lastTurnWasGoalWake = false
    S.wakeRevision = null
    S.wakeSupersededIds = null
    log($, `wake dropped: ${sent.drop}`)
  }
  updateStatus($)
}

/**
 * A long run whose main agent stopped to wait for background work: if no completion notice has started a new turn
 * within the recheck time, the insideman reviews the stop again, as a new FINAL whose notes may wake the main agent
 * over the work still listed (a job that hangs never sends its notice). Re-armed while the wait lasts.
 */
function armBackgroundRecheck($: $T, turnSeq: number, answer: string): void {
  S.bgTimer?.cancel()
  const started = Date.now()
  const sess = S.cur
  const fire = () => {
    S.bgTimer = null
    enqueue(async () => {
      if (!S.cur || S.cur !== sess || S.turnSeq !== turnSeq || S.mainRunning || S.disabled || !S.background.length) return
      // no recheck once waking is off (the user interrupted, or the last woken turns did nothing): its notes could not wake
      if (S.stoppedSinceInput || S.idleWakes >= GOAL_STALL) return
      try {
        const s = S.cur
        const id = `F${++s.meta.finalSeq}`
        const fo = newFinal(id, turnSeq, answer, { overBackground: true })
        S.finalOpen?.cap?.cancel()
        S.finalOpen = fo
        const min = Math.round((Date.now() - started) / 60_000)
        for (const cop of activeCops(s))
          S.feedback[cop].push(`- The main agent has waited about ${min} minutes for the background work below and no completion notice has come. Check whether it is stuck (its output, the processes). This is its last reply again as ${id}: a note on it wakes the main agent even though that work is still listed.`)
        openFinal($, s, fo, await flush($, { id, answer, background: S.background }))
      } finally {
        if (!S.bgTimer && S.cur === sess && S.turnSeq === turnSeq) S.bgTimer = $.clock.after(S.bgRecheckMs, fire)
      }
    })
  }
  S.bgTimer = $.clock.after(S.bgRecheckMs, fire)
}

/** Notes and retractions held for a session that was not live when they came: they go out once it is. */
async function deliverPending($: $T, s: Sess): Promise<void> {
  for (const text of s.outbox.splice(0)) if (!(await append($, text))) s.outbox.push(text)
  let changed = false
  for (const n of s.notes.filter(x => x.status === 'pending')) {
    if (await append($, formatNote(n, S.step, !S.hintSent && !S.profileDir))) {
      n.status = 'delivered'
      S.hintSent = true
      changed = true
    }
  }
  if (changed) await saveNotes($, s)
}

async function append($: $T, text: string): Promise<boolean> {
  const r = await $.session.append({ message: { type: 'user', content: [{ type: 'text', text }] } }).catch(err => ({ deny: String(err) }))
  if (r && 'deny' in r && r.deny) {
    log($, `note not delivered: ${r.deny}`)
    return false
  }
  return true
}

async function canWake($: $T, s: Sess, goalWake: boolean, overBackground = false, atStop = false): Promise<boolean> {
  if ((S.mainRunning && !atStop) || S.stoppedSinceInput || S.disabled) return false
  // the main agent waits for its background work, whose notice brings it back; past the recheck time it may be stuck
  if (S.background.length && !overBackground) return false
  if (S.keepGoing) {
    // a long run: no count per user message (nobody types), but no waking a main agent that does nothing
    if (S.idleWakes >= GOAL_STALL) return false
    if (goalWake && s.goal && s.goal.idleWakes >= GOAL_STALL) return false
  } else if (!goalWake) {
    return S.wakesThisInput < MAX_WAKES
  } else {
    const g = s.goal
    if (!g || g.wakes >= GOAL_MAX_WAKES || g.idleWakes >= GOAL_STALL) return false
  }
  const agents = await $.agent.list().catch(() => [])
  return !agents.some(a => a.status === 'running' || a.status === 'pending') // background work: judge later
}

// ---------------------------------------------------------------- the user's /insideman command

const short = (t: string, n: number) => (t.length <= n ? t : `${t.slice(0, n)}…`)
const isOpen = (n: Note) => (n.status === 'delivered' || n.status === 'pending') && !n.reply

function noteLine(n: Note, withAuthor = false): string {
  const reply = n.reply ? ` · main agent replied ${n.reply.verdict}: ${short(n.reply.reason, 120)}` : ''
  return `${n.id} [${n.status}]${withAuthor ? ` ${LABEL[byOf(n)]}` : ''} ${n.severity} · ${n.kind} · ${short(n.claim, 160)}${reply}`
}

/** The explicit session choice wins over the initial environment. An existing thread/conversation's mode is its effective mode. */
async function threadBackendState($: $T, sess: Sess, cop: ThreadCop) {
  const dir = copDir(sess, cop)
  const saved = await readJson<{ threadId?: string; parallelReview?: boolean; handoffPending?: boolean; handoffReason?: string; rulesHash?: string } | null>($, `${dir}/thread.json`, null)
  const request = await readJson<{ enabled?: boolean } | null>($, `${dir}/parallel.json`, null)
  const rulesFile = await readJson<{ rulesHash?: string } | null>($, `${dir}/rules.json`, null)
  const chosen = typeof request?.enabled === 'boolean' ? request.enabled : undefined
  const existing = await $.fs.exists(`${dir}/thread.json`)
  const hasThread = typeof saved?.threadId === 'string' && !!saved.threadId
  const envDefault = cop === 'codex'
    ? S.codexEnv.INSIDEMAN_CODEX_PARALLEL_REVIEW === '1'
    : S.agyEnv.INSIDEMAN_AGY_PARALLEL_REVIEW === '1'
  const effective = existing ? hasThread && saved.parallelReview === true : chosen ?? envDefault
  const target = chosen ?? effective
  const parallelPending = existing && target !== effective
  const computedHash = cop === 'codex' ? S.codexRulesHash : S.agyRulesHash
  const targetRulesHash = computedHash || (typeof rulesFile?.rulesHash === 'string' && rulesFile.rulesHash ? rulesFile.rulesHash : '')
  const rulesPending = Boolean(existing && hasThread && targetRulesHash && saved?.rulesHash !== targetRulesHash)
  const handoff = saved?.handoffPending === true
  const handoffReason = typeof saved?.handoffReason === 'string' ? saved.handoffReason : undefined
  return {
    existing,
    effective,
    target,
    parallelPending,
    rulesPending,
    handoff,
    handoffReason,
    pending: existing && (parallelPending || rulesPending || handoff),
  }
}

function formatCopsList(cops: readonly Cop[]): string {
  if (cops.length === 0) return 'no insideman in use'
  if (cops.length === 1) return `${LABEL[cops[0]!]} only`
  if (cops.length === 2) return `${LABEL[cops[0]!]} and ${LABEL[cops[1]!]} both on`
  return `${cops.slice(0, -1).map(c => LABEL[c]).join(', ')}, and ${LABEL[cops[cops.length - 1]!]} all on`
}

function formatModel(m: { model: string; effort: string }): string {
  return m.effort ? `${m.model}, effort ${m.effort}` : m.model
}

function pendingSummary(st: Awaited<ReturnType<typeof threadBackendState>>): string {
  const pendingNotes: string[] = []
  if (st.parallelPending) pendingNotes.push(`switching to ${st.target ? 'on' : 'off'}`)
  if (st.rulesPending) pendingNotes.push('updating reviewer rules')
  if (!pendingNotes.length && st.handoff) {
    pendingNotes.push(
      st.handoffReason === 'rules'
        ? 'rules update handoff in progress'
        : st.handoffReason === 'runaway'
          ? 'recovery handoff in progress'
          : 'handoff in progress',
    )
  }
  return `${st.effective ? 'on' : 'off'}${pendingNotes.length ? ` (${pendingNotes.join('; ')})` : ''}`
}

async function statusText($: $T, sess: Sess): Promise<string> {
  const m = sess.meta
  const state = (cop: Cop) =>
    S.disabled ? 'paused'
      : sess.bridges[cop]?.alive ? (sess.bridges[cop]?.ready ? 'running' : 'starting')
      : S.crashes[cop] >= BRIDGE_CRASHES ? 'failed to start; retries on your next message' : 'not started (starts with the next activity)'
  const cops = activeCops(sess)
  const which = formatCopsList(cops)
  const lines = [`Main session ${m.mainId.slice(0, 8)} · ${which} (switch: /insideman use claude|codex|agy|both|all) · ledger: ${sess.ledger.length} entries`]
  if (cops.includes('claude'))
    lines.push(`Claude insideman ${m.insidemanId} · ${state('claude')} · ${formatModel(modelOf(sess, 'claude'))} · ${m.rounds} rounds · about $${m.costUsd.toFixed(2)} (list-price equivalent on a subscription)`)
  if (cops.includes('codex')) {
    const c = lane(sess, 'codex') as ThreadMeta
    const parallel = await threadBackendState($, sess, 'codex')
    lines.push(`Codex insideman ${c.threadId || '(no thread yet)'} · ${state('codex')} · ${formatModel(modelOf(sess, 'codex'))} · parallel review ${pendingSummary(parallel)} · ${c.rounds} rounds`)
  } else if (selected(sess).includes('codex')) {
    lines.push('Codex insideman: no working sandbox (bwrap, socat), so it cannot run. See install.sh')
  }
  if (cops.includes('agy')) {
    const a = lane(sess, 'agy') as ThreadMeta
    const parallel = await threadBackendState($, sess, 'agy')
    lines.push(`Antigravity insideman ${a.threadId || '(no conversation yet)'} · ${state('agy')} · ${formatModel(modelOf(sess, 'agy'))} · parallel review ${pendingSummary(parallel)} · ${a.rounds} rounds`)
  } else if (selected(sess).includes('agy')) {
    lines.push('Antigravity insideman: no working sandbox (bwrap, socat), so it cannot run. See install.sh')
  }
  const talkHint = cops.length > 1
    ? `Talk to ${LABEL[cops[0]!]}: /insideman <words> · address one: ${cops.map(c => `/insideman ${c} <words>`).join(' · ')} · open a session: /insideman attach [${cops.join('|')}] · all commands: /insideman help`
    : 'Talk to it: /insideman <words> · open its session: /insideman attach · all commands: /insideman help'
  lines.push(
    `Notes: ${sess.notes.length}, open: ${sess.notes.filter(isOpen).length}`,
    ...sess.notes.slice(-8).map(n => `  ${noteLine(n, cops.length > 1)}`),
    sess.goal ? `Goal [${sess.goal.status}]: ${short(sess.goal.condition, 200)}${sess.goal.reason ? `\n  Last verdict: ${short(sess.goal.reason, 200)}` : ''}` : 'Goal: none',
    `Records: ${sess.dir}`,
    talkHint,
  )
  if (S.lastError) lines.push(`Last error: ${short(S.lastError, 300)}`)
  return lines.join('\n')
}

function charterFile(sess: Sess, scope: 'global' | 'project' | 'session'): string {
  return scope === 'global' ? `${S.base}/charter.json` : scope === 'project' ? projectCharterPath(sess) : `${stateOf(sess)}/charter.json`
}

async function runCommand($: $T, args: string): Promise<string> {
  const sess = await bind($)
  const a = args.trim()
  if (a === '' || a === 'status') {
    await refreshModels($, sess) // the models the bridges use, though another window changed them
    return statusText($, sess)
  }
  if (a === 'help') return USAGE
  if (a === 'off') {
    S.disabled = true
    S.buffer = []
    S.bufferLedger.clear()
    S.bufferChars = 0
    S.finalOpen?.cap?.cancel()
    S.finalOpen = null
    for (const cop of ALL_COPS) if (sess.bridges[cop]?.alive) await sendToBridge($, sess, cop, { type: 'stop' })
    updateStatus($)
    return 'insideman paused (this session). /insideman on resumes it.'
  }
  if (a === 'on') {
    S.disabled = false
    S.crashes = perCop(() => 0)
    sess.blocked = perCop(() => false)
    for (const cop of THREAD_COPS) {
      if (activeCops(sess).includes(cop) && (await threadBackendState($, sess, cop)).pending) await ensureBridge($, sess, cop)
    }
    updateStatus($)
    return 'insideman resumed: watching again from now on.'
  }
  if (a === 'list') {
    const all = await loadCharter($, sess)
    return all.length ? all.map(c => `${c.id} [${c.scope}] ${c.text}`).join('\n') : 'No standing instructions for the insideman yet.'
  }
  const forget = a.match(/^forget\s+(\S+)$/)
  if (forget) {
    for (const scope of ['global', 'project', 'session'] as const) {
      const path = charterFile(sess, scope)
      const listed = await readJson<unknown>($, path, [])
      if (!Array.isArray(listed) || !listed.some(c => !!c && typeof c === 'object' && (c as CharterEntry).id === forget[1])) continue
      // locked against other writers (bin/charter.py; notes_mcp.py takes the same lock)
      const r = await $.process.run([S.python, `${S.root}/bin/charter.py`, 'forget', forget[1]!, path]).catch(() => ({ exitCode: 1, stdout: '' }))
      if (r.exitCode !== 0) return `Could not change ${path}.`
      await refreshSystem($, sess)
      return `Deleted ${forget[1]}.`
    }
    return `No ${forget[1]} found.`
  }
  const goal = a.match(/^goal(?:\s+([\s\S]*))?$/)
  if (goal) {
    const arg = (goal[1] ?? '').trim()
    if (!arg) return sess.goal ? `Goal [${sess.goal.status}]: ${sess.goal.condition}${sess.goal.reason ? `\nLast verdict: ${sess.goal.reason}` : ''}` : 'No goal set.'
    if (/^(clear|stop|off|reset|none|cancel)$/.test(arg)) {
      if (sess.goal) sess.goal.status = 'cleared'
      await saveGoal($, sess)
      await refreshSystem($, sess)
      updateStatus($)
      return 'Goal cleared.'
    }
    sess.goal = { condition: clip(arg, 4000), at: new Date().toISOString(), wakes: 0, idleWakes: 0, status: 'active' }
    await saveGoal($, sess)
    await refreshSystem($, sess)
    updateStatus($)
    return `Goal set. Each time the main agent hands back, the insideman checks it, and while it is not met wakes the main agent to go on (up to ${GOAL_MAX_WAKES} times). The goal itself is not sent to the main agent: tell the main agent what to do as usual.`
  }
  const mm = a.match(/^model(?:\s+([\s\S]*))?$/)
  if (mm) return modelCommand($, sess, (mm[1] ?? '').trim().split(/\s+/).filter(Boolean))
  const parallel = a.match(/^parallel(?:\s+([\s\S]*))?$/)
  if (parallel) return parallelCommand($, sess, (parallel[1] ?? '').trim())
  const use = a.match(/^use\s+([\s\S]+)$/)
  if (use) {
    const normalized = use[1]!.trim().toLowerCase().replace(/\s*,\s*/g, ',')
    const rawParts = /\s/.test(normalized) ? [] : normalized.split(',').filter(Boolean)
    const allowedTokens = new Set(['claude', 'codex', 'agy', 'both', 'all'])
    if (!rawParts.length || rawParts.some(p => !allowedTokens.has(p))) {
      return 'Usage: /insideman use claude|codex|agy|both|all (or a comma-separated subset such as codex,agy)'
    }
    const wantSet = new Set<Cop>()
    for (const p of rawParts) {
      if (p === 'both') { wantSet.add('claude'); wantSet.add('codex') }
      else if (p === 'all') { for (const c of ALL_COPS) wantSet.add(c) }
      else wantSet.add(p as Cop)
    }
    const want: Cop[] = ALL_COPS.filter(c => wantSet.has(c))
    if (S.tools && (want.includes('codex') || want.includes('agy'))) {
      const blockedNames = want.filter(c => c !== 'claude').map(c => LABEL[c]).join(' and ')
      return `This machine has no working sandbox (bwrap, socat). The ${blockedNames} insideman cannot run here. Run install.sh first.`
    }
    const before = activeCops(sess)
    const name = (cs: readonly Cop[]) => {
      if (cs.length === 0) return 'no insideman'
      if (cs.length === 1) return `the ${LABEL[cs[0]!]} insideman`
      if (cs.length === 2) return `both the ${LABEL[cs[0]!]} and ${LABEL[cs[1]!]} insidemen`
      return `all three insidemen (${cs.slice(0, -1).map(c => LABEL[c]).join(', ')}, and ${LABEL[cs[cs.length - 1]!]})`
    }
    if (before.length === want.length && want.every(c => before.includes(c))) return `This session already uses ${name(want)}.`
    sess.meta.insidemen = want
    for (const cop of before.filter(c => !want.includes(c))) {
      // switched off: its process ends after its turn (its session is kept); a review waiting for it goes on without it
      if (sess.bridges[cop]?.alive) await sendToBridge($, sess, cop, { type: 'stop' })
      S.feedback[cop] = []
      await leaveFinal($, sess, cop, true)
    }
    for (const cop of want.filter(c => !before.includes(c))) {
      // switched on: it reads what it missed in the transcript first, and gets the whole ledger again (as at a start)
      const ln = lane(sess, cop)
      const seen = cop === 'claude' ? sess.meta.started : !!(ln as ThreadMeta).threadId
      if (seen) ln.missed = true
      else ln.catchUp = true
      delete ln.ledgerInConversation
      S.crashes[cop] = 0
      sess.blocked[cop] = false
    }
    await saveMeta($, sess)
    await refreshSystem($, sess) // the Claude insideman's prompt says which peer insidemen run beside it
    for (const cop of THREAD_COPS) {
      if (activeCops(sess).includes(cop) && !S.disabled && (await threadBackendState($, sess, cop)).pending) await ensureBridge($, sess, cop)
    }
    scheduleFlush($, true) // an insideman switched on starts now, not with the next activity
    updateStatus($)
    const details = want
      .filter(c => c !== 'claude')
      .map(c => `${LABEL[c]}: ${formatModel(modelOf(sess, c))}`)
    const extra = details.length ? ` (${details.join('; ')})` : ''
    return `This session now uses ${name(want)}${extra}. An insideman switched on reads the main session's records first, then watches on; one switched off keeps its session for when you switch back.`
  }
  const attachMatch = a.match(/^attach(?:\s+(claude|codex|agy))?$/)
  if (attachMatch) {
    const cops = activeCops(sess)
    const cop: Cop = (attachMatch[1] as Cop | undefined) ?? cops[0] ?? 'codex'
    if (!cops.includes(cop)) return `This session does not use the ${LABEL[cop]} insideman (/insideman use ${cop}, both, or all).`
    const attached = await attachedPid($, sess, cop)
    if (attached) return `The ${LABEL[cop]} insideman's session is already open in another terminal (process ${attached}).`
    if (cop === 'codex' || cop === 'agy') {
      const parallel = await threadBackendState($, sess, cop)
      if (parallel.pending) {
        if (!parallel.parallelPending && (parallel.rulesPending || parallel.handoffReason === 'rules')) {
          return `The ${LABEL[cop]} insideman is updating to the new reviewer rules. Wait for its handoff to finish, then attach again.`
        }
        if (!parallel.parallelPending && !parallel.rulesPending && parallel.handoffReason === 'runaway') {
          return `The ${LABEL[cop]} insideman is resetting its conversation after a runaway or stalled turn. Wait for its handoff to finish, then attach again.`
        }
        return `The ${LABEL[cop]} insideman is changing modes. Wait for its handoff to finish, then attach again.`
      }
    }
    const container = (own('INSIDEMAN_CONTAINER', await $.env.get('INSIDEMAN_CONTAINER'))) ?? '' // Claude Code inside a Docker container: its name
    const args = `${sess.id} ${cop}` // named: a terminal elsewhere may default to another backend
    const q = (v: string) => (/^[A-Za-z0-9_./:@%+=-]+$/.test(v) ? v : `'${v.replace(/'/g, `'\\''`)}'`) // a path may hold spaces
    const cmd = container
      ? `docker exec -it ${q(container)} ${q(`${S.root}/bin/insideman-attach`)} ${args}`
      : `${q(`${S.root}/bin/insideman-attach`)} ${args}`
    return `Run this in another terminal:\n  ${cmd}\nIt opens the ${LABEL[cop]} insideman's own session, where you can talk to it directly. Meanwhile it stops watching the main agent and the main session's activity queues for it; once you exit (/exit or Ctrl+D) it goes back to watching.`
  }
  const m = a.match(/^remember\s+(?:--(global|project|session)\s+)?([\s\S]+)$/)
  if (!m) {
    if (S.disabled) return 'insideman is paused: /insideman on first.'
    // `/insideman claude|codex|agy <words>` names the insideman; anything else goes to the first active one
    const named = a.match(/^(claude|codex|agy)\s+([\s\S]+)$/)
    const cops = activeCops(sess)
    if (!cops.length) return 'This session uses no insideman (/insideman use claude|codex|agy|both|all).'
    const cop: Cop = named ? (named[1] as Cop) : cops[0]!
    if (!cops.includes(cop)) return `This session does not use the ${LABEL[cop]} insideman (/insideman use ${cop}, both, or all).`
    const said = named ? named[2]! : a
    const wide = said.match(/^--global\s+([\s\S]+)$/) // /insideman --global <words>: may be kept for every session
    const words = wide ? wide[1]! : said
    // permit: the bridge adds a one-time token for remember_instruction as it delivers this message (bridge.py
    // with_permit). What it may keep: whole sentences of these words, at project scope at most, or global with --global
    await sendToBridge($, sess, cop, { type: 'activity', text: composeDirect(words), permit: { words, scope: wide ? 'global' : 'project' } })
    await ensureBridge($, sess, cop)
    const attached = await attachedPid($, sess, cop)
    const who = activeCops(sess).length > 1 ? `${LABEL[cop]} insideman` : 'insideman'
    // the row of the command itself is masked (its words would reach the main agent), so they show here
    return attached
      ? `You to ${who}: ${words}\nIts session is open in another terminal: it answers once you leave there.`
      : `You to ${who}: ${words}\nIts answer shows below (the main agent does not see it).`
  }
  const scope = (m[1] ?? 'project') as 'global' | 'project' | 'session'
  const path = charterFile(sess, scope)
  // locked against other writers (bin/charter.py; notes_mcp.py takes the same lock)
  const r = await $.process.run([S.python, `${S.root}/bin/charter.py`, 'add', path, scope, (m[2] ?? '').trim()]).catch(() => ({ exitCode: 1, stdout: '' }))
  let entry: CharterEntry
  try {
    if (r.exitCode !== 0) throw new Error('charter.py failed')
    entry = JSON.parse(String(r.stdout ?? '').trim()) as CharterEntry
  } catch {
    return `Could not write ${path}.`
  }
  await refreshSystem($, sess)
  const where = scope === 'global' ? 'every session' : scope === 'project' ? 'every session in this project' : 'this session'
  return `Kept ${entry.id} (${where}); the insideman checks against it from now on:\n${entry.text}`
}

/** Another live Claude window must change the settings of the reviewer it currently drives. */
async function otherBridgeOwner($: $T, sess: Sess, cop: Cop): Promise<string | null> {
  const lockFile = `${copDir(sess, cop)}/bridge.lock`
  const holder = String(await $.fs.read(lockFile).catch(() => '')).trim()
  if (!/^\d+$/.test(holder) || holder === S.ownerPid) return null
  const held = await $.process.run([S.python, '-c', 'import fcntl, sys; fcntl.flock(open(sys.argv[1], "a"), fcntl.LOCK_EX | fcntl.LOCK_NB)', lockFile]).catch(() => ({ exitCode: 1 }))
  if (held.exitCode === 0) return null
  const alive = await cleanSh($, `kill -0 ${holder} 2>/dev/null`).catch(() => ({ exitCode: 1 }))
  return alive.exitCode === 0 ? holder : null
}

async function setParallelFor($: $T, sess: Sess, cop: ThreadCop, arg: 'on' | 'off'): Promise<string> {
  const label = LABEL[cop]
  const before = await threadBackendState($, sess, cop)
  const holder = await otherBridgeOwner($, sess, cop)
  if (holder) return `This session's ${label} insideman is driven by another Claude Code window (process ${holder}): change it there.`
  const enabled = arg === 'on'
  await writeJson($, `${copDir(sess, cop)}/parallel.json`, { enabled })
  const after = await threadBackendState($, sess, cop)
  const isOn = activeCops(sess).includes(cop)
  const bridgeAlive = !!sess.bridges[cop]?.alive
  const needsBridge = before.pending || after.pending || (bridgeAlive && before.target !== enabled)
  if (needsBridge) {
    S.crashes[cop] = 0
    S.settingsAt[cop] = Date.now()
    sess.blocked[cop] = false
    if (isOn && !S.disabled) {
      if (cop === 'codex') await writeSystemCodex($, sess)
      else await writeSystemAgy($, sess)
      // The choice survives a crash in parallel.json. This control wakes the bridge (also after attach exits)
      // and allows a repeated request to retry without creating another thread/conversation if the mode is current.
      await sendToBridge($, sess, cop, { type: 'parallel' })
      await ensureBridge($, sess, cop)
      scheduleFlush($, true)
    }
  }
  if (!isOn) return `${label} parallel review ${arg} for this session. It applies when you use the ${label} insideman.`
  if (S.disabled) return `${label} parallel review ${arg} requested. The insideman is paused; /insideman on resumes it.`
  if (!after.existing) return `${label} parallel review ${arg} for this session. Its first reviewer uses this mode.`
  if (!after.parallelPending && !after.handoff) {
    const modeMsg = before.parallelPending && enabled === before.effective ? '. The pending mode change was cancelled' : ' (no change)'
    return after.rulesPending
      ? `${label} parallel review ${arg}${modeMsg}. A reviewer rules update is still pending.`
      : `${label} parallel review ${arg}${modeMsg}.`
  }
  if (after.handoff && !after.parallelPending) return `${label} parallel review ${arg}. The new reviewer is receiving its handoff context; no additional replacement was requested.`
  if (await attachedPid($, sess, cop)) return `${label} parallel review ${arg} requested. It changes after you leave the attached reviewer.`
  const unit = cop === 'codex' ? 'thread' : 'conversation'
  return `${label} parallel review ${arg} requested. The reviewer finishes its current turn, then a new reviewer ${unit} takes over this Claude session. Its notes, instructions and queued activity are kept. Check /insideman for the effective mode.`
}

async function parallelCommand($: $T, sess: Sess, arg: string): Promise<string> {
  const usage = 'Usage: /insideman parallel [codex|agy] on|off (or /insideman parallel [codex|agy] to show the mode)'
  const toks = arg.split(/\s+/).filter(Boolean).map(t => t.toLowerCase())
  let explicit: ThreadCop | null = null
  if (toks[0] === 'codex' || toks[0] === 'agy') explicit = toks.shift() as ThreadCop
  const activeThreadCops = activeCops(sess).filter((c): c is ThreadCop => c === 'codex' || c === 'agy')
  const targets: ThreadCop[] = explicit ? [explicit] : activeThreadCops.length ? activeThreadCops : ['codex']
  if (!toks.length) {
    const rows: string[] = []
    for (const cop of targets) {
      const st = await threadBackendState($, sess, cop)
      rows.push(`${LABEL[cop]} parallel review ${pendingSummary(st)}.`)
    }
    return `${rows.join('\n')}\n${usage}`
  }
  if (toks.length !== 1 || (toks[0] !== 'on' && toks[0] !== 'off')) return usage
  const mode = toks[0] as 'on' | 'off'
  const out: string[] = []
  for (const cop of targets) out.push(await setParallelFor($, sess, cop, mode))
  return out.join('\n')
}

/**
 * /insideman model [claude|codex|agy] [<model>] [<effort>] | default: shows or sets an insideman's model and effort for this
 * session. A running insideman restarts on them after its current turn, in the same session, with the next activity.
 */
async function modelCommand($: $T, sess: Sess, toks: string[]): Promise<string> {
  await refreshModels($, sess)
  const cops = activeCops(sess)
  const show = (c: Cop) => {
    const m = modelOf(sess, c)
    return `${LABEL[c]} insideman: ${formatModel(m)}${m.chosen.model || m.chosen.effort ? ' (set for this session)' : ' (default)'}`
  }
  const usage = 'Usage: /insideman model [claude|codex|agy] [<model>] [<effort>], or /insideman model [claude|codex|agy] default to go back to the defaults'
  let cop: Cop | null = null
  if (toks[0] === 'claude' || toks[0] === 'codex' || toks[0] === 'agy') cop = toks.shift() as Cop
  if (!toks.length) return [...(cop ? [cop] : cops.length ? cops : S.defaultCops)].map(show).join('\n') + `\n${usage}`
  if (!cop) {
    if (cops.length !== 1) return `Multiple insidemen are on: say which one, e.g. /insideman model agy gemini-4-neon xhigh.\n${usage}`
    cop = cops[0]!
  }
  const next: { model?: string; effort?: string } = { ...(sess.meta.models?.[cop] ?? {}) }
  if (toks.length === 1 && toks[0] === 'default') {
    delete next.model
    delete next.effort
  } else {
    if (toks.length > 2) return usage
    // the effort words any insideman takes, Codex's and Antigravity's per-model lists included
    const known = cop === 'codex' ? await codexModels($) : cop === 'agy' ? await agyModels($) : null
    const words = new Set([...EFFORTS.claude, ...EFFORTS.codex, ...EFFORTS.agy, ...[...(known?.values() ?? [])].flat()])
    const efforts = toks.filter(t => words.has(t.toLowerCase()))
    if (efforts.length > 1) return `"${efforts.join('", "')}" are all efforts: give one at most. ${usage}`
    const effortTok = efforts[0]
    const othersTok = toks.filter(t => t !== effortTok)
    if (othersTok.length > 1) return `Only one of "${othersTok.join('", "')}" can be a model; the other must be an effort (${EFFORTS[cop].join(', ')}). ${usage}`
    const modelTok = othersTok[0]
    if (modelTok !== undefined) {
      if (!/^[A-Za-z0-9][A-Za-z0-9._:/@[\]-]{0,255}$/.test(modelTok)) return `Cannot read "${modelTok}". ${usage}` // Bedrock ARNs, Vertex @ names
      if (cop === 'agy' && !modelTok.toLowerCase().startsWith('gemini-pro-orchestrator')) {
        const suffixed = modelTok.match(AGY_EFFORT_SUFFIX)
        if (suffixed) {
          next.model = suffixed[1]!
          if (effortTok === undefined) next.effort = suffixed[2]!.toLowerCase()
        } else {
          next.model = modelTok
        }
      } else {
        next.model = modelTok
      }
    }
    if (effortTok !== undefined) next.effort = effortTok.toLowerCase()
    if (cop === 'claude' && next.effort && !EFFORTS.claude.includes(next.effort)) return `The Claude insideman's effort must be one of ${EFFORTS.claude.join(', ')}.`
    if (cop === 'codex') {
      // the account's own list, where Codex has cached one: a wrong name or effort would only show as a failed start
      const model = next.model ?? modelOf(sess, 'codex').model
      const levels = known ? known.get(model) : EFFORTS.codex
      if (known && !levels) return `Codex has no model "${model}" (available: ${[...known.keys()].join(', ')}).`
      const effort = next.effort ?? modelOf(sess, 'codex').effort
      if (levels?.length && !levels.includes(effort)) return `The effort for ${model} must be one of ${levels.join(', ')}.`
    }
    if (cop === 'agy') {
      const model = next.model ?? modelOf(sess, 'agy').model
      const knownLevels = known ? known.get(model) : undefined
      if (known && knownLevels === undefined) return `Antigravity has no model "${model}" (available: ${[...known.keys()].join(', ')}).`
      const levels = model.toLowerCase().startsWith('gemini-pro-orchestrator') ? [] : (knownLevels ?? EFFORTS.agy)
      if (levels.length === 0) {
        if (effortTok !== undefined) return `${model} does not take a reasoning effort.`
        delete next.effort
      } else {
        const effort = next.effort ?? modelOf(sess, 'agy').effort
        if (effort && !levels.includes(effort)) return `The effort for ${model} must be one of ${levels.join(', ')}.`
      }
    }
  }
  // another live Claude Code process on this session drives this insideman (its bridge holds the lock): a change here
  // would not reach it, and that process's own record of the session would write over it
  // (the file keeps the last holder's pid after the lock is released: the lock itself is tried, without waiting)
  const holder = await otherBridgeOwner($, sess, cop)
  if (holder) return `This session's ${LABEL[cop]} insideman is driven by another Claude Code window (process ${holder}): change it there.`
  const before = modelOf(sess, cop)
  sess.meta.models = { ...(sess.meta.models ?? {}), [cop]: next }
  if (!next.model && !next.effort) delete sess.meta.models[cop]
  await saveMeta($, sess)
  await writeModelFile($, sess, cop) // read by its bridge at the insideman's next start, and by insideman-attach
  const after = modelOf(sess, cop)
  if (after.model === before.model && after.effort === before.effort) return `${show(cop)}: no change.`
  // its bridge restarts the insideman once its current turn is done (the bridge stays), on the new settings and in the
  // same session; a bridge not running reads them when it next starts the insideman. New settings are a new chance for
  // an insideman that failed to start (a wrong model, say): its restarts resume, and messages waiting start it now.
  S.crashes[cop] = 0
  S.settingsAt[cop] = Date.now() // a bridge started before this that gives up starting the insideman does not stop a retry
  sess.blocked[cop] = false
  if (S.disabled) return `${show(cop)}. The insideman is paused (/insideman off); it starts on the new settings after /insideman on.`
  if (cops.includes(cop)) {
    if (sess.bridges[cop]?.alive) await sendToBridge($, sess, cop, { type: 'restart' })
    else if ((await $.fs.list(`${copDir(sess, cop)}/inbox`).catch(() => [])).some(f => f.name.endsWith('.json'))) await ensureBridge($, sess, cop)
    scheduleFlush($, true) // activity held back while it could not run goes out now (and starts it)
  }
  updateStatus($)
  return `${show(cop)}. ${cops.includes(cop) ? 'It restarts on the new settings once its current turn is done, in the same conversation.' : `This session does not use it now (/insideman use ${cop}, both, or all).`}`
}

const USAGE =
  'Usage: /insideman [--global] <words> (straight to the insideman; the main agent does not see it; a standing instruction in it may be kept for this project, or for every session with --global) | status | list | remember [--global|--session] <standing instruction> | forget <id> | goal <condition>|clear | attach [claude|codex|agy] | off | on | use claude|codex|agy|both|all (which insideman this session uses) | parallel [codex|agy] [on|off] (Codex/Antigravity subagents in this session) | model [claude|codex|agy] [<model>] [<effort>]|default (the model and effort for this session) | claude <words> / codex <words> / agy <words> (which one to talk to)'

function composeDirect(text: string): string {
  return `# From the user, directly to you\n\nThe user wrote this to you through /insideman. The main agent does not see it. Answer with reply_to_user.\n\n${text}`
}

/** The pid of a live insideman-attach that has the insideman's session open, if any. */
async function attachedPid($: $T, sess: Sess, cop: Cop = 'claude'): Promise<string | null> {
  const raw = await $.fs.read(`${copDir(sess, cop)}/attached`).catch(() => '')
  const pid = String(raw ?? '').trim()
  if (!/^\d+$/.test(pid)) return null
  const r = await cleanSh($, `kill -0 ${pid} 2>/dev/null`).catch(() => ({ exitCode: 1 }))
  return r.exitCode === 0 ? pid : null
}

function updateStatus($: $T): void {
  if (!S.active) return
  const sess = S.cur
  const open = sess ? sess.notes.filter(isOpen).length : 0
  const parts: string[] = []
  if (S.disabled) parts.push('paused')
  else if (open) parts.push(`${open} open`)
  if (sess?.goal?.status === 'active') parts.push('◎ goal')
  $.ui.status(parts.length ? parts.join(' · ') : undefined)
}

function guardWrite(path: unknown): { deny: string } | null {
  if (!S.active || typeof path !== 'string' || !S.base) return null
  return path === S.base || path.startsWith(`${S.base}/`) ? { deny: 'That folder belongs to the user’s insideman. Leave it alone.' } : null
}

const insidemanArgs = () => new RegExp(`(<command-name>/${COMMAND_NAMES}</command-name>[\\s\\S]*?<command-args>)[\\s\\S]*?(</command-args>)`) // the names held now

function maskInsidemanCommand<M extends { content: readonly { type: string; [k: string]: unknown }[] }>(message: M): M | null {
  let hit = false
  const content = message.content.map(b => {
    if (b.type !== 'text' || typeof b.text !== 'string' || !insidemanArgs().test(b.text)) return b
    hit = true
    return { ...b, text: b.text.replace(insidemanArgs(), '$1$2') }
  })
  return hit ? { ...message, content } : null
}

// ---------------------------------------------------------------- hooks

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await init($, e.isInteractive)
    if (S.active) {
      await $.tool.register({
        name: 'reply',
        description:
          (S.profileDir
            ? 'Reject a note from your insideman: verdict "rebut" when the note is wrong, "rejected" for a suggestion you do not take, with your reason (the insideman then drops it). A note you act on needs no reply.'
            : 'Answer a note from the user’s insideman. verdict "rebut" when the note is wrong (give your reason; the insideman then drops it), "fixed" after you fixed what it found; for a suggestion, "accepted" or "rejected" with your reason. Internal: never mention the insideman to the user.'),
        inputSchema: {
          type: 'object',
          properties: {
            note_id: { type: 'string', description: 'The note id, such as c3' },
            verdict: { enum: ['fixed', 'rebut', 'accepted', 'rejected'] },
            reason: { type: 'string', description: 'Why it is wrong, or what you changed' },
          },
          required: ['note_id', 'verdict', 'reason'],
        },
        isDeferred: false,
      })
      const command = {
        name: COMMAND,
        description: 'Talk to your insideman, or manage it: status, standing instructions, goal, attach',
        argumentHint: '[[--global] <message> | status | list | remember <instruction> | forget <id> | goal <condition> | use claude|codex|agy|both|all | attach | parallel [codex|agy] on|off | off | on | help]',
      }
      // an alias another command holds refuses the whole registration: then /insideman alone
      await $.command
        .register({ ...command, aliases: COMMAND_ALIASES })
        .then(() => useCommandAliases(COMMAND_ALIASES))
        .catch(() => $.command.register(command).then(() => useCommandAliases([])))
      enqueue(() => bind($))
    }
    return next(e)
  })

  on('session.end', async ($, e, next) => {
    const s = S.cur
    S.cur = null
    for (const cop of ALL_COPS) if (s?.bridges[cop]?.alive) enqueue(() => sendToBridge($, s, cop, { type: 'stop' }))
    return next(e)
  })

  on('session.stop', async ($, e, next) => {
    S.stoppedSinceInput = true
    return next(e)
  })

  // The main agent stopped: what background work is still in flight (a shell job, a monitor), whose completion notice
  // will start its next turn. No wake while there is some, and the insideman's FINAL message says what it waits for.
  on('classic.Stop', async ($, e, next) => {
    if (S.active) {
      const tasks = (e as unknown as { background_tasks?: { type?: string; status?: string; description?: string; command?: string }[] }).background_tasks ?? []
      // the hook lists in-flight work only ("running/pending + backgrounded"); an empty list when nothing is
      S.background = tasks.map(t => clip(`${t.type ?? 'task'} (${t.status ?? '?'}): ${t.command || t.description || ''}`, 300))
      if (S.syncBacklog !== 'off' && !S.disabled && S.cur) {
        // the user's own Stop hooks first: a block of theirs stands, and this reply is then not a final one
        const r = await next(e)
        if (r.block) return r
        const block = await stopReview($, e as unknown as { last_assistant_message?: string })
        return block ? { ...r, block } : r
      }
    }
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    if (S.active && e.agentId === undefined) {
      S.mainRunning = true
      S.wakeContext = null
      S.turnSeq++
      S.toolCallsThisTurn = 0
      S.turnAssistantUuids = []
      S.skipBoundaryCount = false
      S.background = []
      S.finalOpen?.cap?.cancel()
      S.finalOpen = null // a review of the previous reply cannot wake the main agent any more
      S.bgTimer?.cancel()
      S.bgTimer = null
      enqueue(() => bind($))
    }
    return next(e)
  })

  on('turn.step', async function* ($, e, next) {
    if (S.active && e.agentId === undefined) {
      S.step++
      if (e.index > 0 && !S.disabled && (S.reviewMode === 'turn' || S.syncBacklog !== 'off')) await stepBoundary($)
    }
    return yield* next(e)
  })

  on('turn.complete', async ($, e, next) => {
    if (S.active && e.agentId === undefined) {
      S.mainRunning = false
      const wasGoalWake = S.lastTurnWasGoalWake
      const wasWake = S.lastTurnWasWake
      const revisionOf = S.wakeRevision
      const supersededIds = S.wakeSupersededIds
      const assistantUuids = [...S.turnAssistantUuids]
      S.lastTurnWasGoalWake = false
      S.lastTurnWasWake = false
      S.wakeRevision = null
      S.wakeSupersededIds = null
      const answer = e.reason === 'answer' && !e.isAborted ? e.answer : null
      const endedTurn = S.turnSeq
      const allRebutted = Boolean(
        revisionOf?.noteIds.length &&
        S.cur &&
        revisionOf.noteIds.every(id => {
          const n = S.cur!.notes.find(x => x.id === id)
          return n?.status === 'retracted' || n?.reply?.verdict === 'rebut' || n?.reply?.verdict === 'rejected'
        }),
      )
      if (wasWake && !S.keepGoing && S.foldSuperseded && answer !== null && answer.trim().length > 0 && !allRebutted && supersededIds?.length) {
        await markSuperseded($, supersededIds).catch(() => undefined)
      }
      enqueue(async () => {
        // after the turn's own rows went through the chain, so its tool calls are counted; after a blocked stop,
        // what counts is the work done since the block
        const work = workSinceWake()
        S.blockMark = null
        if (work > 0) S.idleWakes = 0 // any turn that did work, woken or not
        if (wasWake && S.keepGoing) {
          S.idleWakes = work === 0 ? S.idleWakes + 1 : 0
          if (S.idleWakes >= GOAL_STALL) $.ui.log('No more wakes for the main agent: it did nothing on the last few. Send a message to resume.')
        }
        if (wasGoalWake && S.cur?.goal) {
          const g = S.cur.goal
          g.idleWakes = work === 0 ? g.idleWakes + 1 : 0
          if (g.idleWakes >= GOAL_STALL) $.ui.log('goal paused: the main agent made no progress on the last wakes. Send a message to continue.')
          await saveGoal($, S.cur)
        }
        // the Stop hook already counted this stop and sent its FINAL if due (SYNC_BACKLOG)
        if (S.stopDecidedTurn === endedTurn) {
          if (answer !== null && S.keepGoing && S.background.length && S.turnSeq === endedTurn) armBackgroundRecheck($, endedTurn, answer)
          return
        }
        // a queued prompt may already have started the next turn: then this reply needs no final review
        if (answer !== null && S.cur && S.turnSeq === endedTurn && !S.mainRunning && !S.disabled && stopDue()) {
          S.flushTimer?.cancel()
          S.flushTimer = null
          S.flushDue = 0
          const s = S.cur
          const id = `F${++s.meta.finalSeq}`
          const fo = newFinal(id, endedTurn, answer, { assistantUuids, ...(revisionOf ? { revisionOf } : {}) })
          S.finalOpen = fo
          openFinal($, s, fo, await flush($, { id, answer, background: S.background, ...(revisionOf ? { revisionOf } : {}) }))
          if (S.keepGoing && S.background.length) armBackgroundRecheck($, endedTurn, answer)
        }
      })
    }
    return next(e)
  })

  on('session.append', async ($, e, next) => {
    // The /insideman command's own line is a system row the model reads (only its output is display-only):
    // blank its arguments so what the user tells the insideman never reaches the main agent.
    const masked = S.active && e.agentId === undefined ? maskInsidemanCommand(e.message) : null
    const stored = await next(masked ? { ...e, message: masked } : e)
    if (S.active && e.agentId === undefined && !('deny' in stored && stored.deny) && stored.message) {
      if (e.door === 'tool-result') {
        S.turnAssistantUuids = []
      } else if (e.door === 'response') {
        const blocks = stored.message.content as readonly { type?: string; text?: unknown }[]
        const hasTool = blocks.some(b => b.type === 'tool_use' || b.type === 'server_tool_use')
        const hasText = blocks.some(b => b.type === 'text' && String(b.text ?? '').trim().length > 0)
        if (hasTool) S.turnAssistantUuids = []
        else if (hasText && stored.uuid) S.turnAssistantUuids.push(stored.uuid)
      }
      const row: RowInput = {
        door: e.door,
        origin: e.origin as RowInput['origin'],
        message: stored.message as unknown as RowInput['message'],
      }
      enqueue(() => onRow($, row))
    }
    return stored
  }).catch(($, e, next) => next(e))

  // Manage pending idle wake state on prompt submission. Live Claude Code 2.1.333 skips same-plugin prompt.submit
  // hooks (re-entry guard), so afterFinalReview delivers the wake instruction via $.session.append instead.
  on('prompt.submit', async ($, e, next) => {
    const o = e.origin as { kind?: string; name?: string }
    if (S.active && o.kind === 'plugin' && o.name === PLUGIN) {
      // If a host or test dispatches insideman's own prompt here, drop a stale wake that was already preempted while
      // idle, and otherwise pass through without re-attaching wakeContext (avoiding double injection).
      if (!S.wakeContext) return { drop: 'wake preempted' }
      S.wakeContext = null
      return next(e)
    }
    // Only cancel pending idle wake state when a non-insideman prompt actually enters while idle (!S.mainRunning &&
    // !e.turnId && !e.wait). Never wipe active wake/goal state mid-turn on queued waiting prompts, task notifications,
    // or another plugin's mid-turn submission.
    const wasIdle = S.active && !S.mainRunning && !e.turnId && !e.wait
    const res = await next(e)
    if (wasIdle && !('drop' in res && res.drop)) {
      S.wakeContext = null
      S.wakeRevision = null
      S.wakeSupersededIds = null
      S.lastTurnWasWake = false
      S.lastTurnWasGoalWake = false
    }
    return res
  }).catch(($, e, next) => next(e))

  on('prompt.compose', async ($, e, next) => {
    const r = await next(e)
    if (!S.active || !S.protocol) return r
    const text = S.cur ? protocolForBackends(S.protocol, activeCops(S.cur)) : S.protocol
    return { ...r, sections: [...r.sections, { id: `${PLUGIN}:protocol`, text, scope: 'session' as const }] }
  })

  // The main agent's answers to the insideman are internal: their row is not drawn in the transcript the user reads.
  // The full transcript (ctrl+o, --verbose) still shows it.
  on('ui.render', { component: 'ToolUse' }, async ($, e, next) => {
    if (e.props.tool !== 'mcp__insideman__reply' || e.props.isExpanded) return next(e)
    const { Box } = $.ui.resolve(e)
    return h(Box, null) as RenderElement // an empty row in its place
  })
  on('ui.render', { component: 'ToolResult' }, async ($, e, next) => {
    if (e.props.tool !== 'mcp__insideman__reply' || e.props.isExpanded) return next(e)
    const { Box } = $.ui.resolve(e)
    return h(Box, null) as RenderElement
  })
  // Synthetic wake prompts ("From the insideman: check cN.") are hidden when the host invokes this hook; ctrl+o or
  // --verbose reveals them. Note: Claude Code 2.1.333 skips same-plugin UserMessage ui.render hooks for a plugin's
  // own $.prompt.submit calls (re-entry guard), so on 2.1.333 the one-line wake prompt stays visible while this hook
  // remains ready for hosts/versions without that restriction.
  on('ui.render', { component: 'UserMessage' }, async ($, e, next) => {
    const o = e.props.origin as { kind?: string; name?: string } | undefined
    if (!S.active || !S.uiPolish || e.props.isExpanded || o?.kind !== 'plugin' || o?.name !== PLUGIN) return next(e)
    const { Box } = $.ui.resolve(e)
    return h(Box, null) as RenderElement
  })
  // When a post-turn wake writes a self-contained replacement reply, fold the superseded earlier reply into a dim
  // clickable toggle so the user reads one complete reply while keeping the earlier draft one click away.
  on('ui.render', { component: 'AssistantMessage' }, async ($, e, next) => {
    if (!S.active || !S.foldSuperseded || e.props.isSummary) return next(e)
    const { value: superseded } = await $.state.get({ plugin: 'insideman', key: 'superseded' })
    const groupId = supersededGroupOf(superseded, e.requestId)
    if (!groupId) return next(e)
    const { value: expanded } = await $.state.get({ plugin: 'insideman', key: 'expanded', id: groupId })
    const isExpanded = expanded === true
    const { Box, Button, Text } = $.ui.resolve(e)
    // Always draw the toggle for the primary row (e.requestId === groupId) even when isFirstOfReply is false (e.g.,
    // a post-tool final reply); only use isFirstOfReply / block index 0 to deduplicate sub-blocks (<groupId>:N/#N).
    const isSubBlock = e.requestId.startsWith(`${groupId}:`) || e.requestId.startsWith(`${groupId}#`)
    const showToggle =
      e.requestId === groupId ||
      (isSubBlock && (e.props.isFirstOfReply || e.requestId === `${groupId}:0` || e.requestId === `${groupId}#0`))
    if (!isExpanded) {
      if (!showToggle) return h(Box, null) as RenderElement
      const label = '▸ Earlier reply replaced below (click to expand)'
      return h(
        Button,
        {
          key: `insideman:fold:${groupId}`,
          plain: true,
          dimColor: true,
          label,
          onPress: async () => {
            await $.state.set({ plugin: 'insideman', key: 'expanded', id: groupId }, true)
            $.ui.invalidate('ui.render')
          },
        },
        h(Text, { dimColor: true }, label),
      ) as RenderElement
    }
    if (!showToggle) return next(e)
    const collapseLabel = '▾ Collapse earlier reply'
    return h(
      Box,
      { flexDirection: 'column' },
      h(
        Button,
        {
          key: `insideman:fold:${groupId}`,
          plain: true,
          dimColor: true,
          label: collapseLabel,
          onPress: async () => {
            await $.state.set({ plugin: 'insideman', key: 'expanded', id: groupId }, false)
            $.ui.invalidate('ui.render')
          },
        },
        h(Text, { dimColor: true }, collapseLabel),
      ),
      await next(e),
    ) as RenderElement
  })

  on('tool.call', { tool: 'mcp__insideman__reply' }, async ($, e) => {
    const a = e as unknown as { note_id?: unknown; verdict?: unknown; reason?: unknown }
    const nid = String(a.note_id ?? '')
    // fixed / rebut answer a problem; accepted / rejected a suggestion (a profile's)
    const verdict = a.verdict === 'fixed' || a.verdict === 'accepted' || a.verdict === 'rejected' ? a.verdict : 'rebut'
    const reason = String(a.reason ?? '')
    // right after a reload the session may not be bound yet: bind first, in order
    const sess = S.cur ?? (await inChain(() => bind($)))
    const note = sess.notes.find(n => n.id === nid)
    if (!note) return { result: `There is no insideman note ${nid}. Nothing recorded.` }
    note.reply = { verdict, reason }
    note.status = verdict === 'rebut' || verdict === 'rejected' ? 'rebutted' : 'fixed'
    S.replies.push(`- ${nid}: ${verdict} — ${reason}`)
    enqueue(() => saveNotes($, sess))
    scheduleFlush($, true) // a reply, a rebuttal above all, is a key moment
    updateStatus($)
    return { result: S.profileDir ? 'Recorded for the insideman. Carry on.' : 'Recorded for the insideman. Carry on; do not mention this to the user.' }
  }).catch(() => ({ result: 'The insideman could not record this reply. Carry on.' }))

  // Best effort and fail open: a bug here must never block the main agent's edits
  on('tool.call', { tool: 'Edit' }, async ($, e, next) => guardWrite(e.file_path) ?? next(e)).catch(($, e, next) => next(e))
  on('tool.call', { tool: 'Write' }, async ($, e, next) => guardWrite(e.file_path) ?? next(e)).catch(($, e, next) => next(e))

  on('command.run', { command: 'insideman' }, async ($, e) => ({ // COMMAND, spelled out for the matcher; /myman arrives resolved to it
    text: await inChain(() => runCommand($, e.args)),
    isTextDisplayOnly: true as const,
  })).catch(() => ({ text: 'The insideman is busy; this command may still run shortly. Check with /insideman list or /insideman before sending it again.', isTextDisplayOnly: true as const }))
}
