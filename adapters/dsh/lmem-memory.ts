/**
 * lmem memory plugin for DeepSeek Harness (dsh, Cordis plugin system).
 *
 * DSH's own feature map says "Memory: section provider + tool"; this plugin is exactly that, plus a
 * session/event listener that archives transcripts (layer 0, ground truth for dreaming).
 *
 *   systemPrompt.section  -> injected MEMORY.md + guidance            (layer 3)
 *   tools.register        -> memory_note / memory_search / wiki_read
 *   'session/event'       -> normalized events appended to the lmem transcript at each turn end
 *   'agent/disposed'      -> session end: flush, mark pending, maybe start a dream
 *
 * The heavy lifting (storage, search, dreaming) is the Python core, reached over its local HTTP API
 * (`lmem serve-http`). With `autoStart` (default) the plugin spawns that server itself.
 *
 * Mount with a cordis.yml overlay:  pnpm dsh web --patch ./cordis.lmem.yml
 *
 * NOTE: DSH is a developer preview; event payload shapes below follow docs/subsystems/session.md
 * and core.md at the time of writing. If a field moves, adjust `toEvent()` / `sessionIdOf()`.
 */
import type { Context } from '@deepseek-ai/cordis'
import { defineTool } from '@deepseek-ai/dsh-tools'
import type {} from '@deepseek-ai/dsh-session'
import { spawn, type ChildProcess } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { homedir } from 'node:os'
import { basename, join } from 'node:path'

export const name = 'lmem-memory'
export const inject = ['tools', 'systemPrompt']

export interface Config {
  /** lmem HTTP API base URL. */
  url?: string
  /** Memory project id; default $LMEM_PROJECT or the cwd folder name. */
  project?: string
  /** Bearer token. Default: $LMEM_HTTP_TOKEN, else the token the server writes to $LMEM_HOME/http.token. */
  token?: string
  /** Spawn `lmem serve-http` if the API is not reachable. */
  autoStart?: boolean
  /** Path to the lmem executable. */
  lmemBin?: string
  /** purpose (strong models) | strict (weaker models). */
  guidanceMode?: 'purpose' | 'strict'
}

type LmemEvent = { role: string; content: string; tool_name?: string; is_error?: boolean }

function textOf(content: unknown): string {
  if (typeof content === 'string') return content
  if (Array.isArray(content)) {
    return content
      .map((b: any) => (typeof b === 'string' ? b : b?.type === 'text' ? String(b.text ?? '') : ''))
      .filter(Boolean)
      .join('\n')
  }
  return ''
}

/** DSH session event -> lmem event (null = not part of the transcript). */
function toEvent(event: any): LmemEvent | null {
  const d = event?.data ?? {}
  switch (event?.type) {
    case 'user/message':
      return { role: 'user', content: textOf(d.content ?? d.message?.content) }
    case 'assistant/message': {
      const text = textOf(d.message?.content)
      return text.trim() ? { role: 'assistant', content: text } : null
    }
    case 'tool/call':
      return { role: 'tool_call', tool_name: String(d.name ?? ''), content: String(d.arguments ?? '') }
    case 'tool/result':
      return { role: 'tool_result', content: textOf(d.message?.content), is_error: Boolean(d.message?.isError) }
    default:
      return null
  }
}

function sessionIdOf(session: any): string {
  return String(session?.id ?? session?.header?.id ?? session?.sessionId ?? 'unknown')
}

