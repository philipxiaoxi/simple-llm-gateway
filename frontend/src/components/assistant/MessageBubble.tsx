import { Brain, Check, ChevronRight, Copy, Paperclip, Pencil, RotateCw, X } from 'lucide-react'
import { useState } from 'react'

import { notifyOk } from '../../lib/toast'
import { cn, copyText } from '../../lib/utils'
import { AssistantMarkdown } from './AssistantMarkdown'
import type { UiMessage } from './AssistantProvider'
import { ToolCallCard } from './ToolCallCard'

function TypingDots() {
  return (
    <div className="inline-flex items-center gap-1.5 py-1.5" aria-label="正在生成">
      <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-signal [animation-delay:-0.3s]" />
      <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-signal [animation-delay:-0.15s]" />
      <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-signal" />
    </div>
  )
}

function ReasoningBlock({ content, live }: { content: string; live: boolean }) {
  const [open, setOpen] = useState(live)
  return (
    <details
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
      className="group/reasoning my-1"
    >
      <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 rounded-full py-1 text-[11px] text-mist-soft transition-colors hover:text-paper [&::-webkit-details-marker]:hidden">
        <Brain size={12} className={cn(live ? 'animate-pulse text-signal' : 'text-mist-soft')} />
        <span>{live ? '深度思考中' : '思考过程'}</span>
        <ChevronRight
          size={11}
          className="transition-transform group-open/reasoning:rotate-90"
        />
      </summary>
      <div className="mt-1 max-h-48 overflow-y-auto border-l-2 border-signal/30 pl-3 text-[12px] leading-5 whitespace-pre-wrap break-words text-mist">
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
      <div className="group flex min-w-0 flex-col items-end">
        <div className={cn('relative', editing ? 'w-full max-w-sm' : 'max-w-[85%]')}>
          {editing ? (
            <div className="w-full rounded-2xl border border-signal/45 bg-panel-2 p-2.5 text-paper shadow-menu">
              <textarea
                value={editText}
                onChange={(event) => setEditText(event.target.value)}
                rows={3}
                className="w-full resize-none rounded-xl border border-line bg-control px-3 py-2 text-[15px] text-paper outline-none focus:border-signal sm:text-sm"
              />
              <div className="mt-2 flex justify-end gap-1.5">
                <button
                  type="button"
                  className="inline-flex h-7 items-center gap-1 rounded-lg border border-line px-2.5 text-xs text-mist hover:text-paper"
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
                  className="inline-flex h-7 items-center gap-1 rounded-lg bg-signal px-3 text-xs font-medium text-on-signal disabled:opacity-40"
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
            <div className="rounded-[18px] rounded-br-[6px] bg-signal px-3.5 py-2 text-[14px] leading-6 text-on-signal shadow-[0_6px_22px_-12px_rgba(200,245,66,0.65)]">
              {attachments.length ? (
                <div className="mb-1.5 flex flex-wrap gap-1.5">
                  {attachments.map((att) => (
                    <span
                      key={att.id}
                      className="inline-flex max-w-full items-center gap-1 rounded-md bg-black/15 px-2 py-0.5 text-[11px] font-medium"
                    >
                      <Paperclip size={11} className="shrink-0" />
                      <span className="truncate">{att.filename}</span>
                    </span>
                  ))}
                </div>
              ) : null}
              {message.content ? <div className="whitespace-pre-wrap break-words">{message.content}</div> : null}
            </div>
          )}
        </div>
        {!editing && message.serverId && onRegenerate && !disabled ? (
          <button
            type="button"
            aria-label="编辑并重发"
            title="编辑并重发"
            onClick={() => {
              setEditText(message.content)
              setEditing(true)
            }}
            className="mt-1 inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[11px] text-mist-soft opacity-70 transition-opacity hover:text-paper lg:opacity-0 lg:group-hover:opacity-100"
          >
            <Pencil size={10} />
            编辑
          </button>
        ) : null}
      </div>
    )
  }

  const hasBody = Boolean(message.content.trim())
  const hasTools = message.toolCalls.length > 0
  const hasReasoning = Boolean(message.reasoning.trim())
  const hasSegments = message.segments.length > 0
  const showTyping = message.pending && !hasSegments && !hasReasoning
  const showFooterActions = !message.pending && (hasBody || Boolean(message.serverId && onRegenerate && !disabled))

  return (
    <div className="group min-w-0">
      <div className="min-w-0">
        {message.segments.length ? (
          <div className="grid gap-1.5">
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
          <div className="mt-1.5 grid gap-1.5">
            {message.toolCalls.map((call) => (
              <ToolCallCard key={call.id} call={call} onDecideApproval={onDecideApproval} />
            ))}
          </div>
        ) : null}

        {message.error ? (
          <div className="mt-2 rounded-xl border border-danger/25 bg-danger/8 px-3 py-2 text-xs leading-5 text-danger">
            {message.error}
          </div>
        ) : null}

        {showFooterActions ? (
          <div className="mt-2 flex items-center gap-1 opacity-75 transition-opacity lg:opacity-0 lg:group-hover:opacity-100">
            {hasBody ? (
              <button
                type="button"
                className="inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-[11px] text-mist-soft transition-colors hover:bg-elevate hover:text-paper"
                aria-label="复制回复"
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
                {copied ? <Check size={11} className="text-ok" /> : <Copy size={11} />}
                <span>{copied ? '已复制' : '复制'}</span>
              </button>
            ) : null}
            {message.serverId && onRegenerate && !disabled ? (
              <button
                type="button"
                className="inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-[11px] text-mist-soft transition-colors hover:bg-elevate hover:text-signal"
                aria-label="重新生成"
                onClick={() => onRegenerate(message.serverId!)}
              >
                <RotateCw size={11} />
                <span>重试</span>
              </button>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  )
}
