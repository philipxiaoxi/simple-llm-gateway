import { parseQuotaItems, percentLabel, quotaTone, resetCountdown, type QuotaRawItem } from '../lib/quota'
import { cn, formatTime } from '../lib/utils'

const TONE_TEXT = { ok: 'text-signal', warn: 'text-warn', danger: 'text-danger' } as const
const TONE_BAR = { ok: 'bg-signal', warn: 'bg-warn', danger: 'bg-danger' } as const

/** 重置时间：倒计时旁边补一个本地绝对时间，避免用户换算 UTC。 */
function resetAbsolute(resetAt: string | undefined) {
  if (!resetAt) return ''
  const formatted = formatTime(resetAt)
  return formatted.length >= 16 ? formatted.slice(5, 16) : formatted
}

/**
 * 账号详情里的额度面板：按计费窗口成组展示，进度、已用/上限、重置时间一屏看全。
 * 与概览卡片共用 `lib/quota` 的解析逻辑，不再出现同名标签重复两行。
 */
export function QuotaDetail({ items, message }: { items: QuotaRawItem[]; message?: string | null }) {
  const { windows, notes } = parseQuotaItems(items)
  if (!windows.length && !notes.length) {
    return <div className="text-sm text-mist">{message || '还没有额度，点「刷新额度」拉取。'}</div>
  }
  return (
    <div className="space-y-3">
      {windows.length ? (
        <div className={cn('grid gap-3', windows.length > 1 && 'sm:grid-cols-2 xl:grid-cols-3')}>
          {windows.map((window) => {
            const tone = quotaTone(window.percent)
            return (
              <div key={window.label} className="min-w-0 rounded-lg border border-line/70 bg-ink/30 p-3">
                <div className="flex items-baseline justify-between gap-2">
                  <span className="truncate text-sm text-paper" title={window.label}>
                    {window.label}
                  </span>
                  <span className={cn('shrink-0 font-mono text-sm tabular-nums', TONE_TEXT[tone])}>
                    {percentLabel(window.percent)}%
                  </span>
                </div>
                <div className="mt-2 h-2 overflow-hidden rounded-full bg-ink">
                  <div
                    className={cn('h-full rounded-full transition-[width] duration-700 ease-out', TONE_BAR[tone])}
                    style={{ width: `${window.percent}%` }}
                  />
                </div>
                <div className="mt-2 flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5 text-xs">
                  {window.limit != null && window.used != null ? (
                    <span className="font-mono tabular-nums text-paper">
                      ${window.used.toFixed(2)}
                      <span className="text-mist-soft"> / ${window.limit.toFixed(2)}</span>
                    </span>
                  ) : (
                    <span />
                  )}
                  {window.resetAt ? (
                    <span className="text-mist-soft" title={`重置时间：${formatTime(window.resetAt)}`}>
                      {resetCountdown(window.resetAt)} · {resetAbsolute(window.resetAt)}
                    </span>
                  ) : null}
                </div>
                {window.note ? (
                  <div className="mt-0.5 truncate text-[11px] text-mist-soft" title={window.note}>
                    {window.note}
                  </div>
                ) : null}
              </div>
            )
          })}
        </div>
      ) : null}

      {notes.length ? (
        <div className="grid gap-x-6 gap-y-1.5 rounded-lg border border-line/70 bg-ink/30 p-3 sm:grid-cols-2">
          {notes.map((note) => (
            <div key={note.label} className="flex min-w-0 items-baseline justify-between gap-3 text-sm">
              <span className="shrink-0 text-mist">{note.label}</span>
              <span className="truncate font-mono text-paper" title={note.value}>
                {note.value}
              </span>
            </div>
          ))}
        </div>
      ) : null}
    </div>
  )
}
