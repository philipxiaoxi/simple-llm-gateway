const OIDC_AUTO_TS_KEY = 'xapi_oidc_auto_ts'
const OIDC_SUPPRESS_AUTO_KEY = 'xapi_oidc_suppress_auto'
const AUTO_LOGIN_COOLDOWN_MS = 15_000

export function sanitizeNextPath(raw: string | null | undefined): string {
  const value = (raw || '').trim()
  if (!value || !value.startsWith('/') || value.startsWith('//') || value.startsWith('/\\')) {
    return '/'
  }
  if (value === '/login' || value.startsWith('/auth/oidc/')) {
    return '/'
  }
  return value
}

export function suppressOidcAutoLogin(): void {
  try {
    sessionStorage.setItem(OIDC_SUPPRESS_AUTO_KEY, '1')
  } catch {
    /* ignore */
  }
}

export function clearOidcAutoGuards(): void {
  try {
    sessionStorage.removeItem(OIDC_SUPPRESS_AUTO_KEY)
    sessionStorage.removeItem(OIDC_AUTO_TS_KEY)
  } catch {
    /* ignore */
  }
}

export function canAttemptAutoOidcLogin(): boolean {
  try {
    if (sessionStorage.getItem(OIDC_SUPPRESS_AUTO_KEY) === '1') {
      return false
    }
    const last = Number(sessionStorage.getItem(OIDC_AUTO_TS_KEY) || '0')
    if (last > 0 && Date.now() - last < AUTO_LOGIN_COOLDOWN_MS) {
      return false
    }
    return true
  } catch {
    return false
  }
}

export function startOidcLogin(
  nextPath?: string | null,
  { manual = false, prompt }: { manual?: boolean; prompt?: 'none' | 'login' } = {},
): void {
  try {
    if (manual) {
      sessionStorage.removeItem(OIDC_SUPPRESS_AUTO_KEY)
    }
    sessionStorage.setItem(OIDC_AUTO_TS_KEY, String(Date.now()))
  } catch {
    /* ignore */
  }
  const safeNext = sanitizeNextPath(nextPath)
  const params = new URLSearchParams()
  if (safeNext && safeNext !== '/') {
    params.set('next', safeNext)
  }
  if (prompt) {
    params.set('prompt', prompt)
  }
  const query = params.toString()
  window.location.href = query ? `/api/auth/oidc/login?${query}` : '/api/auth/oidc/login'
}

export function startSilentOidcLogin(nextPath?: string | null): void {
  startOidcLogin(nextPath, { prompt: 'none' })
}

export function formatOidcError(code: string | null, desc: string | null): string {
  switch (code) {
    case 'access_denied':
      return '当前统一身份账号没有访问 XAPI 的权限，请联系管理员在身份中心分配应用权限，或使用其他账号登录。'
    case 'account_disabled':
      return '绑定的本地业务账号已停用，请联系管理员处理。'
    case 'csrf_mismatch':
    case 'invalid_state':
    case 'state_expired':
      return '统一登录校验已过期或失效，请点击下方按钮重新登录。'
    case 'idp_unavailable':
    case 'jwks_unavailable':
    case 'token_exchange_failed':
      return '统一身份中心暂时不可用，请稍后重试或使用本地账号登录。'
    case 'exchange_failed':
      return '登录票据已失效，请重新登录。'
    default:
      return desc || '统一身份登录未完成，请重试或使用本地账号登录。'
  }
}
