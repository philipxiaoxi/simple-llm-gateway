import { useQuery, useQueryClient } from '@tanstack/react-query'
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'

import {
  api,
  type AssistantApproval,
  type AssistantAttachment,
  type AssistantContextStats,
  type AssistantConversation,
  type AssistantConversationSummary,
  type AssistantExecutionMode,
  type AssistantMessage,
  type AssistantModelPreset,
  type AssistantSettings,
} from '../../lib/api'
import {
  extractPageEntity,
  streamApprovalDecision,
  streamAssistantMessage,
  streamBatchApprovalDecision,
  streamConversationRun,
  streamRegenerateMessage,
  toolLabel,
  type AssistantStreamPage,
} from '../../lib/assistant'
import { notifyBad, notifyOk } from '../../lib/toast'

const STORAGE_KEY = 'xapi_assistant_session_v1'

type PersistedState = {
  open: boolean
  conversationId: string | null
  draft: string
}

function readPersistedState(): PersistedState {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return { open: false, conversationId: null, draft: '' }
    const parsed = JSON.parse(raw) as Partial<PersistedState>
    return {
      open: Boolean(parsed.open),
      conversationId: typeof parsed.conversationId === 'string' && parsed.conversationId ? parsed.conversationId : null,
      draft: typeof parsed.draft === 'string' ? parsed.draft : '',
    }
  } catch {
    return { open: false, conversationId: null, draft: '' }
  }
}

function writePersistedState(state: PersistedState) {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state))
  } catch {
    /* ignore storage quota errors */
  }
}

export type UiToolProgress = {
  progress?: number | null
  total?: number | null
  message?: string
}

export type UiToolCall = {
  id: string
  name: string
  arguments: Record<string, unknown>
  result: unknown
  ok: boolean
  summary: string
  error: string
  status: 'running' | 'done' | 'error' | 'waiting'
  latencyMs?: number
  approval?: AssistantApproval
  progress?: UiToolProgress
}

export type UiSegment =
  | { type: 'text'; content: string }
  | { type: 'reasoning'; content: string }
  | { type: 'tool'; id: string }

export type UiMessage = {
  id: string
  serverId?: number
  role: 'user' | 'assistant'
  content: string
  reasoning: string
  segments: UiSegment[]
  toolCalls: UiToolCall[]
  attachments?: AssistantAttachment[]
  pending: boolean
  error?: string
  createdAt?: string | null
}

type AssistantContextValue = {
  open: boolean
  setOpen: (open: boolean) => void
  messages: UiMessage[]
  streaming: boolean
  reconnecting: boolean
  stage: string
  error: string | null
  conversationId: string | null
  lastConversation: AssistantConversationSummary | null
  title: string
  draft: string
  setDraft: (value: string) => void
  settings?: AssistantSettings
  settingsLoading: boolean
  presets: AssistantModelPreset[]
  activeModel: string
  overrideModel: string
  executionMode: AssistantExecutionMode
  enabledSkills: string[]
  contextStats: AssistantContextStats | null
  compacting: boolean
  conversations: AssistantConversationSummary[]
  conversationsLoading: boolean
  hasPendingApproval: boolean
  pendingApprovals: AssistantApproval[]
  pendingAttachments: AssistantAttachment[]
  uploadingAttachments: boolean
  send: (text: string, skills?: string[]) => Promise<void>
  stop: () => void
  newConversation: () => void
  loadConversation: (id: string) => Promise<void>
  deleteConversation: (id: string) => Promise<void>
  decideApproval: (approvalId: string, decision: 'approve' | 'reject') => Promise<void>
  decideBatchApprovals: (decisions: { approval_id: string; decision: 'approve' | 'reject' }[]) => Promise<void>
  regenerate: (serverMessageId: number, editedContent?: string) => Promise<void>
  uploadFiles: (files: FileList | File[]) => Promise<void>
  removeAttachment: (id: string) => Promise<void>
  switchModelPreset: (presetId: string) => Promise<void>
  switchExecutionMode: (mode: AssistantExecutionMode) => Promise<void>
  toggleDisclosedSkill: (slug: string) => Promise<void>
  clearDisclosedSkills: () => Promise<void>
  compactContext: () => Promise<void>
  setPageSummary: (summary: string) => void
  refreshSettings: () => Promise<void>
  refreshConversations: () => Promise<void>
}

const AssistantContext = createContext<AssistantContextValue | null>(null)