export async function apply(ctx: Context, config: Config = {}) {
  const base = (config.url ?? process.env.LMEM_URL ?? 'http://127.0.0.1:7377').replace(/\/$/, '')
  const project = config.project ?? process.env.LMEM_PROJECT ?? basename(process.cwd())
  const headers: Record<string, string> = { 'Content-Type': 'application/json', 'X-LMEM-Project': project }
  // The server requires a token by default and, without $LMEM_HTTP_TOKEN, generates one into
  // $LMEM_HOME/http.token. Read it lazily: an autoStarted server creates it only once it is up.
  const tokenFile = join((process.env.LMEM_HOME ?? '~/.lmem').replace(/^~(?=$|\/)/, homedir()), 'http.token')
  const token = (): string => {
    const t = config.token ?? process.env.LMEM_HTTP_TOKEN
    if (t) return t
    try { return readFileSync(tokenFile, 'utf8').trim() } catch { return '' }
  }

  const api = async (method: string, path: string, body?: unknown): Promise<any> => {
    const t = token()
    const h = t ? { ...headers, Authorization: `Bearer ${t}` } : headers
    const res = await fetch(`${base}${path}`, { method, headers: h, body: body === undefined ? null : JSON.stringify(body) })
    if (!res.ok) throw new Error(`lmem ${method} ${path}: HTTP ${res.status}`)
    return res.json()
  }

  // --- ensure the core is running -------------------------------------------------------------
  const healthy = async () => { try { await api('GET', '/health'); return true } catch { return false } }
  if (!(await healthy()) && (config.autoStart ?? true)) {
    const port = new URL(base).port || '7377'
    let child: ChildProcess | undefined
    ctx.effect(() => {
      child = spawn(config.lmemBin ?? 'lmem', ['--project', project, 'serve-http', '--port', port], { stdio: 'ignore' })
      return () => { child?.kill() }
    })
    for (let i = 0; i < 30 && !(await healthy()); i++) await new Promise(r => setTimeout(r, 200))
  }

  // --- layer 3: injected memory as a system-prompt section -----------------------------------
  try {
    const mode = config.guidanceMode ? `?mode=${config.guidanceMode}` : ''
    const { text } = await api('GET', `/inject${mode}`)
    // Sits right after PLAN_POLICY (500) and before TEAM_POLICY (600).
    const order = ((ctx.systemPrompt as any).getSectionOrder?.('PLAN_POLICY') ?? 500) + 50
    ctx.systemPrompt.section({ name: 'lmem:memory', order, text })
  } catch (err) {
    ;(ctx as any).logger?.warn?.(`lmem: memory injection skipped: ${String(err)}`)
  }

  // --- tools ---------------------------------------------------------------------------------
  let currentSession = ''
  const callTool = async (tool: string, args: Record<string, unknown>) =>
    JSON.stringify(await api('POST', `/tools/${tool}`, { ...args, _session_id: currentSession }))

  ctx.tools.register(defineTool({
    name: 'memory_note',
    description: 'Save an observation for future sessions: a tested rule, goal, working strategy, dead end, '
      + 'environment quirk or user preference. It is verified later against the transcript, so uncertain '
      + 'observations are fine; state your confidence.',
    parameters: {
      claim: { type: 'string', required: true, description: 'One self-contained fact or rule, 1-2 sentences.' },
      confidence: { type: 'number', description: '0-1, default 0.6' },
      volatility: { type: 'string', enum: ['high', 'medium', 'low'], description: 'How fast it may go stale.' },
    },
    output: { schema: { type: 'string' }, render: (_a, v) => [{ type: 'text', text: v }] },
    async execute(args) { return callTool('memory_note', args) },
  }))

  ctx.tools.register(defineTool({
    name: 'memory_search',
    description: 'Search persistent memory (wiki pages, notes, past transcripts). Use when a topic feels familiar '
      + 'or before re-deriving something a past session may have figured out.',
    parameters: {
      query: { type: 'string', required: true },
      limit: { type: 'number', description: 'default 8' },
    },
    output: { schema: { type: 'string' }, render: (_a, v) => [{ type: 'text', text: v }] },
    async execute(args) { return callTool('memory_search', args) },
  }))

  ctx.tools.register(defineTool({
    name: 'wiki_read',
    description: "Read a memory wiki page in full. Use page 'index' for the table of contents.",
    parameters: { page: { type: 'string', required: true } },
    output: { schema: { type: 'string' }, render: (_a, v) => [{ type: 'text', text: v }] },
    async execute(args) { return callTool('wiki_read', args) },
  }))

  // --- layer 0: transcripts ----------------------------------------------------------------
  const buffers = new Map<string, LmemEvent[]>()
  const flush = async (sid: string) => {
    const events = buffers.get(sid)
    if (!events?.length) return
    buffers.set(sid, [])
    try { await api('POST', `/sessions/${encodeURIComponent(sid)}/events`, { events }) }
    catch (err) { buffers.set(sid, [...events, ...(buffers.get(sid) ?? [])]) } // retry on next flush
  }

  ctx.on('session/event' as any, (session: any, event: any) => {
    const sid = sessionIdOf(session)
    currentSession = sid
    const e = toEvent(event)
    if (e && e.content) {
      if (!buffers.has(sid)) buffers.set(sid, [])
      buffers.get(sid)!.push(e)
    }
    if (event?.type === 'turn/end') void flush(sid)
  })

  ctx.on('agent/disposed' as any, async ({ agent }: any) => {
    // Transcripts are buffered under the *session* id (see session/event), so end that one;
    // the agent id is only a fallback for hosts that expose no session on the agent.
    const sid = agent?.session ? sessionIdOf(agent.session) : String(agent?.id ?? '')
    if (!sid || sid === 'unknown') return
    await flush(sid)
    // Sub-agents share the parent's memory but don't count as sessions of their own.
    if (agent?.session?.header?.origin === 'subagent') return
    try { await api('POST', `/sessions/${encodeURIComponent(sid)}/end`) } catch { /* best effort */ }
  })

  ctx.effect(() => () => { for (const sid of buffers.keys()) void flush(sid) })
}
