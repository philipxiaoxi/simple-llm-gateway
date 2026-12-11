import { useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { ArrowUpRight, ChevronDown, ChevronUp, GripVertical, ListOrdered, RefreshCw } from 'lucide-react'
import { Link } from 'react-router-dom'

import { api, type DashboardQuotaAccount } from '../lib/api'
import { useSession } from '../lib/session'
import { parseQuotaItems, percentLabel, quotaTone, resetCountdown, type QuotaNote, type QuotaWindow } from '../lib/quota'
import { notifyBad, notifyOk } from '../lib/toast'
import { cn, errorMessage, formatTime } from '../lib/utils'
import { Badge, Button, Card, Sheet } from './ui'

/** 所有额度卡共用的最小高度：内容可以不同，卡片尺寸保持一致，网格才能对齐。 */
const CARD_HEIGHT = 'md:min-h-[12rem]'
/** 卡片网格：3 个套餐刚好一行，套餐变多时按 1 → 2 → 3 列自然扩展。 */
const CARD_GRID = 'grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3'

const TONE_TEXT = { ok: 'text-signal', warn: 'text-warn', danger: 'text-danger' } as const
const TONE_BAR = { ok: 'bg-signal', warn: 'bg-warn', danger: 'bg-danger' } as const

function toneClass(percent: number) {
  return TONE_TEXT[quotaTone(percent)]
}

function toneBar(percent: number) {
  return TONE_BAR[quotaTone(percent)]
}

function updatedLabel(value: string | null | undefined) {
  if (!value) return '尚未刷新'
  const formatted = formatTime(value)
  return formatted.length >= 16 ? formatted.slice(5, 16) : formatted
}

/**
 * 单个计费窗口：标签、已用百分比、进度条、已用金额与重置倒计时。
 * 用横向进度条而不是环形仪表——窗口数量随套餐变化，条形可以自然堆叠，不挑数量。
 */
function QuotaWindowRow({ window: quota }: { window: QuotaWindow }) {
  return (
    <div className="min-w-0">
      <div className="flex items-baseline justify-between gap-2 text-xs">
        <span className="truncate text-mist-strong" title={quota.label}>
          {quota.label}
        </span>
        <span className={cn('shrink-0 font-mono tabular-nums', toneClass(quota.percent))}>
          {percentLabel(quota.percent)}%
          <span className="ml-1 font-sans text-[10px] text-mist-soft">已用</span>
        </span>
      </div>
      <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-ink">
        <div
          className={cn('h-full rounded-full transition-[width] duration-700 ease-out', toneBar(quota.percent))}
          style={{ width: `${quota.percent}%` }}
        />
      </div>
      <div className="mt-1 flex flex-wrap items-baseline justify-between gap-x-2 gap-y-0.5 text-[11px] text-mist-soft">
        {quota.limit != null && quota.used != null ? (
          <span className="font-mono tabular-nums">
            ${quota.used.toFixed(2)}
            <span className="opacity-70"> / ${quota.limit.toFixed(2)}</span>
          </span>
        ) : (
          <span />
        )}
        {quota.resetAt ? (
          <span title={`重置时间：${formatTime(quota.resetAt)}`}>{resetCountdown(quota.resetAt)}</span>
        ) : null}
      </div>
      {quota.note ? (
        <div className="mt-0.5 truncate text-[11px] text-mist-soft" title={quota.note}>
          {quota.note}
        </div>
      ) : null}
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

function tightestWindow(windows: QuotaWindow[]) {
  return windows.reduce<QuotaWindow | null>(
    (current, item) => (current === null || item.percent > current.percent ? item : current),
    null,
  )
}

/**
 * 统一的额度卡：不再按服务商拆成「环形 / 余额 / 进度条」三种版式。
 * 有计费窗口就渲染紧凑进度条（1–2 列自适应，窗口多也不会撑爆卡片），
 * 只有余额就渲染大字余额；底部统一放补充说明，保证多张卡片对齐。
 */
function QuotaCard({
  account,
  windows,
  notes,
  busy,
  canRefresh,
  onRefresh,
}: {
  account: DashboardQuotaAccount
  windows: QuotaWindow[]
  notes: QuotaNote[]
  busy: boolean
  canRefresh: boolean
  onRefresh: (account: DashboardQuotaAccount) => void
}) {
  const tightest = tightestWindow(windows)
  const primary = notes[0]
  // 货币代码（CNY / USD）补「余额」，其它文本型额度直接用原标签
  const caption = primary && /^[A-Z]{3}$/.test(primary.label) ? `${primary.label} 余额` : primary?.label
  const balanceNotes = windows.length ? notes : notes.slice(1)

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
      {windows.length ? (
        <div className={cn('grid flex-1 content-center gap-x-5 gap-y-3', windows.length > 1 && 'sm:grid-cols-2')}>
          {windows.map((item) => (
            <QuotaWindowRow key={item.label} window={item} />
          ))}
        </div>
      ) : (
        <div className="flex flex-1 flex-col justify-center">
          <div className="text-[11px] text-mist-soft">{caption}</div>
          <div className="mt-1 font-mono text-3xl tabular-nums text-signal">{primary?.value}</div>
        </div>
      )}

      {balanceNotes.length ? (
        <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 border-t border-line/60 pt-2.5 text-[11px] text-mist-soft">
          {balanceNotes.map((note) => (
            <span key={note.label} className="min-w-0 truncate" title={`${note.label} ${note.value}`}>
              {note.label}
              {note.value ? <span className="ml-1 text-mist-strong">{note.value}</span> : null}
            </span>
          ))}
        </div>
      ) : null}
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
      <div className="mt-5 flex flex-1 flex-col justify-center gap-4">
        {[0, 1].map((index) => (
          <div key={index} className="space-y-2">
            <div className="flex items-center justify-between">
              <div className="h-3 w-24 animate-pulse rounded bg-elevate" />
              <div className="h-3 w-10 animate-pulse rounded bg-elevate" />
            </div>
            <div className="h-1.5 w-full animate-pulse rounded-full bg-elevate" />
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
        <div className={CARD_GRID}>
          {[0, 1, 2].map((index) => (
            <QuotaSkeleton key={index} />
          ))}
        </div>
      ) : (
        <div className={CARD_GRID}>
          {visible.map((account) => {
            const parsed = parseQuotaItems(account.items)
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
            return (
              <QuotaCard
                key={account.id}
                account={account}
                windows={parsed.windows}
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
