import { describe, expect, mock, test } from 'claude-code/testing'
import type { Engine, MockSession } from 'claude-code/testing'
import type { On, RenderSurface } from 'claude-code'

const SURFACES: readonly RenderSurface[] = ['terminal', 'desktop', 'vscode', 'mobile']

type Harness = {
  files: Map<string, string>
  session: MockSession
  submittedPrompts: { text: string; context?: readonly string[]; appendCountAtSubmit: number }[]
  dropNextPrompt: { reason: string | null }
  spawnCount: () => number
  spawnedArgvs: string[][]
  spawnedEnvs: Record<string, string | undefined>[]
  settle: () => Promise<void>
  endSession: () => Promise<void>
}

async function bootPlugin(
  $: Engine,
  on: On,
  extraEnv: Record<string, string> = {},
  seedFiles: Record<string, string> = {},
  readyOverride?: Record<string, unknown>,
): Promise<Harness> {
  const files = new Map<string, string>(Object.entries(seedFiles))
  const submittedPrompts: { text: string; context?: readonly string[]; appendCountAtSubmit: number }[] = []
  const dropNextPrompt: { reason: string | null } = { reason: null }
  const spawnedArgvs: string[][] = []
  const spawnedEnvs: Record<string, string | undefined>[] = []
  let spawnCount = 0
  const clock = mock.clock(on)
  mock.env(on, { HOME: '/home/test', PATH: '/usr/bin:/bin', ...extraEnv })
  const session = mock.session(on)

  on('session.start', async (_$, e) => ({ cwd: e.cwd }))
  on('session.end', async () => ({ sessionId: 'sess-ui-test' }))
  on('turn.start', async (_$, e) => ({ turnId: e.turnId }))
  on('turn.complete', async (_$, e) => ({ text: e.answer }))
  on('prompt.compose', async () => ({ sections: [] }))
  on('settings.read', async () => ({ value: {} }))
  on('command.list', async () => ({ value: [] }))
  on('command.register', async (_$, e) => ({ value: { command: e.name } }))
  on('tool.register', async (_$, e) => ({ value: { tool: e.name } }))
  on('agent.list', async () => ({ value: [] }))
  on('session.id', async () => ({ value: 'sess-ui-test' }))
  on('session.cwd', async () => ({ value: '/work/demo' }))
  on('session.info', async () => ({ value: { transcriptPath: '/tmp/main.jsonl' } }))
  on('ui.log', async () => ({ value: undefined }))
  on('ui.status', async () => ({ value: undefined }))
  on('fs.ancestors', async () => ({ value: [] }))
  on('fs.exists', async (_$, e) => ({ value: files.has(e.path) }))
  on('fs.list', async (_$, e) => {
    // Only report inbox files when asked outside bridge shutdown (we consume inbox messages as the mock bridge handles them)
    if (e.path.endsWith('/inbox')) return { value: [] }
    const prefix = e.path.endsWith('/') ? e.path : `${e.path}/`
    const names = new Set<string>()
    for (const key of files.keys()) {
      if (!key.startsWith(prefix)) continue
      const rest = key.slice(prefix.length)
      const first = rest.split('/')[0]
      if (first) names.add(first)
    }
    return { value: [...names].map(name => ({ name, kind: 'file' as const, size: 0, mtimeMs: 0, isLink: false })) }
  })
  on('fs.write', async (_$, e) => {
    files.set(e.path, e.text)
    return { value: undefined }
  })
  on('fs.remove', async (_$, e) => {
    files.delete(e.path)
    return { value: undefined }
  })
  on('fs.read', async (_$, e) => {
    if (files.has(e.path)) return { value: files.get(e.path)! }
    if (e.path.endsWith('insideman-system.md')) {
      return {
        value: '# Rules\nFirst write down every problem you suspect: in a file in your working directory, with Bash (the Write and Edit tools cannot write there), or, without Bash, in your own reply text (weaker: a compaction of your context may drop it).\nYou may write only inside your own working directory (your cwd), with Bash, for your own notes and research.\nWithout git or without Bash, read the changed files.\n',
      }
    }
    if (e.path.endsWith('io-resident.md')) {
      return {
        value: 'They come at once at key moments (test) and otherwise in batches about every 30 seconds.\n`send_note`: one verified problem per call.\n',
      }
    }
    if (e.path.endsWith('main-protocol.md')) {
      return {
        value: 'The user has an insideman: a second Claude session that watches this session for the user and checks your work.\n',
      }
    }
    return { value: '' }
  })
  on('process.run', async (_$, e) => {
    const joined = e.argv.join(' ')
    if (joined.includes('echo $PPID')) return { value: { exitCode: 0, stdout: '4242\n', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
    if (joined.includes('getent passwd')) return { value: { exitCode: 0, stdout: '/home/test\n/bin/bash\n', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
    return { value: { exitCode: 0, stdout: '', stderr: '', isStdoutTruncated: false, isStderrTruncated: false } }
  })
  on('process.spawn', async function* (_$, e) {
    spawnCount++
    spawnedArgvs.push([...e.argv])
    spawnedEnvs.push({ ...(e.env ?? {}) })
    const backend = e.argv[e.argv.length - 1] === 'agy' ? 'agy' : 'codex'
    yield { stream: 'stdout' as const, text: JSON.stringify({ event: 'ready', session_id: `${backend}-t1`, new: true, ...(readyOverride ?? {}) }) + '\n' }
    if (spawnCount === 1) {
      // Wait for F1 to be opened (turn.complete -> flush -> openFinal runs right after ensureBridge returns)
      await clock.sleep(10)
      yield {
        stream: 'stdout' as const,
        text: JSON.stringify({
          event: 'tool',
          name: 'send_note',
          input: {
            kind: 'silent_override',
            severity: 'concern',
            claim: 'The script silently dropped the --exclude flag without reporting it.',
            evidence: 'git diff scripts/run.sh:12 removes --exclude from sbatch invocation.',
            about_final_reply: true,
            final_id: 'F1',
          },
        }) + '\n',
      }
      yield {
        stream: 'stdout' as const,
        text: JSON.stringify({
          event: 'tool',
          name: 'final_review_done',
          input: { final_id: 'F1', goal_status: 'none' },
        }) + '\n',
      }
    }
    yield { stream: 'stdout' as const, text: JSON.stringify({ event: 'paused' }) + '\n' }
    return { value: { code: 0, signal: null } }
  })
  on('prompt.submit', async (_$, e) => {
    if (dropNextPrompt.reason) {
      const reason = dropNextPrompt.reason
      dropNextPrompt.reason = null
      return { drop: reason }
    }
    submittedPrompts.push({ text: e.text, context: e.context, appendCountAtSubmit: session.appended().length })
    return { text: e.text, ...(e.context ? { context: e.context } : {}) }
  })

  await $.session.start({ isInteractive: true, cwd: '/work/demo', surface: 'terminal' })
  await clock.settle()

  return {
    files,
    session,
    submittedPrompts,
    dropNextPrompt,
    spawnCount: () => spawnCount,
    spawnedArgvs,
    spawnedEnvs,
    settle: async () => {
      await clock.advance(20)
      await clock.settle()
    },
    endSession: async () => {
      await $.session.end({ reason: 'other', sessionId: 'sess-ui-test', resume: { id: 'sess-ui-test' } })
      await clock.settle()
    },
  }
}

async function runFirstTurnAndWake($: Engine, h: Harness, msgUuid: string, extraBlockUuid?: string): Promise<void> {
  await $.turn.start({ turnId: 't1', text: 'Summarize the changes.' })
  await $.session.append({
    door: 'prompt',
    origin: { kind: 'composer' },
    uuid: 'u-row-1',
    message: { type: 'user', role: 'user', content: [{ type: 'text', text: 'Summarize the changes.' }] },
  })
  // Tool call narration before tool result must NOT be marked as the final reply
  await $.session.append({
    door: 'response',
    origin: { kind: 'model', model: 'claude' },
    uuid: 'narr-1',
    message: { type: 'assistant', role: 'assistant', content: [{ type: 'text', text: 'Checking files...' }, { type: 'tool_use', id: 'tu1', name: 'Read', input: { file_path: 'a.py' } }] },
  })
  await $.session.append({
    door: 'tool-result',
    origin: { kind: 'tool', tool: 'Read' },
    uuid: 'tr-1',
    message: { type: 'user', role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tu1', content: 'ok' }] },
  })
  // Final reply row(s)
  await $.session.append({
    door: 'response',
    origin: { kind: 'model', model: 'claude' },
    uuid: msgUuid,
    message: { type: 'assistant', role: 'assistant', content: [{ type: 'text', text: 'Earlier flawed reply.' }] },
  })
  if (extraBlockUuid) {
    await $.session.append({
      door: 'response',
      origin: { kind: 'model', model: 'claude' },
      uuid: extraBlockUuid,
      message: { type: 'assistant', role: 'assistant', content: [{ type: 'text', text: 'Second paragraph of earlier reply.' }] },
    })
  }
  await $.turn.complete({ turnId: 't1', reason: 'answer', answer: 'Earlier flawed reply.', durationMs: 100, isAborted: false })
  await h.settle()
}

describe('Layer 2 UI polish and revision lifecycle hooks', () => {
  test('UserMessage hides unexpanded insideman wake prompts and reveals them on ctrl+o across all surfaces', async ($, on) => {
    const h = await bootPlugin($, on)
    try {
      for (const surface of SURFACES) {
        const hidden = await $.ui.mount({
          plugin: 'insideman',
          surface,
          component: 'UserMessage',
          requestId: 'wake-1',
          props: {
            text: 'From the insideman: check c1.',
            origin: { kind: 'plugin', name: 'insideman' },
            isExpanded: false,
          },
        })
        expect(await hidden.keepsBeneath()).toBe(false)
        expect(await hidden.drawn()).toMatchObject({ type: 'Box' })
        await hidden.unmount()

        const expanded = await $.ui.mount({
          plugin: 'insideman',
          surface,
          component: 'UserMessage',
          requestId: 'wake-2',
          props: {
            text: 'From the insideman: check c1.',
            origin: { kind: 'plugin', name: 'insideman' },
            isExpanded: true,
          },
        })
        expect(await expanded.keepsBeneath()).toBe(true)
        await expanded.unmount()

        const normalUser = await $.ui.mount({
          plugin: 'insideman',
          surface,
          component: 'UserMessage',
          requestId: 'user-1',
          props: {
            text: 'Fix the bug.',
            origin: { kind: 'composer' },
            isExpanded: false,
          },
        })
        expect(await normalUser.keepsBeneath()).toBe(true)
        await normalUser.unmount()
      }
    } finally {
      await h.endSession()
    }
  })

  test('INSIDEMAN_UI_POLISH=0 disables UserMessage hiding', async ($, on) => {
    const h = await bootPlugin($, on, { INSIDEMAN_UI_POLISH: '0' })
    try {
      const ui = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'UserMessage',
        requestId: 'wake-off',
        props: {
          text: 'From the insideman: check c1.',
          origin: { kind: 'plugin', name: 'insideman' },
          isExpanded: false,
        },
      })
      expect(await ui.keepsBeneath()).toBe(true)
      await ui.unmount()
    } finally {
      await h.endSession()
    }
  })

  test('post-turn wake replacement folds superseded AssistantMessage with click-to-toggle and tags F2 as revision of F1', async ($, on) => {
    const h = await bootPlugin($, on)
    try {
      const firstUuid = '11111111-2222-3333-4444-555555555555'
      const secondUuid = '22222222-2222-3333-4444-555555555555'
      const replacementUuid = '99999999-2222-3333-4444-555555555555'

      await runFirstTurnAndWake($, h, firstUuid, secondUuid)
      expect(h.submittedPrompts).toHaveLength(1)
      expect(h.submittedPrompts[0]?.text).toBe('From the insideman: check c1.')
      // Verify the wake instruction was delivered ONCE via hidden $.session.append right before $.prompt.submit
      const appendedBeforeSubmit = h.session.appended().slice(0, h.submittedPrompts[0]!.appendCountAtSubmit)
      const wakeNotes = appendedBeforeSubmit.filter(row => {
        if (row.door !== 'note') return false
        const text = row.message.content.map(b => ('text' in b ? String(b.text) : '')).join('\n')
        return text.includes('complete, self-contained replacement reply') && text.includes('Updated: ...')
      })
      expect(wakeNotes).toHaveLength(1)
      // Simulate a host dispatching prompt.submit for insideman's queued wake prompt: must NOT drop or double-inject context
      const wakeDispatched = await $.prompt.submit({
        text: h.submittedPrompts[0]!.text,
        origin: { kind: 'plugin', name: 'insideman' },
        wait: false,
      })
      expect('drop' in wakeDispatched && wakeDispatched.drop).toBeFalsy()
      expect(wakeDispatched.context).toBeUndefined()

      // Before the wake turn finishes, the earlier reply must NOT be folded yet
      const preFold = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'AssistantMessage',
        requestId: firstUuid,
        props: { text: 'Earlier flawed reply.', isFirstOfReply: true },
      })
      expect(await preFold.keepsBeneath()).toBe(true)
      await preFold.unmount()

      // Wake turn executes and writes a complete self-contained replacement reply
      await $.turn.start({ turnId: 't2', text: 'From the insideman: check c1.' })
      await $.session.append({
        door: 'response',
        origin: { kind: 'model', model: 'claude' },
        uuid: replacementUuid,
        message: { type: 'assistant', role: 'assistant', content: [{ type: 'text', text: 'Updated: restored --exclude.\n\nComplete summary.' }] },
      })
      await $.turn.complete({ turnId: 't2', reason: 'answer', answer: 'Updated: restored --exclude.\n\nComplete summary.', durationMs: 80, isAborted: false })
      await h.settle()

      // Verify F2 inbox message carries revision of F1 (addressing c1) and rules.json was written
      const inboxPayloads = [...h.files.entries()]
        .filter(([k]) => k.includes('/state/codex/inbox/') && k.endsWith('.json'))
        .map(([, v]) => JSON.parse(v) as { text?: string; finalId?: string })
      const f2Msg = inboxPayloads.find(m => m.finalId === 'F2')
      expect(f2Msg?.text).toContain('## FINAL · final_id F2 · revision of F1 (addressing c1)')
      const rulesFile = [...h.files.entries()].find(([k]) => k.endsWith('/state/codex/rules.json'))
      expect(rulesFile).toBeDefined()
      expect(JSON.parse(rulesFile![1]).rulesHash).toMatch(/^[a-f0-9]{16}$/)

      // Verify Layer 2 folding & click-to-toggle across all 4 surfaces
      for (const surface of SURFACES) {
        for (const untouched of ['narr-1', replacementUuid]) {
          const ui = await $.ui.mount({
            plugin: 'insideman',
            surface,
            component: 'AssistantMessage',
            requestId: untouched,
            props: { text: 'Kept visible.', isFirstOfReply: true },
          })
          expect(await ui.keepsBeneath()).toBe(true)
          await ui.unmount()
        }

        const folded = await $.ui.mount({
          plugin: 'insideman',
          surface,
          component: 'AssistantMessage',
          requestId: firstUuid,
          props: { text: 'Earlier flawed reply.', isFirstOfReply: true },
        })
        const secondBlock = await $.ui.mount({
          plugin: 'insideman',
          surface,
          component: 'AssistantMessage',
          requestId: secondUuid,
          props: { text: 'Second paragraph of earlier reply.', isFirstOfReply: false },
        })

        expect(await folded.keepsBeneath()).toBe(false)
        const expandBtn = await folded.find({ type: 'Button', key: `insideman:fold:${firstUuid}` })
        expect(expandBtn?.text).toContain('Earlier reply replaced below (click to expand)')
        expect(await secondBlock.keepsBeneath()).toBe(false)
        expect(await secondBlock.find({ type: 'Button' })).toBeUndefined()

        // Press to expand
        await folded.press({ key: `insideman:fold:${firstUuid}` })
        expect(await folded.keepsBeneath()).toBe(true)
        const collapseBtn = await folded.find({ type: 'Button', key: `insideman:fold:${firstUuid}` })
        expect(collapseBtn?.text).toContain('Collapse earlier reply')
        expect(await secondBlock.keepsBeneath()).toBe(true)

        // Press to collapse again
        await folded.press({ key: `insideman:fold:${firstUuid}` })
        expect(await folded.keepsBeneath()).toBe(false)
        expect(await secondBlock.keepsBeneath()).toBe(false)

        await secondBlock.unmount()
        await folded.unmount()
      }
    } finally {
      await h.endSession()
    }
  })

  test('silent rebuttal does not fold the earlier reply', async ($, on) => {
    const h = await bootPlugin($, on)
    try {
      const msgUuid = '33333333-2222-3333-4444-555555555555'
      await runFirstTurnAndWake($, h, msgUuid)

      await $.turn.start({ turnId: 't2', text: 'From the insideman: check c1.' })
      await $.tool.call({ tool: 'mcp__insideman__reply', note_id: 'c1', verdict: 'rebut', reason: '--exclude is forwarded on line 19.' })
      await $.turn.complete({ turnId: 't2', reason: 'answer', answer: '', durationMs: 50, isAborted: false })
      await h.settle()

      const ui = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'AssistantMessage',
        requestId: msgUuid,
        props: { text: 'Earlier reply stands.', isFirstOfReply: true },
      })
      expect(await ui.keepsBeneath()).toBe(true)
      await ui.unmount()
    } finally {
      await h.endSession()
    }
  })

  test('aborted wake does not fold the earlier reply', async ($, on) => {
    const h = await bootPlugin($, on)
    try {
      const msgUuid = '55555555-2222-3333-4444-555555555555'
      await runFirstTurnAndWake($, h, msgUuid)

      await $.turn.start({ turnId: 't2', text: 'From the insideman: check c1.' })
      await $.turn.complete({ turnId: 't2', reason: 'aborted', answer: 'Partial aborted text', durationMs: 25, isAborted: true })
      await h.settle()

      const ui = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'AssistantMessage',
        requestId: msgUuid,
        props: { text: 'Earlier reply stands.', isFirstOfReply: true },
      })
      expect(await ui.keepsBeneath()).toBe(true)
      await ui.unmount()
    } finally {
      await h.endSession()
    }
  })

  test('INSIDEMAN_FOLD_SUPERSEDED=0 keeps earlier reply unfolded while still hiding wake UserMessage', async ($, on) => {
    const h = await bootPlugin($, on, { INSIDEMAN_FOLD_SUPERSEDED: '0' })
    try {
      const msgUuid = '44444444-2222-3333-4444-555555555555'
      await runFirstTurnAndWake($, h, msgUuid)

      await $.turn.start({ turnId: 't2', text: 'From the insideman: check c1.' })
      await $.turn.complete({ turnId: 't2', reason: 'answer', answer: 'Updated: fixed.', durationMs: 50, isAborted: false })
      await h.settle()

      const assistant = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'AssistantMessage',
        requestId: msgUuid,
        props: { text: 'Earlier reply.', isFirstOfReply: true },
      })
      expect(await assistant.keepsBeneath()).toBe(true)
      await assistant.unmount()

      const wake = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'UserMessage',
        requestId: 'wake-hidden',
        props: {
          text: 'From the insideman: check c1.',
          origin: { kind: 'plugin', name: 'insideman' },
          isExpanded: false,
        },
      })
      expect(await wake.keepsBeneath()).toBe(false)
      await wake.unmount()
    } finally {
      await h.endSession()
    }
  })

  test('INSIDEMAN_KEEP_GOING=1 wake does not fold the earlier reply', async ($, on) => {
    const h = await bootPlugin($, on, { INSIDEMAN_KEEP_GOING: '1' })
    try {
      const msgUuid = '66666666-2222-3333-4444-555555555555'
      await runFirstTurnAndWake($, h, msgUuid)

      await $.turn.start({ turnId: 't2', text: 'From the insideman: check c1.' })
      await $.turn.complete({ turnId: 't2', reason: 'answer', answer: 'Continued work.', durationMs: 50, isAborted: false })
      await h.settle()

      const assistant = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'AssistantMessage',
        requestId: msgUuid,
        props: { text: 'Earlier reply.', isFirstOfReply: true },
      })
      expect(await assistant.keepsBeneath()).toBe(true)
      await assistant.unmount()
    } finally {
      await h.endSession()
    }
  })

  test('exact row match renders fold toggle even when isFirstOfReply is false while sub-blocks deduplicate', async ($, on) => {
    const h = await bootPlugin($, on)
    try {
      const postToolUuid = 'aaaaaaaa-2222-3333-4444-555555555555'
      await runFirstTurnAndWake($, h, postToolUuid)

      await $.turn.start({ turnId: 't2', text: 'From the insideman: check c1.' })
      await $.turn.complete({ turnId: 't2', reason: 'answer', answer: 'Updated: fixed.\n\nFull replacement.', durationMs: 50, isAborted: false })
      await h.settle()

      for (const surface of SURFACES) {
        const primary = await $.ui.mount({
          plugin: 'insideman',
          surface,
          component: 'AssistantMessage',
          requestId: postToolUuid,
          props: { text: 'Post-tool superseded reply.', isFirstOfReply: false },
        })
        expect(await primary.keepsBeneath()).toBe(false)
        const expandBtn = await primary.find({ type: 'Button', key: `insideman:fold:${postToolUuid}` })
        expect(expandBtn?.text).toContain('Earlier reply replaced below (click to expand)')

        const subBlock0 = await $.ui.mount({
          plugin: 'insideman',
          surface,
          component: 'AssistantMessage',
          requestId: `${postToolUuid}:0`,
          props: { text: 'Block 0.', isFirstOfReply: false },
        })
        expect(await subBlock0.find({ type: 'Button', key: `insideman:fold:${postToolUuid}` })).toBeDefined()

        const subBlock1 = await $.ui.mount({
          plugin: 'insideman',
          surface,
          component: 'AssistantMessage',
          requestId: `${postToolUuid}:1`,
          props: { text: 'Block 1.', isFirstOfReply: false },
        })
        expect(await subBlock1.keepsBeneath()).toBe(false)
        expect(await subBlock1.find({ type: 'Button' })).toBeUndefined()

        await primary.press({ key: `insideman:fold:${postToolUuid}` })
        expect(await primary.keepsBeneath()).toBe(true)
        expect((await primary.find({ type: 'Button', key: `insideman:fold:${postToolUuid}` }))?.text).toContain('Collapse earlier reply')
        expect(await subBlock1.keepsBeneath()).toBe(true)

        await primary.press({ key: `insideman:fold:${postToolUuid}` })
        expect(await primary.keepsBeneath()).toBe(false)
        expect(await subBlock1.keepsBeneath()).toBe(false)

        await subBlock1.unmount()
        await subBlock0.unmount()
        await primary.unmount()
      }
    } finally {
      await h.endSession()
    }
  })

  test('mid-turn queued prompts, task-notifications, other plugins, and dropped idle prompts preserve active wake state', async ($, on) => {
    const h = await bootPlugin($, on)
    try {
      const msgUuid = 'bbbbbbbb-2222-3333-4444-555555555555'
      await runFirstTurnAndWake($, h, msgUuid)

      // A dropped idle prompt must NOT clear pending wake state
      h.dropNextPrompt.reason = 'blocked by another hook'
      const dropped = await $.prompt.submit({ text: 'Blocked idle prompt', origin: { kind: 'composer' }, wait: false })
      expect('drop' in dropped && dropped.drop).toBe('blocked by another hook')

      // Start the wake turn
      await $.turn.start({ turnId: 't2', text: 'From the insideman: check c1.' })

      // Mid-turn queued prompts must NOT wipe active wake state
      await $.prompt.submit({ text: 'Queued while busy', origin: { kind: 'composer' }, wait: true, turnId: 't2' })
      await $.prompt.submit({ text: 'Task finished', origin: { kind: 'task-notification' }, wait: false, turnId: 't2' })
      await $.prompt.submit({ text: 'Other plugin note', origin: { kind: 'plugin', name: 'other-plugin' }, wait: false, turnId: 't2' })

      await $.turn.complete({ turnId: 't2', reason: 'answer', answer: 'Updated: restored --exclude.\n\nComplete answer.', durationMs: 60, isAborted: false })
      await h.settle()

      const folded = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'AssistantMessage',
        requestId: msgUuid,
        props: { text: 'Earlier reply.', isFirstOfReply: true },
      })
      expect(await folded.keepsBeneath()).toBe(false)
      expect((await folded.find({ type: 'Button', key: `insideman:fold:${msgUuid}` }))?.text).toContain('Earlier reply replaced below')
      await folded.unmount()

      const inboxPayloads = [...h.files.entries()]
        .filter(([k]) => k.includes('/state/codex/inbox/') && k.endsWith('.json'))
        .map(([, v]) => JSON.parse(v) as { text?: string; finalId?: string })
      const f2Msg = inboxPayloads.find(m => m.finalId === 'F2')
      expect(f2Msg?.text).toContain('## FINAL · final_id F2 · revision of F1 (addressing c1)')
    } finally {
      await h.endSession()
    }
  })

  test('rejected note verdict does not fold the earlier reply', async ($, on) => {
    const h = await bootPlugin($, on)
    try {
      const msgUuid = 'cccccccc-2222-3333-4444-555555555555'
      await runFirstTurnAndWake($, h, msgUuid)

      await $.turn.start({ turnId: 't2', text: 'From the insideman: check c1.' })
      await $.tool.call({ tool: 'mcp__insideman__reply', note_id: 'c1', verdict: 'rejected', reason: 'Not applicable.' })
      await $.turn.complete({ turnId: 't2', reason: 'answer', answer: 'Earlier reply stands.', durationMs: 50, isAborted: false })
      await h.settle()

      const ui = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'AssistantMessage',
        requestId: msgUuid,
        props: { text: 'Earlier reply stands.', isFirstOfReply: true },
      })
      expect(await ui.keepsBeneath()).toBe(true)
      await ui.unmount()
    } finally {
      await h.endSession()
    }
  })

  test('an accepted idle user prompt cancels pending wake state and drops a stale queued wake prompt', async ($, on) => {
    const h = await bootPlugin($, on)
    try {
      const msgUuid = '77777777-2222-3333-4444-555555555555'
      await runFirstTurnAndWake($, h, msgUuid)

      // User submits a fresh prompt while idle before the wake turn runs
      await $.prompt.submit({ text: 'Never mind, move on to task B.', origin: { kind: 'composer' }, wait: false })
      // A stale queued insideman wake prompt arriving after idle preemption is dropped cleanly
      const staleWake = await $.prompt.submit({
        text: 'From the insideman: check c1.',
        origin: { kind: 'plugin', name: 'insideman' },
        wait: false,
      })
      expect('drop' in staleWake && staleWake.drop).toBe('wake preempted')

      await $.turn.start({ turnId: 't2', text: 'Never mind, move on to task B.' })
      await $.session.append({
        door: 'prompt',
        origin: { kind: 'composer' },
        uuid: 'u-row-2',
        message: { type: 'user', role: 'user', content: [{ type: 'text', text: 'Never mind, move on to task B.' }] },
      })
      await $.turn.complete({ turnId: 't2', reason: 'answer', answer: 'Started task B.', durationMs: 60, isAborted: false })
      await h.settle()

      const assistant = await $.ui.mount({
        plugin: 'insideman',
        surface: 'terminal',
        component: 'AssistantMessage',
        requestId: msgUuid,
        props: { text: 'Earlier reply.', isFirstOfReply: true },
      })
      expect(await assistant.keepsBeneath()).toBe(true)
      await assistant.unmount()

      const inboxPayloads = [...h.files.entries()]
        .filter(([k]) => k.includes('/state/codex/inbox/') && k.endsWith('.json'))
        .map(([, v]) => JSON.parse(v) as { text?: string; finalId?: string })
      const f2Msg = inboxPayloads.find(m => m.finalId === 'F2')
      expect(f2Msg?.text).toContain('## FINAL · final_id F2\n')
      expect(f2Msg?.text).not.toContain('revision of F1')
    } finally {
      await h.endSession()
    }
  })

  test('bind starts Codex bridge on resume when thread.json rulesHash is stale', async ($, on) => {
    const h = await bootPlugin($, on, {}, {
      '/home/test/.claude/insideman/sessions/sess-ui-test/state/codex/thread.json': JSON.stringify({
        threadId: 'old-codex-thread',
        parallelReview: false,
        rulesHash: '0000000000000000',
      }),
    })
    try {
      await h.settle()
      expect(h.spawnCount()).toBe(1)
      const rulesFile = h.files.get('/home/test/.claude/insideman/sessions/sess-ui-test/state/codex/rules.json')
      expect(rulesFile).toBeDefined()
      expect(JSON.parse(rulesFile!).rulesHash).toMatch(/^[a-f0-9]{16}$/)
      expect(JSON.parse(rulesFile!).rulesHash).not.toBe('0000000000000000')
    } finally {
      await h.endSession()
    }
  })

  test('INSIDEMAN_BACKENDS=agy loads cleanly, keeps workspace config in agy_insideman.py, and supports /insideman parallel agy on|off', async ($, on) => {
    const sessRoot = '/home/test/.claude/insideman/sessions/sess-ui-test'
    const runCmd = (args: string) => $.command.run({ command: 'insideman', args, origin: { kind: 'composer' }, presentation: { isFullscreen: false, columns: 80 } })
    const composePrompt = () => $.prompt.compose({ model: 'claude-opus-5-5', promptModel: 'claude-opus-5-5', surfaces: ['terminal'], tools: [], outputStyle: null, traits: [] })
    const h = await bootPlugin($, on, { INSIDEMAN_BACKENDS: 'agy' })
    try {
      const status = await runCmd('status')
      expect(status.text).toContain('Antigravity only')
      expect(status.text).toContain('gemini-4-neon, effort xhigh')
      expect(status.text).toContain('parallel review off')

      const composed = await composePrompt()
      const proto = composed.sections.find(s => s.id === 'insideman:protocol')
      expect(proto?.text).toContain('an Antigravity session')

      // Enable and disable parallel mode before first conversation -> persists parallel.json without mutating .agents/ or settings.json
      const onRes = await runCmd('parallel agy on')
      expect(onRes.text).toContain('Antigravity parallel review on')
      expect(JSON.parse(h.files.get(`${sessRoot}/state/agy/parallel.json`)!)).toEqual({ enabled: true })
      expect(h.files.has(`${sessRoot}/state/agy/settings.json`)).toBe(false)
      expect(h.files.has(`${sessRoot}/work-agy/.agents/mcp_config.json`)).toBe(false)

      const offRes = await runCmd('parallel agy off')
      expect(offRes.text).toContain('Antigravity parallel review off')
      expect(JSON.parse(h.files.get(`${sessRoot}/state/agy/parallel.json`)!)).toEqual({ enabled: false })

      // After first turn starts the bridge, state/agy/system.md and state/agy/rules.json are written;
      // toggling parallel on and cancelling back to off never causes a spurious rules-update pending state.
      await runFirstTurnAndWake($, h, 'dddddddd-2222-3333-4444-555555555555')
      expect(h.files.has(`${sessRoot}/state/agy/system.md`)).toBe(true)
      const rulesHash = JSON.parse(h.files.get(`${sessRoot}/state/agy/rules.json`)!).rulesHash as string
      expect(rulesHash).toMatch(/^[a-f0-9]{16}$/)
      expect(h.files.has(`${sessRoot}/state/agy/settings.json`)).toBe(false)

      h.files.set(`${sessRoot}/state/agy/thread.json`, JSON.stringify({
        threadId: 'agy-t1',
        parallelReview: false,
        rulesHash,
      }))

      await runCmd('parallel agy on')
      const switchingStatus = await runCmd('status')
      expect(switchingStatus.text).toContain('parallel review off (switching to on)')
      expect(switchingStatus.text).not.toContain('updating reviewer rules')

      const cancelRes = await runCmd('parallel agy off')
      expect(cancelRes.text).toContain('The pending mode change was cancelled.')
      expect(cancelRes.text).not.toContain('rules update is still pending')
      const cancelledStatus = await runCmd('status')
      expect(cancelledStatus.text).toContain('parallel review off ·')
      expect(cancelledStatus.text).not.toContain('updating reviewer rules')
    } finally {
      await h.endSession()
    }
  })

  test('INSIDEMAN_BACKENDS=codex,agy and /insideman use handle whitespace around commas and multi-backend protocol', async ($, on) => {
    const runCmd = (args: string) => $.command.run({ command: 'insideman', args, origin: { kind: 'composer' }, presentation: { isFullscreen: false, columns: 80 } })
    const composePrompt = () => $.prompt.compose({ model: 'claude-opus-5-5', promptModel: 'claude-opus-5-5', surfaces: ['terminal'], tools: [], outputStyle: null, traits: [] })
    const h = await bootPlugin($, on, { INSIDEMAN_BACKENDS: 'codex,agy' })
    try {
      const status = await runCmd('status')
      expect(status.text).toContain('Codex and Antigravity both on')
      expect(status.text).toContain('Codex insideman')
      expect(status.text).toContain('Antigravity insideman')

      const composed = await composePrompt()
      expect(composed.sections.find(s => s.id === 'insideman:protocol')?.text).toContain('two other agent sessions (one Codex, one Antigravity)')

      const useAll = await runCmd('use all')
      expect(useAll.text).toContain('all three insidemen')
      const composedAll = await composePrompt()
      expect(composedAll.sections.find(s => s.id === 'insideman:protocol')?.text).toContain('three other agent sessions (Claude, Codex, and Antigravity)')

      const useSpacedComma = await runCmd('use codex, agy')
      expect(useSpacedComma.text).toContain('both the Codex and Antigravity insidemen')

      const useBadSpaces = await runCmd('use codex agy')
      expect(useBadSpaces.text).toContain('Usage: /insideman use')
    } finally {
      await h.endSession()
    }
  })

  test('Antigravity env derives effort from suffixed INSIDEMAN_AGY_MODEL and respects explicit empty INSIDEMAN_AGY_EFFORT', async ($, on) => {
    const runCmd = (args: string) => $.command.run({ command: 'insideman', args, origin: { kind: 'composer' }, presentation: { isFullscreen: false, columns: 80 } })
    const h1 = await bootPlugin($, on, { INSIDEMAN_BACKENDS: 'agy', INSIDEMAN_AGY_MODEL: 'gemini-4-carbon-high' })
    try {
      const st1 = await runCmd('status')
      expect(st1.text).toContain('gemini-4-carbon, effort high')
    } finally {
      await h1.endSession()
    }
  })

  test('explicit empty INSIDEMAN_AGY_EFFORT omits effort in status and allows /insideman model agy <model>', async ($, on) => {
    const runCmd = (args: string) => $.command.run({ command: 'insideman', args, origin: { kind: 'composer' }, presentation: { isFullscreen: false, columns: 80 } })
    const h = await bootPlugin($, on, { INSIDEMAN_BACKENDS: 'agy', INSIDEMAN_AGY_EFFORT: '' })
    try {
      const st = await runCmd('status')
      expect(st.text).toContain('· gemini-4-neon · parallel review')
      expect(st.text).not.toContain('effort xhigh')
      const switched = await runCmd('model agy gemini-4-carbon')
      expect(switched.text).toContain('Antigravity insideman: gemini-4-carbon (set for this session)')
    } finally {
      await h.endSession()
    }
  })

  test('bind starts Antigravity bridge on resume when state/agy/thread.json rulesHash is stale', async ($, on) => {
    const sessRoot = '/home/test/.claude/insideman/sessions/sess-ui-test'
    const h = await bootPlugin($, on, { INSIDEMAN_BACKENDS: 'agy' }, {
      [`${sessRoot}/state/agy/thread.json`]: JSON.stringify({
        threadId: 'old-agy-conv',
        parallelReview: false,
        rulesHash: '0000000000000000',
      }),
    })
    try {
      await h.settle()
      expect(h.spawnCount()).toBe(1)
      expect(h.spawnedArgvs[0]?.at(-1)).toBe('agy')
      const rulesFile = h.files.get(`${sessRoot}/state/agy/rules.json`)
      expect(rulesFile).toBeDefined()
      expect(JSON.parse(rulesFile!).rulesHash).toMatch(/^[a-f0-9]{16}$/)
      expect(JSON.parse(rulesFile!).rulesHash).not.toBe('0000000000000000')
    } finally {
      await h.endSession()
    }
  })

  test('Antigravity forwards runaway guard env vars and handles runaway recovery handoff reason cleanly', async ($, on) => {
    const runCmd = (args: string) => $.command.run({ command: 'insideman', args, origin: { kind: 'composer' }, presentation: { isFullscreen: false, columns: 80 } })
    const sessRoot = '/home/test/.claude/insideman/sessions/sess-ui-test'
    const token = '0123456789abcdef0123456789abcdef'
    const h = await bootPlugin(
      $,
      on,
      {
        INSIDEMAN_BACKENDS: 'agy',
        INSIDEMAN_AGY_NON_TOOL_TIMEOUT: '180',
        INSIDEMAN_AGY_MAX_TEXT_CHARS: '0',
      },
      {
        [`${sessRoot}/state/agy/thread.json`]: JSON.stringify({
          threadId: 'agy-t2',
          previousThreadId: 'agy-t1',
          parallelReview: false,
          handoffPending: true,
          handoffReason: 'runaway',
        }),
      },
      {
        handoff: 'agy-t1',
        handoffToken: token,
        handoffReason: 'runaway',
      },
    )
    try {
      await h.settle()
      expect(h.spawnCount()).toBe(1)
      expect(h.spawnedEnvs[0]?.INSIDEMAN_AGY_NON_TOOL_TIMEOUT).toBe('180')
      expect(h.spawnedEnvs[0]?.INSIDEMAN_AGY_MAX_TEXT_CHARS).toBe('0')

      const handoffPath = `${sessRoot}/state/agy/inbox/handoff-${token}.json`
      expect(h.files.has(handoffPath)).toBe(true)
      const handoffPayload = JSON.parse(h.files.get(handoffPath)!) as { text: string }
      expect(handoffPayload.text).toContain('The previous reviewer conversation was reset after a runaway or stalled turn.')

      // Keep rulesHash aligned with current rules.json so only handoffReason='runaway' is pending
      const currentRulesHash = JSON.parse(h.files.get(`${sessRoot}/state/agy/rules.json`)!).rulesHash as string
      h.files.set(`${sessRoot}/state/agy/thread.json`, JSON.stringify({
        threadId: 'agy-t2',
        previousThreadId: 'agy-t1',
        parallelReview: false,
        rulesHash: currentRulesHash,
        handoffPending: true,
        handoffReason: 'runaway',
      }))

      const status = await runCmd('status')
      expect(status.text).toContain('recovery handoff in progress')

      const attach = await runCmd('attach agy')
      expect(attach.text).toContain('resetting its conversation after a runaway or stalled turn')
    } finally {
      await h.endSession()
    }
  })
})
