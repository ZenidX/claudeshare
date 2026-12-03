import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, SessionRateLimit, TurnUsage } from 'claude-code'

import type { ShareStatus } from '../types'

const status = atom({ plugin: 'cuota-compartida', key: 'status' } as const, null, { shape: 'status-1' })
const isHidden = atom({ plugin: 'cuota-compartida', key: 'isHidden' } as const, false)

const OTHERS = '#e15759'
const BAR = 30
const POLL_MS = 120_000
const STATS_MS = 3 * 60 * 60_000

type Cfg = { url: string; headers: Record<string, string> }

type TurnRow = {
  turn_id: string
  agent_id: string | null
  ended_at: number
  duration_ms: number
  reason: string
  model: string
  input_tokens: number
  output_tokens: number
  cache_read_input_tokens: number
  cache_creation_input_tokens: number
  ephemeral_5m_input_tokens: number | null
  ephemeral_1h_input_tokens: number | null
}

async function post($: EngineInterface, cfg: Cfg, path: string, body?: unknown): Promise<boolean> {
  try {
    const r = await $.http.fetch(`${cfg.url}${path}`, body === undefined
      ? { headers: cfg.headers }
      : { method: 'POST', headers: cfg.headers, body: JSON.stringify(body) })
    if (r.ok && path !== '/api/stats') {
      const s = JSON.parse(r.text) as ShareStatus
      await update($, status, () => s)
      await warnOnce($, s)
    }
    return r.ok
  } catch {
    // Servidor caído: no pasa nada, Claude sigue igual.
    return false
  }
}

// Cuota pasada o dispositivo de baja: un aviso discreto, una vez por semana y
// motivo en todo el programa (no por sesión). Nunca bloquea nada.
async function warnOnce($: EngineInterface, s: ShareStatus): Promise<void> {
  const reason = s.me.blocked_reason
  if (!reason) return
  const key = `aviso:${s.window_resets_at ?? '-'}:${reason.split(' (')[0]}`
  if (await $.store.get(key)) return
  await $.store.set(key, true)
  $.ui.toast(`Cuenta compartida: ${reason}.`, { timeoutMs: 8000 })
}

async function sendReport(
  $: EngineInterface, cfg: Cfg, rateLimits: readonly SessionRateLimit[], usd: number,
  turns: TurnRow[],
): Promise<void> {
  const batch = turns.splice(0, turns.length)
  const ok = await post($, cfg, '/api/report', {
    session_id: await $.session.id(),
    cost_usd: usd,
    rate_limits: rateLimits.map(r => ({ kind: r.kind, percentUsed: r.percentUsed, resetsAt: r.resetsAt })),
    turns: batch,
    client_version: (await $.session.version()).version,
  })
  // Si no llegó, los turnos se reintentan con el siguiente reporte.
  if (!ok) turns.unshift(...batch.slice(-500))
}

// Las estadísticas que /stats enseña (tokens por modelo y día de todas las
// sesiones de este ordenador), tal como Claude Code las guarda.
async function sendStats($: EngineInterface, cfg: Cfg): Promise<void> {
  const dir = (await $.env.get('CLAUDE_CONFIG_DIR'))
    ?? `${(await $.env.get('HOME')) ?? (await $.env.get('USERPROFILE')) ?? ''}/.claude`
  try {
    const text = await $.fs.read(`${dir}/stats-cache.json`)
    await post($, cfg, '/api/stats', { stats: JSON.parse(text) })
  } catch {
    // Sin fichero de stats (instalación nueva): nada que enviar.
  }
}

function toRow(e: { turnId: string; agentId?: string; durationMs: number; reason: string }, u: TurnUsage, now: number): TurnRow {
  return {
    turn_id: e.turnId,
    agent_id: e.agentId ?? null,
    ended_at: now,
    duration_ms: e.durationMs,
    reason: e.reason,
    model: u.model,
    input_tokens: u.input_tokens,
    output_tokens: u.output_tokens,
    cache_read_input_tokens: u.cache_read_input_tokens,
    cache_creation_input_tokens: u.cache_creation_input_tokens,
    ephemeral_5m_input_tokens: u.ephemeral_5m_input_tokens ?? null,
    ephemeral_1h_input_tokens: u.ephemeral_1h_input_tokens ?? null,
  }
}

