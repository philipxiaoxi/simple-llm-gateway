import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useState, type FormEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { ShieldCheck, UserCheck } from 'lucide-react'
import { Badge, Button, Card, Field, Input } from '../components/ui'
import { api, setToken, type OidcBindPending } from '../lib/api'
import { clearOidcAutoGuards, sanitizeNextPath, startOidcLogin, suppressOidcAutoLogin } from '../lib/oidc'
import { track } from '../lib/security'
import { notifyOk } from '../lib/toast'
import { errorMessage } from '../lib/utils'

export function OidcBindPage() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [pending, setPending] = useState<OidcBindPending | null>(null)
  const [loadingPending, setLoadingPending] = useState(true)
  const [pendingError, setPendingError] = useState('')

  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [submitError, setSubmitError] = useState('')
  const [submitting, setSubmitting] = useState(false)

  useEffect(() => {
    let active = true
    api
      .oidcBindPending()
      .then((data) => {
        if (!active) return
        setPending(data)
        setPendingError('')
      })
      .catch((err) => {
        if (!active) return
        setPending(null)
        setPendingError(errorMessage(err, '待绑定凭证已过期，请重新通过统一身份中心登录'))
      })
      .finally(() => {
        if (active) setLoadingPending(false)
      })
    return () => {
      active = false
    }
  }, [])

  async function onSubmit(event: FormEvent) {
    event.preventDefault()
    if (!username.trim() || !password) {
      setSubmitError('请输入本地业务账号与密码')
      return
    }
    setSubmitting(true)
    setSubmitError('')
    try {
      const result = await api.oidcBind(username.trim(), password)
      queryClient.clear()
      setToken(result.token)
      clearOidcAutoGuards()
      track('session_start')
      notifyOk('统一身份绑定成功')
      const safeNext = sanitizeNextPath(result.next_path)
      if (safeNext !== '/') {
        navigate(safeNext, { replace: true })
      } else {
        const desktop = window.matchMedia('(min-width: 768px)').matches
        navigate(desktop ? '/' : result.home_path || '/', { replace: true })
      }
    } catch (err) {
      setSubmitError(errorMessage(err, '绑定失败，请核对本地账号密码'))
    } finally {
      setSubmitting(false)
    }
  }

  async function onCancel() {
    suppressOidcAutoLogin()
    try {
      await api.oidcBindCancel()
    } catch {
      /* ignore */
    }
    navigate('/login?manual=1', { replace: true })
  }

  return (
    <div className="page-enter flex min-h-svh items-center justify-center bg-ink px-4 py-[max(1.5rem,var(--safe-top))] pb-[max(1.5rem,env(safe-area-inset-bottom))]">
      <Card className="w-full max-w-lg">
        <div className="flex items-center gap-2 font-mono text-xs tracking-[0.22em] text-signal">
          <ShieldCheck size={15} />
          <span>OIDC 显式账号绑定</span>
        </div>
        <h1 className="mt-2 text-2xl font-semibold">绑定本地业务账号</h1>
        <p className="mt-1 text-sm text-mist">
          首次使用统一身份登录 XAPI 时，系统不会按邮箱或用户名自动匹配旧账号。请手动验证已有业务账号与密码后完成绑定。
        </p>

        {loadingPending ? (
          <div className="mt-8 flex items-center justify-center gap-2 py-8 text-sm text-mist">
            <div className="h-5 w-5 animate-spin rounded-full border-2 border-signal/25 border-t-signal" />
            <span>正在读取统一身份信息…</span>
          </div>
        ) : pendingError || !pending ? (
          <div className="mt-6 space-y-4">
            <div className="rounded-lg border border-danger/30 bg-danger/10 px-4 py-3 text-sm text-danger">
              {pendingError || '待绑定凭证已过期，请重新登录'}
            </div>
            <div className="flex flex-col gap-2 sm:flex-row">
              <Button type="button" className="flex-1" onClick={() => startOidcLogin('/', { manual: true })}>
                重新通过办公平台登录
              </Button>
              <Button
                type="button"
                variant="line"
                className="flex-1"
                onClick={() => {
                  suppressOidcAutoLogin()
                  navigate('/login?manual=1', { replace: true })
                }}
              >
                返回登录页
              </Button>
            </div>
          </div>
        ) : (
          <>
            <div className="mt-5 rounded-xl border border-line bg-well/60 p-4">
              <div className="flex items-center justify-between gap-2">
                <div className="flex items-center gap-2 text-sm font-medium text-paper">
                  <UserCheck size={16} className="text-signal" />
                  <span>当前办公平台身份</span>
                </div>
                {pending.role ? <Badge tone="info">{pending.role}</Badge> : null}
              </div>
              <dl className="mt-3 grid grid-cols-1 gap-2 text-sm sm:grid-cols-2">
                <div>
                  <dt className="text-xs text-mist">登录账号</dt>
                  <dd className="mt-0.5 font-mono text-paper">{pending.username || pending.oidc_sub}</dd>
                </div>
                <div>
                  <dt className="text-xs text-mist">显示名称</dt>
                  <dd className="mt-0.5 text-paper">{pending.name || '—'}</dd>
                </div>
                <div className="sm:col-span-2">
                  <dt className="text-xs text-mist">邮箱</dt>
                  <dd className="mt-0.5 font-mono text-paper">{pending.email || '—'}</dd>
                </div>
              </dl>
            </div>

            <form className="mt-5 space-y-4" onSubmit={onSubmit}>
              <Field label="XAPI 本地用户名">
                <Input
                  value={username}
                  onChange={(event) => setUsername(event.target.value)}
                  placeholder="请输入已有业务账号用户名"
                  autoComplete="username"
                  autoCapitalize="none"
                  autoCorrect="off"
                  spellCheck={false}
                />
              </Field>
              <Field label="XAPI 本地密码">
                <Input
                  type="password"
                  value={password}
                  onChange={(event) => setPassword(event.target.value)}
                  placeholder="请输入该本地账号的密码"
                  autoComplete="current-password"
                />
              </Field>
              {submitError ? (
                <div className="rounded-lg border border-danger/30 bg-danger/10 px-3 py-2 text-sm text-danger" role="alert">
                  {submitError}
                </div>
              ) : null}
              <div className="flex flex-col gap-2 pt-1 sm:flex-row">
                <Button type="submit" className="flex-1" disabled={submitting}>
                  {submitting ? '正在校验并绑定…' : '确认绑定并进入控制台'}
                </Button>
                <Button type="button" variant="line" disabled={submitting} onClick={() => void onCancel()}>
                  取消
                </Button>
              </div>
            </form>
          </>
        )}
      </Card>
    </div>
  )
}
