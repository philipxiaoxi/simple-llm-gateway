import type { ReactNode } from 'react'

import { Badge } from './ui'
import { cn } from '../lib/utils'

// 结构化字段的展示顺序与中文名；未在这里出现的字段归到「其他」
const FIELD_LABELS: Record<string, string> = {
  type: '异常类型',
  message: '异常信息',
  endpoint: '请求端点',
  method: '请求方法',
  upstream_status: '上游 HTTP',
  rpc_code: 'google.rpc code',
  rpc_status: 'google.rpc status',
  rpc_message: 'google.rpc message',
  upstream_type: '上游错误类型',
  upstream_code: '上游错误码',
  upstream_status_text: '上游错误状态',
  upstream_message: '上游错误信息',
  upstream_details: '上游错误明细',
  model: '模型',
  project: '项目',
  request_id: '请求 ID',
  quota_reset: '额度恢复时间',
  timeout: '超时',
  tos_violation: '账号违规',
}

const HIDDEN_FIELDS = new Set(['response_body', 'response_body_truncated', 'response_headers', 'attempts', 'endpoints_tried'])

type Attempt = { endpoint?: string; status?: number; error?: string }

function formatValue(value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (typeof value === 'string') return value
  if (typeof value === 'number') return String(value)
  return JSON.stringify(value, null, 2)
}

function asAttempts(value: unknown): Attempt[] {
  if (!Array.isArray(value)) return []
  return value.filter((item): item is Attempt => typeof item === 'object' && item !== null)
}

function asHeaders(value: unknown): [string, string][] {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return []
  return Object.entries(value as Record<string, unknown>).map(([key, item]) => [key, formatValue(item)])
}

export function LogErrorDetail({ detail }: { detail: Record<string, unknown> }) {
  const attempts = asAttempts(detail.attempts)
  const headers = asHeaders(detail.response_headers)
  const endpointsTried = Array.isArray(detail.endpoints_tried)
    ? detail.endpoints_tried.map((item) => formatValue(item))
    : []
  const body = typeof detail.response_body === 'string' ? detail.response_body : ''
  const rest = Object.entries(detail).filter(
    ([key]) => !(key in FIELD_LABELS) && !HIDDEN_FIELDS.has(key),
  )
  const status = detail.upstream_status

  return (
    <CardBlock>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-medium text-paper">上游错误详情</span>
        {typeof status === 'number' ? <Badge tone="bad">上游 HTTP {status}</Badge> : null}
        {detail.tos_violation ? <Badge tone="bad">账号违规</Badge> : null}
        {detail.timeout ? <Badge tone="warn">超时</Badge> : null}
      </div>

      <dl className="mt-3 grid grid-cols-1 gap-x-6 gap-y-1.5 text-xs lg:grid-cols-2">
        {Object.entries(FIELD_LABELS)
          .filter(([key]) => detail[key] != null && detail[key] !== '')
          .map(([key, label]) => (
            <div key={key} className="flex min-w-0 gap-2">
              <dt className="shrink-0 text-mist">{label}</dt>
              <dd className="min-w-0 break-all font-mono text-paper">{formatValue(detail[key])}</dd>
            </div>
          ))}
        {rest.map(([key, value]) => (
          <div key={key} className="flex min-w-0 gap-2">
            <dt className="shrink-0 text-mist">{key}</dt>
            <dd className="min-w-0 whitespace-pre-wrap break-all font-mono text-paper">{formatValue(value)}</dd>
          </div>
        ))}
      </dl>

      {endpointsTried.length > 0 ? (
        <div className="mt-3 text-xs">
          <div className="text-mist">尝试过的端点</div>
          <ol className="mt-1 space-y-1">
            {endpointsTried.map((item, index) => (
              <li key={`${item}-${index}`} className="break-all font-mono text-paper">
                {index + 1}. {item}
              </li>
            ))}
          </ol>
        </div>
      ) : null}

      {attempts.length > 0 ? (
        <div className="mt-3 text-xs">
          <div className="text-mist">端点重试记录</div>
          <ol className="mt-1 space-y-1">
            {attempts.map((item, index) => (
              <li key={`${item.endpoint}-${index}`} className="break-all font-mono text-paper">
                {index + 1}. {item.endpoint || '—'}
                {typeof item.status === 'number' ? ` · HTTP ${item.status}` : ''}
                {item.error ? ` · ${item.error}` : ''}
              </li>
            ))}
          </ol>
        </div>
      ) : null}

      {headers.length > 0 ? (
        <div className="mt-3 text-xs">
          <div className="text-mist">上游响应头（节选）</div>
          <dl className="mt-1 grid grid-cols-1 gap-x-6 gap-y-1 lg:grid-cols-2">
            {headers.map(([key, value]) => (
              <div key={key} className="flex min-w-0 gap-2">
                <dt className="shrink-0 font-mono text-mist">{key}:</dt>
                <dd className="min-w-0 break-all font-mono text-paper">{value}</dd>
              </div>
            ))}
          </dl>
        </div>
      ) : null}

      {body ? (
        <div className="mt-3 text-xs">
          <div className="flex items-center gap-2 text-mist">
            上游原始报文
            {detail.response_body_truncated ? <Badge tone="warn">已截断</Badge> : null}
          </div>
          <pre className="mt-1 max-h-72 overflow-auto whitespace-pre-wrap break-all rounded-lg border border-line bg-ink/40 p-3 font-mono text-[11px] leading-relaxed text-paper">
            {body}
          </pre>
        </div>
      ) : null}
    </CardBlock>
  )
}

function CardBlock({ children }: { children: ReactNode }) {
  return (
    <div className={cn('break-words rounded-xl border border-line bg-panel/60 px-4 py-3 text-sm')}>
      {children}
    </div>
  )
}
