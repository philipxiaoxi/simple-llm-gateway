import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Copy, Plus, Trash2 } from 'lucide-react'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { api, type Account, type UsageSource, type UsageSourceCreated } from '../lib/api'
import { Can, useCan } from '../lib/session'
import { notifyBad, notifyOk } from '../lib/toast'
import { cn, errorMessage, formatTime, formatTokenCount } from '../lib/utils'
import { Badge, Button, Card, Dialog, Field, Input, Switch } from './ui'

function parseUtcDate(value: string | null | undefined) {
  if (!value) return null
  const text = /[zZ]|[+-]\d{2}:\d{2}$/.test(value) ? value : `${value}Z`
  const parsed = new Date(text)
  return Number.isNaN(parsed.valueOf()) ? null : parsed
}

function lastSeenMeta(source: UsageSource) {
  if (!source.last_seen_at) return { label: '从未上报', tone: 'text-mist' }
  const seen = parseUtcDate(source.last_seen_at)
  if (!seen) return { label: formatTime(source.last_seen_at), tone: 'text-mist' }
  const stale = Date.now() - seen.valueOf() > 60 * 60 * 1000
  return { label: formatTime(source.last_seen_at), tone: stale ? 'text-warn' : 'text-signal' }
}

function TokenStat({ label, value, hint }: { label: string; value: number; hint?: string }) {
  return (
    <div className="min-w-0 rounded-lg border border-line/70 bg-panel/50 px-3 py-2" title={hint}>
      <div className="text-[11px] uppercase tracking-[0.12em] text-mist">{label}</div>
      <div className="mt-0.5 font-mono text-sm font-medium tabular-nums text-paper">{formatTokenCount(value)}</div>
    </div>
  )
}

