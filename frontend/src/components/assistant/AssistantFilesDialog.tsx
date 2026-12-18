import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Clock3,
  Copy,
  Download,
  ExternalLink,
  FileAudio,
  FileImage,
  FileText,
  FileVideo,
  FolderOpen,
  HardDriveDownload,
  Loader2,
  Plus,
  Power,
  RefreshCw,
  Terminal,
  Trash2,
  Upload,
} from 'lucide-react'
import { useEffect, useRef, useState } from 'react'

import { api, type AssistantAttachment, type AssistantWorkspaceFile } from '../../lib/api'
import { notifyBad, notifyOk } from '../../lib/toast'
import { cn } from '../../lib/utils'
import { Button, Dialog, Input } from '../ui'

type Tab = 'staged' | 'workspace'
type DirFilter = 'all' | 'outputs' | 'work' | 'inputs' | 'skills'

const EXTEND_PRESETS = [
  { label: '+15 分钟', seconds: 15 * 60 },
  { label: '+30 分钟', seconds: 30 * 60 },
  { label: '+1 小时', seconds: 60 * 60 },
]

const TTL_PRESETS = [
  { label: '5 分钟', minutes: 5 },
  { label: '15 分钟', minutes: 15 },
  { label: '30 分钟', minutes: 30 },
  { label: '1 小时', minutes: 60 },
  { label: '2 小时', minutes: 120 },
]

function formatCountdown(seconds: number) {
  const safe = Math.max(0, Math.floor(seconds))
  const h = Math.floor(safe / 3600)
  const m = Math.floor((safe % 3600) / 60)
  const s = safe % 60
  const pad = (n: number) => String(n).padStart(2, '0')
  if (h > 0) return `${h}:${pad(m)}:${pad(s)}`
  return `${pad(m)}:${pad(s)}`
}

