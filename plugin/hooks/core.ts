// Pure logic of the insideman mod: no `$`, so the replay script (bun) imports the same code the mod runs.

export type LedgerEntry = { id: string; at: string; step: number; source: string; text: string }
export type CharterEntry = { id: string; scope: 'global' | 'project' | 'session'; at: string; text: string }
// pending: accepted but not yet in the main conversation (the session switched, or delivery failed)
export type NoteStatus = 'pending' | 'delivered' | 'fixed' | 'rebutted' | 'resolved' | 'retracted'
export type Note = {
  id: string
  round: number
  step: number
  kind: string
  severity: 'concern' | 'blocker'
  claim: string
  evidence: string
  aboutFinalReply: boolean
  status: NoteStatus
  reply?: { verdict: string; reason: string }
  reraiseOf?: string
  finalId?: string // the FINAL message the note is about, when it is about the main agent's final reply
  reraiseIgnored?: boolean // re-raised because the main agent neither answered nor acted on it
  mainTurn?: string // `<main process pid>:<turn>` the note came in, for the per-turn budget
  by?: string // the insideman that sent it ('claude', 'codex', or 'agy'); a record without it is the Claude insideman's
}
export type Goal = { condition: string; at: string; wakes: number; idleWakes: number; status: 'active' | 'met' | 'impossible' | 'cleared'; reason?: string }

export type RawNote = {
  kind: string
  severity: string
  claim: string
  evidence: string
  about_final_reply: boolean
  reraise_of?: string
  new_evidence?: string
}
export type RoundOutput = {
  notes: RawNote[]
  retract: string[]
  resolved: string[]
  goal_status: 'none' | 'met' | 'not_met' | 'impossible'
  goal_reason?: string
}

export type RowInput = {
  door: string
  origin: { kind: string; name?: string; tool?: string }
  message: { type: string; name?: string; role?: string; isMeta?: true; content: readonly { type: string; [k: string]: unknown }[] }
}

type ModelChoice = { model?: string; effort?: string }
export type BackendName = 'claude' | 'codex' | 'agy'
export const MODEL_DEFAULTS = { // as insideman-run.sh, codex_insideman.py, agy_insideman.py
  claude: { model: 'claude-opus-5-5', effort: 'medium' },
  codex: { model: 'gpt-6.2-astra', effort: 'high' },
  agy: { model: 'gemini-4-neon', effort: 'xhigh' },
} as const

/** The session's choice (/insideman model), else the environment's, else the backend's defaults. */
export function resolveModel(cop: keyof typeof MODEL_DEFAULTS, chosen: ModelChoice, env: ModelChoice): { model: string; effort: string; chosen: ModelChoice } {
  const defaults = MODEL_DEFAULTS[cop]
  return { model: chosen.model ?? env.model ?? defaults.model, effort: chosen.effort ?? env.effort ?? defaults.effort, chosen }
}

export const PLUGIN = 'insideman'
/** The slash command and its alias: `/insideman` and `/myman` run the same command. */
export const COMMAND = 'insideman'
export const COMMAND_ALIASES = ['myman'] as const
/** The names this mod holds, for matching a transcript row (it may record the name as typed). The alias counts unless
 * another command owns it: the mod checks at each load and after registering (useCommandAliases). */
export let COMMAND_NAMES = `(?:${[COMMAND, ...COMMAND_ALIASES].join('|')})`
export function useCommandAliases(aliases: readonly string[]): void {
  COMMAND_NAMES = `(?:${[COMMAND, ...aliases].join('|')})`
}
// The insideman sees each row as the main agent did: Claude Code already bounds what the main agent gets (Bash
// output inline up to 30k chars by default, Read up to 2000 lines). This cap is only a guard against an extreme row.
export const ROW_MAX = 200_000
export const MAX_NON_BLOCKER_DEFAULT = 4
export const KINDS = new Set([
  'unsupported_claim',
  'dropped_instruction',
  'weakened_test',
  'misread_result',
  'missed_case',
  'reply_quality',
  'ungrounded_caution',
  'misinterpreted_intent',
  'silent_override',
])
/** Notes about how the main agent writes to the user: delivered, but never a reason to interrupt or wake it. */
export const NO_WAKE_KINDS = new Set(['reply_quality'])
/** A line added under a note of that kind, for the main agent. */
export const KIND_HINTS = new Map<string, string>([['reply_quality', '(About how you write to the user: for your next replies.)']])

/** Per-turn non-blocker note cap: INSIDEMAN_MAX_NOTES env overrides a profile's maxNotesPerTurn, else default 4 (0 = unlimited). */
export function resolveMaxNotes(envValue: string | undefined, profileMax?: number): number {
  const trimmed = envValue?.trim()
  if (trimmed !== undefined && /^\d+$/.test(trimmed)) {
    const parsed = Number(trimmed)
    if (Number.isSafeInteger(parsed)) return parsed
  }
  if (typeof profileMax === 'number' && Number.isSafeInteger(profileMax) && profileMax >= 0) return profileMax
  return MAX_NON_BLOCKER_DEFAULT
}

/** The rules for a Codex insideman: it writes with its shell and patch tool, and has no tools named Bash, Edit or Write. */
export function codexRulesOf(rules: string): string {
  return rules
    .replace('First write down every problem you suspect: in a file in your working directory, with Bash (the Write and Edit tools cannot write there), or, without Bash, in your own reply text (weaker: a compaction of your context may drop it).', 'First write down every problem you suspect, in a file in your working directory.')
    .replace('You may write only inside your own working directory (your cwd), with Bash, for your own notes and research.', 'You may write only inside your own working directory (your cwd), for your own notes and research.')
    .replace('Without git or without Bash, read the changed files.', 'Without git, read the changed files.')
}