export function UsageIngestCard({ account }: { account: Account }) {
  const queryClient = useQueryClient()
  const canView = useCan('accounts:view')
  const canUpdate = useCan('accounts:update')
  const [days, setDays] = useState<7 | 30>(30)
  const [dialogOpen, setDialogOpen] = useState(false)
  const [name, setName] = useState('')
  const [creating, setCreating] = useState(false)
  const [created, setCreated] = useState<UsageSourceCreated | null>(null)
  const [busyId, setBusyId] = useState<number | null>(null)

  const summaryQuery = useQuery({
    queryKey: ['usage-summary', account.id, days],
    queryFn: () => api.usageSummary(account.id, days),
    enabled: canView,
  })
  const sourcesQuery = useQuery({
    queryKey: ['usage-sources', account.id],
    queryFn: () => api.usageSources(account.id),
    enabled: canView,
  })
  const summary = summaryQuery.data
  const sources = sourcesQuery.data ?? []
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  const installCommand = created
    ? `iwr ${origin}/downloads/install-antigravity-collector.ps1 -OutFile $env:TEMP\\agy.ps1; powershell -ExecutionPolicy Bypass -File $env:TEMP\\agy.ps1 -Server ${origin} -Token ${created.token}`
    : ''
  const manualCommand = created
    ? `python "$env:APPDATA\\agy-usage\\antigravity_usage_collector.py" --server ${origin} --token ${created.token} --once`
    : ''

  async function copyText(text: string, message: string) {
    try {
      await navigator.clipboard.writeText(text)
      notifyOk(message)
    } catch (error) {
      notifyBad(errorMessage(error, '复制失败'))
    }
  }

  function closeDialog() {
    if (creating) return
    setDialogOpen(false)
    setCreated(null)
    setName('')
  }

  async function handleCreate() {
    const trimmed = name.trim()
    if (!trimmed || creating) return
    setCreating(true)
    try {
      const result = await api.createUsageSource(account.id, trimmed)
      setCreated(result)
      await queryClient.invalidateQueries({ queryKey: ['usage-sources', account.id] })
    } catch (error) {
      notifyBad(errorMessage(error, '创建采集端失败'))
    } finally {
      setCreating(false)
    }
  }

  async function toggleSource(source: UsageSource, enabled: boolean) {
    setBusyId(source.id)
    try {
      await api.updateUsageSource(account.id, source.id, { enabled })
      await queryClient.invalidateQueries({ queryKey: ['usage-sources', account.id] })
    } catch (error) {
      notifyBad(errorMessage(error, '更新采集端失败'))
    } finally {
      setBusyId(null)
    }
  }

  async function removeSource(source: UsageSource) {
    if (!window.confirm(`确认删除采集端「${source.name}」？删除后令牌立即失效，已导入的记录会保留。`)) return
    setBusyId(source.id)
    try {
      await api.deleteUsageSource(account.id, source.id)
      await queryClient.invalidateQueries({ queryKey: ['usage-sources', account.id] })
      notifyOk('已删除采集端')
    } catch (error) {
      notifyBad(errorMessage(error, '删除采集端失败'))
    } finally {
      setBusyId(null)
    }
  }

  if (!canView) return null

  return (
    <div className="space-y-4">
      <Card className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-xs uppercase tracking-[0.16em] text-mist">Antigravity 用量</div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="inline-flex overflow-hidden rounded-md border border-line">
              {([7, 30] as const).map((value) => (
                <button
                  key={value}
                  type="button"
                  onClick={() => setDays(value)}
                  className={cn(
                    'px-2.5 py-1 text-xs font-medium transition',
                    days === value ? 'bg-signal text-on-signal' : 'bg-panel-2 text-mist hover:text-paper',
                  )}
                >
                  近 {value} 天
                </button>
              ))}
            </div>
            <Link
              to={`/logs?account_id=${account.id}&protocol=antigravity`}
              className="text-xs font-medium text-signal hover:underline"
            >
              查看请求记录
            </Link>
          </div>
        </div>
        {summaryQuery.isPending ? (
          <div className="text-sm text-mist">正在读取用量汇总…</div>
        ) : summaryQuery.error ? (
          <div className="text-sm text-danger">{errorMessage(summaryQuery.error, '读取用量汇总失败')}</div>
        ) : (
          <>
            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div className="min-w-0 rounded-lg border border-line/70 bg-panel/50 px-3 py-2">
                <div className="text-[11px] uppercase tracking-[0.12em] text-mist">调用次数</div>
                <div className="mt-0.5 font-mono text-sm font-medium tabular-nums text-paper">
                  {(summary?.calls ?? 0).toLocaleString()}
                </div>
              </div>
              <TokenStat label="输入 Token" value={summary?.input_tokens ?? 0} />
              <TokenStat label="输出 Token" value={summary?.output_tokens ?? 0} />
              <TokenStat
                label="其中缓存命中"
                value={summary?.cache_read_tokens ?? 0}
                hint="缓存命中的输入 Token，已计入输入 Token 与总量"
              />
            </div>
            {summary?.models.length ? (
              <div className="space-y-1.5">
                <div className="text-xs text-mist">按模型</div>
                <div className="divide-y divide-line/60 rounded-lg border border-line/70">
                  {summary.models.slice(0, 6).map((item) => (
                    <div key={item.model} className="flex flex-wrap items-center justify-between gap-2 px-3 py-1.5 text-xs">
                      <span className="min-w-0 truncate font-mono text-paper" title={item.model}>
                        {item.model}
                      </span>
                      <span className="shrink-0 tabular-nums text-mist">
                        {item.calls.toLocaleString()} 次 · 输入 {formatTokenCount(item.input_tokens)} · 输出{' '}
                        {formatTokenCount(item.output_tokens)} · 缓存 {formatTokenCount(item.cache_read_tokens)}
                      </span>
                    </div>
                  ))}
                </div>
              </div>
            ) : (
              <div className="text-xs text-mist">该账号近期还没有导入用量，安装采集端后数据会自动出现在这里。</div>
            )}
          </>
        )}
      </Card>

      <Card className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="text-xs uppercase tracking-[0.16em] text-mist">本机采集端</div>
            <p className="mt-1 text-xs text-mist-soft">只上报模型名、Token 数、时间与对话 ID，不上传对话内容。</p>
          </div>
          <Can code="accounts:update">
            <Button type="button" variant="line" size="sm" onClick={() => setDialogOpen(true)}>
              <Plus size={14} />
              新建采集端
            </Button>
          </Can>
        </div>
        {sourcesQuery.isPending ? (
          <div className="text-sm text-mist">正在读取采集端…</div>
        ) : sources.length === 0 ? (
          <div className="text-sm text-mist">还没有采集端，点击「新建采集端」生成令牌并安装到本地电脑。</div>
        ) : (
          <div className="divide-y divide-line/60 rounded-lg border border-line/70">
            {sources.map((source) => {
              const seen = lastSeenMeta(source)
              return (
                <div key={source.id} className="flex flex-wrap items-start justify-between gap-3 px-3 py-2.5">
                  <div className="min-w-0 space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="truncate text-sm font-medium text-paper">{source.name}</span>
                      <Badge tone="mist" className="font-mono">
                        {source.token_prefix}
                      </Badge>
                      {!canUpdate && !source.enabled ? <Badge tone="mist">停用</Badge> : null}
                    </div>
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-mist">
                      <span className={seen.tone}>{seen.label}</span>
                      {source.last_ip ? <span className="font-mono">{source.last_ip}</span> : null}
                      {source.last_client_version ? <span>v{source.last_client_version}</span> : null}
                      {source.last_batch_rows != null ? <span>上次 {source.last_batch_rows} 行</span> : null}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <Can code="accounts:update">
                      <Switch
                        checked={source.enabled}
                        disabled={busyId === source.id}
                        onCheckedChange={(checked) => void toggleSource(source, checked)}
                        onLabel="启用"
                        offLabel="停用"
                      />
                    </Can>
                    <Can code="accounts:update">
                      <Button
                        type="button"
                        variant="ghost"
                        size="sm"
                        className="text-danger hover:bg-danger/10"
                        disabled={busyId === source.id}
                        onClick={() => void removeSource(source)}
                        aria-label={`删除采集端 ${source.name}`}
                        title="删除采集端"
                      >
                        <Trash2 size={14} />
                      </Button>
                    </Can>
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </Card>

      {dialogOpen ? (
        <Dialog
          title={created ? '采集端已创建' : '新建采集端'}
          onClose={closeDialog}
          className="max-w-2xl"
        >
          {created ? (
            <div className="grid gap-3 text-sm">
              <div className="rounded-lg border border-warn/40 bg-warn/10 px-3 py-2 text-warn">
                令牌只显示这一次，关闭后无法再次查看，请立即保存或安装。
              </div>
              <Field label="采集令牌">
                <div className="flex gap-2">
                  <Input readOnly value={created.token} className="font-mono text-xs" />
                  <Button
                    type="button"
                    variant="line"
                    className="shrink-0"
                    onClick={() => void copyText(created.token, '已复制采集令牌')}
                  >
                    <Copy size={14} />
                    复制
                  </Button>
                </div>
              </Field>
              <div className="grid gap-2">
                <div className="text-xs font-medium text-mist">一键安装命令（Windows PowerShell）</div>
                <pre className="max-h-32 overflow-auto rounded-lg border border-line bg-panel/60 p-2.5 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-all text-paper">
                  {installCommand}
                </pre>
                <div>
                  <Button
                    type="button"
                    variant="line"
                    size="sm"
                    onClick={() => void copyText(installCommand, '已复制安装命令')}
                  >
                    <Copy size={14} />
                    复制安装命令
                  </Button>
                </div>
              </div>
              <div className="grid gap-2">
                <div className="text-xs font-medium text-mist">手动运行命令</div>
                <pre className="max-h-24 overflow-auto rounded-lg border border-line bg-panel/60 p-2.5 font-mono text-[11px] leading-relaxed whitespace-pre-wrap break-all text-paper">
                  {manualCommand}
                </pre>
                <div>
                  <Button
                    type="button"
                    variant="line"
                    size="sm"
                    onClick={() => void copyText(manualCommand, '已复制运行命令')}
                  >
                    <Copy size={14} />
                    复制运行命令
                  </Button>
                </div>
              </div>
              <div className="flex justify-end">
                <Button type="button" onClick={closeDialog}>
                  完成
                </Button>
              </div>
            </div>
          ) : (
            <div className="grid gap-3">
              <Field label="名称">
                <Input
                  value={name}
                  maxLength={64}
                  onChange={(event) => setName(event.target.value)}
                  placeholder="例如：家里电脑"
                />
              </Field>
              <p className="text-xs text-mist">
                每个采集端令牌绑定当前账号；多台电脑可分别创建。关闭令牌弹窗后无法再次查看明文。
              </p>
              <div className="flex justify-end gap-2">
                <Button type="button" variant="ghost" onClick={closeDialog} disabled={creating}>
                  取消
                </Button>
                <Button
                  type="button"
                  disabled={!name.trim() || creating}
                  onClick={() => void handleCreate()}
                >
                  {creating ? '创建中…' : '创建'}
                </Button>
              </div>
            </div>
          )}
        </Dialog>
      ) : null}
    </div>
  )
}
