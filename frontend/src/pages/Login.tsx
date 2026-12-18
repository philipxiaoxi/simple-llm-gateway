import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useState, type FormEvent } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { ShieldCheck } from 'lucide-react'
import { ForceUpdateButton } from '../components/PwaUpdate'
import { Button, Card, Field, Input } from '../components/ui'
import { api, getToken, setToken, type OidcConfig } from '../lib/api'
import {
  canAttemptAutoOidcLogin,
  clearOidcAutoGuards,
  formatOidcError,
  sanitizeNextPath,
  startOidcLogin,
  startSilentOidcLogin,
  suppressOidcAutoLogin,
} from '../lib/oidc'
import { track } from '../lib/security'
import { errorMessage } from '../lib/utils'

export function LoginPage() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [searchParams] = useSearchParams()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [oidcConfig, setOidcConfig] = useState<OidcConfig | null>(null)
  const [redirectingSso, setRedirectingSso] = useState(false)

  const nextPath = sanitizeNextPath(searchParams.get('next'))
  const loggedOut = searchParams.get('logged_out') === '1'
  const silentChecked = searchParams.get('silent_checked') === '1'
  const manual = searchParams.get('manual') === '1'
  const oidcErrorCode = searchParams.get('oidc_error')
  const oidcErrorDesc = searchParams.get('oidc_error_desc')
  const oidcErrorBanner = oidcErrorCode ? formatOidcError(oidcErrorCode, oidcErrorDesc) : ''

  useEffect(() => {
    if (getToken()) {
      navigate(nextPath, { replace: true })
      return
    }
    if (loggedOut || manual || oidcErrorCode) {
      suppressOidcAutoLogin()
    }
    let active = true
    api
      .oidcConfig()
      .then((cfg) => {
        if (!active) return
        setOidcConfig(cfg)
        if (
          cfg.enabled &&
          cfg.auto_login &&
          !loggedOut &&
          !silentChecked &&
          !manual &&
          !oidcErrorCode &&
          canAttemptAutoOidcLogin()
        ) {
          setRedirectingSso(true)
          // 进入页面默认使用标准 OIDC prompt=none 静默检测：
          // 已登录办公平台则无感自动登录，未登录则静默回跳本登录页不打断本地登录
          startSilentOidcLogin(nextPath)
        }
      })
      .catch(() => {
        if (active) setOidcConfig({ enabled: false, auto_login: false, issuer: '', login_url: '/api/auth/oidc/login' })
      })
    return () => {
      active = false
    }
  }, [loggedOut, manual, navigate, nextPath, oidcErrorCode, silentChecked])

  async function onSubmit(event: FormEvent) {
    event.preventDefault()
    setLoading(true)
    setError('')
    try {
      const result = await api.login(username, password)
      queryClient.clear()
      setToken(result.token)
      clearOidcAutoGuards()
      track('session_start')
      if (nextPath !== '/') {
        navigate(nextPath, { replace: true })
      } else {
        const desktop = window.matchMedia('(min-width: 768px)').matches
        navigate(desktop ? '/' : result.home_path || '/', { replace: true })
      }
    } catch (err) {
      setError(errorMessage(err, '登录失败'))
    } finally {
      setLoading(false)
    }
  }

  if (redirectingSso) {
    return (
      <div className="flex min-h-svh flex-col items-center justify-center gap-3 bg-ink px-4 text-center">
        <div className="h-7 w-7 animate-spin rounded-full border-[3px] border-signal/20 border-t-signal" />
        <div className="text-sm text-paper">正在检测统一登录状态…</div>
        <button
          type="button"
          className="mt-2 text-xs text-mist underline underline-offset-4 hover:text-paper"
          onClick={() => {
            suppressOidcAutoLogin()
            setRedirectingSso(false)
          }}
        >
          改用本地账号登录
        </button>
      </div>
    )
  }

  return (
    <div className="page-enter flex min-h-svh items-center justify-center bg-ink px-4 py-[max(1.5rem,var(--safe-top))] pb-[max(1.5rem,env(safe-area-inset-bottom))]">
      <Card className="w-full max-w-md">
        <div className="font-mono text-xs tracking-[0.28em] text-signal">PIVOT DESK</div>
        <h1 className="mt-2 text-2xl font-semibold">登录AI一体化服务平台</h1>
        <p className="mt-1 text-sm text-mist">AI一体化服务平台。运营人员在此配置模型、代理与 Skills；下游客户端请用 API Key 直连网关。</p>

        {loggedOut && !oidcErrorBanner ? (
          <div className="mt-4 rounded-lg border border-line bg-well/60 px-3 py-2.5 text-sm text-mist">
            已安全退出登录，可重新通过办公平台统一登录或使用本地账号登录。
          </div>
        ) : null}

        {oidcErrorBanner ? (
          <div
            className="mt-4 rounded-lg border border-danger/30 bg-danger/10 px-3 py-2.5 text-sm text-danger"
            role="alert"
          >
            {oidcErrorBanner}
          </div>
        ) : null}

        {oidcConfig?.enabled ? (
          <div className="mt-5 space-y-3">
            <Button
              type="button"
              className="w-full gap-2"
              onClick={() => startOidcLogin(nextPath, { manual: true })}
            >
              <ShieldCheck size={16} />
              <span>办公平台统一登录</span>
            </Button>
            <div className="flex justify-end">
              <button
                type="button"
                className="text-xs text-mist transition-colors hover:text-paper"
                onClick={() => startOidcLogin(nextPath, { manual: true, prompt: 'login' })}
              >
                切换统一身份账号（重新认证）
              </button>
            </div>
            <div className="flex items-center gap-3 text-xs text-mist">
              <div className="h-px flex-1 bg-line" />
              <span>或使用本地账号登录</span>
              <div className="h-px flex-1 bg-line" />
            </div>
          </div>
        ) : null}

        <form className={oidcConfig?.enabled ? 'mt-4 space-y-4' : 'mt-6 space-y-4'} onSubmit={onSubmit}>
          <Field label="用户名">
            <Input
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              autoComplete="username"
              autoCapitalize="none"
              autoCorrect="off"
              spellCheck={false}
            />
          </Field>
          <Field label="密码">
            <Input
              type="password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete="current-password"
            />
          </Field>
          {error ? <div className="text-sm text-danger">{error}</div> : null}
          <Button type="submit" variant={oidcConfig?.enabled ? 'line' : 'primary'} className="w-full" disabled={loading}>
            {loading ? '登录中…' : '进入控制台'}
          </Button>
          <ForceUpdateButton className="w-full text-mist" />
        </form>
      </Card>
    </div>
  )
}
