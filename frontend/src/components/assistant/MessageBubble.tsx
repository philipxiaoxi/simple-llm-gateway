import { Brain, Check, ChevronDown, Copy, Paperclip, Pencil, RotateCw, Sparkles, X } from 'lucide-react'
import { useState } from 'react'

import { notifyOk } from '../../lib/toast'
import { cn, copyText } from '../../lib/utils'
import { AssistantMarkdown } from './AssistantMarkdown'
import type { UiMessage } from './AssistantProvider'
import { ToolCallCard } from './ToolCallCard'

function TypingDots() {
  return (
    <span className="inline-flex items-center gap-1 py-1" aria-label="正在生成">
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-signal [animation-delay:-0.2s]" />
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-signal [animation-delay:-0.1s]" />
      <span className="h-1.5 w-1.5 animate-bounce rounded-full bg-signal" />
    </span>
  )
}

function ReasoningBlock({ content, live }: { content: string; live: boolean }) {
  const [open, setOpen] = useState(live)
  return (
    <details
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
      className={cn(
        'group/reasoning overflow-hidden rounded-xl border',
        live
          ? 'border-signal/25 bg-gradient-to-br from-signal/8 via-panel/50 to-info/5'
          : 'border-line/70 bg-ink/25',
      )}
    >
      <summary className="flex cursor-pointer list-none items-center gap-1.5 px-2.5 py-1.5 text-[11px] text-mist-soft transition-colors hover:text-mist [&::-webkit-details-marker]:hidden">
        <Brain size={12} className={cn(live && 'animate-pulse text-signal')} />
        思考过程
        {live ? <span className="text-signal/80">· 进行中</span> : null}
        <ChevronDown size={12} className="ml-auto transition-transform group-open/reasoning:rotate-180" />
      </summary>
      <div className="max-h-44 overflow-y-auto border-t border-line/50 px-2.5 py-2 text-[11px] leading-5 whitespace-pre-wrap break-words text-mist">
        {content}
      </div>
    </details>
  )
}

