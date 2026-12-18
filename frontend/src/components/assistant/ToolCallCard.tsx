import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  ChevronDown,
  Clock3,
  Compass,
  Download,
  ExternalLink,
  FileAudio,
  FileSearch,
  FileText,
  FileUp,
  FileVideo,
  Loader2,
  PlugZap,
  Search,
  Server,
  ShieldAlert,
  ShieldCheck,
  Terminal,
  X,
} from 'lucide-react'
import { Link } from 'react-router-dom'

import { toolLabel, toolLink, toolStatusLabel } from '../../lib/assistant'
import { cn, formatDuration } from '../../lib/utils'
import type { UiToolCall } from './AssistantProvider'

type ArtifactItem = {
  filename: string
  contentType: string
  sizeBytes?: number
  downloadUrl: string
  forceDownloadUrl?: string
  expiresAt?: string
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : null
}

function formatBytes(bytes?: number) {
  if (!bytes || bytes <= 0) return ''
  if (bytes >= 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`
  return `${bytes} B`
}

function apiIdFor(call: UiToolCall): string {
  const fromArgs = typeof call.arguments.api_id === 'string' ? call.arguments.api_id : ''
  return fromArgs || call.approval?.api_id || ''
}

function methodOf(call: UiToolCall): string {
  const apiId = apiIdFor(call)
  return apiId.split(' ')[0] || call.approval?.method || ''
}

function pathOf(call: UiToolCall): string {
  const previewPath = call.approval?.preview?.path
  if (previewPath) return previewPath
  const apiId = apiIdFor(call)
  return apiId.split(' ').slice(1).join(' ') || call.approval?.path || ''
}

function ToolIcon({ call, size = 14 }: { call: UiToolCall; size?: number }) {
  const inner = call.name === 'mcp_call' ? String(call.arguments.tool_name || '') : ''
  if (inner.startsWith('ext_')) return <Server size={size} />
  if (call.name === 'api_search' || call.name === 'mcp_search' || call.name === 'skill_search') return <Search size={size} />
  if (call.name === 'api_describe' || call.name === 'mcp_describe' || call.name === 'read_output') return <FileSearch size={size} />
  if (call.name === 'skill_read') return <BookOpen size={size} />
  if (call.name === 'sandbox_exec') return <Terminal size={size} />
  if (call.name === 'sandbox_export') return <FileUp size={size} />
  if (call.name === 'task_wait') return <Clock3 size={size} />
  if (call.name === 'api_call' || call.name === 'mcp_call') return <PlugZap size={size} />
  if (call.name === 'ui_navigate') return <Compass size={size} />
  return <PlugZap size={size} />
}

function methodTone(method: string) {
  if (method === 'GET' || method === 'HEAD') return 'border-ok/30 bg-ok/10 text-ok'
  if (method === 'POST') return 'border-warn/35 bg-warn/10 text-warn'
  if (method === 'DELETE') return 'border-danger/35 bg-danger/10 text-danger'
  return 'border-info/30 bg-info/10 text-info'
}

function apiLink(call: UiToolCall): string | null {
  if (call.name === 'mcp_call') {
    const inner = String(call.arguments.tool_name || '')
    if (inner) return toolLink(inner, call.result)
  }
  const apiId = apiIdFor(call)
  const data = asRecord(call.result)
  const id = String(data?.id ?? data?.job_id ?? data?.site_id ?? '')
  if (!id) return toolLink(call.name, call.result)
  if (apiId.includes('/mcp/douyin')) return `/mcp-plaza/douyin/${id}`
  if (apiId.includes('/mcp/sites')) return `/mcp-plaza/sites/${id}`
  if (apiId.includes('/mcp/diagrams')) return `/mcp-plaza/diagrams/${id}`
  return toolLink(call.name, call.result)
}

function safeUrl(value: string | null): string | null {
  if (!value) return null
  if (value.startsWith('/') || /^https?:\/\//i.test(value)) return value
  return null
}

function collectArtifacts(result: unknown): ArtifactItem[] {
  const data = asRecord(result)
  if (!data) return []
  const rawList = Array.isArray(data.artifacts) ? data.artifacts : []
  const items: ArtifactItem[] = []
  for (const raw of rawList) {
    const rec = asRecord(raw)
    if (!rec) continue
    const url = safeUrl(String(rec.download_url ?? rec.url ?? ''))
    if (!url) continue
    items.push({
      filename: String(rec.filename ?? '产物文件'),
      contentType: String(rec.content_type ?? rec.mime_type ?? 'application/octet-stream'),
      sizeBytes: typeof rec.size_bytes === 'number' ? rec.size_bytes : undefined,
      downloadUrl: url,
      forceDownloadUrl: safeUrl(String(rec.force_download_url ?? '')) ?? undefined,
      expiresAt: typeof rec.expires_at === 'string' ? rec.expires_at : undefined,
    })
  }
  return items
}

function collectImages(result: unknown): string[] {
  const data = asRecord(result)
  if (!data) return []
  const nestedData = asRecord(data.data)
  const lists = [
    data.media,
    data.results,
    data.items,
    data.artifacts,
    nestedData?.media,
    nestedData?.results,
  ].filter(Array.isArray) as unknown[][]
  const urls: string[] = []
  for (const list of lists) {
    for (const item of list) {
      const record = asRecord(item)
      if (!record) continue
      const contentType = String(record.content_type ?? record.mime_type ?? '')
      const candidate = String(record.thumb_url ?? record.url ?? record.cover_url ?? record.image_url ?? record.download_url ?? '')
      if (!candidate) continue
      if (contentType && !contentType.startsWith('image/') && !record.thumb_url) continue
      if (!contentType && record.download_url && !/\.(png|jpe?g|webp|gif)(\?|$)/i.test(candidate)) continue
      if (!/^https?:\/\//.test(candidate) && !candidate.startsWith('/')) continue
      if (!urls.includes(candidate)) urls.push(candidate)
      if (urls.length >= 4) return urls
    }
  }
  const cover = String(data.cover_url ?? data.thumb_url ?? nestedData?.cover_url ?? '')
  if (cover && !urls.includes(cover)) urls.unshift(cover)
  return urls.slice(0, 4)
}

function collectMediaPlayers(result: unknown): { audio: ArtifactItem[]; video: ArtifactItem[] } {
  const artifacts = collectArtifacts(result)
  const audio: ArtifactItem[] = []
  const video: ArtifactItem[] = []
  for (const item of artifacts) {
    if (item.contentType.startsWith('audio/')) audio.push(item)
    else if (item.contentType.startsWith('video/')) video.push(item)
  }
  const data = asRecord(result)
  const nestedData = asRecord(data?.data)
  const mediaList = Array.isArray(data?.media)
    ? data.media
    : Array.isArray(nestedData?.media)
      ? nestedData.media
      : []
  for (const raw of mediaList) {
    const rec = asRecord(raw)
    if (!rec) continue
    const ct = String(rec.content_type ?? rec.mime_type ?? '')
    const url = safeUrl(String(rec.url ?? rec.download_url ?? ''))
    if (!url) continue
    if (ct.startsWith('video/') && !video.some((v) => v.downloadUrl === url)) {
      video.push({ filename: String(rec.filename ?? '视频产物'), contentType: ct, downloadUrl: url })
    } else if (ct.startsWith('audio/') && !audio.some((a) => a.downloadUrl === url)) {
      audio.push({ filename: String(rec.filename ?? '音频产物'), contentType: ct, downloadUrl: url })
    }
  }
  return { audio: audio.slice(0, 2), video: video.slice(0, 2) }
}

function collectDownload(result: unknown): string | null {
  const data = asRecord(result)
  if (!data) return null
  const direct = String(data.download_url ?? data.absolute_download_url ?? '')
  if (direct) return direct
  const lists = [data.media, data.results, data.items].filter(Array.isArray) as unknown[][]
  for (const list of lists) {
    for (const item of list) {
      const record = asRecord(item)
      if (!record) continue
      const value = String(record.download_url ?? record.absolute_download_url ?? record.url ?? '')
      if (value) return value
    }
  }
  return null
}

const SENSITIVE_KEYS = new Set(['api_key', 'api_key_encrypted', 'password', 'password_hash', 'secret', 'client_secret', 'token', 'access_token', 'refresh_token', 'key', 'authorization'])

function redactForDisplay(value: unknown, depth = 0): unknown {
  if (depth > 8) return value
  if (Array.isArray(value)) return value.map((item) => redactForDisplay(item, depth + 1))
  if (value && typeof value === 'object') {
    const result: Record<string, unknown> = {}
    for (const [key, item] of Object.entries(value as Record<string, unknown>)) {
      result[key] = SENSITIVE_KEYS.has(key.toLowerCase()) && item != null && item !== '' ? '***' : redactForDisplay(item, depth + 1)
    }
    return result
  }
  return value
}

function jsonPreview(value: unknown, max = 3600) {
  if (value == null) return ''
  try {
    const raw = JSON.stringify(value, null, 2)
    return raw.length > max ? `${raw.slice(0, max)}\n…` : raw
  } catch {
    return String(value)
  }
}

function SearchResults({ result, isMcp = false }: { result: unknown; isMcp?: boolean }) {
  const data = asRecord(result)
  const items = Array.isArray(data?.items) ? data.items : []
  if (!items.length) return null
  return (
    <details className="group border-t border-line/60">
      <summary className="flex cursor-pointer list-none items-center gap-1 px-3 py-2 text-[11px] text-mist transition-colors hover:text-paper [&::-webkit-details-marker]:hidden">
        <ChevronDown size={12} className="shrink-0 transition-transform group-open:rotate-180" />
        {isMcp ? '能力工具' : '接口信息'}
        <span className="text-mist-soft">· {items.length} 个</span>
      </summary>
      <div className="border-t border-line/60 px-2 py-1.5">
        {items.slice(0, 5).map((raw, index) => {
          const item = asRecord(raw)
          if (!item) return null
          const method = String(item.method || (item.source === 'external' ? 'SDK' : 'MCP'))
          const title = String(item.path || item.tool || '')
          return (
            <div key={`${item.id || item.tool || index}`} className="flex min-w-0 items-start gap-2 rounded-md px-1 py-1.5">
              <span className={cn('mt-0.5 shrink-0 rounded border px-1 py-0.5 font-mono text-[9px]', methodTone(method))}>
                {method}
              </span>
              <div className="min-w-0 flex-1">
                <div className="truncate font-mono text-[10px] text-mist-soft">{title}</div>
                <div className="mt-0.5 line-clamp-2 text-[11px] leading-4 text-mist">{String(item.summary || item.description || '')}</div>
              </div>
              {item.online === false ? (
                <span className="mt-0.5 shrink-0 text-[9px] text-danger">离线</span>
              ) : item.read_only === false || item.access === 'approval' ? (
                <span className="mt-0.5 shrink-0 text-[9px] text-warn">需审批</span>
              ) : null}
            </div>
          )
        })}
        {items.length > 5 ? <div className="px-1 py-1 text-[10px] text-mist-soft">还有 {items.length - 5} 个结果</div> : null}
      </div>
    </details>
  )
}

export function ToolCallCard({
  call,
  onDecideApproval,
}: {
  call: UiToolCall
  onDecideApproval: (approvalId: string, decision: 'approve' | 'reject') => void
}) {
  const method = methodOf(call)
  const path = pathOf(call)
  const approval = call.approval
  const approvalPending = approval?.status === 'pending'
  const highRisk = Boolean(approval?.high_risk)
  const images = collectImages(call.result)
  const artifacts = collectArtifacts(call.result)
  const { audio, video } = collectMediaPlayers(call.result)
  const download = collectDownload(call.result)
  const link = apiLink(call)
  const status = asRecord(call.result)?.status
  const statusText = typeof status === 'string' ? toolStatusLabel(status) : ''
  const isSearch = call.name === 'api_search' || call.name === 'mcp_search'
  const isDescribe = call.name === 'api_describe' || call.name === 'mcp_describe'
  const isNavigate = call.name === 'ui_navigate'
  const isSandboxExec = call.name === 'sandbox_exec'
  const sandboxResult = isSandboxExec ? asRecord(call.result) : null
  const sandboxCommand = isSandboxExec
    ? String(sandboxResult?.command ?? call.arguments.command ?? '')
    : ''
  const sandboxWorkdir = isSandboxExec
    ? String(sandboxResult?.workdir ?? call.arguments.workdir ?? '/workspace/work')
    : ''
  const sandboxStdout = isSandboxExec ? String(sandboxResult?.stdout ?? '') : ''
  const sandboxStderr = isSandboxExec ? String(sandboxResult?.stderr ?? '') : ''
  const sandboxExitCode =
    isSandboxExec && typeof sandboxResult?.exit_code === 'number'
      ? (sandboxResult.exit_code as number)
      : null
  const innerTool = call.name === 'mcp_call' ? String(call.arguments.tool_name || '') : ''
  const isExternal = innerTool.startsWith('ext_')
  const rawNavigatePath = isNavigate && call.ok ? String(asRecord(call.result)?.path || call.arguments.path || '') : ''
  const navigatePath = rawNavigatePath.startsWith('/') ? rawNavigatePath : ''
  const externalHref = safeUrl(download || link)

  const progressPct =
    call.progress && typeof call.progress.progress === 'number'
      ? call.progress.total && call.progress.total > 0
        ? Math.min(100, Math.max(0, Math.round((call.progress.progress / call.progress.total) * 100)))
        : Math.min(100, Math.max(0, Math.round(call.progress.progress)))
      : null

  return (
    <div
      className={cn(
        'mt-2 overflow-hidden rounded-xl border bg-panel/70 text-xs transition-colors',
        call.status === 'error'
          ? 'border-danger/35'
          : approvalPending && highRisk
            ? 'border-danger/50 shadow-[0_0_0_1px_rgba(244,63,94,0.12)]'
            : approvalPending
              ? 'border-warn/40 shadow-[0_0_0_1px_rgba(245,185,66,0.08)]'
              : 'border-line/80',
      )}
    >
      <div className="flex items-center gap-2 px-3 py-2.5">
        <span
          className={cn(
            'flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border',
            call.status === 'error'
              ? 'border-danger/30 bg-danger/10 text-danger'
              : approvalPending && highRisk
                ? 'border-danger/40 bg-danger/10 text-danger'
                : approvalPending
                  ? 'border-warn/30 bg-warn/10 text-warn'
                  : call.status === 'running'
                    ? 'border-signal/30 bg-signal/10 text-signal'
                    : 'border-ok/25 bg-ok/10 text-ok',
          )}
        >
          <ToolIcon call={call} />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 items-center gap-1.5">
            {method ? (
              <span className={cn('shrink-0 rounded border px-1 py-0.5 font-mono text-[9px]', methodTone(method))}>
                {method}
              </span>
            ) : isExternal ? (
              <span className="shrink-0 rounded border border-signal/30 bg-signal/10 px-1 py-0.5 font-mono text-[9px] text-signal">
                SDK
              </span>
            ) : null}
            <span className="truncate font-medium text-paper">{toolLabel(innerTool || call.name)}</span>
            {statusText ? <span className="shrink-0 text-mist-soft">· {statusText}</span> : null}
          </div>
          {path ? <div className="mt-0.5 truncate font-mono text-[10px] text-mist-soft">{path}</div> : null}
          <div className="mt-0.5 flex min-w-0 items-center gap-2 overflow-hidden text-[11px] text-mist-soft">
            {call.status === 'running' ? (
              <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap text-signal">
                <Loader2 size={11} className="animate-spin" />
                {call.progress?.message || '执行中'}
              </span>
            ) : call.status === 'waiting' ? (
              <span className={cn('inline-flex shrink-0 items-center gap-1 whitespace-nowrap', highRisk ? 'text-danger' : 'text-warn')}>
                <Clock3 size={11} /> {highRisk ? '高危审批' : '等待审批'}
              </span>
            ) : call.status === 'error' ? (
              <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap text-danger">
                <AlertTriangle size={11} /> 失败
              </span>
            ) : (
              <span className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap text-ok">
                <CheckCircle2 size={11} /> 完成
              </span>
            )}
            {call.latencyMs ? (
              <span className="shrink-0 whitespace-nowrap tabular-nums">{formatDuration(call.latencyMs)}</span>
            ) : null}
            {call.summary ? <span className="min-w-0 flex-1 truncate">{call.summary}</span> : null}
          </div>
        </div>
        {isNavigate && navigatePath ? (
          <Link
            to={navigatePath}
            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-line bg-panel-2 px-2 text-[11px] text-paper transition-colors hover:border-signal/40 hover:text-signal"
          >
            <Compass size={12} />
            打开
          </Link>
        ) : externalHref && !artifacts.length ? (
          <a
            href={externalHref}
            target="_blank"
            rel="noreferrer noopener"
            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-line bg-panel-2 px-2 text-[11px] text-paper transition-colors hover:border-signal/40 hover:text-signal"
          >
            <ExternalLink size={12} />
            {download ? '下载' : '打开'}
          </a>
        ) : null}
      </div>

      {call.status === 'running' && call.progress ? (
        <div className="border-t border-line/60 bg-ink/30 px-3 py-2">
          <div className="flex items-center justify-between gap-2 text-[10px] text-mist">
            <span className="truncate">{call.progress.message || '处理中…'}</span>
            {progressPct !== null ? <span className="shrink-0 font-mono tabular-nums text-signal">{progressPct}%</span> : null}
          </div>
          <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-elevate">
            <div
              className="h-full rounded-full bg-signal transition-all duration-300"
              style={{ width: `${progressPct !== null ? progressPct : 35}%` }}
            />
          </div>
        </div>
      ) : null}

      {approval ? (
        <div
          className={cn(
            'border-t px-3 py-2.5',
            approvalPending && highRisk
              ? 'border-danger/30 bg-danger/8'
              : approvalPending
                ? 'border-warn/25 bg-warn/5'
                : 'border-line/60 bg-panel-2/40',
          )}
        >
          <div className="flex items-start gap-2">
            {highRisk ? (
              <ShieldAlert size={14} className={cn('mt-0.5 shrink-0', approvalPending ? 'text-danger' : 'text-mist')} />
            ) : (
              <ShieldCheck size={14} className={cn('mt-0.5 shrink-0', approvalPending ? 'text-warn' : 'text-mist')} />
            )}
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2 text-[11px] font-medium text-paper">
                <span>
                  {approvalPending
                    ? highRisk
                      ? '高风险操作，请谨慎确认'
                      : '这个操作需要你确认'
                    : approval.status === 'executed'
                      ? '操作已执行'
                      : approval.status === 'rejected'
                        ? '操作已拒绝'
                        : approval.status === 'approved' || approval.status === 'pending'
                          ? '正在执行操作'
                          : '操作执行失败'}
                </span>
                {highRisk && approvalPending ? (
                  <span className="rounded bg-danger/20 px-1.5 py-0.5 text-[9px] text-danger">高危</span>
                ) : null}
              </div>
              {approval.reason ? (
                <div className="mt-1 text-[11px] leading-5 text-mist">{approval.reason}</div>
              ) : null}
              {approval.body != null ? (
                <pre className="mt-1.5 max-h-28 overflow-auto rounded-lg border border-line/60 bg-ink/40 p-2 font-mono text-[10px] leading-4 text-mist-soft">
                  {jsonPreview(approval.body, 1600)}
                </pre>
              ) : null}
              {approvalPending ? (
                <div className="mt-2 flex items-center gap-2">
                  <button
                    type="button"
                    className={cn(
                      'inline-flex h-8 items-center gap-1.5 rounded-md px-3 text-[11px] font-medium transition-all hover:brightness-110 active:scale-95',
                      highRisk ? 'bg-danger text-white' : 'bg-signal text-on-signal',
                    )}
                    onClick={() => onDecideApproval(approval.id, 'approve')}
                  >
                    <CheckCircle2 size={13} />
                    批准执行
                  </button>
                  <button
                    type="button"
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-line bg-panel px-3 text-[11px] text-mist transition-colors hover:border-danger/40 hover:text-danger"
                    onClick={() => onDecideApproval(approval.id, 'reject')}
                  >
                    <X size={13} />
                    拒绝
                  </button>
                </div>
              ) : null}
            </div>
          </div>
        </div>
      ) : null}

      {call.error && !approvalPending ? (
        <div className="border-t border-danger/20 bg-danger/5 px-3 py-2 text-[11px] leading-5 text-danger">
          {call.error}
        </div>
      ) : null}

      {isSearch ? <SearchResults result={call.result} isMcp={call.name === 'mcp_search'} /> : null}

      {isDescribe ? (
        <div className="border-t border-line/60 px-3 py-2 text-[11px] text-mist">
          已读取 {Array.isArray(asRecord(call.result)?.items) ? (asRecord(call.result)?.items as unknown[]).length : 0} 个定义。
        </div>
      ) : null}

      {isSandboxExec && sandboxCommand ? (
        <div className="border-t border-line/60 bg-ink/70 px-3 py-2 font-mono text-[11px]">
          <div className="flex items-center justify-between gap-2 text-[10px] text-mist-soft">
            <span className="truncate">{sandboxWorkdir}</span>
            <div className="flex shrink-0 items-center gap-1.5">
              {sandboxResult?.container_id ? (
                <span className="rounded bg-panel-2 px-1 py-0.5 text-[9px] text-mist-soft">
                  {String(sandboxResult.container_id)}
                </span>
              ) : null}
              {sandboxExitCode !== null ? (
                <span
                  className={cn(
                    'rounded px-1.5 py-0.5 text-[9px] font-medium',
                    sandboxExitCode === 0
                      ? 'bg-ok/15 text-ok'
                      : 'bg-danger/15 text-danger',
                  )}
                >
                  exit {sandboxExitCode}
                </span>
              ) : null}
            </div>
          </div>
          <pre className="mt-1 overflow-x-auto whitespace-pre-wrap break-all text-signal">
            $ {sandboxCommand}
          </pre>
          {sandboxStdout ? (
            <pre className="mt-1.5 max-h-48 overflow-auto whitespace-pre-wrap break-all border-t border-line/40 pt-1.5 leading-4 text-paper/90">
              {sandboxStdout.length > 4000 ? `${sandboxStdout.slice(0, 4000)}\n…[截断]` : sandboxStdout}
            </pre>
          ) : null}
          {sandboxStderr ? (
            <pre className="mt-1.5 max-h-36 overflow-auto whitespace-pre-wrap break-all border-t border-danger/25 pt-1.5 leading-4 text-danger/90">
              {sandboxStderr.length > 2000 ? `${sandboxStderr.slice(0, 2000)}\n…[截断]` : sandboxStderr}
            </pre>
          ) : null}
        </div>
      ) : null}

      {images.length ? (
        <div className={cn('grid gap-1.5 border-t border-line/60 p-2', images.length > 1 ? 'grid-cols-2' : 'grid-cols-1')}>
          {images.map((url) => (
            <a key={url} href={url} target="_blank" rel="noreferrer noopener" className="group/image relative block overflow-hidden rounded-lg border border-line bg-ink/60">
              <img src={url} alt="" loading="lazy" className="aspect-video w-full object-cover transition-transform duration-300 group-hover/image:scale-[1.02]" />
            </a>
          ))}
        </div>
      ) : null}

      {audio.length ? (
        <div className="space-y-1.5 border-t border-line/60 p-2">
          {audio.map((item) => (
            <div key={item.downloadUrl} className="rounded-lg border border-line/70 bg-ink/40 p-2">
              <div className="mb-1 flex items-center gap-1.5 text-[11px] text-mist">
                <FileAudio size={12} className="text-signal" />
                <span className="truncate">{item.filename}</span>
              </div>
              <audio controls preload="metadata" src={item.downloadUrl} className="h-8 w-full">
                <track kind="captions" />
              </audio>
            </div>
          ))}
        </div>
      ) : null}

      {video.length ? (
        <div className="space-y-1.5 border-t border-line/60 p-2">
          {video.map((item) => (
            <div key={item.downloadUrl} className="overflow-hidden rounded-lg border border-line/70 bg-ink/40">
              <video controls preload="metadata" src={item.downloadUrl} className="max-h-56 w-full bg-black">
                <track kind="captions" />
              </video>
              <div className="flex items-center justify-between gap-2 px-2 py-1 text-[10px] text-mist">
                <span className="inline-flex items-center gap-1 truncate">
                  <FileVideo size={11} className="text-signal" /> {item.filename}
                </span>
                <a href={item.downloadUrl} target="_blank" rel="noreferrer noopener" className="shrink-0 text-signal hover:underline">
                  下载
                </a>
              </div>
            </div>
          ))}
        </div>
      ) : null}

      {artifacts.length ? (
        <div className="space-y-1 border-t border-line/60 p-2">
          {artifacts.map((item) => (
            <a
              key={item.downloadUrl}
              href={item.forceDownloadUrl || item.downloadUrl}
              download={item.filename}
              rel="noreferrer noopener"
              className="flex items-center gap-2 rounded-lg border border-line/70 bg-panel-2/60 px-2.5 py-1.5 text-[11px] text-paper transition-colors hover:border-signal/40 hover:text-signal"
            >
              <FileText size={13} className="shrink-0 text-signal" />
              <span className="min-w-0 flex-1 truncate">{item.filename}</span>
              {item.sizeBytes ? <span className="shrink-0 text-[10px] text-mist-soft">{formatBytes(item.sizeBytes)}</span> : null}
              <Download size={12} className="shrink-0 text-mist" />
            </a>
          ))}
        </div>
      ) : null}

      {call.arguments && Object.keys(call.arguments).length ? (
        <details className="group border-t border-line/60">
          <summary className="flex cursor-pointer list-none items-center gap-1 px-3 py-2 text-[11px] text-mist transition-colors hover:text-paper [&::-webkit-details-marker]:hidden">
            <ChevronDown size={12} className="transition-transform group-open:rotate-180" />
            参数与结果
          </summary>
          <div className="max-h-64 overflow-auto border-t border-line/60 bg-ink/50 px-3 py-2">
            <pre className="whitespace-pre-wrap break-all font-mono text-[11px] leading-5 text-mist">
              {jsonPreview(redactForDisplay(call.arguments))}
            </pre>
            {call.result != null ? (
              <pre className="mt-2 whitespace-pre-wrap break-all border-t border-line/50 pt-2 font-mono text-[11px] leading-5 text-mist-soft">
                {jsonPreview(redactForDisplay(call.result))}
              </pre>
            ) : null}
          </div>
        </details>
      ) : null}
    </div>
  )
}
