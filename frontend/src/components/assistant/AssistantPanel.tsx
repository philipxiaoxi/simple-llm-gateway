import { useQuery, useQueryClient } from '@tanstack/react-query'
import { AnimatePresence, motion, useReducedMotion } from 'motion/react'
import {
  ArrowDown,
  ArrowUp,
  BookOpen,
  Check,
  CheckCircle2,
  Clock3,
  FolderOpen,
  History,
  ImageIcon,
  Loader2,
  MessageCircle,
  Minimize2,
  Paperclip,
  RotateCcw,
  Search,
  Settings2,
  Sparkles,
  Square,
  SquarePen,
  X,
} from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'

import { api, type AssistantSuggestion } from '../../lib/api'
import { useCan } from '../../lib/session'
import { notifyBad } from '../../lib/toast'
import { cn } from '../../lib/utils'
import { AssistantFilesDialog } from './AssistantFilesDialog'
import { AssistantHistoryDialog } from './AssistantHistoryDialog'
import { useAssistant } from './AssistantProvider'
import { AssistantSettingsDialog } from './AssistantSettingsDialog'
import { MessageBubble } from './MessageBubble'

const FALLBACK_SUGGESTIONS: AssistantSuggestion[] = [
  { label: '打开 MCP 广场', prompt: '帮我打开 MCP 广场' },
  { label: '查看最近的日志', prompt: '帮我看看最近的请求日志' },
  { label: '查看外部 SDK 服务', prompt: '列出当前在线的外部 SDK 服务和可用工具' },
  { label: '检索知识库', prompt: '在知识库里检索：' },
]

function formatTokens(n: number) {
  if (n >= 1000) return `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}k`
  return String(n)
}