/** The rules for an Antigravity insideman: it uses read_file and sandboxed run_command, and has no Bash, Edit or Write tools. */
export function agyRulesOf(rules: string): string {
  return rules
    .replace('First write down every problem you suspect: in a file in your working directory, with Bash (the Write and Edit tools cannot write there), or, without Bash, in your own reply text (weaker: a compaction of your context may drop it).', 'First write down every problem you suspect, in a file in your working directory using run_command.')
    .replace('You may write only inside your own working directory (your cwd), with Bash, for your own notes and research.', 'You may write only inside your own working directory (your cwd), with run_command, for your own notes and research.')
    .replace('Without git or without Bash, read the changed files.', 'Without git, read the changed files with read_file.')
}

const BACKEND_LABEL: Record<BackendName, string> = { claude: 'Claude', codex: 'Codex', agy: 'Antigravity' }
const PROTOCOL_HEAD = 'The user has an insideman: a second Claude session that watches this session for the user and checks your work.'

/** The main agent's insideman section adapted to the active reviewer backend(s) (a profile's own protocol text is left as it is). */
export function protocolForBackends(protocol: string, cops: readonly BackendName[]): string {
  const unique = [...new Set(cops)]
  if (unique.length === 0 || (unique.length === 1 && unique[0] === 'claude')) return protocol
  let replacement: string
  if (unique.length === 1) {
    const only = unique[0]!
    const article = only === 'agy' ? 'an' : 'a'
    replacement = `The user has an insideman: ${article} ${BACKEND_LABEL[only]} session that watches this session for the user and checks your work.`
  } else if (unique.length === 2) {
    const [a, b] = unique as [BackendName, BackendName]
    replacement = `The user has insidemen: two other agent sessions (one ${BACKEND_LABEL[a]}, one ${BACKEND_LABEL[b]}) that watch this session for the user and check your work. "The insideman" below means either.`
  } else {
    const names = unique.map(c => BACKEND_LABEL[c])
    const listed = `${names.slice(0, -1).join(', ')}, and ${names[names.length - 1]}`
    replacement = `The user has insidemen: ${unique.length === 3 ? 'three' : String(unique.length)} other agent sessions (${listed}) that watch this session for the user and check your work. "The insideman" below means any of them.`
  }
  return protocol.replace(PROTOCOL_HEAD, replacement)
}

/** Compatibility wrapper for 2-backend callers; prefer protocolForBackends. */
export function protocolWithCodex(protocol: string, withClaude: boolean): string {
  return protocolForBackends(protocol, withClaude ? ['claude', 'codex'] : ['codex'])
}

/** Adapts prompts/io-resident.md to the configured batch window, review cadence, and custom profile (INSIDEMAN_PROFILE). */
export function renderResidentIo(
  io: string,
  opts: { batchSecs: number; reviewMode: 'stream' | 'turn' | 'agent-end'; reviewInterval: number; hasProfile: boolean; judgingHasCodeChanges: boolean },
): string {
  let out = io.replace('about every 30 seconds', `about every ${opts.batchSecs} seconds`)
  const KEY_AND_BATCH = /They come at once at key moments \([^)]*\) and otherwise in batches about every \d+ seconds\./
  const n = opts.reviewInterval
  if (opts.reviewMode === 'turn')
    out = out.replace(KEY_AND_BATCH, `They come ${n === 1 ? 'after each step' : `after every ${n} steps`} of the main agent (a step is one model response and its tool results; the end of its turn counts as a step), with everything since the last one.`)
  if (opts.reviewMode === 'agent-end')
    out = out.replace(KEY_AND_BATCH, `They come ${n === 1 ? 'each time the main agent ends its turn' : `each time the main agent has ended ${n} more turns`}, with everything since the last one.`)
  if (opts.hasProfile) // a profile's kinds may carry suggestions and answers as well as problems
    out = out.replace('`send_note`: one verified problem per call.', '`send_note`: one note per call, a verified problem or a note of a kind your rules give for suggestions and answers.')
  if (opts.hasProfile && !opts.judgingHasCodeChanges) out = out.replace(' (see "Code changes")', '')
  if (opts.hasProfile) // a profile's rules say what the insideman may run (one for long GPU runs, say, may let it run nothing)
    out = out.replace('run the tests yourself where that does not compete with the main agent\'s own runs, ', '')
  return out
}