function formatClockTime(iso?: string | null) {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return ''
  return date.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

function FileKindIcon({ contentType, isImage }: { contentType: string; isImage?: boolean }) {
  if (isImage || contentType.startsWith('image/')) return <FileImage size={15} className="text-signal" />
  if (contentType.startsWith('audio/')) return <FileAudio size={15} className="text-info" />
  if (contentType.startsWith('video/')) return <FileVideo size={15} className="text-warn" />
  return <FileText size={15} className="text-mist" />
}

function sourceBadge(item: AssistantAttachment) {
  if (item.sandbox_path) {
    return { label: '沙箱产出', cls: 'border-signal/35 bg-signal/10 text-signal' }
  }
  if (item.source === 'artifact' || item.source === 'tool') {
    return { label: '工具产物', cls: 'border-info/35 bg-info/10 text-info' }
  }
  return { label: '已上传', cls: 'border-line bg-elevate text-mist' }
}

function dirBadge(dir: string) {
  if (dir === 'outputs') return 'border-signal/35 bg-signal/10 text-signal'
  if (dir === 'work') return 'border-info/35 bg-info/10 text-info'
  if (dir === 'inputs') return 'border-warn/35 bg-warn/10 text-warn'
  return 'border-line bg-elevate text-mist'
}

function triggerBrowserDownload(url: string, filename: string) {
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.rel = 'noreferrer noopener'
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
}

export function AssistantFilesDialog({
  conversationId,
  onClose,
}: {
  conversationId: string
  onClose: () => void
}) {
  const queryClient = useQueryClient()
  const [tab, setTab] = useState<Tab>('staged')
  const [dirFilter, setDirFilter] = useState<DirFilter>('all')
  const [uploading, setUploading] = useState(false)
  const [exportingPath, setExportingPath] = useState<string | null>(null)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [lifecyclePending, setLifecyclePending] = useState(false)
  const [customMinutes, setCustomMinutes] = useState('30')
  const [tick, setTick] = useState<{ key: string; elapsed: number }>({ key: '', elapsed: 0 })
  const uploadInputRef = useRef<HTMLInputElement | null>(null)

  const filesQuery = useQuery({
    queryKey: ['assistant', 'files', conversationId],
    queryFn: () => api.assistantConversationFiles(conversationId),
    staleTime: 5_000,
    retry: false,
  })

  const data = filesQuery.data
  const staged = data?.staged ?? []
  const workspace = data?.workspace
  const workspaceFiles = workspace?.files ?? []
  const filteredWorkspaceFiles =
    dirFilter === 'all'
      ? workspaceFiles
      : workspaceFiles.filter((item) => item.dir === dirFilter)

  const lifecycleKey = `${workspace?.container_id ?? ''}:${workspace?.expires_at ?? ''}:${workspace?.remaining_seconds ?? 0}`

  useEffect(() => {
    if (!workspace?.running) return
    const timer = window.setInterval(() => {
      setTick((prev) =>
        prev.key === lifecycleKey
          ? { key: lifecycleKey, elapsed: prev.elapsed + 1 }
          : { key: lifecycleKey, elapsed: 1 },
      )
    }, 1000)
    return () => window.clearInterval(timer)
  }, [workspace?.running, lifecycleKey])

  const elapsedSeconds = tick.key === lifecycleKey ? tick.elapsed : 0
  const liveRemainingSeconds = workspace?.running
    ? Math.max(0, (workspace.remaining_seconds ?? 0) - elapsedSeconds)
    : 0

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ['assistant', 'files', conversationId] })
  }

  const handleUpload = async (fileList: FileList | null) => {
    if (!fileList?.length) return
    setUploading(true)
    try {
      for (const file of Array.from(fileList)) {
        await api.uploadAssistantAttachment(file, conversationId)
      }
      notifyOk(`已上传 ${fileList.length} 个文件到会话暂存区`)
      refresh()
    } catch (caught) {
      notifyBad(caught instanceof Error ? caught.message : '上传失败')
    } finally {
      setUploading(false)
      if (uploadInputRef.current) uploadInputRef.current.value = ''
    }
  }

  const handleDelete = async (id: string) => {
    setDeletingId(id)
    try {
      await api.deleteAssistantAttachment(id)
      notifyOk('已删除暂存文件')
      refresh()
    } catch (caught) {
      notifyBad(caught instanceof Error ? caught.message : '删除失败')
    } finally {
      setDeletingId(null)
    }
  }

  const handleExportFromWorkspace = async (file: AssistantWorkspaceFile) => {
    setExportingPath(file.path)
    try {
      const exported = await api.exportAssistantSandboxFile(conversationId, { path: file.path })
      notifyOk(`已取出 ${exported.filename} 到会话暂存区`)
      refresh()
      triggerBrowserDownload(exported.force_download_url || exported.download_url, exported.filename)
    } catch (caught) {
      notifyBad(caught instanceof Error ? caught.message : '取出文件失败')
    } finally {
      setExportingPath(null)
    }
  }

  const handleExtend = async (seconds: number) => {
    setLifecyclePending(true)
    try {
      const updated = await api.updateAssistantSandboxLifecycle(conversationId, {
        extend_seconds: seconds,
      })
      notifyOk(`已续期，当前剩余 ${formatCountdown(updated.remaining_seconds ?? 0)}`)
      refresh()
    } catch (caught) {
      notifyBad(caught instanceof Error ? caught.message : '续期失败')
    } finally {
      setLifecyclePending(false)
    }
  }

  const handleSetTtlMinutes = async (minutes: number) => {
    if (!Number.isFinite(minutes) || minutes < 1 || minutes > 24 * 60) {
      notifyBad('过期时间需在 1 分钟到 1440 分钟（24 小时）之间')
      return
    }
    setLifecyclePending(true)
    try {
      const updated = await api.updateAssistantSandboxLifecycle(conversationId, {
        ttl_seconds: Math.round(minutes * 60),
      })
      notifyOk(`已将过期时间设为 ${Math.round(minutes)} 分钟（剩余 ${formatCountdown(updated.remaining_seconds ?? 0)}）`)
      refresh()
    } catch (caught) {
      notifyBad(caught instanceof Error ? caught.message : '设置过期时间失败')
    } finally {
      setLifecyclePending(false)
    }
  }

  const handleStopSandbox = async () => {
    setLifecyclePending(true)
    try {
      await api.stopAssistantSandbox(conversationId)
      notifyOk('沙箱容器已立即结束（暂存区文件保留不受影响）')
      refresh()
    } catch (caught) {
      notifyBad(caught instanceof Error ? caught.message : '结束容器失败')
    } finally {
      setLifecyclePending(false)
    }
  }

  const copyId = async (id: string) => {
    try {
      await navigator.clipboard.writeText(id)
      notifyOk('已复制附件 ID')
    } catch {
      notifyBad('复制失败')
    }
  }

  return (
    <Dialog
      title="会话文件与工作区"
      onClose={onClose}
      className="max-w-2xl"
      footer={
        <div className="flex items-center justify-between gap-2 text-[11px] text-mist-soft">
          <span>暂存区文件随本会话保留 7 天，不受沙箱结束或空闲回收影响。</span>
          <Button type="button" variant="ghost" onClick={onClose}>
            关闭
          </Button>
        </div>
      }
    >
      <div className="space-y-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="inline-flex rounded-lg border border-line bg-panel-2 p-0.5 text-xs">
            <button
              type="button"
              onClick={() => setTab('staged')}
              className={cn(
                'inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 font-medium transition-colors',
                tab === 'staged'
                  ? 'bg-panel text-paper shadow-sm'
                  : 'text-mist hover:text-paper',
              )}
            >
              <FolderOpen size={13} />
              会话暂存区
              <span className="rounded-full bg-elevate px-1.5 py-0.2 font-mono text-[10px] text-mist-soft">
                {staged.length}
              </span>
            </button>
            <button
              type="button"
              onClick={() => setTab('workspace')}
              className={cn(
                'inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 font-medium transition-colors',
                tab === 'workspace'
                  ? 'bg-panel text-paper shadow-sm'
                  : 'text-mist hover:text-paper',
              )}
            >
              <Terminal size={13} />
              沙箱工作区
              {workspace?.running ? (
                <span className="h-1.5 w-1.5 rounded-full bg-ok" />
              ) : null}
              <span className="rounded-full bg-elevate px-1.5 py-0.2 font-mono text-[10px] text-mist-soft">
                {workspaceFiles.length}
              </span>
            </button>
          </div>

          <div className="flex items-center gap-1.5">
            <input
              ref={uploadInputRef}
              type="file"
              multiple
              className="hidden"
              onChange={(event) => void handleUpload(event.target.files)}
            />
            {tab === 'staged' ? (
              <Button
                type="button"
                variant="line"
                size="sm"
                disabled={uploading}
                onClick={() => uploadInputRef.current?.click()}
              >
                {uploading ? <Loader2 size={13} className="animate-spin" /> : <Upload size={13} />}
                上传文件
              </Button>
            ) : null}
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={filesQuery.isFetching}
              onClick={() => void filesQuery.refetch()}
            >
              <RefreshCw size={13} className={filesQuery.isFetching ? 'animate-spin' : ''} />
              刷新
            </Button>
          </div>
        </div>

        {filesQuery.isLoading ? (
          <div className="flex items-center justify-center gap-2 py-12 text-xs text-mist">
            <Loader2 size={15} className="animate-spin" />
            正在读取会话文件…
          </div>
        ) : tab === 'staged' ? (
          staged.length === 0 ? (
            <div className="rounded-xl border border-dashed border-line bg-panel-2/40 px-4 py-10 text-center text-xs text-mist">
              当前会话还没有暂存文件。你可以直接上传文件，或让 AI 在沙箱 <code className="font-mono">/workspace/outputs/</code> 中生成文件（将自动暂存到此，保留 7 天）。
            </div>
          ) : (
            <div className="max-h-[420px] space-y-2 overflow-y-auto pr-1">
              {staged.map((item) => {
                const badge = sourceBadge(item)
                const downloadHref = item.force_download_url || item.download_url
                return (
                  <div
                    key={item.id}
                    className="flex items-center gap-3 rounded-xl border border-line bg-panel-2/50 px-3 py-2.5 text-xs transition-colors hover:border-line-strong"
                  >
                    {item.is_image ? (
                      <a
                        href={item.download_url}
                        target="_blank"
                        rel="noreferrer noopener"
                        className="h-10 w-10 shrink-0 overflow-hidden rounded-lg border border-line bg-ink/50"
                      >
                        <img src={item.download_url} alt={item.filename} className="h-full w-full object-cover" />
                      </a>
                    ) : (
                      <span className="flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-line bg-panel">
                        <FileKindIcon contentType={item.content_type} isImage={item.is_image} />
                      </span>
                    )}
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-1.5">
                        <span className="truncate font-medium text-paper" title={item.filename}>
                          {item.filename}
                        </span>
                        <span className={cn('shrink-0 rounded border px-1.5 py-0.5 text-[10px]', badge.cls)}>
                          {badge.label}
                        </span>
                      </div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] text-mist-soft">
                        <span>{item.size_label}</span>
                        <span className="truncate font-mono text-[10px]">{item.content_type}</span>
                        {item.sandbox_path ? (
                          <span className="truncate font-mono text-[10px] text-mist">{item.sandbox_path}</span>
                        ) : null}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-1">
                      <a
                        href={item.download_url}
                        target="_blank"
                        rel="noreferrer noopener"
                        title="在新标签页预览"
                        className="flex h-7 w-7 items-center justify-center rounded-md border border-line bg-panel text-mist transition-colors hover:border-signal/40 hover:text-signal"
                      >
                        <ExternalLink size={13} />
                      </a>
                      <a
                        href={downloadHref}
                        download={item.filename}
                        rel="noreferrer noopener"
                        title="下载文件"
                        className="flex h-7 items-center gap-1 rounded-md border border-line bg-panel px-2 text-[11px] text-paper transition-colors hover:border-signal/40 hover:text-signal"
                      >
                        <Download size={12} />
                        下载
                      </a>
                      <button
                        type="button"
                        title={`复制附件 ID：${item.id}`}
                        onClick={() => void copyId(item.id)}
                        className="flex h-7 w-7 items-center justify-center rounded-md border border-line bg-panel text-mist transition-colors hover:border-signal/40 hover:text-paper"
                      >
                        <Copy size={12} />
                      </button>
                      <button
                        type="button"
                        title="删除文件"
                        disabled={deletingId === item.id}
                        onClick={() => void handleDelete(item.id)}
                        className="flex h-7 w-7 items-center justify-center rounded-md border border-line bg-panel text-mist transition-colors hover:border-danger/40 hover:text-danger disabled:opacity-40"
                      >
                        {deletingId === item.id ? <Loader2 size={12} className="animate-spin" /> : <Trash2 size={12} />}
                      </button>
                    </div>
                  </div>
                )
              })}
            </div>
          )
        ) : !data?.can_use_sandbox ? (
          <div className="rounded-xl border border-dashed border-line bg-panel-2/40 px-4 py-10 text-center text-xs text-mist">
            当前账号未启用或未授权使用沙箱终端，请检查助手设置与角色权限。
          </div>
        ) : !workspace?.running ? (
          <div className="rounded-xl border border-dashed border-line bg-panel-2/40 px-4 py-10 text-center text-xs text-mist">
            当前会话没有运行中的沙箱容器（未启动或已结束/回收）。在对话中执行沙箱命令后将自动按需创建；已交付的文件仍在「会话暂存区」保留 7 天。
          </div>
        ) : (
          <div className="space-y-2.5">
            <div className="space-y-2.5 rounded-xl border border-line bg-panel-2/60 p-3 text-xs">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2 text-[11px] text-mist">
                  <span className="inline-flex items-center gap-1 font-medium text-ok">
                    <span className="h-2 w-2 animate-pulse rounded-full bg-ok" />
                    终端运行中
                  </span>
                  <span className="rounded bg-panel px-1.5 py-0.5 font-mono text-[10px] text-paper">
                    {workspace.container_id}
                  </span>
                  <span>{workspace.network_enabled ? '允许外网' : '断网隔离'}</span>
                  <span
                    className={cn(
                      'inline-flex items-center gap-1 rounded-full px-2 py-0.5 font-mono text-[10px] font-medium',
                      liveRemainingSeconds <= 180
                        ? 'bg-warn/15 text-warn'
                        : 'bg-signal/15 text-signal',
                    )}
                  >
                    <Clock3 size={10} />
                    剩余 {formatCountdown(liveRemainingSeconds)}
                    {workspace.expires_at ? `（${formatClockTime(workspace.expires_at)} 到期）` : ''}
                  </span>
                </div>
                <button
                  type="button"
                  disabled={lifecyclePending}
                  onClick={() => void handleStopSandbox()}
                  className="inline-flex h-7 items-center gap-1 rounded-md border border-danger/40 bg-danger/10 px-2.5 text-[11px] font-medium text-danger transition-colors hover:bg-danger/20 disabled:opacity-50"
                >
                  {lifecyclePending ? <Loader2 size={12} className="animate-spin" /> : <Power size={12} />}
                  立即结束容器
                </button>
              </div>

              <div className="flex flex-wrap items-center gap-2 border-t border-line/60 pt-2 text-[11px]">
                <span className="shrink-0 text-mist">快速续期：</span>
                {EXTEND_PRESETS.map((preset) => (
                  <button
                    key={preset.seconds}
                    type="button"
                    disabled={lifecyclePending}
                    onClick={() => void handleExtend(preset.seconds)}
                    className="inline-flex h-6 items-center gap-0.5 rounded-md border border-line bg-panel px-2 text-[11px] text-paper transition-colors hover:border-signal/40 hover:text-signal disabled:opacity-50"
                  >
                    <Plus size={10} />
                    {preset.label.replace(/^\+/, '')}
                  </button>
                ))}
              </div>

              <div className="flex flex-wrap items-center gap-1.5 border-t border-line/60 pt-2 text-[11px]">
                <span className="shrink-0 text-mist">设置过期时间：</span>
                {TTL_PRESETS.map((preset) => (
                  <button
                    key={preset.minutes}
                    type="button"
                    disabled={lifecyclePending}
                    onClick={() => void handleSetTtlMinutes(preset.minutes)}
                    className="inline-flex h-6 items-center rounded-md border border-line bg-panel px-2 text-[10px] text-mist transition-colors hover:border-signal/40 hover:text-paper disabled:opacity-50"
                  >
                    {preset.label}
                  </button>
                ))}
                <div className="ml-auto flex items-center gap-1">
                  <Input
                    type="number"
                    min={1}
                    max={1440}
                    value={customMinutes}
                    onChange={(event) => setCustomMinutes(event.target.value)}
                    className="h-6 w-16 px-2 text-center font-mono text-[11px]"
                    aria-label="自定义过期分钟数"
                  />
                  <span className="text-[10px] text-mist-soft">分钟</span>
                  <button
                    type="button"
                    disabled={lifecyclePending}
                    onClick={() => void handleSetTtlMinutes(Number(customMinutes))}
                    className="inline-flex h-6 items-center rounded-md border border-signal/40 bg-signal/15 px-2 text-[10px] font-medium text-signal transition-colors hover:bg-signal/25 disabled:opacity-50"
                  >
                    应用
                  </button>
                </div>
              </div>
            </div>

            <div className="flex items-center justify-between gap-2 px-0.5 text-[11px]">
              <span className="text-mist">容器目录文件</span>
              <div className="flex items-center gap-1">
                {(['all', 'outputs', 'work', 'inputs', 'skills'] as DirFilter[]).map((dir) => (
                  <button
                    key={dir}
                    type="button"
                    onClick={() => setDirFilter(dir)}
                    className={cn(
                      'rounded px-2 py-0.5 font-mono text-[10px] transition-colors',
                      dirFilter === dir
                        ? 'bg-signal/15 text-signal'
                        : 'text-mist hover:bg-elevate hover:text-paper',
                    )}
                  >
                    {dir === 'all' ? '全部' : dir}
                  </button>
                ))}
              </div>
            </div>

            {filteredWorkspaceFiles.length === 0 ? (
              <div className="rounded-xl border border-dashed border-line bg-panel-2/40 px-4 py-8 text-center text-xs text-mist">
                该目录下暂无文件。
              </div>
            ) : (
              <div className="max-h-[300px] space-y-1.5 overflow-y-auto pr-1">
                {filteredWorkspaceFiles.map((file) => {
                  const busy = exportingPath === file.path
                  return (
                    <div
                      key={file.path}
                      className="flex items-center gap-2.5 rounded-lg border border-line bg-panel-2/40 px-3 py-2 text-xs hover:border-line-strong"
                    >
                      <span className={cn('shrink-0 rounded border px-1.5 py-0.5 font-mono text-[10px]', dirBadge(file.dir))}>
                        {file.dir}
                      </span>
                      <div className="min-w-0 flex-1">
                        <div className="truncate font-mono text-[11px] text-paper" title={file.path}>
                          {file.rel}
                        </div>
                        <div className="text-[10px] text-mist-soft">{file.size_label}</div>
                      </div>
                      <button
                        type="button"
                        disabled={busy}
                        onClick={() => void handleExportFromWorkspace(file)}
                        className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-line bg-panel px-2.5 text-[11px] text-paper transition-colors hover:border-signal/40 hover:text-signal disabled:opacity-50"
                      >
                        {busy ? <Loader2 size={12} className="animate-spin" /> : <HardDriveDownload size={12} />}
                        取出下载
                      </button>
                    </div>
                  )
                })}
              </div>
            )}
          </div>
        )}
      </div>
    </Dialog>
  )
}
