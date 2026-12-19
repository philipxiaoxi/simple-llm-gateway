import { Check, Copy } from 'lucide-react'
import { isValidElement, useState, type ReactNode } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

import { copyText } from '../../lib/utils'

function extractText(node: ReactNode): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (Array.isArray(node)) return node.map(extractText).join('')
  if (isValidElement<{ children?: ReactNode }>(node)) {
    return extractText(node.props.children)
  }
  return ''
}

function extractLang(node: ReactNode): string {
  if (isValidElement<{ className?: string }>(node)) {
    const match = /language-([\w-]+)/.exec(node.props.className ?? '')
    if (match) return match[1]
  }
  return ''
}

function CodeBlock({ children }: { children: ReactNode }) {
  const [copied, setCopied] = useState(false)
  const lang = extractLang(children)
  const raw = extractText(children).replace(/\n$/, '')

  return (
    <div className="my-2.5 overflow-hidden rounded-xl border border-line/80 bg-ink/80">
      <div className="flex items-center justify-between border-b border-line/60 bg-panel-2/50 px-3 py-1.5 text-[10px] text-mist-soft">
        <span className="font-mono uppercase tracking-wider">{lang || 'code'}</span>
        <button
          type="button"
          onClick={async () => {
            try {
              await copyText(raw)
              setCopied(true)
              window.setTimeout(() => setCopied(false), 1400)
            } catch {
              // ignore copy error
            }
          }}
          className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-mist transition-colors hover:bg-elevate hover:text-paper"
        >
          {copied ? <Check size={11} className="text-ok" /> : <Copy size={11} />}
          <span>{copied ? '已复制' : '复制'}</span>
        </button>
      </div>
      <pre className="max-w-full overflow-x-auto p-3 font-mono text-[12px] leading-5 text-paper">
        {children}
      </pre>
    </div>
  )
}

export function AssistantMarkdown({ content }: { content: string }) {
  return (
    <div className="assistant-markdown min-w-0 text-[14px] leading-[1.68] text-paper">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          p: ({ children }) => <p className="my-2 break-words first:mt-0 last:mb-0">{children}</p>,
          a: ({ href, children }) => (
            <a
              href={href}
              target="_blank"
              rel="noreferrer noopener"
              className="break-all text-info underline decoration-info/40 underline-offset-2 hover:decoration-info"
            >
              {children}
            </a>
          ),
          img: ({ src, alt }) => (
            <img
              src={src}
              alt={alt ?? ''}
              loading="lazy"
              className="my-2.5 max-h-72 w-auto max-w-full rounded-xl border border-line bg-ink/40 object-contain"
            />
          ),
          strong: ({ children }) => <strong className="font-semibold text-paper">{children}</strong>,
          em: ({ children }) => <em className="text-mist-strong">{children}</em>,
          ul: ({ children }) => <ul className="my-2 list-disc space-y-1 pl-5 marker:text-signal/80">{children}</ul>,
          ol: ({ children }) => <ol className="my-2 list-decimal space-y-1 pl-5 marker:text-signal/80">{children}</ol>,
          li: ({ children }) => <li className="min-w-0 break-words pl-0.5">{children}</li>,
          h1: ({ children }) => <h1 className="mt-4 mb-1.5 text-[16px] font-semibold tracking-tight text-paper first:mt-0">{children}</h1>,
          h2: ({ children }) => <h2 className="mt-3.5 mb-1.5 text-[15px] font-semibold tracking-tight text-paper first:mt-0">{children}</h2>,
          h3: ({ children }) => <h3 className="mt-3 mb-1 text-[14px] font-medium text-paper first:mt-0">{children}</h3>,
          blockquote: ({ children }) => (
            <blockquote className="my-2.5 border-l-2 border-signal/40 pl-3 text-mist-strong">{children}</blockquote>
          ),
          hr: () => <hr className="my-3.5 border-line/70" />,
          pre: ({ children }) => <CodeBlock>{children}</CodeBlock>,
          code: ({ className, children }) => (
            <code
              className={
                className
                  ? `font-mono text-[12px] ${className}`
                  : 'rounded-md bg-elevate-strong px-1.5 py-0.5 font-mono text-[12px] text-signal'
              }
            >
              {children}
            </code>
          ),
          table: ({ children }) => (
            <div className="my-2.5 max-w-full overflow-x-auto rounded-xl border border-line/80">
              <table className="w-full border-collapse text-xs">{children}</table>
            </div>
          ),
          thead: ({ children }) => <thead className="bg-elevate text-left text-mist-strong">{children}</thead>,
          th: ({ children }) => <th className="whitespace-nowrap border-b border-line px-2.5 py-1.5 font-medium">{children}</th>,
          td: ({ children }) => <td className="border-b border-line/50 px-2.5 py-1.5 align-top">{children}</td>,
          tr: ({ children }) => <tr className="last:[&>td]:border-b-0">{children}</tr>,
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  )
}