export const register: Register = (on, options) => {
  const url = String(options.server_url ?? '').trim().replace(/\/+$/, '')
  const token = String(options.token ?? '').trim()
  const showBand = options.show_band === true
  // Sin servidor o sin token el plugin no hace nada.
  if (!url || !token) return

  const cfg: Cfg = { url, headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' } }
  const turns: TurnRow[] = []
  // Lo que la sesión ya había gastado cuando se cargó el plugin (sesión reanudada
  // o plugin recién instalado) no se cuenta: no se sabe cuándo se gastó.
  const baseline = { usd: 0 }

  on('session.start', async ($, e, next) => {
    baseline.usd = (await $.session.usage()).cost?.usd ?? 0
    await $.command.register({
      name: 'cuota',
      description: 'Reparto del uso semanal de la cuenta compartida',
    })
    void post($, cfg, '/api/status')
    void sendStats($, cfg)
    $.clock.every(POLL_MS, () => void post($, cfg, '/api/status'))
    $.clock.every(STATS_MS, () => void sendStats($, cfg))
    return next(e)
  })

  // Tokens de cada turno (también de los subagentes), por modelo.
  on('turn.complete', async ($, e, next) => {
    if (e.usage) turns.push(toRow(e, e.usage, await $.clock.now()))
    if (turns.length > 1000) turns.splice(0, turns.length - 1000)
    return next(e)
  })

  // Tras cada turno (o cuando el % de la cuenta se mueve un punto) se reporta.
  on('session.measure', async ($, e, next) => {
    if (e.changed.includes('cost') || e.changed.includes('rateLimits')) {
      void sendReport($, cfg, e.rateLimits, Math.max(0, (e.cost?.usd ?? 0) - baseline.usd), turns)
    }
    return next(e)
  })

  on('command.run', { command: 'cuota' }, async $ => {
    await post($, cfg, '/api/status')
    const s = await read($, status)
    await update($, isHidden, () => false)
    if (!s) return { text: 'cuota-compartida: no se ha podido contactar con el servidor.' }
    const lines = [
      `Semana: ${s.account_pct ?? '?'}% usado` + (s.window_resets_at ? ` · reinicio ${fmtDate(s.window_resets_at)}` : ''),
      ...s.devices.map(d => `  ${d.name === s.me.name ? '▶' : ' '} ${d.name}: ${d.used_pct}%`),
      ...(s.others_pct > 0 ? [`    otros (sin identificar): ${s.others_pct}%`] : []),
      `Tu cuota: ${s.me.used_pct}%` + (s.me.quota_pct == null ? ' (sin límite)' : ` de ${s.me.quota_pct}%`),
      ...(s.me.blocked_reason ? [`Aviso: ${s.me.blocked_reason}`] : []),
      'Estimación: el reparto por dispositivo se calcula, no lo da Anthropic.',
    ]
    return { text: lines.join('\n') }
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const s = await read($, status)
    if (!showBand || e.props.hasSurvey || !s || s.account_pct == null || (await read($, isHidden))) {
      return next(e)
    }
    const { Box, Text, Button } = $.ui.resolve(e)
    const segs = [
      ...s.devices.filter(d => d.used_pct > 0).map(d => ({ name: d.name, pct: d.used_pct, color: d.color })),
      ...(s.others_pct > 0 ? [{ name: 'otros', pct: s.others_pct, color: OTHERS }] : []),
    ]
    let filled = 0
    const cells = segs.map(g => {
      const n = Math.max(g.pct > 0 ? 1 : 0, Math.round((g.pct / 100) * BAR))
      const take = Math.min(n, BAR - filled)
      filled += take
      return { ...g, cells: take }
    })
    const free = Math.max(0, BAR - filled)
    const quota = s.me.quota_pct == null ? '' : ` · tú ${s.me.used_pct}/${s.me.quota_pct}%`
    return (
      <Box>
        <Text>
          <Text dimColor>Semana {s.account_pct}% </Text>
          {cells.map(c => <Text color={c.color}>{'█'.repeat(c.cells)}</Text>)}
          <Text dimColor>{'░'.repeat(free)}</Text>
          <Text dimColor>
            {' '}
            {cells.map(c => `${c.name} ${c.pct}%`).join(' · ')}
            {quota}{' '}
          </Text>
        </Text>
        <Button key="hide" label="Ocultar" onPress={() => update($, isHidden, () => true)} />
      </Box>
    )
  })
}

function fmtDate(iso: string): string {
  const d = new Date(iso)
  return isNaN(d.getTime()) ? iso : d.toLocaleString('es-ES', { weekday: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}
