import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { api, setToken } from '../lib/api'
import { clearOidcAutoGuards, sanitizeNextPath, suppressOidcAutoLogin } from '../lib/oidc'
import { track } from '../lib/security'

export function OidcCompletePage() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const [searchParams] = useSearchParams()
  const startedRef = useRef(false)

  useEffect(() => {
    if (startedRef.current) return
    startedRef.current = true
    const queryNext = sanitizeNextPath(searchParams.get('next'))

    api
      .oidcExchange()
      .then((result) => {
        queryClient.clear()
        setToken(result.token)
        clearOidcAutoGuards()
        track('session_start')
        const targetNext = queryNext !== '/' ? queryNext : sanitizeNextPath(result.next_path)
        if (targetNext !== '/') {
          navigate(targetNext, { replace: true })
        } else {
          const desktop = window.matchMedia('(min-width: 768px)').matches
          navigate(desktop ? '/' : result.home_path || '/', { replace: true })
        }
      })
      .catch(() => {
        suppressOidcAutoLogin()
        navigate('/login?oidc_error=exchange_failed', { replace: true })
      })
  }, [navigate, queryClient, searchParams])

  return (
    <div className="flex min-h-svh flex-col items-center justify-center gap-3 bg-ink px-4 text-center">
      <div className="h-7 w-7 animate-spin rounded-full border-[3px] border-signal/20 border-t-signal" />
      <div className="text-sm text-mist">正在完成统一身份登录…</div>
    </div>
  )
}