export function AssistantPanel() {
  const {
    open,
    setOpen,
    messages,
    streaming,
    reconnecting,
    stage,
    error,
    conversationId,
    lastConversation,
    title,
    draft,
    setDraft,
    settings,
    settingsLoading,
    presets,
    activeModel,
    enabledSkills,
    contextStats,
    compacting,
    conversations,
    conversationsLoading,
    hasPendingApproval,
    pendingApprovals,
    pendingAttachments,
    uploadingAttachments,
    send,
    stop,
    newConversation,
    loadConversation,
    deleteConversation,
    decideApproval,
    decideBatchApprovals,
    regenerate,
    uploadFiles,
    removeAttachment,
    switchModelPreset,
    toggleDisclosedSkill,
    clearDisclosedSkills,
    compactContext,
    refreshSettings,
  } = useAssistant()
  const canManage = useCan('assistant:manage')
  const canViewSkills = useCan('skills:view')
  const reduce = useReducedMotion()
  const queryClient = useQueryClient()
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [filesOpen, setFilesOpen] = useState(false)
  const [skillsOpen, setSkillsOpen] = useState(false)
  const [skillFilter, setSkillFilter] = useState('')
  const [dragging, setDragging] = useState(false)
  const [nearBottom, setNearBottom] = useState(true)
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const contentRef = useRef<HTMLDivElement | null>(null)
  const nearBottomRef = useRef(true)
  const userScrollRef = useRef(false)
  const lastScrollTopRef = useRef(0)
  const inputRef = useRef<HTMLTextAreaElement | null>(null)
  const fileInputRef = useRef<HTMLInputElement | null>(null)

  const configured = Boolean(settings?.configured)
  const hasMessages = messages.length > 0
  const suggestionsQuery = useQuery({
    queryKey: ['assistant', 'suggestions'],
    queryFn: api.assistantSuggestions,
    enabled: open && !hasMessages,
    staleTime: 60_000,
    retry: false,
  })
  const skillsQuery = useQuery({
    queryKey: ['assistant', 'skills-picker'],
    queryFn: () => api.skills({}),
    enabled: open && (skillsOpen || enabledSkills.length > 0) && canViewSkills,
    staleTime: 60_000,
    retry: false,
  })
  const convFilesQuery = useQuery({
    queryKey: ['assistant', 'files', conversationId],
    queryFn: () => api.assistantConversationFiles(conversationId!),
    enabled: open && Boolean(conversationId),
    staleTime: 15_000,
    retry: false,
  })
  const stagedFilesCount = convFilesQuery.data?.staged.length ?? 0
  const sandboxRunning = Boolean(convFilesQuery.data?.workspace?.running)

  useEffect(() => {
    if (!streaming && open && conversationId) {
      void queryClient.invalidateQueries({ queryKey: ['assistant', 'files', conversationId] })
    }
  }, [streaming, open, conversationId, queryClient])
  const allSkills = useMemo(() => skillsQuery.data?.items ?? [], [skillsQuery.data?.items])
  const filteredSkills = useMemo(() => {
    const q = skillFilter.trim().toLowerCase()
    if (!q) return allSkills
    return allSkills.filter((skill) =>
      `${skill.name} ${skill.slug} ${skill.category} ${skill.description || ''}`
        .toLowerCase()
        .includes(q),
    )
  }, [allSkills, skillFilter])
  const skillNameMap = useMemo(
    () => new Map(allSkills.map((skill) => [skill.slug, skill.name])),
    [allSkills],
  )
  const suggestions =
    suggestionsQuery.data?.items?.length ? suggestionsQuery.data.items.slice(0, 6) : FALLBACK_SUGGESTIONS

  useEffect(() => {
    if (!open) return
    const timer = window.setTimeout(() => inputRef.current?.focus(), 120)
    return () => window.clearTimeout(timer)
  }, [open])

  useEffect(() => {
    if (!open) return
    const handler = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      if (settingsOpen || historyOpen) return
      if (skillsOpen) {
        setSkillsOpen(false)
        return
      }
      setOpen(false)
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [open, setOpen, settingsOpen, historyOpen, skillsOpen])

  useEffect(() => {
    const node = scrollRef.current
    if (!node || !nearBottomRef.current) return
    node.scrollTop = node.scrollHeight
  }, [messages, streaming, stage])

  useEffect(() => {
    if (streaming || !nearBottomRef.current) return
    const timer = window.setTimeout(() => {
      const node = scrollRef.current
      if (node && nearBottomRef.current) node.scrollTop = node.scrollHeight
    }, 80)
    return () => window.clearTimeout(timer)
  }, [streaming, messages])

  const scrollToBottom = (smooth = false) => {
    const node = scrollRef.current
    nearBottomRef.current = true
    userScrollRef.current = false
    setNearBottom(true)
    if (!node) return
    node.scrollTo({ top: node.scrollHeight, behavior: smooth ? 'smooth' : 'auto' })
  }

  const onScroll = () => {
    const node = scrollRef.current
    if (!node) return
    const movedUp = node.scrollTop < lastScrollTopRef.current - 4
    lastScrollTopRef.current = node.scrollTop
    if (!userScrollRef.current && !movedUp) return
    const next = node.scrollHeight - node.scrollTop - node.clientHeight < 80
    nearBottomRef.current = next
    setNearBottom(next)
  }

  useEffect(() => {
    const node = scrollRef.current
    const content = contentRef.current
    if (!node || !content || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => {
      if (nearBottomRef.current) node.scrollTop = node.scrollHeight
    })
    observer.observe(content)
    return () => observer.disconnect()
  }, [hasMessages])

  const canSend = (Boolean(draft.trim()) || pendingAttachments.length > 0) && !streaming && configured && !hasPendingApproval && !uploadingAttachments

  const submit = () => {
    if (!canSend) return
    const value = draft
    setDraft('')
    setSkillsOpen(false)
    scrollToBottom()
    void send(value)
  }

  const applySuggestion = (prompt: string) => {
    setDraft(prompt)
    inputRef.current?.focus()
  }

  const activePresetId =
    presets.find((item) => item.model === activeModel && !item.is_default)?.id ?? 'default'

  return (
    <AnimatePresence>
      {open ? (
        <>
          <motion.button
            type="button"
            aria-label="关闭助手"
            className="fixed inset-0 z-30 bg-black/45 backdrop-blur-[2px] lg:hidden"
            initial={reduce ? false : { opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            onClick={() => setOpen(false)}
          />
          <motion.aside
            role="dialog"
            aria-label="AI 助手"
            onDragOver={(event) => {
              event.preventDefault()
              if (!dragging) setDragging(true)
            }}
            onDragLeave={(event) => {
              if (event.currentTarget.contains(event.relatedTarget as Node | null)) return
              setDragging(false)
            }}
            onDrop={(event) => {
              event.preventDefault()
              setDragging(false)
              if (event.dataTransfer.files?.length) {
                void uploadFiles(event.dataTransfer.files)
              }
            }}
            className={cn(
              'fixed inset-0 z-40 flex h-[100dvh] flex-col overflow-hidden border-line bg-panel text-paper',
              'lg:inset-auto lg:bottom-6 lg:right-6 lg:h-[min(780px,calc(100dvh-3rem))] lg:w-[440px] lg:rounded-2xl lg:border lg:shadow-floating',
            )}
            initial={reduce ? false : { opacity: 0, y: 18, scale: 0.985 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={reduce ? { opacity: 0 } : { opacity: 0, y: 14, scale: 0.985 }}
            transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
          >
            {dragging ? (
              <div className="pointer-events-none absolute inset-0 z-30 flex items-center justify-center bg-panel/90 backdrop-blur-sm">
                <div className="rounded-2xl border-2 border-dashed border-signal/60 bg-signal/10 px-6 py-5 text-center">
                  <Paperclip size={24} className="mx-auto text-signal" />
                  <div className="mt-2 text-sm font-medium text-paper">松开即可上传文件或图片</div>
                  <div className="mt-0.5 text-xs text-mist">支持外部 SDK、文档解析、OCR 与多模态看图</div>
                </div>
              </div>
            ) : null}

            <header className="relative shrink-0 overflow-hidden border-b border-line-strong bg-panel-2 px-4 pb-3 pt-[calc(0.75rem+var(--safe-top))] lg:pt-3">
              <div className="pointer-events-none absolute inset-0 bg-[radial-gradient(circle_at_20%_0%,rgba(200,245,66,0.14),transparent_58%),radial-gradient(circle_at_90%_10%,rgba(110,200,255,0.12),transparent_48%)]" />
              <div className="relative flex items-center gap-3">
                <span className="relative flex h-10 w-10 shrink-0 items-center justify-center rounded-xl border border-signal/30 bg-gradient-to-br from-signal/25 via-panel-2 to-info/15 text-signal shadow-[inset_0_1px_0_rgba(255,255,255,0.12)]">
                  <Sparkles size={18} />
                  <span
                    className={cn(
                      'absolute -right-0.5 -top-0.5 h-2.5 w-2.5 rounded-full border-2 border-panel',
                      streaming ? 'animate-pulse bg-signal' : 'bg-signal',
                    )}
                  />
                </span>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-2">
                    <h2 className="truncate text-sm font-semibold tracking-wide">站点助手</h2>
                    {presets.length > 1 ? (
                      <select
                        aria-label="切换对话模型预设"
                        value={activePresetId}
                        disabled={streaming}
                        onChange={(event) => void switchModelPreset(event.target.value)}
                        className="max-w-[140px] truncate rounded-full border border-line bg-ink/60 px-2 py-0.5 font-mono text-[10px] text-paper outline-none transition-colors hover:border-signal/40 disabled:opacity-50"
                      >
                        {presets.map((preset) => (
                          <option key={preset.id} value={preset.id}>
                            {preset.label} · {preset.model}
                          </option>
                        ))}
                      </select>
                    ) : activeModel ? (
                      <span className="hidden max-w-[140px] truncate rounded-full border border-line bg-ink/50 px-2 py-0.5 font-mono text-[10px] text-mist-soft sm:inline">
                        {activeModel}
                      </span>
                    ) : null}
                  </div>
                  <div className="mt-0.5 truncate text-[11px] text-mist-soft">
                    {reconnecting
                      ? '正在恢复后台任务现场…'
                      : streaming
                        ? stage || '正在处理'
                        : title && title !== '新对话'
                          ? title
                          : '调用站内接口、MCP 与外部 SDK'}
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-0.5">
                  {lastConversation && !streaming ? (
                    <button
                      type="button"
                      aria-label="回到上一次对话"
                      title={`回到上一次对话：${lastConversation.title}`}
                      className="flex h-8 w-8 items-center justify-center rounded-md text-mist transition-colors hover:bg-elevate hover:text-paper"
                      onClick={() => void loadConversation(lastConversation.id)}
                    >
                      <RotateCcw size={16} />
                    </button>
                  ) : null}
                  {conversationId ? (
                    <button
                      type="button"
                      aria-label="会话文件与工作区"
                      title={sandboxRunning ? '会话文件暂存区与沙箱工作区（终端运行中）' : '会话文件暂存区与沙箱工作区'}
                      className="relative flex h-8 w-8 items-center justify-center rounded-md text-mist transition-colors hover:bg-elevate hover:text-paper"
                      onClick={() => setFilesOpen(true)}
                    >
                      <FolderOpen size={16} />
                      {sandboxRunning ? (
                        <span className="absolute bottom-1 left-1 h-2 w-2 rounded-full border border-panel bg-ok" />
                      ) : null}
                      {stagedFilesCount > 0 ? (
                        <span className="absolute right-0.5 top-0.5 flex h-3.5 min-w-[14px] items-center justify-center rounded-full bg-signal px-1 font-mono text-[9px] font-semibold text-on-signal">
                          {stagedFilesCount > 9 ? '9+' : stagedFilesCount}
                        </span>
                      ) : null}
                    </button>
                  ) : null}
                  <button
                    type="button"
                    aria-label="对话记录"
                    title="对话记录"
                    className="flex h-8 w-8 items-center justify-center rounded-md text-mist transition-colors hover:bg-elevate hover:text-paper"
                    onClick={() => setHistoryOpen(true)}
                  >
                    <History size={16} />
                  </button>
                  {canManage ? (
                    <button
                      type="button"
                      aria-label="助手设置"
                      title="助手设置"
                      className="flex h-8 w-8 items-center justify-center rounded-md text-mist transition-colors hover:bg-elevate hover:text-paper"
                      onClick={() => setSettingsOpen(true)}
                    >
                      <Settings2 size={16} />
                    </button>
                  ) : null}
                  <button
                    type="button"
                    aria-label="关闭助手"
                    title="关闭助手"
                    className="flex h-8 w-8 items-center justify-center rounded-md text-mist transition-colors hover:bg-elevate hover:text-paper"
                    onClick={() => setOpen(false)}
                  >
                    <X size={17} />
                  </button>
                </div>
              </div>
            </header>

            {!configured && !settingsLoading ? (
              <div className="flex shrink-0 items-center gap-2 border-b border-warn/20 bg-warn/10 px-4 py-2 text-[11px] leading-5 text-warn">
                <MessageCircle size={13} className="shrink-0" />
                <span className="min-w-0 flex-1">
                  {canManage ? '还没有配置对话模型，配好就能开始使用。' : '助手还没有配置对话模型，请联系管理员。'}
                </span>
                {canManage ? (
                  <button
                    type="button"
                    className="shrink-0 rounded-md border border-warn/40 px-2 py-0.5 font-medium text-warn transition-colors hover:bg-warn/10"
                    onClick={() => setSettingsOpen(true)}
                  >
                    去配置
                  </button>
                ) : null}
              </div>
            ) : null}

            {hasPendingApproval ? (
              <div className="flex shrink-0 items-center justify-between gap-2 border-b border-warn/20 bg-warn/10 px-4 py-1.5 text-[11px] leading-5 text-warn">
                <span className="inline-flex min-w-0 items-center gap-1.5">
                  <Clock3 size={13} className="shrink-0" />
                  <span className="truncate">
                    {pendingApprovals.length > 1
                      ? `有 ${pendingApprovals.length} 项操作等待确认`
                      : '有操作等待你确认，处理后可继续对话。'}
                  </span>
                </span>
                {pendingApprovals.length > 1 && !streaming ? (
                  <div className="flex shrink-0 items-center gap-1.5">
                    <button
                      type="button"
                      className="inline-flex items-center gap-1 rounded-md bg-signal px-2 py-0.5 text-[10px] font-medium text-on-signal hover:brightness-110"
                      onClick={() =>
                        void decideBatchApprovals(
                          pendingApprovals.map((item) => ({ approval_id: item.id, decision: 'approve' })),
                        )
                      }
                    >
                      <CheckCircle2 size={11} /> 全部批准
                    </button>
                    <button
                      type="button"
                      className="rounded-md border border-warn/40 px-2 py-0.5 text-[10px] text-warn hover:bg-danger/10 hover:text-danger"
                      onClick={() =>
                        void decideBatchApprovals(
                          pendingApprovals.map((item) => ({ approval_id: item.id, decision: 'reject' })),
                        )
                      }
                    >
                      全部拒绝
                    </button>
                  </div>
                ) : null}
              </div>
            ) : null}

            {error && configured ? (
              <div className="shrink-0 border-b border-danger/20 bg-danger/10 px-4 py-1.5 text-[11px] leading-5 text-danger">
                {error}
              </div>
            ) : null}

            <div className="relative min-h-0 flex-1">
              <div
                ref={scrollRef}
                role="log"
                aria-label="对话消息"
                onScroll={onScroll}
                onWheel={() => {
                  userScrollRef.current = true
                }}
                onTouchMove={() => {
                  userScrollRef.current = true
                }}
                className="assistant-scroll h-full overflow-y-auto overflow-x-hidden overscroll-none bg-panel bg-[radial-gradient(circle_at_50%_-10%,rgba(200,245,66,0.045),transparent_38%)] px-3 py-4 shadow-[inset_0_10px_18px_-18px_rgba(0,0,0,0.7)]"
              >
                {messages.length ? (
                  <div ref={contentRef} className="mx-auto grid w-full max-w-2xl content-start gap-4">
                    {messages.map((message) => (
                      <MessageBubble
                        key={message.id}
                        message={message}
                        disabled={streaming || hasPendingApproval}
                        onDecideApproval={(approvalId, decision) => void decideApproval(approvalId, decision)}
                        onRegenerate={(serverId, edited) => void regenerate(serverId, edited)}
                      />
                    ))}
                    {streaming && !messages.at(-1)?.pending && stage ? (
                      <div className="flex items-center gap-2 pl-9 text-[11px] text-mist-soft">
                        <Loader2 size={12} className="animate-spin text-signal" />
                        {stage}
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <div className="mx-auto flex h-full w-full max-w-md flex-col items-center justify-center px-4 pb-8 text-center">
                    <div className="relative mb-4 flex h-16 w-16 items-center justify-center rounded-2xl border border-signal/25 bg-gradient-to-br from-signal/20 via-panel-2 to-info/10 text-signal shadow-glow-soft">
                      <Sparkles size={28} />
                      <span className="absolute inset-0 rounded-2xl bg-signal/10 blur-xl" aria-hidden="true" />
                    </div>
                    <h3 className="text-base font-semibold text-paper">今天想做什么？</h3>
                    <p className="mt-1.5 max-w-xs text-xs leading-5 text-mist">
                      支持查询站内数据、调用外部 SDK 与 MCP 能力、拖放/粘贴文件，刷新页面自动恢复现场。
                    </p>
                    <div className="mt-5 grid w-full grid-cols-1 gap-2 sm:grid-cols-2">
                      {suggestions.map((item) => (
                        <button
                          key={item.prompt}
                          type="button"
                          disabled={!configured}
                          onClick={() => applySuggestion(item.prompt)}
                          className="group flex min-h-10 items-center justify-between gap-2 rounded-xl border border-line bg-panel-2/60 px-3 py-2 text-left text-xs text-paper transition-all hover:border-signal/35 hover:bg-signal/5 disabled:cursor-not-allowed disabled:opacity-40"
                        >
                          <span className="truncate">{item.label}</span>
                          <ArrowUp size={13} className="shrink-0 text-mist transition-transform group-hover:-translate-y-0.5 group-hover:text-signal" />
                        </button>
                      ))}
                    </div>
                    {lastConversation ? (
                      <button
                        type="button"
                        disabled={!configured}
                        onClick={() => void loadConversation(lastConversation.id)}
                        className="mt-4 inline-flex min-h-9 items-center gap-1.5 rounded-xl border border-line bg-panel-2/60 px-3 text-xs text-paper transition-colors hover:border-signal/35 hover:bg-signal/5 disabled:cursor-not-allowed disabled:opacity-40"
                      >
                        <RotateCcw size={13} className="text-signal" />
                        回到上一次对话
                        <span className="max-w-[180px] truncate text-mist-soft">· {lastConversation.title}</span>
                      </button>
                    ) : null}
                    <div className="mt-4 flex items-center gap-1.5 text-[10px] text-mist-soft">
                      <span className="h-1 w-1 rounded-full bg-signal" />
                      接口按当前账号权限调用，写操作需要审批
                    </div>
                  </div>
                )}
              </div>

              {!nearBottom && messages.length ? (
                <button
                  type="button"
                  className="absolute bottom-3 left-1/2 z-10 flex -translate-x-1/2 items-center gap-1 rounded-full border border-line bg-panel/95 px-3 py-1.5 text-[11px] text-mist shadow-menu backdrop-blur transition-colors hover:text-paper"
                  onClick={() => scrollToBottom(true)}
                >
                  <ArrowDown size={12} />
                  回到底部
                </button>
              ) : null}
            </div>

            <div className="relative shrink-0 border-t border-line bg-panel px-3 pb-[calc(0.75rem+env(safe-area-inset-bottom))] pt-2.5">
              {skillsOpen && canViewSkills ? (
                <div className="absolute bottom-full left-3 right-3 z-20 mb-2 flex max-h-72 flex-col overflow-hidden rounded-xl border border-line-strong bg-panel-2 shadow-floating">
                  <div className="flex items-center justify-between gap-2 border-b border-line/60 px-3 py-2 text-[11px] text-mist">
                    <span className="inline-flex min-w-0 items-center gap-1.5 font-medium text-paper">
                      <BookOpen size={12} className="shrink-0 text-signal" />
                      <span className="truncate">按需披露 Skills（仅勾选项对助手可见）</span>
                    </span>
                    <div className="flex shrink-0 items-center gap-2">
                      {enabledSkills.length ? (
                        <button
                          type="button"
                          className="text-[10px] text-mist hover:text-danger"
                          onClick={() => void clearDisclosedSkills()}
                        >
                          清空({enabledSkills.length})
                        </button>
                      ) : null}
                      <button type="button" className="text-mist hover:text-paper" onClick={() => setSkillsOpen(false)}>
                        <X size={13} />
                      </button>
                    </div>
                  </div>
                  <div className="border-b border-line/60 px-2.5 py-1.5">
                    <div className="flex items-center gap-1.5 rounded-lg border border-line bg-control px-2 py-1">
                      <Search size={12} className="shrink-0 text-mist-soft" />
                      <input
                        type="text"
                        value={skillFilter}
                        onChange={(event) => setSkillFilter(event.target.value)}
                        placeholder="按名称、分类或关键词筛选…"
                        className="w-full bg-transparent text-xs text-paper outline-none placeholder:text-mist-soft"
                      />
                      {skillFilter ? (
                        <button type="button" onClick={() => setSkillFilter('')} className="text-mist-soft hover:text-paper">
                          <X size={11} />
                        </button>
                      ) : null}
                    </div>
                  </div>
                  <div className="flex-1 overflow-y-auto p-1.5">
                    {skillsQuery.isPending ? (
                      <div className="px-2 py-4 text-center text-xs text-mist">加载 Skills…</div>
                    ) : filteredSkills.length ? (
                      <div className="grid gap-1">
                        {filteredSkills.map((skill) => {
                          const checked = enabledSkills.includes(skill.slug)
                          return (
                            <button
                              key={skill.id}
                              type="button"
                              onClick={() => void toggleDisclosedSkill(skill.slug)}
                              className={cn(
                                'flex items-start gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition-colors',
                                checked ? 'bg-signal/15 text-paper' : 'text-paper hover:bg-elevate',
                              )}
                            >
                              <span
                                className={cn(
                                  'mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border',
                                  checked ? 'border-signal bg-signal text-on-signal' : 'border-line bg-panel',
                                )}
                              >
                                {checked ? <Check size={10} /> : null}
                              </span>
                              <span className="min-w-0 flex-1">
                                <span className="flex items-center gap-1.5">
                                  <span className="truncate font-medium">{skill.name}</span>
                                  <span className="shrink-0 rounded bg-ink/40 px-1 py-0.5 text-[9px] text-mist-soft">
                                    {skill.category}
                                  </span>
                                </span>
                                {skill.description ? (
                                  <span className="mt-0.5 line-clamp-1 block text-[10px] text-mist">
                                    {skill.description}
                                  </span>
                                ) : null}
                              </span>
                            </button>
                          )
                        })}
                      </div>
                    ) : (
                      <div className="px-2 py-4 text-center text-xs text-mist">
                        {skillFilter ? '没有匹配的 Skill' : '暂无可用 Skills'}
                      </div>
                    )}
                  </div>
                </div>
              ) : null}

              <div className="mx-auto w-full max-w-2xl">
                {pendingAttachments.length || enabledSkills.length || uploadingAttachments ? (
                  <div className="mb-2 flex flex-wrap items-center gap-1.5">
                    {enabledSkills.map((slug) => (
                      <span
                        key={slug}
                        title={`已对当前会话披露：${slug}`}
                        className="inline-flex max-w-[190px] items-center gap-1 rounded-lg border border-signal/35 bg-signal/10 px-2 py-0.5 text-[11px] text-signal"
                      >
                        <BookOpen size={11} className="shrink-0" />
                        <span className="truncate">{skillNameMap.get(slug) || slug}</span>
                        <button type="button" onClick={() => void toggleDisclosedSkill(slug)} aria-label="取消披露此 Skill">
                          <X size={11} />
                        </button>
                      </span>
                    ))}
                    {pendingAttachments.map((att) => (
                      <span
                        key={att.id}
                        className="inline-flex max-w-[200px] items-center gap-1.5 rounded-lg border border-line bg-panel-2 px-2 py-1 text-[11px] text-paper"
                      >
                        {att.is_image ? <ImageIcon size={12} className="shrink-0 text-signal" /> : <Paperclip size={12} className="shrink-0 text-signal" />}
                        <span className="truncate">{att.filename}</span>
                        <span className="shrink-0 text-[10px] text-mist-soft">{att.size_label}</span>
                        <button
                          type="button"
                          aria-label="删除附件"
                          className="shrink-0 text-mist hover:text-danger"
                          onClick={() => void removeAttachment(att.id)}
                        >
                          <X size={11} />
                        </button>
                      </span>
                    ))}
                    {uploadingAttachments ? (
                      <span className="inline-flex items-center gap-1 rounded-lg border border-line bg-panel-2 px-2 py-1 text-[11px] text-mist">
                        <Loader2 size={11} className="animate-spin text-signal" /> 上传中…
                      </span>
                    ) : null}
                  </div>
                ) : null}

                <input
                  ref={fileInputRef}
                  type="file"
                  multiple
                  className="hidden"
                  onChange={(event) => {
                    if (event.target.files?.length) {
                      void uploadFiles(event.target.files)
                      event.target.value = ''
                    }
                  }}
                />

                <div className="flex items-end gap-1.5 rounded-2xl border border-line-strong bg-control p-1.5 shadow-[inset_0_1px_0_rgba(255,255,255,0.04)] transition-[border-color,box-shadow] focus-within:border-signal/60 focus-within:ring-2 focus-within:ring-signal/15">
                  <button
                    type="button"
                    aria-label="新建对话"
                    title="新建对话"
                    disabled={streaming}
                    className="mb-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-xl text-mist transition-colors hover:bg-elevate hover:text-paper disabled:opacity-35"
                    onClick={newConversation}
                  >
                    <SquarePen size={16} />
                  </button>
                  <button
                    type="button"
                    aria-label="上传附件"
                    title="上传文件或图片（也支持拖拽或 Ctrl+V 粘贴）"
                    disabled={!configured || streaming || uploadingAttachments}
                    className="mb-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-xl text-mist transition-colors hover:bg-elevate hover:text-paper disabled:opacity-35"
                    onClick={() => fileInputRef.current?.click()}
                  >
                    <Paperclip size={16} />
                  </button>
                  {canViewSkills ? (
                    <button
                      type="button"
                      aria-label="按需披露 Skills"
                      title="按需选择要向助手披露的 Skills（默认不暴露，输入 / 也可快速打开）"
                      disabled={!configured || streaming}
                      className={cn(
                        'relative mb-0.5 flex h-9 w-9 shrink-0 items-center justify-center rounded-xl transition-colors disabled:opacity-35',
                        skillsOpen || enabledSkills.length
                          ? 'bg-signal/15 text-signal'
                          : 'text-mist hover:bg-elevate hover:text-paper',
                      )}
                      onClick={() => setSkillsOpen((v) => !v)}
                    >
                      <BookOpen size={15} />
                      {enabledSkills.length ? (
                        <span className="absolute -right-0.5 -top-0.5 flex h-4 min-w-4 items-center justify-center rounded-full bg-signal px-1 text-[9px] font-semibold text-on-signal">
                          {enabledSkills.length}
                        </span>
                      ) : null}
                    </button>
                  ) : null}
                  <textarea
                    ref={inputRef}
                    value={draft}
                    onChange={(event) => {
                      const val = event.target.value
                      setDraft(val)
                      if (canViewSkills && val === '/') {
                        setSkillsOpen(true)
                        setSkillFilter('')
                      }
                    }}
                    onPaste={(event) => {
                      const files = Array.from(event.clipboardData.files || [])
                      if (files.length) {
                        event.preventDefault()
                        void uploadFiles(files)
                      }
                    }}
                    onKeyDown={(event) => {
                      if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                        event.preventDefault()
                        submit()
                      }
                    }}
                    rows={1}
                    placeholder={
                      !configured
                        ? '请先配置对话模型'
                        : hasPendingApproval
                          ? '请先处理待审批操作'
                          : '描述任务，或粘贴/拖拽文件…'
                    }
                    disabled={!configured || hasPendingApproval}
                    className="max-h-32 min-h-10 flex-1 resize-none bg-transparent px-2 py-2 text-sm leading-5 text-paper outline-none placeholder:text-mist-soft disabled:cursor-not-allowed"
                  />
                  {streaming ? (
                    <button
                      type="button"
                      aria-label="停止生成"
                      title="停止生成"
                      className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-line bg-panel text-paper transition-colors hover:border-danger/40 hover:text-danger"
                      onClick={stop}
                    >
                      <Square size={14} fill="currentColor" />
                    </button>
                  ) : (
                    <button
                      type="button"
                      aria-label="发送"
                      title="发送"
                      disabled={!canSend}
                      className={cn(
                        'flex h-9 w-9 shrink-0 items-center justify-center rounded-xl transition-all',
                        canSend
                          ? 'bg-signal text-on-signal shadow-[0_6px_20px_-8px_rgba(200,245,66,0.8)] hover:brightness-110 active:scale-95'
                          : 'bg-elevate text-mist-soft',
                      )}
                      onClick={submit}
                    >
                      <ArrowUp size={17} />
                    </button>
                  )}
                </div>
                <div className="mt-1.5 flex items-center justify-between gap-2 px-1 text-[10px] text-mist-soft">
                  <span className="truncate">Enter 发送 · 粘贴/拖放文件 · 输入 / 选 Skill</span>
                  <div className="flex shrink-0 items-center gap-2">
                    {contextStats && messages.length > 0 ? (
                      <div className="inline-flex items-center gap-1.5">
                        <span
                          title={`估算上下文：${contextStats.estimated_tokens} / ${contextStats.context_window} tokens${contextStats.has_summary ? '（含已压缩摘要）' : ''}`}
                          className={cn(
                            'inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[9px] tabular-nums',
                            contextStats.usage_ratio >= 0.85
                              ? 'bg-danger/15 text-danger'
                              : contextStats.usage_ratio >= 0.65
                                ? 'bg-warn/15 text-warn'
                                : 'bg-elevate text-mist',
                          )}
                        >
                          {formatTokens(contextStats.estimated_tokens)}/{formatTokens(contextStats.context_window)}
                          {contextStats.has_summary ? '·已压缩' : ''}
                        </span>
                        {conversationId && !streaming ? (
                          <button
                            type="button"
                            disabled={compacting}
                            title="手动压缩较早对话上下文，释放窗口空间"
                            onClick={() => void compactContext()}
                            className="inline-flex items-center gap-0.5 rounded px-1 py-0.5 text-[10px] text-mist transition-colors hover:bg-elevate hover:text-signal disabled:opacity-40"
                          >
                            {compacting ? <Loader2 size={10} className="animate-spin" /> : <Minimize2 size={10} />}
                            <span>压缩</span>
                          </button>
                        ) : null}
                      </div>
                    ) : (
                      <span className="truncate">
                        {hasPendingApproval ? '等待审批' : streaming ? stage || '正在处理' : activeModel || '未配置模型'}
                      </span>
                    )}
                  </div>
                </div>
              </div>
            </div>
          </motion.aside>

          {settingsOpen && settings ? (
            <AssistantSettingsDialog
              settings={settings}
              onClose={() => setSettingsOpen(false)}
              onSaved={async () => {
                await refreshSettings()
              }}
            />
          ) : null}
          {filesOpen && conversationId ? (
            <AssistantFilesDialog
              conversationId={conversationId}
              onClose={() => setFilesOpen(false)}
            />
          ) : null}
          {historyOpen ? (
            <AssistantHistoryDialog
              conversations={conversations}
              currentId={conversationId}
              loading={conversationsLoading}
              onSelect={(id) => void loadConversation(id)}
              onDelete={async (id) => {
                try {
                  await deleteConversation(id)
                } catch (caught) {
                  notifyBad(caught instanceof Error ? caught.message : '删除失败')
                }
              }}
              onNew={newConversation}
              onClose={() => setHistoryOpen(false)}
            />
          ) : null}
        </>
      ) : null}
    </AnimatePresence>
  )
}