export function MessageBubble({
  message,
  disabled = false,
  onDecideApproval,
  onRegenerate,
}: {
  message: UiMessage
  disabled?: boolean
  onDecideApproval: (approvalId: string, decision: 'approve' | 'reject') => void
  onRegenerate?: (serverMessageId: number, editedContent?: string) => void
}) {
  const [copied, setCopied] = useState(false)
  const [editing, setEditing] = useState(false)
  const [editText, setEditText] = useState(message.content)

  if (message.role === 'user') {
    const attachments = message.attachments ?? []
    return (
      <div className="group flex min-w-0 justify-end">
        <div className="relative max-w-[86%]">
          {editing ? (
            <div className="w-72 rounded-2xl border border-signal/50 bg-panel-2 p-2.5 text-paper shadow-menu">
              <textarea
                value={editText}
                onChange={(event) => setEditText(event.target.value)}
                rows={3}
                className="w-full resize-none rounded-lg border border-line bg-control px-2.5 py-1.5 text-sm text-paper outline-none focus:border-signal"
              />
              <div className="mt-2 flex justify-end gap-1.5">
                <button
                  type="button"
                  className="inline-flex h-7 items-center gap-1 rounded-md border border-line px-2 text-xs text-mist hover:text-paper"
                  onClick={() => {
                    setEditing(false)
                    setEditText(message.content)
                  }}
                >
                  <X size={12} /> 取消
                </button>
                <button
                  type="button"
                  disabled={!editText.trim() || disabled}
                  className="inline-flex h-7 items-center gap-1 rounded-md bg-signal px-2.5 text-xs font-medium text-on-signal disabled:opacity-40"
                  onClick={() => {
                    if (message.serverId && onRegenerate) {
                      onRegenerate(message.serverId, editText.trim())
                    }
                    setEditing(false)
                  }}
                >
                  重发
                </button>
              </div>
            </div>
          ) : (
            <div className="rounded-2xl rounded-br-md bg-signal px-3.5 py-2 text-sm leading-6 text-on-signal shadow-[0_6px_24px_-12px_rgba(200,245,66,0.7)]">
              {attachments.length ? (
                <div className="mb-1.5 flex flex-wrap gap-1.5">
                  {attachments.map((att) => (
                    <span
                      key={att.id}
                      className="inline-flex max-w-full items-center gap-1 rounded-lg bg-black/15 px-2 py-0.5 text-[11px] font-medium"
                    >
                      <Paperclip size={11} className="shrink-0" />
                      <span className="truncate">{att.filename}</span>
                      {att.size_label ? <span className="shrink-0 opacity-75">({att.size_label})</span> : null}
                    </span>
                  ))}
                </div>
              ) : null}
              {message.content ? <div className="whitespace-pre-wrap break-words">{message.content}</div> : null}
            </div>
          )}
          {!editing && message.serverId && onRegenerate && !disabled ? (
            <button
              type="button"
              aria-label="编辑并重发"
              title="编辑并重发"
              onClick={() => {
                setEditText(message.content)
                setEditing(true)
              }}
              className="absolute -left-7 top-1 hidden h-6 w-6 items-center justify-center rounded-full border border-line bg-panel text-mist shadow-menu transition-colors hover:text-paper group-hover:flex"
            >
              <Pencil size={11} />
            </button>
          ) : null}
        </div>
      </div>
    )
  }

  const hasBody = Boolean(message.content.trim())
  const hasTools = message.toolCalls.length > 0
  const hasReasoning = Boolean(message.reasoning.trim())
  const hasSegments = message.segments.length > 0
  const showTyping = message.pending && !hasSegments && !hasReasoning

  return (
    <div className="flex min-w-0 items-start gap-2.5">
      <span className="mt-0.5 flex h-7 w-7 shrink-0 items-center justify-center rounded-lg border border-signal/25 bg-gradient-to-br from-signal/20 via-panel-2 to-info/10 text-signal shadow-[inset_0_1px_0_rgba(255,255,255,0.08)]">
        <Sparkles size={14} />
      </span>
      <div className="min-w-0 flex-1">
        <div
          className={cn(
            'group relative max-w-full rounded-2xl rounded-tl-md border px-3.5 py-2.5',
            message.error && !hasBody && !hasTools && !hasReasoning
              ? 'border-danger/30 bg-danger/10'
              : 'border-line/80 bg-panel-2/75 shadow-[0_10px_30px_-18px_rgba(0,0,0,0.6)]',
          )}
        >
          {message.segments.length ? (
            <div className="grid gap-1">
              {message.segments.map((segment, index) => {
                if (segment.type === 'reasoning') {
                  return (
                    <ReasoningBlock
                      key={`reasoning-${index}`}
                      content={segment.content}
                      live={message.pending && index === message.segments.length - 1}
                    />
                  )
                }
                if (segment.type === 'text') {
                  return <AssistantMarkdown key={`text-${index}`} content={segment.content} />
                }
                const call = message.toolCalls.find((item) => item.id === segment.id)
                return call ? (
                  <ToolCallCard key={call.id} call={call} onDecideApproval={onDecideApproval} />
                ) : null
              })}
            </div>
          ) : hasBody ? (
            <AssistantMarkdown content={message.content} />
          ) : null}
          {showTyping ? <TypingDots /> : null}
          {!message.segments.length && hasTools ? (
            <div className="mt-1 grid gap-2">
              {message.toolCalls.map((call) => (
                <ToolCallCard key={call.id} call={call} onDecideApproval={onDecideApproval} />
              ))}
            </div>
          ) : null}
          {message.error ? (
            <div
              className={cn(
                'mt-1.5 text-xs leading-5',
                hasBody || hasTools || hasReasoning
                  ? 'rounded-lg border border-danger/25 bg-danger/5 px-2.5 py-1.5 text-danger'
                  : 'text-danger',
              )}
            >
              {message.error}
            </div>
          ) : null}
          {hasBody || (message.serverId && onRegenerate && !disabled) ? (
            <div className="absolute -right-1 -top-3 hidden items-center gap-1 group-hover:flex">
              {message.serverId && onRegenerate && !disabled ? (
                <button
                  type="button"
                  className="flex h-7 w-7 items-center justify-center rounded-full border border-line bg-panel text-mist shadow-menu transition-colors hover:text-signal md:h-6 md:w-6"
                  aria-label="重新生成"
                  title="重新生成"
                  onClick={() => onRegenerate(message.serverId!)}
                >
                  <RotateCw size={11} />
                </button>
              ) : null}
              {hasBody ? (
                <button
                  type="button"
                  className="flex h-7 w-7 items-center justify-center rounded-full border border-line bg-panel text-mist shadow-menu transition-colors hover:text-paper md:h-6 md:w-6"
                  aria-label="复制回复"
                  title="复制回复"
                  onClick={async () => {
                    try {
                      await copyText(message.content)
                      setCopied(true)
                      notifyOk('已复制')
                      window.setTimeout(() => setCopied(false), 1500)
                    } catch {
                      notifyOk('复制失败')
                    }
                  }}
                >
                  {copied ? <Check size={12} /> : <Copy size={12} />}
                </button>
              ) : null}
            </div>
          ) : null}
        </div>
      </div>
    </div>
  )
}