function serverMessages(data: AssistantConversation): UiMessage[] {
  return data.messages.map((message: AssistantMessage) => {
    const segments: UiSegment[] = []
    if (message.reasoning.trim()) segments.push({ type: 'reasoning', content: message.reasoning })
    if (message.content.trim()) segments.push({ type: 'text', content: message.content })
    for (const call of message.tool_calls) segments.push({ type: 'tool', id: call.id })
    return {
      id: `srv-${message.id}`,
      serverId: message.id,
      role: message.role,
      content: message.content,
      reasoning: message.reasoning || '',
      segments,
      toolCalls: message.tool_calls.map((call) => ({
        ...call,
        latencyMs: call.latency_ms ?? 0,
        status: call.approval?.status === 'pending' ? 'waiting' : call.ok ? 'done' : 'error',
      })),
      attachments: message.attachments ?? [],
      pending: false,
      error: message.error,
      createdAt: message.created_at,
    }
  })
}

export function AssistantProvider({ children }: { children: ReactNode }) {
  const location = useLocation()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const initial = useMemo(() => readPersistedState(), [])
  const [open, setOpenState] = useState(initial.open)
  const [conversationId, setConversationId] = useState<string | null>(initial.conversationId)
  const [draft, setDraft] = useState(initial.draft)
  const [title, setTitle] = useState('新对话')
  const [overrideModel, setOverrideModel] = useState('')
  const [modeOverride, setModeOverride] = useState<AssistantExecutionMode | null>(null)
  const [enabledSkills, setEnabledSkills] = useState<string[]>([])
  const [contextStats, setContextStats] = useState<AssistantContextStats | null>(null)
  const [compacting, setCompacting] = useState(false)
  const pageSummaryRef = useRef('')
  const [messages, setMessages] = useState<UiMessage[]>([])
  const [pendingAttachments, setPendingAttachments] = useState<AssistantAttachment[]>([])
  const [uploadingAttachments, setUploadingAttachments] = useState(false)
  const [streaming, setStreaming] = useState(false)
  const [reconnecting, setReconnecting] = useState(false)
  const [stage, setStage] = useState('')
  const [error, setError] = useState<string | null>(null)
  const abortRef = useRef<AbortController | null>(null)
  const restoredRef = useRef(false)
  const activeConvRef = useRef<string | null>(initial.conversationId)

  useEffect(() => {
    activeConvRef.current = conversationId
  }, [conversationId])

  useEffect(() => {
    writePersistedState({ open, conversationId, draft })
  }, [open, conversationId, draft])

  const setOpen = useCallback((next: boolean) => {
    setOpenState(next)
  }, [])

  const settingsQuery = useQuery({
    queryKey: ['assistant', 'settings'],
    queryFn: api.assistantSettings,
    enabled: open || Boolean(conversationId),
    staleTime: 30_000,
    retry: false,
  })
  const presetsQuery = useQuery({
    queryKey: ['assistant', 'presets'],
    queryFn: api.assistantPresets,
    enabled: open,
    staleTime: 60_000,
    retry: false,
  })
  const conversationsQuery = useQuery({
    queryKey: ['assistant', 'conversations'],
    queryFn: api.assistantConversations,
    enabled: open,
    staleTime: 10_000,
    retry: false,
  })

  const refreshSettings = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: ['assistant', 'settings'] })
    await queryClient.invalidateQueries({ queryKey: ['assistant', 'presets'] })
  }, [queryClient])

  const refreshConversations = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: ['assistant', 'conversations'] })
    await queryClient.invalidateQueries({ queryKey: ['assistant', 'suggestions'] })
  }, [queryClient])

  const setPageSummary = useCallback((summary: string) => {
    pageSummaryRef.current = summary.slice(0, 800)
  }, [])

  const buildPageContext = useCallback((): AssistantStreamPage => {
    const entity = extractPageEntity(location.pathname)
    return {
      path: location.pathname,
      search: location.search || '',
      title: document.title,
      selection: window.getSelection()?.toString().slice(0, 500) || '',
      entity: Object.keys(entity).length ? entity : undefined,
      summary: pageSummaryRef.current || undefined,
    }
  }, [location.pathname, location.search])

  const updateAssistant = useCallback((assistantId: string, updater: (message: UiMessage) => UiMessage) => {
    setMessages((current) =>
      current.map((message) => (message.id === assistantId ? updater(message) : message)),
    )
  }, [])

  const updateToolCall = useCallback((callId: string, updater: (call: UiToolCall) => UiToolCall) => {
    setMessages((current) =>
      current.map((message) => ({
        ...message,
        toolCalls: message.toolCalls.map((call) => (call.id === callId ? updater(call) : call)),
      })),
    )
  }, [])

  const applyEvent = useCallback(
    (assistantId: string, event: string, data: Record<string, unknown>) => {
      if (event === 'meta') {
        const nextTitle = typeof data.title === 'string' ? data.title : ''
        if (nextTitle) setTitle(nextTitle)
        if (typeof data.conversation_id === 'string') {
          setConversationId(data.conversation_id)
        }
        return
      }
      if (event === 'status') {
        const stageName = typeof data.stage === 'string' ? data.stage : ''
        if (stageName === 'compacting') setStage('正在压缩上下文…')
        else if (stageName === 'thinking') setStage('正在思考')
        else if (stageName === 'writing') setStage('正在回复')
        else if (stageName === 'tool') {
          const name = typeof data.name === 'string' ? data.name : '工具'
          setStage(`正在执行 ${toolLabel(name)}`)
        }
        return
      }
      if (event === 'context') {
        const nextStats: AssistantContextStats = {
          estimated_tokens: Number(data.estimated_tokens || 0),
          context_window: Number(data.context_window || 128000),
          usage_ratio: Number(data.usage_ratio || 0),
          has_summary: Boolean(data.has_summary),
          summary_until_message_id: Number(data.summary_until_message_id || 0),
          compacted: Boolean(data.compacted),
        }
        setContextStats(nextStats)
        if (nextStats.compacted) {
          notifyOk('上下文接近上限，已自动压缩较早对话')
        }
        return
      }
      if (event === 'reasoning') {
        const delta = typeof data.delta === 'string' ? data.delta : ''
        if (!delta) return
        updateAssistant(assistantId, (message) => {
          const segments = [...message.segments]
          const last = segments[segments.length - 1]
          if (last && last.type === 'reasoning') {
            segments[segments.length - 1] = { type: 'reasoning', content: last.content + delta }
          } else {
            segments.push({ type: 'reasoning', content: delta })
          }
          return {
            ...message,
            reasoning: message.reasoning + delta,
            segments,
            pending: message.content ? false : message.pending,
          }
        })
        return
      }
      if (event === 'text') {
        const delta = typeof data.delta === 'string' ? data.delta : ''
        if (!delta) return
        updateAssistant(assistantId, (message) => {
          const segments = [...message.segments]
          const last = segments[segments.length - 1]
          if (last && last.type === 'text') {
            segments[segments.length - 1] = { type: 'text', content: last.content + delta }
          } else {
            segments.push({ type: 'text', content: delta })
          }
          return { ...message, content: message.content + delta, segments, pending: false }
        })
        return
      }
      if (event === 'tool_call') {
        const callId = typeof data.id === 'string' ? data.id : `tool-${Date.now()}`
        const name = typeof data.name === 'string' ? data.name : ''
        const args =
          data.arguments && typeof data.arguments === 'object'
            ? (data.arguments as Record<string, unknown>)
            : {}
        setMessages((current) => {
          const alreadyExists = current.some((msg) => msg.toolCalls.some((c) => c.id === callId))
          if (alreadyExists) return current
          return current.map((message) =>
            message.id === assistantId
              ? {
                  ...message,
                  pending: false,
                  segments: [...message.segments, { type: 'tool', id: callId }],
                  toolCalls: [
                    ...message.toolCalls,
                    {
                      id: callId,
                      name,
                      arguments: args,
                      result: null,
                      ok: true,
                      summary: '',
                      error: '',
                      status: 'running',
                    },
                  ],
                }
              : message,
          )
        })
        return
      }
      if (event === 'tool_progress') {
        const callId = typeof data.id === 'string' ? data.id : ''
        const messageText = typeof data.message === 'string' ? data.message : ''
        const progress = typeof data.progress === 'number' ? data.progress : null
        const total = typeof data.total === 'number' ? data.total : null
        if (messageText) setStage(messageText)
        updateToolCall(callId, (call) => ({
          ...call,
          progress: { progress, total, message: messageText },
        }))
        return
      }
      if (event === 'tool_result') {
        const callId = typeof data.id === 'string' ? data.id : ''
        const ok = Boolean(data.ok)
        const approvalStatus =
          data.kind === 'approval'
            ? ok
              ? 'executed'
              : data.error === '用户拒绝执行'
                ? 'rejected'
                : 'failed'
            : undefined
        updateToolCall(callId, (call) => ({
          ...call,
          status: ok ? 'done' : 'error',
          ok,
          result: data.result,
          summary: typeof data.summary === 'string' ? data.summary : '',
          error: typeof data.error === 'string' ? data.error : '',
          latencyMs: typeof data.latency_ms === 'number' ? data.latency_ms : 0,
          progress: undefined,
          approval: call.approval
            ? { ...call.approval, status: approvalStatus || call.approval.status }
            : call.approval,
        }))
        return
      }
      if (event === 'approval_required') {
        const callId = typeof data.tool_call_id === 'string' ? data.tool_call_id : ''
        const approval =
          data.approval && typeof data.approval === 'object' ? (data.approval as AssistantApproval) : null
        if (!approval) return
        setStage('等待审批')
        updateToolCall(callId, (call) => ({
          ...call,
          status: 'waiting',
          summary: typeof approval.summary === 'string' ? approval.summary : call.summary,
          approval,
        }))
        return
      }
      if (event === 'invalidate') {
        const keys = Array.isArray(data.keys) ? data.keys : []
        for (const key of keys) {
          if (typeof key === 'string' && key) {
            void queryClient.invalidateQueries({ queryKey: [key] })
          }
        }
        return
      }
      if (event === 'navigate') {
        const path = typeof data.path === 'string' ? data.path : ''
        if (!path.startsWith('/')) return
        navigate(path)
        setOpen(false)
        const pageTitle = typeof data.title === 'string' ? data.title : path
        notifyOk(`已打开${pageTitle}`)
        return
      }
      if (event === 'error') {
        const message = typeof data.message === 'string' ? data.message : '助手执行失败'
        setError(message)
        updateAssistant(assistantId, (current) => ({
          ...current,
          pending: false,
          error: message,
        }))
        return
      }
      if (event === 'done') {
        const nextTitle = typeof data.title === 'string' ? data.title : ''
        if (nextTitle) setTitle(nextTitle)
        updateAssistant(assistantId, (message) => ({ ...message, pending: false }))
        if (data.awaiting_approval) setStage('等待审批')
      }
    },
    [navigate, queryClient, setOpen, updateAssistant, updateToolCall],
  )

  const syncConversationFromServer = useCallback(async (id: string) => {
    try {
      const fresh = await api.assistantConversation(id)
      if (activeConvRef.current !== id) return
      setTitle(fresh.title)
      setOverrideModel(fresh.override_model || '')
      setModeOverride(fresh.execution_mode ?? null)
      setEnabledSkills(fresh.enabled_skills ?? [])
      setContextStats(fresh.context ?? null)
      setMessages(serverMessages(fresh))
    } catch {
      /* ignore sync errors */
    }
  }, [])

  const attachToActiveRun = useCallback(
    async (id: string) => {
      abortRef.current?.abort()
      const controller = new AbortController()
      abortRef.current = controller
      const assistantId = `local-reconnect-${Date.now()}`
      setReconnecting(true)
      setStreaming(true)
      setStage('正在恢复进行中的任务…')
      setMessages((current) => [
        ...current,
        {
          id: assistantId,
          role: 'assistant',
          content: '',
          reasoning: '',
          segments: [],
          toolCalls: [],
          pending: true,
          createdAt: new Date().toISOString(),
        },
      ])
      try {
        await streamConversationRun(id, 0, {
          signal: controller.signal,
          onEvent: (event, data) => {
            setReconnecting(false)
            if (event === 'idle') return
            applyEvent(assistantId, event, data)
          },
        })
      } catch {
        /* aborted or network drop */
      } finally {
        if (abortRef.current === controller) abortRef.current = null
        setReconnecting(false)
        setStreaming(false)
        setStage('')
        if (!controller.signal.aborted && activeConvRef.current === id) {
          await syncConversationFromServer(id)
          await refreshConversations()
        }
      }
    },
    [applyEvent, refreshConversations, syncConversationFromServer],
  )

  const loadConversation = useCallback(
    async (id: string, options?: { openPanel?: boolean }) => {
      abortRef.current?.abort()
      abortRef.current = null
      setStreaming(false)
      setReconnecting(false)
      setStage('')
      setError(null)
      try {
        const data = await api.assistantConversation(id)
        setConversationId(data.id)
        setTitle(data.title)
        setOverrideModel(data.override_model || '')
        setModeOverride(data.execution_mode ?? null)
        setEnabledSkills(data.enabled_skills ?? [])
        setContextStats(data.context ?? null)
        setMessages(serverMessages(data))
        if (options?.openPanel !== false) setOpen(true)
        if (data.active_run?.status === 'running') {
          void attachToActiveRun(data.id)
        }
      } catch (caught) {
        // 如果本地缓存的旧会话已被删除，静默清理本地缓存
        if (activeConvRef.current === id) {
          setConversationId(null)
          setMessages([])
        }
        if (options?.openPanel !== false) {
          notifyBad(caught instanceof Error ? caught.message : '会话加载失败')
        }
      }
    },
    [attachToActiveRun, setOpen],
  )

  // 页面刷新或关闭再进入时自动恢复上次会话与后台运行现场
  useEffect(() => {
    if (restoredRef.current) return
    restoredRef.current = true
    if (initial.conversationId) {
      void loadConversation(initial.conversationId, { openPanel: initial.open })
    }
  }, [initial.conversationId, initial.open, loadConversation])

  // 仅取消当前浏览器的流监听，不中断后端后台执行
  useEffect(() => {
    return () => {
      abortRef.current?.abort()
    }
  }, [])

  const stop = useCallback(() => {
    const activeId = activeConvRef.current
    abortRef.current?.abort()
    abortRef.current = null
    setStreaming(false)
    setReconnecting(false)
    setStage('')
    if (activeId) {
      void api.cancelAssistantRun(activeId).catch(() => undefined)
    }
    setMessages((current) =>
      current.map((message) =>
        message.pending
          ? {
              ...message,
              pending: false,
              error: message.content || message.reasoning ? undefined : '已停止生成',
            }
          : message,
      ),
    )
  }, [])

  const newConversation = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
    setStreaming(false)
    setReconnecting(false)
    setStage('')
    setError(null)
    setConversationId(null)
    setTitle('新对话')
    setOverrideModel('')
    setModeOverride(null)
    setEnabledSkills([])
    setContextStats(null)
    setMessages([])
    setPendingAttachments([])
  }, [])

  const deleteConversation = useCallback(
    async (id: string) => {
      await api.deleteAssistantConversation(id)
      await refreshConversations()
      if (conversationId === id) newConversation()
    },
    [conversationId, newConversation, refreshConversations],
  )

  const uploadFiles = useCallback(
    async (files: FileList | File[]) => {
      const list = Array.from(files)
      if (!list.length) return
      setUploadingAttachments(true)
      try {
        const uploaded: AssistantAttachment[] = []
        for (const file of list.slice(0, 6)) {
          const item = await api.uploadAssistantAttachment(file, activeConvRef.current)
          uploaded.push(item)
        }
        setPendingAttachments((current) => [...current, ...uploaded].slice(0, 8))
      } catch (caught) {
        notifyBad(caught instanceof Error ? caught.message : '附件上传失败')
      } finally {
        setUploadingAttachments(false)
      }
    },
    [],
  )

  const removeAttachment = useCallback(async (id: string) => {
    setPendingAttachments((current) => current.filter((item) => item.id !== id))
    try {
      await api.deleteAssistantAttachment(id)
    } catch {
      /* ignore */
    }
  }, [])

  const toggleDisclosedSkill = useCallback(async (slug: string) => {
    const cleaned = slug.trim()
    if (!cleaned) return
    const next = enabledSkills.includes(cleaned)
      ? enabledSkills.filter((item) => item !== cleaned)
      : [...enabledSkills, cleaned].slice(0, 12)
    setEnabledSkills(next)
    const activeId = activeConvRef.current
    if (!activeId) return
    try {
      const updated = await api.updateAssistantConversation(activeId, { enabled_skills: next })
      if (updated.enabled_skills) setEnabledSkills(updated.enabled_skills)
    } catch (caught) {
      setEnabledSkills(enabledSkills)
      notifyBad(caught instanceof Error ? caught.message : '更新 Skill 披露失败')
    }
  }, [enabledSkills])

  const clearDisclosedSkills = useCallback(async () => {
    const prev = enabledSkills
    setEnabledSkills([])
    const activeId = activeConvRef.current
    if (!activeId) return
    try {
      await api.updateAssistantConversation(activeId, { enabled_skills: [] })
    } catch (caught) {
      setEnabledSkills(prev)
      notifyBad(caught instanceof Error ? caught.message : '清空 Skill 披露失败')
    }
  }, [enabledSkills])

  const compactContext = useCallback(async () => {
    const activeId = activeConvRef.current
    if (!activeId || streaming || compacting) return
    setCompacting(true)
    try {
      const res = await api.compactAssistantConversation(activeId)
      setContextStats(res.context)
      if (res.compacted) {
        notifyOk(`已压缩 ${res.compacted_messages} 条早期消息`)
      } else {
        notifyOk(res.reason || '当前上下文较短，无需压缩')
      }
    } catch (caught) {
      notifyBad(caught instanceof Error ? caught.message : '上下文压缩失败')
    } finally {
      setCompacting(false)
    }
  }, [compacting, streaming])

  const executionMode: AssistantExecutionMode =
    modeOverride ?? settingsQuery.data?.default_execution_mode ?? 'approval'

  const switchExecutionMode = useCallback(
    async (mode: AssistantExecutionMode) => {
      const prev = modeOverride
      setModeOverride(mode)
      const activeId = activeConvRef.current
      if (!activeId) {
        notifyOk(mode === 'auto' ? '已切换为 Auto 自动模式' : '已切换为审批模式')
        return
      }
      try {
        const updated = await api.updateAssistantConversation(activeId, { execution_mode: mode })
        if (updated.execution_mode) setModeOverride(updated.execution_mode)
        notifyOk(mode === 'auto' ? '已切换为 Auto 自动模式' : '已切换为审批模式')
      } catch (caught) {
        setModeOverride(prev)
        notifyBad(caught instanceof Error ? caught.message : '切换执行模式失败')
      }
    },
    [modeOverride],
  )

  const switchModelPreset = useCallback(
    async (presetId: string) => {
      let activeId = activeConvRef.current
      if (!activeId) {
        try {
          const created = await api.createAssistantConversation()
          activeId = created.id
          setConversationId(activeId)
          setTitle(created.title)
          await refreshConversations()
        } catch (caught) {
          notifyBad(caught instanceof Error ? caught.message : '创建会话失败')
          return
        }
      }
      try {
        const updated = await api.updateAssistantConversation(activeId, { preset_id: presetId })
        setOverrideModel(updated.override_model || '')
        notifyOk(updated.override_model ? `已切换为 ${updated.override_model}` : '已切回默认模型')
      } catch (caught) {
        notifyBad(caught instanceof Error ? caught.message : '切换模型失败')
      }
    },
    [refreshConversations],
  )

  const send = useCallback(
    async (raw: string, skills?: string[]) => {
      const text = raw.trim()
      const currentAttachments = pendingAttachments
      if ((!text && !currentAttachments.length) || streaming) return
      setError(null)
      let activeId = conversationId
      if (!activeId) {
        try {
          const created = await api.createAssistantConversation(
            modeOverride ? { execution_mode: modeOverride } : {},
          )
          activeId = created.id
          setConversationId(activeId)
          setTitle(created.title)
          if (created.execution_mode) setModeOverride(created.execution_mode)
          if (enabledSkills.length) {
            await api.updateAssistantConversation(activeId, { enabled_skills: enabledSkills })
          }
          await refreshConversations()
        } catch (caught) {
          setError(caught instanceof Error ? caught.message : '创建会话失败')
          return
        }
      }

      setPendingAttachments([])
      const stamp = Date.now()
      const assistantId = `local-assistant-${stamp}`
      setMessages((current) => [
        ...current,
        {
          id: `local-user-${stamp}`,
          role: 'user',
          content: text,
          reasoning: '',
          segments: text ? [{ type: 'text', content: text }] : [],
          toolCalls: [],
          attachments: currentAttachments,
          pending: false,
          createdAt: new Date().toISOString(),
        },
        {
          id: assistantId,
          role: 'assistant',
          content: '',
          reasoning: '',
          segments: [],
          toolCalls: [],
          pending: true,
          createdAt: new Date().toISOString(),
        },
      ])
      setStreaming(true)
      setStage('正在思考')
      const controller = new AbortController()
      abortRef.current = controller
      let completed = false

      try {
        await streamAssistantMessage(
          activeId,
          {
            content: text,
            page: buildPageContext(),
            attachment_ids: currentAttachments.map((item) => item.id),
            skills: skills?.length ? skills : undefined,
            execution_mode: executionMode,
          },
          {
            signal: controller.signal,
            onEvent: (event, data) => {
              if (event === 'done' || event === 'error') completed = true
              applyEvent(assistantId, event, data)
            },
          },
        )
        if (!completed) {
          updateAssistant(assistantId, (message) => ({
            ...message,
            pending: false,
            error: message.content ? undefined : '连接已断开，请重试',
          }))
        }
        await syncConversationFromServer(activeId)
        await refreshConversations()
      } catch (caught) {
        if (controller.signal.aborted) {
          updateAssistant(assistantId, (message) => ({
            ...message,
            pending: false,
            error: message.content ? undefined : '已停止生成',
          }))
        } else {
          const message = caught instanceof Error ? caught.message : '请求失败'
          setError(message)
          updateAssistant(assistantId, (current) => ({
            ...current,
            pending: false,
            error: message,
          }))
        }
      } finally {
        abortRef.current = null
        setStreaming(false)
        setStage('')
      }
    },
    [
      applyEvent,
      buildPageContext,
      conversationId,
      enabledSkills,
      executionMode,
      modeOverride,
      pendingAttachments,
      refreshConversations,
      streaming,
      syncConversationFromServer,
      updateAssistant,
    ],
  )

  const decideApproval = useCallback(
    async (approvalId: string, decision: 'approve' | 'reject') => {
      if (!conversationId || streaming) return
      const call = messages.flatMap((message) => message.toolCalls).find((item) => item.approval?.id === approvalId)
      if (!call) return
      setError(null)
      setStreaming(true)
      setStage(decision === 'approve' ? '正在执行审批' : '正在取消操作')
      updateToolCall(call.id, (item) => ({
        ...item,
        status: 'running',
        approval: item.approval
          ? { ...item.approval, status: decision === 'approve' ? 'approved' : 'rejected' }
          : item.approval,
      }))
      const stamp = Date.now()
      const assistantId = `local-approval-${stamp}`
      setMessages((current) => [
        ...current,
        {
          id: assistantId,
          role: 'assistant',
          content: '',
          reasoning: '',
          segments: [],
          toolCalls: [],
          pending: true,
          createdAt: new Date().toISOString(),
        },
      ])
      const controller = new AbortController()
      abortRef.current = controller
      let completed = false
      try {
        await streamApprovalDecision(
          approvalId,
          { decision, page: buildPageContext() },
          {
            signal: controller.signal,
            onEvent: (event, data) => {
              if (event === 'done' || event === 'error') completed = true
              applyEvent(assistantId, event, data)
            },
          },
        )
        if (!completed) {
          updateAssistant(assistantId, (message) => ({
            ...message,
            pending: false,
            error: message.content ? undefined : '连接已断开，请重试',
          }))
        }
        await syncConversationFromServer(conversationId)
        await refreshConversations()
      } catch (caught) {
        const message = caught instanceof Error ? caught.message : '审批失败'
        setError(message)
        updateAssistant(assistantId, (current) => ({ ...current, pending: false, error: message }))
        updateToolCall(call.id, (item) => ({
          ...item,
          status: 'error',
          error: message,
          approval: item.approval ? { ...item.approval, status: 'failed' } : item.approval,
        }))
      } finally {
        abortRef.current = null
        setStreaming(false)
        setStage('')
      }
    },
    [
      applyEvent,
      buildPageContext,
      conversationId,
      messages,
      refreshConversations,
      streaming,
      syncConversationFromServer,
      updateAssistant,
      updateToolCall,
    ],
  )

  const decideBatchApprovals = useCallback(
    async (decisions: { approval_id: string; decision: 'approve' | 'reject' }[]) => {
      if (!conversationId || streaming || !decisions.length) return
      setError(null)
      setStreaming(true)
      setStage('正在批量处理审批…')
      const stamp = Date.now()
      const assistantId = `local-batch-${stamp}`
      setMessages((current) => [
        ...current,
        {
          id: assistantId,
          role: 'assistant',
          content: '',
          reasoning: '',
          segments: [],
          toolCalls: [],
          pending: true,
          createdAt: new Date().toISOString(),
        },
      ])
      const controller = new AbortController()
      abortRef.current = controller
      try {
        await streamBatchApprovalDecision(
          { conversation_id: conversationId, decisions, page: buildPageContext() },
          {
            signal: controller.signal,
            onEvent: (event, data) => {
              applyEvent(assistantId, event, data)
            },
          },
        )
        await syncConversationFromServer(conversationId)
        await refreshConversations()
      } catch (caught) {
        const message = caught instanceof Error ? caught.message : '批量审批失败'
        setError(message)
        updateAssistant(assistantId, (current) => ({ ...current, pending: false, error: message }))
      } finally {
        abortRef.current = null
        setStreaming(false)
        setStage('')
      }
    },
    [applyEvent, buildPageContext, conversationId, refreshConversations, streaming, syncConversationFromServer, updateAssistant],
  )

  const regenerate = useCallback(
    async (serverMessageId: number, editedContent?: string) => {
      if (!conversationId || streaming) return
      setError(null)
      setStreaming(true)
      setStage('正在重新生成…')
      const stamp = Date.now()
      const assistantId = `local-regen-${stamp}`
      setMessages((current) => {
        const idx = current.findIndex((msg) => msg.serverId === serverMessageId)
        const base = idx >= 0 ? current.slice(0, idx) : current
        const next: UiMessage[] = [...base]
        if (editedContent !== undefined) {
          next.push({
            id: `local-user-edit-${stamp}`,
            role: 'user',
            content: editedContent,
            reasoning: '',
            segments: [{ type: 'text', content: editedContent }],
            toolCalls: [],
            pending: false,
            createdAt: new Date().toISOString(),
          })
        }
        next.push({
          id: assistantId,
          role: 'assistant',
          content: '',
          reasoning: '',
          segments: [],
          toolCalls: [],
          pending: true,
          createdAt: new Date().toISOString(),
        })
        return next
      })
      const controller = new AbortController()
      abortRef.current = controller
      try {
        await streamRegenerateMessage(
          conversationId,
          { message_id: serverMessageId, content: editedContent, page: buildPageContext() },
          {
            signal: controller.signal,
            onEvent: (event, data) => {
              applyEvent(assistantId, event, data)
            },
          },
        )
        await syncConversationFromServer(conversationId)
        await refreshConversations()
      } catch (caught) {
        const message = caught instanceof Error ? caught.message : '重新生成失败'
        setError(message)
        updateAssistant(assistantId, (current) => ({ ...current, pending: false, error: message }))
      } finally {
        abortRef.current = null
        setStreaming(false)
        setStage('')
      }
    },
    [applyEvent, buildPageContext, conversationId, refreshConversations, streaming, syncConversationFromServer, updateAssistant],
  )

  const lastConversation = useMemo(
    () => conversationsQuery.data?.items.find((item) => item.id !== conversationId) ?? null,
    [conversationsQuery.data?.items, conversationId],
  )

  const pendingApprovals = useMemo(() => {
    const list: AssistantApproval[] = []
    for (const message of messages) {
      for (const call of message.toolCalls) {
        if (call.approval?.status === 'pending') {
          list.push(call.approval)
        }
      }
    }
    return list
  }, [messages])

  const hasPendingApproval = pendingApprovals.length > 0
  const presets = useMemo(() => presetsQuery.data?.items ?? [], [presetsQuery.data?.items])
  const activeModel = overrideModel || settingsQuery.data?.model || ''

  const value = useMemo<AssistantContextValue>(
    () => ({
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
      settings: settingsQuery.data,
      settingsLoading: settingsQuery.isPending,
      presets,
      activeModel,
      overrideModel,
      executionMode,
      enabledSkills,
      contextStats,
      compacting,
      conversations: conversationsQuery.data?.items ?? [],
      conversationsLoading: conversationsQuery.isPending,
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
      setPageSummary,
      refreshSettings,
      refreshConversations,
    }),
    [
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
      settingsQuery.data,
      settingsQuery.isPending,
      presets,
      activeModel,
      overrideModel,
      executionMode,
      enabledSkills,
      contextStats,
      compacting,
      conversationsQuery.data?.items,
      conversationsQuery.isPending,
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
      setPageSummary,
      refreshSettings,
      refreshConversations,
    ],
  )

  return <AssistantContext.Provider value={value}>{children}</AssistantContext.Provider>
}

export function useAssistant() {
  const value = useContext(AssistantContext)
  if (!value) throw new Error('useAssistant 必须在 AssistantProvider 内使用')
  return value
}

export function useAssistantPageContext(summary: string | null | undefined) {
  const ctx = useContext(AssistantContext)
  useEffect(() => {
    if (!ctx) return
    ctx.setPageSummary(summary || '')
    return () => {
      ctx.setPageSummary('')
    }
  }, [ctx, summary])
}
