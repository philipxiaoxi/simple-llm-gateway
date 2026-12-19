import {
  AlertTriangle,
  BookOpen,
  CheckCircle2,
  ChevronRight,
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
import { useState } from 'react'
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

function ToolIcon({ call, size = 13 }: { call: UiToolCall; size?: number }) {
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

const SENSITIVE_KEYS = new Set([
  'api_key',
  'api_key_encrypted',
  'password',
  'password_hash',
  'secret',
  'client_secret',
  'token',
  'access_token',
  'refresh_token',
  'key',
  'authorization',
])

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

function SearchResultsList({ result }: { result: unknown }) {
  const data = asRecord(result)
  const items = Array.isArray(data?.items) ? data.items : []
  if (!items.length) return null
  return (
    <div className="space-y-1">
      {items.slice(0, 6).map((raw, index) => {
        const item = asRecord(raw)
        if (!item) return null
        const method = String(item.method || (item.source === 'external' ? 'SDK' : 'MCP'))
        const title = String(item.path || item.tool || '')
        return (
          <div key={`${item.id || item.tool || index}`} className="flex min-w-0 items-start gap-2 rounded-lg bg-ink/35 px-2 py-1.5">
            <span className={cn('mt-0.5 shrink-0 rounded border px-1 py-0.5 font-mono text-[9px]', methodTone(method))}>
              {method}
            </span>
            <div className="min-w-0 flex-1">
              <div className="truncate font-mono text-[10px] text-paper">{title}</div>
              <div className="mt-0.5 line-clamp-1 text-[10px] text-mist">{String(item.summary || item.description || '')}</div>
            </div>
            {item.online === false ? (
              <span className="mt-0.5 shrink-0 text-[9px] text-danger">离线</span>
            ) : null}
          </div>
        )
      })}
      {items.length > 6 ? (
        <div className="px-1 text-[10px] text-mist-soft">还有 {items.length - 6} 项</div>
      ) : null}
    </div>
  )
}

export function ToolCallCard({
  call,
  onDecideApproval,
}: {
  call: UiToolCall
  onDecideApproval: (approvalId: string, decision: 'approve' | 'reject') => void
}) {
  const [expanded, setExpanded] = useState(false)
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

  const hasDetails = Boolean(
    isSearch ||
      (call.arguments && Object.keys(call.arguments).length > 0) ||
      call.result != null,
  )

  const progressPct =
    call.progress && typeof call.progress.progress === 'number'
      ? call.progress.total && call.progress.total > 0
        ? Math.min(100, Math.max(0, Math.round((call.progress.progress / call.progress.total) * 100)))
        : Math.min(100, Math.max(0, Math.round(call.progress.progress)))
      : null

  const label = toolLabel(innerTool || call.name)
  const secondaryMeta = call.progress?.message || call.summary || path || statusText

  const mediaAndArtifacts = (
    <>
      {images.length ? (
        <div className={cn('mt-1.5 grid gap-1.5', images.length > 1 ? 'grid-cols-2' : 'grid-cols-1')}>
          {images.map((url) => (
            <a
              key={url}
              href={url}
              target="_blank"
              rel="noreferrer noopener"
              className="group/image relative block overflow-hidden rounded-xl border border-line/80 bg-ink/50"
            >
              <img
                src={url}
                alt=""
                loading="lazy"
                className="aspect-video w-full object-cover transition-transform duration-300 group-hover/image:scale-[1.02]"
              />
            </a>
          ))}
        </div>
      ) : null}

      {audio.length ? (
        <div className="mt-1.5 space-y-1.5">
          {audio.map((item) => (
            <div key={item.downloadUrl} className="rounded-xl border border-line/70 bg-panel-2/60 p-2.5">
              <div className="mb-1.5 flex items-center gap-1.5 text-[11px] text-mist">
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
        <div className="mt-1.5 space-y-1.5">
          {video.map((item) => (
            <div key={item.downloadUrl} className="overflow-hidden rounded-xl border border-line/70 bg-ink/50">
              <video controls preload="metadata" src={item.downloadUrl} className="max-h-56 w-full bg-black">
                <track kind="captions" />
              </video>
              <div className="flex items-center justify-between gap-2 px-2.5 py-1.5 text-[11px] text-mist">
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
        <div className="mt-1.5 space-y-1">
          {artifacts.map((item) => (
            <a
              key={item.downloadUrl}
              href={item.forceDownloadUrl || item.downloadUrl}
              download={item.filename}
              rel="noreferrer noopener"
              className="flex items-center gap-2.5 rounded-xl border border-line/75 bg-panel-2/55 px-3 py-2 text-xs text-paper transition-colors hover:border-signal/45 hover:text-signal"
            >
              <FileText size={14} className="shrink-0 text-signal" />
              <span className="min-w-0 flex-1 truncate font-medium">{item.filename}</span>
              {item.sizeBytes ? (
                <span className="shrink-0 font-mono text-[10px] text-mist-soft">{formatBytes(item.sizeBytes)}</span>
              ) : null}
              <Download size={13} className="shrink-0 text-mist" />
            </a>
          ))}
        </div>
      ) : null}
    </>
  )

  // 沙箱终端专属卡片：极简暗色终端风格
  if (isSandboxExec && sandboxCommand && !approvalPending) {
    return (
      <div className="my-1 min-w-0">
        <div
          className={cn(
            'overflow-hidden rounded-xl border bg-ink/85 font-mono text-[11px]',
            call.status === 'error' ? 'border-danger/40' : 'border-line/80',
          )}
        >
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="flex w-full items-center gap-2 border-b border-line/50 bg-panel-2/50 px-3 py-1.5 text-left text-[10px] text-mist-soft transition-colors hover:text-paper"
          >
            {call.status === 'running' ? (
              <Loader2 size={11} className="shrink-0 animate-spin text-signal" />
            ) : (
              <Terminal size={11} className={cn('shrink-0', call.status === 'error' ? 'text-danger' : 'text-signal')} />
            )}
            <span className="min-w-0 flex-1 truncate">{sandboxWorkdir}</span>
            {call.latencyMs ? (
              <span className="shrink-0 tabular-nums text-mist-soft">{formatDuration(call.latencyMs)}</span>
            ) : null}
            {sandboxExitCode !== null ? (
              <span
                className={cn(
                  'shrink-0 rounded px-1.5 py-0.5 text-[9px] font-medium',
                  sandboxExitCode === 0 ? 'bg-ok/15 text-ok' : 'bg-danger/15 text-danger',
                )}
              >
                {sandboxExitCode === 0 ? 'OK' : `exit ${sandboxExitCode}`}
              </span>
            ) : null}
            <ChevronRight size={11} className={cn('shrink-0 transition-transform', expanded && 'rotate-90')} />
          </button>

          <div className="px-3 py-2">
            <pre className="overflow-x-auto whitespace-pre-wrap break-all leading-4 text-signal">
              $ {sandboxCommand}
            </pre>
            {sandboxStdout ? (
              <pre
                className={cn(
                  'mt-1.5 overflow-auto whitespace-pre-wrap break-all border-t border-line/35 pt-1.5 leading-4 text-paper/85',
                  expanded ? 'max-h-72' : 'max-h-28',
                )}
              >
                {sandboxStdout.length > 4000 ? `${sandboxStdout.slice(0, 4000)}\n…` : sandboxStdout}
              </pre>
            ) : null}
            {sandboxStderr ? (
              <pre className="mt-1.5 max-h-32 overflow-auto whitespace-pre-wrap break-all border-t border-danger/25 pt-1.5 leading-4 text-danger/90">
                {sandboxStderr.length > 2000 ? `${sandboxStderr.slice(0, 2000)}\n…` : sandboxStderr}
              </pre>
            ) : null}
            {call.error ? (
              <div className="mt-1.5 border-t border-danger/25 pt-1.5 font-sans text-[11px] text-danger">
                {call.error}
              </div>
            ) : null}
          </div>
        </div>
        {mediaAndArtifacts}
      </div>
    )
  }

  return (
    <div className="my-0.5 min-w-0">
      <div
        className={cn(
          'overflow-hidden rounded-xl border text-xs transition-colors',
          call.status === 'error'
            ? 'border-danger/35 bg-danger/5'
            : approvalPending && highRisk
              ? 'border-danger/45 bg-panel-2/60'
              : approvalPending
                ? 'border-warn/40 bg-panel-2/60'
                : 'border-line/70 bg-panel-2/45',
        )}
      >
        <div className="flex items-center gap-2 px-2.5 py-2">
          <button
            type="button"
            disabled={!hasDetails}
            onClick={() => hasDetails && setExpanded((v) => !v)}
            className="flex min-w-0 flex-1 items-center gap-2 text-left disabled:cursor-default"
          >
            <span
              className={cn(
                'flex h-5 w-5 shrink-0 items-center justify-center rounded-md',
                call.status === 'error'
                  ? 'bg-danger/12 text-danger'
                  : approvalPending && highRisk
                    ? 'bg-danger/12 text-danger'
                    : approvalPending
                      ? 'bg-warn/12 text-warn'
                      : call.status === 'running'
                        ? 'bg-signal/12 text-signal'
                        : 'bg-ok/12 text-ok',
              )}
            >
              {call.status === 'running' ? (
                <Loader2 size={12} className="animate-spin" />
              ) : call.status === 'error' ? (
                <AlertTriangle size={12} />
              ) : (
                <ToolIcon call={call} size={12} />
              )}
            </span>

            <div className="flex min-w-0 flex-1 items-center gap-1.5">
              {method ? (
                <span className={cn('shrink-0 rounded border px-1 py-0.5 font-mono text-[9px]', methodTone(method))}>
                  {method}
                </span>
              ) : isExternal ? (
                <span className="shrink-0 rounded border border-signal/30 bg-signal/10 px-1 py-0.5 font-mono text-[9px] text-signal">
                  SDK
                </span>
              ) : null}
              <span className="shrink-0 font-medium text-paper">{label}</span>
              {secondaryMeta ? (
                <span className="min-w-0 flex-1 truncate text-[11px] text-mist-soft">
                  {secondaryMeta}
                </span>
              ) : null}
            </div>

            {call.latencyMs ? (
              <span className="shrink-0 font-mono text-[10px] tabular-nums text-mist-soft">
                {formatDuration(call.latencyMs)}
              </span>
            ) : null}
            {hasDetails ? (
              <ChevronRight
                size={12}
                className={cn('shrink-0 text-mist-soft transition-transform', expanded && 'rotate-90')}
              />
            ) : null}
          </button>

          {isNavigate && navigatePath ? (
            <Link
              to={navigatePath}
              className="inline-flex h-6 shrink-0 items-center gap-1 rounded-md border border-line bg-panel px-2 text-[10px] text-paper transition-colors hover:border-signal/40 hover:text-signal"
            >
              <Compass size={11} />
              前往
            </Link>
          ) : externalHref && !artifacts.length ? (
            <a
              href={externalHref}
              target="_blank"
              rel="noreferrer noopener"
              className="inline-flex h-6 shrink-0 items-center gap-1 rounded-md border border-line bg-panel px-2 text-[10px] text-paper transition-colors hover:border-signal/40 hover:text-signal"
            >
              <ExternalLink size={11} />
              {download ? '下载' : '打开'}
            </a>
          ) : null}
        </div>

        {call.status === 'running' && call.progress ? (
          <div className="border-t border-line/50 px-3 py-1.5">
            <div className="h-1 w-full overflow-hidden rounded-full bg-elevate">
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
                  ? 'border-warn/25 bg-warn/6'
                  : 'border-line/50 bg-panel/40',
            )}
          >
            <div className="flex items-start gap-2">
              {highRisk ? (
                <ShieldAlert size={14} className={cn('mt-0.5 shrink-0', approvalPending ? 'text-danger' : 'text-mist')} />
              ) : (
                <ShieldCheck size={14} className={cn('mt-0.5 shrink-0', approvalPending ? 'text-warn' : 'text-mist')} />
              )}
              <div className="min-w-0 flex-1">
                <div className="flex items-center gap-1.5 text-xs font-medium text-paper">
                  <span>
                    {approvalPending
                      ? highRisk
                        ? '高危操作确认'
                        : '需要确认后执行'
                      : approval.status === 'executed'
                        ? '已批准执行'
                        : approval.status === 'rejected'
                          ? '已拒绝'
                          : approval.status === 'approved' || approval.status === 'pending'
                            ? '执行中'
                            : '执行失败'}
                  </span>
                </div>
                {approval.reason ? (
                  <div className="mt-0.5 text-[11px] leading-5 text-mist">{approval.reason}</div>
                ) : null}
                {approval.body != null ? (
                  <pre className="mt-1.5 max-h-28 overflow-auto rounded-lg border border-line/60 bg-ink/50 p-2 font-mono text-[10px] leading-4 text-mist-soft">
                    {jsonPreview(approval.body, 1600)}
                  </pre>
                ) : null}
                {approvalPending ? (
                  <div className="mt-2.5 flex items-center gap-2">
                    <button
                      type="button"
                      className={cn(
                        'inline-flex h-8 flex-1 items-center justify-center gap-1.5 rounded-lg px-3 text-xs font-medium transition-all hover:brightness-110 active:scale-[0.98] sm:flex-initial',
                        highRisk ? 'bg-danger text-white' : 'bg-signal text-on-signal',
                      )}
                      onClick={() => onDecideApproval(approval.id, 'approve')}
                    >
                      <CheckCircle2 size={13} />
                      批准
                    </button>
                    <button
                      type="button"
                      className="inline-flex h-8 flex-1 items-center justify-center gap-1.5 rounded-lg border border-line bg-panel px-3 text-xs text-mist transition-colors hover:border-danger/40 hover:text-danger sm:flex-initial"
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
          <div className="border-t border-danger/20 px-3 py-2 text-[11px] leading-5 text-danger">
            {call.error}
          </div>
        ) : null}

        {expanded ? (
          <div className="border-t border-line/50 bg-ink/45 px-3 py-2">
            {isSearch ? <SearchResultsList result={call.result} /> : null}
            {call.arguments && Object.keys(call.arguments).length > 0 ? (
              <pre className={cn('max-h-52 overflow-auto whitespace-pre-wrap break-all font-mono text-[10px] leading-4 text-mist', isSearch && 'mt-2 border-t border-line/40 pt-2')}>
                {jsonPreview(redactForDisplay(call.arguments))}
              </pre>
            ) : null}
            {!isSearch && call.result != null ? (
              <pre className="mt-2 max-h-56 overflow-auto whitespace-pre-wrap break-all border-t border-line/40 pt-2 font-mono text-[10px] leading-4 text-mist-soft">
                {jsonPreview(redactForDisplay(call.result))}
              </pre>
            ) : null}
          </div>
        ) : null}
      </div>

      {mediaAndArtifacts}
    </div>
  )
}
