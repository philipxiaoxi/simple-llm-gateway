/**
 * 额度数据结构化：后端返回的是扁平的 items（progress 百分比 + 同名 text 说明），
 * 这里把同一个计费窗口的进度与金额/重置时间配成一条，供概览和账号详情共用。
 */
export type QuotaRawItem = {
  label: string
  type: string
  value: string | number
}

export type QuotaWindow = {
  label: string
  percent: number
  used?: number
  limit?: number
  resetAt?: string
  note?: string
}

export type QuotaNote = { label: string; value: string }

export type ParsedQuota = {
  windows: QuotaWindow[]
  notes: QuotaNote[]
}

const RESET_PATTERN = /重置时间：(\S+)/
const MONEY_PATTERN = /\$([\d.]+)\s*\/\s*\$([\d.]+)/

export function parseQuotaItems(items: QuotaRawItem[]): ParsedQuota {
  const windows: QuotaWindow[] = []
  const notes: QuotaNote[] = []
  for (const item of items) {
    const value = String(item.value ?? '')
    if (item.type === 'progress') {
      const percent = Math.min(Math.max(Number(item.value) || 0, 0), 100)
      windows.push({ label: item.label, percent })
      continue
    }
    const target = windows.findLast((window) => window.label === item.label)
    if (!target) {
      notes.push({ label: item.label, value })
      continue
    }
    const money = value.match(MONEY_PATTERN)
    if (money) {
      target.used = Number(money[1])
      target.limit = Number(money[2])
    }
    const reset = value.match(RESET_PATTERN)
    if (reset) target.resetAt = reset[1]
    // 去掉已单独展示的金额与重置时间，剩料作为补充说明
    const rest = value
      .replace(MONEY_PATTERN, '')
      .replace(RESET_PATTERN, '')
      .replace(/[·\s]+$/g, '')
      .replace(/^[·\s]+/g, '')
      .trim()
    if (rest) target.note = rest
  }
  return { windows, notes }
}

/** 百分比展示：整数不补 .0，带小数的保留一位。 */
export function percentLabel(percent: number) {
  return Number.isInteger(percent) ? String(percent) : percent.toFixed(1)
}

/** 用量语气：60% 起提醒，85% 起危险。 */
export function quotaTone(percent: number): 'ok' | 'warn' | 'danger' {
  if (percent >= 85) return 'danger'
  if (percent >= 60) return 'warn'
  return 'ok'
}

/** 重置倒计时：跨时区只看时间差，避免用户还要自己换算 UTC。 */
export function resetCountdown(resetAt: string | undefined) {
  if (!resetAt) return ''
  const target = Date.parse(resetAt)
  if (Number.isNaN(target)) return ''
  const diff = target - Date.now()
  if (diff <= 0) return '即将重置'
  const hours = diff / 3_600_000
  if (hours < 1) return `${Math.max(1, Math.round(diff / 60_000))} 分钟后重置`
  if (hours < 48) return `${Math.floor(hours)} 小时后重置`
  return `${Math.floor(hours / 24)} 天后重置`
}