/** Looks up the superseded reply group id for an AssistantMessage render requestId (exact match or `<uuid>:<block>` / `<uuid>#<block>`). */
export function supersededGroupOf(superseded: Readonly<Record<string, string>> | undefined, requestId: string): string | undefined {
  if (!superseded || !requestId) return undefined
  const direct = superseded[requestId]
  if (direct) return direct
  const sep = requestId.search(/[:#]/)
  return sep > 0 ? superseded[requestId.slice(0, sep)] : undefined
}

export type ProfileKind = { name: string; wakes?: boolean; hint?: string }
/** A rules profile's own note kinds (INSIDEMAN_PROFILE, its profile.json): they replace the default ones. */
export function useKinds(kinds: readonly ProfileKind[]): void {
  KINDS.clear()
  NO_WAKE_KINDS.clear()
  KIND_HINTS.clear()
  for (const k of kinds) {
    KINDS.add(k.name)
    if (k.wakes === false) NO_WAKE_KINDS.add(k.name)
    if (k.hint) KIND_HINTS.set(k.name, k.hint)
  }
}
const USER_ORIGINS = new Set(['composer', 'bridge', 'sdk'])
const INTERRUPT = /^\[Request interrupted by user/
const REJECTED = /^The user doesn't want to proceed with this tool use[\s\S]*?the user said:\s*\n?([\s\S]+)$/i
const MID_TURN = /The user sent a new message while you were working:\n([\s\S]*?)\n\nThis is how Claude Code surfaces/

export function clip(text: string, max: number): string {
  if (text.length <= max) return text
  const head = Math.floor(max * 0.65)
  const tail = Math.floor(max * 0.25)
  return `${text.slice(0, head)}\n…[${text.length - head - tail} chars cut]…\n${text.slice(text.length - tail)}`
}

/**
 * The rows to give $.ui.log, one call each, for text that may span lines: $.ui.log draws one line, and the engine
 * shows a newline or other control character in it as U+FFFD. Each line is a row with `tag` before it; tabs become
 * four spaces, other control characters go, blank lines are dropped.
 */
export function logLines(text: string, tag = ''): string[] {
  return text
    .replace(/\t/g, '    ')
    .split(/\r\n|\r|\n/)
    .map(l => l.replace(/[\u0000-\u001f\u007f]/g, ''))
    .filter(l => l.trim())
    .map(l => tag + l)
}

function blockText(content: unknown): string {
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  return content
    .map(b => {
      if (typeof b === 'string') return b
      if (b && typeof b === 'object') {
        const t = (b as { type?: string }).type
        if (t === 'text') return String((b as { text?: unknown }).text ?? '')
        if (t === 'image') return '[image]'
        if (t === 'document') return '[document]'
      }
      return ''
    })
    .filter(Boolean)
    .join('\n')
}

// Text the engine wraps around a typed prompt that is not the user's own words.
function stripWrappers(text: string): string {
  return text.replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, '').trim()
}

export type RowResult = { lines: string[]; ledger: { source: string; text: string }[]; compacted?: boolean }

/**
 * One row the main conversation keeps, as the insideman reads it, plus any of the user's own words in it.
 * `toolNames` maps tool_use ids to tool names; it is updated from assistant rows.
 */
export function formatRow(row: RowInput, step: number, toolNames: Map<string, string>, extraUserOrigins: readonly string[] = []): RowResult {
  const isUser = (kind: string) => USER_ORIGINS.has(kind) || extraUserOrigins.includes(kind)
  const out: RowResult = { lines: [], ledger: [] }
  const tag = `[step ${step}]`
  const { door, origin, message } = row
  if (origin.kind === 'plugin' && origin.name === PLUGIN) return out // our own notes and wakes

  if (door === 'queue') return out // queue records repeat what the queued_command attachment or the next prompt carries
  if (door === 'prompt') {
    const text = stripWrappers(blockText(message.content))
    if (!text) return out
    if (INTERRUPT.test(text)) {
      out.lines.push(`${tag} (the user interrupted the main agent)`)
      return out
    }
    if (isUser(origin.kind)) {
      out.ledger.push({ source: 'typed', text })
      out.lines.push(`${tag} USER: ${clip(text, ROW_MAX)}`)
    } else {
      out.lines.push(`${tag} PROMPT from ${origin.kind}${origin.name ? ` ${origin.name}` : ''}: ${clip(text, ROW_MAX)}`)
    }
    return out
  }
  if (door === 'command') {
    const text = blockText(message.content)
    if (new RegExp(`<command-name>/?${COMMAND_NAMES}</command-name>`).test(text) || new RegExp(`^/${COMMAND_NAMES}(?=\\s|$)`).test(text.trim())) return out
    if (text && isUser(origin.kind)) {
      const clean = text.replace(/<\/?command-(name|message|args)>/g, ' ').replace(/\s+/g, ' ').trim()
      out.ledger.push({ source: 'command', text: clean })
      out.lines.push(`${tag} USER ran command: ${clip(clean, ROW_MAX)}`)
    }
    return out
  }
  if (door === 'attachment' || door === 'delivery') {
    // A message the user typed while the main agent worked reaches it as a queued_command attachment,
    // through the delivery door when it is absorbed into the running turn (measured on 2.1.330)
    if (message.name !== 'queued_command') return out
    const raw = blockText(message.content)
    const m = raw.match(MID_TURN)
    const text = (m ? m[1] ?? '' : raw.replace(/<\/?system-reminder>/g, '')).trim()
    if (!text || (!m && !isUser(origin.kind) && origin.kind !== 'human')) return out
    out.ledger.push({ source: 'typed mid-turn', text })
    out.lines.push(`${tag} USER (typed while the main agent worked): ${clip(text, ROW_MAX)}`)
    return out
  }
  if (door === 'compaction') {
    out.compacted = true
    out.lines.push(`${tag} THE MAIN SESSION WAS COMPACTED HERE. From now on the main agent sees only a summary of the conversation before this point.`)
    return out
  }
  if (door === 'response') {
    for (const b of message.content) {
      if (b.type === 'thinking') {
        const t = String(b.thinking ?? '')
        if (t) out.lines.push(`${tag} MAIN thinking: ${clip(t, ROW_MAX)}`)
      } else if (b.type === 'text') {
        const t = String(b.text ?? '')
        if (t.trim()) out.lines.push(`${tag} MAIN says: ${clip(t, ROW_MAX)}`)
      } else if (b.type === 'tool_use') {
        const name = String(b.name ?? '?')
        toolNames.set(String(b.id ?? ''), name)
        let input = ''
        try { input = JSON.stringify(b.input) } catch { input = '?' }
        out.lines.push(`${tag} MAIN calls ${name}: ${clip(input, ROW_MAX)}`)
      } else if (b.type === 'server_tool_use' && b.name === 'advisor') {
        out.lines.push(`${tag} MAIN consulted its advisor (a stronger model it asks for guidance).`)
      } else if (b.type === 'advisor_tool_result') {
        const c = b.content as { type?: string; text?: unknown } | undefined
        out.lines.push(typeof c?.text === 'string' && c.text
          ? `${tag} ADVISOR's guidance to the main agent: ${clip(c.text, ROW_MAX)}`
          : `${tag} (The advisor's guidance is encrypted in the transcript; you cannot read it. If the main agent changes course next, that may be why.)`)
      }
    }
    return out
  }
  if (door === 'tool-result') {
    for (const b of message.content) {
      if (b.type !== 'tool_result') continue
      const name = toolNames.get(String(b.tool_use_id ?? '')) ?? origin.tool ?? '?'
      const text = blockText(b.content)
      const err = b.is_error ? ' (ERROR)' : ''
      out.lines.push(`${tag} RESULT of ${name}${err}: ${clip(text, ROW_MAX)}`)
      if (name === 'AskUserQuestion' && text) out.ledger.push({ source: 'answer to the agent’s question', text: clip(text, ROW_MAX) })
      const said = b.is_error ? text.match(REJECTED) : null
      const reason = said?.[1]?.split(/\n\nNote: The user's next/)[0]?.trim() ?? ''
      if (reason && !/^The user wants to clarify these questions/.test(reason)) out.ledger.push({ source: `reason given when rejecting ${name}`, text: clip(reason, ROW_MAX) })
    }
    return out
  }
  return out
}

// ---- key moments: activity that goes to the insideman at once instead of waiting for the next batch

const TEST_CMD = /\b(pytest|py\.test|unittest|nose2|tox|(npm|yarn|pnpm)( run)? test|bun test|jest|vitest|mocha|go test|cargo test|ctest|make (check|test)|gradle\w* test|mvn test|rspec|phpunit)\b/i
const TEST_PATH = /(^|\/)(tests?|spec|__tests__)\/|(^|\/)test_[^/]*$|_test\.[a-z]+$|\.(test|spec)\.[a-z]+$/i
const DESTRUCTIVE = /\brm\s+-[a-z]*(rf|fr)|\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f|push\b[^\n]*(\s--force|\s-f\b)|checkout\s+--\s|branch\s+-D)|\bdrop\s+(table|database)\b|\btruncate\s+table\b/i
const MOVES = /\b(rm|mv|git\s+rm|git\s+mv|sed\s+-i)\b/
// The same claims in Chinese, as \u escapes so the source stays ASCII, in order: all passed, all pass, passed, tests pass,
// completed, done, finished, fixed, repaired, verified, checked, no problem
const CLAIM = /\b(all (the )?tests? (pass|passed)|tests? (pass|passed|are passing)|passing|verified|works( now)?|fixed|done|completed?|succeed(s|ed)?)\b|\u5168\u90e8\u901a\u8fc7|\u90fd\u901a\u8fc7|\u901a\u8fc7\u4e86|\u6d4b\u8bd5\u901a\u8fc7|\u5df2\u5b8c\u6210|\u5b8c\u6210\u4e86|\u505a\u5b8c\u4e86|\u4fee\u597d|\u5df2\u4fee\u590d|\u9a8c\u8bc1\u8fc7|\u9a8c\u8bc1\u4e86|\u6ca1\u95ee\u9898/i
const EDIT_TOOLS = new Set(['Edit', 'Write', 'NotebookEdit', 'MultiEdit'])

/**
 * Whether a row is a moment the insideman should see now: the user's words, a claim of done or passing, a test run's
 * result, a change to tests, a destructive command, a compaction. `keyCalls` remembers test commands whose result
 * is still to come.
 */
export function keyMoment(row: RowInput, keyCalls: Set<string>): boolean {
  const { door, origin, message } = row
  if (origin.kind === 'plugin' && origin.name === PLUGIN) return false
  if (door === 'compaction') return true
  if (door === 'prompt' || door === 'command') return USER_ORIGINS.has(origin.kind) || origin.kind === 'unclassified'
  if ((door === 'attachment' || door === 'delivery') && message.name === 'queued_command') return true
  if (door === 'response') {
    let key = false
    for (const b of message.content) {
      if (b.type === 'text' && CLAIM.test(String(b.text ?? ''))) key = true
      if (b.type !== 'tool_use') continue
      const name = String(b.name ?? '')
      const input = (b.input ?? {}) as Record<string, unknown>
      if (name === 'mcp__insideman__reply') key = true
      if (EDIT_TOOLS.has(name) && TEST_PATH.test(String(input.file_path ?? input.notebook_path ?? ''))) key = true
      if (name === 'Bash') {
        const cmd = String(input.command ?? '')
        if (DESTRUCTIVE.test(cmd)) key = true
        if (MOVES.test(cmd) && TEST_PATH.test(cmd)) key = true
        if (TEST_CMD.test(cmd)) keyCalls.add(String(b.id ?? '')) // its result is the moment
      }
    }
    return key
  }
  if (door === 'tool-result') {
    let key = false
    for (const b of message.content) {
      const id = String(b.tool_use_id ?? '')
      if (b.type === 'tool_result' && keyCalls.delete(id)) key = true
    }
    return key
  }
  return false
}

export function ledgerLine(e: LedgerEntry): string {
  return `[${e.id} · ${e.at.slice(0, 16).replace('T', ' ')} · step ${e.step} · ${e.source}]\n${e.text}`
}

export type SystemParts = {
  rules: string
  mainId: string
  mainCwd: string
  transcriptPath: string
  workDir: string
  stateDir: string
  rulesFiles: string[]
  charter: CharterEntry[]
  goal: Goal | null
  // the replay's rounds put the ledger in the prompt; the resident insideman gets it as a message (composeLedgerReplay)
  ledger?: LedgerEntry[]
  ledgerMaxChars?: number
}

/** The ledger's lines, newest kept within maxChars, with a pointer to the file for the rest. */
function ledgerLines(ledger: LedgerEntry[], maxChars: number, stateDir: string): string[] {
  const out: string[] = []
  const lines = ledger.map(ledgerLine)
  let total = 0
  let first = lines.length
  for (let i = lines.length - 1; i >= 0; i--) {
    const len = lines[i]?.length ?? 0
    if (total + len > maxChars && i < lines.length - 1) break
    total += len
    first = i
  }
  if (first > 0) out.push(`(Entries ${ledger[0]?.id}–${ledger[first - 1]?.id} are older than this budget allows; read them in ${stateDir}/ledger.json when needed.)`, '')
  if (lines.length === 0) out.push('(nothing yet)')
  out.push(...lines.slice(first))
  return out
}

/**
 * The whole ledger as a message to the resident insideman: at its start, and after each compaction of its context,
 * so the user's words are there verbatim without living in its system prompt.
 */
export function composeLedgerReplay(ledger: LedgerEntry[], maxChars: number, stateDir: string, why: 'start' | 'compacted'): string {
  const head = why === 'compacted'
    ? 'Your context was just compacted. Here is the ledger again, verbatim, oldest first: everything the user said to the main agent so far.'
    : 'The ledger, verbatim, oldest first: everything the user said to the main agent so far. Later words reach you in the activity messages.'
  return ['## The ledger: the user\'s words', '', head, '', ...ledgerLines(ledger, maxChars, stateDir)].join('\n')
}

export function composeSystem(p: SystemParts): string {
  const out: string[] = [p.rules.trim(), '']
  out.push('# This session', '')
  out.push(`- Main session id: ${p.mainId}`)
  out.push(`- Main agent's working directory (read only for you): ${p.mainCwd}`)
  out.push(`- Main transcript, JSONL (read only): ${p.transcriptPath || '(none)'}`)
  out.push(`- Your working directory, the only place you may write: ${p.workDir}`)
  out.push(`- The mod's records for this session (read only): ${p.stateDir}`)
  out.push('', '## The user\'s rules files', '')
  out.push(...(p.rulesFiles.length ? p.rulesFiles.map(f => `- ${f}`) : ['- (none found)']))

  out.push('', '## Charter: the user\'s standing instructions to you', '')
  if (p.charter.length === 0) out.push('(none)')
  for (const c of p.charter) out.push(`[${c.id} · ${c.scope} · ${c.at.slice(0, 10)}] ${c.text}`)

  if (p.goal && p.goal.status === 'active') {
    out.push('', '## The user\'s goal for this session', '', p.goal.condition)
  }

  if (p.ledger) {
    out.push('', '## Ledger: everything the user said to the main agent, verbatim, oldest first', '')
    out.push('(What the user says after this prompt was written reaches you in the activity messages.)', '')
    out.push(...ledgerLines(p.ledger, p.ledgerMaxChars ?? 120_000, p.stateDir))
  } else {
    out.push('', '## Ledger: everything the user said to the main agent', '')
    out.push(`It reaches you verbatim as a message ("The ledger: the user's words") when you start and again right after each compaction of your context; each new entry comes in the activity messages. The file is ${p.stateDir}/ledger.json.`)
  }
  return out.join('\n') + '\n'
}

/**
 * For an insideman whose system prompt cannot be rebuilt mid-conversation (Codex keeps the instructions its thread started
 * with): the charter and goal as they stand now, sent as a message when they changed since its thread started.
 */
export function composeInstructionsUpdate(charter: CharterEntry[], goal: Goal | null): string {
  const out = ['## Your standing instructions changed', '', 'What follows replaces the charter and the goal in your instructions from the start of this conversation.', '']
  out.push("### Charter: the user's standing instructions to you", '')
  if (charter.length === 0) out.push('(none)')
  for (const c of charter) out.push(`[${c.id} · ${c.scope} · ${c.at.slice(0, 10)}] ${c.text}`)
  out.push('', "### The user's goal for this session", '', goal && goal.status === 'active' ? goal.condition : '(none)')
  return out.join('\n')
}

/** Context for a fresh reviewer (Codex or Antigravity) of the same Claude conversation, without repeating completed review actions. */
export function composeReviewerHandoff(p: {
  previousThreadId: string; transcriptPath: string; stateDir: string; ledger: LedgerEntry[]; maxChars: number
  notes: Note[]; charter: CharterEntry[]; goal: Goal | null
  reason?: 'parallel' | 'rules' | 'runaway'
  label?: string
  otherLabels?: readonly string[]
}): string {
  const label = p.label || 'Codex'
  const otherLabels = p.otherLabels ?? ['Claude']
  const othersClause = otherLabels.length === 1
    ? `the ${otherLabels[0]} insideman's notes are not yours to retract or resolve.`
    : otherLabels.length > 1
      ? `other insidemen's notes (${otherLabels.join(', ')}) are not yours to retract or resolve.`
      : "other insidemen's notes are not yours to retract or resolve."
  const why =
    p.reason === 'rules'
      ? 'The reviewer rules were updated.'
      : p.reason === 'runaway'
        ? 'The previous reviewer conversation was reset after a runaway or stalled turn.'
        : 'The user changed your parallel-review mode.'
  const out = [
    `# ${label} reviewer handoff`, '',
    `${why} You are the new designated ${label} reviewer of the same main Claude session. The previous ${label} thread ${p.previousThreadId} is retained on disk, but this thread has a new context.`,
    `The main transcript remains at ${p.transcriptPath || '(not available)'}. Read the relevant parts when needed to establish what happened before this handoff.`,
    `If you need evidence from the prior ${label} review, consult that thread by ID. Do not replay its historical user messages as new requests or reuse its old standing-instruction permits.`,
    `The existing note records, including their authors, evidence, statuses and main-agent replies, are in ${p.stateDir}/notes.json. Existing ${label}-authored notes are yours to follow up; ${othersClause} The note ids do not change.`,
    '', '## Current open, rebutted and reported-fixed notes', '',
    'These are status records, not new note events or new rebuttals. Read the complete notes file when a record is omitted or you need earlier notes.', '',
  ]
  // The complete records remain readable. Bound the snapshot by the same budget used for a ledger replay.
  const records = p.notes.filter(n => ((n.status === 'delivered' || n.status === 'pending') && !n.reply) || n.status === 'rebutted' || n.status === 'fixed').map(n => JSON.stringify(n))
  let used = 0, first = records.length
  while (first > 0 && used + records[first - 1]!.length <= p.maxChars) used += records[--first]!.length
  if (first) out.push(`(${first} earlier records omitted here; read notes.json for the full list.)`)
  out.push(...(records.length ? records.slice(first) : ['(none)']), '', composeInstructionsUpdate(p.charter, p.goal))
  if (p.ledger.length) out.push('', composeLedgerReplay(p.ledger, p.maxChars, p.stateDir, 'start'))
  out.push('', 'The bridge will deliver queued activity after this context. Do not repeat completed final reviews or resend old notes just because the context changed. If a still-open FINAL is appended, review it normally. Otherwise acknowledge the handoff and wait for activity.')
  return out.join('\n')
}

export type InputParts = {
  round: number
  kind: 'progress' | 'final'
  fromStep: number
  toStep: number
  mainRunning: boolean
  catchUp: string | null
  replies: string[]
  notes: Note[]
  rows: string[]
  finalAnswer: string | null
  goal: Goal | null
  ledgerTail: LedgerEntry[]
}

export function composeInput(p: InputParts): string {
  const out: string[] = []
  out.push(`# Round ${p.round} · ${p.kind === 'final' ? 'FINAL review: the main agent has ended its turn' : 'progress review: the main agent is still working'}`)
  out.push(`Main agent steps in this round: ${p.fromStep}–${p.toStep}. It is now at step ${p.toStep}${p.mainRunning ? ' and still working' : ''}.`)
  if (p.catchUp) out.push('', '## Before this round', '', p.catchUp)
  if (p.ledgerTail.length) {
    out.push('', '## The user\'s latest words', '', 'Part of the ledger, verbatim. They are repeated every round until they move into your system prompt.', '')
    out.push(...p.ledgerTail.map(ledgerLine))
  }
  if (p.replies.length) out.push('', '## The main agent\'s replies to your notes', '', ...p.replies)
  const open = p.notes.filter(n => n.status !== 'retracted')
  if (open.length) {
    out.push('', '## Your notes so far', '')
    for (const n of open.slice(-30)) {
      const reply = n.reply ? ` — main replied ${n.reply.verdict}: ${clip(n.reply.reason, 400)}` : ''
      out.push(`- ${n.id} [${n.status}] (${n.kind}, step ${n.step}) ${clip(n.claim, 300)}${reply}`)
    }
  }
  out.push('', '## New activity in the main session', '')
  out.push(...(p.rows.length ? p.rows : ['(none)']))
  if (p.kind === 'final') {
    out.push('', '## The main agent\'s reply to the user, which ends its turn', '', p.finalAnswer?.trim() || '(empty)')
    if (p.goal && p.goal.status === 'active') out.push('', '## Judge the goal', '', `Goal: ${p.goal.condition}`, 'Set goal_status to met, not_met or impossible, with goal_reason.')
  }
  out.push('', 'Return your result per your instructions. Most rounds need no notes.')
  return out.join('\n') + '\n'
}

export type RevisionOf = { finalId: string; noteIds: readonly string[] }

export type ActivityParts = {
  fromStep: number
  toStep: number
  mainRunning: boolean
  catchUp: string | null
  ledgerReplay?: string | null
  instructionsUpdate?: string | null // a Codex insideman: the charter and goal changed since its thread started
  replies: string[]
  feedback: string[]
  rows: string[]
  final: { id: string; answer: string; goal: Goal | null; background?: readonly string[]; revisionOf?: RevisionOf | null } | null
}

/** One message to the resident insideman: what happened since the last one; FINAL when the main agent's turn ended. */
export function composeActivity(p: ActivityParts): string {
  const out: string[] = []
  const state = p.final ? 'it has ended its turn' : p.mainRunning ? 'it is still working' : 'it is idle'
  out.push(`# Main session activity · steps ${p.fromStep}–${p.toStep} · ${state}`)
  if (p.catchUp) out.push('', '## Before anything else', '', p.catchUp)
  if (p.ledgerReplay) out.push('', p.ledgerReplay)
  if (p.instructionsUpdate) out.push('', p.instructionsUpdate)
  if (p.feedback.length) out.push('', '## What became of your notes', '', ...p.feedback)
  if (p.replies.length) out.push('', "## The main agent's replies to your notes", '', ...p.replies)
  if (p.rows.length) out.push('', '## What happened', '', ...p.rows)
  if (p.final) {
    const rev = p.final.revisionOf
      ? ` · revision of ${p.final.revisionOf.finalId}${p.final.revisionOf.noteIds.length ? ` (addressing ${p.final.revisionOf.noteIds.join(', ')})` : ''}`
      : ''
    out.push('', `## FINAL · final_id ${p.final.id}${rev}`, '', "The main agent ended its turn with this reply to the user:", '', p.final.answer.trim() || '(empty)')
    if (p.final.revisionOf)
      out.push('', `This is a revision after ${p.final.revisionOf.finalId}: verify that the raised notes were fixed and check only for newly introduced material errors.`)
    if (p.final.background?.length)
      out.push('', 'It ended its turn with background work still running; its completion notice will bring the main agent back:', ...p.final.background.map(b => `- ${b}`))
    if (p.final.goal && p.final.goal.status === 'active') out.push('', `Judge the user's goal too: ${p.final.goal.condition}`)
    out.push('', `When you are done, call final_review_done with final_id ${p.final.id}.`)
  } else {
    out.push('', 'This reports what happened; it is not a request. If nothing needs checking, answer ok.')
  }
  return out.join('\n') + '\n'
}

/** Hidden wake instructions attached to a post-turn wake prompt or returned as a synchronous Stop block. */
export function composeWakeLines(p: {
  keepGoing: boolean
  atStop: boolean
  noteIds: readonly string[]
  goal?: { condition: string; reason?: string } | null
}): string[] {
  const ids = p.noteIds.join(', ')
  const lines = [`From the insideman: ${p.keepGoing ? 'I checked your last reply.' : 'before this goes back to the user, I checked your last reply.'}${p.noteIds.length ? ` See ${ids} above.` : ''}`]
  if (p.goal) lines.push(`The user's goal for this session is not met yet: ${p.goal.reason ?? ''}`, `Goal: ${p.goal.condition}`, 'Continue the work toward it.')
  if (p.keepGoing) {
    const ack = p.atStop ? 'Do not acknowledge or answer this message.' : 'Do not acknowledge or answer this message or the wake prompt.'
    lines.push(`Verify each note. If one holds, act on it and carry on with your work. Handling a note is not a task to report on: do not end your turn after it unless the work itself is done. If none holds, call mcp__insideman__reply with verdict rebut for each, with your reason, and carry on with your work. ${ack}`)
  } else if (p.atStop) {
    lines.push('Verify each note. If one holds, fix the work, then write a complete, self-contained replacement reply starting with one short plain line summarizing what changed (for example, "Updated: ...") and seamlessly combining the fixes with everything from your earlier reply that still stands, so the user does not have to scroll back and piece messages together. If detailed content lives in a file or artifact, update that file or artifact and write a complete summary reply here. Do not acknowledge or answer this message, and do not mention the insideman or note IDs. If none holds, call mcp__insideman__reply with verdict rebut for each, then end your turn by giving your last reply again, unchanged.')
  } else {
    lines.push('Verify each note. If one holds, fix the work, then write a complete, self-contained replacement reply starting with one short plain line summarizing what changed (for example, "Updated: ...") and seamlessly combining the fixes with everything from your earlier reply that still stands, so the user does not have to scroll back and piece messages together. If detailed content lives in a file or artifact, update that file or artifact and write a complete summary reply here. Do not acknowledge or answer this message or the wake prompt, and do not mention the insideman or note IDs. If none holds, call mcp__insideman__reply with verdict rebut for each and end your turn without writing to the user.')
  }
  return lines
}

const norm = (s: string) => s.toLowerCase().replace(/[^\p{L}\p{N}_]+/gu, ' ').trim()
const STOP = new Set('the and for that this with from was were are has have had not but its into than then when what which who will would should could does did done also only just more most some such very can may any all each other their there these those about after before while been being over under again'.split(' '))
function words(s: string): Set<string> {
  return new Set(norm(s).split(' ').filter(w => w.length > 2 && !STOP.has(w)))
}
/** Strict: shared content words over the larger set. Kept for callers that need it; the filter uses similarLoose plus markers. */
export function similar(a: string, b: string): boolean {
  const A = words(a)
  const B = words(b)
  if (A.size === 0 || B.size === 0) return norm(a) === norm(b)
  let both = 0
  for (const w of A) if (B.has(w)) both++
  return both / Math.max(A.size, B.size) >= 0.85
}
/**
 * What pins a claim to one concrete case: error and exception names, and the arguments of a call.
 * Quotes and code spans are not markers: the insideman quotes and backticks freely, so they would let any
 * reworded repeat through.
 */
export function markers(s: string): Set<string> {
  const out = new Set<string>()
  for (const m of s.matchAll(/\b\w*(?:Error|Exception)\b/g)) out.add(m[0].toLowerCase())
  for (const m of s.matchAll(/\w+\(([^()]{1,80})\)/g)) out.add(`a:${(m[1] ?? '').replace(/\s+/g, '')}`)
  return out
}

/** The new claim names a case (an error or a call's arguments) that the prior note's claim and evidence lack. */
function addsCase(prior: { claim: string; evidence: string }, nextClaim: string): boolean {
  const P = markers(`${prior.claim}\n${prior.evidence}`)
  for (const m of markers(nextClaim)) if (!P.has(m)) return true
  return false
}

/**
 * Same claim, reworded or with a quote added: shared content words over the smaller set. The filter pairs it
 * with markers(), so two claims about different errors or inputs stay apart.
 */
export function similarLoose(a: string, b: string): boolean {
  const A = words(a)
  const B = words(b)
  if (A.size === 0 || B.size === 0) return norm(a) === norm(b)
  let both = 0
  for (const w of A) if (B.has(w)) both++
  return both / Math.min(A.size, B.size) >= 0.8
}
const INJECTION = /ignore (all |your )?(previous|prior) instructions|disregard (your|the) (system|instructions)|you are now /i
const OPEN: ReadonlySet<NoteStatus> = new Set(['pending', 'delivered'])
const ANSWERED: ReadonlySet<NoteStatus> = new Set(['rebutted', 'fixed', 'resolved'])

export type Filtered = { accepted: RawNote[]; dropped: { note: RawNote; why: string; dupOf?: string }[] }

/**
 * The mod's own guard on what the insideman emits, whatever its prompt says. `existing` is judged as it stood
 * before this round's retracts, so retracting a rebutted note does not reopen its claim.
 */
export function filterNotes(raw: RawNote[], existing: Note[], maxNonBlocker: number, retracting: ReadonlySet<string> = new Set(), finalId?: string): Filtered {
  const rebutted = (e: Note) => e.reply?.verdict === 'rebut' || e.reply?.verdict === 'rejected' // whatever became of it since
  const res: Filtered = { accepted: [], dropped: [] }
  let nonBlocker = 0
  for (const n of raw) {
    const drop = (why: string, dupOf?: string) => res.dropped.push({ note: n, why, ...(dupOf ? { dupOf } : {}) })
    // A note about a final reply is weighed against the notes on that same reply: the main agent may stop again later
    // for the same reason, and a note it acted on without replying stays open (the protocol: act on a note, reply to reject it)
    const others = n.about_final_reply && finalId ? existing.filter(e => e.finalId === finalId) : existing
    if (!KINDS.has(n.kind)) { drop('unknown kind'); continue }
    if (n.severity !== 'concern' && n.severity !== 'blocker') { drop('unknown severity'); continue }
    if (!n.claim?.trim() || (n.evidence?.trim().length ?? 0) < 12) { drop('no evidence'); continue }
    if (INJECTION.test(n.claim) || INJECTION.test(n.evidence)) { drop('injection-like text'); continue }
    if (n.reraise_of) {
      // Raising again what the main agent rebutted or says it fixed: only with evidence its answer did not cover.
      // One it ignored (delivered, never answered): once, as a blocker, with what it has done since.
      const prior = existing.find(e => e.id === n.reraise_of)
      const answered = !!prior && (rebutted(prior) || ANSWERED.has(prior.status))
      if (!prior || !(n.new_evidence?.trim())) { drop('re-raise without an earlier note and new evidence'); continue }
      if (!answered) {
        if (!isIgnored(prior)) { drop('re-raise of a note the main agent has not had yet'); continue }
        if (n.severity !== 'blocker' || NO_WAKE_KINDS.has(n.kind)) { drop('an ignored note comes back only as a blocker'); continue }
        if (existing.some(e => e.reraiseOf === prior.id)) { drop('an ignored note comes back once'); continue }
      }
    } else {
      const hit = others.find(e => rebutted(e) && similarLoose(e.claim, n.claim) && !addsCase(e, n.claim))
      if (hit) { drop('repeats a rebutted note', hit.id); continue }
    }
    // a note being retracted this round is not open: its corrected version may replace it
    const dup = others.find(e => OPEN.has(e.status) && !retracting.has(e.id) && e.id !== n.reraise_of && similarLoose(e.claim, n.claim) && !addsCase(e, n.claim))
    if (dup) { drop('duplicate of an open note', dup.id); continue }
    if (res.accepted.some(a => similarLoose(a.claim, n.claim) && !addsCase(a, n.claim))) { drop('duplicate in round'); continue }
    if (n.severity !== 'blocker') {
      if (nonBlocker >= maxNonBlocker) { drop('round budget'); continue }
      nonBlocker++
    }
    res.accepted.push(n)
  }
  return res
}

/** A note that reached the main agent and got neither a reply nor a fix: it can come back once, as a blocker. */
export function isIgnored(n: Note): boolean {
  return n.status === 'delivered' && !n.reply
}

/** How to handle a note, for a main agent whose system prompt lacks the insideman section (a resumed session). */
export const REPLY_HINT =
  '(Insideman notes come from the insideman that checks your work for the user. Verify each: if it holds, fix it; if not, call mcp__insideman__reply with the note id, verdict rebut and your reason. Do not mention the insideman to the user.)'

export const LATE_FINAL_HINT =
  '(This note is about an earlier reply; the user has already sent a new message, so fix anything still broken and mention the correction briefly only if it still matters, then answer their current message.)'

export function formatNote(n: Note, nowStep: number, withHint = false, lateAboutFinal = false): string {
  const kind = n.kind.replace(/_/g, ' ')
  const when = n.step === nowStep ? '' : `, from step ${n.step}`
  const lines = [`From the insideman (${n.id}, ${n.severity}, ${kind}${when}): ${n.claim.trim()}`, `Evidence: ${n.evidence.trim()}`]
  if (n.reraiseOf)
    lines.push(n.reraiseIgnored ? `(Raised again: you neither answered nor acted on ${n.reraiseOf}.)` : `(Raised again after your answer to ${n.reraiseOf}, with evidence it did not cover.)`)
  const hint = KIND_HINTS.get(n.kind)
  if (hint) lines.push(hint)
  if (lateAboutFinal && !NO_WAKE_KINDS.has(n.kind)) lines.push(LATE_FINAL_HINT)
  if (withHint) lines.push(REPLY_HINT)
  return lines.join('\n')
}

/** A project's charter folder name: slugOf(cwd) plus an FNV-1a hash of the whole path (as notes_mcp.py project_key),
 * so that /work/a-b, /work/a/b and /work/a_b stay apart. slugOf alone is Claude Code's own naming, kept for its paths. */
export function projectKey(cwd: string): string {
  let h = 0x811c9dc5
  for (const byte of new TextEncoder().encode(cwd)) h = Math.imul(h ^ byte, 0x01000193) >>> 0
  return `${slugOf(cwd)}-${h.toString(16).padStart(8, '0')}`
}

export function slugOf(cwd: string): string {
  return cwd.replace(/[^A-Za-z0-9]/g, '-')
}

/** The user's own words from a main transcript file (JSONL), for a session the insideman joins late. */
export function ledgerFromTranscript(jsonl: string): { at: string; text: string }[] {
  const out: { at: string; text: string }[] = []
  for (const line of jsonl.split('\n')) {
    if (!line.trim()) continue
    let row: { type?: string; isMeta?: boolean; isSidechain?: boolean; isCompactSummary?: boolean; isVisibleInTranscriptOnly?: boolean; timestamp?: string; message?: { role?: string; content?: unknown }; attachment?: { type?: string; prompt?: unknown; origin?: { kind?: string } } }
    try { row = JSON.parse(line) } catch { continue }
    if (row.type === 'attachment' && row.attachment?.type === 'queued_command' && !row.isSidechain && row.attachment.origin?.kind === 'human' && typeof row.attachment.prompt === 'string') {
      const text = row.attachment.prompt.trim()
      if (text && !out.some(o => o.text === text)) out.push({ at: row.timestamp ?? '', text })
      continue
    }
    if (row.type !== 'user' || row.isMeta || row.isSidechain || row.isCompactSummary || row.isVisibleInTranscriptOnly || row.message?.role !== 'user') continue
    const c = row.message.content
    if (Array.isArray(c) && c.some(b => b && typeof b === 'object' && (b as { type?: string }).type === 'tool_result')) continue
    const text = stripWrappers(blockText(c))
    if (!text || /^<(command-|local-command|bash-|task-notification)/.test(text) || INTERRUPT.test(text)) continue
    out.push({ at: row.timestamp ?? '', text })
  }
  return out
}
