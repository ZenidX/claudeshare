export type ShareSegment = { name: string; color: string; used_pct: number }

export type ShareStatus = {
  account_pct: number | null
  window_resets_at: string | null
  others_pct: number
  devices: ShareSegment[]
  me: {
    name: string
    used_pct: number
    quota_pct: number | null
    blocked_reason: string | null
  }
}

declare module 'claude-code' {
  interface PluginState {
    'cuota-compartida': { status: Shaped<ShareStatus | null>; isHidden: boolean }
  }
}
