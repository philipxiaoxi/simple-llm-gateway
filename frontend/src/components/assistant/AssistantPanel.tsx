import { useQuery, useQueryClient } from '@tanstack/react-query'
import { AnimatePresence, motion, useReducedMotion } from 'motion/react'
import {
  ArrowDown,
  ArrowUp,
  BookOpen,
  Check,
  CheckCircle2,
  ChevronDown,
  Clock3,
  Ellipsis,
  FolderOpen,
  History,
  ImageIcon,
  Loader2,
  Minimize2,
  Paperclip,
  RotateCcw,
  Search,
  Settings2,
  ShieldCheck,
  Sparkles,
  Square,
  SquarePen,
  X,
  Zap,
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
  { label: '查看最近请求日志', prompt: '帮我看看最近的请求日志' },
  { label: '列出在线外部 SDK', prompt: '列出当前在线的外部 SDK 服务和可用工具' },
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
    executionMode,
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
    switchExecutionMode,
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
  const [menuOpen, setMenuOpen] = useState(false)
  const [modelMenuOpen, setModelMenuOpen] = useState(false)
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
  const headerRef = useRef<HTMLElement | null>(null)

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
  const suggestions = suggestionsQuery.data?.items?.length
    ? suggestionsQuery.data.items.slice(0, 4)
    : FALLBACK_SUGGESTIONS

  useEffect(() => {
    if (!open) return
    if (window.matchMedia('(min-width: 1024px)').matches) {
      const timer = window.setTimeout(() => inputRef.current?.focus(), 140)
      return () => window.clearTimeout(timer)
    }
  }, [open])

  // 移动端全屏打开助手时，同步状态栏 theme-color 与面板纯色顶栏一致，关闭后恢复
  useEffect(() => {
    if (!open || window.matchMedia('(min-width: 1024px)').matches) return
    const meta = document.querySelector('meta[name="theme-color"]')
    if (!meta) return
    const previous = meta.getAttribute('content')
    const panelColor = getComputedStyle(document.documentElement)
      .getPropertyValue('--color-panel')
      .trim()
    if (panelColor) meta.setAttribute('content', panelColor)
    return () => {
      if (previous !== null) meta.setAttribute('content', previous)
    }
  }, [open])

  // Auto-resize composer textarea cleanly between 1 line and 144px
  useEffect(() => {
    const node = inputRef.current
    if (!node) return
    node.style.height = 'auto'
    node.style.height = `${Math.min(node.scrollHeight, 144)}px`
  }, [draft, open])

  // Close header popovers on outside pointerdown
  useEffect(() => {
    if (!menuOpen && !modelMenuOpen) return
    const handlePointer = (event: PointerEvent) => {
      if (headerRef.current?.contains(event.target as Node)) return
      setMenuOpen(false)
      setModelMenuOpen(false)
    }
    window.addEventListener('pointerdown', handlePointer)
    return () => window.removeEventListener('pointerdown', handlePointer)
  }, [menuOpen, modelMenuOpen])

  useEffect(() => {
    if (!open) return
    const handler = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return
      if (settingsOpen || historyOpen || filesOpen) return
      if (menuOpen || modelMenuOpen) {
        setMenuOpen(false)
        setModelMenuOpen(false)
        return
      }
      if (skillsOpen) {
        setSkillsOpen(false)
        return
      }
      setOpen(false)
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [open, setOpen, settingsOpen, historyOpen, filesOpen, skillsOpen, menuOpen, modelMenuOpen])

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

  const canSend =
    (Boolean(draft.trim()) || pendingAttachments.length > 0) &&
    !streaming &&
    configured &&
    !hasPendingApproval &&
    !uploadingAttachments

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

  const activePreset =
    presets.find((item) => item.model === activeModel && !item.is_default) ??
    presets.find((item) => item.is_default) ??
    presets[0]
  const activePresetId = activePreset?.id ?? 'default'
  const headerTitle =
    hasMessages && title && title !== '新对话' ? title : '站点助手'
  const contextPct = contextStats ? Math.min(100, Math.round(contextStats.usage_ratio * 100)) : 0
  const showMenuDot = Boolean(
    sandboxRunning || (contextStats && contextStats.usage_ratio >= 0.8),
  )

  return (
    <AnimatePresence>
      {open ? (
        <>
          <motion.button
            type="button"
            aria-label="关闭助手"
            className="fixed inset-0 z-30 bg-black/55 backdrop-blur-[3px] lg:hidden"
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
              'assistant-panel-shell fixed inset-0 z-40 flex h-[100dvh] flex-col overflow-hidden text-paper',
              'lg:inset-auto lg:bottom-5 lg:right-5 lg:h-[min(800px,calc(100dvh-2.5rem))] lg:w-[452px] lg:rounded-[22px] lg:border lg:border-line/90 lg:shadow-floating',
            )}
            initial={reduce ? false : { opacity: 0, y: 16, scale: 0.985 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={reduce ? { opacity: 0 } : { opacity: 0, y: 12, scale: 0.985 }}
            transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
          >
            {/* 顶部微光边界线（桌面悬浮舱） */}
            <div
              aria-hidden="true"
              className="pointer-events-none absolute inset-x-0 top-0 z-20 hidden h-px bg-gradient-to-r from-transparent via-signal/45 to-info/30 lg:block"
            />

            {dragging ? (
              <div className="pointer-events-none absolute inset-0 z-30 flex items-center justify-center bg-panel/90 backdrop-blur-md">
                <div className="rounded-2xl border border-dashed border-signal/60 bg-signal/10 px-7 py-6 text-center">
                  <Paperclip size={22} className="mx-auto text-signal" />
                  <div className="mt-2.5 text-sm font-medium text-paper">松开上传文件</div>
                </div>
              </div>
            ) : null}

            {/* 移动端纯色不透明顶栏 + 独立模式模糊羽化带缓冲；桌面端保留磨砂玻璃 */}
            <header
              ref={headerRef}
              className="relative z-20 shrink-0 border-b border-line/70 bg-panel px-3.5 pb-2.5 pt-[calc(var(--safe-top)+var(--standalone-blur-pad)+0.65rem)] lg:bg-panel/80 lg:px-4 lg:pt-3 lg:backdrop-blur-xl"
            >
              <div className="flex items-center gap-2.5">
                <span className="relative flex h-8 w-8 shrink-0 items-center justify-center rounded-xl border border-signal/25 bg-gradient-to-br from-signal/18 via-panel-2 to-info/12 text-signal shadow-[inset_0_1px_0_rgba(255,255,255,0.12)]">
                  <Sparkles size={15} />
                  <span
                    className={cn(
                      'absolute -bottom-0.5 -right-0.5 h-2 w-2 rounded-full border-[1.5px] border-panel',
                      streaming || reconnecting ? 'animate-pulse bg-signal' : 'bg-ok',
                    )}
                  />
                </span>

                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5">
                    <h2 className="truncate text-[14px] font-semibold tracking-tight text-paper">
                      {headerTitle}
                    </h2>
                  </div>
                  <div className="mt-0.5 flex items-center gap-1.5 text-[11px] text-mist-soft">
                    {reconnecting ? (
                      <span className="inline-flex items-center gap-1 text-signal">
                        <Loader2 size={10} className="animate-spin" />
                        恢复现场中
                      </span>
                    ) : streaming ? (
                      <span className="inline-flex min-w-0 items-center gap-1 text-signal">
                        <span className="h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-signal" />
                        <span className="truncate">{stage || '正在响应'}</span>
                      </span>
                    ) : presets.length > 1 ? (
                      <button
                        type="button"
                        onClick={() => {
                          setMenuOpen(false)
                          setModelMenuOpen((v) => !v)
                        }}
                        className="group inline-flex max-w-[190px] items-center gap-1 rounded-full bg-elevate px-2 py-0.5 font-mono text-[10px] text-mist transition-colors hover:bg-elevate-strong hover:text-paper"
                      >
                        <span className="truncate">{activePreset?.label || activeModel}</span>
                        <ChevronDown
                          size={10}
                          className={cn(
                            'shrink-0 opacity-70 transition-transform',
                            modelMenuOpen && 'rotate-180',
                          )}
                        />
                      </button>
                    ) : activeModel ? (
                      <span className="max-w-[190px] truncate font-mono text-[10px] text-mist-soft">
                        {activeModel}
                      </span>
                    ) : (
                      <span>未配置模型</span>
                    )}
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-0.5">
                  {hasMessages ? (
                    <button
                      type="button"
                      aria-label="新建对话"
                      title="新建对话"
                      disabled={streaming}
                      className="flex h-8 w-8 items-center justify-center rounded-lg text-mist transition-colors hover:bg-elevate hover:text-paper disabled:opacity-35"
                      onClick={() => {
                        setMenuOpen(false)
                        setModelMenuOpen(false)
                        newConversation()
                      }}
                    >
                      <SquarePen size={15} />
                    </button>
                  ) : null}
                  <button
                    type="button"
                    aria-label="对话记录"
                    title="对话记录"
                    className="flex h-8 w-8 items-center justify-center rounded-lg text-mist transition-colors hover:bg-elevate hover:text-paper"
                    onClick={() => {
                      setMenuOpen(false)
                      setModelMenuOpen(false)
                      setHistoryOpen(true)
                    }}
                  >
                    <History size={16} />
                  </button>
                  <button
                    type="button"
                    aria-label="更多操作"
                    title="更多操作"
                    className={cn(
                      'relative flex h-8 w-8 items-center justify-center rounded-lg transition-colors',
                      menuOpen
                        ? 'bg-elevate-strong text-paper'
                        : 'text-mist hover:bg-elevate hover:text-paper',
                    )}
                    onClick={() => {
                      setModelMenuOpen(false)
                      setMenuOpen((v) => !v)
                    }}
                  >
                    <Ellipsis size={16} />
                    {showMenuDot ? (
                      <span className="absolute right-1.5 top-1.5 h-1.5 w-1.5 rounded-full bg-ok" />
                    ) : null}
                  </button>
                  <button
                    type="button"
                    aria-label="关闭助手"
                    title="关闭助手"
                    className="flex h-8 w-8 items-center justify-center rounded-lg text-mist transition-colors hover:bg-elevate hover:text-paper"
                    onClick={() => setOpen(false)}
                  >
                    <X size={16} />
                  </button>
                </div>
              </div>

              {/* 活跃流式细光束 */}
              {streaming || reconnecting ? (
                <div
                  aria-hidden="true"
                  className="pointer-events-none absolute inset-x-0 -bottom-px h-[1.5px] overflow-hidden"
                >
                  <div className="assistant-beam h-full w-1/3 bg-gradient-to-r from-transparent via-signal to-info" />
                </div>
              ) : null}

              {/* 模型预设切换浮层 */}
              {modelMenuOpen && presets.length > 1 ? (
                <div className="absolute left-3.5 top-full z-30 mt-1.5 w-64 overflow-hidden rounded-2xl border border-line bg-panel-2/95 p-1.5 shadow-menu backdrop-blur-xl">
                  <div className="px-2.5 py-1 text-[10px] font-medium tracking-wide text-mist-soft">
                    切换模型
                  </div>
                  <div className="mt-0.5 grid gap-0.5">
                    {presets.map((preset) => {
                      const selected = preset.id === activePresetId
                      return (
                        <button
                          key={preset.id}
                          type="button"
                          disabled={streaming}
                          onClick={() => {
                            setModelMenuOpen(false)
                            void switchModelPreset(preset.id)
                          }}
                          className={cn(
                            'flex items-center gap-2 rounded-xl px-2.5 py-2 text-left transition-colors',
                            selected ? 'bg-signal/12 text-paper' : 'text-paper hover:bg-elevate',
                          )}
                        >
                          <div className="min-w-0 flex-1">
                            <div className="truncate text-xs font-medium">{preset.label}</div>
                            <div className="truncate font-mono text-[10px] text-mist-soft">
                              {preset.model}
                            </div>
                          </div>
                          {selected ? <Check size={13} className="shrink-0 text-signal" /> : null}
                        </button>
                      )
                    })}
                  </div>
                </div>
              ) : null}

              {/* 顶栏聚合菜单（收纳次级入口与上下文状态） */}
              {menuOpen ? (
                <div className="absolute right-3.5 top-full z-30 mt-1.5 w-60 overflow-hidden rounded-2xl border border-line bg-panel-2/95 p-1.5 shadow-menu backdrop-blur-xl">
                  <div className="grid gap-0.5 text-xs">
                    {conversationId ? (
                      <button
                        type="button"
                        onClick={() => {
                          setMenuOpen(false)
                          setFilesOpen(true)
                        }}
                        className="flex items-center justify-between gap-2 rounded-xl px-2.5 py-2 text-left text-paper transition-colors hover:bg-elevate"
                      >
                        <span className="inline-flex items-center gap-2">
                          <FolderOpen size={14} className="text-mist" />
                          文件与沙箱工作区
                        </span>
                        <span className="flex items-center gap-1.5">
                          {sandboxRunning ? <span className="h-1.5 w-1.5 rounded-full bg-ok" /> : null}
                          {stagedFilesCount > 0 ? (
                            <span className="rounded-full bg-elevate-strong px-1.5 py-0.5 font-mono text-[10px] text-mist">
                              {stagedFilesCount}
                            </span>
                          ) : null}
                        </span>
                      </button>
                    ) : null}

                    {lastConversation && !streaming ? (
                      <button
                        type="button"
                        onClick={() => {
                          setMenuOpen(false)
                          void loadConversation(lastConversation.id)
                        }}
                        className="flex items-center gap-2 rounded-xl px-2.5 py-2 text-left text-paper transition-colors hover:bg-elevate"
                      >
                        <RotateCcw size={14} className="shrink-0 text-mist" />
                        <span className="min-w-0 flex-1 truncate">恢复：{lastConversation.title}</span>
                      </button>
                    ) : null}

                    {canManage ? (
                      <button
                        type="button"
                        onClick={() => {
                          setMenuOpen(false)
                          setSettingsOpen(true)
                        }}
                        className="flex items-center gap-2 rounded-xl px-2.5 py-2 text-left text-paper transition-colors hover:bg-elevate"
                      >
                        <Settings2 size={14} className="text-mist" />
                        助手设置
                      </button>
                    ) : null}
                  </div>

                  {contextStats && messages.length > 0 ? (
                    <div className="mt-1.5 border-t border-line/70 px-2.5 pb-1.5 pt-2">
                      <div className="flex items-center justify-between text-[10px] text-mist">
                        <span>上下文窗口</span>
                        <span className="font-mono tabular-nums text-paper">
                          {formatTokens(contextStats.estimated_tokens)} / {formatTokens(contextStats.context_window)}
                        </span>
                      </div>
                      <div className="mt-1.5 h-1 w-full overflow-hidden rounded-full bg-elevate-strong">
                        <div
                          className={cn(
                            'h-full rounded-full transition-all',
                            contextStats.usage_ratio >= 0.85
                              ? 'bg-danger'
                              : contextStats.usage_ratio >= 0.65
                                ? 'bg-warn'
                                : 'bg-signal',
                          )}
                          style={{ width: `${Math.max(4, contextPct)}%` }}
                        />
                      </div>
                      {conversationId && !streaming ? (
                        <button
                          type="button"
                          disabled={compacting}
                          onClick={() => {
                            setMenuOpen(false)
                            void compactContext()
                          }}
                          className="mt-2 flex w-full items-center justify-center gap-1.5 rounded-lg border border-line bg-panel px-2 py-1.5 text-[11px] text-paper transition-colors hover:border-signal/40 hover:text-signal disabled:opacity-40"
                        >
                          {compacting ? (
                            <Loader2 size={11} className="animate-spin" />
                          ) : (
                            <Minimize2 size={11} />
                          )}
                          {contextStats.has_summary ? '再次压缩上下文' : '压缩上下文'}
                        </button>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              ) : null}
            </header>

            {!configured && !settingsLoading ? (
              <div className="flex shrink-0 items-center justify-between gap-2 border-b border-warn/20 bg-warn/10 px-4 py-2 text-xs text-warn">
                <span className="truncate">
                  {canManage ? '请先配置对话模型' : '助手未配置模型，请联系管理员'}
                </span>
                {canManage ? (
                  <button
                    type="button"
                    className="shrink-0 rounded-lg border border-warn/35 px-2.5 py-0.5 text-[11px] font-medium text-warn transition-colors hover:bg-warn/15"
                    onClick={() => setSettingsOpen(true)}
                  >
                    配置
                  </button>
                ) : null}
              </div>
            ) : null}

            {hasPendingApproval ? (
              <div className="flex shrink-0 items-center justify-between gap-2 border-b border-warn/20 bg-warn/10 px-4 py-2 text-[11px] text-warn">
                <span className="inline-flex min-w-0 items-center gap-1.5">
                  <Clock3 size={13} className="shrink-0" />
                  <span className="truncate">
                    {pendingApprovals.length > 1
                      ? `${pendingApprovals.length} 项操作待确认`
                      : '有操作待确认'}
                  </span>
                </span>
                {pendingApprovals.length > 1 && !streaming ? (
                  <div className="flex shrink-0 items-center gap-1.5">
                    <button
                      type="button"
                      className="inline-flex items-center gap-1 rounded-lg bg-signal px-2 py-0.5 text-[10px] font-medium text-on-signal hover:brightness-110"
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
                      className="rounded-lg border border-warn/35 px-2 py-0.5 text-[10px] text-warn hover:bg-danger/10 hover:text-danger"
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
              <div className="shrink-0 border-b border-danger/20 bg-danger/10 px-4 py-2 text-xs leading-5 text-danger">
                {error}
              </div>
            ) : null}

            {/* 消息画布 */}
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
                className="assistant-scroll h-full overflow-y-auto overflow-x-hidden overscroll-contain px-3.5 py-4 lg:px-4"
              >
                {messages.length ? (
                  <div ref={contentRef} className="mx-auto grid w-full max-w-2xl content-start gap-5 pb-2">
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
                      <div className="flex items-center gap-2 text-[11px] text-mist-soft">
                        <Loader2 size={12} className="animate-spin text-signal" />
                        <span>{stage}</span>
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <div className="relative mx-auto flex h-full w-full max-w-sm flex-col items-center justify-center px-2 pb-6 text-center">
                    {/* 极克制微点阵光晕 */}
                    <div
                      aria-hidden="true"
                      className="assistant-dot-grid pointer-events-none absolute inset-x-4 top-1/2 h-56 -translate-y-1/2 text-signal/20 [mask-image:radial-gradient(closest-side,black,transparent)]"
                    />
                    <div className="relative mb-4 flex h-14 w-14 items-center justify-center rounded-2xl border border-signal/30 bg-gradient-to-br from-signal/20 via-panel-2 to-info/15 text-signal shadow-glow-soft">
                      <span
                        aria-hidden="true"
                        className="absolute -inset-2 rounded-[22px] border border-signal/12"
                      />
                      <Sparkles size={24} />
                    </div>
                    <h3 className="relative text-[17px] font-semibold tracking-tight text-paper">
                      有什么可以帮你？
                    </h3>
                    <p className="relative mt-1 font-mono text-[11px] tracking-wide text-mist-soft">
                      站内数据 · MCP · 外部 SDK · 沙箱
                    </p>

                    <div className="relative mt-6 grid w-full grid-cols-1 gap-2 sm:grid-cols-2">
                      {suggestions.map((item) => (
                        <button
                          key={item.prompt}
                          type="button"
                          disabled={!configured}
                          onClick={() => applySuggestion(item.prompt)}
                          className="group flex min-h-10 items-center justify-between gap-2 rounded-xl border border-line/80 bg-panel-2/65 px-3 py-2 text-left text-xs text-paper backdrop-blur-sm transition-all hover:border-signal/40 hover:bg-panel-2 disabled:cursor-not-allowed disabled:opacity-40"
                        >
                          <span className="truncate">{item.label}</span>
                          <ArrowUp
                            size={12}
                            className="shrink-0 text-mist-soft transition-transform group-hover:-translate-y-0.5 group-hover:text-signal"
                          />
                        </button>
                      ))}
                    </div>

                    {lastConversation ? (
                      <button
                        type="button"
                        disabled={!configured}
                        onClick={() => void loadConversation(lastConversation.id)}
                        className="relative mt-4 inline-flex max-w-full items-center gap-1.5 rounded-full border border-line/70 bg-panel-2/50 px-3 py-1.5 text-[11px] text-mist transition-colors hover:border-signal/35 hover:text-paper disabled:cursor-not-allowed disabled:opacity-40"
                      >
                        <RotateCcw size={11} className="shrink-0 text-signal" />
                        <span className="truncate">继续：{lastConversation.title}</span>
                      </button>
                    ) : null}
                  </div>
                )}
              </div>

              {!nearBottom && messages.length ? (
                <button
                  type="button"
                  aria-label="回到底部"
                  className="liquid-pill absolute bottom-3 left-1/2 z-10 flex h-8 -translate-x-1/2 items-center gap-1 rounded-full px-3 text-[11px] text-paper transition-transform active:scale-95"
                  onClick={() => scrollToBottom(true)}
                >
                  <ArrowDown size={12} />
                  回到底部
                </button>
              ) : null}
            </div>

            {/* 底部悬浮输入舱 */}
            <div className="relative shrink-0 bg-gradient-to-t from-panel via-panel/95 to-transparent px-3 pb-[calc(0.65rem+env(safe-area-inset-bottom))] pt-2 lg:px-3.5 lg:pb-3">
              {/* Skills 浮层 */}
              {skillsOpen && canViewSkills ? (
                <div className="absolute bottom-full left-3 right-3 z-20 mb-2 flex max-h-72 flex-col overflow-hidden rounded-2xl border border-line bg-panel-2/95 shadow-floating backdrop-blur-xl">
                  <div className="flex items-center justify-between gap-2 border-b border-line/60 px-3 py-2 text-xs">
                    <span className="inline-flex items-center gap-1.5 font-medium text-paper">
                      <BookOpen size={13} className="text-signal" />
                      按需挂载 Skills
                    </span>
                    <div className="flex items-center gap-2">
                      {enabledSkills.length ? (
                        <button
                          type="button"
                          className="text-[11px] text-mist hover:text-danger"
                          onClick={() => void clearDisclosedSkills()}
                        >
                          清空
                        </button>
                      ) : null}
                      <button
                        type="button"
                        aria-label="关闭技能列表"
                        className="text-mist hover:text-paper"
                        onClick={() => setSkillsOpen(false)}
                      >
                        <X size={14} />
                      </button>
                    </div>
                  </div>
                  <div className="border-b border-line/60 px-2.5 py-1.5">
                    <div className="flex items-center gap-1.5 rounded-xl border border-line/80 bg-control px-2.5 py-1.5">
                      <Search size={13} className="shrink-0 text-mist-soft" />
                      <input
                        type="text"
                        value={skillFilter}
                        onChange={(event) => setSkillFilter(event.target.value)}
                        placeholder="搜索技能…"
                        className="w-full bg-transparent text-[15px] text-paper outline-none placeholder:text-mist-soft sm:text-xs"
                      />
                      {skillFilter ? (
                        <button
                          type="button"
                          onClick={() => setSkillFilter('')}
                          className="text-mist-soft hover:text-paper"
                        >
                          <X size={12} />
                        </button>
                      ) : null}
                    </div>
                  </div>
                  <div className="assistant-scroll flex-1 overflow-y-auto p-1.5">
                    {skillsQuery.isPending ? (
                      <div className="px-2 py-5 text-center text-xs text-mist">加载中…</div>
                    ) : filteredSkills.length ? (
                      <div className="grid gap-0.5">
                        {filteredSkills.map((skill) => {
                          const checked = enabledSkills.includes(skill.slug)
                          return (
                            <button
                              key={skill.id}
                              type="button"
                              onClick={() => void toggleDisclosedSkill(skill.slug)}
                              className={cn(
                                'flex items-start gap-2.5 rounded-xl px-2.5 py-2 text-left text-xs transition-colors',
                                checked ? 'bg-signal/12 text-paper' : 'text-paper hover:bg-elevate',
                              )}
                            >
                              <span
                                className={cn(
                                  'mt-0.5 flex h-4 w-4 shrink-0 items-center justify-center rounded border',
                                  checked
                                    ? 'border-signal bg-signal text-on-signal'
                                    : 'border-line-strong/70 bg-panel',
                                )}
                              >
                                {checked ? <Check size={10} /> : null}
                              </span>
                              <span className="min-w-0 flex-1">
                                <span className="flex items-center gap-1.5">
                                  <span className="truncate font-medium">{skill.name}</span>
                                  <span className="shrink-0 rounded bg-elevate px-1.5 py-0.5 text-[9px] text-mist-soft">
                                    {skill.category}
                                  </span>
                                </span>
                                {skill.description ? (
                                  <span className="mt-0.5 line-clamp-1 block text-[11px] text-mist">
                                    {skill.description}
                                  </span>
                                ) : null}
                              </span>
                            </button>
                          )
                        })}
                      </div>
                    ) : (
                      <div className="px-2 py-5 text-center text-xs text-mist">
                        {skillFilter ? '无匹配结果' : '暂无可用 Skills'}
                      </div>
                    )}
                  </div>
                </div>
              ) : null}

              <div className="mx-auto w-full max-w-2xl">
                {pendingAttachments.length || enabledSkills.length || uploadingAttachments ? (
                  <div className="no-scrollbar mb-2 flex items-center gap-1.5 overflow-x-auto pb-0.5">
                    {enabledSkills.map((slug) => (
                      <span
                        key={slug}
                        className="inline-flex max-w-[180px] shrink-0 items-center gap-1 rounded-full border border-signal/30 bg-signal/10 px-2.5 py-0.5 text-[11px] text-signal"
                      >
                        <BookOpen size={11} className="shrink-0" />
                        <span className="truncate">{skillNameMap.get(slug) || slug}</span>
                        <button
                          type="button"
                          onClick={() => void toggleDisclosedSkill(slug)}
                          aria-label="移除 Skill"
                        >
                          <X size={11} />
                        </button>
                      </span>
                    ))}
                    {pendingAttachments.map((att) => (
                      <span
                        key={att.id}
                        className="inline-flex max-w-[200px] shrink-0 items-center gap-1.5 rounded-full border border-line bg-panel-2 px-2.5 py-0.5 text-[11px] text-paper"
                      >
                        {att.is_image ? (
                          <ImageIcon size={11} className="shrink-0 text-signal" />
                        ) : (
                          <Paperclip size={11} className="shrink-0 text-signal" />
                        )}
                        <span className="truncate">{att.filename}</span>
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
                      <span className="inline-flex shrink-0 items-center gap-1 rounded-full border border-line bg-panel-2 px-2.5 py-0.5 text-[11px] text-mist">
                        <Loader2 size={11} className="animate-spin text-signal" /> 上传中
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

                {/* 两层式全宽输入舱：移动端输入区全宽，底部精简工具栏 */}
                <div className="rounded-[20px] border border-line-strong/80 bg-control/95 px-3 pb-2 pt-2.5 shadow-[0_8px_24px_-12px_rgba(0,0,0,0.45)] transition-[border-color,box-shadow] focus-within:border-signal/60 focus-within:ring-2 focus-within:ring-signal/15">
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
                        ? '请先配置模型'
                        : hasPendingApproval
                          ? '请先处理待确认操作'
                          : '输入指令，或输入 / 选择技能…'
                    }
                    disabled={!configured || hasPendingApproval}
                    className="max-h-36 min-h-[26px] w-full resize-none bg-transparent text-[16px] leading-6 text-paper outline-none placeholder:text-mist-soft disabled:cursor-not-allowed sm:text-sm sm:leading-5"
                  />

                  <div className="mt-1.5 flex items-center justify-between gap-2">
                    <div className="flex items-center gap-1">
                      <button
                        type="button"
                        aria-label="上传附件"
                        title="上传文件或图片"
                        disabled={!configured || streaming || uploadingAttachments}
                        className="flex h-8 w-8 items-center justify-center rounded-full text-mist transition-colors hover:bg-elevate hover:text-paper disabled:opacity-35"
                        onClick={() => fileInputRef.current?.click()}
                      >
                        <Paperclip size={16} />
                      </button>

                      {canViewSkills ? (
                        <button
                          type="button"
                          aria-label="选择 Skills"
                          title="按需挂载 Skills"
                          disabled={!configured || streaming}
                          className={cn(
                            'inline-flex h-8 items-center gap-1 rounded-full px-2 text-xs transition-colors disabled:opacity-35',
                            skillsOpen || enabledSkills.length
                              ? 'bg-signal/15 text-signal'
                              : 'text-mist hover:bg-elevate hover:text-paper',
                          )}
                          onClick={() => setSkillsOpen((v) => !v)}
                        >
                          <BookOpen size={15} />
                          {enabledSkills.length ? (
                            <span className="font-mono text-[11px] font-medium">
                              {enabledSkills.length}
                            </span>
                          ) : null}
                        </button>
                      ) : null}

                      {conversationId ? (
                        <button
                          type="button"
                          aria-label="文件与沙箱工作区"
                          title="文件暂存区与沙箱工作区"
                          className={cn(
                            'relative inline-flex h-8 items-center gap-1 rounded-full px-2 text-xs transition-colors',
                            sandboxRunning
                              ? 'bg-ok/12 text-ok hover:bg-ok/18'
                              : 'text-mist hover:bg-elevate hover:text-paper',
                          )}
                          onClick={() => setFilesOpen(true)}
                        >
                          <FolderOpen size={15} />
                          {sandboxRunning ? (
                            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-ok" />
                          ) : null}
                          {stagedFilesCount > 0 ? (
                            <span className="font-mono text-[11px] font-medium">
                              {stagedFilesCount}
                            </span>
                          ) : null}
                        </button>
                      ) : null}

                      <button
                        type="button"
                        disabled={streaming}
                        aria-label={executionMode === 'auto' ? '当前 Auto 模式，点击切换为审批模式' : '当前审批模式，点击切换为 Auto 模式'}
                        title={
                          executionMode === 'auto'
                            ? 'Auto 自动模式：写操作免审批直接执行（点击切换）'
                            : '审批模式：写操作需人工确认（点击切换为 Auto）'
                        }
                        onClick={() =>
                          void switchExecutionMode(executionMode === 'auto' ? 'approval' : 'auto')
                        }
                        className={cn(
                          'inline-flex h-7 items-center gap-1 rounded-full border px-2 text-[11px] font-medium transition-all disabled:opacity-45',
                          executionMode === 'auto'
                            ? 'border-signal/35 bg-signal/14 text-signal hover:bg-signal/20'
                            : 'border-line/80 bg-panel-2/70 text-mist hover:border-line-strong hover:text-paper',
                        )}
                      >
                        {executionMode === 'auto' ? <Zap size={11} /> : <ShieldCheck size={11} />}
                        <span>{executionMode === 'auto' ? 'Auto' : '审批'}</span>
                      </button>
                    </div>

                    <div className="flex items-center gap-1.5">
                      {contextStats && contextStats.usage_ratio >= 0.7 && conversationId && !streaming ? (
                        <button
                          type="button"
                          disabled={compacting}
                          onClick={() => void compactContext()}
                          title="上下文接近上限，点击压缩"
                          className={cn(
                            'inline-flex h-7 items-center gap-1 rounded-full px-2 font-mono text-[10px] font-medium transition-opacity hover:opacity-90 disabled:opacity-40',
                            contextStats.usage_ratio >= 0.85
                              ? 'bg-danger/15 text-danger'
                              : 'bg-warn/15 text-warn',
                          )}
                        >
                          {compacting ? (
                            <Loader2 size={10} className="animate-spin" />
                          ) : (
                            <Minimize2 size={10} />
                          )}
                          <span>{contextPct}%</span>
                        </button>
                      ) : null}

                      {streaming ? (
                        <button
                          type="button"
                          aria-label="停止生成"
                          title="停止生成"
                          className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full border border-line-strong bg-panel-2 text-paper transition-colors hover:border-danger/50 hover:text-danger active:scale-95"
                          onClick={stop}
                        >
                          <Square size={12} fill="currentColor" />
                        </button>
                      ) : (
                        <button
                          type="button"
                          aria-label="发送"
                          title="发送"
                          disabled={!canSend}
                          className={cn(
                            'flex h-8 w-8 shrink-0 items-center justify-center rounded-full transition-all',
                            canSend
                              ? 'bg-signal text-on-signal shadow-[0_6px_18px_-6px_rgba(200,245,66,0.75)] hover:brightness-110 active:scale-95'
                              : 'bg-elevate text-mist-soft',
                          )}
                          onClick={submit}
                        >
                          <ArrowUp size={16} />
                        </button>
                      )}
                    </div>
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
