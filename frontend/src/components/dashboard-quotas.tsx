import { useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { ArrowUpRight, ChevronDown, ChevronUp, GripVertical, ListOrdered, RefreshCw } from 'lucide-react'
import { Link } from 'react-router-dom'

import { api, type DashboardQuotaAccount, type DashboardQuotaItem } from '../lib/api'
import { useSession } from '../lib/session'
import { notifyBad, notifyOk } from '../lib/toast'
import { cn, errorMessage, formatTime } from '../lib/utils'
import { Badge, Button, Card, Sheet } from './ui'

/** 额度卡里的一个计费窗口（5 小时 / 周 / 月，或服务商自定义的限额项）。 */
type QuotaWindow = {
  label: string
  percent: number
  used?: number
  limit?: number
  resetAt?: string
  note?: string
}

type QuotaNote = { label: string; value: string }

type ParsedQuota = {
  windows: QuotaWindow[]
  notes: QuotaNote[]
}

const RESET_PATTERN = /重置时间：(\S+)/
const MONEY_PATTERN = /\$([\d.]+)\s*\/\s*\$([\d.]+)/

/** 所有额度卡共用的最小高度：内容可以不同，卡片尺寸保持一致，网格才能对齐。 */
const CARD_HEIGHT = 'md:min-h-[15rem]'

/** 把后端扁平的 items 还原成「窗口 + 说明」，进度条与同名文本自动配对。 */
function parseQuota(items: DashboardQuotaItem[]): ParsedQuota {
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
function percentLabel(percent: number) {
  return Number.isInteger(percent) ? String(percent) : percent.toFixed(1)
}

function toneClass(percent: number) {
  if (percent >= 85) return 'text-danger'
  if (percent >= 60) return 'text-warn'
  return 'text-signal'
}

function toneBar(percent: number) {
  if (percent >= 85) return 'bg-danger'
  if (percent >= 60) return 'bg-warn'
  return 'bg-signal'
}

function toneStroke(percent: number) {
  if (percent >= 85) return 'stroke-danger'
  if (percent >= 60) return 'stroke-warn'
  return 'stroke-signal'
}

/** 重置倒计时：跨时区只看时间差，避免用户还要自己换算 UTC。 */
function resetCountdown(resetAt: string | undefined) {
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

function updatedLabel(value: string | null | undefined) {
  if (!value) return '尚未刷新'
  const formatted = formatTime(value)
  return formatted.length >= 16 ? formatted.slice(5, 16) : formatted
}

function Ring({ percent }: { percent: number }) {
  const radius = 26
  const circumference = 2 * Math.PI * radius
  return (
    <div className="relative h-24 w-24 shrink-0">
      <svg viewBox="0 0 64 64" className="h-full w-full -rotate-90" aria-hidden="true">
        <circle cx="32" cy="32" r={radius} fill="none" strokeWidth="5" className="stroke-line" />
        <circle
          cx="32"
          cy="32"
          r={radius}
          fill="none"
          strokeWidth="5"
          strokeLinecap="round"
          strokeDasharray={circumference}
          strokeDashoffset={circumference * (1 - percent / 100)}
          className={cn('stroke-current transition-[stroke-dashoffset] duration-700 ease-out', toneStroke(percent))}
        />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        <span className="font-mono text-2xl leading-none tabular-nums">
          {percentLabel(percent)}
          <span className="text-[10px] text-mist-soft">%</span>
        </span>
        <span className="mt-1 text-[10px] text-mist-soft">已用</span>
      </div>
    </div>
  )
}

function WindowMeta({ window: quota }: { window: QuotaWindow }) {
  return (
    <div className="min-w-0 flex-1 text-left sm:text-center">
      <div className="truncate text-xs text-mist-strong">{quota.label}</div>
      {quota.limit != null && quota.used != null ? (
        <div className="mt-1 font-mono text-xs tabular-nums text-paper">
          ${quota.used.toFixed(2)}
          <span className="text-mist-soft"> / ${quota.limit.toFixed(2)}</span>
        </div>
      ) : null}
      {quota.resetAt ? (
        <div className="mt-0.5 truncate text-[11px] text-mist-soft" title={`重置时间：${formatTime(quota.resetAt)}`}>
          {resetCountdown(quota.resetAt)}
        </div>
      ) : null}
      {quota.note ? <div className="mt-0.5 truncate text-[11px] text-mist-soft">{quota.note}</div> : null}
    </div>
  )
}

function RefreshButton({
  account,
  busy,
  onRefresh,
}: {
  account: DashboardQuotaAccount
  busy: boolean
  onRefresh: (account: DashboardQuotaAccount) => void
}) {
  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      className="shrink-0 text-mist hover:text-paper"
      disabled={busy}
      title={`刷新额度 · ${account.name}`}
      onClick={(event) => {
        event.preventDefault()
        event.stopPropagation()
        onRefresh(account)
      }}
    >
      <RefreshCw size={14} className={cn(busy && 'animate-spin')} />
    </Button>
  )
}

/**
 * 所有服务商共用的卡片外壳：同样的宽度、最小高度、头部层级和点击行为。
 * 中间内容由调用方决定（环形 / 进度条 / 余额）。
 */
function QuotaCardShell({
  account,
  busy,
  canRefresh,
  onRefresh,
  badge,
  children,
}: {
  account: DashboardQuotaAccount
  busy: boolean
  canRefresh: boolean
  onRefresh: (account: DashboardQuotaAccount) => void
  badge?: ReactNode
  children: ReactNode
}) {
  return (
    <Link to={`/accounts/${account.id}`} className="block h-full min-w-0">
      <Card className={cn('flex h-full flex-col hover:border-signal/35', CARD_HEIGHT)}>
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="flex min-w-0 flex-wrap items-center gap-2">
              <span className="truncate font-medium text-paper">{account.name}</span>
              <Badge tone="mist">{account.provider_label || account.provider}</Badge>
              {badge}
            </div>
            <div className="mt-1 text-xs text-mist-soft">更新于 {updatedLabel(account.updated_at)}</div>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            {canRefresh ? <RefreshButton account={account} busy={busy} onRefresh={onRefresh} /> : null}
            <ArrowUpRight size={15} className="text-mist-soft" aria-hidden="true" />
          </div>
        </div>
        <div className="mt-4 flex flex-1 flex-col">{children}</div>
      </Card>
    </Link>
  )
}

/** 多窗口（OpenCode Go、Grok、智谱）：环形仪表并排。 */
function RingQuotaCard(props: {
  account: DashboardQuotaAccount
  windows: QuotaWindow[]
  notes: QuotaNote[]
  busy: boolean
  canRefresh: boolean
  onRefresh: (account: DashboardQuotaAccount) => void
}) {
  const { account, windows, notes, busy, canRefresh, onRefresh } = props
  const tightest = windows.reduce<QuotaWindow | null>(
    (current, item) => (current === null || item.percent > current.percent ? item : current),
    null,
  )
  return (
    <QuotaCardShell
      account={account}
      busy={busy}
      canRefresh={canRefresh}
      onRefresh={onRefresh}
      badge={
        tightest && tightest.percent >= 60 ? (
          <Badge tone={tightest.percent >= 85 ? 'bad' : 'warn'}>
            {tightest.label} {percentLabel(tightest.percent)}%
          </Badge>
        ) : null
      }
    >
      <div className="grid flex-1 grid-cols-1 content-center gap-4 sm:grid-cols-3 sm:gap-2">
        {windows.map((item) => (
          <div key={item.label} className="flex items-center gap-3 sm:flex-col sm:gap-2">
            <Ring percent={item.percent} />
            <WindowMeta window={item} />
          </div>
        ))}
      </div>
      {notes.length ? (
        <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 border-t border-line/60 pt-2.5 text-[11px] text-mist-soft">
          {notes.map((note) => (
            <span key={note.label}>
              {note.label}
              {note.value ? <span className="ml-1 text-mist-strong">{note.value}</span> : null}
            </span>
          ))}
        </div>
      ) : null}
    </QuotaCardShell>
  )
}

/** 余额型（DeepSeek）：大字余额 + 构成说明。 */
function BalanceQuotaCard({
  account,
  notes,
  busy,
  canRefresh,
  onRefresh,
}: {
  account: DashboardQuotaAccount
  notes: QuotaNote[]
  busy: boolean
  canRefresh: boolean
  onRefresh: (account: DashboardQuotaAccount) => void
}) {
  const primary = notes[0]
  // 货币代码（CNY / USD）补「余额」，其它文本型额度直接用原标签
  const caption = /^[A-Z]{3}$/.test(primary.label) ? `${primary.label} 余额` : primary.label
  return (
    <QuotaCardShell account={account} busy={busy} canRefresh={canRefresh} onRefresh={onRefresh}>
      <div className="flex flex-1 flex-col justify-center">
        <div className="text-[11px] text-mist-soft">{caption}</div>
        <div className="mt-1 font-mono text-3xl tabular-nums text-signal">{primary.value}</div>
      </div>
      {notes.length > 1 ? (
        <div className="mt-3 space-y-1 border-t border-line/60 pt-2.5 text-[11px] text-mist-soft">
          {notes.slice(1).map((note) => (
            <div key={note.label} className="truncate" title={note.value}>
              {note.label} {note.value}
            </div>
          ))}
        </div>
      ) : null}
    </QuotaCardShell>
  )
}

/** 单窗口限额（Grok 等）：紧凑进度条。 */
function BarQuotaCard({
  account,
  windows,
  busy,
  canRefresh,
  onRefresh,
}: {
  account: DashboardQuotaAccount
  windows: QuotaWindow[]
  busy: boolean
  canRefresh: boolean
  onRefresh: (account: DashboardQuotaAccount) => void
}) {
  return (
    <QuotaCardShell account={account} busy={busy} canRefresh={canRefresh} onRefresh={onRefresh}>
      <div className="flex flex-1 flex-col justify-center gap-4">
        {windows.map((item) => (
          <div key={item.label} className="space-y-1.5">
            <div className="flex items-baseline justify-between gap-2 text-xs">
              <span className="truncate text-mist-strong">{item.label}</span>
              <span className={cn('font-mono tabular-nums', toneClass(item.percent))}>
                {percentLabel(item.percent)}%
              </span>
            </div>
            <div className="h-1.5 overflow-hidden rounded-full bg-ink">
              <div
                className={cn('h-full rounded-full transition-[width] duration-700 ease-out', toneBar(item.percent))}
                style={{ width: `${item.percent}%` }}
              />
            </div>
            <WindowMeta window={item} />
          </div>
        ))}
      </div>
    </QuotaCardShell>
  )
}

function EmptyQuotaCard({
  account,
  busy,
  canRefresh,
  onRefresh,
}: {
  account: DashboardQuotaAccount
  busy: boolean
  canRefresh: boolean
  onRefresh: (account: DashboardQuotaAccount) => void
}) {
  return (
    <QuotaCardShell account={account} busy={busy} canRefresh={canRefresh} onRefresh={onRefresh}>
      <div className="flex flex-1 items-center text-sm text-mist">
        {account.message || '还没有额度数据，点右上角刷新。'}
      </div>
    </QuotaCardShell>
  )
}

function QuotaSkeleton() {
  return (
    <Card className={cn('flex flex-col', CARD_HEIGHT)} aria-hidden="true">
      <div className="h-4 w-40 animate-pulse rounded bg-elevate" />
      <div className="mt-5 grid flex-1 grid-cols-1 content-center gap-4 sm:grid-cols-3">
        {[0, 1, 2].map((index) => (
          <div key={index} className="flex items-center gap-3 sm:flex-col">
            <div className="h-24 w-24 shrink-0 animate-pulse rounded-full bg-elevate" />
            <div className="space-y-2">
              <div className="h-3 w-16 animate-pulse rounded bg-elevate" />
              <div className="h-3 w-20 animate-pulse rounded bg-elevate" />
            </div>
          </div>
        ))}
      </div>
    </Card>
  )
}


/** 置顶账号的自定义排序：桌面拖动，移动端用上下箭头。 */
function QuotaOrderSheet({
  accounts,
  onClose,
  onSaved,
}: {
  accounts: DashboardQuotaAccount[]
  onClose: () => void
  onSaved: () => Promise<unknown> | void
}) {
  const [draft, setDraft] = useState(accounts)
  const [saving, setSaving] = useState(false)
  const [dragId, setDragId] = useState<number | null>(null)

  function move(id: number, delta: number) {
    setDraft((current) => {
      const index = current.findIndex((account) => account.id === id)
      const next = index + delta
      if (index < 0 || next < 0 || next >= current.length) return current
      const copy = current.slice()
      const [item] = copy.splice(index, 1)
      copy.splice(next, 0, item)
      return copy
    })
  }

  function dropOn(targetId: number) {
    if (dragId == null || dragId === targetId) return
    setDraft((current) => {
      const from = current.findIndex((account) => account.id === dragId)
      const to = current.findIndex((account) => account.id === targetId)
      if (from < 0 || to < 0) return current
      const copy = current.slice()
      const [item] = copy.splice(from, 1)
      copy.splice(to, 0, item)
      return copy
    })
  }

  async function save() {
    setSaving(true)
    try {
      await api.reorderPinnedAccounts(draft.map((account) => account.id))
      await onSaved()
      notifyOk('额度顺序已保存')
      onClose()
    } catch (error) {
      notifyBad(errorMessage(error, '保存顺序失败'))
    } finally {
      setSaving(false)
    }
  }

  return (
    <Sheet
      title="调整额度顺序"
      onClose={onClose}
      size="lg:max-w-lg"
      footer={
        <div className="flex items-center justify-end gap-2">
          <Button type="button" variant="ghost" onClick={onClose}>
            取消
          </Button>
          <Button type="button" disabled={saving} onClick={() => void save()}>
            保存顺序
          </Button>
        </div>
      }
    >
      <div className="space-y-2">
        <p className="text-xs text-mist-soft">按住拖动，或用右侧箭头调整；保存后概览与账号列表同步。</p>
        {draft.map((account, index) => (
          <div
            key={account.id}
            draggable
            onDragStart={() => setDragId(account.id)}
            onDragEnd={() => setDragId(null)}
            onDragOver={(event) => event.preventDefault()}
            onDrop={() => {
              dropOn(account.id)
              setDragId(null)
            }}
            className={cn(
              'flex items-center gap-2 rounded-lg border bg-panel-2 px-3 py-2 transition-colors',
              dragId === account.id ? 'border-signal/60 opacity-60' : 'border-line',
            )}
          >
            <GripVertical size={14} className="shrink-0 cursor-grab text-mist-soft" aria-hidden="true" />
            <div className="min-w-0 flex-1">
              <div className="truncate text-sm text-paper">{account.name}</div>
              <div className="truncate text-[11px] text-mist-soft">{account.provider_label}</div>
            </div>
            <span className="w-6 shrink-0 text-right font-mono text-[11px] tabular-nums text-mist-soft">
              {index + 1}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="px-1.5"
              disabled={index === 0}
              aria-label={`${account.name} 上移`}
              onClick={() => move(account.id, -1)}
            >
              <ChevronUp size={14} />
            </Button>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="px-1.5"
              disabled={index === draft.length - 1}
              aria-label={`${account.name} 下移`}
              onClick={() => move(account.id, 1)}
            >
              <ChevronDown size={14} />
            </Button>
          </div>
        ))}
      </div>
    </Sheet>
  )
}

/**
 * 概览顶部「套餐额度」：只展示置顶（特别关心）账号，没有置顶则整块隐藏。
 * 卡片尺寸与头部统一，内容按服务商类型切换，保证多张卡片能对齐。
 */
export function DashboardQuotas({
  accounts,
  loading,
}: {
  accounts?: DashboardQuotaAccount[]
  loading?: boolean
}) {
  const { can } = useSession()
  const canRefresh = can('accounts:quota')
  const queryClient = useQueryClient()
  const canReorder = can('accounts:update')
  const [busyId, setBusyId] = useState<number | null>(null)
  const [orderOpen, setOrderOpen] = useState(false)

  const visible = accounts ?? []

  async function refresh(account: DashboardQuotaAccount) {
    setBusyId(account.id)
    try {
      const result = await api.quota(account.id)
      if (result.ok === false) notifyBad(result.message || '额度查询失败')
      else notifyOk('额度已更新')
      await queryClient.invalidateQueries({ queryKey: ['dashboard'] })
    } catch (error) {
      notifyBad(errorMessage(error, '额度查询失败'))
    } finally {
      setBusyId(null)
    }
  }

  // 没有置顶账号时整块不占位；加载中仍先给骨架，避免页面跳动
  if (!loading && !visible.length) return null

  return (
    <section className="space-y-3" aria-label="套餐额度">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h2 className="text-xs uppercase tracking-[0.16em] text-mist">套餐额度</h2>
        <div className="flex items-center gap-3">
          {canReorder && visible.length > 1 ? (
            <button
              type="button"
              className="inline-flex items-center gap-1 text-xs text-signal hover:underline"
              onClick={() => setOrderOpen(true)}
            >
              <ListOrdered size={13} aria-hidden="true" />
              调整顺序
            </button>
          ) : null}
          <Link to="/accounts" className="text-xs text-signal hover:underline">
            管理账号
          </Link>
        </div>
      </div>

      {loading ? (
        <div className="grid gap-3 md:grid-cols-2">
          <QuotaSkeleton />
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          {visible.map((account) => {
            const parsed = parseQuota(account.items)
            if (!parsed.windows.length && !parsed.notes.length) {
              return (
                <EmptyQuotaCard
                  key={account.id}
                  account={account}
                  busy={busyId === account.id}
                  canRefresh={canRefresh}
                  onRefresh={refresh}
                />
              )
            }
            if (parsed.windows.length >= 2) {
              return (
                <RingQuotaCard
                  key={account.id}
                  account={account}
                  windows={parsed.windows}
                  notes={parsed.notes}
                  busy={busyId === account.id}
                  canRefresh={canRefresh}
                  onRefresh={refresh}
                />
              )
            }
            if (parsed.windows.length === 1) {
              return (
                <BarQuotaCard
                  key={account.id}
                  account={account}
                  windows={parsed.windows}
                  busy={busyId === account.id}
                  canRefresh={canRefresh}
                  onRefresh={refresh}
                />
              )
            }
            return (
              <BalanceQuotaCard
                key={account.id}
                account={account}
                notes={parsed.notes}
                busy={busyId === account.id}
                canRefresh={canRefresh}
                onRefresh={refresh}
              />
            )
          })}
        </div>
      )}

      {orderOpen && visible.length > 1 ? (
        <QuotaOrderSheet
          accounts={visible}
          onClose={() => setOrderOpen(false)}
          onSaved={() =>
            Promise.all([
              queryClient.invalidateQueries({ queryKey: ['dashboard'] }),
              queryClient.invalidateQueries({ queryKey: ['accounts'] }),
            ])
          }
        />
      ) : null}
    </section>
  )
}
