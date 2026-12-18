import { createContext, useContext, useMemo, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Navigate, useLocation, useNavigate } from 'react-router-dom'

import { firstAccessibleLink, firstAccessiblePath } from '../components/nav'
import { api, type Me } from './api'
import { Button } from '../components/ui'
import { useMediaQuery } from './useMediaQuery'

/**
 * 与后端 `app/permissions.py` / `permission_guard.py` 对齐：
 * - `mcp_catalog:view`：显式授予该码，或具备任一 MCP 能力权限即可进入广场；
 * - 配置/管理类 MCP 权限自动隐含同模块的只读查看权限，避免只授配置权限时进页面 403/循环。
 */
const MCP_PLAZA_GRANTS = [
  'mcp_knowledge:view',
  'mcp_docparse:view',
  'mcp_sites:view',
  'mcp_douyin:view',
  'mcp_portraits:view',
  'mcp_poses:view',
  'mcp_costumes:view',
  'mcp_handdraws:view',
  'mcp_diagrams:view',
  'generation:settings',
  'mcp_info:view',
  'mcp_keys:view',
  'mcp_calls:view',
  'mcp_external:view',
  'mcp_external:manage',
  'mcp_pexafy:view',
  'mcp_pexafy:configure',
  'mcp_deepseek:view',
  'mcp_deepseek:configure',
] as const

const IMPLIED_VIEW_BY: Record<string, readonly string[]> = {
  'mcp_external:view': ['mcp_external:manage'],
  'mcp_pexafy:view': ['mcp_pexafy:configure'],
  'mcp_deepseek:view': ['mcp_deepseek:configure'],
}

/**
 * 登录会话与功能权限。
 *
 * - 启动时拉一次 `/api/admin/me`，得到当前账号的角色与权限码列表；
 * - `can(code)` 是唯一的判定入口：内置管理员（permissions 含 `*`）恒为真，
 *   否则按权限码匹配，并支持 `resource:*` 通配与同模块隐含查看权限；
 * - 页面只声明权限码（`<Can code="accounts:delete">` / `useCan('logs:export')`），
 *   不重复写权限判断逻辑。
 */
type SessionValue = {
  me?: Me
  isLoading: boolean
  isError: boolean
  refetch: () => void
  roleName: string
  can: (code?: string) => boolean
}

const SessionContext = createContext<SessionValue>({
  isLoading: true,
  isError: false,
  refetch: () => {},
  roleName: '',
  can: () => false,
})

export function SessionProvider({ children }: { children: ReactNode }) {
  const { data, isPending, isError, refetch } = useQuery({
    queryKey: ['session', 'me'],
    queryFn: api.me,
    staleTime: 30_000,
    retry: false,
  })

  const value = useMemo<SessionValue>(() => {
    const permissions = data?.permissions ?? []
    const wildcard = permissions.includes('*') || data?.role?.builtin === true
    const has = (code: string): boolean => {
      if (wildcard) return true
      if (permissions.includes(code)) return true
      const [resource] = code.split(':')
      if (resource && permissions.includes(`${resource}:*`)) return true
      const implied = IMPLIED_VIEW_BY[code]
      if (implied && implied.some(has)) return true
      return false
    }
    const can = (code?: string) => {
      if (!code) return true
      if (code === 'mcp_catalog:view') return has('mcp_catalog:view') || MCP_PLAZA_GRANTS.some(has)
      return has(code)
    }
    return {
      me: data,
      isLoading: isPending,
      isError,
      refetch: () => {
        void refetch()
      },
      roleName: data?.role?.name ?? '',
      can,
    }
  }, [data, isError, isPending, refetch])

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>
}

export function useSession(): SessionValue {
  return useContext(SessionContext)
}

export function useCan(code?: string): boolean {
  return useSession().can(code)
}

/** 无权限时不渲染（按钮、菜单项、行内操作都用它）。 */
export function Can({
  code,
  children,
  fallback = null,
}: {
  code: string
  children: ReactNode
  fallback?: ReactNode
}) {
  const { can, isLoading } = useSession()
  if (isLoading) return null
  return can(code) ? <>{children}</> : <>{fallback}</>
}

export function ForbiddenPage() {
  const { roleName, can } = useSession()
  const navigate = useNavigate()
  const fallback = useMemo(() => firstAccessibleLink(can), [can])
  return (
    <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3 text-center">
      <div className="text-lg font-medium text-paper">没有访问权限</div>
      <p className="max-w-md text-sm text-mist">
        当前角色（{roleName || '未分配'}）没有这个页面的权限，请联系管理员在「角色管理」中调整。
      </p>
      <div className="flex flex-wrap items-center justify-center gap-2">
        <Button variant="line" onClick={() => navigate(-1)}>
          返回上一页
        </Button>
        {fallback ? (
          <Button onClick={() => navigate(fallback.to)}>前往「{fallback.label}」</Button>
        ) : (
          <Button onClick={() => navigate('/login')}>重新登录</Button>
        )}
      </div>
    </div>
  )
}

/**
 * 页面级路由守卫：无权限时自动跳到该账号有权限的第一个页面（按导航顺序），
 * 避免直接输 URL 进入无权限页。仅当账号一个页面权限都没有时才展示无权限页。
 */
export function RequirePerm({ code, children }: { code: string; children: ReactNode }) {
  const { can, isLoading, isError, refetch } = useSession()
  const location = useLocation()
  const isDesktop = useMediaQuery('(min-width: 768px)')
  const needMobileHome = !isLoading && !isError && !can(code) && location.pathname === '/' && !isDesktop
  const navTabs = useQuery({
    queryKey: ['nav-tabs'],
    queryFn: api.navTabs,
    staleTime: 30_000,
    enabled: needMobileHome,
  })

  if (isLoading || (needMobileHome && navTabs.isPending)) {
    return (
      <div className="flex min-h-[60vh] items-center justify-center">
        <div className="h-6 w-6 animate-spin rounded-full border-[3px] border-signal/20 border-t-signal" />
      </div>
    )
  }
  if (isError) {
    return (
      <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3 text-center">
        <div className="text-lg font-medium text-paper">无法加载账号权限</div>
        <p className="max-w-md text-sm text-mist">网络异常或服务端暂时不可用，请重试。</p>
        <Button onClick={refetch}>重新加载</Button>
      </div>
    )
  }
  if (can(code)) return <>{children}</>

  // 详情页无权限时优先回到所属列表页，而不是直接甩回首页
  if (code === 'logs:detail' && can('logs:view') && location.pathname !== '/logs') {
    return <Navigate to="/logs" replace />
  }

  const mobileHome = needMobileHome ? navTabs.data?.home_path : null
  const fallback = (mobileHome && mobileHome !== '/' ? mobileHome : null) ?? firstAccessiblePath(can)
  if (fallback && fallback !== location.pathname) {
    return <Navigate to={fallback} replace />
  }
  return <ForbiddenPage />
}
